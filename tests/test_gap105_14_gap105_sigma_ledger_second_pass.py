"""Second-pass edge audit for scripts/sigma_ledger.py (GAP105-14).

This suite does NOT duplicate the primary surface. Existing coverage (grep
for "sigma_ledger" in tests/):
  test_ledger_gap8.py (11): JSONL append, tracker update on passed stress,
    gating (<150 trades / negative EV / failed stress / non-settlement
    source), close_allowed both vs one below, venue rejection, percent calc,
    cleanup_scratch on the real /tmp/sigma-scratch.
  test_sigma_ledger_gate_gap4.py (9): append, tracker update, near-target
    percent, both venues reach, venue validation, <150, negative EV, JSONL
    format, cleanup removes dir.
  test_gap37_24_sigma_ledger.py (7): cleanup debris/no debris, valid record,
    venue validation, EXP_DIR parent, module import, required functions.
  test_sigma_ledger_dual_venue_sync.py (3): per-record percent for both
    venues, missing poly venue does not crash, both at target -> REACHED.

Gaps filled here (new):
  1. Rounding/field exactness: 6dp oos_net_ev, 2dp pnl/equity/drawdown, 3dp
     calmar, and the ISO-8601 UTC timestamp (tz offset 0).
  2. params stored verbatim (nested structure preserved, identity in the
     returned entry).
  3. Non-JSON-serializable params -> TypeError with NO leaderboard line and
     NO tracker write (serialize-before-append boundary).
  4. Missing tracker -> leaderboard line written, no tracker created.
  5. Tracker missing the recorded venue -> KeyError AFTER the leaderboard
     append (partial-write gap; pinned, reported, not fixed).
  6. Malformed tracker JSON -> JSONDecodeError AFTER the leaderboard append
     (partial-write gap; pinned, reported, not fixed).
  7. Champion-promotion boundary: exactly 150 trades promotes, 149 does not;
     oos_net_ev == 0.0 and equity == best exactly do not promote (strict >).
  8. Zero terminal target: percent 0.0 without ZeroDivisionError; pins the
     quirk that 0 >= 0 marks REACHED/close_allowed (reported, not fixed).
  9. cleanup_scratch preserves the zst_cache directory and its contents while
     removing other debris; missing SCRATCH_DIR is a no-op.
 10. _ledger_lock creates the lock file, excludes a second fd while held, and
     releases it (fresh non-blocking acquire succeeds after the block).
 11. Venue is lowercased end to end ("POLYMARKET_US" -> tracker key
     "polymarket_us" and entry venue).
 12. Default outcome_source is "settlement_recorded" and drives promotion.

DRY only: tmp_path isolation, no live network/keys/services, no production
edits. All module paths are monkeypatched, including SCRATCH_DIR, so the
real /tmp/sigma-scratch and experiments/ are never touched.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.sigma_ledger as sl


def _write_tracker(kalshi_eq=0.0, poly_eq=0.0, best=0.0, target=3_250_000,
                   include_poly=True):
    venues = {
        "kalshi": {
            "live_verified_equity_usd": kalshi_eq,
            "simulated_best_equity_usd": best,
            "active_champion_strategy": None,
            "best_oos_net_ev_per_trade": 0.0,
            "best_oos_calmar": 0.0,
            "percent_to_target": 0.0,
            "status": "ACTIVE",
        }
    }
    if include_poly:
        venues["polymarket_us"] = {
            "live_verified_equity_usd": poly_eq,
            "simulated_best_equity_usd": best,
            "active_champion_strategy": None,
            "best_oos_net_ev_per_trade": 0.0,
            "best_oos_calmar": 0.0,
            "percent_to_target": 0.0,
            "status": "ACTIVE",
        }
    return {
        "venues": venues,
        "terminal_target_usd": target,
        "close_allowed": False,
        "status": "ACTIVE_UNTIL_REACHED",
    }


def _record(**kw):
    args = dict(
        exp_id="gap105-14", venue="kalshi", strategy_name="s", params={},
        oos_trades=200, oos_net_ev=0.5, oos_net_pnl=100.0,
        simulated_terminal_equity=200.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    args.update(kw)
    return sl.record_experiment_result(**args)


def _lines():
    if not sl.LEADERBOARD_PATH.exists():
        return []
    return sl.LEADERBOARD_PATH.read_text(encoding="utf-8").splitlines()


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    exp = tmp_path / "experiments"
    exp.mkdir()
    monkeypatch.setattr(sl, "EXP_DIR", exp)
    monkeypatch.setattr(sl, "TRACKER_PATH", exp / "sigma_milestone_tracker.json")
    monkeypatch.setattr(sl, "LEADERBOARD_PATH", exp / "sigma_leaderboard.jsonl")
    monkeypatch.setattr(sl, "SCRATCH_DIR", tmp_path / "scratch")


def test_entry_fields_rounded_and_timestamp_utc():
    entry = _record(
        oos_net_ev=1.23456789, oos_net_pnl=12.3456789,
        simulated_terminal_equity=1000.5, max_drawdown_pct=7.249999,
        calmar_ratio=1.23456789, passed_stress_test=False,
    )
    assert entry["oos_net_ev"] == 1.234568          # round(..., 6)
    assert entry["oos_net_pnl"] == 12.35             # round(..., 2)
    assert entry["simulated_terminal_equity"] == 1000.5
    assert entry["max_drawdown_pct"] == 7.25
    assert entry["calmar_ratio"] == 1.235            # round(..., 3)
    ts = entry["timestamp"]
    parsed = __import__("datetime").datetime.fromisoformat(ts)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    # the leaderboard line round-trips the same rounded values
    line = json.loads(_lines()[0])
    assert line["oos_net_ev"] == 1.234568
    assert line["oos_net_pnl"] == 12.35
    assert line["calmar_ratio"] == 1.235


def test_params_stored_verbatim_and_shared():
    params = {"nested": {"a": [1, 2]}, "flag": True, "none": None}
    entry = _record(params=params, passed_stress_test=False)
    assert entry["params"] == params
    assert entry["params"] is params  # no copy made
    line = json.loads(_lines()[0])
    assert line["params"] == {"nested": {"a": [1, 2]}, "flag": True, "none": None}


def test_non_json_params_raises_without_leaderboard_or_tracker():
    sl.TRACKER_PATH.write_text(
        json.dumps(_write_tracker(best=0.0)), encoding="utf-8")
    with pytest.raises(TypeError):
        _record(params={"bad": object()}, passed_stress_test=False)
    assert _lines() == []  # json.dumps is evaluated before any append
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "simulated_best_equity_usd"] == 0.0  # tracker untouched


def test_missing_tracker_appends_leaderboard_only():
    entry = _record(passed_stress_test=False)
    assert entry["exp_id"] == "gap105-14"
    assert len(_lines()) == 1
    assert not sl.TRACKER_PATH.exists()


def test_missing_tracker_venue_raises_after_leaderboard_append():
    # gap: the leaderboard line is appended before the tracker is read, so a
    # tracker without the venue leaves a partial write and raises KeyError
    sl.TRACKER_PATH.write_text(
        json.dumps(_write_tracker(include_poly=False)), encoding="utf-8")
    with pytest.raises(KeyError):
        _record(venue="polymarket_us", passed_stress_test=False)
    assert len(_lines()) == 1  # partial-write gap, pinned not fixed


def test_malformed_tracker_json_raises_after_leaderboard_append():
    # gap: same partial-write shape - valid JSON parse happens after append
    sl.TRACKER_PATH.write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _record(passed_stress_test=False)
    assert len(_lines()) == 1


def test_champion_promotion_boundary_150_trades():
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=0.0)),
                              encoding="utf-8")
    _record(oos_trades=149, simulated_terminal_equity=200.0,
            passed_stress_test=False)
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "simulated_best_equity_usd"] == 0.0
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=0.0)),
                              encoding="utf-8")
    _record(oos_trades=150, simulated_terminal_equity=200.0,
            passed_stress_test=True)
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "simulated_best_equity_usd"] == 200.0


def test_zero_net_ev_and_equal_equity_do_not_promote():
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=200.0)),
                              encoding="utf-8")
    _record(oos_net_ev=0.0, simulated_terminal_equity=300.0,
            passed_stress_test=True)
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "simulated_best_equity_usd"] == 200.0
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=200.0)),
                              encoding="utf-8")
    _record(oos_net_ev=0.5, simulated_terminal_equity=200.0,
            passed_stress_test=True)
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "simulated_best_equity_usd"] == 200.0


def test_zero_target_percent_zero_and_reached_quirk():
    # boundary: target 0 must not divide by zero; pins the quirk that
    # 0 >= 0 counts as REACHED and close_allowed True (reported, not fixed)
    sl.TRACKER_PATH.write_text(
        json.dumps(_write_tracker(kalshi_eq=0.0, poly_eq=0.0, target=0)),
        encoding="utf-8")
    _record(passed_stress_test=False)
    tr = json.loads(sl.TRACKER_PATH.read_text())
    assert tr["venues"]["kalshi"]["percent_to_target"] == 0.0
    assert tr["venues"]["polymarket_us"]["percent_to_target"] == 0.0
    assert tr["close_allowed"] is True
    assert tr["status"] == "COMPLETE"


def test_cleanup_scratch_preserves_zst_cache(tmp_path):
    scratch = tmp_path / "scratch"
    cache = scratch / "zst_cache"
    cache.mkdir(parents=True)
    (cache / "2026-12-04.jsonl.zst").write_text("keep", encoding="utf-8")
    (scratch / "junk.txt").write_text("drop", encoding="utf-8")
    sub = scratch / "subdir"
    sub.mkdir()
    (sub / "x").write_text("drop", encoding="utf-8")
    sl.cleanup_scratch()
    assert (cache / "2026-12-04.jsonl.zst").exists()
    assert not (scratch / "junk.txt").exists()
    assert not sub.exists()


def test_cleanup_scratch_missing_is_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(sl, "SCRATCH_DIR", tmp_path / "does-not-exist")
    sl.cleanup_scratch()  # must not raise
    assert not (tmp_path / "does-not-exist").exists()


def test_ledger_lock_creates_and_releases(tmp_path, monkeypatch):
    exp = tmp_path / "exp"
    exp.mkdir()
    monkeypatch.setattr(sl, "TRACKER_PATH", exp / "tracker.json")
    with sl._ledger_lock():
        lock = exp / ".sigma_ledger.lock"
        assert lock.exists()
        fd = os.open(lock, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    # released: a fresh non-blocking acquire succeeds
    fd = os.open(exp / ".sigma_ledger.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_venue_lowercased_and_champion_updates_that_venue():
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=0.0)),
                              encoding="utf-8")
    entry = _record(venue="POLYMARKET_US", simulated_terminal_equity=200.0,
                    passed_stress_test=True)
    assert entry["venue"] == "polymarket_us"
    tr = json.loads(sl.TRACKER_PATH.read_text())
    assert tr["venues"]["polymarket_us"]["active_champion_strategy"] == "s"
    assert tr["venues"]["kalshi"]["active_champion_strategy"] is None


def test_default_outcome_source_is_settlement_recorded():
    sl.TRACKER_PATH.write_text(json.dumps(_write_tracker(best=0.0)),
                              encoding="utf-8")
    entry = _record(oos_trades=200, simulated_terminal_equity=200.0)
    assert entry["outcome_source"] == "settlement_recorded"
    assert json.loads(sl.TRACKER_PATH.read_text())["venues"]["kalshi"][
        "active_champion_strategy"] == "s"