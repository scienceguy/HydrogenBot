"""Focused test for outbox retry-claim fix (mark_outbox_dead retry branch)."""
import time
from datetime import datetime, timezone, timedelta

import pytest

from local_db import LocalDB


def _db(tmp_path):
    return LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)


def test_mark_outbox_dead_retry_sets_pending_and_claimable(tmp_path):
    db = _db(tmp_path)
    row_id = db.insert_outbox_event("settlement", "{}", "critical", "kalshi", "dry", "s1")

    # Claim it (status -> sending)
    rows = db.claim_pending_outbox_events(limit=10, lane="critical")
    assert len(rows) == 1
    assert rows[0]["id"] == row_id
    conn = db._get_conn()
    with db._lock:
        status = conn.execute("SELECT status FROM event_outbox WHERE id = ?", (row_id,)).fetchone()[0]
    assert status == "sending"

    # First failure -> retry branch: status should be pending, attempts=1
    db.mark_outbox_dead(row_id, "err", max_attempts=10)
    with db._lock:
        status, attempts = conn.execute(
            "SELECT status, attempts FROM event_outbox WHERE id = ?", (row_id,)).fetchone()
    assert status == "pending"
    assert attempts == 1

    # Advance next_attempt_at to the past -> claim should return it
    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    with db._lock:
        conn.execute("UPDATE event_outbox SET next_attempt_at = ? WHERE id = ?", (past, row_id))
        conn.commit()
    claimed = db.claim_pending_outbox_events(limit=10, lane="critical")
    assert len(claimed) == 1
    assert claimed[0]["id"] == row_id


def test_mark_outbox_dead_max_attempts_moves_to_dead(tmp_path):
    db = _db(tmp_path)
    row_id = db.insert_outbox_event("settlement", "{}", "critical", "kalshi", "dry", "s2")
    db.claim_pending_outbox_events(limit=10, lane="critical")
    # Drive to max_attempts (10 calls with max_attempts=10)
    for _ in range(10):
        db.mark_outbox_dead(row_id, "err", max_attempts=10)
    with db._lock:
        conn = db._get_conn()
        status, attempts = conn.execute(
            "SELECT status, attempts FROM event_outbox WHERE id = ?", (row_id,)).fetchone()
    assert status == "dead"
    assert attempts == 10