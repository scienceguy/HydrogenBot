"""Tests for ranking_model (Coin Race argmax probabilities)."""
import pytest

from ranking_model import RankingParams, ranking_probabilities

FIVE_COINS = {"BTC": 100000.0, "ETH": 3000.0, "SOL": 200.0,
              "XRP": 2.0, "HYPE": 30.0}


def _params(**kw):
    base = dict(spots=dict(FIVE_COINS), sigma_per_min=0.001,
                minutes_left=10.0)
    base.update(kw)
    return RankingParams(**base)


def test_probabilities_sum_to_one():
    q = ranking_probabilities(_params())
    assert len(q) == 5
    assert sum(q.values()) == pytest.approx(1.0, abs=1e-9)
    assert all(v >= 0.0 for v in q.values())


def test_deterministic_fixed_seed():
    assert ranking_probabilities(_params()) == ranking_probabilities(_params())


def test_symmetric_inputs_equal_probabilities():
    q = ranking_probabilities(_params())
    values = list(q.values())
    assert max(values) - min(values) < 0.05


def test_per_coin_sigma_moves_probability():
    # A coin with HALF the volatility of the others (same co-movement) is
    # still symmetric in pure relative-return terms ONLY if sigmas differ:
    # with equal means the LOW-vol coin ranks no differently in expectation,
    # so equal sigmas must stay near-uniform. Raise SOL's sigma and its
    # probability must move (fat right tail -> more extremes both ways;
    # the argmax favors the high-vol coin).
    flat = ranking_probabilities(_params())
    skewed = ranking_probabilities(
        _params(sigma_per_min={c: 0.001 for c in FIVE_COINS} | {"SOL": 0.004}))
    assert skewed["SOL"] != pytest.approx(flat["SOL"], abs=1e-6)


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        ranking_probabilities(_params(minutes_left=0.0))
    with pytest.raises(ValueError):
        ranking_probabilities(_params(rho=1.0))
    assert ranking_probabilities(_params(spots={"BTC": 1.0})) == {"BTC": 1.0}
    assert ranking_probabilities(_params(spots={})) == {}


def test_binary_case_splits_near_half():
    q = ranking_probabilities(_params(spots={"BTC": 1.0, "ETH": 1.0}))
    assert q["BTC"] == pytest.approx(0.5, abs=0.02)
    assert q["ETH"] == pytest.approx(0.5, abs=0.02)
