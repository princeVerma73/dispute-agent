"""
tests/test_production_hardening.py — Unit tests for production hardening additions:
  - GET /health DB connectivity check (200 ok, 503 when DB fails)
  - Optional OPS_API_KEY (X-Ops-Key) guard on /ops/* and /trace/*
  - Standalone payswift/main.py HTTP handler (health, payouts, idempotency)
"""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from fastapi.testclient import TestClient

from sqlalchemy import inspect, text

from app.db.models import Rider, OpsDispute, Settlement, init_db
from app.db.seed import seed_database
from app.db.session import SessionLocal, engine
from app.agent.ops_actions import approve as ops_approve
from app.cache import app_cache, load_policy_text
from app.main import app
from payswift.main import PaySwiftHandler, _PaySwiftState


def test_health_check_ok():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "db": "ok"}


def test_health_check_returns_503_on_db_error(monkeypatch):
    class BrokenSession:
        def execute(self, *args, **kwargs):
            raise RuntimeError("DB unreachable")

        def close(self):
            pass

    monkeypatch.setattr("app.main.SessionLocal", lambda: BrokenSession())
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["db"] == "unavailable"


def test_ops_api_key_guard_enforced_when_set(monkeypatch):
    client = TestClient(app)

    # Bypassed when OPS_API_KEY is unset
    monkeypatch.delenv("OPS_API_KEY", raising=False)
    assert client.get("/ops/pending").status_code == 200
    assert client.get("/trace/R001").status_code == 200

    # Enforced when OPS_API_KEY is set
    monkeypatch.setenv("OPS_API_KEY", "secret-ops-token")
    assert client.get("/ops/pending").status_code == 401
    assert client.get("/trace/R001").status_code == 401
    assert client.post("/ops/pending/op-123/approve").status_code == 401
    assert client.post("/ops/pending/op-123/reject").status_code == 401

    assert client.get("/ops/pending", headers={"X-Ops-Key": "wrong"}).status_code == 401
    assert client.get("/ops/pending", headers={"X-Ops-Key": "secret-ops-token"}).status_code == 200
    assert client.get("/api/ops/metrics").status_code == 401
    assert client.get("/api/ops/metrics", headers={"X-Ops-Key": "secret-ops-token"}).status_code == 200
    assert client.get("/trace/R001", headers={"X-Ops-Key": "secret-ops-token"}).status_code == 200


def test_standalone_payswift_server_idempotency():
    server = ThreadingHTTPServer(("127.0.0.1", 0), PaySwiftHandler)
    server.state = _PaySwiftState()
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            assert r.status == 200
            assert json.loads(r.read().decode())["status"] == "ok"

        payload = json.dumps({"rider_id": "R001", "amount": 50, "reference": "test"}).encode()
        headers = {"Content-Type": "application/json", "Idempotency-Key": "k-123"}

        req1 = urllib.request.Request(f"http://127.0.0.1:{port}/v1/payouts", data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req1, timeout=5) as r1:
            res1 = json.loads(r1.read().decode())

        req2 = urllib.request.Request(f"http://127.0.0.1:{port}/v1/payouts", data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req2, timeout=5) as r2:
            res2 = json.loads(r2.read().decode())

        assert res1["payout_id"] == res2["payout_id"]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/payouts?rider_id=R001", timeout=5) as r3:
            data = json.loads(r3.read().decode())["data"]
            assert len(data) == 1
            assert data[0]["amount"] == 50
    finally:
        server.shutdown()
        server.server_close()


def test_init_db_adds_missing_email_column_and_seeds_email():
    # Simulate an existing riders table created without the email column
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS riders"))
        conn.execute(text(
            "CREATE TABLE riders (rider_id VARCHAR PRIMARY KEY, name VARCHAR, phone VARCHAR, city VARCHAR)"
        ))

    init_db()
    cols = {c["name"] for c in inspect(engine).get_columns("riders")}
    assert "email" in cols

    # Simulate an interrupted prior seed leaving an orphan rider with zero trips/payout_lines
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO riders (rider_id, name, phone, city) VALUES ('R999', 'Partial Row', '000', 'Nowhere')"
        ))

    seed_database()
    db = SessionLocal()
    try:
        assert db.query(Rider).filter(Rider.rider_id == "R999").first() is None
        assert db.query(Rider).count() == 40
        r1 = db.query(Rider).filter(Rider.rider_id == "R001").first()
        assert r1 is not None
        assert r1.name == "Ravi Kumar"
        assert r1.email == "r001@rider.local"
        assert r1.phone == "+919800000001"
    finally:
        db.close()


def test_rider_login_history_and_admin_chat_sync(payswift_server):
    seed_database()
    client = TestClient(app)

    # 1. Demo rider selector
    riders_resp = client.get("/api/riders")
    assert riders_resp.status_code == 200
    assert len(riders_resp.json()) == 40
    assert any(r["rider_id"] == "R001" and r["name"] == "Ravi Kumar" for r in riders_resp.json())

    # 2. Login via ID, derived email, and derived phone
    assert client.post("/api/riders/login", json={"identifier": "r1"}).status_code == 200
    assert client.post("/api/riders/login", json={"identifier": "r001@rider.local"}).json()["rider_id"] == "R001"
    assert client.post("/api/riders/login", json={"identifier": "9800000001"}).json()["rider_id"] == "R001"
    assert client.post("/api/riders/login", json={"identifier": "nonexistent@x.com"}).status_code == 404

    # 3. Create a pending Ops ticket and approve it -> should persist status update in rider chat history
    db = SessionLocal()
    db.add(OpsDispute(
        dispute_id="op-sync01",
        rider_id="R001",
        trip_id="T1001",
        type="approval",
        amount=245.0,
        reason="Amount exceeds Rs 200 auto-pay cap",
        status="PENDING",
        created_at="2026-09-22T10:00:00Z",
    ))
    db.add(Settlement(
        key="trip:T1001",
        rider_id="R001",
        kind="underpaid",
        amount=245,
        channel="ops",
        status="queued",
        ref="op-sync01",
        paid_on=None,
        created_at="2026-09-22T10:00:00Z",
    ))
    db.commit()
    db.close()

    res = ops_approve("op-sync01")
    assert res["status"] == "approved"

    hist_resp = client.get("/api/riders/R001/history")
    assert hist_resp.status_code == 200
    hist = hist_resp.json()
    assert hist["rider"]["rider_id"] == "R001"
    assert any("Admin Update:" in m["text"] and "op-sync01" in m["text"] for m in hist["messages"])
    assert any(t["id"] == "op-sync01" and t["status"] == "APPROVED" for t in hist["tickets"])
    assert any(
        d["dispute_id"] == "op-sync01" and d["status"] == "APPROVED" and d["payout_ref"]
        for d in hist["resolved_disputes"]
    )
    assert any(p["ref"] == "op-sync01" and p["status"] == "paid" for p in hist["payouts"])

    # 4. Reject another ticket -> persists rejection notice in rider chat history
    db = SessionLocal()
    db.add(OpsDispute(
        dispute_id="op-sync02",
        rider_id="R001",
        trip_id="T1002",
        type="approval",
        amount=19.0,
        reason="Manual review",
        status="PENDING",
        created_at="2026-09-22T10:05:00Z",
    ))
    db.commit()
    db.close()

    rej_resp = client.post("/ops/pending/op-sync02/reject", json={"reason": "Verified GPS route match"})
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "rejected"

    hist_after_rej = client.get("/api/riders/R001/history").json()
    assert any(
        "op-sync02" in m["text"] and "Verified GPS route match" in m["text"]
        for m in hist_after_rej["messages"]
    )
    assert any(
        d["dispute_id"] == "op-sync02" and d["status"] == "REJECTED" and d["admin_note"] == "Verified GPS route match"
        for d in hist_after_rej["resolved_disputes"]
    )

    metrics_resp = client.get("/api/ops/metrics")
    assert metrics_resp.status_code == 200
    m = metrics_resp.json()
    assert m["escalated_count"] >= 2
    assert "auto_settled_pct" in m and "avg_response_latency_ms" in m and "llm_failover_count" in m


def test_ui_and_status_endpoints():
    seed_database()
    client = TestClient(app)
    st = client.get("/api/status")
    assert st.status_code == 200
    st_json = st.json()
    assert st_json["db"] == "ok"
    assert st_json["counts"]["riders"] >= 1

    preview = client.get("/api/ops/data-preview/riders")
    assert preview.status_code == 200
    preview_json = preview.json()
    assert preview_json["table"] == "riders"
    assert preview_json["total_count"] == 40
    assert preview_json["matched_count"] == 40
    rider_rows = preview_json["rows"]
    assert len(rider_rows) == 20
    assert [r["rider_id"] for r in rider_rows] == sorted(r["rider_id"] for r in rider_rows)

    rider_search = client.get("/api/ops/data-preview/riders?q=ravi").json()
    assert rider_search["total_count"] == 40
    assert rider_search["matched_count"] >= 1
    assert any(r["rider_id"] == "R001" for r in rider_search["rows"])

    trips_preview = client.get("/api/ops/data-preview/trips").json()
    assert len(trips_preview["rows"]) == 20
    assert trips_preview["total_count"] > 1000
    assert trips_preview["matched_count"] == trips_preview["total_count"]
    assert all(r["rider_id"] == "R001" for r in trips_preview["rows"][:10])
    trip_keys = [(r["rider_id"], r["date"], r["trip_id"]) for r in trips_preview["rows"]]
    assert trip_keys == sorted(
        trip_keys,
        key=lambda x: (x[0], -int(x[1].replace("-", "")), x[2]),
    )

    trip_search = client.get("/api/ops/data-preview/trips?q=T926334").json()
    assert trip_search["total_count"] == trips_preview["total_count"]
    assert trip_search["matched_count"] == 1
    assert any(r["trip_id"] == "T926334" and r["rider_id"] == "R003" for r in trip_search["rows"])

    payout_search = client.get("/api/ops/data-preview/payout_lines?q=T926334").json()
    assert payout_search["total_count"] > 1000
    assert payout_search["matched_count"] >= 1
    assert any(r["trip_id"] == "T926334" and r["rider_id"] == "R003" for r in payout_search["rows"])

    ui_resp = client.get("/ui/")
    assert ui_resp.status_code == 200
    assert "Dispute Resolution Agent" in ui_resp.text
    assert "Autonomous Rider Payout &amp; Ops Escalation Console" in ui_resp.text
    assert "Rider Portal (Chat)" in ui_resp.text
    assert "Admin Case Manager" in ui_resp.text
    assert "+ New Dispute Thread" in ui_resp.text
    assert "/api/chat/stream" in ui_resp.text
    assert "Auto-Settled vs. Escalated" in ui_resp.text
    assert "resolution-banner-wrap" in ui_resp.text
    assert "ds-search-input" in ui_resp.text
    assert "ds-modal-subtitle" in ui_resp.text
    assert "Search by rider_id, trip_id, or date..." in ui_resp.text
    assert "use search to verify any record across the full database" in ui_resp.text
    assert "sap" not in ui_resp.text.lower()
    assert "joule" not in ui_resp.text.lower()


def test_chat_stream_and_unique_thread_isolation(monkeypatch, payswift_server):
    seed_database()
    client = TestClient(app)

    def fake_agent(rider_id, message, message_id="", received_at="", llm=None, thread_id=None):
        return f"Checked **{message}** on thread `{thread_id or 'default'}` via PaySwift."

    monkeypatch.setattr("app.main.process_dispute_message", fake_agent)

    # Stream message into Thread A
    resp_a = client.post("/api/chat/stream", json={
        "message_id": "stream-msg-a1",
        "rider_id": "R001",
        "text": "2026-09-21 trip T1001 check karo",
        "received_at": "2026-09-22T10:00:00Z",
        "thread_id": "thr-alpha",
    })
    assert resp_a.status_code == 200
    assert "text/event-stream" in resp_a.headers["content-type"]
    body_a = resp_a.text
    assert "event: status" in body_a
    assert "event: token" in body_a
    assert "event: done" in body_a
    assert "thr-alpha" in body_a

    # Stream message into Thread B
    resp_b = client.post("/api/chat/stream", json={
        "message_id": "stream-msg-b1",
        "rider_id": "R001",
        "text": "2026-09-20 trip T1002 check karo",
        "received_at": "2026-09-22T10:05:00Z",
        "thread_id": "thr-beta",
    })
    assert resp_b.status_code == 200
    assert "thr-beta" in resp_b.text

    # History filtered by thread_id isolates each thread cleanly
    hist_a = client.get("/api/riders/R001/history?thread_id=thr-alpha").json()
    assert len(hist_a["threads"]) == 2
    assert len(hist_a["messages"]) == 2
    assert all(m["thread_id"] == "thr-alpha" for m in hist_a["messages"])
    assert any("T1001" in m["text"] for m in hist_a["messages"])
    assert not any("T1002" in m["text"] for m in hist_a["messages"])

    hist_b = client.get("/api/riders/R001/history?thread_id=thr-beta").json()
    assert len(hist_b["messages"]) == 2
    assert all(m["thread_id"] == "thr-beta" for m in hist_b["messages"])
    assert any("T1002" in m["text"] for m in hist_b["messages"])


def test_two_tier_read_cache_and_write_invalidation(monkeypatch, payswift_server):
    seed_database()
    app_cache.clear()
    app_cache.reset_stats()
    client = TestClient(app)

    # 1. /api/riders MISS -> HIT
    r_miss = client.get("/api/riders")
    assert r_miss.status_code == 200
    assert r_miss.headers.get("X-Cache") == "MISS"

    r_hit = client.get("/api/riders")
    assert r_hit.status_code == 200
    assert r_hit.headers.get("X-Cache") == "HIT"

    # 2. /api/riders/{rider_id}/history MISS -> HIT
    h1 = client.get("/api/riders/R001/history")
    assert h1.status_code == 200
    assert h1.headers.get("X-Cache") == "MISS"

    h2 = client.get("/api/riders/R001/history")
    assert h2.status_code == 200
    assert h2.headers.get("X-Cache") == "HIT"

    # 3. Write invalidation via /api/chat -> next GET is MISS
    monkeypatch.setattr(
        "app.main.process_dispute_message",
        lambda rider_id, message, message_id="", received_at="", llm=None, thread_id=None: "Reply ok",
    )
    chat_resp = client.post("/api/chat", json={
        "message_id": "cache-msg-1",
        "rider_id": "R001",
        "text": "check payout",
        "received_at": "2026-09-22T10:00:00Z",
    })
    assert chat_resp.status_code == 200

    h3 = client.get("/api/riders/R001/history")
    assert h3.status_code == 200
    assert h3.headers.get("X-Cache") == "MISS"
    assert any("check payout" in m["text"] for m in h3.json()["messages"])

    # Warm again -> HIT, then Admin approve invalidates -> MISS
    assert client.get("/api/riders/R001/history").headers.get("X-Cache") == "HIT"

    db = SessionLocal()
    db.add(OpsDispute(
        dispute_id="op-cache01",
        rider_id="R001",
        trip_id="T1001",
        type="approval",
        amount=245.0,
        reason="Over cap",
        status="PENDING",
        created_at="2026-09-22T10:10:00Z",
    ))
    db.commit()
    db.close()

    app_resp = client.post("/api/ops/disputes/op-cache01/approve")
    assert app_resp.status_code == 200
    h4 = client.get("/api/riders/R001/history")
    assert h4.headers.get("X-Cache") == "MISS"
    assert any("op-cache01" in m["text"] for m in h4.json()["messages"])

    # 4. Policy loader caches policy.md and /api/status exposes cache telemetry
    p1 = load_policy_text()
    p2 = load_policy_text()
    assert "25" in p1 and p1 == p2

    st = client.get("/api/status").json()
    assert "cache" in st
    assert st["cache"]["backend"] == "memory"
    assert st["cache"]["hits"] >= 3
    assert st["cache"]["misses"] >= 4
    assert st["cache"]["hit_rate"] > 0

    # 5. SSE stream headers
    stream_resp = client.post("/api/chat/stream", json={
        "message_id": "cache-stream-1",
        "rider_id": "R001",
        "text": "hi",
        "received_at": "2026-09-22T10:15:00Z",
    })
    assert stream_resp.headers.get("Cache-Control") == "no-cache"
    assert stream_resp.headers.get("X-Accel-Buffering") == "no"


def test_settle_owed_and_chat_return_verifiable_citations(monkeypatch, payswift_server):
    from app.db.models import Trip, PayoutLine
    from app.agent.tools import RequestContext, build_tools
    from app.agent.prompts import build_system_prompt

    prompt_txt = build_system_prompt("R003", "2026-09-22", "2026-09-16")
    assert "reply strictly in clear, professional English" in prompt_txt
    assert "Roman-script Hinglish (do NOT use Devanagari)" in prompt_txt
    assert "Hindi (Devanagari script)" in prompt_txt
    assert "`source_table`" in prompt_txt and "`policy_ref`" in prompt_txt

    db = SessionLocal()
    db.merge(Rider(rider_id="R003", name="Imran Khan", email="r003@rider.local", phone="+919800000003", city="Bengaluru"))
    # Expected: (25 + (6 - 2) * 6) * 1.5 = 49 * 1.5 = 73.5 -> 74; Paid: 49; Owed: 25
    db.merge(Trip(trip_id="T926334", rider_id="R003", date="2026-09-20", distance_km_raw=6.0, status="completed", surge_multiplier=1.5))
    db.merge(PayoutLine(line_id="L926334", rider_id="R003", trip_id="T926334", amount=49.0, category="trip", date="2026-09-20"))
    # Also seed 13 completed trips on 2026-09-21 (fully paid trips, unpaid daily incentive)
    for i in range(13):
        tid = f"T_INC_{i:02d}"
        db.merge(Trip(trip_id=tid, rider_id="R003", date="2026-09-21", distance_km_raw=2.0, status="completed", surge_multiplier=1.0))
        db.merge(PayoutLine(line_id=f"L_INC_{i:02d}", rider_id="R003", trip_id=tid, amount=25.0, category="trip", date="2026-09-21"))
    db.commit()
    db.close()

    ctx = RequestContext("R003", "2026-09-22T10:00:00Z", message_id="cit-msg-1")
    tools = build_tools(ctx)
    audit_tool = next(t for t in tools if t.name == "audit_day")
    settle_tool = next(t for t in tools if t.name == "settle_owed")

    audit_out = audit_tool.invoke({"date_query": "2026-09-21"})
    assert "source_table=trips:2026-09-21 (13/12 orders)" in audit_out
    assert "13 orders >= 12 threshold -> ₹150.00" in audit_out
    assert "Policy §3.1 Daily Incentive" in audit_out

    settle_out = settle_tool.invoke({"trip_ids": "T926334"})
    assert "source_table=trips:T926334" in settle_out
    assert "Expected ₹74.00 - Paid ₹49.00 = ₹25.00" in settle_out
    assert "Policy §2.1 Surge Underpayment" in settle_out
    assert "UNSETTLED -> PAID via PaySwift" in settle_out

    # Test /api/chat surfaces citations returned by settle_owed during the turn
    def fake_agent_using_settle(rider_id, message, message_id="", received_at="", llm=None, thread_id=None):
        req_ctx = RequestContext(rider_id, received_at, message_id=message_id)
        req_tools = build_tools(req_ctx)
        st_tool = next(t for t in req_tools if t.name == "settle_owed")
        res = st_tool.invoke({"day": "2026-09-21"})
        return f"21 Sep ke 13 completed orders par ₹150 incentive PaySwift se bhej diya hai. ({res.splitlines()[0]})"

    monkeypatch.setattr("app.main.process_dispute_message", fake_agent_using_settle)
    client = TestClient(app)
    chat_resp = client.post("/api/chat", json={
        "message_id": "cit-chat-21",
        "rider_id": "R003",
        "text": "kal ka incentive nahi mila",
        "received_at": "2026-09-22T10:30:00Z",
    })
    assert chat_resp.status_code == 200
    body = chat_resp.json()
    assert len(body["citations"]) == 1
    cit = body["citations"][0]
    assert cit["source_table"] == "trips:2026-09-21 (13/12 orders)"
    assert cit["calculation"] == "13 orders >= 12 threshold -> ₹150.00"
    assert cit["policy_ref"] == "Policy §3.1 Daily Incentive"
    assert cit["ledger_status"].startswith("UNSETTLED -> ")

    hist = client.get("/api/riders/R003/history").json()
    assert any(
        p.get("citation") and p["citation"].get("source_table") == "trips:T926334"
        for p in hist["payouts"]
    )
    ui_html = client.get("/ui/").text
    assert "c.policy_ref" in ui_html and "c.calculation" in ui_html and "c.ledger_status" in ui_html
    assert "reset-demo-btn" in ui_html and "/api/demo/reset" in ui_html


def test_demo_reset_endpoint_clears_runtime_and_preserves_base_dataset(monkeypatch):
    from app.db.models import Trip, PayoutLine, ConversationMessage, TraceStep

    seed_database()
    db = SessionLocal()
    db.add(Settlement(
        key="trip:T926334",
        rider_id="R003",
        kind="underpaid",
        amount=25,
        channel="autopay",
        status="paid",
        ref="PS-DEMO1",
        paid_on="2026-09-22",
        created_at="2026-09-22T10:00:00Z",
    ))
    db.add(OpsDispute(
        dispute_id="op-demo1",
        rider_id="R016",
        trip_id=None,
        type="approval",
        amount=425.0,
        reason="Over cap",
        status="PENDING",
        created_at="2026-09-22T10:00:00Z",
    ))
    db.add(ConversationMessage(
        message_id="msg-demo-1",
        thread_id="default",
        rider_id="R003",
        sender="rider",
        text="check",
        created_at="2026-09-22T10:00:00Z",
        reply_text="ok",
    ))
    db.add(TraceStep(
        rider_id="R003",
        at="2026-09-22T10:00:00Z",
        type="tool_call",
        name="settle_owed",
        input="{}",
        output="PAID",
    ))
    db.commit()
    db.close()

    client = TestClient(app)
    monkeypatch.setenv("OPS_API_KEY", "demo-ops-secret")
    assert client.post("/api/demo/reset").status_code == 401

    resp = client.post("/api/demo/reset", headers={"X-Ops-Key": "demo-ops-secret"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "reset"

    db = SessionLocal()
    try:
        assert db.query(Settlement).count() == 0
        assert db.query(OpsDispute).count() == 0
        assert db.query(ConversationMessage).count() == 0
        assert db.query(TraceStep).count() == 0
        assert db.query(Rider).count() == 40
        assert db.query(Trip).count() > 1000
        assert db.query(PayoutLine).count() > 1000
    finally:
        db.close()


def test_policy_config_endpoint_and_dynamic_cap(monkeypatch):
    from app.agent.calculator import Finding
    import app.agent.settlement as settlement_mod

    seed_database()
    client = TestClient(app)
    monkeypatch.setenv("OPS_API_KEY", "policy-secret")

    get_resp = client.get("/api/ops/policy", headers={"X-Ops-Key": "policy-secret"})
    assert get_resp.status_code == 200
    assert get_resp.json()["auto_payout_cap_inr"] == 200.0

    # Missing or invalid X-Ops-Key rejected
    assert client.patch("/api/ops/policy", json={"auto_payout_cap_inr": 100.0}).status_code == 401

    patch_resp = client.patch(
        "/api/ops/policy",
        json={"auto_payout_cap_inr": 100.0},
        headers={"X-Ops-Key": "policy-secret"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["auto_payout_cap_inr"] == 100.0

    # Dynamic cap (₹100) queues ₹150 finding for Ops approval instead of auto-paying
    monkeypatch.setattr(settlement_mod, "record_trace", lambda *a, **kw: None)
    result = settlement_mod.settle(
        "R003",
        [Finding(key="trip:T_CAP_TEST", trip_id="T_CAP_TEST", kind="underpaid", amount=150, description="Cap test", date="2026-09-22")],
        "2026-09-22",
    )
    assert result["result"] == "QUEUED"

    # Restore default cap
    restore_resp = client.patch(
        "/api/ops/policy",
        json={"auto_payout_cap_inr": 200.0},
        headers={"X-Ops-Key": "policy-secret"},
    )
    assert restore_resp.status_code == 200
    assert restore_resp.json()["auto_payout_cap_inr"] == 200.0


def test_distributed_redis_cache_disables_local_memory_and_publishes(monkeypatch):
    import sys
    import types
    from app.cache import TwoTierCache

    class FakeRedis:
        def __init__(self):
            self.store = {}
            self.published = []

        def ping(self):
            return True

        def get(self, key):
            return self.store.get(key)

        def setex(self, key, ttl, value):
            self.store[key] = value

        def delete(self, *keys):
            for k in keys:
                self.store.pop(k, None)

        def scan_iter(self, match="*"):
            prefix = match.rstrip("*")
            return [k for k in list(self.store.keys()) if k.startswith(prefix)]

        def publish(self, channel, message):
            self.published.append((channel, message))
            return 1

    fake_redis = FakeRedis()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *a, **kw: fake_redis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)
    monkeypatch.setenv("REDIS_URL", "redis://fake:6379/0")

    cache = TwoTierCache(maxsize=128)
    cache._memory.set("dispute_cache:stale", "1", 60)
    cache.set_json("dispute_cache:rider_history:R003:default", {"ok": True}, ttl_seconds=15)

    assert len(cache._memory._store) == 0  # Local TTLCache cleared & write path disabled in distributed Redis mode
    assert cache.get_json("dispute_cache:rider_history:R003:default") == {"ok": True}
    assert cache.stats()["local_cache_writes_disabled"] is True

    cache.delete_prefix("dispute_cache:rider_history:R003:")
    assert "dispute_cache:rider_history:R003:default" not in fake_redis.store
    assert any(
        ch == TwoTierCache.INVALIDATION_CHANNEL and "dispute_cache:rider_history:R003:" in msg
        for ch, msg in fake_redis.published
    )

    cache.delete("dispute_cache:active_policy")
    assert any(
        ch == TwoTierCache.INVALIDATION_CHANNEL and "dispute_cache:active_policy" in msg
        for ch, msg in fake_redis.published
    )


def test_rider_jwt_auth_and_idor_enforcement(monkeypatch):
    seed_database()
    monkeypatch.setenv("DEMO_AUTH_BYPASS", "0")
    monkeypatch.setenv("JWT_SECRET", "unit-test-hmac-secret-32chars")
    client = TestClient(app)

    # Unauthenticated history access blocked when DEMO_AUTH_BYPASS=0
    assert client.get("/api/riders/R003/history").status_code == 401

    # Derived @rider.local fallback email must NOT authenticate when DEMO_AUTH_BYPASS=0
    derived_login = client.post("/api/auth/login", json={"identifier": "r003@rider.local"})
    assert derived_login.status_code in (401, 404)

    # Valid rider_id issues signed bearer JWT
    login_resp = client.post("/api/auth/login", json={"identifier": "R003"})
    assert login_resp.status_code == 200
    token_data = login_resp.json()
    assert token_data["token_type"] == "bearer"
    token = token_data["access_token"]

    # Own history permitted
    own_resp = client.get("/api/riders/R003/history", headers={"Authorization": f"Bearer {token}"})
    assert own_resp.status_code == 200
    assert own_resp.json()["rider"]["rider_id"] == "R003"

    # Cross-rider IDOR attempt rejected (403)
    idor_history = client.get("/api/riders/R002/history", headers={"Authorization": f"Bearer {token}"})
    assert idor_history.status_code == 403

    idor_chat = client.post(
        "/api/chat",
        json={"message_id": "m-idor-1", "rider_id": "R002", "text": "hi", "received_at": "2026-09-22T10:00:00Z"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert idor_chat.status_code == 403

    idor_stream = client.post(
        "/api/chat/stream",
        json={"message_id": "m-idor-2", "rider_id": "R002", "text": "hi", "received_at": "2026-09-22T10:00:00Z"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert idor_stream.status_code == 403
