"""GAP107-13: forecast14.py - extended edge audit.

DRY-only: no live network, keys, services or production edits; the suite uses
pure engine calls with monkeypatched randomness/forced signals and tmp_path
output. In-process only.

Existing suites are NOT duplicated here: test_gap47_04 pins the constants,
config validation, the weighted ensemble formula (weights summing to 1.0),
boundary probabilities and the save_result JSON round-trip; test_forecast14
pins that main() exits non-zero with the provenance message. This file fills
the gaps those leave open:

  * _get_gbm_signal: edge_cents is ALWAYS 0.0 (mid is set equal to prob) and
    confidence is a constant 0.7 regardless of how extreme prob is, so a
    far-OTM signal (prob 0.001) reports zero edge; a GBM-only engine can
    never execute a trade (ensemble edge 0 < per_trade_pct*100).
  * _get_gbm_signal / _simulate_one_trade raise KeyError on a missing
    conditions key (no shape guard), while _get_ml_signal catches errors.
  * Non-finite/absurd GBM inputs are accepted silently: minutes_left 0 or
    negative -> prob 1.0, vol 0 -> 1.0, negative vol -> 0.999, negative
    spot -> 0.5 (a certain loss priced as a coin flip).
  * _get_kl_signal: edge_cents is unbounded while prob is clamped to 0.99
    (kl=100 -> edge 10000.0 cents on prob 0.99); kl tiny -> sub-cent edge
    on prob 0.9701. prob and edge are inconsistent by construction.
  * _ensemble_signal: when the configured weights do not sum to 1.0,
    confidence is weighted_conf / sum(weights) and is NOT 1.0 even when
    every signal has confidence 1.0; an all-zero-weight config with valid
    signals returns the neutral "no_valid_signals" marker (no ZeroDivision).
  * _simulate_one_trade skip path: edge == min_edge (8.0c) executes (the
    comparison is strict <), 7.999999c skips; the skip metrics dict has only
    {"skipped", "reason"} - no contracts/pnl/bankroll_after.
  * Zero or negative bankroll still trades 1 contract (max(1, ...)) and the
    resulting bankroll_after is negative.
  * run(): sims=0 raises IndexError (1-D array indexed with [:, -1]) instead
    of returning an empty/valid result.
  * run() days=0 / trades_per_day=0: degenerate fan charts (length 1 resp.
    days+1, constant at the initial bankroll), p_moonshot 0.0, p_ruin 0.0,
    cvar == initial bankroll.
  * run() ruin fill: trajectory length is days*trades_per_day+1 and the
    ruin value repeats to the end.
  * run() aggregation: model_contributions is uniform 1/sims across all five
    families even unused; cvar_95 == expected_final when all outcomes
    identical; p_moonshot/p_ruin with a huge bankroll and forced no-trades;
    output_path writes the file; timestamp is UTC-aware.
  * save_result persists only six config scalars (no seed, weights, use_*,
    fee_rate) so a saved forecast is not reproducible/reloadable.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

import numpy as np
import pytest

import forecast14 as f

COND = {
    "asset": "BTC",
    "spot": 50000,
    "strike": 49000,
    "minutes_left": 9,
    "vol": 0.8,
    "sigma_min": 0.001,
    "series": "KXBTC15M",
}

FAR_OTM = {**COND, "spot": 45000, "strike": 50000}


def _engine(**cfg):
    base = {"use_ml": False, "use_llm": False}
    base.update(cfg)
    return f.ForecastEngine(f.ForecastConfig(**base))


def _sig(family, prob, conf, edge=0.0):
    return f.ModelSignal(family=family, prob=prob, confidence=conf,
                        edge_cents=edge)


def _forced_trade(engine, pnl):
    """Pin every trade to a fixed P&L so run()/_simulate_one_trade are exact."""
    engine._simulate_one_trade = lambda cond, br: (pnl, {})


# --- GBM: zero edge, constant confidence, malformed input propagation -------

def test_gbm_edge_is_always_zero_and_confidence_constant():
    eng = _engine()
    itm = eng._get_gbm_signal(COND)
    otm = eng._get_gbm_signal(FAR_OTM)
    # edge is mid-based: mid == prob, so the "edge" is identically 0
    assert itm.edge_cents == 0.0
    assert otm.edge_cents == 0.0
    # confidence never adapts to the probability: 0.7 for 0.999 and for 0.001
    assert itm.confidence == 0.7
    assert otm.confidence == 0.7
    # the probabilities themselves are as expected (ITM near 1, far-OTM near 0)
    assert itm.prob > 0.99
    assert otm.prob < 0.01
    assert itm.metadata["vol"] == 0.8


def test_gbm_missing_conditions_key_raises_key_error():
    eng = _engine()
    bad = {k: v for k, v in COND.items() if k != "vol"}
    with pytest.raises(KeyError):
        eng._get_gbm_signal(bad)


def test_gbm_absurd_inputs_are_accepted_silently():
    eng = _engine()
    # expired / negative minutes -> prob 1.0
    assert eng._get_gbm_signal({**COND, "minutes_left": 0}).prob == 1.0
    assert eng._get_gbm_signal({**COND, "minutes_left": -5}).prob == 1.0
    # zero vol -> 1.0; negative vol -> 0.999 (no domain error)
    assert eng._get_gbm_signal({**COND, "vol": 0.0}).prob == 1.0
    assert eng._get_gbm_signal({**COND, "vol": -0.8}).prob == pytest.approx(0.999)
    # negative spot -> 0.5 (no sign guard)
    assert eng._get_gbm_signal({**COND, "spot": -50000}).prob == 0.5


def test_gbm_only_engine_never_executes_a_trade():
    # GBM is the only weighted family and its edge is always 0, so the
    # per_trade_pct*100 gate skips every trade even with prob 0.999.
    eng = _engine(weight_gbm=1.0, weight_ml=0.0, weight_llm=0.0,
                  weight_kl=0.0, weight_box=0.0)
    pnl, metrics = eng._simulate_one_trade(COND, 100.0)
    assert pnl == 0.0
    assert metrics["skipped"] is True
    assert metrics["reason"] == "edge_below_threshold"


# --- ensemble: non-unit weights, all-zero weights ----------------------------

def test_ensemble_weights_not_summing_to_one_scales_confidence():
    # 0.25 + 0.75 + 0.25 = 1.25; both inputs have confidence 1.0, yet the
    # output confidence is 1.0/1.25 = 0.8 because the denominator is the raw
    # weight sum and the numerator is the weighted sum.
    eng = _engine(weight_gbm=0.25, weight_ml=0.75, weight_llm=0.25,
                  weight_kl=0.0, weight_box=0.0)
    out = eng._ensemble_signal([_sig("gbm", 0.8, 1.0), _sig("ml", 0.6, 1.0)])
    assert out.prob == pytest.approx(0.65)
    assert out.confidence == pytest.approx(0.8)


def test_ensemble_all_zero_weights_returns_not_a_division_error():
    eng = _engine(weight_gbm=0.0, weight_ml=0.0, weight_llm=0.0,
                  weight_kl=0.0, weight_box=0.0)
    out = eng._ensemble_signal([_sig("gbm", 0.9, 1.0)])
    assert out.prob == 0.5
    assert out.confidence == 0.0
    assert out.metadata["reason"] == "no_valid_signals"


# --- KL: unbounded edge vs clamped prob --------------------------------------

def test_kl_edge_is_unbounded_while_prob_is_clamped():
    eng = _engine()
    orig = np.random.exponential
    try:
        np.random.exponential = lambda scale: 100.0
        huge = eng._get_kl_signal(COND)
        np.random.exponential = lambda scale: 0.0001
        tiny = eng._get_kl_signal(COND)
    finally:
        np.random.exponential = orig
    # kl=100 -> edge 10000.0c but prob clamped to 0.99, confidence 1.0
    assert huge.edge_cents == pytest.approx(10000.0)
    assert huge.prob == 0.99
    assert huge.confidence == 1.0
    # kl=0.0001 -> edge 0.01c but prob 0.9701 (above the 0.97 base)
    assert tiny.edge_cents == pytest.approx(0.01)
    assert tiny.prob == pytest.approx(0.9701)
    assert tiny.confidence == pytest.approx(0.0005)


def test_kl_and_box_disabled_paths_are_neutral():
    eng = _engine(use_kl=False, use_box=False)
    kl = eng._get_kl_signal(COND)
    box = eng._get_box_signal(COND)
    for sig in (kl, box):
        assert sig.prob == 0.5
        assert sig.confidence == 0.0
        assert sig.edge_cents == 0.0
        assert sig.metadata["reason"] == "disabled"


def test_box_forced_high_edge_shape():
    eng = _engine()
    orig_random = np.random.random
    orig_uniform = np.random.uniform
    try:
        np.random.random = lambda: 0.0            # forces has_box
        np.random.uniform = lambda a, b: 17.0      # edge inside 5-20
        box = eng._get_box_signal(COND)
    finally:
        np.random.random = orig_random
        np.random.uniform = orig_uniform
    assert box.prob == 0.99
    assert box.confidence == 0.95
    assert box.edge_cents == pytest.approx(17.0)
    assert box.metadata["box_type"] == "cross_venue"


# --- _simulate_one_trade: skip boundary, metrics, bankroll <= 0 --------------

def test_skip_is_strictly_less_than_min_edge():
    eng = _engine(per_trade_pct=0.08)  # min_edge = 8.0c
    assert eng.config.per_trade_pct * 100 == pytest.approx(8.0)

    eng._ensemble_signal = lambda sigs: _sig("ensemble", 0.5, 1.0, 7.999999)
    pnl, metrics = eng._simulate_one_trade(COND, 100.0)
    assert pnl == 0.0
    assert metrics == {"skipped": True, "reason": "edge_below_threshold"}
    # the skip metrics dict carries no contracts/pnl/bankroll_after keys
    assert "contracts" not in metrics and "pnl" not in metrics

    # exactly at the threshold executes (off-by-one: the guard is < not <=)
    eng._ensemble_signal = lambda sigs: _sig("ensemble", 0.5, 1.0, 8.0)
    pnl2, metrics2 = eng._simulate_one_trade(COND, 100.0)
    assert "skipped" not in metrics2
    assert metrics2["contracts"] >= 1
    assert "bankroll_after" in metrics2


def test_zero_or_negative_bankroll_still_trades_one_contract():
    eng = _engine()
    eng._ensemble_signal = lambda sigs: _sig("ensemble", 0.5, 1.0, 100.0)
    for bankroll in (0.0, -100.0, 1e-12):
        pnl, metrics = eng._simulate_one_trade(COND, bankroll)
        # max(1, int(trade_size/0.97)) floors at 1 contract
        assert metrics["contracts"] == 1
        assert metrics["bankroll_after"] == pytest.approx(bankroll + pnl)


def test_missing_conditions_key_propagates_through_simulate_one_trade():
    eng = _engine()
    with pytest.raises(KeyError):
        eng._simulate_one_trade({"asset": "BTC"}, 100.0)


# --- run(): degenerate sizes, aggregation, output, timestamp -----------------

def test_run_sims_zero_raises_index_error():
    eng = _engine(sims=0, days=2, trades_per_day=3)
    with pytest.raises(IndexError):
        eng.run()


def test_run_days_zero_degenerate_fan_chart():
    eng = _engine(sims=2, days=0, trades_per_day=3, initial_bankroll=100.0)
    result = eng.run()
    # one point per percentile (day 0 only)
    assert all(len(v) == 1 for v in result.fan_chart.values())
    assert result.fan_chart[50] == [100.0]
    assert result.expected_final == pytest.approx(100.0)
    assert result.cvar_95 == pytest.approx(100.0)
    assert result.p_moonshot == 0.0
    assert result.p_ruin == 0.0


def test_run_trades_per_day_zero_constant_fan_chart():
    eng = _engine(sims=2, days=2, trades_per_day=0, initial_bankroll=100.0)
    result = eng.run()
    assert all(len(v) == 3 for v in result.fan_chart.values())
    assert all(v == [100.0, 100.0, 100.0] for v in result.fan_chart.values())


def test_run_ruin_fill_reaches_total_points_length():
    eng = _engine(days=2, trades_per_day=3, initial_bankroll=100.0,
                  cash_floor_pct=0.5)
    # -99% per trade: bankroll 1.0 is below the 50.0 floor after trade 1
    _forced_trade(eng, -99.0)
    traj = eng.run_one_simulation()
    total_points = 2 * 3 + 1
    assert len(traj) == total_points
    assert traj[0] == pytest.approx(100.0)
    assert traj[1] == pytest.approx(1.0)
    assert all(v == pytest.approx(1.0) for v in traj[1:])


def test_run_aggregation_forced_pnl_and_uniform_contributions():
    eng = _engine(days=1, trades_per_day=2, sims=3, initial_bankroll=100.0)
    _forced_trade(eng, 2.5)
    result = eng.run()
    assert result.expected_final == pytest.approx(105.0)
    assert result.cvar_95 == pytest.approx(105.0)  # identical outcomes
    assert result.p_moonshot == 0.0
    assert result.p_ruin == 0.0
    # each family is credited +1 per sim and there are five families, so the
    # normalized contribution is a uniform 1/5 per family (not 1/sims), even
    # for the disabled ones
    assert set(result.model_contributions) == {
        "gbm", "ml", "llm", "kl", "box",
    }
    for fam, share in result.model_contributions.items():
        assert share == pytest.approx(1 / 5)
    assert sum(result.model_contributions.values()) == pytest.approx(1.0)


def test_run_huge_bankroll_forced_no_trades_gives_moonshot_one():
    eng = _engine(days=1, trades_per_day=1, sims=2,
                  initial_bankroll=7_000_000.0)
    _forced_trade(eng, 0.0)
    result = eng.run()
    assert result.p_moonshot == 1.0
    assert result.p_ruin == 0.0
    assert result.expected_final == pytest.approx(7_000_000.0)


def test_run_writes_output_path_and_utc_timestamp(tmp_path):
    out = tmp_path
    eng = _engine(days=1, trades_per_day=1, sims=2,
                  output_path=str(out / "forecast.json"))
    result = eng.run()
    import os
    assert os.path.exists(eng.config.output_path)
    assert result.sims_completed == 2
    ts = datetime.fromisoformat(result.timestamp)
    assert ts.tzinfo is not None
    assert ts.utcoffset().total_seconds() == 0


def test_save_result_drops_seed_weights_and_toggles_from_config(tmp_path):
    out = tmp_path
    eng = _engine(days=1, trades_per_day=1, sims=2, initial_bankroll=100.0,
                  per_trade_pct=0.11, max_exposure_pct=0.42,
                  cash_floor_pct=0.61, fee_rate=0.13)
    _forced_trade(eng, 1.0)
    result = eng.run()
    eng.save_result(result, str(out / "forecast.json"))
    data = json.loads(open(out / "forecast.json").read())
    # only the six persisted scalars; reproducibility inputs are dropped
    assert set(data["config"]) == {
        "initial_bankroll", "days", "sims", "per_trade_pct",
        "max_exposure_pct", "cash_floor_pct",
    }
    for dropped in ("seed", "weight_gbm", "weight_ml", "weight_llm",
                    "weight_kl", "weight_box", "fee_rate", "use_ml",
                    "use_llm", "use_kl", "use_box"):
        assert dropped not in data["config"]
    # the persisted fan chart is JSON-string keyed but the values survive
    assert set(data["fan_chart"]) == {"10", "25", "50", "75", "90"}