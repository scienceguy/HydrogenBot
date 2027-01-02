#!/usr/bin/env python3
"""GAP113-31: forecast14.py deep edge audit (target: /opt/HydrogenBot/forecast14.py).

DRY-only: in-process, mocked fixtures, no network/keys/services, no production
edits, ASCII-only, compile-clean. Locked path only.

Gaps filled beyond GAP107-13 (which pins the GBM/ensemble/KL/box/skip/aggregate
surface and the save_result config drop), test_gap47_04 (config validation) and
test_forecast14 (main() refuses to run):

  * _get_ml_signal success path was never exercised: the row built for
    predict_proba (strike/kalshi 0.97/fair GBM/spread 0.02) and the positional
    args (spot, sigma_min, minutes_left) are unpinned; a fake model pins
    prob/confidence 0.8/edge vs 0.97/metadata model lightgbm. The exception
    path returns the neutral {"reason": "error"} signal.
  * _get_ml_signal with no loaded model returns the neutral {"reason":
    "no_model"} signal (prob 0.5, confidence 0) and the ensemble then excludes
    it entirely (its weight never enters total_weight, so confidence drops to
    the supplied families only).
  * _get_llm_signal: disabled -> reason "disabled"; enabled does NOT call the
    LLM - it draws np.random.uniform and returns a signal tagged
    {"layer": "simulated"} (prob 0.6-0.95, conf 0.4-0.9, edge vs 0.97), so the
    "LLM" layer is a random placeholder, not an eval.
  * _ensemble_signal confidence divides by the sum of ALL configured weights,
    so passing only a subset of families with confidence 1.0 yields confidence
    0.5 (not 1.0). GAP107-13 pins the non-unit-weights case but not the
    missing-families dilution.
  * _simulate_one_trade: when fees.taker_fee_dollars exists the venue fee is
    used and config.fee_rate is IGNORED (the fallback branch is dead while the
    helper exists) - a fee_rate of 0.5 does not change P&L.
  * run_one_simulation with initial_bankroll below initial*cash_floor_pct
    trades zero times (flat trajectory) and run() reports p_ruin 1.0 with
    expected_final == initial_bankroll: the floor is an entry gate, not just
    an exit.
  * Seeding: __init__ seeds np/random but run_one_simulation does not re-seed,
    so only a fresh engine reproduces a trajectory (two fresh engines with the
    same seed match).
  * _load_ml_models with no local_data/models directory (chdir) is not fatal:
    the engine constructs with empty ml_models.
  * p_moonshot uses >= MOONSHOT_TARGET, so a bankroll exactly at $6.25M counts
    as a moonshot (the boundary is inclusive).
"""

from __future__ import annotations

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


def _engine(**cfg):
    base = {"use_ml": False, "use_llm": False}
    base.update(cfg)
    return f.ForecastEngine(f.ForecastConfig(**base))


def _sig(family, prob, conf, edge=0.0):
    return f.ModelSignal(family=family, prob=prob, confidence=conf,
                        edge_cents=edge)


class _FakeModel:
    def __init__(self, prob):
        self.prob = prob
        self.calls = []

    def predict_proba(self, row, spot, sigma_min, minutes_left):
        self.calls.append((row, spot, sigma_min, minutes_left))
        return self.prob


# --- _get_ml_signal: success row/args, exception, no-model exclusion ---------

def test_ml_signal_success_row_and_positional_args():
    eng = _engine(use_ml=False)
    model = _FakeModel(0.9)
    eng.ml_models = {"BTC": model}
    sig = eng._get_ml_signal(COND)
    assert sig.family == "ml"
    assert sig.prob == 0.9
    assert sig.confidence == 0.8
    assert sig.edge_cents == pytest.approx(-7.0)  # vs the 0.97 kalshi input
    assert sig.metadata == {"model": "lightgbm"}

    row, spot, sigma_min, minutes_left = model.calls[0]
    assert row == {
        "strike": COND["strike"],
        "kalshi": 0.97,
        "fair": f.gbm_probability_yes_wins(
            COND["spot"], COND["strike"], COND["minutes_left"], COND["vol"]),
        "spread": 0.02,
    }
    assert (spot, sigma_min, minutes_left) == (
        COND["spot"], COND["sigma_min"], COND["minutes_left"])


def test_ml_signal_exception_returns_error_neutral():
    class Boom:
        def predict_proba(self, *a, **k):
            raise RuntimeError("boom")

    eng = _engine()
    eng.ml_models = {"BTC": Boom()}
    sig = eng._get_ml_signal(COND)
    assert (sig.prob, sig.confidence, sig.edge_cents) == (0.5, 0.0, 0.0)
    assert sig.metadata == {"reason": "error"}


def test_ml_signal_no_model_is_excluded_from_ensemble():
    eng = _engine()
    eng.ml_models = {}
    sig = eng._get_ml_signal(COND)
    assert (sig.prob, sig.confidence, sig.edge_cents) == (0.5, 0.0, 0.0)
    assert sig.metadata == {"reason": "no_model"}

    # confidence 0 means the ml weight never enters total_weight, so the
    # ensemble is exactly the gbm signal and the confidence is that weight
    # divided by the full configured weight sum (0.25 / 1.0)
    out = eng._ensemble_signal([_sig("gbm", 0.8, 1.0, 0.0), sig])
    assert out.prob == pytest.approx(0.8)
    assert out.confidence == pytest.approx(0.25)


# --- _get_llm_signal: disabled vs the simulated placeholder -------------------

def test_llm_signal_disabled_and_enabled_is_simulated(monkeypatch):
    off = _engine(use_llm=False)
    sig = off._get_llm_signal(COND)
    assert (sig.prob, sig.confidence, sig.edge_cents) == (0.5, 0.0, 0.0)
    assert sig.metadata == {"reason": "disabled"}

    on = _engine(use_llm=True)
    monkeypatch.setattr(np.random, "uniform",
                        lambda lo, hi: 0.8 if lo == 0.6 else 0.7)
    sim = on._get_llm_signal(COND)
    assert sim.prob == 0.8
    assert sim.confidence == 0.7
    assert sim.edge_cents == pytest.approx(-17.0)
    assert sim.metadata == {"layer": "simulated"}


# --- _ensemble_signal: confidence over ALL configured weights ------------------

def test_ensemble_confidence_diluted_by_unsupplied_families():
    eng = _engine()  # default weights sum to 1.0
    out = eng._ensemble_signal([_sig("gbm", 0.8, 1.0, 0.0),
                               _sig("ml", 0.6, 1.0, 0.0)])
    assert out.prob == pytest.approx(0.7)
    # every supplied signal has confidence 1.0, yet the confidence is 0.5
    # because llm/kl/box weights (0.5 total) are in the denominator
    assert out.confidence == pytest.approx(0.5)
    assert out.metadata["n_signals"] == 2


# --- _simulate_one_trade: venue fee wins, config.fee_rate ignored -------------

def test_simulate_one_trade_uses_venue_fee_and_ignores_fee_rate(monkeypatch):
    import fees

    eng = _engine(per_trade_pct=0.08, fee_rate=0.5)
    eng._ensemble_signal = lambda sigs: _sig("ensemble", 0.5, 1.0, 100.0)
    monkeypatch.setattr(np.random, "random", lambda: 0.0)  # forced win
    pnl, metrics = eng._simulate_one_trade(COND, 1000.0)

    contracts = metrics["contracts"]
    assert contracts == max(1, int(1000.0 * 0.08 / 0.97))
    expected_fee = fees.taker_fee_dollars(contracts, 0.97)
    assert pnl == pytest.approx(contracts * 0.03 - expected_fee)
    # the dead fallback (contracts * 0.97 * fee_rate) would be ~40x larger
    fallback_pnl = contracts * 0.03 - contracts * 0.97 * 0.5
    assert abs(pnl - fallback_pnl) > 1.0


# --- run(): initial bankroll below the cash floor ------------------------------

def test_run_initial_below_cash_floor_is_flat_and_counts_as_ruin():
    eng = _engine(initial_bankroll=100.0, cash_floor_pct=2.0,
                  days=1, trades_per_day=3, sims=1)
    # the floor is 200.0, so the pre-trade ruin check fires before trade 1
    assert eng.run_one_simulation() == [100.0] * 4
    result = eng.run()
    assert result.p_ruin == 1.0
    assert result.expected_final == pytest.approx(100.0)


# --- seeding: only a fresh engine reproduces a trajectory ----------------------

def test_fresh_engines_with_same_seed_reproduce_trajectory():
    def build():
        eng = _engine(seed=11, days=1, trades_per_day=3, per_trade_pct=0.02)
        eng._ensemble_signal = lambda sigs: _sig("ensemble", 0.6, 1.0, 50.0)
        return eng

    a, b = build(), build()
    assert a.run_one_simulation() == b.run_one_simulation()


# --- _load_ml_models: missing directory is not fatal ---------------------------

def test_load_ml_models_missing_directory_is_not_fatal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    eng = _engine(use_ml=True, days=1, trades_per_day=1, sims=1)
    assert eng.ml_models == {}


# --- p_moonshot boundary is inclusive -----------------------------------------

def test_moonshot_boundary_is_inclusive_at_target():
    assert f.MOONSHOT_TARGET == 6_250_000
    eng = _engine(initial_bankroll=6_250_000.0, days=1, trades_per_day=1,
                  sims=1)
    eng._simulate_one_trade = lambda cond, br: (0.0, {})
    assert eng.run().p_moonshot == 1.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))