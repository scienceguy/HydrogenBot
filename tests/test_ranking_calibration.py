"""Calibration regression tests for ranking_model (Coin Race ranking).

Evidence base (lane Phi, 2026-12-14/15): 2,400 settled KXCRYPTOLEAD15M events
(2026-11-19 .. 2026-12-14, Kalshi public API) scored with
ranking_probabilities on vol/correlation measured from Binance 1m candles over
the same window (n=2424 non-overlapping 15m returns). Recorded full-set
metrics: uniform-q=0.2 Brier 0.15979; module default rho=0.80 + measured
per-coin sigmas 0.15724 (calibration slope 2.68); full measured correlation
matrix 0.15552 (slope 1.03). The module-only scalar-rho path is therefore NOT
calibrated enough for shadow use and the rho default stays 0.80 - changing a
default here requires re-deriving the measurement, so these tests pin it.

The fixture holds 60 real settled events (including all 5 venue ties, each a
two-way $0.50 split) spread across the period; spots are Binance 1m closes at
the window-start minute. Full report: /tmp/opencode/phi_ranking_calibration.md
"""
import json
from pathlib import Path

import pytest

from ranking_model import RankingParams, ranking_probabilities

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DATA = json.loads(
    (FIXTURES / "kxcryptolead15m_calibration_60.json").read_text())
COINS = ["BTC", "ETH", "SOL", "XRP", "HYPE"]

# Measured from Binance 1m candles over the event window 2026-11-19..2026-12-14
# (n=2424 windows); mean of the std-based and RMS-based per-minute estimators.
SIGMA_PER_MIN = {"BTC": 0.0012161, "ETH": 0.0011743, "SOL": 0.0012113,
                 "XRP": 0.0011496, "HYPE": 0.0014867}
RHO_MEASURED_MEAN = 0.8040   # off-diagonal mean of the measured matrix
FIXTURE_BRIER = 0.15046      # deterministic at the fixed seed below


def _params(spots, **kw):
    base = dict(spots=spots, sigma_per_min=dict(SIGMA_PER_MIN),
                minutes_left=15.0)
    base.update(kw)
    return RankingParams(**base)


def _fixture_predictions(**kw):
    return [ranking_probabilities(_params(e["spots"], **kw))
            for e in DATA["events"]]


def _brier(preds):
    pairs = [(preds[i][c], e["pay"][c])
             for i, e in enumerate(DATA["events"]) for c in COINS]
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def test_measured_parameters_reproduce_recorded_brier():
    # A regression guard: the recorded fixture Brier is deterministic (fixed
    # seed, fixed data), so a moved default or a broken sigma path shows here.
    brier = _brier(_fixture_predictions())
    assert brier == pytest.approx(FIXTURE_BRIER, abs=0.002)


def test_model_beats_uniform_on_fixture():
    brier = _brier(_fixture_predictions())
    uniform = sum((0.2 - e["pay"][c]) ** 2
                  for e in DATA["events"] for c in COINS) / (
                  len(DATA["events"]) * len(COINS))
    assert brier < uniform


def test_high_vol_coin_gets_the_modal_prediction():
    # HYPE carries the measured-highest sigma (0.14867%/min) and must get the
    # modal rank-1 probability; the realized HYPE win rate was 33.0% against
    # 15.0-18.6% for the others.
    preds = _fixture_predictions()
    mean_q = {c: sum(p[c] for p in preds) / len(preds) for c in COINS}
    assert max(mean_q, key=mean_q.get) == "HYPE"
    others = max(v for c, v in mean_q.items() if c != "HYPE")
    assert mean_q["HYPE"] > 0.22
    assert mean_q["HYPE"] - others > 0.03


def test_fixture_payoffs_follow_the_venue_tie_rule():
    # Rules_secondary: tied coins pay $1/n rounded down to cents. Every
    # fractional payoff in the fixture must be a 2-way $0.50 split.
    ties = [e for e in DATA["events"]
            if any(0.0 < v < 1.0 for v in e["pay"].values())]
    assert len(ties) >= 1
    for e in ties:
        frac = {c: v for c, v in e["pay"].items() if 0.0 < v < 1.0}
        assert set(frac.values()) == {0.5}
        assert sum(e["pay"].values()) == 1.0


def test_probabilities_ignore_spot_levels():
    # Structural: spots only define the outcome set, so the module emits the
    # SAME distribution every event (a static prior). The calibration ceiling
    # is the per-coin constant model (Brier 0.15566 on the full set); this
    # test pins that ceiling so q variation is never mistaken for signal.
    a = ranking_probabilities(_params(
        {c: 1.0 for c in COINS}))
    b = ranking_probabilities(_params(
        {"BTC": 61000.0, "ETH": 1700.0, "SOL": 71.0, "XRP": 0.96, "HYPE": 62.0}))
    assert a == b


def test_default_rho_is_the_measured_effective_scalar():
    # Recorded rejection of a default change: measured off-diagonal mean is
    # 0.8040 over the calibration window and 0.7600 over the trailing 7 days;
    # the Brier delta of the measured scalar against 0.80 is 0.00002 on
    # n=2,400. Both estimates straddle 0.80, so the default stays.
    p = _params({"BTC": 1.0, "ETH": 1.0})
    assert p.rho == 0.80
    assert abs(RHO_MEASURED_MEAN - 0.80) <= 0.02
    q = ranking_probabilities(_params(
        {"BTC": 1.0, "ETH": 1.0}, rho=RHO_MEASURED_MEAN))
    assert abs(sum(q.values()) - 1.0) < 1e-9


def test_seed_stays_fixed():
    assert _params({"BTC": 1.0, "ETH": 1.0}).seed == 261118856