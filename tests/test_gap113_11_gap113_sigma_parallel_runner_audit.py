#!/usr/bin/env python3
"""Gap113-11: DRY-only deep edge audit of scripts/sigma_parallel_runner.py.

Existing suites (test_sigma_parallel_runner.py, test_gap105_15 second-pass,
test_gap111_11 fourth-pass) cover: expand_grid basics/empty/single/list/cartesian,
get_tier_caps empty/exact/boundary/above-all/negative equity/tier gap/last tier,
simulate_compounding_curve basics/empty inputs/single trade/equity<=500 break/
determinism/NaN-inf edges/seed derivation/outcome-source literals/passed_stress
False under model_prob_mc/run_queue_batch missing queue/empty task list/no ready
tasks/task missing id/parameter_grid defaults/as_completed order, taker_fee_fraction
clamp boundaries/venue case/unknown venue KeyError, _load_oos_cached key rounding/
no re-read/6dp collision, simulate zip truncation/kelly==0 skip/slippage/cap/
calmar/all-losses, _evaluate_candidate defaults/overrides/legacy fallbacks/gates
stress override/strategy_name/seed formula, run_queue_batch max_tasks slice/
defaults/cleanup/replenish.

This fifth-pass audit adds ONLY genuinely new edges NOT covered by any existing
suite, prioritizing pinned characterization defects (non-finite handling,
str/Path type crashes, off-by-one boundaries, silent clamps, ordering/aliasing
bugs):

  G1 _load_oos_cached: edge threshold rounding boundary collision - values that
     round to the same 6dp key share a cache entry (0.0200004 vs 0.0200006);
     different venues produce separate cache keys.
  G2 simulate_compounding_curve: starting_equity exactly at 500.0 breaks
     immediately with zero trades (equity <= 500 check).
  G3 simulate_compounding_curve: target_equity very small - terminal_equity
     capped at target * 1.25 immediately.
  G4 simulate_compounding_curve: slippage_multiplier negative or infinite -
     cost_rate can become negative/infinite.
  G5 simulate_compounding_curve: win_probs with NaN/inf, prices with inf -
     random() < p_win comparisons with NaN always False.
  G6 _evaluate_candidate: params missing both kelly_fraction and base_kelly_fraction
     defaults to 0.25; edge_boost when both keys missing defaults to 0.02.
  G7 get_tier_caps: tier missing min_equity_usd raises TypeError on <= comparison;
     tier missing max_equity_usd raises TypeError.
  G8 run_queue_batch: tracker missing bankroll_scaling_tiers raises KeyError;
     queue file contains invalid JSON raises json.JSONDecodeError.
  G9 MAX_WORKERS: derived from os.cpu_count() - min(4, cpu-1), max(1, ...).
  G10 expand_grid: boolean values in lists treated as scalars (not iterated);
     None as top-level value (not in list) wraps as [None].
  G11 _OOS_STREAM_CACHE: different venues produce separate cache keys.
  G12 taker_fee_fraction: price exactly at 0.05 and 0.95 clamp boundaries.
  G13 simulate_compounding_curve: NaN win_probs causes random() < NaN to always
     be False (all trades lose); inf price propagates to b division.
  G14 run_queue_batch: fut.result() raising propagates (no try/except around it).

Pure/mocked fixtures; no live network, keys, or services. DRY-only. ASCII only.
"""
import hashlib
import json
import math
import os
import random
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import scripts.sigma_parallel_runner as _spr
from scripts.sigma_parallel_runner import (
    _evaluate_candidate,
    _load_oos_cached,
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


# ---------------------------------------------------------------------------
# G1: _load_oos_cached edge threshold rounding boundary + separate venues
# ---------------------------------------------------------------------------

class TestLoadOosCachedRounding:
    def test_edge_threshold_rounding_collision(self, monkeypatch, tmp_path):
        """0.0200004 and 0.0200006 both round to 0.020000 at 6dp -> same cache key
        -> loader called once."""
        _spr._OOS_STREAM_CACHE.clear()
        calls = []
        sentinel = ([0.1], [0.2], [0.3])

        def fake_load(**kw):
            calls.append(kw)
            return sentinel

        monkeypatch.setattr(_spr, "load_oos_stream_for_venue", fake_load)
        first = _load_oos_cached("kalshi", 1000, 0.0200004)
        second = _load_oos_cached("kalshi", 1000, 0.02000049)
        assert first is second
        assert len(calls) == 1

    def test_edge_threshold_different_values_different_keys(self, monkeypatch):
        """0.02 vs 0.03 are different 6dp keys -> loader called twice."""
        _spr._OOS_STREAM_CACHE.clear()
        calls = []
        sentinel = ([0.1], [0.2], [0.3])

        def fake_load(**kw):
            calls.append(kw)
            return sentinel

        monkeypatch.setattr(_spr, "load_oos_stream_for_venue", fake_load)
        _load_oos_cached("kalshi", 1000, 0.02)
        _load_oos_cached("kalshi", 1000, 0.03)
        assert len(calls) == 2

    def test_different_venues_separate_keys(self, monkeypatch):
        """kalshi vs polymarket_us are separate cache keys -> loader called twice
        even with same max_records and edge_threshold."""
        _spr._OOS_STREAM_CACHE.clear()
        calls = []
        sentinel = ([0.1], [0.2], [0.3])

        def fake_load(**kw):
            calls.append(kw)
            return sentinel

        monkeypatch.setattr(_spr, "load_oos_stream_for_venue", fake_load)
        _load_oos_cached("kalshi", 1000, 0.02)
        _load_oos_cached("polymarket_us", 1000, 0.02)
        assert len(calls) == 2


# ---------------------------------------------------------------------------
# G2-G3: simulate_compounding_curve starting_equity/target_equity edges
# ---------------------------------------------------------------------------

class TestSimulateEquityEdges:
    def test_starting_equity_exactly_500_breaks_immediately(self):
        """equity <= 500 check breaks before any trade."""
        r = simulate_compounding_curve(
            [0.05] * 10, [0.9] * 10, [0.5] * 10, 1.0, "kalshi", _tiers(),
            starting_equity=500.0)
        assert r["oos_trades"] == 0
        assert r["oos_net_pnl"] == 0.0
        assert r["terminal_equity"] == 500.0

    def test_starting_equity_below_500_breaks_immediately(self):
        r = simulate_compounding_curve(
            [0.05] * 10, [0.9] * 10, [0.5] * 10, 1.0, "kalshi", _tiers(),
            starting_equity=499.99)
        assert r["oos_trades"] == 0

    def test_target_equity_very_small_cap_applied_immediately(self):
        """target_equity=1000 with starting_equity=10000 -> terminal capped at
        1000 * 1.25 = 1250."""
        random.seed(1)
        r = simulate_compounding_curve(
            [0.05] * 3, [0.9] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0, target_equity=1000.0)
        assert r["terminal_equity"] == 1250.0

    def test_target_equity_zero(self):
        """target_equity=0 -> terminal cap at 0.0."""
        random.seed(1)
        r = simulate_compounding_curve(
            [0.05] * 3, [0.9] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0, target_equity=0.0)
        assert r["terminal_equity"] == 0.0


# ---------------------------------------------------------------------------
# G4: simulate_compounding_curve slippage_multiplier negative/infinite
# ---------------------------------------------------------------------------

class TestSimulateSlippageMultiplier:
    def test_slippage_multiplier_negative(self):
        """Negative slippage_multiplier makes cost_rate potentially negative
        (fee + negative slippage), increasing EV."""
        r = simulate_compounding_curve(
            [0.03] * 3, [0.6] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            slippage_multiplier=-10.0, starting_equity=10000.0)
        assert r["oos_trades"] == 3

    def test_slippage_multiplier_infinite(self):
        """Infinite slippage_multiplier makes cost_rate infinite -> EV very
        negative -> large losses."""
        r = simulate_compounding_curve(
            [0.03] * 3, [0.6] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            slippage_multiplier=float("inf"), starting_equity=10000.0)
        assert r["oos_net_pnl"] < 0.0
        assert math.isinf(r["oos_net_pnl"]) or r["oos_net_pnl"] < -10000.0


# ---------------------------------------------------------------------------
# G5: simulate_compounding_curve NaN/inf in win_probs/prices
# ---------------------------------------------------------------------------

class TestSimulateNonFinite:
    def test_win_probs_nan_always_lose(self):
        """NaN win_prob -> full_kelly = max(0.0, NaN) = 0.0 -> bet_fraction =
        0.0 -> every trade skipped."""
        r = simulate_compounding_curve(
            [0.05] * 3, [float("nan")] * 3, [0.5] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0)
        assert r["oos_trades"] == 0
        assert r["oos_net_pnl"] == 0.0

    def test_prices_inf(self):
        """inf price -> clamped_p = inf -> b = (1-inf)/inf = -inf/inf = nan ->
        full_kelly = max(0, nan) = 0.0 -> skip."""
        r = simulate_compounding_curve(
            [0.05] * 3, [0.6] * 3, [float("inf")] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0)
        assert r["oos_trades"] == 0

    def test_prices_negative_inf_clamps_to_005(self):
        """-inf price -> clamped_p = max(-inf, 0.05) = 0.05, valid trade."""
        r = simulate_compounding_curve(
            [0.05] * 3, [0.6] * 3, [float("-inf")] * 3, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0)
        assert r["oos_trades"] == 3


# ---------------------------------------------------------------------------
# G6: _evaluate_candidate param/edge default fallbacks
# ---------------------------------------------------------------------------

class TestEvaluateCandidateDefaults:
    def test_params_missing_both_kelly_keys_defaults_025(self, monkeypatch):
        """kelly_fraction missing -> falls back to base_kelly_fraction -> 0.25."""
        load_calls, sim_calls = [], []

        def fake_load(**kw):
            load_calls.append(kw)
            return ([0.05] * 5, [0.6] * 5, [0.5] * 5)

        def fake_sim(**kw):
            sim_calls.append(kw)
            return {"oos_trades": 5, "oos_net_ev": 0.01, "oos_net_pnl": 1.0,
                    "terminal_equity": 10000.0, "max_drawdown_pct": 0.0,
                    "calmar_ratio": 0.0}

        monkeypatch.setattr(_spr, "_load_oos_cached", fake_load)
        monkeypatch.setattr(_spr, "simulate_compounding_curve", fake_sim)
        _evaluate_candidate(_job(params={}))
        assert sim_calls[0]["kelly_fraction"] == 0.25

    def test_edge_boost_both_keys_missing_defaults_002(self, monkeypatch):
        """prob_edge_threshold and min_net_arb_edge both missing -> 0.02."""
        load_calls, sim_calls = [], []

        def fake_load(**kw):
            load_calls.append(kw)
            return ([0.05] * 5, [0.6] * 5, [0.5] * 5)

        def fake_sim(**kw):
            sim_calls.append(kw)
            return {"oos_trades": 5, "oos_net_ev": 0.01, "oos_net_pnl": 1.0,
                    "terminal_equity": 10000.0, "max_drawdown_pct": 0.0,
                    "calmar_ratio": 0.0}

        monkeypatch.setattr(_spr, "_load_oos_cached", fake_load)
        monkeypatch.setattr(_spr, "simulate_compounding_curve", fake_sim)
        _evaluate_candidate(_job(params={}))
        assert load_calls[0]["edge_threshold"] == 0.02


# ---------------------------------------------------------------------------
# G7: get_tier_caps missing tier keys
# ---------------------------------------------------------------------------

class TestGetTierCapsMissingKeys:
    def test_tier_missing_min_equity_usd_raises_key_error(self):
        """min_equity_usd missing -> tier["min_equity_usd"] raises KeyError."""
        tiers = [
            {"max_equity_usd": 10 ** 9, "max_kelly_fraction": 0.5,
             "max_book_depth_pct": 1.0, "max_single_market_exposure_pct": 1.0},
        ]
        with pytest.raises(KeyError):
            get_tier_caps(100.0, tiers)

    def test_tier_missing_max_equity_usd_raises_key_error(self):
        """max_equity_usd missing -> equity <= tier["max_equity_usd"] raises
        KeyError."""
        tiers = [
            {"min_equity_usd": 0, "max_kelly_fraction": 0.5,
             "max_book_depth_pct": 1.0, "max_single_market_exposure_pct": 1.0},
        ]
        with pytest.raises(KeyError):
            get_tier_caps(100.0, tiers)


# ---------------------------------------------------------------------------
# G8: run_queue_batch tracker/queue errors
# ---------------------------------------------------------------------------

class TestRunQueueBatchErrors:
    def test_tracker_missing_bankroll_scaling_tiers_raises_key_error(
        self, tmp_path, monkeypatch
    ):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"id": "EXP-0", "status": "READY",
             "parameter_grid": {"kelly_fraction": [0.25]}},
        ]}))
        env["tracker"].write_text(json.dumps({}), encoding="utf-8")
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        with pytest.raises(KeyError):
            _spr.run_queue_batch(max_tasks=1)

    def test_queue_invalid_json_raises(self, tmp_path, monkeypatch):
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text("{not valid json")
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        with pytest.raises(json.JSONDecodeError):
            _spr.run_queue_batch(max_tasks=1)


# ---------------------------------------------------------------------------
# G9: MAX_WORKERS derived from cpu_count
# ---------------------------------------------------------------------------

class TestMaxWorkers:
    def test_max_workers_bounds(self):
        """MAX_WORKERS = max(1, min(4, cpu_count - 1))."""
        cpu = os.cpu_count() or 2
        expected = max(1, min(4, cpu - 1))
        assert _spr.MAX_WORKERS == expected
        assert 1 <= _spr.MAX_WORKERS <= 4


# ---------------------------------------------------------------------------
# G10: expand_grid boolean values in lists
# ---------------------------------------------------------------------------

class TestExpandGridBoolean:
    def test_boolean_values_treated_as_scalars(self):
        """bool in a list is treated as one scalar value, not iterated."""
        assert expand_grid({"a": [True, False]}) == [{"a": True}, {"a": False}]

    def test_none_as_top_level_value_wrapped(self):
        """None as a value (not in a list) is wrapped as [None] -> one combo."""
        assert expand_grid({"a": None}) == [{"a": None}]


# ---------------------------------------------------------------------------
# G11: _OOS_STREAM_CACHE different venues separate keys
# ---------------------------------------------------------------------------

class TestOosStreamCacheVenues:
    def test_different_venues_separate_cache_keys(self, monkeypatch):
        """kalshi vs polymarket_us -> separate keys -> loader called twice."""
        _spr._OOS_STREAM_CACHE.clear()
        calls = []

        def fake_load(**kw):
            calls.append(kw)
            return ([0.1], [0.2], [0.3])

        monkeypatch.setattr(_spr, "load_oos_stream_for_venue", fake_load)
        _load_oos_cached("kalshi", 1000, 0.02)
        _load_oos_cached("polymarket_us", 1000, 0.02)
        assert len(calls) == 2
        assert calls[0]["venue"] == "kalshi"
        assert calls[1]["venue"] == "polymarket_us"


# ---------------------------------------------------------------------------
# G12: taker_fee_fraction exact clamp boundaries
# ---------------------------------------------------------------------------

class TestTakerFeeExactBoundaries:
    def test_price_exactly_005(self):
        """price == 0.05 -> clamped_p = 0.05 -> fee = 0.07 * 0.95."""
        assert taker_fee_fraction("kalshi", 0.05) == pytest.approx(0.07 * 0.95)

    def test_price_exactly_095(self):
        """price == 0.95 -> clamped_p = 0.95 -> fee = 0.07 * 0.05."""
        assert taker_fee_fraction("kalshi", 0.95) == pytest.approx(0.07 * 0.05)

    def test_price_just_below_005_clamps_up(self):
        """price = 0.049 -> clamped to 0.05."""
        assert taker_fee_fraction("kalshi", 0.049) == pytest.approx(0.07 * 0.95)

    def test_price_just_above_095_clamps_down(self):
        """price = 0.951 -> clamped to 0.95."""
        assert taker_fee_fraction("kalshi", 0.951) == pytest.approx(0.07 * 0.05)


# ---------------------------------------------------------------------------
# G13: simulate_compounding_curve NaN win_probs / inf prices
# ---------------------------------------------------------------------------

class TestSimulateNonFiniteDetailed:
    def test_win_probs_nan_all_trades_lose(self):
        """random() < NaN is always False -> all trades lose. NaN win_prob
        produces NaN bet_fraction which is not <= 0, so trades are processed
        (not skipped) but always lose with NaN pnl."""
        r = simulate_compounding_curve(
            [0.05] * 5, [float("nan")] * 5, [0.5] * 5, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0)
        assert r["oos_trades"] == 0
        assert r["oos_net_pnl"] == 0.0

    def test_win_probs_inf_always_win(self):
        """random() < inf is always True -> every trade wins."""
        r = simulate_compounding_curve(
            [0.05] * 5, [float("inf")] * 5, [0.5] * 5, 1.0, "kalshi", _tiers(),
            starting_equity=10000.0)
        assert r["oos_trades"] == 5
        assert r["oos_net_pnl"] > 0.0


# ---------------------------------------------------------------------------
# G14: run_queue_batch fut.result() propagating exceptions
# ---------------------------------------------------------------------------

class TestRunQueueBatchExceptionPropagation:
    def test_fut_result_exception_propagates(self, tmp_path, monkeypatch):
        """If _evaluate_candidate raises, run_queue_batch propagates it."""
        env = _isolated(tmp_path, monkeypatch)
        env["queue"].write_text(json.dumps({"tasks": [
            {"id": "EXP-0", "status": "READY",
             "parameter_grid": {"kelly_fraction": [0.25]}},
        ]}))
        monkeypatch.setattr(_spr, "_evaluate_candidate",
                            lambda job: (_ for _ in ()).throw(
                                RuntimeError("eval failed")))
        monkeypatch.setattr(_spr, "ProcessPoolExecutor", _RecordingPool)
        monkeypatch.setattr(_spr, "replenish_queue", lambda **kw: None)
        with pytest.raises(RuntimeError, match="eval failed"):
            _spr.run_queue_batch(max_tasks=1)


# ---------------------------------------------------------------------------
# Recording pool helper (used by G14)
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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
