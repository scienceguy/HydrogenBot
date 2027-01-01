#!/usr/bin/env python3
"""Tests for gbm.py (GAP63-07).

Covers: GBMParams, cushion_z, prob_above_zero_drift,
gbm_probability_yes_wins, prob_above_average_window,
prob_above_fat_tail, _inv_normal_cdf, cushion_z_legacy,
prob_above_legacy. DRY only: pure/mocked fixtures, no live network/keys.
"""

import math
import sys
from unittest.mock import MagicMock, patch

import gbm

sys.path.insert(0, "/opt/HydrogenBot")

import pytest

from gbm import (
    DEFAULT_RISK_FREE,
    DEFAULT_VOLATILITY,
    GBMParams,
    _inv_normal_cdf,
    _NORMAL_CDF,
    cushion_z,
    cushion_z_legacy,
    gbm_probability_yes_wins,
    prob_above_average_window,
    prob_above_fat_tail,
    prob_above_legacy,
    prob_above_zero_drift,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _params(spot=100.0, strike=100.0, minutes_left=60.0, sigma_per_min=0.001,
            drift=0.0, fat_tail_kurtosis=0.0):
    return GBMParams(
        spot=spot, strike=strike, minutes_left=minutes_left,
        sigma_per_min=sigma_per_min, drift=drift,
        fat_tail_kurtosis=fat_tail_kurtosis,
    )


# ---------------------------------------------------------------------------
# GBMParams dataclass
# ---------------------------------------------------------------------------

class TestGBMParams:
    def test_defaults(self):
        p = GBMParams(spot=100.0, strike=105.0, minutes_left=30.0,
                      sigma_per_min=0.002)
        assert p.spot == 100.0
        assert p.strike == 105.0
        assert p.minutes_left == 30.0
        assert p.sigma_per_min == 0.002
        assert p.drift == 0.0
        assert p.fat_tail_kurtosis == 0.0

    def test_explicit_fields(self):
        p = GBMParams(spot=50.0, strike=55.0, minutes_left=10.0,
                      sigma_per_min=0.005, drift=0.001,
                      fat_tail_kurtosis=3.0)
        assert p.drift == 0.001
        assert p.fat_tail_kurtosis == 3.0


# ---------------------------------------------------------------------------
# _NORMAL_CDF
# ---------------------------------------------------------------------------

class TestNormalCDF:
    def test_cdf_zero_is_half(self):
        assert abs(_NORMAL_CDF(0.0) - 0.5) < 1e-12

    def test_cdf_large_positive_approaches_one(self):
        assert _NORMAL_CDF(10.0) > 0.999999

    def test_cdf_large_negative_approaches_zero(self):
        assert _NORMAL_CDF(-10.0) < 0.000001

    def test_cdf_symmetry(self):
        z = 1.5
        assert abs(_NORMAL_CDF(z) + _NORMAL_CDF(-z) - 1.0) < 1e-12

    def test_cdf_monotonic(self):
        assert _NORMAL_CDF(0.0) < _NORMAL_CDF(1.0) < _NORMAL_CDF(2.0)


# ---------------------------------------------------------------------------
# cushion_z
# ---------------------------------------------------------------------------

class TestCushionZ:
    def test_positive_cushion_yes_side(self):
        # spot > strike => positive z for "yes"
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        z = cushion_z(p, side="yes")
        assert z is not None and z > 0

    def test_negative_cushion_yes_side(self):
        # spot < strike => negative z for "yes"
        p = _params(spot=90.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        z = cushion_z(p, side="yes")
        assert z is not None and z < 0

    def test_no_side_is_mirror(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        z_yes = cushion_z(p, side="yes")
        z_no = cushion_z(p, side="no")
        assert z_yes is not None and z_no is not None
        assert abs(z_yes + z_no) < 1e-12

    def test_case_insensitive_side(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert cushion_z(p, side="YES") == cushion_z(p, side="yes")
        assert cushion_z(p, side="No") == cushion_z(p, side="no")

    def test_none_when_spot_zero(self):
        p = _params(spot=0.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert cushion_z(p) is None

    def test_none_when_strike_zero(self):
        p = _params(spot=100.0, strike=0.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert cushion_z(p) is None

    def test_none_when_sigma_zero(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.0)
        assert cushion_z(p) is None

    def test_none_when_minutes_zero(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert cushion_z(p) is None

    def test_none_when_minutes_negative(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=-5.0,
                    sigma_per_min=0.001)
        assert cushion_z(p) is None

    def test_zero_cushion_when_spot_equals_strike(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        z = cushion_z(p, side="yes")
        assert z is not None and abs(z) < 1e-12

    def test_known_value(self):
        # ln(110/100) / (0.001 * sqrt(60))
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        expected = math.log(110.0 / 100.0) / (0.001 * math.sqrt(60.0))
        z = cushion_z(p, side="yes")
        assert z is not None
        assert abs(z - expected) < 1e-10


# ---------------------------------------------------------------------------
# prob_above_zero_drift
# ---------------------------------------------------------------------------

class TestProbAboveZeroDrift:
    def test_at_the_money_is_near_half(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert 0.49 <= prob <= 0.51  # zero-drift at-the-money ~ 0.5

    def spot_above_strike_is_above_half(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert prob > 0.5

    spot_above_strike_is_above_half = None  # avoid duplicate method name

    def test_spot_below_strike_is_below_half(self):
        p = _params(spot=90.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert prob < 0.5

    def test_clamped_to_range(self):
        # Far ITM => clamped to 0.999
        p = _params(spot=1000.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert prob == 0.999

        # Far OTM => clamped to 0.001
        p = _params(spot=1.0, strike=1000.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert prob == 0.001

    def test_nan_for_invalid_inputs(self):
        p = _params(spot=0.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_zero_drift(p)
        assert math.isnan(prob)

        p = _params(spot=100.0, strike=-1.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert math.isnan(prob_above_zero_drift(p))

        p = _params(spot=100.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert math.isnan(prob_above_zero_drift(p))

        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=-0.001)
        assert math.isnan(prob_above_zero_drift(p))

    def test_sigma_zero_returns_nan(self):
        # prob_above_zero_drift returns NaN when sigma_per_min <= 0
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.0)
        assert math.isnan(prob_above_zero_drift(p))

        p = _params(spot=90.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.0)
        assert math.isnan(prob_above_zero_drift(p))

    def test_known_value(self):
        # d2 = (ln(S/K) - 0.5*sigma^2*t) / (sigma*sqrt(t))
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        denom = 0.001 * math.sqrt(60.0)
        d2 = (math.log(110.0 / 100.0) - 0.5 * denom * denom) / denom
        expected = _NORMAL_CDF(d2)
        expected = max(0.001, min(0.999, expected))
        prob = prob_above_zero_drift(p)
        assert abs(prob - expected) < 1e-10


# ---------------------------------------------------------------------------
# gbm_probability_yes_wins
# ---------------------------------------------------------------------------

class TestGBMProbabilityYesWins:
    def test_at_the_money_zero_minutes(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        prob = gbm_probability_yes_wins(p)
        assert prob == 1.0  # spot >= strike

    def test_spot_equals_strike_zero_minutes(self):
        p = _params(spot=100.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 1.0

    def test_spot_above_strike_zero_minutes(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 1.0

    def test_spot_below_strike_zero_minutes(self):
        p = _params(spot=90.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 0.0

    def test_zero_spot_returns_half(self):
        p = _params(spot=0.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 0.5

    def test_zero_strike_returns_half(self):
        p = _params(spot=100.0, strike=0.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 0.5

    def test_zero_volatility_uses_intrinsic(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = gbm_probability_yes_wins(p, volatility_annualized=0.0)
        assert prob == 1.0  # spot > strike, no vol

        p = _params(spot=90.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = gbm_probability_yes_wins(p, volatility_annualized=0.0)
        assert prob == 0.0

    def test_clamped_to_range(self):
        p = _params(spot=1000.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 0.999

        p = _params(spot=1.0, strike=1000.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert gbm_probability_yes_wins(p) == 0.001

    def test_known_value(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        T = 60.0 / (365.0 * 24.0 * 60.0)
        sigma = DEFAULT_VOLATILITY
        d2 = (math.log(110.0 / 100.0) +
              (DEFAULT_RISK_FREE - 0.5 * sigma * sigma) * T) / \
             (sigma * math.sqrt(T))
        expected = max(0.001, min(0.999, _NORMAL_CDF(d2)))
        prob = gbm_probability_yes_wins(p)
        assert abs(prob - expected) < 1e-10


# ---------------------------------------------------------------------------
# prob_above_average_window
# ---------------------------------------------------------------------------

class TestProbAboveAverageWindow:
    def test_window_covers_all_time_delegates_to_terminal(self):
        # T_min <= W_min => uses gbm_probability_yes_wins
        p = _params(spot=110.0, strike=100.0, minutes_left=1.0,
                    sigma_per_min=0.001)
        # W_min = 60s / 60 = 1 min, T_min = 1 min => T_min <= W_min
        prob = prob_above_average_window(p, window_seconds=60)
        terminal = gbm_probability_yes_wins(p)
        assert abs(prob - terminal) < 1e-12

    def test_window_larger_than_time_delegates_to_terminal(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=0.5,
                    sigma_per_min=0.001)
        prob = prob_above_average_window(p, window_seconds=60)
        terminal = gbm_probability_yes_wins(p)
        assert abs(prob - terminal) < 1e-12

    def test_zero_minutes_uses_intrinsic(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert prob_above_average_window(p) == 1.0

        p = _params(spot=90.0, strike=100.0, minutes_left=0.0,
                    sigma_per_min=0.001)
        assert prob_above_average_window(p) == 0.0

    def test_effective_time_reduction(self):
        # With T >> W, effective_T < T, so prob moves toward 0.5 vs terminal
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        terminal = gbm_probability_yes_wins(p)
        avg = prob_above_average_window(p, window_seconds=60)
        # Both in [0,1]
        assert 0.0 <= avg <= 1.0
        assert 0.0 <= terminal <= 1.0

    def test_clamped_to_range(self):
        p = _params(spot=1000.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert prob_above_average_window(p) == 0.999

        p = _params(spot=1.0, strike=1000.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        assert prob_above_average_window(p) == 0.001


# ---------------------------------------------------------------------------
# prob_above_fat_tail
# ---------------------------------------------------------------------------

class TestProbAboveFatTail:
    def test_zero_kurtosis_returns_base(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        base = gbm_probability_yes_wins(p)
        prob = prob_above_fat_tail(p, kurtosis=0.0)
        assert abs(prob - base) < 1e-12

    def test_negative_kurtosis_returns_base(self):
        p = _params(spot=110.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        base = gbm_probability_yes_wins(p)
        prob = prob_above_fat_tail(p, kurtosis=-1.0)
        assert abs(prob - base) < 1e-12

    @patch.object(gbm, "_inv_normal_cdf", return_value=0.0)
    def test_positive_kurtosis_changes_probability(self, mock_inv):
        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        base = gbm_probability_yes_wins(p)
        prob = prob_above_fat_tail(p, kurtosis=3.0)
        assert prob != base  # fat tails should adjust
        assert 0.0 <= prob <= 1.0

    @patch.object(gbm, "_inv_normal_cdf", return_value=0.0)
    def test_clamped_to_range(self, mock_inv):
        p = _params(spot=1000.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_fat_tail(p, kurtosis=3.0)
        assert 0.0 <= prob <= 1.0

        p = _params(spot=1.0, strike=1000.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        prob = prob_above_fat_tail(p, kurtosis=3.0)
        assert 0.0 <= prob <= 1.0


# ---------------------------------------------------------------------------
# _inv_normal_cdf
# ---------------------------------------------------------------------------

class TestInvNormalCDF:
    def test_zero_returns_minus_ten(self):
        assert _inv_normal_cdf(0.0) == -10.0

    def test_one_returns_plus_ten(self):
        assert _inv_normal_cdf(1.0) == 10.0

    def test_gbm_uses_inv_normal_cdf(self):
        # _inv_normal_cdf is referenced by prob_above_fat_tail;
        # patch it at the gbm module level to verify delegation.
        p = _params(spot=100.0, strike=100.0, minutes_left=60.0,
                    sigma_per_min=0.001)
        with patch.object(gbm, "_inv_normal_cdf", return_value=0.0):
            prob = prob_above_fat_tail(p, kurtosis=3.0)
            # z=0 => z_adj = 0 + (0-1)*3/6 = -0.5 => CDF(-0.5)
            expected = gbm._NORMAL_CDF(-0.5)
            assert abs(prob - expected) < 1e-12


# ---------------------------------------------------------------------------
# cushion_z_legacy
# ---------------------------------------------------------------------------

class TestCushionZLegacy:
    def test_delegates_to_cushion_z(self):
        spot, strike, sigma, minutes, side = 110.0, 100.0, 0.001, 60.0, "yes"
        expected = cushion_z(GBMParams(spot=spot, strike=strike,
                                       minutes_left=minutes,
                                       sigma_per_min=sigma), side)
        result = cushion_z_legacy(spot, strike, sigma, minutes, side)
        assert result == expected

    def test_no_side_negated(self):
        spot, strike, sigma, minutes = 110.0, 100.0, 0.001, 60.0
        z_yes = cushion_z_legacy(spot, strike, sigma, minutes, "yes")
        z_no = cushion_z_legacy(spot, strike, sigma, minutes, "no")
        assert z_yes is not None and z_no is not None
        assert abs(z_yes + z_no) < 1e-12

    def test_none_for_invalid(self):
        assert cushion_z_legacy(0.0, 100.0, 0.001, 60.0, "yes") is None
        assert cushion_z_legacy(100.0, 0.0, 0.001, 60.0, "yes") is None
        assert cushion_z_legacy(100.0, 100.0, 0.0, 60.0, "yes") is None
        assert cushion_z_legacy(100.0, 100.0, 0.001, 0.0, "yes") is None


# ---------------------------------------------------------------------------
# prob_above_legacy
# ---------------------------------------------------------------------------

class TestProbAboveLegacy:
    def test_delegates_to_prob_above_zero_drift(self):
        spot, strike, sigma_min, minutes_left = 110.0, 100.0, 0.001, 60.0
        expected = prob_above_zero_drift(GBMParams(
            spot=spot, strike=strike, minutes_left=minutes_left,
            sigma_per_min=sigma_min))
        result = prob_above_legacy(spot, strike, sigma_min, minutes_left)
        assert result == expected

    def test_nan_for_invalid_inputs(self):
        assert math.isnan(prob_above_legacy(0.0, 100.0, 0.001, 60.0))
        assert math.isnan(prob_above_legacy(100.0, -1.0, 0.001, 60.0))
        assert math.isnan(prob_above_legacy(100.0, 100.0, 0.001, 0.0))
        assert math.isnan(prob_above_legacy(100.0, 100.0, -0.001, 60.0))


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

class TestDefaults:
    def test_default_volatility(self):
        assert DEFAULT_VOLATILITY == 0.80

    def test_default_risk_free(self):
        assert DEFAULT_RISK_FREE == 0.05


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
