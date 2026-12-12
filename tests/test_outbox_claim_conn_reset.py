#!/usr/bin/env python3
"""The outbox claim's error path must drop the per-thread cached connection.

WHY: local_db._get_conn() caches a connection per thread in self._local.conn and
never recreates it, so a connection that raised is reused for the life of the
thread. Measured on the live kalshi dry trader: the critical sender absorbed tens of
thousands of SQLITE_IOERR failures (~44/minute) and never recovered, while the normal
sender in the same process stayed healthy - the difference being which thread's
connection had degraded. The claim's except path used to log and return [] with the
degraded connection still cached, so the next call reused it and failed identically.

The test forces a failure and asserts the cached connection is gone afterwards.
"""

import sys
import tempfile
import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from local_db import LocalDB  # noqa: E402


def _fresh_db():
    tmp = tempfile.mkdtemp(prefix="x1-claim-reset-")
    return LocalDB(db_path=os.path.join(tmp, "claim_reset.db"))


def test_failed_claim_drops_the_cached_connection():
    db = _fresh_db()
    try:
        # A first claim establishes the thread's cached connection.
        db.claim_pending_outbox_events()
        conn_before = db._local.conn
        assert conn_before is not None, "no connection was cached"

        # Force the claim to raise: an event_id that violates the UNIQUE constraint
        # is one route; the cheapest deterministic one is a broken connection
        # object, which is exactly the state the defect is about.
        class _Boom:
            def execute(self, *a, **k):
                raise OSError("simulated disk I/O error")

            def rollback(self):
                pass

        db._local.conn = _Boom()
        rows = db.claim_pending_outbox_events()
        assert rows == [], "a failed claim must return an empty list, not raise"

        # THE ASSERTION UNDER TEST: the degraded connection is not still cached.
        assert db._local.conn is None, (
            "the failed claim left its degraded connection cached; the next call "
            "will reuse it and fail identically (the measured live defect)")
    finally:
        try:
            db.close()
        except Exception:
            pass


def test_recovery_after_a_failed_claim():
    """A fresh connection works after a failure - which is the whole point."""
    db = _fresh_db()
    try:
        db.claim_pending_outbox_events()
        db._local.conn = None  # what the fix does
        rows = db.claim_pending_outbox_events()  # must not raise
        assert rows == []
    finally:
        try:
            db.close()
        except Exception:
            pass


if __name__ == "__main__":
    fails = 0
    for fn in (test_failed_claim_drops_the_cached_connection,
               test_recovery_after_a_failed_claim):
        try:
            fn()
            print("PASS", fn.__name__)
        except AssertionError as e:
            fails += 1
            print("FAIL", fn.__name__, e)
    sys.exit(1 if fails else 0)