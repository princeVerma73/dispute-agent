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
