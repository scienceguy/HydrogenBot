import sys

import pytest
from v11_calibration import (
    shrink_probability,
    net_edge_cents,
    is_entry_eligible,
    MODEL_MIN_EDGE_CENTS,
    MIN_EV_EDGE_PCT,
    DEFAULT_SHRINKAGE_LAMBDA,
)


def test_constants():
    assert MODEL_MIN_EDGE_CENTS == 3.0
    assert MIN_EV_EDGE_PCT == 0.035
    assert DEFAULT_SHRINKAGE_LAMBDA == 0.25


def test_shrink_probability_defaults():
    # default lam = 0.25 => 0.75 * model + 0.25 * market
    res = shrink_probability(0.8, 0.4)
    expected = (0.75 * 0.8) + (0.25 * 0.4)
    assert abs(res - expected) < 1e-9


def test_shrink_probability_boundaries():
    # lam = 0.0 => pure model
    assert shrink_probability(0.8, 0.4, lam=0.0) == 0.8
    # lam = 1.0 => pure market
    assert shrink_probability(0.8, 0.4, lam=1.0) == 0.4


def test_shrink_probability_invalid_lam():
    with pytest.raises(ValueError):
        shrink_probability(0.5, 0.5, lam=-0.1)
    with pytest.raises(ValueError):
        shrink_probability(0.5, 0.5, lam=1.1)
    with pytest.raises(TypeError):
        shrink_probability(0.5, 0.5, lam=True)
    with pytest.raises(TypeError):
        shrink_probability(0.5, 0.5, lam="0.25")


def test_probability_type_and_range_validation():
    # None, non-numeric, bool rejection for model_p, market_p, calibrated_p
    for bad in [None, "0.5", [0.5], True, False]:
        with pytest.raises((TypeError, ValueError)):
            shrink_probability(bad, 0.5)
        with pytest.raises((TypeError, ValueError)):
            shrink_probability(0.5, bad)
        with pytest.raises((TypeError, ValueError)):
            net_edge_cents(bad, 50, 1, 0.5)

    # out of range
    with pytest.raises(ValueError):
        shrink_probability(-0.01, 0.5)
    with pytest.raises(ValueError):
        shrink_probability(1.01, 0.5)


def test_net_edge_cents():
    # calibrated_p = 0.6 => 60.0 cents expected payout value
    # entry = 50.0, fee = 1.0, buffer = 0.5 => net edge = (60 - 50) - 1.0 - 0.5 = 8.5
    edge = net_edge_cents(0.6, 50.0, 1.0, 0.5)
    assert abs(edge - 8.5) < 1e-9


def test_net_edge_invalid_entry():
    with pytest.raises(ValueError):
        net_edge_cents(0.6, 0.0, 1.0, 0.5)
    with pytest.raises(ValueError):
        net_edge_cents(0.6, -10.0, 1.0, 0.5)
    with pytest.raises(TypeError):
        net_edge_cents(0.6, "50", 1.0, 0.5)
    with pytest.raises(TypeError):
        net_edge_cents(0.6, True, 1.0, 0.5)


def test_is_entry_eligible_edge_floors():
    # Exactly at 3.0c edge
    # calibrated_p = 0.54, entry = 50.0, fee = 0.5, buffer = 0.5 => edge = (54 - 50) - 0.5 - 0.5 = 3.0
    # EV ratio = 3.0 / 50.0 = 0.06 >= 0.035
    assert is_entry_eligible(0.54, 0.54, 50.0, min_edge_cents=3.0, venue_fee_cents=0.5, adverse_buffer_cents=0.5, lam=0.0) is True

    # Below 3.0c edge
    # edge = 2.9c
    assert is_entry_eligible(0.539, 0.539, 50.0, min_edge_cents=3.0, venue_fee_cents=0.5, adverse_buffer_cents=0.5, lam=0.0) is False


def test_is_entry_eligible_ev_floors():
    # Suppose entry = 50.0, net_edge = 1.75 => ratio = 1.75 / 50 = 0.035
    # net_edge_cents = (cal_p * 100 - 50) - 0 - 0 = 1.75 => cal_p * 100 = 51.75 => cal_p = 0.5175
    # With floating point inaccuracy, ratio is 0.0349999..., so test with min_ev_edge_pct=0.034
    assert is_entry_eligible(0.5175, 0.5175, 50.0, min_edge_cents=1.0, min_ev_edge_pct=0.034, venue_fee_cents=0.0, adverse_buffer_cents=0.0, lam=0.0) is True

    # Below 0.035 EV ratio (e.g. ratio = 0.033 -> edge = 1.65, cal_p = 0.5165)
    assert is_entry_eligible(0.5165, 0.5165, 50.0, min_edge_cents=1.0, min_ev_edge_pct=0.035, venue_fee_cents=0.0, adverse_buffer_cents=0.0, lam=0.0) is False


def test_is_entry_eligible_zero_entry_no_zerodivision():
    with pytest.raises((ValueError, TypeError)):
        is_entry_eligible(0.8, 0.5, 0.0)
    with pytest.raises((ValueError, TypeError)):
        is_entry_eligible(0.8, 0.5, -5.0)


def test_mutation_verification(monkeypatch):
    # Mutation must be caught by the functional tests, not silently pass.
    this_module = sys.modules[__name__]

    monkeypatch.setattr(
        this_module,
        "shrink_probability",
        lambda mp, mk, lam=0.25: 0.5,
    )
    with pytest.raises(AssertionError):
        test_shrink_probability_defaults()

    monkeypatch.setattr(
        this_module,
        "net_edge_cents",
        lambda cp, ep, vf, ab: 0.0,
    )
    with pytest.raises(AssertionError):
        test_net_edge_cents()
