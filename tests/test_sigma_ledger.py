#!/usr/bin/env python3
"""Tests for scripts/sigma_ledger.py — experiment result recording and milestone tracking.

Invariants:
- record_experiment_result always appends to leaderboard JSONL (newline-delimited).
- tracker (sigma_milestone_tracker.json) updates ONLY on passed_stress_test with >=150 trades,
  oos_net_ev > 0, and simulated_terminal_equity > current best.
- close_allowed stays False unless BOTH venues reach $3.25M (live_verified_equity_usd).
- DRY only: no live orders, no live venue writes.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.sigma_ledger import record_experiment_result


def _make_tracker(tmp_path, kalshi_equity=0.0, poly_equity=0.0, best_eq=0.0):
    """Create a minimal valid tracker file for testing."""
    import scripts.sigma_ledger as sl
    tracker = {
        "venues": {
            "kalshi": {
                "live_verified_equity_usd": kalshi_equity,
                "simulated_best_equity_usd": best_eq,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.0,
                "status": "ACTIVE",
            },
            "polymarket_us": {
                "live_verified_equity_usd": poly_equity,
                "simulated_best_equity_usd": best_eq,
                "active_champion_strategy": None,
                "best_oos_net_ev_per_trade": 0.0,
                "best_oos_calmar": 0.0,
                "percent_to_target": 0.0,
                "status": "ACTIVE",
            },
        },
        "terminal_target_usd": 3_250_000,
        "close_allowed": False,
        "status": "ACTIVE_UNTIL_REACHED",
    }
    sl.TRACKER_PATH.write_text(json.dumps(tracker, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    """Isolate leaderboard/tracker paths to a temp directory."""
    import scripts.sigma_ledger as sl
    sl.LEADERBOARD_PATH = tmp_path / "sigma_leaderboard.jsonl"
    sl.TRACKER_PATH = tmp_path / "sigma_milestone_tracker.json"
    sl.EXP_DIR = tmp_path / "experiments"
    sl.SCRATCH_DIR = tmp_path / "scratch"
    sl.EXP_DIR.mkdir(parents=True, exist_ok=True)


class TestRecordExperimentResultBasic:
    """Core recording logic: leaderboard always appended; tracker updates only on pass."""

    def test_always_appends_leaderboard_jsonl(self, tmp_path):
        """Leaderboard entry is written with newline; entry is valid JSON."""
        import scripts.sigma_ledger as sl

        entry = record_experiment_result(
            exp_id="test_001",
            venue="KALSHI",
            strategy_name="test_strat",
            params={"key": "value"},
            oos_trades=200,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1100.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        assert sl.LEADERBOARD_PATH.exists()
        lines = sl.LEADERBOARD_PATH.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["exp_id"] == "test_001"
        assert record["venue"] == "kalshi"
        assert record["passed_stress_test"] is True
        # Verify newline at end
        raw = sl.LEADERBOARD_PATH.read_bytes()
        assert raw.endswith(b"\n")

    def test_tracker_updates_on_passed_stress_test_150_trades_higher_equity(self, tmp_path):
        """Tracker updates simulated_best_equity only when passed_stress_test=True, oos_trades>=150,
        oos_net_ev>0, and simulated_terminal_equity > current best."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, best_eq=0.0)

        # First call: passes all conditions → tracker should update
        record_experiment_result(
            exp_id="test_002",
            venue="KALSHI",
            strategy_name="strat_a",
            params={},
            oos_trades=150,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1100.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["venues"]["kalshi"]["simulated_best_equity_usd"] == 1100.0
        assert tracker_data["venues"]["kalshi"]["active_champion_strategy"] == "strat_a"
        assert tracker_data["venues"]["kalshi"]["best_oos_net_ev_per_trade"] == 0.05
        assert tracker_data["venues"]["kalshi"]["best_oos_calmar"] == 2.0

        # Second call: oos_trades < 150 → tracker should NOT update best equity
        record_experiment_result(
            exp_id="test_003",
            venue="KALSHI",
            strategy_name="strat_b",
            params={},
            oos_trades=50,
            oos_net_ev=0.10,
            oos_net_pnl=200.0,
            simulated_terminal_equity=1200.0,
            max_drawdown_pct=3.0,
            calmar_ratio=3.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["venues"]["kalshi"]["simulated_best_equity_usd"] == 1100.0
        assert tracker_data["venues"]["kalshi"]["active_champion_strategy"] == "strat_a"

    def test_tracker_updates_only_when_all_conditions_met(self, tmp_path):
        """If passed_stress_test=False or net_ev<=0 or equity not higher, tracker stays read-only."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, best_eq=0.0)

        record_experiment_result(
            exp_id="test_004",
            venue="KALSHI",
            strategy_name="strat_no_pass",
            params={},
            oos_trades=200,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1500.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=False,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["venues"]["kalshi"]["simulated_best_equity_usd"] == 0.0

    def test_net_ev_not_positive_blocks_tracker(self, tmp_path):
        """oos_net_ev <= 0 prevents tracker update even with passed_stress_test and enough trades."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, best_eq=0.0)

        record_experiment_result(
            exp_id="test_005",
            venue="KALSHI",
            strategy_name="strat_neg_ev",
            params={},
            oos_trades=200,
            oos_net_ev=-0.01,
            oos_net_pnl=50.0,
            simulated_terminal_equity=1100.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["venues"]["kalshi"]["simulated_best_equity_usd"] == 0.0

    def test_equity_not_higher_blocks_tracker(self, tmp_path):
        """simulated_terminal_equity <= current best prevents update even with passed_stress_test."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, best_eq=1100.0)

        record_experiment_result(
            exp_id="test_006",
            venue="KALSHI",
            strategy_name="strat_lower_eq",
            params={},
            oos_trades=200,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1000.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["venues"]["kalshi"]["simulated_best_equity_usd"] == 1100.0


class TestCloseAllowedLogic:
    """close_allowed governance: both venues must reach $3.25M live_verified_equity_usd."""

    def test_close_allowed_when_both_venues_reach_target(self, tmp_path):
        """close_allowed becomes True when record_experiment_result processes a tracker
        where both venues have live_verified_equity_usd >= 3_250_000."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, kalshi_equity=3_250_000, poly_equity=3_250_000)

        record_experiment_result(
            exp_id="test_007",
            venue="KALSHI",
            strategy_name="strat_final",
            params={},
            oos_trades=200,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1100.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["close_allowed"] is True
        assert tracker_data["status"] == "COMPLETE"

    def test_close_allowed_remains_false_when_one_venue_below(self, tmp_path):
        """close_allowed stays False if either venue is below $3.25M."""
        import scripts.sigma_ledger as sl

        _make_tracker(tmp_path, kalshi_equity=3_250_000, poly_equity=3_200_000)

        record_experiment_result(
            exp_id="test_008",
            venue="KALSHI",
            strategy_name="strat_partial",
            params={},
            oos_trades=200,
            oos_net_ev=0.05,
            oos_net_pnl=100.0,
            simulated_terminal_equity=1100.0,
            max_drawdown_pct=5.0,
            calmar_ratio=2.0,
            passed_stress_test=True,
        )

        tracker_data = json.loads(sl.TRACKER_PATH.read_text(encoding="utf-8"))
        assert tracker_data["close_allowed"] is False
        assert tracker_data["status"] == "ACTIVE_UNTIL_REACHED"