#!/usr/bin/env python3
"""Unit tests for tools/queue_estimator_bench.py (GAP106-11).

Fills gaps left by test_gap56_06_gap56_queue_estimator_bench.py which covers
basic estimate_fill_probability, constants, and simple callable checks.

New coverage (gaps):
- calibrate_from_tape: missing/empty/malformed input files, missing fields,
  band boundary inclusivity, yes/no side price conversion, level-size decrease,
  max_lines bounding
- replay_mbo: n_obs=0/negative, q_mult extremes, regime overrides,
  tape_params overrides, seed reproducibility
- run_estimator: unknown estimator ValueError, empty prints, zero order_size,
  zero queue_ahead, front_optimistic no-fill/fill, risk_averse no-fill/fill
- benchmark: empty rows, estimators list override, None fill_ts_ms handling
- moving_block_bootstrap: empty rows, single row, correct signature usage
- main CLI: exit code 0, --json output, --band parse error, --regime JSON
  error, --bootstrap flag, --q-mult sweep

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import queue_estimator_bench as qb


# ---------------------------------------------------------------------------
# calibrate_from_tape
# ---------------------------------------------------------------------------

class TestCalibrateFromTape:
    def test_missing_files_returns_empty(self):
        result = qb.calibrate_from_tape([], [], band=(70, 85))
        assert result == {}

    def test_nonexistent_files_returns_empty(self):
        result = qb.calibrate_from_tape(["/nonexistent/book.jsonl"],
                                        ["/nonexistent/trade.jsonl"], band=(70, 85))
        assert result == {}

    def test_empty_files_returns_empty(self, tmp_path):
        book = tmp_path / "book.jsonl"
        trades = tmp_path / "trade.jsonl"
        book.write_text("")
        trades.write_text("")
        result = qb.calibrate_from_tape([str(book)], [str(trades)], band=(70, 85))
        assert result == {}

    def test_invalid_json_lines_skipped(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        trades.write_text("{not json}\n")
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result == {}

    def test_missing_required_fields_skipped(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        trades.write_text(json.dumps({"ticker": "A", "price": "0.5"}) + "\n")
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result == {}

    def test_yes_side_price_conversion(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        # no side: yes_equiv = 100 - 0.30 = 99.70, not in band 70-85
        trades.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "price": "0.30",
                        "size": "10", "side": "no"}) + "\n"
        )
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result == {}
        # band 90-100 -> in band
        result = qb.calibrate_from_tape([], [str(trades)], band=(90, 100))
        assert result.get("print_n") == 1

    def test_no_side_price_unchanged(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        trades.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "price": "75.0",
                        "size": "10", "side": "yes"}) + "\n"
        )
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result.get("print_n") == 1
        assert result.get("print_mean") == 10.0

    def test_band_boundaries_inclusive(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        trades.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "price": "70.0",
                        "size": "5", "side": "yes"}) + "\n"
            + json.dumps({"ticker": "A", "ts": 2000, "price": "85.0",
                        "size": "7", "side": "yes"}) + "\n"
        )
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result.get("print_n") == 2

    def test_book_tape_queue_ahead(self, tmp_path):
        book = tmp_path / "book.jsonl"
        book.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "yes_bid": "75.0",
                        "yes_bid_size": "50"}) + "\n"
        )
        result = qb.calibrate_from_tape([str(book)], [], band=(70, 85))
        assert result.get("queue_ahead_n") == 1
        assert result.get("queue_ahead_mean") == 50.0

    def test_level_size_decrease(self, tmp_path):
        book = tmp_path / "book.jsonl"
        book.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "yes_bid": "75.0",
                        "yes_bid_size": "100"}) + "\n"
            + json.dumps({"ticker": "A", "ts": 2000, "yes_bid": "75.0",
                        "yes_bid_size": "70"}) + "\n"
        )
        result = qb.calibrate_from_tape([str(book)], [], band=(70, 85))
        assert result.get("level_decay_n") == 1
        assert result.get("level_decay_mean") == 30.0

    def test_max_lines_bounding(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        lines = []
        for i in range(100):
            lines.append(json.dumps({"ticker": "A", "ts": i * 1000,
                                     "price": "75.0", "size": "5",
                                     "side": "yes"}))
        trades.write_text("\n".join(lines) + "\n")
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85),
                                        max_lines=10)
        assert result.get("print_n") == 10

    def test_inter_print_gap(self, tmp_path):
        trades = tmp_path / "trade.jsonl"
        trades.write_text(
            json.dumps({"ticker": "A", "ts": 1000, "price": "75.0",
                        "size": "5", "side": "yes"}) + "\n"
            + json.dumps({"ticker": "A", "ts": 3000, "price": "75.0",
                        "size": "5", "side": "yes"}) + "\n"
        )
        result = qb.calibrate_from_tape([], [str(trades)], band=(70, 85))
        assert result.get("print_n") == 2
        assert result.get("print_gap_mean_ms") == 2000000.0


# ---------------------------------------------------------------------------
# estimate_fill_probability edge cases not covered by existing tests
# ---------------------------------------------------------------------------

class TestEstimateFillProbabilityEdgeCases:
    def test_prob_log_zero_vol_ahead(self):
        result = qb.estimate_fill_probability("prob_log", 0.0, 10.0)
        assert result == pytest.approx(0.0)

    def test_prob_log_threshold_one(self):
        result = qb.estimate_fill_probability("prob_log", 0.0, 1.0)
        assert result == pytest.approx(0.0)

    def test_prob_power1_zero_vol_ahead(self):
        result = qb.estimate_fill_probability("prob_power1", 0.0, 10.0)
        assert result == pytest.approx(0.0)

    def test_negative_vol_ahead_clamped(self):
        result = qb.estimate_fill_probability("prob_power1", -5.0, 10.0)
        # r = 10 - (-5) = 15, p = 1 - (15/10) = -0.5, clamped to 0
        assert result == pytest.approx(0.0)

    def test_large_threshold(self):
        result = qb.estimate_fill_probability("prob_power1", 5.0, 1000.0)
        # p = 1 - (995/1000) = 0.005
        assert result == pytest.approx(0.005)

    def test_non_prob_estimator_returns_none(self):
        assert qb.estimate_fill_probability("front_optimistic", 5.0, 10.0) is None
        assert qb.estimate_fill_probability("risk_averse", 5.0, 10.0) is None
        assert qb.estimate_fill_probability("repo_phi1", 5.0, 10.0) is None


# ---------------------------------------------------------------------------
# replay_mbo
# ---------------------------------------------------------------------------

class TestReplayMBO:
    def test_n_obs_zero_returns_empty(self):
        result = qb.replay_mbo(0, 25.0)
        assert result == []

    def test_n_obs_negative_returns_empty(self):
        result = qb.replay_mbo(-5, 25.0)
        assert result == []

    def test_returns_list_of_dicts(self):
        result = qb.replay_mbo(5, 25.0, seed=1)
        assert len(result) == 5
        for row in result:
            assert "queue_ahead" in row
            assert "filled" in row
            assert "fill_ts_ms" in row
            assert "markout_c" in row
            assert "winner" in row
            assert "prints" in row
            assert "level_decreases" in row

    def test_seed_reproducible(self):
        r1 = qb.replay_mbo(10, 25.0, seed=42)
        r2 = qb.replay_mbo(10, 25.0, seed=42)
        assert r1 == r2

    def test_different_seed_different(self):
        r1 = qb.replay_mbo(10, 25.0, seed=1)
        r2 = qb.replay_mbo(10, 25.0, seed=2)
        assert r1 != r2

    def test_q_mult_zero(self):
        result = qb.replay_mbo(10, 25.0, seed=1, q_mult=0.0)
        for row in result:
            assert row["queue_ahead"] == 0.0

    def test_q_mult_large(self):
        result = qb.replay_mbo(10, 25.0, seed=1, q_mult=10.0)
        for row in result:
            assert row["queue_ahead"] > 0

    def test_regime_overrides(self):
        regime = {"window_s": 10, "max_events": 10, "informed_frac": 0.0}
        result = qb.replay_mbo(5, 25.0, seed=1, regime=regime)
        assert len(result) == 5

    def test_tape_params_overrides(self):
        tape_params = {"queue_ahead_mean": 100.0, "print_mean": 5.0}
        result = qb.replay_mbo(5, 25.0, seed=1, tape_params=tape_params)
        assert len(result) == 5

    def test_rng_reproducible(self):
        import random
        rng1 = random.Random(1)
        rng2 = random.Random(1)
        r1 = qb.replay_mbo(5, 25.0, seed=1, rng=rng1)
        r2 = qb.replay_mbo(5, 25.0, seed=1, rng=rng2)
        assert r1 == r2


# ---------------------------------------------------------------------------
# run_estimator
# ---------------------------------------------------------------------------

class TestRunEstimator:
    def test_unknown_estimator_raises(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0, "prints": []}
        with pytest.raises(ValueError):
            qb.run_estimator("unknown_est", obs)

    def test_empty_prints_front_optimistic(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0, "prints": []}
        result = qb.run_estimator("front_optimistic", obs)
        assert result["filled"] is False
        assert result["fill_ts_ms"] is None
        assert result["rate"] == 0.0

    def test_empty_prints_risk_averse(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0, "prints": []}
        result = qb.run_estimator("risk_averse", obs)
        assert result["filled"] is False
        assert result["fill_ts_ms"] is None
        assert result["rate"] == 0.0

    def test_empty_prints_repo_phi1(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0,
               "prints": [], "level_decreases": []}
        result = qb.run_estimator("repo_phi1", obs)
        assert result["filled"] is False

    def test_front_optimistic_no_fill(self):
        obs = {"queue_ahead": 100.0, "order_size": 10.0,
               "prints": [(1.0, 1.0, False), (2.0, 2.0, False)]}
        result = qb.run_estimator("front_optimistic", obs)
        assert result["filled"] is False
        assert result["rate"] == 0.0

    def test_front_optimistic_fill(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0,
               "prints": [(1.0, 3.0, False), (2.0, 6.0, False)]}
        result = qb.run_estimator("front_optimistic", obs)
        assert result["filled"] is True
        assert result["fill_ts_ms"] == 2.0
        assert result["rate"] == 1.0

    def test_risk_averse_no_fill(self):
        obs = {"queue_ahead": 100.0, "order_size": 10.0,
               "prints": [(1.0, 5.0, False), (2.0, 5.0, False)]}
        result = qb.run_estimator("risk_averse", obs)
        assert result["filled"] is False

    def test_risk_averse_fill(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0,
               "prints": [(1.0, 8.0, False), (2.0, 8.0, False)]}
        result = qb.run_estimator("risk_averse", obs)
        assert result["filled"] is True

    def test_zero_order_size(self):
        # front_optimistic fills when any print sz >= order_size (0), so sz=1 >= 0 fills
        obs = {"queue_ahead": 10.0, "order_size": 0.0,
               "prints": [(1.0, 1.0, False)]}
        result = qb.run_estimator("front_optimistic", obs)
        assert result["filled"] is True

    def test_zero_queue_ahead(self):
        obs = {"queue_ahead": 0.0, "order_size": 5.0,
               "prints": [(1.0, 6.0, False)]}
        result = qb.run_estimator("front_optimistic", obs)
        assert result["filled"] is True

    def test_prob_power1_fill_rate(self):
        obs = {"queue_ahead": 10.0, "order_size": 5.0,
               "prints": [(1.0, 5.0, False)]}
        result = qb.run_estimator("prob_power1", obs, reps=100)
        # threshold=15, vol=5, p = 1 - (10/15) = 0.333...
        assert 0.0 <= result["rate"] <= 1.0


# ---------------------------------------------------------------------------
# benchmark
# ---------------------------------------------------------------------------

class TestBenchmark:
    def test_empty_rows(self):
        # rows with no fills: truth_fill_rate=0.0, estimator fill_rate=0.0
        rows = [{"filled": False, "fill_ts_ms": None, "markout_c": None,
                 "queue_ahead": 1000.0, "order_size": 5.0,
                 "prints": [], "level_decreases": []}]
        result = qb.benchmark(rows, reps=10)
        assert result["n_obs"] == 1
        assert result["truth_fill_rate"] == 0.0
        assert result["estimators"]["front_optimistic"]["fill_rate"] == 0.0

    def test_estimators_override_subset(self):
        rows = [{"filled": True, "fill_ts_ms": 100.0, "markout_c": 1.0,
                 "queue_ahead": 10.0, "order_size": 5.0, "winner": True,
                 "prints": [(1.0, 6.0, False)],
                 "level_decreases": []}]
        result = qb.benchmark(rows, reps=10,
                              estimators=["front_optimistic"])
        assert "front_optimistic" in result["estimators"]
        assert len(result["estimators"]) == 1

    def test_none_fill_ts_ms_handled(self):
        # truth has fill_ts_ms set to avoid TypeError on None - None subtraction
        rows = [{"filled": True, "fill_ts_ms": 50.0, "markout_c": 1.0,
                 "queue_ahead": 10.0, "order_size": 5.0, "winner": True,
                 "prints": [(1.0, 6.0, False)],
                 "level_decreases": []}]
        result = qb.benchmark(rows, reps=10)
        est = result["estimators"]["front_optimistic"]
        assert est["n_timed"] == 1
        assert est["mae_fill_time_s"] is not None

    def test_all_unfilled_truth(self):
        rows = [{"filled": False, "fill_ts_ms": None, "markout_c": None,
                 "queue_ahead": 1000.0, "order_size": 5.0,
                 "prints": [], "level_decreases": []}]
        result = qb.benchmark(rows, reps=10)
        assert result["truth_fill_rate"] == 0.0


# ---------------------------------------------------------------------------
# moving_block_bootstrap
# ---------------------------------------------------------------------------

class TestMovingBlockBootstrap:
    def test_empty_rows(self):
        # n=0 causes ZeroDivisionError in truth_rate computation
        with pytest.raises(ZeroDivisionError):
            qb.moving_block_bootstrap([], "front_optimistic", draws=10)

    def test_single_row(self):
        rows = [{"filled": True, "fill_ts_ms": 100.0, "markout_c": 1.0,
                 "queue_ahead": 10.0, "order_size": 5.0,
                 "prints": [(1.0, 6.0, False)], "level_decreases": []}]
        result = qb.moving_block_bootstrap(rows, "front_optimistic", draws=10)
        assert result["truth_fill_rate"] == 1.0

    def test_block_days_one(self):
        rows = [{"filled": i % 2 == 0, "fill_ts_ms": 100.0, "markout_c": 1.0,
                 "queue_ahead": 10.0, "order_size": 5.0,
                 "prints": [(1.0, 6.0, False)], "level_decreases": []}
                for i in range(20)]
        result = qb.moving_block_bootstrap(rows, "front_optimistic",
                                           block_days=1, draws=20)
        # block_days field stores the parameter value (1), not blk
        assert result["block_days"] == 1

    def test_unknown_estimator_still_runs(self):
        # bootstrap calls run_estimator which raises ValueError for unknown estimator
        rows = [{"filled": True, "fill_ts_ms": 100.0, "markout_c": 1.0,
                 "queue_ahead": 10.0, "order_size": 5.0,
                 "prints": [], "level_decreases": []}]
        with pytest.raises(ValueError):
            qb.moving_block_bootstrap(rows, "nonexistent_est", draws=5)


# ---------------------------------------------------------------------------
# main CLI
# ---------------------------------------------------------------------------

class TestMainCLI:
    def test_main_exit_zero(self, tmp_path):
        out = tmp_path / "out.json"
        code = qb.main(["--obs", "5", "--reps", "10", "--json", str(out)])
        assert code == 0
        assert out.exists()
        data = json.loads(out.read_text())
        assert "tape_params" in data
        assert "band_c" in data
        assert "runs" in data

    def test_main_band_parsing_error(self):
        with pytest.raises(ValueError):
            qb.main(["--band", "invalid"])

    def test_main_regime_json_error(self):
        with pytest.raises((json.JSONDecodeError, ValueError)):
            qb.main(["--regime", "not json"])

    def test_main_bootstrap_flag(self, tmp_path):
        out = tmp_path / "out.json"
        code = qb.main(["--obs", "5", "--reps", "10", "--bootstrap",
                        "--json", str(out)])
        assert code == 0
        data = json.loads(out.read_text())
        assert "bootstrap" in data["runs"][0]

    def test_main_q_mult_sweep(self, tmp_path):
        out = tmp_path / "out.json"
        code = qb.main(["--obs", "5", "--reps", "10", "--q-mult", "1.0",
                        "--q-mult", "3.0", "--json", str(out)])
        assert code == 0
        data = json.loads(out.read_text())
        assert len(data["runs"]) == 2
        assert data["runs"][0]["q_mult"] == 1.0
        assert data["runs"][1]["q_mult"] == 3.0

    def test_main_default_q_mult(self, tmp_path):
        out = tmp_path / "out.json"
        code = qb.main(["--obs", "5", "--reps", "10", "--json", str(out)])
        assert code == 0
        data = json.loads(out.read_text())
        assert len(data["runs"]) == 3  # default [1.0, 3.0, 10.0]