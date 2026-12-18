"""Focused tests for the record_latency bounded retry (transient lock errors).

The measured defect: record_latency swallowed an OperationalError under lock
contention and silently dropped the latency row (~20% of cases even after the
test-side poll fix). The retry must (a) retry transient lock/busy errors and
land the row, (b) never retry non-transient errors, (c) still swallow
persistent errors with a log, never re-raise. Deterministic: the connection's
execute is stubbed, not real contention.
"""

import sqlite3

import pytest

from local_db import LocalDB


def _fresh_db(tmp_path):
    return LocalDB(db_path=str(tmp_path / "latency.db"), auto_sync=False)


def _fake_conn(monkeypatch, db, outcomes):
    """Stub conn.execute so calls follow the scripted outcomes; records sleeps."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS latency_measurements ("
        "stage TEXT, duration_ms REAL, event_id TEXT, venue TEXT, mode TEXT)")
    conn.commit()
    calls = {"n": 0}
    sleeps = []

    class Fake:
        def execute(self, sql, params=()):
            calls["n"] += 1
            effect = outcomes[min(calls["n"] - 1, len(outcomes) - 1)]
            if isinstance(effect, Exception):
                raise effect
            return conn.execute(sql, params)

        def commit(self):
            return None

    monkeypatch.setattr(db, "_get_conn", lambda: Fake())
    monkeypatch.setattr(db, "maybe_prune", lambda: None)
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    return conn, calls, sleeps


def test_transient_lock_retries_and_lands_the_row(tmp_path, monkeypatch):
    """Guards against: the pre-fix behavior (drop on the first transient lock).
    After one OperationalError('locked') the retry must land the row."""
    db = _fresh_db(tmp_path)
    outcomes = [sqlite3.OperationalError("database is locked"), None]
    _, calls, sleeps = _fake_conn(monkeypatch, db, outcomes)
    assert db.record_latency("market_find", 12.5) is True
    assert calls["n"] == 2, "one failure then one successful retry"
    assert sleeps == [0.5], "the bounded backoff fires between attempts"


def test_persistent_lock_swallows_after_three_attempts(tmp_path, monkeypatch):
    """Guards against: infinite retry loops - after 3 failures the function
    returns False with a warning, never re-raises."""
    db = _fresh_db(tmp_path)
    outcomes = [sqlite3.OperationalError("database is locked")] * 5
    _, calls, sleeps = _fake_conn(monkeypatch, db, outcomes)
    assert db.record_latency("order_place", 5.0) is False
    assert calls["n"] == 3, "exactly three attempts, no more"
    assert len(sleeps) == 2, "two backoffs between three attempts"


def test_non_transient_error_never_retries(tmp_path, monkeypatch):
    """Guards against: retrying errors that are not lock/busy (e.g. a syntax
    error would retry identically and mask a real bug)."""
    db = _fresh_db(tmp_path)
    outcomes = [sqlite3.ProgrammingError("near ? syntax error")]
    _, calls, sleeps = _fake_conn(monkeypatch, db, outcomes)
    assert db.record_latency("order_place", 5.0) is False
    assert calls["n"] == 1, "no retry for non-transient errors"
    assert sleeps == [], "no backoff for non-transient errors"


def test_success_first_attempt_no_sleep(tmp_path, monkeypatch):
    """Guards against: the retry path changing the happy path."""
    db = _fresh_db(tmp_path)
    outcomes = [None]
    _, calls, sleeps = _fake_conn(monkeypatch, db, outcomes)
    assert db.record_latency("market_find", 3.0) is True
    assert calls["n"] == 1
    assert sleeps == []