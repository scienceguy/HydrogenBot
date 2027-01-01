#!/usr/bin/env python3
"""GAP37-24: Sigma ledger audit tests (path-isolated).

Tests for scripts/sigma_ledger.py. DRY only; every test writes to tmp_path and
never touches experiments/.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.sigma_ledger as sl


def _tracker_doc():
    return {
        "venues": {
            "kalshi": {
                "live_verified_equity_usd": 10000.0,
                "simulated_best_equity_usd": 10000.0,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.3077,
                "status": "IN_PROGRESS",
            },
            "polymarket_us": {
                "live_verified_equity_usd": 10000.0,
                "simulated_best_equity_usd": 10000.0,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.3077,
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
    tr.write_text(json.dumps(_tracker_doc(), indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(sl, "EXP_DIR", exp)
    monkeypatch.setattr(sl, "TRACKER_PATH", tr)
    monkeypatch.setattr(sl, "LEADERBOARD_PATH", exp / "sigma_leaderboard.jsonl")
    monkeypatch.setattr(sl, "SCRATCH_DIR", tmp_path / "scratch")


def test_cleanup_scratch_removes_debris():
    scratch = sl.SCRATCH_DIR
    scratch.mkdir(parents=True)
    (scratch / "debris.txt").write_text("debris")
    (scratch / "zst_cache").mkdir()
    sl.cleanup_scratch()
    assert (scratch / "zst_cache").is_dir()
    assert not (scratch / "debris.txt").exists()


def test_cleanup_scratch_no_debris():
    sl.SCRATCH_DIR.mkdir(parents=True)
    (sl.SCRATCH_DIR / "zst_cache").mkdir()
    sl.cleanup_scratch()
    assert (sl.SCRATCH_DIR / "zst_cache").is_dir()
    if sl.SCRATCH_DIR.exists():
        shutil.rmtree(sl.SCRATCH_DIR)


def test_record_experiment_result_valid():
    entry = sl.record_experiment_result(
        "test-exp-001", "kalshi", "test_strategy", {"param1": 1.0, "param2": 2.0},
        200, 0.5, 100.0, 150.0, 5.0, 2.0, True, "settlement_recorded",
    )
    expected_keys = {
        "timestamp", "exp_id", "venue", "strategy_name", "params",
        "oos_trades", "oos_net_ev", "oos_net_pnl",
        "simulated_terminal_equity", "max_drawdown_pct",
        "calmar_ratio", "passed_stress_test", "outcome_source",
    }
    assert set(entry.keys()) == expected_keys
    assert sl.TRACKER_PATH.exists()
    assert sl.LEADERBOARD_PATH.exists()


def test_record_experiment_result_venue_validation():
    with pytest.raises(ValueError, match="Unsupported venue"):
        sl.record_experiment_result(
            "exp-002", "binance", "strategy", {}, 100, 0.5, 50.0,
            100.0, 2.0, 3.0, True, "settlement_recorded",
        )


def test_exp_dir_is_parent_of_tracker_path():
    assert sl.TRACKER_PATH.parent == sl.EXP_DIR


def test_module_imports_successfully():
    assert sl is not None


def test_required_functions_exist():
    for fn in ("cleanup_scratch", "record_experiment_result"):
        assert hasattr(sl, fn) and callable(getattr(sl, fn))
