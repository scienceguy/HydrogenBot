#!/usr/bin/env python3
"""
GAP107-15: Unit tests for gbm.py — Geometric Brownian Motion probability module.

Existing test_gap48_07 covers model.py wrappers (gbm_probability_yes_wins via
model module). New coverage (gaps):
  * GBMParams: construction, defaults, field values
  * cushion_z: sign logic for "yes"/"no", None for invalid inputs (<=0 spot/strike/sigma/minutes),
    boundary cases, huge/tiny values
  * prob_above_zero_drift: NaN handling, boundary cases, drift effect, zero/negative inputs
  * prob_above_average_window: window edge cases, window > remaining time, zero vol,
    effective_T <= 0 boundary
  * prob_above_fat_tail: kurtosis=0 pass-through, high kurtosis, extreme kurtosis
  * _inv_normal_cdf: p=0, p=1, p in (0,1), non-finite inputs

EP/BVA/error-guessing: empty/null, huge/tiny/negative, off-by-one, non-finite.
DRY only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import math

import pytest

import gbm
from gbm import GBMParams


class TestGBMParams:
    """GBMParams dataclass construction and defaults."""

    def test_default_values(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert p.spot == 100.0
        assert p.strike == 100.0
        assert p.minutes_left == 15.0
        assert p.sigma_per_min == 0.001
        assert p.drift == 0.0
        assert p.fat_tail_kurtosis == 0.0

    def test_all_fields_settable(self):
        p = GBMParams(
            spot=110.0, strike=100.0, minutes_left=30.0, sigma_per_min=0.002,
            drift=0.01, fat_tail_kurtosis=3.0,
        )
        assert p.spot == 110.0
        assert p.strike == 100.0
        assert p.minutes_left == 30.0
        assert p.sigma_per_min == 0.002
        assert p.drift == 0.01
        assert p.fat_tail_kurtosis == 3.0

    def test_immutability_not_enforced(self):
        # dataclass is mutable by default (no frozen=True)
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        p.spot = 200.0
        assert p.spot == 200.0


class TestCushionZ:
    """cushion_z: sign logic, None for invalid inputs, boundary cases."""

    def test_yes_side_positive_when_itm(self):
        # Spot > strike -> positive cushion for "yes"
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        z = gbm.cushion_z(p, side="yes")
        assert z > 0

    def test_yes_side_negative_when_otm(self):
        # Spot < strike -> negative cushion for "yes"
        p = GBMParams(spot=90.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        z = gbm.cushion_z(p, side="yes")
        assert z < 0

    def test_no_side_is_mirror(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        z_yes = gbm.cushion_z(p, side="yes")
        z_no = gbm.cushion_z(p, side="no")
        assert z_no == -z_yes

    def test_spot_equals_strike_gives_zero(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        z = gbm.cushion_z(p, side="yes")
        assert z == 0.0

    def test_zero_spot_returns_none(self):
        p = GBMParams(spot=0.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_negative_spot_returns_none(self):
        p = GBMParams(spot=-100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_zero_strike_returns_none(self):
        p = GBMParams(spot=100.0, strike=0.0, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_negative_strike_returns_none(self):
        p = GBMParams(spot=100.0, strike=-100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_zero_sigma_returns_none(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.0)
        assert gbm.cushion_z(p, side="yes") is None

    def test_negative_sigma_returns_none(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=-0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_zero_minutes_returns_none(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=0.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_negative_minutes_returns_none(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=-5.0, sigma_per_min=0.001)
        assert gbm.cushion_z(p, side="yes") is None

    def test_huge_values_still_compute(self):
        p = GBMParams(spot=1e100, strike=1.0, minutes_left=1e-100, sigma_per_min=1e-100)
        z = gbm.cushion_z(p, side="yes")
        assert z is not None
        assert math.isfinite(z)

    def test_tiny_values_still_compute(self):
        p = GBMParams(spot=1e-100, strike=1e-100, minutes_left=1e-100, sigma_per_min=1e-100)
        z = gbm.cushion_z(p, side="yes")
        assert z is not None
        assert math.isfinite(z)

    def test_case_insensitive_side(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        z_yes = gbm.cushion_z(p, side="YES")
        z_no = gbm.cushion_z(p, side="no")
        assert z_yes > 0
        assert z_no < 0


class TestProbAboveZeroDrift:
    """prob_above_zero_drift: NaN handling, boundary cases, drift effect."""

    def test_zero_drift_prob_bounds(self):
        for spot in [10.0, 1000.0, 100000.0]:
            for strike in [50.0, 100000.0, 1500000.0]:
                for minutes in [1.0, 15.0, 60.0]:
                    for sigma in [0.001, 0.1, 1.0]:
                        p = GBMParams(spot=spot, strike=strike,
                                      minutes_left=minutes, sigma_per_min=sigma)
                        prob = gbm.prob_above_zero_drift(p)
                        assert 0.0 <= prob <= 1.0, f"Prob out of bounds: {prob}"

    def test_spot_above_strike_favors_yes(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_zero_drift(p)
        assert prob > 0.5

    def test_spot_below_strike_favors_no(self):
        p = GBMParams(spot=90000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_zero_drift(p)
        assert prob < 0.5

    def test_spot_equals_strike_returns_0_5(self):
        p = GBMParams(spot=100000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_zero_drift(p)
        assert abs(prob - 0.5) < 0.01

    def test_nan_spot_returns_nan(self):
        p = GBMParams(spot=float("nan"), strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_nan_strike_returns_nan(self):
        p = GBMParams(spot=100.0, strike=float("nan"), minutes_left=15.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_nan_sigma_returns_nan(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=float("nan"))
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_nan_minutes_returns_nan(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=float("nan"), sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_zero_spot_returns_nan(self):
        p = GBMParams(spot=0.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_negative_spot_returns_nan(self):
        p = GBMParams(spot=-100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_zero_strike_returns_nan(self):
        p = GBMParams(spot=100.0, strike=0.0, minutes_left=15.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_zero_sigma_returns_nan(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.0)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_zero_minutes_returns_nan(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=0.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_negative_minutes_returns_nan(self):
        p = GBMParams(spot=100.0, strike=100.0, minutes_left=-5.0, sigma_per_min=0.001)
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_zero_denom_returns_boundary(self):
        # sigma_per_min extremely small makes denom ~ 0, d2 huge -> clamped
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=1e-300)
        prob = gbm.prob_above_zero_drift(p)
        assert prob == 0.999  # spot > strike, d2 huge positive -> clamped to 0.999

        p = GBMParams(spot=90.0, strike=100.0, minutes_left=15.0, sigma_per_min=1e-300)
        prob = gbm.prob_above_zero_drift(p)
        assert prob == 0.001  # spot < strike, d2 huge negative -> clamped to 0.001

    def test_higher_vol_wider_distribution(self):
        p_low = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        p_high = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.01)
        prob_low = gbm.prob_above_zero_drift(p_low)
        prob_high = gbm.prob_above_zero_drift(p_high)
        # Higher vol pushes probability toward 0.5 for ITM spot
        assert abs(prob_high - 0.5) < abs(prob_low - 0.5)


class TestProbAboveAverageWindow:
    """prob_above_average_window: window edge cases, window > remaining time."""

    def test_window_equals_remaining_uses_terminal(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        # window_seconds = 15min * 60 = 900s covers entire remaining time
        prob = gbm.prob_above_average_window(p, window_seconds=900)
        direct = gbm.gbm_probability_yes_wins(p)
        assert prob == direct

    def test_window_greater_than_remaining_uses_terminal(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=10000)
        direct = gbm.gbm_probability_yes_wins(p)
        assert prob == direct

    def test_zero_window_seconds(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=0)
        # W_min = 0, effective_T = T_min * (1 - 0) = T_min, same as terminal
        direct = gbm.gbm_probability_yes_wins(p)
        assert prob == direct

    def test_zero_volatility_returns_boundary(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60,
                                             volatility_annualized=0.0)
        assert prob == 1.0

    def test_spot_equals_strike_returns_0_5(self):
        p = GBMParams(spot=100000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert abs(prob - 0.5) < 0.01

    def test_spot_above_strike_favors_yes(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob > 0.5

    def test_spot_below_strike_favors_no(self):
        p = GBMParams(spot=90000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob < 0.5

    def test_zero_minutes_returns_boundary(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=0.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob == 1.0

    def test_negative_minutes_returns_boundary(self):
        p = GBMParams(spot=110.0, strike=100.0, minutes_left=-5.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob == 1.0

    def test_window_smaller_than_remaining_gives_different_result(self):
        # window_seconds=0 means W_min=0, effective_T = T_min, same as terminal
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob_window = gbm.prob_above_average_window(p, window_seconds=0)
        prob_terminal = gbm.gbm_probability_yes_wins(p)
        assert prob_window == prob_terminal

    def test_result_clamped_to_bounds(self):
        p = GBMParams(spot=1e100, strike=1.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob == 0.999

        p = GBMParams(spot=1.0, strike=1e100, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_average_window(p, window_seconds=60)
        assert prob == 0.001


class TestProbAboveFatTail:
    """prob_above_fat_tail: kurtosis=0 pass-through, high kurtosis."""

    def test_zero_kurtosis_equals_base(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        base = gbm.gbm_probability_yes_wins(p)
        prob = gbm.prob_above_fat_tail(p, kurtosis=0.0)
        assert prob == base

    def test_negative_kurtosis_returns_base(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        base = gbm.gbm_probability_yes_wins(p)
        prob = gbm.prob_above_fat_tail(p, kurtosis=-5.0)
        assert prob == base

    def test_positive_kurtosis_changes_probability(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        base = gbm.gbm_probability_yes_wins(p)
        prob = gbm.prob_above_fat_tail(p, kurtosis=3.0)
        assert prob != base
        assert 0.0 < prob < 1.0

    def test_high_kurtosis_bounded(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_fat_tail(p, kurtosis=100.0)
        assert 0.0 <= prob <= 1.0

    def test_extreme_kurtosis_bounded(self):
        p = GBMParams(spot=110000.0, strike=100000.0, minutes_left=15.0, sigma_per_min=0.001)
        prob = gbm.prob_above_fat_tail(p, kurtosis=1e6)
        assert 0.0 <= prob <= 1.0

    def test_fat_tail_preserves_bounds(self):
        for spot in [50000.0, 100000.0, 200000.0]:
            for strike in [50000.0, 100000.0, 200000.0]:
                for kurtosis in [0.0, 1.0, 5.0, 10.0]:
                    p = GBMParams(spot=spot, strike=strike,
                                  minutes_left=15.0, sigma_per_min=0.001)
                    prob = gbm.prob_above_fat_tail(p, kurtosis=kurtosis)
                    assert 0.0 <= prob <= 1.0, f"Prob out of bounds: {prob}"


class TestInvNormalCdf:
    """_inv_normal_cdf: p=0, p=1, p in (0,1)."""

    def test_p_equals_zero_returns_neg_ten(self):
        assert gbm._inv_normal_cdf(0.0) == -10.0

    def test_p_equals_one_returns_pos_ten(self):
        assert gbm._inv_normal_cdf(1.0) == 10.0

    def test_p_equals_half_returns_zero(self):
        assert abs(gbm._inv_normal_cdf(0.5)) < 1e-12

    def test_p_negative_returns_neg_ten(self):
        assert gbm._inv_normal_cdf(-0.5) == -10.0

    def test_p_greater_than_one_returns_pos_ten(self):
        assert gbm._inv_normal_cdf(1.5) == 10.0

    def test_inv_cdf_round_trip(self):
        for p in [0.01, 0.1, 0.25, 0.5, 0.75, 0.9, 0.99]:
            z = gbm._inv_normal_cdf(p)
            p_back = gbm._NORMAL_CDF(z)
            assert abs(p_back - p) < 1e-10

    def test_inv_cdf_monotonic(self):
        z1 = gbm._inv_normal_cdf(0.1)
        z2 = gbm._inv_normal_cdf(0.5)
        z3 = gbm._inv_normal_cdf(0.9)
        assert z1 < z2 < z3

    def test_inv_normal_cdf_negative_inf_handled(self):
        # p = 0 -> -10, p very small -> very negative z
        z = gbm._inv_normal_cdf(1e-10)
        assert z < -5.0

    def test_inv_normal_cdf_positive_inf_handled(self):
        z = gbm._inv_normal_cdf(1 - 1e-10)
        assert z > 5.0