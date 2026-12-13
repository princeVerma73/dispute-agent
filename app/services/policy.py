"""policy.py — Cached database-backed payout policy configuration service."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict

from app.cache import app_cache, invalidate_policy_cache
from app.db.models import PolicyConfig
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

POLICY_CACHE_KEY = "dispute_cache:active_policy"
POLICY_CACHE_TTL = 120

DEFAULT_POLICY: Dict[str, Any] = {
    "auto_payout_cap_inr": 200.0,
    "max_auto_payouts_per_ist_day": 1,
    "dispute_window_days": 7,
    "daily_incentive_order_threshold": 12,
    "updated_at": None,
}


def _serialize_policy(row: PolicyConfig) -> Dict[str, Any]:
    return {
        "auto_payout_cap_inr": float(row.auto_payout_cap_inr),
        "max_auto_payouts_per_ist_day": int(row.max_auto_payouts_per_ist_day),
        "dispute_window_days": int(row.dispute_window_days),
        "daily_incentive_order_threshold": int(row.daily_incentive_order_threshold),
        "updated_at": row.updated_at,
    }


def get_active_policy() -> Dict[str, Any]:
    """Load active payout policy thresholds using TwoTierCache with DB fallback."""
    cached = app_cache.get_json(POLICY_CACHE_KEY)
    if isinstance(cached, dict) and "auto_payout_cap_inr" in cached:
        return cached

    db = SessionLocal()
    try:
        row = db.query(PolicyConfig).filter(PolicyConfig.id == 1).first()
        if not row:
            row = PolicyConfig(
                id=1,
                auto_payout_cap_inr=DEFAULT_POLICY["auto_payout_cap_inr"],
                max_auto_payouts_per_ist_day=DEFAULT_POLICY["max_auto_payouts_per_ist_day"],
                dispute_window_days=DEFAULT_POLICY["dispute_window_days"],
                daily_incentive_order_threshold=DEFAULT_POLICY["daily_incentive_order_threshold"],
                updated_at=None,
            )
            db.add(row)
            try:
                db.commit()
                db.refresh(row)
            except Exception:
                db.rollback()
                row = db.query(PolicyConfig).filter(PolicyConfig.id == 1).first()

        payload = _serialize_policy(row) if row else dict(DEFAULT_POLICY)
        app_cache.set_json(POLICY_CACHE_KEY, payload, ttl_seconds=POLICY_CACHE_TTL)
        return payload
    except Exception as exc:
        logger.debug(f"PolicyConfig DB lookup unavailable ({exc}); returning defaults.")
        return dict(DEFAULT_POLICY)
    finally:
        db.close()


def update_active_policy(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Persist policy threshold updates to PostgreSQL/SQLite and invalidate cache."""
    db = SessionLocal()
    try:
        row = db.query(PolicyConfig).filter(PolicyConfig.id == 1).first()
        if not row:
            row = PolicyConfig(
                id=1,
                auto_payout_cap_inr=DEFAULT_POLICY["auto_payout_cap_inr"],
                max_auto_payouts_per_ist_day=DEFAULT_POLICY["max_auto_payouts_per_ist_day"],
                dispute_window_days=DEFAULT_POLICY["dispute_window_days"],
                daily_incentive_order_threshold=DEFAULT_POLICY["daily_incentive_order_threshold"],
            )
            db.add(row)

        if "auto_payout_cap_inr" in updates and updates["auto_payout_cap_inr"] is not None:
            cap = float(updates["auto_payout_cap_inr"])
            if cap < 0:
                raise ValueError("auto_payout_cap_inr must be non-negative")
            row.auto_payout_cap_inr = cap

        if "max_auto_payouts_per_ist_day" in updates and updates["max_auto_payouts_per_ist_day"] is not None:
            max_day = int(updates["max_auto_payouts_per_ist_day"])
            if max_day < 0:
                raise ValueError("max_auto_payouts_per_ist_day must be non-negative")
            row.max_auto_payouts_per_ist_day = max_day

        if "dispute_window_days" in updates and updates["dispute_window_days"] is not None:
            days = int(updates["dispute_window_days"])
            if days < 1:
                raise ValueError("dispute_window_days must be >= 1")
            row.dispute_window_days = days

        if "daily_incentive_order_threshold" in updates and updates["daily_incentive_order_threshold"] is not None:
            thresh = int(updates["daily_incentive_order_threshold"])
            if thresh < 1:
                raise ValueError("daily_incentive_order_threshold must be >= 1")
            row.daily_incentive_order_threshold = thresh

        row.updated_at = datetime.now(timezone.utc).isoformat()
        db.commit()
        db.refresh(row)
        payload = _serialize_policy(row)
        invalidate_policy_cache()
        return payload
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
