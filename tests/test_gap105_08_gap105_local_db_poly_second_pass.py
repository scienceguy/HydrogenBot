#!/usr/bin/env python3
"""GAP105-08 second-pass edge audit: local_db.py (tests/test_gap105_08_gap105_local_db_poly_second_pass.py).

Second pass: existing suites pin the primary surface (outbox claim/execute/retry/busy/
rollback/concurrency in gap39_09/41_06/42_06/43_06/44_03; ControlState breaker in
gap104_23; insert_signal/set_bot_state/apply_settlement_pnl/orders and PolyLocalDB
cycles in gap63_17; migration helpers in test_local_db_migration_audit; retention
prune/maybe_prune/nightly in test_retention; latency retry in test_local_db_latency_retry;
sync/update_order_settlement/day0 in test_local_db_sync). This file adds ONLY the
edges those leave open (all new, no duplicate of an existing assertion):

  * _rate_limit_log (0 coverage): first call emits, duplicate within _LOG_WINDOW_S
    (60s) is suppressed, after the window re-emits, keys independent.
  * list_backups (0 coverage): missing dir -> [], newest-first lexicographic
    ordering, non-matching prefix/suffix ignored.
  * prune_backups (0 direct coverage): keeps the newest `keep`, default
    BACKUP_KEEP=7, deletes the rest by name.
  * restore_latest_backup / _restore_latest_backup_locked (0 coverage): no
    backups -> False; restores the newest valid; a corrupt NEWER backup is
    skipped and the older valid one is used instead.
  * quarantine_count (1 coverage, edge): 0 on a fresh db and 0 when the
    sync_quarantine table is missing (error path swallowed).
  * _canonical_asset / _clean_exposures (1-2 coverage, edges): uppercase alnum
    accepted, lowercase/non-str/symbol-containing rejected (NOT normalized),
    and _clean_exposures is all-or-nothing (any bad asset/value -> None,
    non-dict -> None), including non-finite values.
  * get_latency_stats (1 coverage, aggregation): per-stage count/avg/p50/p95/max
    over the newest rows, stage filter, unknown stage -> [].

DRY-only, ASCII, compile-clean. Pure/mocked fixtures, tmp_path DBs, no live
network/keys/services, no production source edits.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/local_db.py")
_spec = importlib.util.spec_from_file_location("local_db_gap105_08", TOOL_PATH)
local_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local_db)

LocalDB = local_db.LocalDB


@pytest.fixture
def db(tmp_path: Path):
    """Isolated LocalDB on a tmp path with background sync off."""
    d = LocalDB(str(tmp_path / "t.db"), auto_sync=False)
    yield d
    try:
        d.close()
    except Exception:
        pass


@pytest.fixture
def backup_dir(tmp_path: Path) -> Path:
    d = tmp_path / "backups"
    d.mkdir()
    return d


def _touch_backup(backup_dir: Path, db_name: str, stamp: str, payload: bytes = b"x") -> Path:
    p = backup_dir / f"{db_name}.{stamp}.bak"
    p.write_bytes(payload)
    return p


# ---------------------------------------------------------------------------
# _rate_limit_log: dedup window, independent keys
# ---------------------------------------------------------------------------

def test_rate_limit_log_first_call_true(monkeypatch):
    monkeypatch.setattr(local_db, "_log_last_err_ts", {})
    assert local_db._rate_limit_log("boom") is True


def test_rate_limit_log_duplicate_within_window_suppressed(monkeypatch):
    monkeypatch.setattr(local_db, "_log_last_err_ts", {})
    assert local_db._rate_limit_log("boom") is True
    assert local_db._rate_limit_log("boom") is False  # same string within _LOG_WINDOW_S


def test_rate_limit_log_after_window_reemits(monkeypatch):
    monkeypatch.setattr(local_db, "_log_last_err_ts", {})
    assert local_db._rate_limit_log("boom") is True
    # backdate the recorded timestamp past the window (real clock, no global patch)
    local_db._log_last_err_ts["boom"] -= local_db._LOG_WINDOW_S + 1.0
    assert local_db._rate_limit_log("boom") is True


def test_rate_limit_log_independent_keys(monkeypatch):
    monkeypatch.setattr(local_db, "_log_last_err_ts", {})
    assert local_db._rate_limit_log("a") is True
    assert local_db._rate_limit_log("b") is True  # different key not suppressed


# ---------------------------------------------------------------------------
# list_backups: missing dir, ordering, filtering
# ---------------------------------------------------------------------------

def test_list_backups_missing_dir_returns_empty(db, tmp_path: Path):
    missing = tmp_path / "no_such_dir"
    assert db.list_backups(str(missing)) == []


def test_list_backups_newest_first_and_filters(db, backup_dir: Path):
    db_name = os.path.basename(db.db_path)
    _touch_backup(backup_dir, db_name, "20260101T000000000000Z")
    _touch_backup(backup_dir, db_name, "20260301T000000000000Z")
    _touch_backup(backup_dir, db_name, "20260201T000000000000Z")
    _touch_backup(backup_dir, "otherdb", "20260401T000000000000Z")  # wrong prefix
    (backup_dir / f"{db_name}.20260501T000000000000").write_bytes(b"")  # wrong suffix (no .bak)
    names = db.list_backups(str(backup_dir))
    assert names == [
        f"{db_name}.20260301T000000000000Z.bak",
        f"{db_name}.20260201T000000000000Z.bak",
        f"{db_name}.20260101T000000000000Z.bak",
    ]


# ---------------------------------------------------------------------------
# prune_backups: keeps newest N (default BACKUP_KEEP=7)
# ---------------------------------------------------------------------------

def test_prune_backups_keeps_newest_n(db, backup_dir: Path):
    db_name = os.path.basename(db.db_path)
    for i in range(9):
        _touch_backup(backup_dir, db_name, f"2026010{i}T000000000000Z")
    db.prune_backups(str(backup_dir), keep=3)
    remaining = db.list_backups(str(backup_dir))
    assert len(remaining) == 3
    # the three newest stamps survive (lexicographic == chronological here)
    assert remaining[0] == f"{db_name}.20260108T000000000000Z.bak"
    assert remaining[2] == f"{db_name}.20260106T000000000000Z.bak"


def test_prune_backups_default_keep_is_backup_keep(db, backup_dir: Path):
    db_name = os.path.basename(db.db_path)
    for i in range(9):
        _touch_backup(backup_dir, db_name, f"2026010{i}T000000000000Z")
    db.prune_backups(str(backup_dir))  # default keep=BACKUP_KEEP (7)
    assert len(db.list_backups(str(backup_dir))) == local_db.BACKUP_KEEP == 7


# ---------------------------------------------------------------------------
# restore_latest_backup / _restore_latest_backup_locked: valid vs corrupt
# ---------------------------------------------------------------------------

def test_restore_latest_backup_no_backups_false(db, backup_dir: Path):
    assert db.restore_latest_backup(str(backup_dir)) is False


def test_restore_latest_backup_restores_valid(db, backup_dir: Path):
    db.set_bot_state("k", {"v": 1})
    assert db.backup_to(str(backup_dir)) is not None
    db.set_bot_state("k", {"v": 2})  # newer live state
    assert db.restore_latest_backup(str(backup_dir)) is True
    assert db.get_bot_state("k") == {"v": 1}  # backup content, not the newer live


def test_restore_latest_backup_skips_corrupt_newer(db, backup_dir: Path):
    db.set_bot_state("k", {"v": 1})
    assert db.backup_to(str(backup_dir)) is not None
    # A corrupt backup with a NEWER stamp is tried first, must be skipped.
    _touch_backup(backup_dir, os.path.basename(db.db_path),
                  "99999999999999999999Z", payload=b"this is not a sqlite database")
    db.set_bot_state("k", {"v": 2})
    assert db.restore_latest_backup(str(backup_dir)) is True
    assert db.get_bot_state("k") == {"v": 1}  # fell through to the older valid backup


# ---------------------------------------------------------------------------
# quarantine_count: fresh 0 and missing-table 0 (error path swallowed)
# ---------------------------------------------------------------------------

def test_quarantine_count_fresh_zero(db):
    assert db.quarantine_count() == 0


def test_quarantine_count_missing_table_zero(db):
    conn = db._get_conn()
    conn.execute("DROP TABLE IF EXISTS sync_quarantine")
    conn.commit()
    assert db.quarantine_count() == 0


# ---------------------------------------------------------------------------
# _canonical_asset / _clean_exposures: strict validation, all-or-nothing
# ---------------------------------------------------------------------------

def test_canonical_asset_accepts_uppercase_alnum():
    assert local_db.LocalDB._canonical_asset("BTCUSDT") == "BTCUSDT"
    assert local_db.LocalDB._canonical_asset("  BTC  ") == "BTC"


def test_canonical_asset_rejects_lowercase_not_normalized():
    # lowercase is rejected, not upper-cased (asset != asset.upper() -> None)
    assert local_db.LocalDB._canonical_asset("btc") is None


def test_canonical_asset_rejects_non_str_and_symbols():
    assert local_db.LocalDB._canonical_asset(123) is None
    assert local_db.LocalDB._canonical_asset("BTC-USD") is None
    assert local_db.LocalDB._canonical_asset("") is None


def test_clean_exposures_valid():
    assert local_db.LocalDB._clean_exposures({"BTC": 1.5, "ETH": 2}) == {
        "BTC": 1.5, "ETH": 2.0}


def test_clean_exposures_rejects_bad_asset_all_or_nothing():
    # one lowercase key poisons the whole result (no partial cleanup)
    assert local_db.LocalDB._clean_exposures({"BTC": 1.0, "eth": 2.0}) is None


def test_clean_exposures_rejects_bad_value_all_or_nothing():
    assert local_db.LocalDB._clean_exposures({"BTC": -1.0}) is None
    assert local_db.LocalDB._clean_exposures({"BTC": float("nan")}) is None
    assert local_db.LocalDB._clean_exposures({"BTC": "abc"}) is None


def test_clean_exposures_non_dict_none():
    assert local_db.LocalDB._clean_exposures(None) is None
    assert local_db.LocalDB._clean_exposures([("BTC", 1.0)]) is None


# ---------------------------------------------------------------------------
# get_latency_stats: per-stage aggregation, filter, unknown stage
# ---------------------------------------------------------------------------

def test_get_latency_stats_aggregates_stage(db):
    for ms in (10.0, 20.0, 30.0):
        assert db.record_latency("stage_a", ms) is True
    stats = {s["stage"]: s for s in db.get_latency_stats()}
    a = stats["stage_a"]
    assert a["count"] == 3
    assert a["avg_ms"] == 20.0
    assert a["p50_ms"] == 20.0     # vals[3//2] == vals[1]
    assert a["p95_ms"] == 30.0     # vals[min(2, int(3*0.95))] == vals[2]
    assert a["max_ms"] == 30.0


def test_get_latency_stats_stage_filter(db):
    db.record_latency("alpha", 5.0)
    db.record_latency("beta", 50.0)
    only_alpha = db.get_latency_stats(stage="alpha")
    assert [s["stage"] for s in only_alpha] == ["alpha"]
    assert only_alpha[0]["count"] == 1
    assert only_alpha[0]["avg_ms"] == 5.0


def test_get_latency_stats_unknown_stage_empty(db):
    db.record_latency("alpha", 5.0)
    assert db.get_latency_stats(stage="nope") == []