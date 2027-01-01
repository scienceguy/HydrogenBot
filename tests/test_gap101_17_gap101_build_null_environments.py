#!/usr/bin/env python3
"""GAP101-17: scripts/build_null_environments.py - edge coverage beyond the
two prior suites.

Extends tests/test_gap58_05_gap58_build_null_environments.py (basics) and
tests/test_gap100_18_gap100_build_null_environments.py (extension) with the
edges those leave open:

newey_west_bandwidth: non-integer n (floor of the fractional power), negative
    n raises TypeError (current, no validation).
newey_west_hac_variance_vect: n=1 -> NaN (the n<=1 guard), L=-1 raises
    IndexError (current, no validation), constant series -> exactly 0.0,
    integer input accepted and equal to the float view, L=1 n=2 where the
    negative lag-1 term exactly cancels g0 -> 0.0.
lag1_autocovariance: n=1 -> NaN, NaN input propagates, integer input equals
    the float view, constant series -> exactly 0.0.
gen_environment_a: n=1 equals the default_rng(seed) manual draw.
gen_environment_b: n=1 shapes, zero volumes -> all zeros, equal volumes scale
    the innovations, asymmetric stickiness (p11=1/p22=0 from regime 1 leaves
    and stays 0; the mirror p11=0/p22=1 from regime 0 leaves and stays 1),
    and a manual reproduction pinning the seed+1 offset and call order.
gen_environment_c: n=2 works, n=1 raises the NaN-autocov AssertionError,
    theta=0 -> autocov is sampling noise (tiny, still negative), and theta>0
    raises the sign AssertionError (the friction placebo is theta<0 only).

CURRENT BEHAVIOR (pinned, not desired contracts - the script has no n/L/theta
validation): bw(-1) TypeError, HAC L=-1 IndexError, lag1 n=1/NaN, env C n=1
AssertionError, env C theta>0 AssertionError. If any of these becomes
intended validation, the test documents the fix needed, not the contract.

DRY-only: numpy only, no files/network/keys/services. ASCII-only.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "build_null_environments.py"
SPEC = importlib.util.spec_from_file_location("bne_gap101_17", SCRIPT)
bne = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bne)


# ---------------------------------------------------------------------------
# newey_west_bandwidth
# ---------------------------------------------------------------------------


class TestBandwidthEdges2:
    def test_non_integer_n_floors_to_int(self):
        # floor(4*(2.5/100)**(2/9)) == 1 and floor(4*(0.5/100)**(2/9)) == 1;
        # a fractional n is accepted and floored, like the int path.
        assert bne.newey_west_bandwidth(2.5) == 1
        assert bne.newey_west_bandwidth(0.5) == 1
        assert isinstance(bne.newey_west_bandwidth(2.5), int)

    def test_negative_n_raises_typeerror_current_behavior(self):
        # CURRENT: no validation; a negative n makes the fractional power
        # non-float and np.floor raises TypeError instead of a ValueError.
        with pytest.raises(TypeError):
            bne.newey_west_bandwidth(-1)


# ---------------------------------------------------------------------------
# newey_west_hac_variance_vect
# ---------------------------------------------------------------------------


class TestHACVarianceEdges2:
    def test_n_one_returns_nan(self):
        # n<=1 guard: no lags exist, so the variance is NaN rather than 0.
        assert math.isnan(bne.newey_west_hac_variance_vect(np.array([1.0]), 0))

    def test_negative_bandwidth_raises_indexerror_current_behavior(self):
        # CURRENT: L=-1 builds an empty Bartlett weight vector and the lagged
        # product raises IndexError; no validation of L >= 0.
        with pytest.raises(IndexError):
            bne.newey_west_hac_variance_vect(np.arange(1.0, 7.0), -1)

    def test_constant_series_is_exactly_zero(self):
        # zero deviations -> gammas all 0 -> variance 0.0 exactly (not NaN).
        assert bne.newey_west_hac_variance_vect(np.full(6, 3.0), 2) == 0.0

    def test_integer_input_equals_float_view(self):
        # int array accepted; L=1 n=6 gives (g0 + 2*0.5*g1)/n == 7/9-ish.
        got = bne.newey_west_hac_variance_vect(np.arange(1, 7), 1)
        assert got == pytest.approx(0.7777777777777778)
        assert got == pytest.approx(
            bne.newey_west_hac_variance_vect(np.arange(1.0, 7.0), 1))

    def test_l_one_n_two_negative_lag_cancels_to_zero(self):
        # r=[1,3]: g0=1, g1=-1, weight 0.5 -> (1 + 2*0.5*(-1))/2 == 0.0.
        assert bne.newey_west_hac_variance_vect(np.array([1.0, 3.0]), 1) == 0.0


# ---------------------------------------------------------------------------
# lag1_autocovariance
# ---------------------------------------------------------------------------


class TestLag1Edges2:
    def test_n_one_returns_nan(self):
        # one element: no lagged pair, so NaN (n=0 NaN is pinned elsewhere).
        assert math.isnan(bne.lag1_autocovariance(np.array([5.0])))

    def test_nan_input_propagates(self):
        # no validation: a NaN in the series yields NaN.
        assert math.isnan(
            bne.lag1_autocovariance(np.array([1.0, np.nan, 3.0])))

    def test_integer_input_equals_float_input(self):
        # int array accepted; same value as the float view of [1,2,3,4].
        assert bne.lag1_autocovariance(np.array([1, 2, 3, 4])) == pytest.approx(
            0.4166666666666667)

    def test_constant_series_is_exactly_zero(self):
        # zero deviations -> 0.0 exactly, not NaN.
        assert bne.lag1_autocovariance(np.array([5.0, 5.0, 5.0])) == 0.0


# ---------------------------------------------------------------------------
# gen_environment_a
# ---------------------------------------------------------------------------


class TestEnvAEdges2:
    def test_n_one_equals_default_rng_manual(self):
        # n=1 works and uses seed+0: a single draw from default_rng(seed).
        got = bne.gen_environment_a(1, 1.0, 7)
        manual = np.random.default_rng(7).normal(0.0, 1.0, 1)
        assert np.array_equal(got, manual)


# ---------------------------------------------------------------------------
# gen_environment_b
# ---------------------------------------------------------------------------


class TestEnvBEdges2:
    def test_n_one_shapes(self):
        returns, regimes = bne.gen_environment_b(1, 0.01, 0.10, 0.9, 0.9, 1)
        assert returns.shape == (1,)
        assert regimes.shape == (1,)
        assert np.issubdtype(regimes.dtype, np.integer)

    def test_zero_volumes_are_all_zeros(self):
        # both vols 0 -> every return is exactly 0 regardless of regimes.
        returns, _ = bne.gen_environment_b(100, 0.0, 0.0, 0.9, 0.9, 1)
        assert np.array_equal(returns, np.zeros(100))

    def test_equal_volumes_scale_the_innovations(self):
        # low==high -> plain Gaussian scaled by that vol (sampling noise only).
        returns, _ = bne.gen_environment_b(200, 0.05, 0.05, 0.9, 0.9, 1)
        assert float(np.std(returns)) == pytest.approx(0.05, rel=0.2)

    def test_asymmetric_stickiness_leaves_and_stays(self):
        # p11=1/p22=0 from regime 1 (seed 3): one step to 0, then stay 0.
        _, regimes = bne.gen_environment_b(30, 0.01, 0.10, 1.0, 0.0, 3)
        assert regimes[0] == 1
        assert np.all(regimes[1:] == 0)
        # mirror p11=0/p22=1 from regime 0 (seed 1): one step to 1, then 1.
        _, regimes2 = bne.gen_environment_b(30, 0.01, 0.10, 0.0, 1.0, 1)
        assert regimes2[0] == 0
        assert np.all(regimes2[1:] == 1)

    def test_manual_reproduction_seed_offset_one(self):
        # pins default_rng(seed + 1) and the call order: choice, then one
        # random() per transition, then standard_normal(n) for the returns.
        n, low, high, p11, p22, seed = 50, 0.01, 0.10, 0.9, 0.9, 3
        rng = np.random.default_rng(seed + 1)
        regimes = np.zeros(n, dtype=int)
        current = rng.choice([0, 1], p=[0.5, 0.5])
        regimes[0] = current
        for t in range(1, n):
            if current == 0:
                current = 0 if rng.random() < p11 else 1
            else:
                current = 1 if rng.random() < p22 else 0
            regimes[t] = current
        vol = np.where(regimes == 0, low, high)
        innovations = rng.standard_normal(n)
        expected_returns = innovations * vol

        returns, got_regimes = bne.gen_environment_b(
            n, low, high, p11, p22, seed)
        assert np.array_equal(got_regimes, regimes)
        assert np.array_equal(returns, expected_returns)


# ---------------------------------------------------------------------------
# gen_environment_c
# ---------------------------------------------------------------------------


class TestEnvCEdges2:
    def test_n_two_returns_and_negative_autocov(self):
        # n=2: one lag pair, autocov computed over it (pinned value).
        returns, u, autocov_1 = bne.gen_environment_c(2, -0.5, 0.01, 1)
        assert len(returns) == 2
        assert len(u) == 2
        assert autocov_1 == pytest.approx(-0.0007887795019539021)
        assert autocov_1 < 0

    def test_n_one_raises_nan_autocov_assertion(self):
        # CURRENT: n=1 makes lag1 NaN and the module asserts on it (n=0 is
        # an IndexError earlier at r[0]; n=1 gets this AssertionError).
        with pytest.raises(AssertionError, match="lag-1 autocovariance is NaN"):
            bne.gen_environment_c(1, -0.5, 0.01, 1)

    def test_theta_zero_autocov_is_sampling_noise(self):
        # theta=0 -> i.i.d. returns; the sample autocov is noise (~-2.3e-6
        # at n=2000) yet still negative, so the module's assertion holds.
        _, _, autocov_1 = bne.gen_environment_c(2000, 0.0, 0.01, 2)
        assert abs(autocov_1) < 1e-4
        assert autocov_1 < 0

    def test_positive_theta_raises_sign_assertion(self):
        # The friction placebo is theta<0 only: theta>0 flips the autocov
        # positive and the module's assertion fires (documents the sign
        # constraint rather than silently returning a positive-autocov "C").
        with pytest.raises(AssertionError, match="must be negative"):
            bne.gen_environment_c(2000, 0.5, 0.01, 2)