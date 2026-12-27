"""Audit tests for local_db.py migration validation.

Covers the Wave-1 audit fix: migration ALTERs no longer swallow real errors;
post-migration validation fails loud (sqlite3.OperationalError) when a required
column is missing, instead of silently proceeding with a broken schema.

The orders action/minutes_left/edge migrations use _add_column_if_missing so
real errors propagate; backfill_signal_outcome now rolls back on every path
(0-row match and exception) so no write transaction is left open.
"""
import sqlite3

import local_db


def _db(tmp_path):
    return local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)


def test_init_creates_all_required_columns(tmp_path):
    """A freshly initialized LocalDB carries every required column."""
    db = _db(tmp_path)
    conn = db._get_conn()

    def cols(table):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    for col in ("action", "minutes_left", "edge"):
        assert col in cols("orders"), f"orders missing {col}"
    for t in ("signals", "orders", "bot_state", "pnl_ledger", "backtest_runs"):
        for col in ("sync_attempts", "last_error", "next_attempt_at"):
            assert col in cols(t), f"{t} missing {col}"


def test_require_columns_raises_on_missing_column(tmp_path):
    """_require_columns raises sqlite3.OperationalError on a missing column."""
    db = _db(tmp_path)
    conn = db._get_conn()
    conn.execute("CREATE TABLE t_missing (id INTEGER PRIMARY KEY)")
    try:
        local_db._require_columns(conn, "t_missing", ("action", "minutes_left", "edge"))
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("_require_columns did not raise for missing columns")
    # Present columns do not raise.
    local_db._require_columns(conn, "t_missing", ("id",))


def test_add_column_if_missing_skips_present_adds_absent(tmp_path):
    """_add_column_if_missing is a no-op for present columns and adds absent ones."""
    db = _db(tmp_path)
    conn = db._get_conn()

    def col_count(table):
        return conn.execute(f"PRAGMA table_info({table})").fetchall()

    before = len(col_count("orders"))
    # 'action' already exists after init -> no-op, no duplicate, no error.
    local_db._add_column_if_missing(conn, "orders", "action TEXT DEFAULT 'buy'")
    assert len(col_count("orders")) == before, "present column must not be re-added"
    # A genuinely absent column gets added (use a throwaway table to avoid
    # SQLite version limits on DROP COLUMN).
    conn.execute("CREATE TABLE t_probe (id INTEGER PRIMARY KEY)")
    local_db._add_column_if_missing(conn, "t_probe", "audit_probe TEXT DEFAULT ''")
    assert len(col_count("t_probe")) == 2, "absent column must be added"


def test_init_propagates_migration_error(tmp_path, monkeypatch):
    """A migration ALTER failure propagates instead of being swallowed."""
    monkeypatch.setattr(
        local_db,
        "_add_column_if_missing",
        lambda conn, table, col_spec: (_ for _ in ()).throw(
            sqlite3.OperationalError("simulated")
        ),
    )
    try:
        local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)
    except sqlite3.OperationalError as exc:
        assert "simulated" in str(exc)
    else:
        raise AssertionError("LocalDB init did not propagate migration error")


def test_emit_critical_reentrant_guard_prevents_recursion(tmp_path, monkeypatch):
    """_emit_critical must not recurse through emit -> get_local_db -> LocalDB."""
    db = local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)
    import emit
    calls = []

    def fake_emit(*args, **kwargs):
        calls.append(1)
        db._emit_critical("db.integrity_failed", {"nested": len(calls)})

    monkeypatch.setattr(emit, "emit_event", fake_emit)
    db._emit_critical("db.integrity_failed", {})
    assert len(calls) == 1, "reentrant _emit_critical must be suppressed"


def test_backfill_no_match_leaves_no_open_transaction(tmp_path):
    """backfill_signal_outcome with no matching signal leaves no open transaction.

    A 0-row UPDATE still opens a transaction under SQLite's default isolation;
    the method must roll it back so a second connection can write without
    "database is locked" errors.
    """
    db = local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO signals (ticker, side, price_cents, contracts, ts) "
        "VALUES ('KXBTC15M', 'yes', 50, 1.0, '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    # Close the transaction from setup so backfill starts clean.
    conn.rollback()

    # No matching signal (wrong price) -> rowcount == 0 path.
    result = db.backfill_signal_outcome(
        ticker="KXBTC15M", side="yes", price_cents=99,
        settled_at="2026-01-01T00:00:00Z", outcome_pnl=1.0, outcome_won=True,
    )
    assert result is False, f"Expected False for no match, got {result}"

    # No open transaction must be left: conn.in_transaction should be False.
    assert not conn.in_transaction, "backfill left an open transaction after no-match"

    # A second connection can write without lock contention.
    conn2 = sqlite3.connect(str(tmp_path / "t.db"))
    try:
        conn2.execute(
            "UPDATE signals SET outcome_pnl = 2.0 WHERE ticker = 'KXBTC15M' AND side = 'yes' AND price_cents = 50"
        )
        conn2.commit()
    finally:
        conn2.close()


def test_backfill_exception_path_rolls_back(tmp_path):
    """backfill_signal_outcome rolls back on exception and returns False."""
    db = local_db.LocalDB(db_path=str(tmp_path / "t.db"), auto_sync=False)
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO signals (ticker, side, price_cents, contracts, ts) "
        "VALUES ('KXBTC15M', 'yes', 50, 1.0, '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "CREATE TRIGGER backfill_abort BEFORE UPDATE ON signals "
        "BEGIN SELECT RAISE(ABORT, 'simulated'); END"
    )
    conn.commit()

    result = db.backfill_signal_outcome(
        ticker="KXBTC15M", side="yes", price_cents=50,
        settled_at="2026-01-01T00:00:00Z", outcome_pnl=1.0, outcome_won=True,
    )
    assert result is False, f"Expected False on exception, got {result}"
    assert not conn.in_transaction, "backfill left an open transaction after exception"
