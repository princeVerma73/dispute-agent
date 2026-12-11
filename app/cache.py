"""app/cache.py — Two-tier read cache (optional Redis with automatic in-memory TTLCache fallback).

Caches ONLY safe read paths (rider list, rider history/threads, static policy doc).
Never caches payout calculations, settlement writes, or idempotency checks.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class InMemoryTTLCache:
    """Thread-safe bounded in-memory LRU+TTL cache."""

    def __init__(self, maxsize: int = 512):
        self.maxsize = maxsize
        self._lock = threading.RLock()
        self._store: OrderedDict[str, tuple[float, str]] = OrderedDict()

    def get(self, key: str) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            expires_at, payload = item
            if expires_at <= now:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return payload

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        expires_at = time.monotonic() + max(1, int(ttl_seconds))
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (expires_at, value)
            while len(self._store) > self.maxsize:
                self._store.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        with self._lock:
            keys_to_remove = [k for k in self._store if k.startswith(prefix)]
            for k in keys_to_remove:
                del self._store[k]

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def keys_count(self) -> int:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (exp, _) in self._store.items() if exp <= now]
            for k in expired:
                del self._store[k]
            return len(self._store)


class TwoTierCache:
    """Read cache using Redis when REDIS_URL is configured and reachable, else InMemoryTTLCache."""

    def __init__(self, maxsize: int = 512):
        self._memory = InMemoryTTLCache(maxsize=maxsize)
        self._lock = threading.RLock()
        self._redis_client: Any = None
        self._backend: str = "memory"
        self._hits: int = 0
        self._misses: int = 0
        self._init_attempted: bool = False

    def _ensure_backend(self) -> None:
        if self._init_attempted:
            return
        with self._lock:
            if self._init_attempted:
                return
            self._init_attempted = True
            redis_url = (os.environ.get("REDIS_URL") or "").strip()
            if not redis_url:
                self._backend = "memory"
                return
            try:
                import redis  # type: ignore

                client = redis.from_url(
                    redis_url,
                    decode_responses=True,
                    socket_connect_timeout=1.0,
                    socket_timeout=1.0,
                )
                client.ping()
                self._redis_client = client
                self._backend = "redis"
                logger.info("TwoTierCache initialized with Redis backend.")
            except Exception as e:
                logger.warning(f"Redis unavailable ({e}); falling back to in-memory TTLCache.")
                self._redis_client = None
                self._backend = "memory"

    def _fallback_to_memory(self, exc: Exception) -> None:
        logger.warning(f"Redis operation failed ({exc}); switching to in-memory TTLCache.")
        with self._lock:
            self._redis_client = None
            self._backend = "memory"

    def get_json(self, key: str) -> Optional[Any]:
        self._ensure_backend()
        raw: Optional[str] = None
        if self._backend == "redis" and self._redis_client is not None:
            try:
                raw = self._redis_client.get(key)
            except Exception as e:
                self._fallback_to_memory(e)
                raw = self._memory.get(key)
        else:
            raw = self._memory.get(key)

        with self._lock:
            if raw is None:
                self._misses += 1
                return None
            self._hits += 1

        try:
            return json.loads(raw)
        except Exception:
            return None

    def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        self._ensure_backend()
        serialized = json.dumps(value, ensure_ascii=False)
        if self._backend == "redis" and self._redis_client is not None:
            try:
                self._redis_client.setex(key, max(1, int(ttl_seconds)), serialized)
                return
            except Exception as e:
                self._fallback_to_memory(e)
        self._memory.set(key, serialized, ttl_seconds)

    def delete(self, key: str) -> None:
        self._ensure_backend()
        if self._backend == "redis" and self._redis_client is not None:
            try:
                self._redis_client.delete(key)
            except Exception as e:
                self._fallback_to_memory(e)
        self._memory.delete(key)

    def delete_prefix(self, prefix: str) -> None:
        self._ensure_backend()
        if self._backend == "redis" and self._redis_client is not None:
            try:
                keys = list(self._redis_client.scan_iter(match=f"{prefix}*"))
                if keys:
                    self._redis_client.delete(*keys)
            except Exception as e:
                self._fallback_to_memory(e)
        self._memory.delete_prefix(prefix)

    def clear(self) -> None:
        self._ensure_backend()
        if self._backend == "redis" and self._redis_client is not None:
            try:
                self.delete_prefix("dispute_cache:")
            except Exception as e:
                self._fallback_to_memory(e)
        self._memory.clear()

    def reset_stats(self) -> None:
        with self._lock:
            self._hits = 0
            self._misses = 0

    def stats(self) -> Dict[str, Any]:
        self._ensure_backend()
        with self._lock:
            total = self._hits + self._misses
            hit_rate = round((self._hits / total) * 100.0, 1) if total > 0 else 0.0
            backend = self._backend
            hits = self._hits
            misses = self._misses

        if backend == "redis" and self._redis_client is not None:
            try:
                keys_count = sum(1 for _ in self._redis_client.scan_iter(match="dispute_cache:*"))
            except Exception as e:
                self._fallback_to_memory(e)
                backend = "memory"
                keys_count = self._memory.keys_count()
        else:
            keys_count = self._memory.keys_count()

        return {
            "backend": backend,
            "hits": hits,
            "misses": misses,
            "hit_rate": hit_rate,
            "keys_count": keys_count,
        }


app_cache = TwoTierCache(maxsize=512)


def invalidate_rider_cache(rider_id: str) -> None:
    """Invalidate all cached read entries for a specific rider."""
    clean = (rider_id or "").strip().upper()
    if clean:
        app_cache.delete_prefix(f"dispute_cache:rider_history:{clean}:")


def load_policy_text(policy_path: Optional[str] = None) -> str:
    """Load docs/policy.md using the 300s read cache."""
    cache_key = "dispute_cache:policy_doc"
    cached = app_cache.get_json(cache_key)
    if isinstance(cached, dict) and "text" in cached:
        return str(cached["text"])

    if not policy_path:
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        policy_path = os.path.join(root_dir, "docs", "policy.md")

    text = ""
    if os.path.exists(policy_path):
        with open(policy_path, "r", encoding="utf-8") as f:
            text = f.read()

    app_cache.set_json(cache_key, {"text": text}, ttl_seconds=300)
    return text
