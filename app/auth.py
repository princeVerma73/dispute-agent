"""auth.py — Signed HS256 bearer-token authentication for riders with toggleable DEMO_AUTH_BYPASS."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, Optional

from fastapi import Header, HTTPException

from app.agent.calculator import normalize_rider_id

_PROCESS_FALLBACK_SECRET = secrets.token_hex(32)


def _get_signing_secret() -> str:
    return (
        os.environ.get("JWT_SECRET", "").strip()
        or os.environ.get("AUTH_SECRET", "").strip()
        or os.environ.get("OPS_API_KEY", "").strip()
        or _PROCESS_FALLBACK_SECRET
    )


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def is_demo_auth_bypass_enabled() -> bool:
    """Return True when DEMO_AUTH_BYPASS allows unauthenticated/derived-email demo flows."""
    val = os.environ.get("DEMO_AUTH_BYPASS", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def issue_rider_token(rider_id: str, ttl_seconds: int = 86400) -> str:
    """Issue a signed HS256 JWT bearer token bound to the canonical rider_id."""
    canon_id = normalize_rider_id(rider_id)
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": canon_id,
        "role": "rider",
        "iat": now,
        "exp": now + max(60, int(ttl_seconds)),
    }
    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    sig = hmac.new(
        _get_signing_secret().encode("utf-8"),
        signing_input.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url_encode(sig)}"


def verify_rider_token(token: str) -> Dict[str, Any]:
    """Verify an HS256 bearer JWT token and return its decoded claims."""
    parts = (token or "").split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Malformed bearer token.")

    signing_input = f"{parts[0]}.{parts[1]}"
    expected_sig = _b64url_encode(
        hmac.new(
            _get_signing_secret().encode("utf-8"),
            signing_input.encode("utf-8"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(parts[2], expected_sig):
        raise HTTPException(status_code=401, detail="Invalid bearer token signature.")

    try:
        claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid bearer token payload.")

    exp = int(claims.get("exp", 0))
    if exp <= int(time.time()):
        raise HTTPException(status_code=401, detail="Bearer token has expired.")
    if not claims.get("sub"):
        raise HTTPException(status_code=401, detail="Bearer token missing subject.")
    return claims


def authorize_rider_access(target_rider_id: str, authorization: Optional[str]) -> Optional[str]:
    """Authorize access for `target_rider_id`.

    - If an `Authorization: Bearer <token>` header is supplied, always validates it and
      requires `sub == canonical(target_rider_id)`.
    - If omitted: succeeds only when `DEMO_AUTH_BYPASS` is enabled; otherwise raises 401.
    """
    auth_val = (authorization or "").strip()
    if auth_val:
        if not auth_val.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Authorization header must use Bearer scheme.")
        token = auth_val.split(" ", 1)[1].strip()
        claims = verify_rider_token(token)
        try:
            canon_target = normalize_rider_id(target_rider_id)
        except ValueError:
            canon_target = str(target_rider_id).strip().upper()
        if str(claims["sub"]).upper() != canon_target.upper():
            raise HTTPException(status_code=403, detail="Token subject does not match requested rider.")
        return str(claims["sub"])

    if is_demo_auth_bypass_enabled():
        return None
    raise HTTPException(status_code=401, detail="Bearer token required (set DEMO_AUTH_BYPASS=1 for demo mode).")


def verify_ops_key(x_ops_key: Optional[str] = Header(default=None, alias="X-Ops-Key")):
    """Enforce X-Ops-Key header on protected Ops routes when OPS_API_KEY is configured."""
    expected_key = os.environ.get("OPS_API_KEY", "").strip()
    if not expected_key:
        return
    if not x_ops_key or not secrets.compare_digest(x_ops_key, expected_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Ops-Key header.")
