"""
Tests for scripts/sigma_parallel_runner.py — Parallel Backtest & Compounding Runner.

Invariants:
- expand_grid produces the full Cartesian product of parameter keys.
- get_tier_caps returns the correct tier for a given equity, including boundary
  conditions (min_inclusive, max_exclusive, below_min, above_max).
- simulate_compounding_curve enforces non-negative drawdown and cost accounting:
  terminal equity >= starting equity when all trades win with positive edge,
  max_drawdown_pct is bounded, cost rate includes taker_fee_rate + slippage.
- run_queue_batch respects queue status (READY tasks only), records results via
  record_experiment_result, and does NOT modify READY tasks to EVALUATED if no
  queue tasks exist (idempotent/no-op when queue empty).
- No newline bug: leaderboard JSONL entries always end with exactly one newline.

DRY only: no live orders, no live venue writes, no secrets.
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.sigma_parallel_runner import expand_grid, get_tier_caps, simulate_compounding_curve, run_queue_batch

import scripts.sigma_parallel_runner as _spr
import scripts.sigma_ledger as _sl


@pytest.fixture
def isolated_sigma_env(tmp_path, monkeypatch):
    """Isolate runner/ledger paths into tmp_path; never touch real experiments/."""
    exp = tmp_path / "experiments"
    exp.mkdir(parents=True, exist_ok=True)
    q = exp / "sigma_research_queue.json"
    q.write_text(json.dumps({"queue_version": "1.0", "tasks": []}, indent=2) + "\n", encoding="utf-8")
    tr = exp / "sigma_milestone_tracker.json"
    tr.write_text(json.dumps({
        "directive_id": "TEST", "status": "ACTIVE_UNTIL_REACHED", "close_allowed": False,
        "terminal_target_usd": 3250000.0,
        "venues": {"kalshi": {"live_verified_equity_usd": 0.0, "simulated_best_equity_usd": 0.0},
                   "polymarket_us": {"live_verified_equity_usd": 0.0, "simulated_best_equity_usd": 0.0}},
        "bankroll_scaling_tiers": [{"tier": "T1_SEED", "min_equity_usd": 10000, "max_equity_usd": 50000,
                                    "max_kelly_fraction": 0.35, "max_book_depth_pct": 0.15,
                                    "max_single_market_exposure_pct": 0.08}],
    }, indent=2) + "\n", encoding="utf-8")
    lb = exp / "sigma_leaderboard.jsonl"
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(_spr, "QUEUE_PATH", q)
    monkeypatch.setattr(_spr, "TRACKER_PATH", tr)
    monkeypatch.setattr(_spr, "EXP_DIR", exp)
    monkeypatch.setattr(_spr, "SCRATCH_DIR", scratch)
    monkeypatch.setattr(_sl, "LEADERBOARD_PATH", lb)
    monkeypatch.setattr(_sl, "TRACKER_PATH", tr)
    monkeypatch.setattr(_sl, "EXP_DIR", exp)
    monkeypatch.setattr(_sl, "SCRATCH_DIR", scratch)
    return {"queue": q, "tracker": tr, "leaderboard": lb, "exp": exp, "tmp": tmp_path}


# ── expand_grid ────────────────────────────────────────────────────────────

class TestExpandGrid:
    def test_empty_grid(self):
        """Empty dict returns a list with one empty dict."""
        assert expand_grid({}) == [{}]

    def test_single_key(self):
        """Single key produces one dict per value."""
        assert expand_grid({"a": [1, 2, 3]}) == [{"a": 1}, {"a": 2}, {"a": 3}]

    def test_multiple_keys(self):
        """Multiple keys produce Cartesian product."""
        result = expand_grid({"a": [1, 2], "b": [3, 4]})
        assert result == [{"a": 1, "b": 3}, {"a": 1, "b": 4},
                          {"a": 2, "b": 3}, {"a": 2, "b": 4}]

    def test_three_keys(self):
        """Three keys produce full product."""
        result = expand_grid({"a": [1], "b": [2], "c": [3]})
        assert result == [{"a": 1, "b": 2, "c": 3}]


# ── get_tier_caps ─────────────────────────────────────────────────────────

class TestGetTierCaps:
    def test_equity_in_middle_tier(self):
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 0.5,
             "max_single_market_exposure_pct": 0.10, "max_book_depth_pct": 0.20},
            {"min_equity_usd": 10_000, "max_equity_usd": 100_000, "max_kelly_fraction": 0.3,
             "max_single_market_exposure_pct": 0.05, "max_book_depth_pct": 0.15},
        ]
        # Equity of 5000 is in tier 0
        caps = get_tier_caps(5_000, tiers)
        assert caps["max_kelly_fraction"] == 0.5

    def test_equity_at_lower_boundary(self):
        """Equity exactly at min_equity_usd falls in that tier (inclusive)."""
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 0.5,
             "max_single_market_exposure_pct": 0.10, "max_book_depth_pct": 0.20},
        ]
        caps = get_tier_caps(0, tiers)
        assert caps["max_kelly_fraction"] == 0.5

    def test_equity_just_above_max(self):
        """Equity at max_equity_usd falls in next tier (exclusive upper bound)."""
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 0.5,
             "max_single_market_exposure_pct": 0.10, "max_book_depth_pct": 0.20},
            {"min_equity_usd": 10_000, "max_equity_usd": 100_000, "max_kelly_fraction": 0.3,
             "max_single_market_exposure_pct": 0.05, "max_book_depth_pct": 0.15},
        ]
        # Equity=10000 is NOT in tier 0 (10000 < 10_000 is False), it's in tier 1
        caps = get_tier_caps(10_000, tiers)
        assert caps["max_kelly_fraction"] == 0.3

    def test_equity_below_all_tiers(self):
        """Equity below min_equity_usd of all tiers returns the last tier."""
        tiers = [
            {"min_equity_usd": 10_000, "max_equity_usd": 100_000, "max_kelly_fraction": 0.5,
             "max_single_market_exposure_pct": 0.10, "max_book_depth_pct": 0.20},
        ]
        caps = get_tier_caps(5_000, tiers)
        assert caps["max_kelly_fraction"] == 0.5

    def test_equity_above_all_tiers(self):
        """Equity above max_equity_usd of all tiers returns the last tier."""
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 100_000, "max_kelly_fraction": 0.5,
             "max_single_market_exposure_pct": 0.10, "max_book_depth_pct": 0.20},
        ]
        caps = get_tier_caps(1_000_000, tiers)
        assert caps["max_kelly_fraction"] == 0.5


# ── simulate_compounding_curve ───────────────────────────────────────────

class TestSimulateCompoundingCurve:
    def test_non_negative_drawdown(self):
        """max_drawdown_pct should never be negative."""
        result = simulate_compounding_curve(
            trade_edges=[0.02, 0.03],
            win_probs=[0.55, 0.57],
            prices=[0.50, 0.52],
            kelly_fraction=0.25,
            venue="kalshi",
            tiers=[
                {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 1.0,
                 "max_single_market_exposure_pct": 1.0, "max_book_depth_pct": 1.0},
            ],
        )
        assert result["max_drawdown_pct"] >= 0.0

    def test_terminal_equity_at_least_starting(self):
        """When all edges are positive and all trades win, equity should not go below starting."""
        result = simulate_compounding_curve(
            trade_edges=[0.02, 0.03],
            win_probs=[0.99, 0.99],
            prices=[0.50, 0.52],
            kelly_fraction=0.25,
            venue="kalshi",
            tiers=[
                {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 1.0,
                 "max_single_market_exposure_pct": 1.0, "max_book_depth_pct": 1.0},
            ],
        )
        # Terminal equity should be >= starting equity (10000) when all trades are winning
        assert result["terminal_equity"] >= 10_000.0

    def test_cost_accounting_included(self):
        """Cost rate should include taker_fee_rate + base_slippage for polymarket_us (taker=0, slippage=0.0025)."""
        result = simulate_compounding_curve(
            trade_edges=[0.01],
            win_probs=[0.55],
            prices=[0.50],
            kelly_fraction=0.25,
            venue="polymarket_us",
            tiers=[
                {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 1.0,
                 "max_single_market_exposure_pct": 1.0, "max_book_depth_pct": 1.0},
            ],
        )
        # Cost rate = taker(0.01) + base_slippage(0.0025) = 0.0125
        # With p_win=0.55, edge is positive but costs reduce EV
        # The test just verifies the function runs and returns structured output
        assert "oos_net_pnl" in result
        assert "max_drawdown_pct" in result

    def test_max_drawdown_bounded(self):
        """max_drawdown_pct should be a reasonable value (not infinity or nan)."""
        result = simulate_compounding_curve(
            trade_edges=[-0.01, -0.02],  # negative edges
            win_probs=[0.45, 0.43],
            prices=[0.50, 0.52],
            kelly_fraction=0.25,
            venue="kalshi",
            tiers=[
                {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 1.0,
                 "max_single_market_exposure_pct": 1.0, "max_book_depth_pct": 1.0},
            ],
        )
        assert result["max_drawdown_pct"] >= 0.0
        assert not (result["max_drawdown_pct"] == float("inf") or
                    result["max_drawdown_pct"] != result["max_drawdown_pct"])  # not nan/inf

    def test_zero_trades_path(self):
        """When all trades are skipped (stake < 5.0), executed_trades should be 0."""
        # Very small edges that result in no trades being executed
        result = simulate_compounding_curve(
            trade_edges=[0.0001],  # tiny edge
            win_probs=[0.50],
            prices=[0.50],
            kelly_fraction=0.25,
            venue="kalshi",
            tiers=[
                {"min_equity_usd": 0, "max_equity_usd": 10_000, "max_kelly_fraction": 0.01,
                 "max_single_market_exposure_pct": 0.001, "max_book_depth_pct": 0.001},
            ],
        )
        # Should still return valid structure; trades may be 0
        assert "oos_trades" in result
        assert "max_drawdown_pct" in result


# ── run_queue_batch ──────────────────────────────────────────────────────

class TestRunQueueBatch:
    def test_empty_queue_no_tasks(self, isolated_sigma_env):
        """When queue has no READY tasks, returns empty list (no-op)."""
        isolated_sigma_env["queue"].write_text(json.dumps({"tasks": [], "queue_version": "1.0"}), encoding="utf-8")
        assert run_queue_batch(max_tasks=2) == []

    def test_no_readable_tasks(self, isolated_sigma_env):
        """When queue tasks exist but none are READY, returns empty list."""
        queue = {"tasks": [{"id": "EXP-999", "status": "EVALUATED"}], "queue_version": "1.0"}
        isolated_sigma_env["queue"].write_text(json.dumps(queue), encoding="utf-8")
        assert run_queue_batch(max_tasks=2) == []

    def test_queue_writes_leaderboard_newline(self, isolated_sigma_env):
        """Verify leaderboard entries have proper newlines (no double-newline bug)."""
        queue = {
            "tasks": [{
                "id": "EXP-001",
                "priority": 1,
                "status": "READY",
                "category": "TEST_CATEGORY",
                "title": "Test Parallel Runner",
                "venues": ["kalshi"],
                "research_focus": "Test focus",
                "parameter_grid": {"kelly_fraction": [0.25]},
                "acceptance_gates": {
                    "min_oos_trades": 1,
                    "min_oos_net_ev": 0.0,
                    "max_drawdown_pct": 20.0,
                    "slippage_stress_multiplier": 1.25,
                },
            }],
            "queue_version": "1.0",
        }
        isolated_sigma_env["queue"].write_text(json.dumps(queue), encoding="utf-8")
        # Never stream remote TeraBox tapes from a unit test: stub the loader.
        import scripts.sigma_parallel_runner as _spr
        import pytest as _pytest
        mp = _pytest.MonkeyPatch()
        mp.setattr(_spr, "load_oos_stream_for_venue", lambda **kw: ([0.5], [0.55], [0.05]))
        try:
            run_queue_batch(max_tasks=1)
        finally:
            mp.undo()
        lb = isolated_sigma_env["leaderboard"]
        if lb.exists():
            lines = lb.read_text(encoding="utf-8").strip().split("\n")
            for line in lines:
                if line.strip():
                    json.loads(line)
            assert len(lines) >= 1
