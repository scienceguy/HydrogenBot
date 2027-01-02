"""GAP108-24: model.py - third-pass edge audit (EP/BVA, malformed, non-finite).

DRY-only: pure/mocked fixtures only - no live network, keys, services or
production edits. Existing suites are NOT duplicated here: test_model.py (25),
test_gap107_15_gap107_gbm_audit.py (60), test_gap48_16_gap48_ranking_model_math.py
(21, ranking_probabilities only), test_model_locked_share_independent.py (3),
test_gap106_18 and test_gap107_06 cover other layers. This file fills:

  * _black_scholes_d2_probability: years<=0 / sigma<=0 collapse to the
    deterministic 1.0/0.0 by spot>=strike (equality -> 1.0), and a ValueError
    from a non-positive log ratio falls back to 0.5.
  * gbm_probability_yes_wins: NO non-finite validation - nan/inf volatility,
    minutes, spot, strike or index_bias_bps all silently saturate to the
    0.999 collar (0.999, not 0.5/1.0); negative volatility is squared, so it
    equals the positive-vol probability; zero volatility is deterministic
    (1.0/0.0); minutes<=0 prices against the BIASED index spot, so a bias
    large enough to flip the sign at expiry returns 1.0; spot/strike <= 0
    returns 0.5 but nan does not (it saturates); spot==strike is 0.49928...
    not exactly 0.5 (drift term).
  * gbm_probability_range_yes_wins: no 0.001 collar - a 1e-4-wide far bucket
    is a tiny positive (2.7e-12), unlike the one-boundary 0.001 floor; wide
    caps at 1.0 and far-narrow is 0.0; invalid bounds/spot raise ValueError
    but NAN bounds do not raise and saturate to 1.0.
  * momentum_adjusted_probability: minutes<=0 returns the RAW base unclamped
    (mid 150 -> 1.5, mid -50 -> -0.5), bypassing the [0.001, 0.999] clamp
    that applies once minutes remain; max_adjustment_cents=0 disables the
    adjustment, and a NEGATIVE cap behaves as +|cap| (fixed +5c -> 0.55)
    rather than disabling or erroring; the cap is inclusive at the boundary.
  * locked_share_probability: mid 0/100 collapse to the 0.001/0.999 collar,
    mid exactly 50 is a fixed point (0.5) for any seconds, and seconds
    0/60/61/negative all return the raw base while 59 still adjusts (the
    settled boundary is inclusive at 60).
  * edge_cents is plain arithmetic (nan propagates, no guard).
  * taker_fee_cents_at delegates exactly to fees.taker_fee_cents (0 and 100
    contracts parity).
  * model_probability_from_market: an UNKNOWN model_type with mid None returns
    0.5 before the type is validated (validation bypass), while a mid raises
    ValueError; mid=0 raw_mid returns 0.0 (None and 0 are different); the
    range path raises on missing bounds, passes a far tail through as 0.0
    (no collar) and prices inclusive expiry at 1.0; gbm spot==strike prefers
    yes_bid then yes_ask (0 falls through) else GBM; gbm minutes<=0 returns
    1.0/0.0 ignoring the mid; the 3% and 5% cap boundaries are off-by-one
    (rel_dist exactly 0.03 uses the 5% cap, exactly 0.05 uses none);
    with the final-minute flag OFF, momentum/locked_share with seconds==0 and
    ws None return None (skip) while seconds>0 amplifies through
    locked_share_probability; with the flag ON, ws None/empty/raising all
    return None and a working ws delegates to the pricer with the fixed
    robust sigma 1.4826*5e-5, while raw_mid/momentum with a ws are skipped.
"""

from __future__ import annotations

import math
from statistics import NormalDist

import pytest

import config
import fees
import model


def _market(mid, bid=None, ask=None, ticker="TEST"):
    class FakeMarket:
        pass
    m = FakeMarket()
    m.mid_yes = mid
    m.yes_bid = bid
    m.yes_ask = ask
    m.ticker = ticker
    return m


def _d2(spot, strike, minutes, vol, r=0.05):
    T = minutes / (365.0 * 24.0 * 60.0)
    z = (math.log(spot / strike) + (r - 0.5 * vol * vol) * T) / (vol * math.sqrt(T))
    return NormalDist().cdf(z)


# --- _black_scholes_d2_probability: degenerate time/vol and error fallback --

def test_private_bs_helper_zero_years_is_deterministic():
    assert model._black_scholes_d2_probability(50000, 49000, 0.0, 0.8, 0.05) == 1.0
    assert model._black_scholes_d2_probability(49000, 50000, 0.0, 0.8, 0.05) == 0.0
    # equality at expiry is a win (1.0), not 0.5
    assert model._black_scholes_d2_probability(50000, 50000, 0.0, 0.8, 0.05) == 1.0
    # negative years is also deterministic
    assert model._black_scholes_d2_probability(50000, 49000, -1.0, 0.8, 0.05) == 1.0


def test_private_bs_helper_zero_or_negative_sigma_is_deterministic():
    assert model._black_scholes_d2_probability(50000, 49000, 0.25, 0.0, 0.05) == 1.0
    assert model._black_scholes_d2_probability(49000, 50000, 0.25, 0.0, 0.05) == 0.0
    assert model._black_scholes_d2_probability(50000, 49000, 0.25, -0.8, 0.05) == 1.0


def test_private_bs_helper_invalid_log_ratio_falls_back_to_half():
    # log(negative/strike) raises ValueError inside the helper -> 0.5
    assert model._black_scholes_d2_probability(-50000, 49000, 0.25, 0.8, 0.05) == 0.5


# --- GBM: non-finite saturation, negative vol, zero vol, expiry, spot==strike

def test_gbm_non_finite_inputs_saturate_to_the_collar():
    base = dict(spot_price=50000, strike=49000, minutes_left=15)
    cases = [
        ("nan vol", dict(base, volatility_annualized=float("nan"))),
        ("inf vol", dict(base, volatility_annualized=float("inf"))),
        ("nan minutes", dict(base, minutes_left=float("nan"))),
        ("inf minutes", dict(base, minutes_left=float("inf"))),
        ("nan spot", dict(base, spot_price=float("nan"))),
        ("nan strike", dict(base, strike=float("nan"))),
        ("nan bias", dict(base, index_bias_bps=float("nan"))),
        ("huge bias", dict(base, index_bias_bps=1e9)),
    ]
    # nan/inf volatility, minutes, spot, strike and bias all -> 0.999
    for label, kwargs in cases:
        assert model.gbm_probability_yes_wins(**kwargs) == 0.999, label


def test_gbm_negative_volatility_equals_positive_volatility():
    pos = model.gbm_probability_yes_wins(49000, 50000, 15, 0.8)
    neg = model.gbm_probability_yes_wins(49000, 50000, 15, -0.8)
    assert pos == pytest.approx(neg)
    # and both equal the explicit-vol call with the same magnitude
    assert neg == pytest.approx(
        model.gbm_probability_yes_wins(49000, 50000, 15, 0.8))


def test_gbm_zero_volatility_is_deterministic():
    assert model.gbm_probability_yes_wins(50000, 49000, 15, 0.0) == 1.0
    assert model.gbm_probability_yes_wins(49000, 50000, 15, 0.0) == 0.0
    # zero vol with zero minutes still deterministic, not 0.5
    assert model.gbm_probability_yes_wins(50000, 49000, 0, 0.0) == 1.0


def test_gbm_nonpositive_minutes_prices_against_the_biased_index():
    # minutes==0 uses the index spot (spot * (1 + bias/1e4)); a huge negative
    # bias flips the comparison even though the raw spot is above the strike
    assert model.gbm_probability_yes_wins(50000, 49000, 0) == 1.0
    assert model.gbm_probability_yes_wins(50000, 51000, 0) == 0.0
    # a POSITIVE huge bias flips the expiry comparison; a negative one keeps 0.0
    assert model.gbm_probability_yes_wins(
        50000, 51000, 0, index_bias_bps=1e9) == 1.0
    assert model.gbm_probability_yes_wins(
        50000, 51000, 0, index_bias_bps=-1e9) == 0.0
    # -0.0 is still <= 0, so it prices as expired
    assert model.gbm_probability_yes_wins(50000, 49000, -0.0) == 1.0


def test_gbm_nonpositive_spot_or_strike_is_half_but_nan_is_not():
    for spot, strike in ((0, 49000), (-1, 49000), (50000, 0),
                        (50000, -49000)):
        assert model.gbm_probability_yes_wins(spot, strike, 15) == 0.5
    # nan passes the <= 0 guard and saturates to the collar instead
    assert model.gbm_probability_yes_wins(float("nan"), 49000, 15) == 0.999


def test_gbm_huge_negative_bias_falls_back_to_half_via_log():
    # index_spot goes negative -> log(negative) -> ValueError -> helper 0.5
    assert model.gbm_probability_yes_wins(
        50000, 49000, 15, index_bias_bps=-1e9) == 0.5


def test_gbm_spot_equals_strike_is_not_exactly_half():
    got = model.gbm_probability_yes_wins(50000, 50000, 15)
    assert got == pytest.approx(0.4992807140802315)
    assert got != 0.5
    # equals the direct d2 helper at the same inputs
    T = 15 / (365.0 * 24.0 * 60.0)
    assert got == pytest.approx(
        model._black_scholes_d2_probability(50000, 50000, T, 0.8, 0.05))
    # the closed form matches too
    assert got == pytest.approx(_d2(50000, 50000, 15, 0.8))


# --- range: no 0.001 collar, wide/narrow bounds, nan bounds do not raise ----

def test_range_narrow_far_bucket_has_no_phantom_floor():
    tiny = model.gbm_probability_range_yes_wins(50000, 49000, 49000.0001, 15)
    far = model.gbm_probability_range_yes_wins(50000, 1000, 2000, 15)
    # a 0.0001-wide bucket just above the strike is a tiny positive, not 0.001
    assert 0.0 < tiny < 0.001
    # and a far bucket with no mass at all is exactly 0.0
    assert far == 0.0
    # contrast: the one-boundary path floors at 0.001 even for the same
    # strike whose thin one-sided band the range prices at ~4e-12
    assert model.gbm_probability_yes_wins(50000, 51000, 15) == 0.001
    assert model.gbm_probability_range_yes_wins(
        50000, 51000, 51000.0001, 15) == pytest.approx(3.95161681154832e-12)
    assert model.gbm_probability_range_yes_wins(
        50000, 51000, 51000.0001, 15) < 0.001


def test_range_wide_caps_at_one_and_straddle_is_between():
    wide = model.gbm_probability_range_yes_wins(50000, 1, 1e9, 15)
    straddle = model.gbm_probability_range_yes_wins(50000, 49000, 51000, 15)
    narrow = model.gbm_probability_range_yes_wins(50000, 1000, 2000, 15)
    assert wide == 1.0
    assert 0.0 < straddle < 1.0
    assert narrow == 0.0
    assert wide > straddle > narrow


def test_range_invalid_bounds_or_spot_raise_value_error():
    with pytest.raises(ValueError, match="positive"):
        model.gbm_probability_range_yes_wins(50000, -1, 52000, 15)
    with pytest.raises(ValueError, match="positive"):
        model.gbm_probability_range_yes_wins(50000, 1, 0, 15)
    with pytest.raises(ValueError, match="strictly below"):
        model.gbm_probability_range_yes_wins(50000, 50000, 50000, 15)
    with pytest.raises(ValueError, match="positive spot"):
        model.gbm_probability_range_yes_wins(0, 1, 52000, 15)


def test_range_nan_bounds_and_vol_do_not_raise_and_saturate():
    # nan comparisons are all False, so the guards pass and the arithmetic
    # saturates through max/min to 1.0 - no validation, no raise
    assert model.gbm_probability_range_yes_wins(
        50000, float("nan"), 52000, 15) == 1.0
    assert model.gbm_probability_range_yes_wins(
        50000, 48000, 52000, 15, float("nan")) == 1.0


# --- momentum: unclamped base when expired, cap off-by-one, negative cap ----

def test_momentum_nonpositive_minutes_returns_unclamped_base():
    # minutes<=0 returns mid/100 with NO clamp
    assert model.momentum_adjusted_probability(150, 0, 0) == 1.5
    assert model.momentum_adjusted_probability(150, -1, 0) == 1.5
    assert model.momentum_adjusted_probability(-50, 0, 0) == -0.5
    # contrast: once minutes remain the same mids are clamped
    assert model.momentum_adjusted_probability(150, 5, 0) == 0.999
    assert model.momentum_adjusted_probability(-50, 5, 0) == 0.001


def test_momentum_zero_mid_and_max_are_clamped():
    assert model.momentum_adjusted_probability(0, 5, 0) == 0.001
    assert model.momentum_adjusted_probability(100, 5, 0) == 0.999
    assert model.momentum_adjusted_probability(50, 60, 0) == 0.5


def test_momentum_cap_boundary_inclusive_and_zero_or_negative_cap():
    # exactly at the cap applies the full adjustment
    assert model.momentum_adjusted_probability(
        50, 10, 1, max_adjustment_cents=10) == pytest.approx(0.6)
    # zero cap disables the adjustment
    assert model.momentum_adjusted_probability(
        50, 5, 3, max_adjustment_cents=0) == 0.5
    # a NEGATIVE cap behaves as +|cap| (max(-cap, min(cap, adj)) -> +5c)
    assert model.momentum_adjusted_probability(
        50, 5, 3, max_adjustment_cents=-5) == pytest.approx(0.55)


# --- locked share: extremes, 50 fixed point, settled/inclusive 60 ------------

def test_locked_share_extremes_and_mid50_fixed_point():
    assert model.locked_share_probability(0, 30) == 0.001
    assert model.locked_share_probability(100, 30) == 0.999
    for seconds in (0, 30, 59):
        assert model.locked_share_probability(50, seconds) == 0.5


def test_locked_share_settled_boundary_and_negative_seconds():
    # 59 still adjusts, 60/61/negative are settled -> raw base
    assert model.locked_share_probability(80, 59) == pytest.approx(0.999)
    assert model.locked_share_probability(80, 60) == 0.8
    assert model.locked_share_probability(80, 61) == 0.8
    assert model.locked_share_probability(80, -1) == 0.8
    assert model.locked_share_probability(80, 0) == 0.8


# --- edge_cents arithmetic and fee delegation --------------------------------

def test_edge_cents_exact_formula_and_nan_propagation():
    assert model.edge_cents(0.5, 50, 0) == 0.0
    assert model.edge_cents(0.5, 40, 2.5) == pytest.approx(7.5)
    assert model.edge_cents(1.0, 0, 0) == pytest.approx(100.0)
    # plain arithmetic: nan propagates, no guard
    assert math.isnan(model.edge_cents(float("nan"), 50, 0))


def test_taker_fee_cents_at_delegates_to_fees_exactly():
    for contracts in (0, 1, 100):
        assert model.taker_fee_cents_at(50, contracts) == pytest.approx(
            fees.taker_fee_cents(contracts, 0.5))
    assert model.taker_fee_cents_at(50, 0) == 0
    assert model.taker_fee_cents_at(50, 100) == pytest.approx(176)
    # default contracts=1 matches the one-contract fee
    assert model.taker_fee_cents_at(50) == pytest.approx(
        fees.taker_fee_cents(1, 0.5))


# --- model_probability_from_market: validation bypass, mid 0, range, caps -----

def test_mpm_unknown_model_type_bypassed_when_mid_is_none():
    # the mid-None early return happens before the type check
    assert model.model_probability_from_market(
        _market(None), model_type="bogus") == 0.5
    # with a mid the same unknown type raises
    with pytest.raises(ValueError, match="unknown model_type"):
        model.model_probability_from_market(
            _market(80), model_type="bogus")


def test_mpm_mid_zero_is_not_the_none_default():
    assert model.model_probability_from_market(
        _market(0), model_type="raw_mid") == 0.0
    assert model.model_probability_from_market(
        _market(None), model_type="raw_mid") == 0.5


def test_mpm_range_missing_bounds_far_tail_and_expiry_inclusive():
    with pytest.raises(ValueError, match="range requires"):
        model.model_probability_from_market(
            _market(80), model_type="range", minutes_left=5)
    # far tail passes through 0.0 with no 0.001 collar
    assert model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=1, upper_strike=2, minutes_left=15) == 0.0
    # inclusive expiry: spot inside the bucket at minutes<=0 -> 1.0
    assert model.model_probability_from_market(
        _market(80), model_type="range", spot_price=50000,
        lower_strike=49000, upper_strike=51000, minutes_left=0) == 1.0
    # spot above the bucket at expiry -> 0.0
    assert model.model_probability_from_market(
        _market(80), model_type="range", spot_price=60000,
        lower_strike=49000, upper_strike=51000, minutes_left=0) == 0.0


def test_mpm_gbm_same_spot_strike_prefers_bid_then_ask():
    # yes_bid 70 wins over the mid 80 when spot==strike
    assert model.model_probability_from_market(
        _market(80, bid=70), model_type="gbm", spot_price=50000,
        strike=50000, minutes_left=15) == 0.70
    # a zero yes_bid falls through to yes_ask 75
    assert model.model_probability_from_market(
        _market(80, bid=0, ask=75), model_type="gbm", spot_price=50000,
        strike=50000, minutes_left=15) == 0.75
    # neither quote -> plain GBM (not 0.5 exactly)
    assert model.model_probability_from_market(
        _market(80, bid=None, ask=None), model_type="gbm",
        spot_price=50000, strike=50000, minutes_left=15) == pytest.approx(
            0.4992807140802315)


def test_mpm_gbm_expiry_ignores_mid_and_returns_one_or_zero():
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=50000, strike=49000,
        minutes_left=0) == 1.0
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=49000, strike=51000,
        minutes_left=0) == 0.0


def test_mpm_gbm_cap_off_by_one_at_3_and_5_percent():
    # rel_dist 0.02998 -> 1-3% cap [0.20, 0.80]
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=51499, strike=50000,
        minutes_left=15) == pytest.approx(0.8)
    # rel_dist exactly 0.03 -> the 5% cap [0.10, 0.90] (off-by-one: < not <=)
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=51500, strike=50000,
        minutes_left=15) == pytest.approx(0.9)
    # rel_dist 0.04998 -> still the 5% cap
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=52499, strike=50000,
        minutes_left=15) == pytest.approx(0.9)
    # rel_dist exactly 0.05 -> no cap, raw collar 0.999
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=52500, strike=50000,
        minutes_left=15) == pytest.approx(0.999)


# --- flag OFF: momentum/locked_share seconds==0 skip, >0 amplify --------------

def test_mpm_flag_off_sec0_momentum_and_locked_share_skip_vs_sec30_amplify():
    # flag off, no ws, seconds==0 -> falls through to the ws-required path ->
    # None (skip the market) even though the type is valid
    assert model.model_probability_from_market(
        _market(80), model_type="momentum", minutes_left=15,
        seconds_into_final_minute=0, ws=None) is None
    assert model.model_probability_from_market(
        _market(80), model_type="locked_share", minutes_left=15,
        seconds_into_final_minute=0, ws=None) is None
    # seconds>0 -> locked-share amplification (identical for both types here)
    expected = model.locked_share_probability(80, 30)
    assert model.model_probability_from_market(
        _market(80), model_type="momentum", minutes_left=15,
        seconds_into_final_minute=30, ws=None) == pytest.approx(expected)
    assert model.model_probability_from_market(
        _market(80), model_type="locked_share", minutes_left=15,
        seconds_into_final_minute=30, ws=None) == pytest.approx(expected)


# --- flag ON: ws None/empty/raising -> None; ws OK -> pricer delegation ------

def test_mpm_flag_on_ws_paths_and_pricer_delegation(monkeypatch):
    monkeypatch.setattr(config, "FINAL_MINUTE_PRICER_ENABLED", True,
                        raising=False)

    class WSEmpty:
        def get_cfb_averages(self, index_id):
            return []

    class WSRaise:
        def get_cfb_averages(self, index_id):
            raise RuntimeError("boom")

    class WSOK:
        def get_cfb_averages(self, index_id):
            return [{"a": 1}]

    # ws None / empty / raising -> skip (None)
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=50000, strike=49000,
        minutes_left=15, ws=None) is None
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=50000, strike=49000,
        minutes_left=15, ws=WSEmpty()) is None
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=50000, strike=49000,
        minutes_left=15, ws=WSRaise()) is None

    calls = []

    def fake_pricer(ws, index_id, strike, sigma):
        calls.append((index_id, strike, sigma))
        return 0.42

    monkeypatch.setattr(model.pricer, "final_minute_yes_probability_from_cfb",
                        fake_pricer)
    assert model.model_probability_from_market(
        _market(80), model_type="gbm", spot_price=50000, strike=49000,
        minutes_left=15, ws=WSOK()) == pytest.approx(0.42)
    # BRTI, the strike, and the fixed robust sigma 1.4826*5e-5
    assert calls == [("BRTI", 49000, pytest.approx(1.4826 * 5e-5))]

    # other types with a ws are skipped entirely
    assert model.model_probability_from_market(
        _market(80), model_type="raw_mid", minutes_left=15,
        ws=WSOK()) is None
    assert model.model_probability_from_market(
        _market(80), model_type="momentum", minutes_left=15,
        ws=WSOK()) is None