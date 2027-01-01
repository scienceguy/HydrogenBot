#!/usr/bin/env python3
"""Tests for scripts/sigma_ledger.py - path-isolated ledger/tracker invariants.

Covers record_experiment_result invariants: leaderboard JSONL append, tracker
update conditions, close_allowed gate ($3.25M venue parity), and DRY-only.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.sigma_ledger as sl


def _make_tracker(kalshi_eq=0.0, poly_eq=0.0, best_eq=0.0):
    return {
        "venues": {
            "kalshi": {
                "live_verified_equity_usd": kalshi_eq,
                "simulated_best_equity_usd": best_eq,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.0,
                "status": "IN_PROGRESS",
            },
            "polymarket_us": {
                "live_verified_equity_usd": poly_eq,
                "simulated_best_equity_usd": best_eq,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.0,
                "status": "IN_PROGRESS",
            },
        },
        "terminal_target_usd": 3250000.0,
        "close_allowed": False,
        "status": "ACTIVE_UNTIL_REACHED",
    }


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    exp = tmp_path / "experiments"
    exp.mkdir()
    tr = exp / "sigma_milestone_tracker.json"
    tr.write_text(json.dumps(_make_tracker(), indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(sl, "EXP_DIR", exp)
    monkeypatch.setattr(sl, "TRACKER_PATH", tr)
    monkeypatch.setattr(sl, "LEADERBOARD_PATH", exp / "sigma_leaderboard.jsonl")
    monkeypatch.setattr(sl, "SCRATCH_DIR", tmp_path / "scratch")


def test_record_result_appends_to_leaderboard():
    sl.record_experiment_result(
        exp_id="test-gap4-001", venue="kalshi", strategy_name="test_strategy",
        params={"band": (70, 80)}, oos_trades=200, oos_net_ev=0.5,
        oos_net_pnl=100.0, simulated_terminal_equity=1000.0,
        max_drawdown_pct=5.0, calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    lines = sl.LEADERBOARD_PATH.read_text(encoding="utf-8").strip().split("\n")
    parsed = json.loads(lines[-1])
    assert parsed["exp_id"] == "test-gap4-001"
    assert parsed["venue"] == "kalshi"
    assert parsed["passed_stress_test"] is True


def test_tracker_updates_on_passed_stress():
    sl.TRACKER_PATH.write_text(json.dumps(_make_tracker(kalshi_eq=100.0, best_eq=50.0)), encoding="utf-8")
    sl.record_experiment_result(
        exp_id="test-gap4-002", venue="kalshi", strategy_name="better_strategy",
        params={"band": (70, 80)}, oos_trades=200, oos_net_ev=0.5,
        oos_net_pnl=100.0, simulated_terminal_equity=200.0,
        max_drawdown_pct=5.0, calmar_ratio=2.5, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    kalshi = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))["venues"]["kalshi"]
    assert kalshi["simulated_best_equity_usd"] == 200.0
    assert kalshi["active_champion_strategy"] == "better_strategy"
    assert kalshi["best_oos_net_ev_per_trade"] == 0.5
    assert kalshi["best_oos_calmar"] == 2.5


def test_near_target_percent_calc():
    sl.TRACKER_PATH.write_text(json.dumps(_make_tracker(kalshi_eq=1_000_000.0)), encoding="utf-8")
    sl.record_experiment_result(
        exp_id="test-gap4-003", venue="kalshi", strategy_name="test_strategy",
        params={}, oos_trades=200, oos_net_ev=0.5, oos_net_pnl=100.0,
        simulated_terminal_equity=100.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    updated = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
    pct = updated["venues"]["kalshi"]["percent_to_target"]
    assert abs(pct - 30.7692) < 0.01


def test_both_venues_reach_target_closes_allowed():
    tracker = _make_tracker(kalshi_eq=3_250_000.0, poly_eq=3_250_001.0)
    tracker["venues"]["kalshi"]["status"] = "REACHED"
    sl.TRACKER_PATH.write_text(json.dumps(tracker), encoding="utf-8")
    sl.record_experiment_result(
        exp_id="test-gap4-004", venue="polymarket_us", strategy_name="final_strategy",
        params={}, oos_trades=200, oos_net_ev=0.5, oos_net_pnl=100.0,
        simulated_terminal_equity=100.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    updated = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
    assert updated["close_allowed"] is True
    assert updated["status"] == "COMPLETE"


def test_venue_validation():
    with pytest.raises(ValueError, match="Unsupported venue"):
        sl.record_experiment_result(
            exp_id="test-gap4-005", venue="binance", strategy_name="test_strategy",
            params={}, oos_trades=200, oos_net_ev=0.5, oos_net_pnl=100.0,
            simulated_terminal_equity=100.0, max_drawdown_pct=5.0,
            calmar_ratio=2.0, passed_stress_test=True,
        )


def test_no_trades_below_150_no_tracker_update():
    sl.TRACKER_PATH.write_text(json.dumps(_make_tracker(kalshi_eq=100.0, best_eq=50.0)), encoding="utf-8")
    sl.record_experiment_result(
        exp_id="test-gap4-006", venue="kalshi", strategy_name="test_strategy",
        params={}, oos_trades=100, oos_net_ev=0.5, oos_net_pnl=100.0,
        simulated_terminal_equity=200.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    kalshi = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))["venues"]["kalshi"]
    assert kalshi["simulated_best_equity_usd"] == 50.0


def test_negative_oos_ev_no_tracker_update():
    sl.TRACKER_PATH.write_text(json.dumps(_make_tracker(kalshi_eq=100.0, best_eq=50.0)), encoding="utf-8")
    sl.record_experiment_result(
        exp_id="test-gap4-007", venue="kalshi", strategy_name="test_strategy",
        params={}, oos_trades=200, oos_net_ev=-0.1, oos_net_pnl=100.0,
        simulated_terminal_equity=200.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    kalshi = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))["venues"]["kalshi"]
    assert kalshi["simulated_best_equity_usd"] == 50.0


def test_leaderboard_jsonl_format():
    if sl.LEADERBOARD_PATH.exists():
        sl.LEADERBOARD_PATH.unlink()
    sl.record_experiment_result(
        exp_id="test-gap4-008", venue="kalshi", strategy_name="test_strategy",
        params={}, oos_trades=200, oos_net_ev=0.5, oos_net_pnl=100.0,
        simulated_terminal_equity=100.0, max_drawdown_pct=5.0,
        calmar_ratio=2.0, passed_stress_test=True,
        outcome_source="settlement_recorded",
    )
    lines = sl.LEADERBOARD_PATH.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 1
    entry = json.loads(lines[0])
    for field in (
        "timestamp", "exp_id", "venue", "strategy_name", "params",
        "oos_trades", "oos_net_ev", "oos_net_pnl", "simulated_terminal_equity",
        "max_drawdown_pct", "calmar_ratio", "passed_stress_test", "outcome_source",
    ):
        assert field in entry


def test_cleanup_scratch_removes_dir():
    sl.SCRATCH_DIR.mkdir(parents=True)
    sl.cleanup_scratch()
    assert not sl.SCRATCH_DIR.exists()
