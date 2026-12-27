"""Real-local-db failure-injection test for apply_settlement_pnl_atomic.

Will pass once the method is implemented in local_db (Sigma/Orchestrator).
Uses a temporary SQLite DB with a BEFORE INSERT trigger that raises ABORT
to verify the method rolls back the transaction and returns None;
after dropping the trigger, normal operation resumes and duplicate detection works.
"""
import sqlite3
import json
import tempfile
from pathlib import Path

from local_db import LocalDB


def _make_db(db_path: str) -> LocalDB:
    """Create a LocalDB instance with a bot_state table and a triggering setup."""
    db = LocalDB(db_path=str(Path(db_path)), auto_sync=False)
    conn = db._get_conn()

    # Ensure bot_state table exists with the canonical schema
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bot_state (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            ts TEXT NOT NULL,
            synced INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Insert a starting row so UPSERT has something to work with
    conn.execute(
        "INSERT INTO bot_state (key, value_json, ts, synced) VALUES ('session_pnl', '0.0', datetime('now'), 0)"
    )
    conn.commit()

    # ---- BEFORE INSERT trigger that raises ABORT for session_pnl key ----
    # This simulates a DB-level failure that causes the atomic method's
    # single transaction to roll back, returning None.
    conn.execute("""
        CREATE TRIGGER bi_session_pnl_abort
        BEFORE INSERT ON bot_state
        WHEN key = 'session_pnl'
        BEGIN
            SELECT RAISE(ABORT, 'forced abort on session_pnl insert');
        END
    """)

    # Also a BEFORE UPDATE trigger covers the ON CONFLICT DO UPDATE path
    conn.execute("""
        CREATE TRIGGER bu_session_pnl_abort
        BEFORE UPDATE ON bot_state
        WHEN key = 'session_pnl'
        BEGIN
            SELECT RAISE(ABORT, 'forced abort on session_pnl update');
        END
    """)
    conn.commit()

    return db


def test_atomic_method_rolls_back_on_trigger(monkeypatch, tmp_path):
    """First call with ABORT trigger -> returns None; no pnl_ledger row,
    bot_state session_pnl unchanged. After dropping triggers, subsequent
    calls succeed and duplicate detection works correctly."""
    db_path = str(tmp_path / "t.db")
    db = _make_db(db_path)

    # Monkeypatch get_local_db so the replay code uses our test DB
    monkeypatch.setattr("trader.get_local_db", lambda: db)

    # Call the atomic method: pnl=5.0, session_pnl_value=5.0 (new credit)
    result = db.apply_settlement_pnl_atomic(
        idempotency_key="settle:KXBTC15M-TEST:oid1",
        market_ticker="KXBTC15M",
        realized_pnl_dollars=5.0,
        session_pnl_value=5.0,
        fee_dollars=0.0,
        source="local",
        venue="kalshi",
        mode="dry",
        origin_host="test",
    )

    # Method must return None because the trigger aborts the transaction
    assert result is None, f"Expected None, got {result}"

    # Transaction rolled back: no pnl_ledger row should exist
    conn = db._get_conn()
    ledger_count = conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key = 'settle:KXBTC15M-TEST:oid1'"
    ).fetchone()[0]
    assert ledger_count == 0, f"Expected 0 ledger rows, got {ledger_count}"

    # bot_state session_pnl should still be the original 0.0 (unchanged)
    row = conn.execute("SELECT value_json FROM bot_state WHERE key = 'session_pnl'").fetchone()
    assert row is not None, "bot_state session_pnl row should exist"
    assert row[0] == "0.0", f"Expected session_pnl=0.0, got {row[0]}"

    # Clean up triggers so further tests can run
    conn.execute("DROP TRIGGER IF EXISTS bi_session_pnl_abort")
    conn.execute("DROP TRIGGER IF EXISTS bu_session_pnl_abort")
    conn.commit()


def test_atomic_method_normal_operation_after_triggers(monkeypatch, tmp_path):
    """After triggers are dropped, method works: first call returns True,
    pnl_ledger count=1, bot_state session_pnl=5.0; third call (duplicate)
    returns False and session_pnl stays 5.0 (untouched by 99.0 attempt)."""
    db_path = str(tmp_path / "t.db")
    db = _make_db(db_path)

    # Triggers were already created and then dropped in the previous test,
    # but let's ensure they're gone by recreating the DB fresh.
    # Actually _make_db creates triggers; let's drop them explicitly.
    conn = db._get_conn()
    conn.execute("DROP TRIGGER IF EXISTS bi_session_pnl_abort")
    conn.execute("DROP TRIGGER IF EXISTS bu_session_pnl_abort")
    conn.commit()

    # First call: new credit
    result = db.apply_settlement_pnl_atomic(
        idempotency_key="settle:KXBTC15M-TEST:oid1",
        market_ticker="KXBTC15M",
        realized_pnl_dollars=5.0,
        session_pnl_value=5.0,
        fee_dollars=0.0,
        source="local",
        venue="kalshi",
        mode="dry",
        origin_host="test",
    )
    assert result is True, f"Expected True, got {result}"

    # pnl_ledger should have one row
    conn = db._get_conn()
    ledger_count = conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key = 'settle:KXBTC15M-TEST:oid1'"
    ).fetchone()[0]
    assert ledger_count == 1, f"Expected 1 ledger row, got {ledger_count}"

    # bot_state session_pnl should be 5.0
    row = conn.execute("SELECT value_json FROM bot_state WHERE key = 'session_pnl'").fetchone()
    assert row is not None and row[0] == "5.0", f"Expected session_pnl=5.0, got {row}"

    # Second call with a different session_pnl_value: should be a duplicate (key exists)
    # and return False, leaving session_pnl untouched at 5.0
    result2 = db.apply_settlement_pnl_atomic(
        idempotency_key="settle:KXBTC15M-TEST:oid1",  # same key -> duplicate
        market_ticker="KXBTC15M",
        realized_pnl_dollars=99.0,          # different pnl
        session_pnl_value=99.0,               # different session value
        fee_dollars=0.0,
        source="local",
        venue="kalshi",
        mode="dry",
        origin_host="test",
    )
    assert result2 is False, f"Expected False (duplicate), got {result2}"

    # session_pnl must remain 5.0 (not overwritten by the duplicate attempt)
    row = conn.execute("SELECT value_json FROM bot_state WHERE key = 'session_pnl'").fetchone()
    assert row is not None and row[0] == "5.0", f"Expected session_pnl=5.0 unchanged, got {row}"

    # pnl_ledger should still have exactly one row (duplicate did not add another)
    ledger_count = conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key = 'settle:KXBTC15M-TEST:oid1'"
    ).fetchone()[0]
    assert ledger_count == 1, f"Expected 1 ledger row after duplicate attempt, got {ledger_count}"


def test_apply_settlement_pnl_atomic_method_signature(monkeypatch, tmp_path):
    """Verify the method exists on LocalDB with the expected call signature."""
    import inspect
    db_path = str(tmp_path / "t.db")
    db = LocalDB(db_path=str(Path(db_path)), auto_sync=False)

    # Method must exist
    assert hasattr(db, "apply_settlement_pnl_atomic"), "LocalDB missing apply_settlement_pnl_atomic method"

    # Check signature matches contract
    sig = inspect.signature(db.apply_settlement_pnl_atomic)
    params = list(sig.parameters.keys())

    expected = [
        "idempotency_key",
        "market_ticker",
        "realized_pnl_dollars",
        "session_pnl_value",
        "fee_dollars",
        "source",
        "venue",
        "mode",
        "origin_host",
    ]
    assert params == expected, f"Expected params {expected}, got {params}"

    # Check default values
    assert sig.parameters["fee_dollars"].default == 0.0
    assert sig.parameters["source"].default == "local"
    assert sig.parameters["venue"].default == ""
    assert sig.parameters["mode"].default == ""
    assert sig.parameters["origin_host"].default == ""