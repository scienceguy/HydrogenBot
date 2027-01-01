#!/usr/bin/env python3
"""GAP102-12: scripts/build_null_environments.py - extended audit of the
uncovered edges for the six named symbols: newey_west_bandwidth,
newey_west_hac_variance_vect, lag1_autocovariance, gen_environment_a,
gen_environment_b, gen_environment_c.

The other three suites already cover the basics and the documented L >= n-1
negative-variance gap (test_gap58_05, test_gap100_18, test_gap101_17), so this
file adds only edges no existing test names: return type for numpy integer
inputs, inf (not nan) through lag1, the exact n=2 minimal pair, n=1 for the
generators, negative/non-integer n for the generators (which do NOT floor or
validate, unlike newey_west_bandwidth), a numpy integer L, and the zero-noise
ENV-C precondition.

DRY-only: numpy only, no file/network/keys/services/production edits.

PINNED GAPS (observed behavior, not fixed; production untouched):
  G11 lag1_autocovariance has no finiteness validation: an inf (or nan) input
      returns nan silently, unlike the environment generators which assert
      np.isfinite. The value then propagates into newey_west_hac_variance_vect
      and compute_t_statistic.
  G12 gen_environment_a/b/c raise TypeError for a non-integer n while
      newey_west_bandwidth floors a float n - an inconsistency across the
      public API, not a crash in any supported call.

Pinned characterisations (NOT gaps):
  * newey_west_bandwidth(np.int64) returns a Python int (int() cast).
  * lag1 on the minimal n=2 pair [1, -1] is exactly -1.0.
  * gen_environment_a/b/c with n=1 work and return length-1 results (only
    ENV-C's negative-autocov assertion stops it, because autocov of one point
    is NaN).
  * ENV-C with sigma_eps == 0 produces a zero series, whose lag-1 autocovariance
    is 0, so the negative-autocov assertion fires (sigma_eps must be > 0).
  * ENV-C's negative-autocov property holds in expectation only for theta < 0,
    since E[lag1] = theta*sigma_eps^2 (the theta^2 term is a lag-2 term, not a
    lag-1 one); theta > 0 raises the sign assertion (covered by
    test_gap101_17) and theta = 0 leaves only sampling noise.

RESEARCH PROVENANCE (2 fresh searches, HTTP 200; recorded in MemPalace):
  * Newey-West 1994 / statsmodels / MATLAB: floor(4*(T/100)^(2/9)) is the
    plug-in lag-selection parameter n of NW94 eq. 2-2 and the default maxLag
    in statsmodels' cov_hac (MATLAB's hac passes Bandwidth=maxLag+1). The
    module's newey_west_bandwidth follows that common convention.
  * MA(1) (Berkeley Stat 153, LibreTexts, UMD Econ 624): gamma0 =
    (1+theta^2)*sigma^2, gamma1 = theta*sigma^2, rho1 = theta/(1+theta^2),
    |rho1| <= 0.5. lag1_autocovariance returns the AUTOCOVARIANCE gamma1,
    not the normalized ACF, so the ENV-C sign assertion is equivalent to
    theta < 0; test_lag1_is_autocovariance_not_acf pins both.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import numpy as np
import pytest

ROOT = Path("/opt/HydrogenBot")
SCRIPT = ROOT / "scripts" / "build_null_environments.py"
SPEC = importlib.util.spec_from_file_location("bne_gap102_12", SCRIPT)
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


class TestGap10212ExtendedAudit:

    # ---------------------------------------------------------------- bandwidth

    def test_bandwidth_numpy_integer_input_returns_python_int(self):
        # Characterisation: the int() cast normalises a numpy scalar to a
        # Python int (floor(4*(1000/100)**(2/9)) == 6), so the return type
        # does not depend on the input type.
        got = m.newey_west_bandwidth(np.int64(1000))
        assert got == 6
        assert isinstance(got, int) and not isinstance(got, np.integer)
        assert got == m.newey_west_bandwidth(1000)

    def test_hac_numpy_integer_l_equals_python_int(self):
        # Characterisation: an np.int64 L is accepted (min(L, n-1) and the
        # float denominator both work) and gives the same value as the Python int.
        r = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        assert m.newey_west_hac_variance_vect(r, np.int64(2)) == pytest.approx(
            m.newey_west_hac_variance_vect(r, 2))

    # ------------------------------------------------------------------ lag1

    def test_lag1_infinite_input_yields_nan_pinned_gap(self):
        # PINNED GAP G11: lag1_autocovariance validates neither finiteness nor
        # dtype, so an inf input silently returns nan. The generators assert
        # np.isfinite; this helper does not, and the nan flows into the HAC
        # variance and the t-statistic. A finite input never produces nan here.
        assert math.isnan(m.lag1_autocovariance(np.array([1.0, np.inf])))
        assert math.isnan(m.lag1_autocovariance(np.array([-np.inf, 2.0])))
        # and the nan propagates into the HAC variance, not just the helper
        assert math.isnan(
            m.newey_west_hac_variance_vect(
                np.array([1.0, np.inf, -1.0, 0.5]), 1))
        # positive control: a finite series of the same shape is finite
        assert math.isfinite(
            m.lag1_autocovariance(np.array([1.0, -1.0, 0.5, 0.25])))

    def test_lag1_two_opposite_signs_is_exactly_minus_one(self):
        # Exact minimal pair: mean 0, deviations are the values themselves, so
        # the lag-1 product is -1 and the mean is -1.0 exactly.
        assert m.lag1_autocovariance(np.array([1.0, -1.0])) == -1.0
        assert m.lag1_autocovariance(np.array([-2.0, 2.0])) == -4.0

    def test_lag1_is_autocovariance_not_acf_ma1_identity(self):
        # Research-backed (MA(1): gamma0=(1+theta^2)*sigma^2, gamma1=theta*
        # sigma^2, rho1=theta/(1+theta^2), |rho1|<=0.5): the helper returns
        # the AUTOCOVARIANCE gamma1 = theta*sigma_eps^2, not the normalized
        # ACF, and the ratio is theta/(1+theta^2) with |rho1| <= 0.5.
        r, u, ac = m.gen_environment_c(20000, -0.5, 1.0, 0)
        gamma0 = float(np.mean((r - r.mean()) ** 2))
        rho1 = ac / gamma0
        assert ac == pytest.approx(-0.5, rel=0.05)             # gamma1
        assert rho1 == pytest.approx(-0.5 / 1.25, rel=0.02)    # rho1
        assert abs(rho1) <= 0.5
        # the generator is MA(1), so the lag-2 autocovariance is 0 in
        # expectation; a large n keeps the sample value at sampling noise
        ac2 = float(np.mean((r[:-2] - r.mean()) * (r[2:] - r.mean())))
        assert abs(ac2) < 0.05

    # ------------------------------------------------------------ ENV-A edges

    def test_env_a_n_one_returns_single_draw(self):
        # n=1 is not covered elsewhere (n=0 returns an empty array). One draw
        # is valid: the finite/nan asserts pass and the length is one.
        r = m.gen_environment_a(1, 0.01, 0)
        assert r.shape == (1,)
        assert r.dtype == np.float64
        assert math.isfinite(float(r[0]))

    def test_env_a_negative_sigma_raises_valueerror(self):
        # No validation: a negative scale is rejected by numpy itself with
        # ValueError("scale < 0") instead of being treated as a magnitude.
        with pytest.raises(ValueError, match="scale < 0"):
            m.gen_environment_a(5, -0.1, 3)

    def test_env_a_negative_n_raises_valueerror(self):
        # Current behavior: negative n surfaces as numpy's
        # "negative dimensions are not allowed" ValueError, not a clean message.
        with pytest.raises(ValueError, match="negative dimensions"):
            m.gen_environment_a(-3, 0.1, 3)

    def test_env_a_non_integer_n_raises_typeerror(self):
        # PINNED GAP G12: the generators do not floor n, so a float n raises
        # TypeError ("expected a sequence of integers...") while
        # newey_west_bandwidth(5.0) == 2 floors it. Inconsistent public API.
        with pytest.raises(TypeError):
            m.gen_environment_a(5.0, 0.1, 0)
        # the bandwidth path floors the same kind of input:
        assert m.newey_west_bandwidth(5.0) == 2

    # ------------------------------------------------------------ ENV-B edges

    def test_env_b_n_one_returns_single_regime(self):
        # n=1 works for ENV-B (unlike ENV-C, which asserts a negative autocov
        # and raises): one regime and one return, both length one, regimes integer.
        r, regimes = m.gen_environment_b(1, 0.1, 0.3, 0.9, 0.9, 0)
        assert r.shape == (1,)
        assert regimes.shape == (1,)
        assert regimes.dtype == np.int64
        assert int(regimes[0]) in (0, 1)
        assert math.isfinite(float(r[0]))

    def test_env_b_regime_volumes_follow_positional_labels(self):
        # With low_vol > high_vol (swapped magnitudes) the mapping is still
        # positional: regime 0 is assigned low_vol, regime 1 high_vol, and the
        # returns reflect that. A large n keeps the sample standard deviations
        # tight enough to pin the mapping rather than sampling noise.
        low, high = 0.5, 0.1
        r, regimes = m.gen_environment_b(2000, low, high, 0.0, 0.0, 0)
        assert set(np.unique(regimes)) == {0, 1}
        assert float(np.std(r[regimes == 0])) == pytest.approx(low, rel=0.05)
        assert float(np.std(r[regimes == 1])) == pytest.approx(high, rel=0.05)
        # and the regime chain really is two-state: every step flips
        assert np.all(regimes[1:] != regimes[:-1])

    # ------------------------------------------------------------ ENV-C edge

    def test_env_c_zero_noise_raises_negative_autocov_assertion(self):
        # Characterisation/precondition: with sigma_eps == 0 the latent path is
        # all zeros, the observed path is all zeros, and the lag-1 autocovariance
        # is 0.0, so the ENV-C negative-autocov assertion fires. The friction
        # placebo therefore requires sigma_eps > 0; it does not silently return a
        # zero-autocovariance "environment".
        with pytest.raises(AssertionError, match="must be negative"):
            m.gen_environment_c(10, 0.5, 0.0, 0)
        # positive control: a negative theta gives a negative lag-1 autocovariance
        # in expectation, E[lag1] = theta*sigma_eps^2 (the theta^2 term is a
        # lag-2 term), which a large n pins against the theoretical value.
        r, u, ac = m.gen_environment_c(20000, -0.5, 1.0, 0)
        assert ac < 0
        assert ac == pytest.approx(-0.5, rel=0.05)
        expected = np.concatenate(([u[0]], u[1:] - 0.5 * u[:-1]))
        assert np.array_equal(r, expected)