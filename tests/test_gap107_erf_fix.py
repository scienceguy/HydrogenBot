"""GAP107-ERF: production fixes for gbm.py (GAP107-15 findings).

Covers:
1. _inv_normal_cdf: math.erfinv does not exist in the Python stdlib, so the
   old body raised AttributeError for every p in (0, 1); it now uses
   statistics.NormalDist().inv_cdf(p). Tested WITHOUT patching the helper:
   exact values at 0.5 / 0.97725 / 1e-9 plus the p<=0 / p>=1 short-circuits
   and the out-of-range +/-10 guards.
2. prob_above_fat_tail with kurtosis > 0: end-to-end, no mock on the helper,
   checked against the documented first-order Cornish-Fisher oracle
   (z = inv_cdf(base); z_adj = z + (z^2 - 1)*kurtosis/6; Phi(z_adj)).
3. prob_above_average_window(volatility_annualized=0) no longer raises
   ZeroDivisionError; it returns the intrinsic probability, matching
   gbm_probability_yes_wins's sigma<=0 guard (also for negative vol).
4. prob_above_zero_drift(NaN) now returns NaN for NaN spot/strike/sigma/minutes,
   per its docstring; zero/negative inputs still return NaN.

DRY-only: pure fixtures, no live network/keys/services.
"""

from __future__ import annotations

import math
import statistics
import sys

sys.path.insert(0, "/opt/HydrogenBot")

import pytest

import gbm
from gbm import (
    GBMParams,
    _inv_normal_cdf,
    gbm_probability_yes_wins,
    prob_above_average_window,
    prob_above_fat_tail,
    prob_above_zero_drift,
)


def _params(spot=110.0, strike=100.0, minutes_left=60.0, sigma_per_min=0.001):
    return GBMParams(spot=spot, strike=strike, minutes_left=minutes_left,
                     sigma_per_min=sigma_per_min)


# ---------------------------------------------------------------------------
# _inv_normal_cdf: real implementation, no mock
# ---------------------------------------------------------------------------

class TestInvNormalCDFReal:
    def test_midpoint_is_zero(self):
        assert _inv_normal_cdf(0.5) == 0.0

    def test_known_z_values(self):
        assert _inv_normal_cdf(0.9772498680518208) == pytest.approx(2.0, abs=1e-12)
        assert _inv_normal_cdf(0.975) == pytest.approx(1.9599639845400536, abs=1e-12)
        assert _inv_normal_cdf(0.001) == pytest.approx(-3.090232306167813, abs=1e-12)

    def test_tiny_probability(self):
        assert _inv_normal_cdf(1e-9) == pytest.approx(-5.9978070150076865, abs=1e-12)

    def test_out_of_range_still_clamped(self):
        assert _inv_normal_cdf(0.0) == -10.0
        assert _inv_normal_cdf(1.0) == 10.0
        assert _inv_normal_cdf(-1.0) == -10.0
        assert _inv_normal_cdf(2.0) == 10.0


# ---------------------------------------------------------------------------
# prob_above_fat_tail: real end-to-end, no mock
# ---------------------------------------------------------------------------

class TestFatTailEndToEnd:
    def test_positive_kurtosis_matches_documented_cornish_fisher(self):
        p = _params()
        base = gbm_probability_yes_wins(p)
        z = statistics.NormalDist().inv_cdf(base)
        expected = gbm._NORMAL_CDF(z + (z * z - 1.0) * 3.0 / 6.0)
        prob = prob_above_fat_tail(p, kurtosis=3.0)
        assert prob == pytest.approx(expected, rel=1e-12, abs=1e-12)
        assert prob != base
        assert 0.0 < prob < 1.0

    def test_non_positive_kurtosis_returns_base(self):
        p = _params()
        base = gbm_probability_yes_wins(p)
        assert prob_above_fat_tail(p, kurtosis=0.0) == base
        assert prob_above_fat_tail(p, kurtosis=-1.0) == base


# ---------------------------------------------------------------------------
# prob_above_average_window: sigma <= 0 intrinsic (no ZeroDivisionError)
# ---------------------------------------------------------------------------

class TestAverageWindowZeroVolatility:
    def test_zero_volatility_returns_intrinsic(self):
        for spot, expected in ((110.0, 1.0), (90.0, 0.0)):
            p = _params(spot=spot)
            assert prob_above_average_window(
                p, volatility_annualized=0.0) == expected
            assert prob_above_average_window(
                p, volatility_annualized=0.0) == \
                gbm_probability_yes_wins(p, volatility_annualized=0.0)

    def test_negative_volatility_returns_intrinsic(self):
        for spot, expected in ((110.0, 1.0), (90.0, 0.0)):
            p = _params(spot=spot)
            assert prob_above_average_window(
                p, volatility_annualized=-0.8) == expected


# ---------------------------------------------------------------------------
# prob_above_zero_drift: NaN propagation
# ---------------------------------------------------------------------------

class TestNaNPropagation:
    @pytest.mark.parametrize(
        "field",
        ["spot", "strike", "sigma_per_min", "minutes_left"],
    )
    def test_nan_in_any_field_returns_nan(self, field):
        kwargs = dict(spot=110.0, strike=100.0, minutes_left=60.0,
                      sigma_per_min=0.001)
        kwargs[field] = float("nan")
        assert math.isnan(prob_above_zero_drift(GBMParams(**kwargs)))

    def test_zero_and_negative_still_return_nan(self):
        assert math.isnan(prob_above_zero_drift(_params(spot=0.0)))
        assert math.isnan(
            prob_above_zero_drift(_params(spot=110.0, minutes_left=0.0)))
        assert math.isnan(
            prob_above_zero_drift(_params(sigma_per_min=-0.001)))