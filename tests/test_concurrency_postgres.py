"""Integration test verifying PostgreSQL pg_advisory_xact_lock concurrency safety."""

import asyncio
import os
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.calculator import Finding
from app.agent.settlement import settle
from app.db.models import Base, OpsDispute, Rider, Settlement


TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not TEST_POSTGRES_URL,
    reason="TEST_POSTGRES_URL not set; skipping PostgreSQL advisory-lock concurrency test",
)


def test_postgres_advisory_lock_prevents_concurrent_double_payout(monkeypatch):
    """Concurrent settle() calls for the same rider must serialize via pg_advisory_xact_lock."""
    import app.agent.settlement as settlement_mod
    import app.db.models as models_mod
    import app.db.session as session_mod
    import app.services.policy as policy_mod

    pg_engine = create_engine(TEST_POSTGRES_URL, pool_pre_ping=True, pool_size=10)
    PgSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=pg_engine)
    Base.metadata.create_all(bind=pg_engine)

    monkeypatch.setattr(session_mod, "engine", pg_engine)
    monkeypatch.setattr(session_mod, "SessionLocal", PgSessionLocal)
    monkeypatch.setattr(models_mod, "SessionLocal", PgSessionLocal)
    monkeypatch.setattr(policy_mod, "SessionLocal", PgSessionLocal)
    monkeypatch.setattr(settlement_mod, "SessionLocal", PgSessionLocal)

    rider_id = "R_CONC_TEST"
    finding_key = "trip:T_CONC_001"
    today_ist = "2026-09-22"

    db = PgSessionLocal()
    try:
        db.query(Settlement).filter(Settlement.rider_id == rider_id).delete()
        db.query(OpsDispute).filter(OpsDispute.rider_id == rider_id).delete()
        if not db.query(Rider).filter(Rider.rider_id == rider_id).first():
            db.add(Rider(rider_id=rider_id, name="Concurrency Rider", city="Delhi", joined_on="2026-01-01"))
        db.commit()
    finally:
        db.close()

    call_lock = threading.Lock()
    payswift_calls = {"count": 0}

    def fake_payswift(r_id: str, amount_inr: float, reason: str, idempotency_key: str):
        time.sleep(0.05)
        with call_lock:
            payswift_calls["count"] += 1
        return {
            "status": "SUCCESS",
            "payout_id": f"PS-CONC-{payswift_calls['count']}",
            "amount_inr": amount_inr,
            "idempotency_key": idempotency_key,
        }

    monkeypatch.setattr(settlement_mod, "call_payswift_payout", fake_payswift)
    monkeypatch.setattr(settlement_mod, "record_trace", lambda *a, **kw: None)

    finding = Finding(
        key=finding_key,
        trip_id="T_CONC_001",
        kind="underpaid",
        amount=120,
        description="Concurrent payout race check",
        date=today_ist,
    )

    async def _run_race():
        return await asyncio.gather(
            *[asyncio.to_thread(settle, rider_id, [finding], today_ist) for _ in range(5)]
        )

    try:
        results = asyncio.run(_run_race())
        assert payswift_calls["count"] == 1
        statuses = [r["result"] for r in results]
        assert statuses.count("PAID") == 1
        assert statuses.count("ALREADY_HANDLED") == 4

        verify_db = PgSessionLocal()
        try:
            rows = verify_db.query(Settlement).filter(Settlement.key == finding_key).all()
            assert len(rows) == 1
            assert rows[0].status == "paid"
            assert rows[0].amount == 120
        finally:
            verify_db.close()
    finally:
        cleanup_db = PgSessionLocal()
        try:
            cleanup_db.query(Settlement).filter(Settlement.rider_id == rider_id).delete()
            cleanup_db.query(OpsDispute).filter(OpsDispute.rider_id == rider_id).delete()
            cleanup_db.query(Rider).filter(Rider.rider_id == rider_id).delete()
            cleanup_db.commit()
        finally:
            cleanup_db.close()
        pg_engine.dispose()
