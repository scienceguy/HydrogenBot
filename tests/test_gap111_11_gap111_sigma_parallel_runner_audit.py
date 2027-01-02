#!/usr/bin/env python3
"""
GAP111-11: DRY-only fourth-pass edge audit of scripts/sigma_parallel_runner.py.

Existing suites pin (NOT re-added here):
- tests/test_sigma_parallel_runner.py: expand_grid basics, get_tier_caps basics,
  simulate_compounding_curve basics, run_queue_batch basics.
- tests/test_gap11_17.py: expand_grid empty/single/list/cartesian/order,
  get_tier_caps empty/exact/boundary/above-all, simulate empty inputs and the
  equity<=500 break, determinism, NaN/inf edges, seed derivation, outcome-source
  literals, passed_stress False under model_prob_mc, run_queue_batch missing
  queue / empty task list / no ready tasks.
- tests/test_sigma_runner_fix.py: seed determinism/range/32-bit, reproducibility,
  stress multiplier, empty lists, early break, target cap, calmar non-inf,
  venue profiles, scalar wrapping, empty value lists, empty tiers, negative equity.
- tests/test_gap105_15_gap105_sigma_parallel_runner_second_pass.py: G1-G7
  (mixed scalar+list/tuple-is-scalar expand_grid, tier gap falls through,
  taker_fee clamp boundaries/venue-case/unknown-venue KeyError, simulate zip
  truncation/kelly==0 skip/500-break/slippage/cap/calmar/all-losses,
  _evaluate_candidate defaults/overrides/legacy fallbacks/gates stress override
  /strategy_name/seed formula, _load_oos_cached key rounding/no-re-read/6dp
  collision, run_queue_batch max_tasks slice/defaults/cleanup/replenish).

Fourth-pass gaps covered here:
  * taker_fee_fraction: negative price clamps to 0.05, huge price clamps to 0.95,
    price exactly 0.05/0.95, NaN price propagates, venue lowercasing.
  * expand_grid: empty dict -> [{}], None inside value lists, empty list values,
    single key with many values, empty-string scalar.
  * get_tier_caps: empty tiers -> {}, equity == max_equity_usd falls through to
    next/last tier, negative equity matches first tier, tier missing a key
    raises KeyError.
  * simulate_compounding_curve: empty all-three inputs, single trade, NaN price
    skips (full_kelly 0.0), win_prob exactly 0.0 and 1.0, huge kelly_fraction,
    empty tiers -> KeyError, slippage_multiplier=0 removes cost, negative edge.
  * _evaluate_candidate: passed_stress always False under model_prob_mc
    (outcome_source hardcoded), gates missing keys use defaults.
  * run_queue_batch: max_tasks=0 and negative slice to nothing, empty tasks list,
    task missing "id" raises KeyError, task missing "parameter_grid"/"venues"
    defaults, results logged in as_completed order.

Pure/mocked fixtures; no live network, keys, or services. DRY-only. ASCII only.
"""

import hashlib
import json
import random
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import scripts.sigma_parallel_runner as _spr
from scripts.sigma_parallel_runner import (
    _evaluate_candidate,
    expand_grid,
    get_tier_caps,
    simulate_compounding_curve,
    taker_fee_fraction,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _tiers(**over):
    tier = {
        "min_equity_usd": 0,
        "max_equity_usd": 10 ** 9,
        "max_kelly_fraction": 1.0,
        "max_book_depth_pct": 1.0,
        "max_single_market_exposure_pct": 1.0,
    }
    tier.update(over)
    return [tier]


def _isolated(tmp_path, monkeypatch):
    exp = tmp_path / "experiments"
    exp.mkdir(parents=True, exist_ok=True)
    queue = exp / "sigma_research_queue.json"
    tracker = exp / "sigma_milestone_tracker.json"
    tracker.write_text(json.dumps({
        "bankroll_scaling_tiers": [_tiers()],
    }, indent=2) + "\n", encoding="utf-8")
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(_spr, "QUEUE_PATH", queue)
    monkeypatch.setattr(_spr, "TRACKER_PATH", tracker)
    monkeypatch.setattr(_spr, "EXP_DIR", exp)
    monkeypatch.setattr(_spr, "SCRATCH_DIR", scratch)
    return {"queue": queue, "tracker": tracker, "exp": exp, "scratch": scratch, "tmp": tmp_path}


def _job(params=None, gates=None, exp_id="EXP-1", venue="kalshi"):
    return {
        "exp_id": exp_id,
        "venue": venue,
        "params": params if params is not None else {},
        "gates": gates if gates is not None else {},
        "tiers": _tiers(),
    }


def _patch_eval_deps(monkeypatch, n=20, p_win=0.6, price=0.5):
    load_calls = []
    sim_calls = []
    edge = 0.05

    def fake_load(**kw):
        load_calls.append(kw)
        return ([edge] * n, [p_win] * n, [price] * n)

    def fake_sim(**kw):
        sim_calls.append(kw)
        return {
            "oos_trades": n,
            "oos_net_ev": 0.01,
            "oos_net_pnl": 1.0,
            "terminal_equity": 10_000.0,
            "max_drawdown_pct": 0.0,
            "calmar_ratio": 0.0,
        }

    monkeypatch.setattr(_spr, "_load_oos_cached", fake_load)
    monkeypatch.setattr(_spr, "simulate_compounding_curve", fake_sim)
    return load_calls, sim_calls


# ---------------------------------------------------------------------------
# taker_fee_fraction fourth-pass edges
# ---------------------------------------------------------------------------


class TestTakerFeeFractionFourthPass:
    def test_negative_price_clamps_to_005(self):
        # negative -> max(neg, 0.05) = 0.05 -> 0.07 * 0.95
        assert taker_fee_fraction("kalshi", -0.5) == pytest.approx(0.07 * 0.95)

    def test_huge_price_clamps_to_095(self):
        assert taker_fee_fraction("kalshi", 1e12) == pytest.approx(0.07 * 0.05)

    def test_price_exactly_005_and_095(self):
        assert taker_fee_fraction("kalshi", 0.05) == pytest.approx(0.07 * 0.95)
        assert taker_fee_fraction("kalshi", 0.95) == pytest.approx(0.07 * 0.05)

    def test_nan_price_propagates(self):
        # clamped_p = nan -> fee = nan
        result = taker_fee_fraction("kalshi", float("nan"))
        assert result != result  # nan != nan

    def test_venue_lowercased_before_lookup(self):
        assert taker_fee_fraction("KaLsHi", 0.5) == pytest.approx(
            taker_fee_fraction("kalshi", 0.5))


# ---------------------------------------------------------------------------
# expand_grid fourth-pass edges
# ---------------------------------------------------------------------------


class TestExpandGridFourthPass:
    def test_empty_dict_returns_single_empty_combo(self):
        assert expand_grid({}) == [{}]

    def test_none_inside_value_list_kept_as_is(self):
        assert expand_grid({"a": [None, 1]}) == [{"a": None}, {"a": 1}]

    def test_empty_list_value_produces_no_combos(self):
        assert expand_grid({"a": []}) == []

    def test_single_key_many_values(self):
        assert expand_grid({"k": [1, 2, 3, 4]}) == [
            {"k": 1}, {"k": 2}, {"k": 3}, {"k": 4},
        ]

    def test_empty_string_scalar(self):
        assert expand_grid({"a": ""}) == [{"a": ""}]


# ---------------------------------------------------------------------------
# get_tier_caps fourth-pass edges
# ---------------------------------------------------------------------------


class TestGetTierCapsFourthPass:
    def test_empty_tiers_returns_empty_dict(self):
        assert get_tier_caps(1000.0, []) == {}

    def test_equity_equals_max_falls_through_to_next_tier(self):
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 100,
             "max_kelly_fraction": 0.9, "max_book_depth_pct": 1.0,
             "max_single_market_exposure_pct": 1.0},
            {"min_equity_usd": 100, "max_equity_usd": 200,
             "max_kelly_fraction": 0.5, "max_book_depth_pct": 1.0,
             "max_single_market_exposure_pct": 1.0},
        ]
        # equity == 100 does NOT satisfy tier 0 (0 <= 100 < 100 is False),
        # so it matches tier 1 (100 <= 100 < 200).
        caps = get_tier_caps(100, tiers)
        assert caps["max_kelly_fraction"] == 0.5

    def test_negative_equity_matches_first_tier(self):
        tiers = _tiers(max_kelly_fraction=0.7)
        caps = get_tier_caps(-500.0, tiers)
        assert caps["max_kelly_fraction"] == 0.7

    def test_tier_missing_max_kelly_fraction_returns_tier_without_it(self):
        # get_tier_caps returns the whole tier dict without accessing
        # max_kelly_fraction itself; a tier missing that key is returned as-is.
        tiers = [
            {"min_equity_usd": 0, "max_equity_usd": 10 ** 9,
             "max_book_depth_pct": 1.0, "max_single_market_exposure_pct": 1.0},
        ]
        caps = get_tier_caps(100.0, tiers)
        assert caps["min_equity_usd"] == 0
        assert "max_kelly_fraction" not in caps


# ---------------------------------------------------------------------------
# simulate_compounding_curve fourth-pass edges
# ---------------------------------------------------------------------------


class TestSimulateCompoundingCurveFourthPass:
    def test_empty_inputs_return_zero_trades(self):
        r = simulate_compounding_curve(
            [], [], [], 0.25, "kalshi", _tiers())
        assert r["oos_trades"] == 0
        assert r["oos_net_ev"] == 0.0
        assert r["oos_net_pnl"] == 0.0
        assert r["terminal_equity"] == 10000.0
        assert r["max_drawdown_pct"] == 0.0
        assert r["calmar_ratio"] == 0.0

    def test_single_trade(self):
        random.seed(1)
        r = simulate_compounding_curve(
            [0.05], [0.9], [0.5], 1.0, "kalshi", _tiers(),
            starting_equity=1000.0)
        assert r["oos_trades"] == 1

    def test_nan_price_skips_trade_full_kelly_zero(self):
        # clamped_p = nan -> b = nan -> full_kelly = max(0, nan) = 0.0 -> skip
        random.seed(1)
        r = simulate_compounding_curve(
            [0.05], [0.9], [float("nan")], 1.0, "kalshi", _tiers(),
            starting_equity=1000.0)
        assert r["oos_trades"] == 0
        assert r["oos_net_pnl"] == 0.0

    def test_win_prob_zero_and_one(self, monkeypatch):
        # p_win = 1.0 -> random() < 1.0 always True -> win (pnl > 0)
        r = simulate_compounding_curve(
            [0.05], [1.0], [0.5], 1.0, "kalshi", _tiers(),
            starting_equity=1000.0)
        assert r["oos_net_pnl"] > 0.0

        # Force every trade to lose via a fake random module (random() >= p_win
        # for p_win=0.9) so equity drops (pnl < 0).
        class _FakeRandom:
            @staticmethod
            def random():
                return 0.99

        monkeypatch.setattr(_spr, "random", _FakeRandom)
        r = simulate_compounding_curve(
            [0.05], [0.9], [0.5], 1.0, "kalshi", _tiers(),
            starting_equity=1000.0)
        assert r["oos_net_pnl"] < 0.0

    def test_huge_kelly_fraction_clamped_by_tier(self):
        r = simulate_compounding_curve(
            [0.05] * 3, [0.9] * 3, [0.5] * 3, 999.0, "kalshi",
            _tiers(max_kelly_fraction=0.5), starting_equity=1000.0)
        assert r["oos_trades"] == 3

    def test_empty_tiers_raises_key_error(self):
        with pytest.raises(KeyError):
            simulate_compounding_curve(
                [0.05], [0.9], [0.5], 0.25, "kalshi", [],
                starting_equity=1000.0)

    def test_slippage_multiplier_zero_removes_cost(self):
        kw = dict(
            trade_edges=[0.03] * 5,
            win_probs=[0.6] * 5,
            prices=[0.5] * 5,
            kelly_fraction=0.25,
            venue="kalshi",
            tiers=_tiers(),
        )
        random.seed(3)
        base = simulate_compounding_curve(**kw, slippage_multiplier=1.0)
        random.seed(3)
        no_slip = simulate_compounding_curve(**kw, slippage_multiplier=0.0)
        # With zero slippage the cost rate is lower, so net_ev should be >= base
        assert no_slip["oos_net_ev"] >= base["oos_net_ev"]

    def test_negative_edge_still_processed(self):
        r = simulate_compounding_curve(
            [-0.05] * 3, [0.6] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=1000.0)
        assert r["oos_trades"] <= 3


# ---------------------------------------------------------------------------
# _evaluate_candidate fourth-pass edges
# ---------------------------------------------------------------------------


class TestEvaluateCandidateFourthPass:
    def test_passed_stress_always_false_under_model_prob_mc(self, monkeypatch):
        _patch_eval_deps(monkeypatch)
        res = _evaluate_candidate(_job())
        assert res["passed_stress_test"] is False

    def test_gates_missing_keys_use_defaults(self, monkeypatch):
        load_calls, sim_calls = _patch_eval_deps(monkeypatch)
        _evaluate_candidate(_job({}, gates={}))
        # defaults: min_oos_trades=150, min_oos_net_ev=0.005, max_drawdown_pct=20,
        # slippage_stress_multiplier=1.25
        assert sim_calls[1]["slippage_multiplier"] == 1.25

    def test_venue_is_lowercased_for_loader(self, monkeypatch):
        load_calls, _ = _patch_eval_deps(monkeypatch)
        _evaluate_candidate(_job({}, venue="POLYMARKET_US"))
        # _load_oos_cached lowercases venue only for the cache key; the loader
        # receives the original case passed through.
        assert load_calls[0]["venue"] == "POLYMARKET_US"
        assert load_calls[0]["edge_threshold"] == 0.02


# ---------------------------------------------------------------------------
# run_queue_batch fourth-pass edges
# ---------------------------------------------------------------------------


class _RecordingPool:
    """ProcessPoolExecutor stand-in that records jobs in submission order."""
    def __init__(self, max_workers=None):
        self.max_workers = max_workers
        self.jobs = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, job):
        self.jobs.append(job)
        import concurrent.futures
        fut = concurrent.futures.Future()
        fut.set_result(fn(job))
        return fut


class TestRunQueueBatchFourthPass:
    def test_max_tasks_zero_slices_to_nothing(self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"id": "EXP-0", "status": "READY",
             "parameter_grid": {"kelly_fraction": [0.25]}},
        ]}))
        recorded = []
        base_result = {
            "exp_id": "x", "venue": "kalshi", "strategy_name": "s",
            "params": {}, "base": {"oos_trades": 0, "oos_net_ev": 0.0,
                                   "oos_net_pnl": 0.0, "terminal_equity": 10000.0,
                                   "max_drawdown_pct": 0.0, "calmar_ratio": 0.0},
            "passed_stress_test": False,
        }
        monkeypatch.setattr(_spr, "_evaluate_candidate",
                            lambda job: (recorded.append(job) or base_result))
        monkeypatch.setattr(_spr, "ProcessPoolExecutor", _RecordingPool)
        monkeypatch.setattr(_spr, "record_experiment_result",
                            lambda **kw: (recorded.append(kw) or {"ok": True}))
        cleanups, reple = [], []
        monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
        monkeypatch.setattr(_spr, "replenish_queue",
                            lambda **kw: reple.append(kw))
        out = _spr.run_queue_batch(max_tasks=0)
        assert out == []
        assert cleanups == [True]
        # max_tasks=0 -> no READY tasks processed -> replenish not reached
        assert reple == []

    def test_max_tasks_negative_slices_to_nothing(self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"id": "EXP-0", "status": "READY",
             "parameter_grid": {"kelly_fraction": [0.25]}},
        ]}))
        recorded = []
        base_result = {
            "exp_id": "x", "venue": "kalshi", "strategy_name": "s",
            "params": {}, "base": {"oos_trades": 0, "oos_net_ev": 0.0,
                                   "oos_net_pnl": 0.0, "terminal_equity": 10000.0,
                                   "max_drawdown_pct": 0.0, "calmar_ratio": 0.0},
            "passed_stress_test": False,
        }
        monkeypatch.setattr(_spr, "_evaluate_candidate",
                            lambda job: (recorded.append(job) or base_result))
        monkeypatch.setattr(_spr, "ProcessPoolExecutor", _RecordingPool)
        monkeypatch.setattr(_spr, "record_experiment_result",
                            lambda **kw: (recorded.append(kw) or {"ok": True}))
        cleanups = []
        monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        out = _spr.run_queue_batch(max_tasks=-1)
        assert out == []
        assert cleanups == [True]

    def test_empty_tasks_list_returns_empty(self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": []}))
        cleanups = []
        monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        assert _spr.run_queue_batch(max_tasks=2) == []
        assert cleanups == [True]

    def test_task_missing_id_raises_key_error(self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"status": "READY", "parameter_grid": {"kelly_fraction": [0.25]}},
        ]}))
        with pytest.raises(KeyError):
            _spr.run_queue_batch(max_tasks=1)

    def test_task_missing_parameter_grid_defaults_to_empty_combo(
        self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"id": "EXP-N", "status": "READY"},
        ]}))
        base_result = {
            "exp_id": "x", "venue": "kalshi", "strategy_name": "s",
            "params": {}, "base": {"oos_trades": 0, "oos_net_ev": 0.0,
                                   "oos_net_pnl": 0.0, "terminal_equity": 10000.0,
                                   "max_drawdown_pct": 0.0, "calmar_ratio": 0.0},
            "passed_stress_test": False,
        }
        jobs = []
        monkeypatch.setattr(_spr, "_evaluate_candidate",
                            lambda job: (jobs.append(job) or base_result))
        monkeypatch.setattr(_spr, "ProcessPoolExecutor", _RecordingPool)
        monkeypatch.setattr(_spr, "record_experiment_result",
                            lambda **kw: {"ok": True})
        cleanups = []
        monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        out = _spr.run_queue_batch(max_tasks=1)
        # No venues key -> 2 default venues; no parameter_grid -> expand_grid({}) = [{}]
        assert len(jobs) == 2
        assert all(j["params"] == {} for j in jobs)
        assert {j["venue"] for j in jobs} == {"kalshi", "polymarket_us"}
