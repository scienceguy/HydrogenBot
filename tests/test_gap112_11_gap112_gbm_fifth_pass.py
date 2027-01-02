#!/usr/bin/env python3
"""
GAP112-11: DRY-only fifth-pass edge audit of gbm.py.

Existing suites mapped (no duplication):
  * test_gap107_15_gap107_gbm_audit.py - GBMParams, cushion_z, prob_above_zero_drift,
    prob_above_average_window, prob_above_fat_tail, _inv_normal_cdf: NaN/0/negative
    inputs, windows (0, equals remaining, greater), bounds, legacy helpers.
  * test_gap63_07_gap63_gbm.py - the same functions plus legacy wrappers and defaults.
  * test_gap110_12_gap110_gbm_fourth_pass.py - gbm_probability_yes_wins NaN
    spot/strike/minutes, negative/zero minutes, zero spot/strike, huge overflow -> 0.5,
    volatility 0/negative, risk-free extremes, output collar, unused drift field.
  * test_gap108_24 / test_gap110_11 - model.gbm_probability_yes_wins non-finite
    saturation (DIFFERENT function in model.py, positional signature).
  * test_gap107_13 - forecast14._get_gbm_signal (DIFFERENT module).

Filled gaps in this file:
  [G1] prob_above_zero_drift: non-finite but non-NaN inputs (minutes=inf, sigma=inf,
       spot=inf) silently saturate to the UPPER 0.999 collar for BOTH ITM and OTM
       (should be 0.001 OTM / 0.999 ITM); only NaN is documented to return NaN.
  [G2] gbm_probability_yes_wins: minutes=nan/inf, volatility=nan/inf and
       risk_free=nan/inf all silently saturate to 0.999 (no NaN, no 0.5 fallback),
       including OTM with minutes=inf (should be 0.001).
  [G3] prob_above_average_window: window_seconds negative is not rejected; with
       W<0 the effective time T*(1 - W/(3T)) EXCEEDS T, so a 1s negative window on
       a mild ITM yields a lower probability than terminal, and a -60s OTM window
       saturates to 0.001. window=nan/inf, volatility=nan/inf and
       risk_free=nan/inf also saturate to 0.999.
  [G4] prob_above_fat_tail: kurtosis=nan returns NaN (the [0,1] bounds are NOT
       preserved); kurtosis=inf/1e308 escapes the 0.001/0.999 collar (non-ATM ->
       1.0, ATM -> 0.0). Its adjustment also uses (z^2 - 1) * K / 6, not the
       textbook zero-skewness CF term (z^3 - 3z) * K / 24 (misspecified;
       pinned as current behavior, not fixed).
  [G5] _inv_normal_cdf: p=nan propagates NaN (the contract only covers p<=0/>=1);
       p=+/-inf return +/-10.
  [G6] cushion_z: minutes=nan/sigma=nan return NaN (not None) and minutes=inf/
       sigma=inf return 0.0 (not None); side=''/'y' are mirrored like 'no' (only a
       case-insensitive 'yes' returns +z); side=None/int raise AttributeError.
  [G7] No type validation: str/Path/None inputs raise TypeError/AttributeError at
       every entry point (cushion_z, prob_above_zero_drift,
       gbm_probability_yes_wins, prob_above_average_window, prob_above_fat_tail,
       and both legacy helpers).
  [G8] gbm_probability_yes_wins with negative strike or spot returns 0.5 (the fourth
       pass covered zero, not negative, strike/spot).

Unfixed production gaps (pinned, NOT fixed): every saturation/escape above. The
[0.001, 0.999] collar contract is violated by prob_above_fat_tail with non-finite or
extreme kurtosis and by several non-finite inputs that arguably should be fail-closed
NaN or an explicit error rather than a silent probability.

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import math
from pathlib import Path

import pytest

import gbm
from gbm import GBMParams


def _params(spot=100000.0, strike=100000.0, minutes_left=15.0,
            sigma_per_min=0.001):
    return GBMParams(
        spot=spot,
        strike=strike,
        minutes_left=minutes_left,
        sigma_per_min=sigma_per_min,
    )


ITM = {"spot": 110000.0, "strike": 100000.0}
OTM = {"spot": 90000.0, "strike": 100000.0}
ATM = {"spot": 100000.0, "strike": 100000.0}


class TestNonFiniteSaturation:
    """[G1] prob_above_zero_drift inf inputs saturate to the upper collar."""

    def test_infinite_inputs_are_direction_independent(self):
        # Both ITM and OTM return the UPPER collar: the inf/inf (or inf/inf)
        # d2 becomes NaN and the clamp picks 0.999 instead of 0.001 OTM.
        itm = _params(**ITM, minutes_left=float("inf"))
        otm = _params(**OTM, minutes_left=float("inf"))
        assert gbm.prob_above_zero_drift(itm) == 0.999
        assert gbm.prob_above_zero_drift(otm) == 0.999  # should be 0.001

        itm_s = _params(**ITM, sigma_per_min=float("inf"))
        otm_s = _params(**OTM, sigma_per_min=float("inf"))
        assert gbm.prob_above_zero_drift(itm_s) == 0.999
        assert gbm.prob_above_zero_drift(otm_s) == 0.999  # should be 0.001

    def test_nan_sigma_still_returns_nan(self):
        # NaN is the one non-finite the docstring explicitly covers.
        p = _params(**ITM, sigma_per_min=float("nan"))
        assert math.isnan(gbm.prob_above_zero_drift(p))

    def test_spot_infinite_saturates_upper_collar(self):
        p = _params(spot=float("inf"), strike=100000.0)
        assert gbm.prob_above_zero_drift(p) == 0.999


class TestGbmProbabilityYesWinsNonFinite:
    """[G2] gbm_probability_yes_wins nan/inf vol/rf/minutes saturate to 0.999."""

    @pytest.mark.parametrize(
        "params_kwargs, call_kwargs",
        [
            ({"minutes_left": float("nan")}, {}),
            ({"minutes_left": float("inf")}, {}),
            ({}, {"volatility_annualized": float("nan")}),
            ({}, {"volatility_annualized": float("inf")}),
            ({}, {"risk_free_rate": float("nan")}),
            ({}, {"risk_free_rate": float("inf")}),
        ],
    )
    def test_non_finite_inputs_saturate_to_upper_collar(
        self, params_kwargs, call_kwargs
    ):
        p = _params(**ITM, **params_kwargs)
        assert gbm.gbm_probability_yes_wins(p, **call_kwargs) == 0.999

    def test_minutes_inf_otm_saturates_upper_collar(self):
        # OTM with infinite time should approach 0.001, not 0.999.
        p = _params(**OTM, minutes_left=float("inf"))
        assert gbm.gbm_probability_yes_wins(p) == 0.999

    def test_negative_strike_or_spot_returns_half(self):
        # [G8] Negative strike with a positive spot: strike <= 0 -> 0.5.
        assert gbm.gbm_probability_yes_wins(
            _params(spot=100000.0, strike=-1.0)
        ) == 0.5
        # Negative spot and negative strike: spot <= 0 -> 0.5.
        assert gbm.gbm_probability_yes_wins(
            _params(spot=-1.0, strike=-1.0)
        ) == 0.5


class TestAverageWindowNegativeAndNonFinite:
    """[G3] Negative window inflates effective time; non-finite inputs saturate."""

    def test_negative_window_uses_longer_effective_time(self):
        # Mild ITM: window=0 is terminal (covered in GAP107-15); a NEGATIVE
        # window makes effective_T = T*(1 - W/(3T)) > T, shifting the ITM
        # probability DOWN toward 0.5 rather than using the shorter window.
        p = _params(spot=100500.0, strike=100000.0)
        terminal = gbm.gbm_probability_yes_wins(p)
        w0 = gbm.prob_above_average_window(p, window_seconds=0)
        w_neg1 = gbm.prob_above_average_window(p, window_seconds=-1)
        w_pos60 = gbm.prob_above_average_window(p, window_seconds=60)

        assert w0 == terminal  # anchor only; the assertion itself is GAP107-15's
        assert w_neg1 < terminal
        assert w_neg1 > 0.5
        assert w_neg1 != w_pos60
        # The negative window behaves like a window LONGER than remaining time.
        assert w_neg1 == pytest.approx(0.8779907862795104, abs=1e-12)

    def test_negative_otm_window_saturates_lower_collar(self):
        p = _params(**OTM)
        assert gbm.prob_above_average_window(p, window_seconds=-60) == 0.001

    @pytest.mark.parametrize(
        "params_kwargs, call_kwargs",
        [
            ({"minutes_left": float("nan")}, {}),
            ({}, {"volatility_annualized": float("nan")}),
            ({}, {"volatility_annualized": float("inf")}),
            ({}, {"risk_free_rate": float("nan")}),
            ({}, {"risk_free_rate": float("inf")}),
        ],
    )
    def test_non_finite_minutes_vol_or_rf_saturate_to_upper_collar(
        self, params_kwargs, call_kwargs
    ):
        p = _params(**ITM, **params_kwargs)
        assert gbm.prob_above_average_window(
            p, window_seconds=60, **call_kwargs
        ) == 0.999

    @pytest.mark.parametrize(
        "window_seconds",
        [float("nan"), float("inf")],
    )
    def test_non_finite_window_saturates_to_upper_collar(self, window_seconds):
        p = _params(**ITM)
        assert gbm.prob_above_average_window(
            p, window_seconds=window_seconds
        ) == 0.999


class TestFatTailKurtosisEscapesBounds:
    """[G4] Non-finite/extreme kurtosis escapes the 0.001/0.999 collar."""

    @pytest.mark.parametrize(
        "spot, strike, kurtosis, expected",
        [
            (110000.0, 100000.0, float("inf"), 1.0),
            (90000.0, 100000.0, float("inf"), 1.0),
            (110000.0, 100000.0, 1e308, 1.0),
            (90000.0, 100000.0, 1e308, 1.0),
            (100000.0, 100000.0, float("inf"), 0.0),
            (100000.0, 100000.0, 1e300, 0.0),
        ],
    )
    def test_infinite_or_extreme_kurtosis_escapes_collar(
        self, spot, strike, kurtosis, expected
    ):
        p = _params(spot=spot, strike=strike)
        assert gbm.prob_above_fat_tail(p, kurtosis=kurtosis) == expected

    def test_nan_kurtosis_returns_nan_not_clamped(self):
        p = _params(**ITM)
        assert math.isnan(gbm.prob_above_fat_tail(p, kurtosis=float("nan")))

    def test_fat_tail_uses_implemented_term_not_textbook_cf_kurtosis(self):
        # Research (Firecrawl, 2027-01-02): the textbook zero-skewness CF
        # kurtosis term is (z^3 - 3z) * K / 24. gbm.py implements
        # (z^2 - 1) * K / 6 instead, so its adjustment is misspecified
        # (wrong polynomial and K/6 vs K/24); its docstring claims a series
        # but only this first term is coded. Pinned as current behavior.
        p = _params(**ATM)
        base = gbm.gbm_probability_yes_wins(p)
        z = gbm._inv_normal_cdf(base)
        K = 3.0
        implemented = gbm._NORMAL_CDF(z + (z * z - 1) * K / 6.0)
        textbook = gbm._NORMAL_CDF(z + (z ** 3 - 3 * z) * K / 24.0)
        assert gbm.prob_above_fat_tail(p, kurtosis=K) == implemented
        assert abs(implemented - textbook) > 0.1
        assert implemented == pytest.approx(0.30790362888424067, abs=1e-15)
        assert textbook == pytest.approx(0.4995504458594454, abs=1e-15)


class TestInvNormalCdfNonFinite:
    """[G5] _inv_normal_cdf propagates NaN; +/-inf return +/-10."""

    def test_nan_propagates(self):
        assert math.isnan(gbm._inv_normal_cdf(float("nan")))

    def test_positive_and_negative_inf_return_bounds(self):
        assert gbm._inv_normal_cdf(float("inf")) == 10.0
        assert gbm._inv_normal_cdf(float("-inf")) == -10.0


class TestCushionZNonFiniteAndSide:
    """[G6] cushion_z non-finite and non-standard side strings."""

    @pytest.mark.parametrize(
        "kwargs, expected",
        [
            ({"minutes_left": float("nan")}, "nan"),
            ({"sigma_per_min": float("nan")}, "nan"),
            ({"minutes_left": float("inf")}, 0.0),
            ({"sigma_per_min": float("inf")}, 0.0),
        ],
    )
    def test_non_finite_minutes_or_sigma_not_none(self, kwargs, expected):
        p = _params(**ITM, **kwargs)
        result = gbm.cushion_z(p)
        assert result is not None
        if expected == "nan":
            assert math.isnan(result)
        else:
            assert result == 0.0

    @pytest.mark.parametrize("side", ["", "y", "n", "NO", "No"])
    def test_only_case_insensitive_yes_returns_positive(self, side):
        # [G6] Only an exact case-insensitive "yes" returns +z; everything else
        # (including falsy "" and one-letter "y"/"n") is mirrored like "no".
        p = _params(**ITM)
        assert gbm.cushion_z(p, side=side) == gbm.cushion_z(p, side="no")
        assert gbm.cushion_z(p, side=side) < 0

    @pytest.mark.parametrize("side", [None, 1])
    def test_non_string_side_raises_attribute_error(self, side):
        p = _params(**ITM)
        with pytest.raises(AttributeError):
            gbm.cushion_z(p, side=side)


class TestNoTypeValidation:
    """[G7] str/Path/None inputs raise TypeError/AttributeError, no coercion."""

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(
                lambda: gbm.cushion_z(
                    GBMParams(spot="100", strike=100.0, minutes_left=15.0,
                              sigma_per_min=0.001)
                ),
                id="cushion_z-str-spot",
            ),
            pytest.param(
                lambda: gbm.gbm_probability_yes_wins(
                    GBMParams(spot="100", strike=100.0, minutes_left=15.0,
                              sigma_per_min=0.001)
                ),
                id="gbm_probability_yes_wins-str-spot",
            ),
            pytest.param(
                lambda: gbm.prob_above_zero_drift(
                    GBMParams(spot="100", strike=100.0, minutes_left=15.0,
                              sigma_per_min=0.001)
                ),
                id="prob_above_zero_drift-str-spot",
            ),
            pytest.param(
                lambda: gbm.prob_above_average_window(
                    _params(**ITM), window_seconds="60"
                ),
                id="prob_above_average_window-str-window",
            ),
            pytest.param(
                lambda: gbm.prob_above_fat_tail(_params(**ITM), kurtosis="3"),
                id="prob_above_fat_tail-str-kurtosis",
            ),
            pytest.param(
                lambda: gbm.prob_above_average_window(
                    _params(**ITM), window_seconds=Path("60")
                ),
                id="prob_above_average_window-path-window",
            ),
            pytest.param(
                lambda: gbm.prob_above_fat_tail(
                    _params(**ITM), kurtosis=Path("3")
                ),
                id="prob_above_fat_tail-path-kurtosis",
            ),
            pytest.param(
                lambda: gbm.cushion_z_legacy(
                    "100", 100.0, 0.001, 15.0, "yes"
                ),
                id="cushion_z_legacy-str-spot",
            ),
            pytest.param(
                lambda: gbm.prob_above_legacy("100", 100.0, 0.001, 15.0),
                id="prob_above_legacy-str-spot",
            ),
            pytest.param(
                lambda: gbm.cushion_z(
                    GBMParams(spot=None, strike=100.0, minutes_left=15.0,
                              sigma_per_min=0.001)
                ),
                id="cushion_z-None-spot",
            ),
            pytest.param(
                lambda: gbm.gbm_probability_yes_wins(
                    GBMParams(spot=100000.0, strike=100000.0, minutes_left=None,
                              sigma_per_min=0.001)
                ),
                id="gbm_probability_yes_wins-None-minutes",
            ),
        ],
    )
    def test_non_numeric_inputs_raise_type_error(self, call):
        with pytest.raises(TypeError):
            call()