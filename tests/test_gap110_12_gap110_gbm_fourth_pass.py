#!/usr/bin/env python3
"""
GAP110-12: DRY-only fourth-pass edge audit of gbm.py.

Existing test_gap107_15_gap107_gbm_audit.py covers:
  * GBMParams: construction, defaults, mutability
  * cushion_z: sign logic, None for invalid inputs, boundary/huge/tiny, case-insensitive side
  * prob_above_zero_drift: bounds, favoring, NaN handling, zero/negative inputs, zero denom, higher vol
  * prob_above_average_window: window edge cases, window > remaining, zero window, zero vol, clamped bounds
  * prob_above_fat_tail: kurtosis=0/negative/positive/high/extreme, bounds preservation
  * _inv_normal_cdf: p=0/1/0.5/negative/>1, round-trip, monotonic, extremes

New coverage (gaps):
  * gbm_probability_yes_wins: NaN spot/strike/minutes_left, negative minutes_left,
    zero spot/strike -> 0.5, spot==strike with minutes_left<=0 -> 1.0, minutes_left==0
    boundary, huge values (overflow guarded -> 0.5), volatility_annualized=0/negative
    boundary, sigma=0 boundary, risk_free_rate extremes, output clamped to [0.001,0.999]
  * drift field present but unused by all functions (does not affect results)

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import math

import pytest

import gbm
from gbm import GBMParams


def _params(spot=100000.0, strike=100000.0, minutes_left=15.0,
            sigma_per_min=0.001, drift=0.0, fat_tail_kurtosis=0.0):
    return GBMParams(
        spot=spot, strike=strike, minutes_left=minutes_left,
        sigma_per_min=sigma_per_min, drift=drift,
        fat_tail_kurtosis=fat_tail_kurtosis,
    )


class TestGbmProbabilityYesWinsEdgeCases:
    def test_nan_spot_returns_finite_not_nan(self):
        # gbm_probability_yes_wins does NOT guard NaN (unlike
        # prob_above_zero_drift); result is a finite clamped value.
        p = _params(spot=float("nan"))
        result = gbm.gbm_probability_yes_wins(p)
        assert math.isfinite(result)
        assert 0.001 <= result <= 0.999

    def test_nan_strike_returns_finite_not_nan(self):
        p = _params(strike=float("nan"))
        result = gbm.gbm_probability_yes_wins(p)
        assert math.isfinite(result)
        assert 0.001 <= result <= 0.999

    def test_nan_minutes_left_returns_finite_not_nan(self):
        p = _params(minutes_left=float("nan"))
        result = gbm.gbm_probability_yes_wins(p)
        assert math.isfinite(result)
        assert 0.001 <= result <= 0.999

    def test_negative_minutes_left_boundary(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=-5.0)
        assert gbm.gbm_probability_yes_wins(p) == 1.0
        p = _params(spot=90.0, strike=100.0, minutes_left=-5.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.0

    def test_zero_minutes_left_boundary(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=0.0)
        assert gbm.gbm_probability_yes_wins(p) == 1.0
        p = _params(spot=90.0, strike=100.0, minutes_left=0.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.0

    def test_zero_spot_returns_0_5(self):
        p = _params(spot=0.0, strike=100.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.5

    def test_negative_spot_returns_0_5(self):
        p = _params(spot=-100.0, strike=100.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.5

    def test_zero_strike_returns_0_5(self):
        p = _params(spot=100.0, strike=0.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.5

    def test_spot_equals_strike_minutes_le_zero_returns_one(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=0.0)
        assert gbm.gbm_probability_yes_wins(p) == 1.0
        p = _params(spot=100.0, strike=100.0, minutes_left=-1.0)
        assert gbm.gbm_probability_yes_wins(p) == 1.0

    def test_spot_above_strike_minutes_le_zero_returns_one(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=-5.0)
        assert gbm.gbm_probability_yes_wins(p) == 1.0

    def test_spot_below_strike_minutes_le_zero_returns_zero(self):
        p = _params(spot=90.0, strike=100.0, minutes_left=-5.0)
        assert gbm.gbm_probability_yes_wins(p) == 0.0

    def test_huge_values_overflow_guarded(self):
        # math.log(huge/tiny) can overflow; caught -> 0.5
        p = _params(spot=1e300, strike=1e-300, minutes_left=15.0)
        result = gbm.gbm_probability_yes_wins(p)
        assert math.isfinite(result) or math.isnan(result)
        assert result == 0.5 or 0.001 <= result <= 0.999

    def test_volatility_zero_boundary(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p, volatility_annualized=0.0) == 1.0
        p = _params(spot=90.0, strike=100.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p, volatility_annualized=0.0) == 0.0

    def test_volatility_negative_boundary(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=15.0)
        assert gbm.gbm_probability_yes_wins(p, volatility_annualized=-0.5) == 1.0

    def test_risk_free_rate_extremes(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=15.0)
        r = gbm.gbm_probability_yes_wins(p, risk_free_rate=1e6)
        assert 0.001 <= r <= 0.999
        r = gbm.gbm_probability_yes_wins(p, risk_free_rate=-1e6)
        assert 0.001 <= r <= 0.999

    def test_output_clamped_to_bounds(self):
        p = _params(spot=1e100, strike=1.0, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.gbm_probability_yes_wins(p) == 0.999
        p = _params(spot=1.0, strike=1e100, minutes_left=15.0, sigma_per_min=0.001)
        assert gbm.gbm_probability_yes_wins(p) == 0.001

    def test_spot_equals_strike_positive_minutes_not_necessarily_half(self):
        # With drift/risk_free, spot==strike does not give exactly 0.5
        p = _params(spot=100.0, strike=100.0, minutes_left=15.0)
        result = gbm.gbm_probability_yes_wins(p)
        assert 0.001 <= result <= 0.999

    def test_default_volatility_and_risk_free_used(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=15.0)
        result = gbm.gbm_probability_yes_wins(p)
        assert 0.001 <= result <= 0.999


class TestDriftFieldUnused:
    """The GBMParams.drift field is present but unused by all functions."""

    def test_drift_does_not_affect_cushion_z(self):
        p1 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=0.0)
        p2 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=999.0)
        assert gbm.cushion_z(p1) == gbm.cushion_z(p2)

    def test_drift_does_not_affect_prob_above_zero_drift(self):
        p1 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=0.0)
        p2 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=999.0)
        assert gbm.prob_above_zero_drift(p1) == gbm.prob_above_zero_drift(p2)

    def test_drift_does_not_affect_gbm_probability_yes_wins(self):
        p1 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=0.0)
        p2 = _params(spot=110.0, strike=100.0, minutes_left=15.0, drift=999.0)
        assert gbm.gbm_probability_yes_wins(p1) == gbm.gbm_probability_yes_wins(p2)
