#!/usr/bin/env python3
"""Gap105-15 second-pass audit: scripts/sigma_parallel_runner.py.

Existing suites and the primary surface they already pin (NOT re-added here):
- tests/test_sigma_parallel_runner.py: expand_grid basics, get_tier_caps basics,
  simulate_compounding_curve basics, run_queue_batch basics (READY-only filtering,
  leaderboard newline, empty queue).
- tests/test_gap11_17.py: expand_grid empty/single/list/cartesian/order, get_tier_caps
  empty/exact match/boundary/above-all, simulate empty inputs and the immediate
  equity<=500 break (starting_equity 400), determinism, NaN/inf edges, seed
  derivation (inline sha256, not through the function), outcome-source/source
  string literals, passed_stress False under model_prob_mc, run_queue_batch
  missing queue / empty task list / no ready tasks.
- tests/test_sigma_runner_fix.py: seed determinism/range/32-bit, reproducibility,
  stress multiplier (its assertion is vacuous: `... or True`), empty lists,
  early break, target cap as a loose upper bound, calmar non-inf, venue profiles,
  scalar wrapping, empty value lists, empty tiers, negative equity.
- tests/test_sigma_fee_models.py: the fee constants and the r*(1-p) formula at
  p=0.5/0.8, and simulate fee application to P&L.

This file adds ONLY the gaps those leave open. Six overlaps above were measured
and deliberately NOT re-added: scalar expand_grid wrapping, empty tiers, the
exact last-tier max, the r*(1-p) formula at p=0.9, empty simulate inputs, and
passed_stress False under model_prob_mc.

  G1 expand_grid: mixed scalar+list keys, and the "only list values are
     expanded" quirk (a tuple is one scalar, not iterated).
  G2 get_tier_caps: a gap BETWEEN tiers falls through to tiers[-1].
  G3 taker_fee_fraction: clamp boundaries 0.0/1.0 -> 0.05/0.95, venue
     case-insensitivity, unknown-venue KeyError (the formula itself is pinned
     by test_sigma_fee_models.py).
  G4 simulate_compounding_curve: zip truncation to the shortest input, the
     kelly_fraction==0 skip, the mid-run equity<=500 break (starting above 500
     and crossing it after trades), the all-loss drawdown, the exact
     terminal_equity == target*1.25 cap, and calmar == 0.0 with no drawdown
     (the other suite only bounds the cap and asserts non-inf).
  G5 _evaluate_candidate: defaults (kelly 0.25, edge 0.02, stress 1.25), explicit
     override, legacy param fallbacks, gates-driven stress override, strategy_name
     == exp_id_venue, and the exact sha256 seed formula plus base/stress reseed
     identity (the other suite computes the hash inline, never through the
     function).
  G6 run_queue_batch: max_tasks slicing + EVALUATED write with a task beyond
     max_tasks staying READY, default venues with an empty parameter_grid, the
     SCRATCH_DIR-mkdir-before-queue-check ordering, and replenish not being
     reached when no task is READY.
  G7 _load_oos_cached: cache key (venue lower/max/edge rounded to 6dp), a second
     call does not re-read the loader, and the 6dp rounding collision
     (0.02 vs 0.0200001 share a key).

Pure/mocked fixtures; no live network, keys, or services. DRY-only. ASCII only.
"""

import hashlib
import json
import random
import sys
from pathlib import Path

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
    """Point the runner/ledger paths at tmp_path; never touch real experiments/."""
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


class _FakePool:
    """In-process stand-in for ProcessPoolExecutor so _evaluate_candidate is
    patched in the same process (a real pool would need a picklable target)."""

    def __init__(self, max_workers=None):
        self.max_workers = max_workers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, job):
        import concurrent.futures
        fut = concurrent.futures.Future()
        fut.set_result(fn(job))
        return fut


def _patch_eval_deps(monkeypatch, n=20, p_win=0.6, price=0.5):
    """Stub the OOS loader and the simulator; record their kwargs."""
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


def _job(params, gates=None, exp_id="EXP-1", venue="kalshi"):
    return {
        "exp_id": exp_id,
        "venue": venue,
        "params": params,
        "gates": gates if gates is not None else {},
        "tiers": _tiers(),
    }


# ---------------------------------------------------------------------------
# G1 - expand_grid edges
# ---------------------------------------------------------------------------

def test_expand_grid_mixed_scalar_and_list_keys():
    assert expand_grid({"a": [1, 2], "b": 3}) == [
        {"a": 1, "b": 3},
        {"a": 2, "b": 3},
    ]


def test_expand_grid_only_lists_are_expanded_tuple_is_scalar():
    """Contract pinned: the expander checks isinstance(v, list), so a tuple is
    treated as one scalar value rather than being iterated."""
    assert expand_grid({"a": (1, 2)}) == [{"a": (1, 2)}]


# ---------------------------------------------------------------------------
# G2 - get_tier_caps edges
# ---------------------------------------------------------------------------

def test_get_tier_caps_gap_between_tiers_falls_through_to_last():
    """No tier matches equity in a gap -> the loop ends and returns tiers[-1]."""
    tiers = [
        {"min_equity_usd": 0, "max_equity_usd": 100, "max_kelly_fraction": 0.9,
         "max_book_depth_pct": 1.0, "max_single_market_exposure_pct": 1.0},
        {"min_equity_usd": 200, "max_equity_usd": 300, "max_kelly_fraction": 0.2,
         "max_book_depth_pct": 1.0, "max_single_market_exposure_pct": 1.0},
    ]
    caps = get_tier_caps(150, tiers)
    assert caps["max_kelly_fraction"] == 0.2  # last tier, not a gap tier


# ---------------------------------------------------------------------------
# G3 - taker_fee_fraction (formula pinned by test_sigma_fee_models.py)
# ---------------------------------------------------------------------------

def test_taker_fee_fraction_clamps_price_to_005_095():
    # p=0 clamps to 0.05 -> 0.07 * 0.95
    assert taker_fee_fraction("kalshi", 0.0) == pytest.approx(0.07 * 0.95)
    # p=1 clamps to 0.95 -> 0.07 * 0.05
    assert taker_fee_fraction("kalshi", 1.0) == pytest.approx(0.07 * 0.05)


def test_taker_fee_fraction_is_venue_case_insensitive():
    assert taker_fee_fraction("Kalshi", 0.5) == pytest.approx(
        taker_fee_fraction("kalshi", 0.5))
    assert taker_fee_fraction("POLYMARKET_US", 0.5) == pytest.approx(
        0.0695 * 0.5)


def test_taker_fee_fraction_unknown_venue_raises_key_error():
    with pytest.raises(KeyError):
        taker_fee_fraction("binance", 0.5)


# ---------------------------------------------------------------------------
# G4 - simulate_compounding_curve edges
# ---------------------------------------------------------------------------

def test_simulate_zip_truncates_to_shortest_input():
    r = simulate_compounding_curve(
        [0.05, 0.05], [0.9, 0.9], [0.5], 1.0, "kalshi", _tiers())
    assert r["oos_trades"] == 1  # zip stops at the shortest sequence


def test_simulate_stops_when_equity_drops_to_500(monkeypatch):
    # p_win 0.9 with price 0.5 has positive Kelly, but force every trade to
    # lose so equity collapses and the loop breaks at the 500 floor AFTER
    # trades (starts above 500).
    monkeypatch.setattr(_spr.random, "random", lambda: 0.99)
    r = simulate_compounding_curve(
        [0.05] * 20, [0.9] * 20, [0.5] * 20, 1.0, "kalshi", _tiers(),
        starting_equity=600.0)
    assert r["oos_trades"] < 20
    assert r["oos_net_pnl"] < 0.0


def test_simulate_zero_kelly_skips_every_trade():
    r = simulate_compounding_curve(
        [0.05] * 3, [0.9] * 3, [0.5] * 3, 0.0, "kalshi", _tiers())
    assert r["oos_trades"] == 0
    assert r["oos_net_pnl"] == 0.0


def test_simulate_slippage_multiplier_lowers_ev_on_fixed_seed():
    kw = dict(
        trade_edges=[0.03] * 10,
        win_probs=[0.6] * 10,
        prices=[0.5] * 10,
        kelly_fraction=0.25,
        venue="kalshi",
        tiers=_tiers(),
    )
    random.seed(7)
    base = simulate_compounding_curve(**kw, slippage_multiplier=1.0)
    random.seed(7)
    stress = simulate_compounding_curve(**kw, slippage_multiplier=2.0)
    assert stress["oos_net_ev"] < base["oos_net_ev"]
    assert stress["oos_net_pnl"] <= base["oos_net_pnl"]


def test_simulate_terminal_equity_capped_at_target_times_1_25():
    # p_win 1.0 wins every trade (random() < 1.0), so equity climbs past the
    # cap and terminal_equity must land exactly on target_equity * 1.25.
    r = simulate_compounding_curve(
        [0.05] * 10, [1.0] * 10, [0.5] * 10, 1.0, "kalshi", _tiers(),
        starting_equity=1000.0, target_equity=1000.0)
    assert r["terminal_equity"] == 1250.0


def test_simulate_calmar_zero_when_no_drawdown():
    r = simulate_compounding_curve(
        [0.05] * 5, [1.0] * 5, [0.5] * 5, 1.0, "kalshi", _tiers())
    assert r["max_drawdown_pct"] == 0.0
    assert r["calmar_ratio"] == 0.0
    assert r["oos_net_pnl"] > 0.0


def test_simulate_all_losses_produce_drawdown_and_negative_pnl(monkeypatch):
    monkeypatch.setattr(_spr.random, "random", lambda: 0.99)
    r = simulate_compounding_curve(
        [0.05] * 5, [0.9] * 5, [0.5] * 5, 1.0, "kalshi", _tiers(),
        starting_equity=1000.0)
    assert r["oos_net_pnl"] < 0.0
    assert r["max_drawdown_pct"] > 0.0
    assert r["terminal_equity"] < 1000.0


# ---------------------------------------------------------------------------
# G5 - _evaluate_candidate (not covered by the existing suite)
# ---------------------------------------------------------------------------

def test_evaluate_candidate_param_defaults_and_stress_multiplier(monkeypatch):
    load_calls, sim_calls = _patch_eval_deps(monkeypatch)
    _evaluate_candidate(_job({}))
    # defaults: kelly 0.25, edge threshold 0.02, stress multiplier 1.25
    assert load_calls[0]["edge_threshold"] == 0.02
    assert sim_calls[0]["kelly_fraction"] == 0.25
    assert sim_calls[0]["slippage_multiplier"] == 1.0
    assert sim_calls[1]["slippage_multiplier"] == 1.25


def test_evaluate_candidate_explicit_params_override_defaults(monkeypatch):
    load_calls, sim_calls = _patch_eval_deps(monkeypatch)
    _evaluate_candidate(_job({"kelly_fraction": 0.1, "prob_edge_threshold": 0.03}))
    assert load_calls[0]["edge_threshold"] == 0.03
    assert sim_calls[0]["kelly_fraction"] == 0.1


def test_evaluate_candidate_legacy_param_fallbacks(monkeypatch):
    load_calls, sim_calls = _patch_eval_deps(monkeypatch)
    _evaluate_candidate(_job({"base_kelly_fraction": 0.4,
                             "min_net_arb_edge": 0.07}))
    assert load_calls[0]["edge_threshold"] == 0.07
    assert sim_calls[0]["kelly_fraction"] == 0.4


def test_evaluate_candidate_gates_override_stress_multiplier(monkeypatch):
    _, sim_calls = _patch_eval_deps(monkeypatch)
    _evaluate_candidate(_job({}, gates={"slippage_stress_multiplier": 3.0}))
    assert sim_calls[1]["slippage_multiplier"] == 3.0


def test_evaluate_candidate_seed_depends_on_exp_id_venue_params(monkeypatch):
    monkeypatch.setattr(_spr, "_load_oos_cached",
                        lambda **kw: ([0.05] * 50, [0.9] * 50, [0.5] * 50))
    seeds = []

    class _Recorder:
        def seed(self, value):
            seeds.append(value)

        def random(self):
            return 0.6  # lose when p_win is 0.6

    monkeypatch.setattr(_spr, "random", _Recorder())
    job = _job({"kelly_fraction": 0.25}, exp_id="EXP-SEED", venue="kalshi")
    expected = int.from_bytes(
        hashlib.sha256(
            f"EXP-SEED|kalshi|{json.dumps({'kelly_fraction': 0.25}, sort_keys=True)}".encode()
        ).digest()[:4],
        "big",
    )
    seeds.clear()
    _evaluate_candidate(job)
    assert seeds[0] == seeds[1] == expected  # base and stress reseeded identically
    seeds.clear()
    _evaluate_candidate({**job, "exp_id": "EXP-SEED-OTHER"})
    assert seeds[0] != expected


def test_evaluate_candidate_strategy_name_is_exp_venue(monkeypatch):
    _patch_eval_deps(monkeypatch)
    res = _evaluate_candidate(_job({}, exp_id="EXP-X", venue="polymarket_us"))
    assert res["strategy_name"] == "EXP-X_polymarket_us"
    assert res["exp_id"] == "EXP-X"
    assert res["venue"] == "polymarket_us"


# ---------------------------------------------------------------------------
# G7 - _load_oos_cached cache key / rounding / no re-read
# ---------------------------------------------------------------------------

def test_load_oos_cached_cache_key_and_rounding(monkeypatch):
    _spr._OOS_STREAM_CACHE.clear()
    calls = []
    sentinel = ([0.1], [0.2], [0.3])

    def fake_load(**kw):
        calls.append(kw)
        return sentinel

    monkeypatch.setattr(_spr, "load_oos_stream_for_venue", fake_load)
    first = _load_oos_cached("kalshi", 100, 0.02)
    # venue is lowered for the key and the edge is rounded to 6dp, so this
    # collides with the first call and must not re-read the loader
    second = _load_oos_cached("Kalshi", 100, 0.0200001)
    assert first is second
    assert len(calls) == 1
    _load_oos_cached("kalshi", 200, 0.02)  # different max_records -> new key
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# G6 - run_queue_batch wiring (max_tasks, defaults, cleanup/replenish)
# ---------------------------------------------------------------------------

def _install_fake_pool(monkeypatch, fake_eval, recorded):
    monkeypatch.setattr(_spr, "_evaluate_candidate", fake_eval)
    monkeypatch.setattr(_spr, "ProcessPoolExecutor", _FakePool)
    monkeypatch.setattr(
        _spr, "record_experiment_result",
        lambda **kw: (recorded.append(kw) or {"ok": True}),
    )


def test_run_queue_batch_missing_queue_file_returns_empty_and_creates_scratch(
        tmp_path, monkeypatch):
    env = _isolated(tmp_path, monkeypatch)
    env["queue"].unlink(missing_ok=True)
    assert _spr.run_queue_batch(max_tasks=2) == []
    assert env["scratch"].is_dir()  # SCRATCH_DIR is created before the queue check


def test_run_queue_batch_no_ready_calls_cleanup_only(tmp_path, monkeypatch):
    env = _isolated(tmp_path, monkeypatch)
    env["queue"].write_text(json.dumps({
        "tasks": [{"id": "EXP-1", "status": "EVALUATED"}],
        "queue_version": "1.0",
    }))
    cleanups, reple = [], []
    monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
    monkeypatch.setattr(_spr, "replenish_queue",
                        lambda **kw: reple.append(kw))
    assert _spr.run_queue_batch(max_tasks=2) == []
    assert cleanups == [True]
    assert reple == []  # no READY tasks: replenish is not reached


def test_run_queue_batch_max_tasks_slice_and_evaluated_write(tmp_path, monkeypatch):
    env = _isolated(tmp_path, monkeypatch)
    env["queue"].write_text(json.dumps({"tasks": [
        {"id": "EXP-0", "status": "READY",
         "parameter_grid": {"kelly_fraction": [0.25]}},
        {"id": "EXP-1", "status": "READY",
         "parameter_grid": {"kelly_fraction": [0.25]}},
        {"id": "EXP-2", "status": "READY",
         "parameter_grid": {"kelly_fraction": [0.25]}},
    ], "queue_version": "1.0"}))
    jobs, recorded = [], []
    _install_fake_pool(
        monkeypatch,
        lambda job: (jobs.append(job) or {
            "exp_id": job["exp_id"], "venue": job["venue"],
            "strategy_name": "s", "params": job["params"],
            "base": {"oos_trades": 1, "oos_net_ev": 0.01, "oos_net_pnl": 1.0,
                     "terminal_equity": 10_000.0, "max_drawdown_pct": 0.0,
                     "calmar_ratio": 0.0},
            "passed_stress_test": False,
        }),
        recorded,
    )
    cleanups, reple = [], []
    monkeypatch.setattr(_spr, "cleanup_scratch", lambda: cleanups.append(True))
    monkeypatch.setattr(_spr, "replenish_queue",
                        lambda **kw: reple.append(kw))

    out = _spr.run_queue_batch(max_tasks=2)
    # Each task with no "venues" key expands to both default venues, so the
    # 2-task slice is 4 jobs (2 tasks x kalshi + polymarket_us).
    assert len(out) == 4 and len(jobs) == 4
    statuses = {t["id"]: t["status"]
                for t in json.loads(env["queue"].read_text())["tasks"]}
    assert statuses["EXP-0"] == "EVALUATED"
    assert statuses["EXP-1"] == "EVALUATED"
    assert statuses["EXP-2"] == "READY"  # beyond max_tasks stays READY
    assert reple == [{"min_ready_tasks": 3}]
    assert cleanups == [True]
    assert len(recorded) == 4


def test_run_queue_batch_defaults_venues_and_empty_grid(tmp_path, monkeypatch):
    env = _isolated(tmp_path, monkeypatch)
    # no "venues" key -> both defaults; empty parameter_grid -> one combo
    env["queue"].write_text(json.dumps({"tasks": [
        {"id": "EXP-D", "status": "READY"},
    ], "queue_version": "1.0"}))
    jobs = []
    _install_fake_pool(
        monkeypatch,
        lambda job: (jobs.append(job) or {
            "exp_id": job["exp_id"], "venue": job["venue"],
            "strategy_name": "s", "params": job["params"],
            "base": {"oos_trades": 0, "oos_net_ev": 0.0, "oos_net_pnl": 0.0,
                     "terminal_equity": 10_000.0, "max_drawdown_pct": 0.0,
                     "calmar_ratio": 0.0},
            "passed_stress_test": False,
        }),
        [],
    )
    _spr.run_queue_batch(max_tasks=5)
    assert len(jobs) == 2  # 2 venues x 1 empty-grid combo
    assert {j["venue"] for j in jobs} == {"kalshi", "polymarket_us"}
    assert all(j["params"] == {} for j in jobs)
    assert all(j["gates"] == {} for j in jobs)  # missing acceptance_gates -> {}