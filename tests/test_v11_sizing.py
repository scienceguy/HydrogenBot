import sys

import pytest
from v11_sizing import (
    DEFAULT_KELLY_FRACTION,
    DEFAULT_MIN_CONTRACTS,
    V11_EQUITY_CAP_PCT,
    V11SizingDecision,
    apply_v11_caps,
    contracts_from_notional,
    kelly_position_notional,
    single_side_lock,
)

PRICE_50C = 50


def test_constants():
    assert DEFAULT_KELLY_FRACTION == 0.25
    assert V11_EQUITY_CAP_PCT == 0.025
    assert DEFAULT_MIN_CONTRACTS == 0.01


# --- kelly_position_notional ---


def test_kelly_position_notional_simple_case():
    # p=0.6, b=1.0 => full_kelly = (0.6 - 0.4)/1.0 = 0.2
    # notional = 0.2 * 0.25 * 1000 = 50.0
    notional = kelly_position_notional(0.6, 1.0, 1000.0, 0.25)
    assert notional == pytest.approx(50.0)


def test_kelly_position_notional_fraction_scaling():
    # same edge (0.2 full kelly), bankroll 1000
    assert kelly_position_notional(0.6, 1.0, 1000.0, 0.20) == pytest.approx(40.0)
    assert kelly_position_notional(0.6, 1.0, 1000.0, 0.25) == pytest.approx(50.0)
    assert kelly_position_notional(0.6, 1.0, 1000.0, 0.30) == pytest.approx(60.0)


def test_kelly_position_notional_default_fraction():
    assert kelly_position_notional(0.6, 1.0, 1000.0) == pytest.approx(50.0)


def test_kelly_position_notional_no_edge_raises():
    # p=0.4, b=1.0 => full_kelly = (0.4 - 0.6)/1.0 = -0.2 <= 0
    with pytest.raises(ValueError):
        kelly_position_notional(0.4, 1.0, 1000.0, 0.25)
    # p=0.0 => no edge
    with pytest.raises(ValueError):
        kelly_position_notional(0.0, 1.0, 1000.0, 0.25)


def test_kelly_position_notional_invalid_inputs():
    for bad in [None, "0.6", [0.6], True, False]:
        with pytest.raises(TypeError):
            kelly_position_notional(bad, 1.0, 1000.0, 0.25)
        with pytest.raises(TypeError):
            kelly_position_notional(0.6, bad, 1000.0, 0.25)
        with pytest.raises(TypeError):
            kelly_position_notional(0.6, 1.0, bad, 0.25)
        with pytest.raises(TypeError):
            kelly_position_notional(0.6, 1.0, 1000.0, bad)

    # out of range
    with pytest.raises(ValueError):
        kelly_position_notional(-0.01, 1.0, 1000.0, 0.25)
    with pytest.raises(ValueError):
        kelly_position_notional(1.01, 1.0, 1000.0, 0.25)
    with pytest.raises(ValueError):
        kelly_position_notional(0.6, 0.0, 1000.0, 0.25)      # net_odds not positive
    with pytest.raises(ValueError):
        kelly_position_notional(0.6, 1.0, 0.0, 0.25)        # bankroll not positive
    with pytest.raises(ValueError):
        kelly_position_notional(0.6, 1.0, 1000.0, 0.0)       # fraction not in (0,1]
    with pytest.raises(ValueError):
        kelly_position_notional(0.6, 1.0, 1000.0, 1.5)       # fraction > 1


# --- contracts_from_notional ---


def test_contracts_from_notional_price_conversion():
    # $50.00 at 50c/contract => 100 contracts; 100 * 0.50 = 50.00 <= 50.00
    contracts = contracts_from_notional(50.0, PRICE_50C)
    assert contracts == 100.0
    assert contracts * 0.50 <= 50.0 + 1e-9


def test_contracts_from_notional_min_contracts():
    # $0.005 at 50c => affordable 0.01 => exactly one min lot
    assert contracts_from_notional(0.005, PRICE_50C) == 0.01
    # $0.004 at 50c => affordable 0.008 < 0.01 => cannot afford a lot
    assert contracts_from_notional(0.004, PRICE_50C) == 0.0


def test_contracts_from_notional_never_exceeds_notional():
    # contracts * price must never exceed the notional
    for notional in (50.0, 100.0, 0.5, 0.01, 123.45):
        contracts = contracts_from_notional(notional, PRICE_50C)
        assert contracts * 0.50 <= notional + 1e-9, (notional, contracts)


def test_contracts_from_notional_invalid_inputs():
    for bad in [None, "50", [50], True, False]:
        with pytest.raises(TypeError):
            contracts_from_notional(bad, PRICE_50C)
        with pytest.raises(TypeError):
            contracts_from_notional(50.0, bad)
    # non-positive notional / price
    with pytest.raises(ValueError):
        contracts_from_notional(0.0, PRICE_50C)
    with pytest.raises(ValueError):
        contracts_from_notional(-5.0, PRICE_50C)
    with pytest.raises(ValueError):
        contracts_from_notional(50.0, 0.0)
    with pytest.raises(ValueError):
        contracts_from_notional(50.0, -10.0)
    with pytest.raises(ValueError):
        contracts_from_notional(50.0, PRICE_50C, min_contracts=-1.0)


# --- apply_v11_caps ---


def test_apply_v11_caps_within_cap():
    equity = 10000.0
    cap = equity * V11_EQUITY_CAP_PCT  # 250.0
    decision = apply_v11_caps(200.0, equity, price_cents=PRICE_50C)
    assert isinstance(decision, V11SizingDecision)
    assert decision.approved_notional == 200.0
    assert decision.capped is False
    assert decision.reason == "within_equity_cap"
    # 200.0 / 0.50 = 400 contracts
    assert decision.contracts == 400.0
    assert decision.contracts * 0.50 <= decision.approved_notional + 1e-9


def test_apply_v11_caps_cap_exact():
    equity = 10000.0
    cap = equity * V11_EQUITY_CAP_PCT  # 250.0
    decision = apply_v11_caps(cap, equity, price_cents=PRICE_50C)
    assert decision.approved_notional == cap
    assert decision.capped is False
    assert decision.reason == "within_equity_cap"


def test_apply_v11_caps_cap_above():
    equity = 10000.0
    cap = equity * V11_EQUITY_CAP_PCT  # 250.0
    decision = apply_v11_caps(300.0, equity, price_cents=PRICE_50C)
    assert decision.approved_notional == cap
    assert decision.capped is True
    assert decision.reason == "capped_to_equity_cap"
    # contracts must not exceed what the approved notional can buy
    assert decision.contracts * 0.50 <= decision.approved_notional + 1e-9
    assert decision.contracts == contracts_from_notional(cap, PRICE_50C)


def test_apply_v11_caps_no_price_conversion():
    decision = apply_v11_caps(200.0, 10000.0)
    assert decision.approved_notional == 200.0
    assert decision.capped is False
    assert decision.reason == "within_equity_cap_no_price_conversion"
    assert decision.contracts == 0.0

    decision = apply_v11_caps(300.0, 10000.0)
    assert decision.capped is True
    assert decision.reason == "capped_to_equity_cap_no_price_conversion"
    assert decision.contracts == 0.0


def test_apply_v11_caps_invalid_inputs():
    for bad in [None, "200", [200], True, False]:
        with pytest.raises(TypeError):
            apply_v11_caps(bad, 10000.0)
        with pytest.raises(TypeError):
            apply_v11_caps(200.0, bad)
    with pytest.raises(ValueError):
        apply_v11_caps(0.0, 10000.0)
    with pytest.raises(ValueError):
        apply_v11_caps(-5.0, 10000.0)
    with pytest.raises(ValueError):
        apply_v11_caps(200.0, 0.0)
    with pytest.raises(ValueError):
        apply_v11_caps(200.0, 10000.0, cap_pct=0.0)
    with pytest.raises(ValueError):
        apply_v11_caps(200.0, 10000.0, cap_pct=1.5)
    with pytest.raises(TypeError):
        apply_v11_caps(200.0, 10000.0, price_cents="50")
    with pytest.raises(ValueError):
        apply_v11_caps(200.0, 10000.0, price_cents=0.0)


# --- single_side_lock ---


def test_single_side_lock_accepts_same_side():
    assert single_side_lock([], "YES") == (True, "single_side_lock_accepted")
    assert single_side_lock(None, "YES") == (True, "single_side_lock_accepted")
    assert single_side_lock(["YES"], "YES") == (True, "single_side_lock_accepted")
    # case normalization
    assert single_side_lock(["yes"], "YES") == (True, "single_side_lock_accepted")
    assert single_side_lock(["YES"], "yes") == (True, "single_side_lock_accepted")
    # BUY/SELL aliases canon to YES/NO
    assert single_side_lock(["BUY"], "YES") == (True, "single_side_lock_accepted")
    assert single_side_lock(["SELL"], "NO") == (True, "single_side_lock_accepted")
    # multiple existing, all matching
    assert single_side_lock(["YES", "YES", "yes"], "YES") == (
        True,
        "single_side_lock_accepted",
    )


def test_single_side_lock_rejects_opposite_side():
    assert single_side_lock(["YES"], "NO") == (False, "side_conflict")
    assert single_side_lock(["NO"], "YES") == (False, "side_conflict")
    assert single_side_lock(["YES", "NO"], "YES") == (False, "side_conflict")
    assert single_side_lock(["BUY"], "NO") == (False, "side_conflict")


def test_single_side_lock_rejects_invalid_side():
    assert single_side_lock(["YES"], None) == (False, "invalid_new_side")
    assert single_side_lock(["YES"], "") == (False, "invalid_new_side")
    assert single_side_lock(["YES"], "MAYBE") == (False, "invalid_new_side")
    assert single_side_lock(["YES", 5], "YES") == (False, "invalid_existing_side")
    assert single_side_lock(["YES", "MAYBE"], "YES") == (False, "invalid_existing_side")


# --- mutation verification ---


def test_mutation_verification_cap_enforcement(monkeypatch):
    # Mutation must be caught: a cap-ignoring apply_v11_caps must fail the
    # cap-above test rather than silently passing.
    this_module = sys.modules[__name__]

    original = this_module.apply_v11_caps

    def uncapped(notional, equity, cap_pct=V11_EQUITY_CAP_PCT, min_contracts=DEFAULT_MIN_CONTRACTS, price_cents=None):
        # pretend nothing is ever capped
        contracts = contracts_from_notional(notional, price_cents, min_contracts) if price_cents is not None else 0.0
        return V11SizingDecision(notional, contracts, "within_equity_cap", False)

    monkeypatch.setattr(this_module, "apply_v11_caps", uncapped)
    with pytest.raises(AssertionError):
        test_apply_v11_caps_cap_above()


def test_mutation_verification_side_lock(monkeypatch):
    this_module = sys.modules[__name__]
    original = this_module.single_side_lock

    def always_accept(existing_sides, new_side):
        return (True, "single_side_lock_accepted")

    monkeypatch.setattr(this_module, "single_side_lock", always_accept)
    with pytest.raises(AssertionError):
        test_single_side_lock_rejects_opposite_side()
