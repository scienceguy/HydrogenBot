#!/usr/bin/env python3
"""GAP110-08 DRY-only fourth-pass edge audit for local_db.py public symbols.

Target scope: local_db.py (legacy sync/unsynced API + pnl ledger delete/mark)

Filled gaps (verified: these four public symbols are referenced by NO test
anywhere under tests/ - grep of all *.py):
  * delete_pnl_ledger_entry: no-op success on unknown key, key-not-rowid
    semantics, deletion of an already-synced row, idempotent repeat.
  * mark_pnl_synced: unknown/empty key returns True with zero collateral
    (rowcount ignored), and it does NOT sync bot_state.session_pnl written by
    apply_settlement_pnl_atomic - there is no bot_state sync API, so that row
    stays unsynced forever (get_sync_status reports it).
  * get_unsynced_pnl_rows / get_unsynced_bot_state: dict rows, capped at
    100 ordered by created_at/updated_at, and NULL synced is NOT treated as
    unsynced (the legacy '= 0' filter silently drops NULL-flagged rows).

Not duplicated here: GAP63-17 (core CRUD/signals/orders/pnl/poly/boundary/
concurrency), GAP104-23 (control state, breaker, paths, default backup dir),
GAP105-08 (rate-limit log, backups/prune/restore, quarantine, canonical asset,
clean exposures, latency stats), latency-retry, outbox-retry-claim,
migration-audit, GAP103-18 (e2e pillars incl. LocalDB), GAP108-10 (paper-mode
pnl/cash edges) and the d1/d2/d4 settlement/backup suites.

DRY-only: pure fixtures on tmp_path, no live network, keys, services or
production edits. ASCII-only, compile-clean.
"""

from __future__ import annotations

import json

import pytest

import local_db


@pytest.fixture
def db(tmp_path):
    """Fresh isolated LocalDB on tmp_path (never the production path)."""
    return local_db.LocalDB(db_path=str(tmp_path / "gap110_08.db"))


def _pnl_row(db, key: str, amount: float, synced=0):
    """Insert a pnl_ledger row directly, pinning the fixture to the schema."""
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO pnl_ledger (idempotency_key, market_ticker, "
        "realized_pnl_dollars, synced) VALUES (?, ?, ?, ?)",
        (key, "TICK", amount, synced),
    )
    conn.commit()
    return conn


def _bot_state_row(db, key: str, value, synced=0, updated_at=None):
    """Insert a bot_state row directly, pinning the fixture to the schema."""
    conn = db._get_conn()
    conn.execute(
        "INSERT INTO bot_state (key, value_json, ts, synced, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (key, json.dumps(value), "2026-01-01T00:00:00+00:00", synced,
         updated_at or "2026-01-01T00:00:00+00:00"),
    )
    conn.commit()
    return conn


# --- get_unsynced_pnl_rows / mark_pnl_synced -----------------------------


def test_unsynced_pnl_rows_returns_dicts_after_apply_and_hides_after_mark(db):
    """Rows are dicts with the ledger columns, ordered by created_at, and
    mark_pnl_synced hides exactly the named row."""
    assert db.apply_settlement_pnl("key-a", "TICK-A", 1.25) is True
    assert db.apply_settlement_pnl("key-b", "TICK-B", -0.5) is True

    rows = db.get_unsynced_pnl_rows()
    assert len(rows) == 2
    by_key = {r["idempotency_key"]: r for r in rows}
    assert set(by_key) == {"key-a", "key-b"}
    assert by_key["key-a"]["realized_pnl_dollars"] == 1.25
    assert by_key["key-a"]["synced"] == 0
    assert by_key["key-a"]["market_ticker"] == "TICK-A"

    assert db.mark_pnl_synced("key-a") is True
    remaining = db.get_unsynced_pnl_rows()
    assert [r["idempotency_key"] for r in remaining] == ["key-b"]
    assert remaining[0]["synced"] == 0
    # the synced row is gone from the unsynced view but still in the ledger
    conn = db._get_conn()
    assert conn.execute(
        "SELECT synced FROM pnl_ledger WHERE idempotency_key='key-a'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger"
    ).fetchone()[0] == 2


def test_mark_pnl_synced_unknown_key_returns_true_without_collateral(db):
    """mark_pnl_synced ignores rowcount and returns True when no row matches;
    it must not touch other rows or reset anything."""
    assert db.apply_settlement_pnl("keep-me", "TICK", 2.0) is True
    before = db.get_unsynced_pnl_rows()
    assert len(before) == 1

    assert db.mark_pnl_synced("does-not-exist") is True
    after = db.get_unsynced_pnl_rows()
    assert len(after) == 1
    assert after[0]["idempotency_key"] == "keep-me"
    assert after[0]["synced"] == 0
    # total still includes the untouched row
    assert db.get_total_realized_pnl() == pytest.approx(2.0)


def test_mark_pnl_synced_empty_key_returns_true_without_collateral(db):
    """An empty key is a string, not NULL: it matches no row and is a no-op."""
    assert db.apply_settlement_pnl("keep-me", "TICK", 3.0) is True
    assert db.mark_pnl_synced("") is True
    rows = db.get_unsynced_pnl_rows()
    assert len(rows) == 1
    assert rows[0]["idempotency_key"] == "keep-me"
    assert rows[0]["synced"] == 0


def test_delete_pnl_ledger_entry_unknown_key_returns_true_and_keeps_row(db):
    """delete_pnl_ledger_entry also ignores rowcount: True with no deletion."""
    assert db.apply_settlement_pnl("keep-me", "TICK", 4.0) is True
    assert db.get_total_realized_pnl() == pytest.approx(4.0)

    assert db.delete_pnl_ledger_entry("does-not-exist") is True
    assert len(db.get_unsynced_pnl_rows()) == 1
    assert db.get_total_realized_pnl() == pytest.approx(4.0)
    # the row is untouched (still unsynced and present by key)
    conn = db._get_conn()
    assert conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key='keep-me'"
    ).fetchone()[0] == 1


def test_delete_pnl_ledger_entry_removes_only_named_row_and_is_idempotent(db):
    """Deletion is by idempotency_key (primary key), not rowid, and repeats
    are still no-op successes."""
    assert db.apply_settlement_pnl("gone", "TICK-GONE", 7.0) is True
    assert db.apply_settlement_pnl("kept", "TICK-KEPT", 1.0) is True

    assert db.delete_pnl_ledger_entry("gone") is True
    assert db.get_total_realized_pnl() == pytest.approx(1.0)
    assert [r["idempotency_key"] for r in db.get_unsynced_pnl_rows()] == ["kept"]

    # idempotent repeat: still True, still one row, total unchanged
    assert db.delete_pnl_ledger_entry("gone") is True
    assert len(db.get_unsynced_pnl_rows()) == 1
    assert db.get_total_realized_pnl() == pytest.approx(1.0)


def test_delete_pnl_ledger_entry_removes_a_synced_row_too(db):
    """Deletion has no synced guard: a already-synced row is removed too."""
    assert db.apply_settlement_pnl("old", "TICK", 5.0) is True
    assert db.mark_pnl_synced("old") is True
    conn = db._get_conn()
    assert conn.execute(
        "SELECT synced FROM pnl_ledger WHERE idempotency_key='old'"
    ).fetchone()[0] == 1

    assert db.delete_pnl_ledger_entry("old") is True
    assert conn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE idempotency_key='old'"
    ).fetchone()[0] == 0
    assert db.get_unsynced_pnl_rows() == []


def test_unsynced_pnl_rows_treats_null_synced_as_not_unsynced(db):
    """The legacy filter is 'synced = 0'; a NULL flag matches nothing, so a
    NULL-synced row is hidden while a real 0 row is returned."""
    _pnl_row(db, "null-flag", 9.0, synced=None)
    assert db.apply_settlement_pnl("zero-flag", "TICK", 1.0) is True

    rows = db.get_unsynced_pnl_rows()
    assert [r["idempotency_key"] for r in rows] == ["zero-flag"]
    assert all(r["synced"] == 0 for r in rows)


def test_unsynced_pnl_rows_is_capped_at_100_in_created_at_order(db):
    """The hidden LIMIT 100 keeps the oldest 100 by created_at; the newest is
    dropped, and the result starts at the earliest timestamp."""
    from datetime import datetime, timedelta, timezone

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    conn = db._get_conn()
    rows = [
        (f"bulk-{i:03d}", f"TICK-{i:03d}", 0.001,
         (start + timedelta(seconds=i)).isoformat())
        for i in range(101)
    ]
    conn.executemany(
        "INSERT INTO pnl_ledger (idempotency_key, market_ticker, "
        "realized_pnl_dollars, created_at) VALUES (?, ?, ?, ?)", rows)
    conn.commit()

    got = db.get_unsynced_pnl_rows()
    assert len(got) == 100
    assert got[0]["idempotency_key"] == "bulk-000"
    assert got[-1]["idempotency_key"] == "bulk-099"
    # the newest bulk row (bulk-100) is beyond the cap and absent
    assert "bulk-100" not in {r["idempotency_key"] for r in got}
    assert all(r["synced"] == 0 for r in got)


# --- get_unsynced_bot_state ----------------------------------------------


def test_unsynced_bot_state_returns_dicts_and_upserts_not_duplicates(db):
    """set_bot_state upserts, so the unsynced view holds one row per key with
    the latest value_json, and it never duplicates on repeat writes."""
    assert db.set_bot_state("k1", {"a": 1}) is True
    assert db.set_bot_state("k2", [1, 2]) is True

    rows = db.get_unsynced_bot_state()
    by_key = {r["key"]: r for r in rows}
    assert set(by_key) == {"k1", "k2"}
    assert by_key["k1"]["value_json"] == json.dumps({"a": 1})
    assert by_key["k2"]["value_json"] == json.dumps([1, 2])
    assert by_key["k1"]["synced"] == 0

    assert db.set_bot_state("k1", {"a": 2}) is True
    after = db.get_unsynced_bot_state()
    assert len(after) == 2
    assert {r["key"]: r["value_json"] for r in after}["k1"] == json.dumps({"a": 2})


def test_unsynced_bot_state_treats_null_synced_as_not_unsynced(db):
    """Same NULL edge as the PnL view: a NULL-flagged bot_state row is hidden,
    while a real 0 row is returned."""
    _bot_state_row(db, "null-flag", {"a": 1}, synced=None)
    db.set_bot_state("zero-flag", {"b": 2})

    keys = {r["key"] for r in db.get_unsynced_bot_state()}
    assert "zero-flag" in keys
    assert "null-flag" not in keys


def test_unsynced_bot_state_is_empty_on_a_fresh_db(db):
    assert db.get_unsynced_bot_state() == []
    assert db.get_unsynced_pnl_rows() == []


# --- cross-API: atomic settlement writes both ledgers, and PnL syncing
# --- does not sync the bot_state.session_pnl it wrote (no bot_state sync API)


def test_apply_settlement_pnl_atomic_leaves_both_ledgers_unsynced(db):
    """The atomic path inserts the PnL row (synced 0) AND upserts
    bot_state.session_pnl (synced 0); both are visible to their unsynced views."""
    assert db.apply_settlement_pnl_atomic(
        "atomic-1", "TICK-X", 3.5, 10.0) is True

    pnl = db.get_unsynced_pnl_rows()
    assert [r["idempotency_key"] for r in pnl] == ["atomic-1"]
    assert pnl[0]["realized_pnl_dollars"] == 3.5
    assert pnl[0]["synced"] == 0

    bot = {r["key"]: r for r in db.get_unsynced_bot_state()}
    assert "session_pnl" in bot
    assert bot["session_pnl"]["value_json"] == json.dumps(10.0)
    assert bot["session_pnl"]["synced"] == 0


def test_mark_pnl_synced_does_not_sync_bot_state_session_pnl(db):
    """Finding: mark_pnl_synced only touches pnl_ledger. The bot_state row it
    paired with (session_pnl) stays synced=0 forever because no public API
    flips bot_state.synced, so get_sync_status keeps reporting it."""
    assert db.apply_settlement_pnl_atomic(
        "atomic-2", "TICK-Y", 2.0, 5.0) is True
    assert db.mark_pnl_synced("atomic-2") is True

    assert db.get_unsynced_pnl_rows() == []
    bot = {r["key"]: r for r in db.get_unsynced_bot_state()}
    assert "session_pnl" in bot
    assert bot["session_pnl"]["synced"] == 0


def test_get_sync_status_counts_both_tables_after_atomic_and_mark(db):
    """get_sync_status reflects the split: atomic settlement makes both
    pnl_ledger and bot_state unsynced; marking the PnL key clears only the
    pnl_ledger count, leaving the bot_state count at 1."""
    status = db.get_sync_status()
    assert status["pnl_ledger"] == 0
    assert status["bot_state"] == 0

    assert db.apply_settlement_pnl_atomic(
        "atomic-3", "TICK-Z", 1.0, 1.0) is True
    status = db.get_sync_status()
    assert status["pnl_ledger"] == 1
    assert status["bot_state"] == 1

    assert db.mark_pnl_synced("atomic-3") is True
    status = db.get_sync_status()
    assert status["pnl_ledger"] == 0
    assert status["bot_state"] == 1