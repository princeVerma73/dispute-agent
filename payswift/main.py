"""
payswift/main.py — Standalone PaySwift payout sandbox HTTP service.

Mirrors tests/fake_payswift.py on port 8081:
- POST /v1/payouts with Idempotency-Key deduplication
- GET /v1/payouts (supports optional ?rider_id= filter)
- GET /health liveness check
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class _PaySwiftState:
    def __init__(self):
        self.lock = threading.Lock()
        self.payouts = []
        self.idempotency_records = {}


class PaySwiftHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(f"[PaySwift] {self.address_string()} - {format % args}", flush=True)

    def _send_json(self, status_code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok", "service": "payswift"})
            return

        if parsed.path == "/v1/payouts":
            query = parse_qs(parsed.query)
            rider_filter = query.get("rider_id", [None])[0]
            with self.server.state.lock:
                payouts = list(self.server.state.payouts)
            if rider_filter:
                payouts = [p for p in payouts if p.get("rider_id") == rider_filter]
            self._send_json(200, {"data": payouts})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/v1/payouts":
            self._send_json(404, {"error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length)
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        rider_id = body.get("rider_id")
        amount = body.get("amount")
        if not rider_id or not isinstance(amount, int) or amount <= 0:
            self._send_json(400, {"error": "rider_id and positive integer amount are required"})
            return

        idempotency_key = self.headers.get("Idempotency-Key", "").strip()

        with self.server.state.lock:
            if idempotency_key and idempotency_key in self.server.state.idempotency_records:
                cached = self.server.state.idempotency_records[idempotency_key]
                self._send_json(200, cached)
                return

            payout_id = f"PS-{len(self.server.state.payouts) + 1:04d}"
            record = {
                "payout_id": payout_id,
                "rider_id": rider_id,
                "amount": amount,
                "reference": body.get("reference"),
                "idempotency_key": idempotency_key,
            }
            self.server.state.payouts.append(record)
            resp = {"status": "success", "payout_id": payout_id}
            if idempotency_key:
                self.server.state.idempotency_records[idempotency_key] = resp

        self._send_json(200, resp)


_BG_SERVER = None
_BG_LOCK = threading.Lock()


def start_payswift_background(host: str = "127.0.0.1", port: int = 8081) -> None:
    """Start the PaySwift sandbox HTTP server once in a daemon thread."""
    global _BG_SERVER
    with _BG_LOCK:
        if _BG_SERVER is not None:
            return
        server = ThreadingHTTPServer((host, port), PaySwiftHandler)
        server.state = _PaySwiftState()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        _BG_SERVER = server
        print(f"PaySwift sandbox started in background on http://{host}:{port}", flush=True)


def run_server():
    host = os.environ.get("PAYSWIFT_HOST", "0.0.0.0")
    port = int(os.environ.get("PAYSWIFT_PORT", "8081"))
    server = ThreadingHTTPServer((host, port), PaySwiftHandler)
    server.state = _PaySwiftState()
    print(f"PaySwift sandbox listening on http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    run_server()
