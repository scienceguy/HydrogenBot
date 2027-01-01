#!/usr/bin/env python3
"""Dual-venue milestone tracker consistency checks (DRY, tmp_path isolated)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.sigma_ledger as sl


def _tracker(kalshi_eq, poly_eq, include_poly=True):
    venues = {
        "kalshi": {
            "live_verified_equity_usd": kalshi_eq,
            "simulated_best_equity_usd": 10000.0,
            "active_champion_strategy": None,
            "best_oos_net_ev_per_trade": 0.0,
            "best_oos_calmar": 0.0,
            "percent_to_target": 0.0,
            "status": "IN_PROGRESS",
        }
    }
    if include_poly:
        venues["polymarket_us"] = {
            "live_verified_equity_usd": poly_eq,
            "simulated_best_equity_usd": 10000.0,
            "active_champion_strategy": None,
            "best_oos_net_ev_per_trade": 0.0,
            "best_oos_calmar": 0.0,
            "percent_to_target": 0.0,
            "status": "IN_PROGRESS",
        }
    return {
        "venues": venues,
        "terminal_target_usd": 3250000.0,
        "close_allowed": False,
        "status": "ACTIVE_UNTIL_REACHED",
    }


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    exp = tmp_path / "experiments"
    exp.mkdir()
    monkeypatch.setattr(sl, "EXP_DIR", exp)
    monkeypatch.setattr(sl, "TRACKER_PATH", exp / "sigma_milestone_tracker.json")
    monkeypatch.setattr(sl, "LEADERBOARD_PATH", exp / "sigma_leaderboard.jsonl")
    monkeypatch.setattr(sl, "SCRATCH_DIR", tmp_path / "scratch")


def _record():
    return sl.record_experiment_result(
        exp_id="sync-1", venue="kalshi", strategy_name="s", params={},
        oos_trades=200, oos_net_ev=0.01, oos_net_pnl=10.0,
        simulated_terminal_equity=10500.0, max_drawdown_pct=2.0,
        calmar_ratio=1.0, passed_stress_test=False,
        outcome_source="model_prob_mc",
    )


def test_updates_percent_for_both_venues_each_record():
    sl.TRACKER_PATH.write_text(json.dumps(_tracker(10000.0, 1625000.0)), encoding="utf-8")
    _record()
    tr = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
    assert abs(tr["venues"]["kalshi"]["percent_to_target"] - 0.3077) < 0.01
    assert abs(tr["venues"]["polymarket_us"]["percent_to_target"] - 50.0) < 0.01
    assert tr["close_allowed"] is False
    assert tr["status"] == "ACTIVE_UNTIL_REACHED"


def test_missing_poly_venue_does_not_crash_and_keeps_close_false():
    sl.TRACKER_PATH.write_text(json.dumps(_tracker(1000000.0, 0.0, include_poly=False)), encoding="utf-8")
    _record()
    tr = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
    assert abs(tr["venues"]["kalshi"]["percent_to_target"] - 30.7692) < 0.01
    assert tr["close_allowed"] is False
    assert tr["status"] == "ACTIVE_UNTIL_REACHED"


def test_both_venues_at_target_marks_reached_and_close_allowed():
    sl.TRACKER_PATH.write_text(json.dumps(_tracker(3250000.0, 3250000.0)), encoding="utf-8")
    _record()
    tr = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
    assert tr["close_allowed"] is True
    assert tr["status"] == "COMPLETE"
    for v in ("kalshi", "polymarket_us"):
        assert tr["venues"][v]["status"] == "REACHED"
        assert tr["venues"][v]["percent_to_target"] == 100.0
