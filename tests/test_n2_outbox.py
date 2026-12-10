"""Tests for N2 — persistent outbox, priority lanes, short timeouts.

Spec acceptance:
- With a hung fake n8n, a critical event is still delivered (attempted) within
  its timeout — the sender never hangs past the lane's bound.
- The telemetry lane stays bounded and counts drops.
- Killing and restarting the process replays undelivered critical events
  exactly once (idempotent event_id).
- Delivery is retried with backoff (with jitter) and stops after the circuit
  opens.

All fakes are local HTTP servers or tmp-path SQLite; never --live, never a
real n8n.
"""
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import local_db
import pytest

import config
import n8n_client
from n8n_client import (
    _deliver_outbox_row,
    _drain_telemetry,
    _enqueue_telemetry,
    _outbox_breaker,
    outbox_metrics,
)


def _db(tmp_path):
    from local_db import LocalDB
    return LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)


def _row(rid=1, event_id="evt-n2", type_="risk.halt", cls="critical",
         payload='{"reason": "test"}'):
    return {"id": rid, "event_id": event_id, "type": type_, "delivery_class": cls,
            "payload_json": payload, "venue": "kalshi", "mode": "dry",
            "created_at": "2026-11-17 00:00:00", "attempts": 0,
            "next_attempt_at": "2026-11-17 00:00:00", "last_error": None,
            "status": "pending"}


class _OkHandler(BaseHTTPRequestHandler):
    hits: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).hits.append(self.path)
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _HungHandler(BaseHTTPRequestHandler):
    """Accepts the connection, never answers within the test's timeout."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        time.sleep(30)

    def log_message(self, *args):
        pass


def _patch_base_url(monkeypatch, server):
    """Point _deliver_outbox_row's N8nClient() at a local fake server.

    DEFAULT_BASE_URL is a def-time default, so patching the module attribute
    would not reach the constructor; patch the name instead.
    """
    url = f"http://127.0.0.1:{server.server_address[1]}"
    real = n8n_client.N8nClient
    monkeypatch.setattr(n8n_client, "N8nClient",
                        lambda *a, **k: real(base_url=url, *a, **k))
    # I7: _deliver_outbox_row reuses the module singleton, so drop any cached
    # client built against the real base URL.
    monkeypatch.setattr(n8n_client, "_client", None)


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture(autouse=True)
def _reset_breaker_and_telemetry(monkeypatch):
    # conftest pins SUPERBOT_WEBHOOK_SECRET="" so nothing ever signs against a
    # real service; here every receiver is a local fake, so give the signer a
    # deterministic test secret.
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "n2-test-secret")
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    old = (_outbox_breaker._consecutive_failures, _outbox_breaker._opened_at)
    # Prevent background outbox senders from running during tests — they are
    # daemon threads with no clean shutdown, and they poll the main database
    # which would interfere with test isolation (delivering events to the
    # patched test server). Patch the starter and the started flag.
    monkeypatch.setattr(n8n_client, "_start_outbox_sender", lambda: None)
    monkeypatch.setattr(n8n_client, "_outbox_sender_started", True)
    yield
    _outbox_breaker._consecutive_failures, _outbox_breaker._opened_at = old
    n8n_client._telemetry_pending.clear()


# ── hung n8n: critical attempt stays within its timeout ──────────────────

def test_critical_delivery_attempt_bounded_on_hung_n8n(monkeypatch, tmp_path):
    monkeypatch.setitem(n8n_client._LANE_TIMEOUTS, "critical", (0.2, 0.3))
    hung = _serve(_HungHandler)
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{"reason": "x"}', "critical",
                                 "kalshi", "dry", "evt-hung")
    row = db.get_pending_outbox_events(limit=1, lane="critical")[0]
    _patch_base_url(monkeypatch, hung)
    try:
        start = time.time()
        _deliver_outbox_row(db, row)
        elapsed = time.time() - start
    finally:
        hung.shutdown()
    assert elapsed < 5.0, f"critical attempt blocked {elapsed:.1f}s on a hung n8n"
    # a failed critical event is rescheduled (pending), never silently dropped
    # — next_attempt_at is in the future so it won't reappear as due yet.
    conn = db._get_conn()
    with db._lock:
        status, attempts = conn.execute(
            "SELECT status, attempts FROM event_outbox WHERE event_id = ?",
            ("evt-hung",)).fetchone()
    assert status == "pending"
    assert attempts == 1


def test_critical_delivery_succeeds_when_n8n_responds(monkeypatch, tmp_path):
    ok = _serve(_OkHandler)
    _OkHandler.hits = []
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{"reason": "x"}', "critical",
                           "kalshi", "dry", "evt-ok")
    row = db.get_pending_outbox_events(limit=1, lane="critical")[0]
    _patch_base_url(monkeypatch, ok)
    try:
        _deliver_outbox_row(db, row)
    finally:
        ok.shutdown()
    assert db.get_pending_outbox_events(limit=10) == []
    stats = db.get_outbox_stats()
    assert stats.get("sent:critical") == 1


def test_legacy_sync_lag_row_remains_drainable(monkeypatch, tmp_path):
    """Removing the producer must not strand rows already in the outbox."""
    ok = _serve(_OkHandler)
    _OkHandler.hits = []
    db = _db(tmp_path)
    db.insert_outbox_event(
        "sync.lag", '{"unsynced_count": 5}', "telemetry", "kalshi", "dry",
        "evt-legacy-sync-lag", webhook_path="superbot-monitor")
    row = db.get_pending_outbox_events(limit=1, lane="telemetry")[0]
    _patch_base_url(monkeypatch, ok)
    try:
        _deliver_outbox_row(db, row)
    finally:
        ok.shutdown()
    assert _OkHandler.hits == ["/webhook/superbot-monitor"]
    assert db.get_pending_outbox_events(limit=10, lane="telemetry") == []


# ── restart replays undelivered critical events exactly once ─────────────

def test_restart_replays_undelivered_critical_exactly_once(monkeypatch, tmp_path):
    ok = _serve(_OkHandler)
    _OkHandler.hits = []
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{"reason": "x"}', "critical",
                           "kalshi", "dry", "evt-once")
    _patch_base_url(monkeypatch, ok)
    try:
        row = db.get_pending_outbox_events(limit=10, lane="critical")[0]
        _deliver_outbox_row(db, row)   # first life: deliver
        row2 = db.get_pending_outbox_events(limit=10, lane="critical")
        assert row2 == []              # second life (restart): nothing to replay
    finally:
        ok.shutdown()
    # exactly one HTTP POST hit the webhook
    assert _OkHandler.hits == ["/webhook/risk.halt"]


def test_event_id_is_unique_so_replay_cannot_double_insert(tmp_path):
    db = _db(tmp_path)
    first = db.insert_outbox_event("settlement", '{"pnl": 1}', "normal",
                                   "kalshi", "dry", "evt-dup")
    second = db.insert_outbox_event("settlement", '{"pnl": 1}', "normal",
                                    "kalshi", "dry", "evt-dup")
    # UNIQUE(event_id) no longer silently drops the replay — instead the
    # existing rowid is returned so the event stays durably recorded.
    # The event IS durable: both inserts succeed (the second returns the
    # existing rowid), and only one row exists in the DB.
    assert first is not None
    assert second is not None  # duplicate event_id: returns existing rowid
    # Verify only one row exists with this event_id (no duplicate rows)
    rows = db.get_pending_outbox_events(limit=100)
    dup_rows = [r for r in rows if r["event_id"] == "evt-dup"]
    assert len(dup_rows) == 1  # single durable row, not doubled


# ── backoff with jitter ──────────────────────────────────────────────────

def test_failed_delivery_backs_off_and_eventually_deads(monkeypatch, tmp_path):
    monkeypatch.setitem(n8n_client._LANE_TIMEOUTS, "critical", (0.1, 0.2))
    monkeypatch.setattr(n8n_client, "MAX_OUTBOX_ATTEMPTS", 2)
    hung = _serve(_HungHandler)
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{"reason": "x"}', "critical",
                           "kalshi", "dry", "evt-backoff")
    _patch_base_url(monkeypatch, hung)
    try:
        row = db.get_pending_outbox_events(limit=1, lane="critical")[0]
        _deliver_outbox_row(db, row)   # attempt 1 -> attempts=1, future retry
        import datetime as _dt
        conn = db._get_conn()
        with db._lock:
            status, attempts, next_at = conn.execute(
                "SELECT status, attempts, next_attempt_at FROM event_outbox WHERE event_id = ?",
                ("evt-backoff",)).fetchone()
        assert status == "pending"
        assert attempts == 1
        parsed = _dt.datetime.fromisoformat(next_at)
        assert parsed > _dt.datetime.now(_dt.timezone.utc), "retry not pushed into the future"
        # fast-forward: pretend the retry is due and attempt again -> dead
        with db._lock:
            conn.execute("UPDATE event_outbox SET next_attempt_at = ? WHERE event_id = ?",
                         ("2020-01-01T00:00:00+00:00", "evt-backoff"))
            conn.commit()
        row = db.get_pending_outbox_events(limit=1, lane="critical")[0]
        _deliver_outbox_row(db, row)
        with db._lock:
            status, attempts = conn.execute(
                "SELECT status, attempts FROM event_outbox WHERE event_id = ?",
                ("evt-backoff",)).fetchone()
        assert status == "dead"
        assert attempts == 2
    finally:
        hung.shutdown()


# ── circuit breaker opens after consecutive failures ─────────────────────

def test_circuit_breaker_opens_and_closes():
    breaker = n8n_client._CircuitBreaker(threshold=3, cooldown_s=60.0)
    assert breaker.allow() is True
    for _ in range(3):
        breaker.record_failure()
    assert breaker.allow() is False
    assert breaker.is_open is True
    breaker.record_success()
    assert breaker.allow() is True


def test_circuit_breaker_reopens_after_cooldown_if_still_failing():
    breaker = n8n_client._CircuitBreaker(threshold=2, cooldown_s=60.0)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.allow() is False
    # simulate the cooldown expiring
    breaker._opened_at = time.time() - 61.0
    assert breaker.allow() is True
    # still failing: the breaker opens again on the next strike
    breaker.record_failure()
    assert breaker.allow() is False


# ── telemetry lane: coalesced, bounded, drop-oldest counted ──────────────

def test_telemetry_coalesces_latest_per_key():
    n8n_client._telemetry_pending.clear()
    item1 = ("client-a", "superbot.monitor", {"state": "idle", "venue": "kalshi"}, "POST")
    item2 = ("client-b", "superbot.monitor", {"state": "halted", "venue": "kalshi"}, "POST")
    _enqueue_telemetry("superbot.monitor|kalshi", item1)
    _enqueue_telemetry("superbot.monitor|kalshi", item2)
    pending = list(n8n_client._telemetry_pending.values())
    assert len(pending) == 1
    assert pending[0][2]["state"] == "halted"


def test_telemetry_bounded_drop_oldest_counts_drops():
    n8n_client._telemetry_pending.clear()
    before = n8n_client._telemetry_dropped_get()
    q = n8n_client.MAX_TELEMETRY_QUEUE
    for i in range(q):
        _enqueue_telemetry(f"k{i}|v", ("c", "superbot.monitor", {"n": i}, "POST"))
    assert len(n8n_client._telemetry_pending) == q
    _enqueue_telemetry("overflow|v", ("c", "superbot.monitor", {"n": -1}, "POST"))
    assert len(n8n_client._telemetry_pending) == q
    assert "k0|v" not in n8n_client._telemetry_pending  # oldest evicted
    assert n8n_client._telemetry_dropped_get() == before + 1  # drop counted


def test_drain_telemetry_empties_pending(monkeypatch):
    n8n_client._telemetry_pending.clear()
    fired = []

    class _FakeClient:
        def _execute_webhook_signed(self, path, data, method, timeout, retries):
            fired.append((path, data))

    _enqueue_telemetry("a|v", (_FakeClient(), "pa", {"x": 1}, "POST"))
    _enqueue_telemetry("b|v", (_FakeClient(), "pb", {"y": 2}, "POST"))
    assert _drain_telemetry() == 2
    assert len(n8n_client._telemetry_pending) == 0
    assert [p for p, _ in fired] == ["pa", "pb"]


# ── metrics export ───────────────────────────────────────────────────────

def test_outbox_metrics_export_keys(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{"reason": "x"}', "critical",
                           "kalshi", "dry", "evt-metrics")
    monkeypatch.setattr("local_db.get_local_db", lambda: db)
    metrics = outbox_metrics()
    for key in ("outbox_depth", "oldest_undelivered_age_s", "dropped_total"):
        assert key in metrics
    assert isinstance(metrics["outbox_depth"], int)
    assert isinstance(metrics["dropped_total"], int)


def test_lane_filter_returns_only_that_lane(tmp_path):
    db = _db(tmp_path)
    db.insert_outbox_event("risk.halt", '{}', "critical", "kalshi", "dry", "c1")
    db.insert_outbox_event("settlement", '{}', "normal", "kalshi", "dry", "n1")
    normal = db.get_pending_outbox_events(limit=10, lane="normal")
    critical = db.get_pending_outbox_events(limit=10, lane="critical")
    assert [r["event_id"] for r in normal] == ["n1"]
    assert [r["event_id"] for r in critical] == ["c1"]


def _open_stale_outbox_snapshot(db, row_id):
    """Hold a read snapshot, then commit an independent outbox write."""
    conn = db._get_conn()
    conn.execute("BEGIN")
    conn.execute(
        "SELECT status FROM event_outbox WHERE id = ?", (row_id,)
    ).fetchone()
    writer = sqlite3.connect(db.db_path)
    try:
        writer.execute(
            "UPDATE event_outbox SET last_error = 'concurrent' WHERE id = ?",
            (row_id,),
        )
        writer.commit()
    finally:
        writer.close()
    return conn


def test_claim_recovers_from_stale_snapshot(tmp_path):
    """A failed read-to-write upgrade must not poison later outbox claims."""
    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "stale-claim"
    )
    conn = _open_stale_outbox_snapshot(db, row_id)

    rows = db.claim_pending_outbox_events(limit=1, lane="critical")

    assert [row["id"] for row in rows] == [row_id]
    assert not conn.in_transaction
    assert db.claim_pending_outbox_events(limit=1, lane="critical") == []
    check = sqlite3.connect(db.db_path)
    try:
        status = check.execute(
            "SELECT status FROM event_outbox WHERE id = ?", (row_id,)
        ).fetchone()[0]
    finally:
        check.close()
    assert status == "sending"


def test_mark_sent_recovers_from_stale_snapshot(tmp_path):
    """A concurrent commit must not strand a delivered row in sending."""
    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "stale-sent"
    )
    conn = _open_stale_outbox_snapshot(db, row_id)

    assert db.mark_outbox_sent(row_id)
    assert not conn.in_transaction
    check = sqlite3.connect(db.db_path)
    try:
        status, delivered_at = check.execute(
            "SELECT status, delivered_at FROM event_outbox WHERE id = ?",
            (row_id,),
        ).fetchone()
    finally:
        check.close()
    assert status == "sent"
    assert delivered_at


def test_outbox_write_retries_sqlite_busy(tmp_path):
    """A generic SQLITE_BUSY from a competing writer is retryable too."""
    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "busy-claim"
    )
    conn = db._get_conn()
    conn.execute("PRAGMA busy_timeout=0")
    blocker = sqlite3.connect(db.db_path)
    blocker.execute("BEGIN IMMEDIATE")

    class UnlockOnRollback:
        def execute(self, sql, params=()):
            return conn.execute(sql, params)

        def commit(self):
            return conn.commit()

        def rollback(self):
            blocker.rollback()
            return conn.rollback()

    try:
        rows = db._execute_outbox_write(
            UnlockOnRollback(),
            "UPDATE event_outbox SET status = 'sending' WHERE id = ? RETURNING id",
            (row_id,),
        )
    finally:
        if blocker.in_transaction:
            blocker.rollback()
        blocker.close()

    assert [tuple(row) for row in rows] == [(row_id,)]
    assert conn.execute(
        "SELECT status FROM event_outbox WHERE id = ?", (row_id,)
    ).fetchone()[0] == "sending"


def test_outbox_write_retries_beyond_the_second_attempt():
    """A lock that clears only after three failures must still succeed."""
    import sqlite3

    class FlakyConn:
        def __init__(self):
            self.calls = 0

        def execute(self, sql, params=()):
            self.calls += 1
            if self.calls < 4:
                err = sqlite3.OperationalError("database is locked")
                err.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise err
            return self

        def fetchall(self):
            return [(1,)]

        def commit(self):
            pass

        def rollback(self):
            pass

    conn = FlakyConn()
    assert local_db.LocalDB._execute_outbox_write(conn, "UPDATE x", ()) == [(1,)]
    assert conn.calls == 4


def test_outbox_write_takes_the_write_lock_before_writing(tmp_path):
    """The claim write must BEGIN IMMEDIATE, not upgrade a read snapshot."""
    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "begin-immediate"
    )
    conn = db._get_conn()
    seen: list = []
    conn.set_trace_callback(seen.append)
    try:
        rows = db._execute_outbox_write(
            conn,
            "UPDATE event_outbox SET status = 'sending' "
            "WHERE id = ? RETURNING id",
            (row_id,),
        )
    finally:
        conn.set_trace_callback(None)
    assert [tuple(r) for r in rows] == [(row_id,)]
    stmts = [s.strip().upper() for s in seen if s.strip()]
    assert stmts[0] == "BEGIN IMMEDIATE"
    assert stmts[1].startswith("UPDATE EVENT_OUTBOX")
    assert stmts[-1] == "COMMIT"
    assert not conn.in_transaction


def test_claim_waits_out_a_held_write_lock_without_stranding_rows(tmp_path):
    """A competing writer must not strand or double-deliver claimed rows."""
    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "locked-claim"
    )
    blocker = sqlite3.connect(db.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    conn = db._get_conn()
    # Keep the unit test fast: production keeps the 30s busy_timeout, this
    # only shrinks the per-attempt wait so the retry budget is exercised.
    conn.execute("PRAGMA busy_timeout=50")
    try:
        assert db.claim_pending_outbox_events(limit=5, lane="critical") == []
        status, claimed_at = conn.execute(
            "SELECT status, claimed_at FROM event_outbox WHERE id = ?",
            (row_id,),
        ).fetchone()
        assert status == "pending"
        assert claimed_at == ""
        assert not conn.in_transaction
    finally:
        blocker.rollback()
        blocker.close()
    # The row stays claimable once the lock clears (no poisoning).
    rows = db.claim_pending_outbox_events(limit=5, lane="critical")
    assert [r["id"] for r in rows] == [row_id]


def test_claim_reclaims_a_row_stranded_in_sending(tmp_path):
    """A claim that was never finalised (crash mid-delivery) is reclaimable."""
    import datetime

    db = _db(tmp_path)
    row_id = db.insert_outbox_event(
        "risk.halt", '{}', "critical", "kalshi", "dry", "stranded-claim"
    )
    assert [r["id"] for r in db.claim_pending_outbox_events(
        limit=1, lane="critical")] == [row_id]
    # A fresh claim is never handed to a second sender.
    assert db.claim_pending_outbox_events(limit=1, lane="critical") == []
    stale_at = (datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(minutes=10)).isoformat()
    conn = db._get_conn()
    conn.execute(
        "UPDATE event_outbox SET claimed_at = ? WHERE id = ?", (stale_at, row_id)
    )
    conn.commit()
    again = db.claim_pending_outbox_events(limit=1, lane="critical")
    assert [r["id"] for r in again] == [row_id]
