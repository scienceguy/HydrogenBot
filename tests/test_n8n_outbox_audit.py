"""Audit tests for n8n_client.py - deterministic event_id and signed-retry nonce.

Covers the two Wave-1 audit fixes:
- execute_webhook honors data["event_id"] (deterministic key from events.make_event)
  instead of always inserting a fresh uuid, so duplicate emits reuse one outbox row.
- _execute_webhook_signed regenerates timestamp/nonce/body/signature/headers INSIDE
  the retry loop so retries carry a fresh nonce and stay inside the freshness window.
"""
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import local_db
import n8n_client
import n8n_webhook_auth
import pytest
import requests


def _db(tmp_path):
    return local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)


class _OkHandler(BaseHTTPRequestHandler):
    hits = []
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).hits.append((self.path, dict(self.headers)))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ── item 1: deterministic event_id is honored ──────────────────────────────

def test_execute_webhook_reuses_deterministic_event_id(monkeypatch, tmp_path):
    """Two execute_webhook calls with the same data event_id -> one outbox row."""
    db = _db(tmp_path)
    monkeypatch.setattr(local_db, "get_local_db", lambda: db)
    monkeypatch.setattr(n8n_client, "_start_outbox_sender", lambda: None)
    client = n8n_client.N8nClient()
    data = {
        "event_id": "evt-deterministic",
        "type": "settlement",
        "venue": "kalshi",
        "mode": "dry",
        "payload": {"pnl": 1},
    }
    client.execute_webhook("settlement", dict(data), fire_and_forget=True)
    client.execute_webhook("settlement", dict(data), fire_and_forget=True)
    rows = db.get_pending_outbox_events(limit=100)
    dup = [r for r in rows if r["event_id"] == "evt-deterministic"]
    assert len(dup) == 1, f"expected one durable row, got {len(dup)}"


# ── item 2: signed retry regenerates nonce per attempt ─────────────────────

def _fresh_limiter(monkeypatch):
    class _FakeLimiter:
        def acquire(self, *a, **k):
            return None
    monkeypatch.setattr(n8n_client.rate_limit, "default_limiter", lambda: _FakeLimiter())


def _sequential_responder(monkeypatch, client, statuses):
    """Make the session return statuses in order, capturing headers per call."""
    calls = []
    seq = {"i": 0}

    class _Resp:
        def __init__(self, status):
            self.status_code = status
            self.text = "{}"
            self.content = b"{}"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

        def json(self):
            return {}

    def fake_request(method, url, data=None, headers=None, timeout=None):
        calls.append({"headers": dict(headers or {}), "body": data})
        seq["i"] += 1
        return _Resp(statuses[min(seq["i"] - 1, len(statuses) - 1)])

    monkeypatch.setattr(client._webhook_session, "request", fake_request)
    return calls


def test_signed_retry_regenerates_nonce_and_fresh_signature(monkeypatch, tmp_path):
    """First attempt 5xx, second succeeds: two requests, different nonces,
    each signature verifies against its own timestamp/nonce/body (fresh)."""
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "n8n-audit-test-secret")
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    _fresh_limiter(monkeypatch)
    client = n8n_client.N8nClient(base_url="http://127.0.0.1:9")
    calls = _sequential_responder(monkeypatch, client, [500, 200])
    data = {"type": "risk.halt", "venue": "kalshi", "mode": "dry", "reason": "x"}
    client._execute_webhook_signed("risk.halt", dict(data), max_retries=2)
    assert len(calls) == 2, f"expected 2 attempts, got {len(calls)}"
    n1 = calls[0]["headers"]["X-Superbot-Nonce"]
    n2 = calls[1]["headers"]["X-Superbot-Nonce"]
    assert n1 != n2, "retry must carry a fresh nonce"
    # Each signature must verify over its own timestamp/nonce/body (freshness).
    for call in calls:
        h = call["headers"]
        body = call["body"]
        if isinstance(body, str):
            body_bytes = body.encode("utf-8")
        else:
            body_bytes = body
        expected = n8n_webhook_auth.sign_body(
            h["X-Superbot-Timestamp"], h["X-Superbot-Nonce"],
            body_bytes.decode("utf-8") if isinstance(body_bytes, bytes) else body_bytes,
        )
        assert h["X-Superbot-Signature"] == expected
        # timestamp within the last minute (freshness window)
        assert abs(time.time() * 1000 - int(h["X-Superbot-Timestamp"])) < 60_000
