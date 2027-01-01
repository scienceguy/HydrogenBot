#!/usr/bin/env python3
"""GAP100-18: scripts/build_null_environments.py - extended edge coverage.

Extends tests/test_gap58_05_gap58_build_null_environments.py (basics) with the
edges it leaves open: n=0, exact bandwidth values/floor/type, exact manual HAC
values, the L >= n-1 negative-variance defect, n=2 and NaN input, exact lag1
values, gen_environment_a n=0/sigma=0/manual reproduction/dtype,
gen_environment_b absorbing/alternating regimes and per-regime vol,
gen_environment_c exact reconstruction and n=0.

Pure/mocked: numpy only, no file/network/keys/services.

DOCUMENTED GAP (strict xfail, kept failing): newey_west_hac_variance_vect
returns a NEGATIVE "variance" when L >= n-1 because the Bartlett weights use
L+1 instead of being truncated to the available lags (max_k = min(L, n-1));
e.g. -2.69 for L=1000/n=6 and -0.0833 for L=5/n=2. compute_t_statistic masks
it with max(var, 1e-30). If this test XPASSes the gap is closed - drop the
marker and keep the assertion as the contract.

DRY-only: no production edits.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "build_null_environments.py"
SPEC = importlib.util.spec_from_file_location("bne_gap100_18", SCRIPT)
bne = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bne)


def _manual_hac(r: np.ndarray, L: int) -> float:
    """Independent reference: capped lags max_k=min(L,n-1), Bartlett 1-k/(L+1)."""
    n = r.shape[0]
    if n <= 1:
        return float("nan")
    rc = r - np.mean(r)
    max_k = min(L, n - 1)
    gammas = [float(np.mean(rc ** 2))]
    for k in range(1, max_k + 1):
        gammas.append(float(np.mean(rc[:n - k] * rc[k:])))
    weights = [1.0 - k / (L + 1.0) for k in range(1, len(gammas))]
    return (gammas[0] + 2.0 * sum(w * g for w, g in zip(weights, gammas[1:]))) / n


# ---------------------------------------------------------------------------
# newey_west_bandwidth
# ---------------------------------------------------------------------------


class TestBandwidthEdges:
    def test_zero_n_returns_zero_int(self):
        assert bne.newey_west_bandwidth(0) == 0
        assert isinstance(bne.newey_west_bandwidth(0), int)

    def test_exact_values_and_floor(self):
        # floor semantics: 4*(n/100)^(2/9) is fractional for these n
        assert bne.newey_west_bandwidth(2) == 1
        assert bne.newey_west_bandwidth(100) == 4
        assert bne.newey_west_bandwidth(10000) == 11
        assert isinstance(bne.newey_west_bandwidth(10000), int)

    def test_monotonic_including_zero(self):
        ns = [0, 1, 2, 10, 100, 1000, 10000, 1000000]
        bw = [bne.newey_west_bandwidth(n) for n in ns]
        assert all(a <= b for a, b in zip(bw, bw[1:]))


# ---------------------------------------------------------------------------
# newey_west_hac_variance_vect
# ---------------------------------------------------------------------------


class TestHACVarianceEdges:
    def test_exact_matches_independent_reference(self):
        r = np.array([0.5, -0.3, 0.8, 0.1, -0.6, 0.4])
        assert bne.newey_west_hac_variance_vect(r, 2) == pytest.approx(
            _manual_hac(r, 2))
        assert bne.newey_west_hac_variance_vect(r, 2) == pytest.approx(
            0.0031388888888888807)

    def test_n_two_l_zero_equals_population_variance_over_n(self):
        r = np.array([1.0, 3.0])
        expected = float(np.mean((r - np.mean(r)) ** 2)) / 2.0
        assert bne.newey_west_hac_variance_vect(r, 0) == pytest.approx(expected)

    def test_nan_input_propagates_current_behavior(self):
        # CURRENT BEHAVIOR (pinned, not a desired contract): no validation,
        # a NaN input yields NaN instead of a clear refusal.
        result = bne.newey_west_hac_variance_vect(
            np.array([1.0, np.nan, 3.0]), 2)
        assert math.isnan(result)

    @pytest.mark.xfail(strict=True, reason=(
        "GAP: with L >= n-1 the Bartlett weights use L+1 instead of being "
        "truncated to max_k = min(L, n-1), so the weighted sum can go "
        "negative and the HAC 'variance' is invalid (-2.69 for L=1000/n=6, "
        "-0.0833 for L=5/n=2); compute_t_statistic masks it with "
        "max(var, 1e-30). Strict: XPASS fails until the marker is dropped "
        "and this becomes the contract."))
    def test_hac_variance_non_negative_when_l_ge_n_minus_one(self):
        # GAP: with L >= n-1 the Bartlett weights use L+1 instead of being
        # truncated to max_k = min(L, n-1), so the weighted sum can go
        # negative and the "variance" is invalid (compute_t_statistic masks
        # it with max(var, 1e-30)). Strict: XPASS fails until the marker is
        # dropped and this becomes the contract.
        r = np.arange(1.0, 7.0)
        result = bne.newey_west_hac_variance_vect(r, 1000)
        assert result >= 0.0, f"negative HAC variance: {result}"


# ---------------------------------------------------------------------------
# lag1_autocovariance
# ---------------------------------------------------------------------------


class TestLag1Edges:
    def test_exact_known_series(self):
        # mean 2.5; pairs (-1.5*-0.5, -0.5*0.5, 0.5*1.5) / 3
        assert bne.lag1_autocovariance(np.array([1.0, 2.0, 3.0, 4.0])) == pytest.approx(
            0.4166666666666667)

    def test_n_two_exact(self):
        assert bne.lag1_autocovariance(np.array([1.0, 3.0])) == pytest.approx(-1.0)

    def test_n_zero_nan(self):
        assert math.isnan(bne.lag1_autocovariance(np.array([])))


# ---------------------------------------------------------------------------
# gen_environment_a
# ---------------------------------------------------------------------------


class TestEnvAExtended:
    def test_n_zero_returns_empty(self):
        result = bne.gen_environment_a(0, 1.0, 1)
        assert len(result) == 0

    def test_sigma_zero_is_all_zeros(self):
        result = bne.gen_environment_a(5, 0.0, 1)
        assert np.array_equal(result, np.zeros(5))

    def test_exact_manual_reproduction_seed_offset_zero(self):
        # pins default_rng(seed + 0).normal(0, sigma, n)
        n, sigma, seed = 20, 2.0, 1
        manual = np.random.default_rng(seed).normal(0.0, sigma, n)
        assert np.array_equal(bne.gen_environment_a(n, sigma, seed), manual)

    def test_dtype_float64(self):
        assert bne.gen_environment_a(10, 1.0, 1).dtype == np.float64


# ---------------------------------------------------------------------------
# gen_environment_b
# ---------------------------------------------------------------------------


class TestEnvBExtended:
    def test_absorbing_regimes_constant(self):
        # p11=p22=1.0: the chain never leaves its starting regime
        returns, regimes = bne.gen_environment_b(500, 0.01, 0.10, 1.0, 1.0, 3)
        assert np.all(regimes == regimes[0])
        vol = 0.01 if regimes[0] == 0 else 0.10
        assert float(np.std(returns)) == pytest.approx(vol, rel=0.1)

    def test_alternating_regimes(self):
        # p11=p22=0.0: deterministic alternation from the starting regime
        returns, regimes = bne.gen_environment_b(200, 0.01, 0.10, 0.0, 0.0, 3)
        assert np.all(regimes[1:] != regimes[:-1])
        assert len(returns) == 200

    def test_per_regime_volatility_scaling(self):
        returns, regimes = bne.gen_environment_b(
            20000, 0.01, 0.10, 0.9, 0.9, 3)
        assert float(np.std(returns[regimes == 0])) == pytest.approx(
            0.01, rel=0.05)
        assert float(np.std(returns[regimes == 1])) == pytest.approx(
            0.10, rel=0.05)

    def test_n_zero_raises_indexerror_current_behavior(self):
        # CURRENT BEHAVIOR (pinned, not a desired contract): no n validation;
        # regimes[0] assignment raises IndexError for empty input.
        with pytest.raises(IndexError):
            bne.gen_environment_b(0, 0.01, 0.10, 0.9, 0.9, 3)

    def test_different_seed_differs(self):
        r1 = bne.gen_environment_b(100, 0.01, 0.10, 0.9, 0.9, 3)[0]
        r2 = bne.gen_environment_b(100, 0.01, 0.10, 0.9, 0.9, 4)[0]
        assert not np.array_equal(r1, r2)


# ---------------------------------------------------------------------------
# gen_environment_c
# ---------------------------------------------------------------------------


class TestEnvCExtended:
    def test_exact_reconstruction_seed_offset_two(self):
        n, theta, sigma, seed = 500, -0.5, 0.01, 7
        u = sigma * np.random.default_rng(seed + 2).standard_normal(n)
        r = np.zeros(n)
        r[0] = u[0]
        r[1:] = u[1:] + theta * u[:-1]
        returns, u_out, autocov_1 = bne.gen_environment_c(n, theta, sigma, seed)
        assert np.array_equal(returns, r)
        assert np.array_equal(u_out, u)
        assert autocov_1 == pytest.approx(bne.lag1_autocovariance(r))
        assert autocov_1 < 0

    def test_autocov_matches_lag1_helper(self):
        returns, _, autocov_1 = bne.gen_environment_c(2000, -0.5, 0.01, 11)
        assert autocov_1 == pytest.approx(bne.lag1_autocovariance(returns))
        assert autocov_1 < 0

    def test_n_zero_raises_indexerror_current_behavior(self):
        # CURRENT BEHAVIOR (pinned, not a desired contract): no n validation;
        # r[0] assignment raises IndexError for empty input.
        with pytest.raises(IndexError):
            bne.gen_environment_c(0, -0.5, 0.01, 1)

    def test_theta_minus_one_also_negative_autocov(self):
        _, _, autocov_1 = bne.gen_environment_c(20000, -1.0, 0.01, 5)
        assert autocov_1 < 0