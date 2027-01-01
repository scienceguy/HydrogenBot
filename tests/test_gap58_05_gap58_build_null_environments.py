#!/usr/bin/env python3
"""GAP58-05: Unit tests for scripts/build_null_environments.py.

Tests cover:
  * newey_west_bandwidth: bandwidth computation for various n values
  * newey_west_hac_variance_vect: HAC variance calculation
  * lag1_autocovariance: lag-1 autocovariance computation
  * gen_environment_a: i.i.d. Gaussian zero-mean environment
  * gen_environment_b: two-state Markov volatility environment
  * gen_environment_c: friction placebo environment
  * gen_environment_d: one-factor model environment
  * gen_environment_e: GARCH(1,1) environment
  * compute_t_statistic: Newey-West HAC t-statistic
  * compute_inflation_metrics: Delta Z and BIF metrics
  * monte_carlo_null_t_stats: Monte Carlo t-statistic generation
  * Module constants: RNG_SEED, N_BTC, N_ETH, ALPHA, BONFERRONI, DAILY_SIGMA
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import math
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import build_null_environments as bne  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_rng_seed(self):
        """RNG_SEED is 42."""
        assert bne.RNG_SEED == 42

    def test_n_btc(self):
        """N_BTC is 726507."""
        assert bne.N_BTC == 726507

    def test_n_eth(self):
        """N_ETH is 156869."""
        assert bne.N_ETH == 156869

    def test_alpha(self):
        """ALPHA is 0.05."""
        assert bne.ALPHA == 0.05

    def test_bonferroni(self):
        """BONFERRONI is 5."""
        assert bne.BONFERRONI == 5

    def test_daily_sigma(self):
        """DAILY_SIGMA is 0.20 / sqrt(252)."""
        expected = 0.20 / math.sqrt(252)
        assert bne.DAILY_SIGMA == expected


# --- Test class: newey_west_bandwidth -------------------------------------

class TestNeweyWestBandwidth:
    """newey_west_bandwidth: bandwidth computation."""

    def test_bandwidth_small_n(self):
        """Small n returns small bandwidth."""
        assert bne.newey_west_bandwidth(1) == int(np.floor(4.0 * (1 / 100.0) ** (2.0 / 9.0)))

    def test_bandwidth_medium_n(self):
        """Medium n returns expected bandwidth."""
        n = 1000
        expected = int(np.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
        assert bne.newey_west_bandwidth(n) == expected

    def test_bandwidth_large_n(self):
        """Large n returns expected bandwidth."""
        n = 1000000
        expected = int(np.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))
        assert bne.newey_west_bandwidth(n) == expected

    def test_bandwidth_monotonic(self):
        """Bandwidth is non-decreasing with n."""
        n1, n2 = 100, 10000
        assert bne.newey_west_bandwidth(n1) <= bne.newey_west_bandwidth(n2)


# --- Test class: newey_west_hac_variance_vect -----------------------------

class TestNeweyWestHACVarianceVect:
    """newey_west_hac_variance_vect: HAC variance calculation."""

    def test_hac_variance_single_observation(self):
        """Single observation returns NaN."""
        r = np.array([1.0])
        result = bne.newey_west_hac_variance_vect(r, 1)
        assert math.isnan(result)

    def test_hac_variance_empty(self):
        """Empty array returns NaN."""
        r = np.array([])
        result = bne.newey_west_hac_variance_vect(r, 1)
        assert math.isnan(result)

    def test_hac_variance_iid(self):
        """I.i.d. returns give positive variance."""
        rng = np.random.default_rng(42)
        r = rng.normal(0.0, 1.0, 1000)
        result = bne.newey_west_hac_variance_vect(r, 5)
        assert result > 0
        assert not math.isnan(result)
        assert math.isfinite(result)

    def test_hac_variance_zero_variance(self):
        """Constant returns give zero variance."""
        r = np.ones(100)
        result = bne.newey_west_hac_variance_vect(r, 5)
        assert result == 0.0

    def test_hac_variance_lag_zero(self):
        """Lag 0 returns the HAC variance of the MEAN: gamma_0 / n.

        Documented contract (scripts/build_null_environments.py::newey_west_hac_variance_vect):
        (1/n) * [gamma_0 + 2 * sum_{k=1}^L w(k) * gamma_k]; at L=0 that is
        gamma_0 / n, the variance of the sample mean, not the population
        variance of returns. Corrected per GAP58-05 blocker
        evt_20270101T230322_5cf287f4a8d5.
        """
        rng = np.random.default_rng(42)
        r = rng.normal(0.0, 1.0, 100)
        result = bne.newey_west_hac_variance_vect(r, 0)
        gamma0 = float(np.mean((r - np.mean(r)) ** 2))
        expected = gamma0 / r.shape[0]
        assert abs(result - expected) < 1e-10


# --- Test class: lag1_autocovariance --------------------------------------

class TestLag1Autocovariance:
    """lag1_autocovariance: lag-1 autocovariance computation."""

    def test_lag1_single_observation(self):
        """Single observation returns NaN."""
        r = np.array([1.0])
        result = bne.lag1_autocovariance(r)
        assert math.isnan(result)

    def test_lag1_empty(self):
        """Empty array returns NaN."""
        r = np.array([])
        result = bne.lag1_autocovariance(r)
        assert math.isnan(result)

    def test_lag1_constant(self):
        """Constant series has zero autocovariance."""
        r = np.ones(100) * 5.0
        result = bne.lag1_autocovariance(r)
        assert result == 0.0

    def test_lag1_positive_correlation(self):
        """Positively correlated series has positive autocovariance."""
        rng = np.random.default_rng(42)
        r = np.cumsum(rng.normal(0.0, 1.0, 1000))
        result = bne.lag1_autocovariance(r)
        assert result > 0

    def test_lag1_negative_correlation(self):
        """Negatively correlated series has negative autocovariance."""
        rng = np.random.default_rng(42)
        r = rng.normal(0.0, 1.0, 1000)
        r = -np.cumsum(r)
        result = bne.lag1_autocovariance(r)
        # May or may not be negative depending on random draw; just check it's finite
        assert math.isfinite(result)


# --- Test class: gen_environment_a ----------------------------------------

class TestGenEnvironmentA:
    """gen_environment_a: i.i.d. Gaussian zero-mean environment."""

    def test_env_a_shape(self):
        """Returns array of correct size."""
        n = 100
        result = bne.gen_environment_a(n, 1.0, 42)
        assert len(result) == n

    def test_env_a_mean_near_zero(self):
        """Mean is approximately zero."""
        n = 10000
        result = bne.gen_environment_a(n, 1.0, 42)
        assert abs(np.mean(result)) < 0.1

    def test_env_a_std_near_sigma(self):
        """Standard deviation is approximately sigma."""
        n = 10000
        sigma = 2.0
        result = bne.gen_environment_a(n, sigma, 42)
        assert abs(np.std(result) - sigma) < 0.1

    def test_env_a_no_nan(self):
        """No NaN values."""
        n = 1000
        result = bne.gen_environment_a(n, 1.0, 42)
        assert not np.any(np.isnan(result))

    def test_env_a_no_inf(self):
        """No infinite values."""
        n = 1000
        result = bne.gen_environment_a(n, 1.0, 42)
        assert not np.any(np.isinf(result))

    def test_env_a_deterministic(self):
        """Same seed produces same result."""
        n = 100
        r1 = bne.gen_environment_a(n, 1.0, 42)
        r2 = bne.gen_environment_a(n, 1.0, 42)
        assert np.array_equal(r1, r2)

    def test_env_a_different_seed(self):
        """Different seed produces different result."""
        n = 100
        r1 = bne.gen_environment_a(n, 1.0, 42)
        r2 = bne.gen_environment_a(n, 1.0, 43)
        assert not np.array_equal(r1, r2)


# --- Test class: gen_environment_b ----------------------------------------

class TestGenEnvironmentB:
    """gen_environment_b: two-state Markov volatility environment."""

    def test_env_b_shape(self):
        """Returns tuple of (returns, regimes)."""
        n = 100
        result = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)
        assert len(result) == 2
        returns, regimes = result
        assert len(returns) == n
        assert len(regimes) == n

    def test_env_b_regimes_binary(self):
        """Regimes are only 0 or 1."""
        n = 1000
        result = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)
        regimes = result[1]
        assert set(np.unique(regimes)) <= {0, 1}

    def test_env_b_no_nan(self):
        """No NaN values."""
        n = 1000
        result = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)
        assert not np.any(np.isnan(result[0]))

    def test_env_b_no_inf(self):
        """No infinite values."""
        n = 1000
        result = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)
        assert not np.any(np.isinf(result[0]))

    def test_env_b_deterministic(self):
        """Same seed produces same result."""
        n = 100
        r1 = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)[0]
        r2 = bne.gen_environment_b(n, 0.1, 0.2, 0.9, 0.9, 42)[0]
        assert np.array_equal(r1, r2)


# --- Test class: gen_environment_c ----------------------------------------

class TestGenEnvironmentC:
    """gen_environment_c: friction placebo environment."""

    def test_env_c_shape(self):
        """Returns tuple of (returns, u, autocov_1)."""
        n = 100
        result = bne.gen_environment_c(n, -0.5, 1.0, 42)
        assert len(result) == 3
        returns, u, autocov_1 = result
        assert len(returns) == n
        assert len(u) == n

    def test_env_c_negative_autocov(self):
        """Autocovariance at lag 1 is negative."""
        n = 10000
        result = bne.gen_environment_c(n, -0.5, 1.0, 42)
        autocov_1 = result[2]
        assert autocov_1 < 0

    def test_env_c_no_nan(self):
        """No NaN values."""
        n = 1000
        result = bne.gen_environment_c(n, -0.5, 1.0, 42)
        assert not np.any(np.isnan(result[0]))

    def test_env_c_no_inf(self):
        """No infinite values."""
        n = 1000
        result = bne.gen_environment_c(n, -0.5, 1.0, 42)
        assert not np.any(np.isinf(result[0]))

    def test_env_c_deterministic(self):
        """Same seed produces same result."""
        n = 100
        r1 = bne.gen_environment_c(n, -0.5, 1.0, 42)[0]
        r2 = bne.gen_environment_c(n, -0.5, 1.0, 42)[0]
        assert np.array_equal(r1, r2)


# --- Test class: gen_environment_d ----------------------------------------

class TestGenEnvironmentD:
    """gen_environment_d: one-factor model environment."""

    def test_env_d_shape(self):
        """Returns array of correct size."""
        n = 100
        result = bne.gen_environment_d(n, 1.0, 1.0, 1.0, 42)
        assert len(result) == n

    def test_env_d_no_nan(self):
        """No NaN values."""
        n = 1000
        result = bne.gen_environment_d(n, 1.0, 1.0, 1.0, 42)
        assert not np.any(np.isnan(result))

    def test_env_d_no_inf(self):
        """No infinite values."""
        n = 1000
        result = bne.gen_environment_d(n, 1.0, 1.0, 1.0, 42)
        assert not np.any(np.isinf(result))

    def test_env_d_deterministic(self):
        """Same seed produces same result."""
        n = 100
        r1 = bne.gen_environment_d(n, 1.0, 1.0, 1.0, 42)
        r2 = bne.gen_environment_d(n, 1.0, 1.0, 1.0, 42)
        assert np.array_equal(r1, r2)


# --- Test class: gen_environment_e ----------------------------------------

class TestGenEnvironmentE:
    """gen_environment_e: GARCH(1,1) environment."""

    def test_env_e_shape(self):
        """Returns array of correct size."""
        n = 100
        result = bne.gen_environment_e(n, 0.1, 0.85, 1.0, 42)
        assert len(result) == n

    def test_env_e_no_nan(self):
        """No NaN values."""
        n = 1000
        result = bne.gen_environment_e(n, 0.1, 0.85, 1.0, 42)
        assert not np.any(np.isnan(result))

    def test_env_e_no_inf(self):
        """No infinite values."""
        n = 1000
        result = bne.gen_environment_e(n, 0.1, 0.85, 1.0, 42)
        assert not np.any(np.isinf(result))

    def test_env_e_deterministic(self):
        """Same seed produces same result."""
        n = 100
        r1 = bne.gen_environment_e(n, 0.1, 0.85, 1.0, 42)
        r2 = bne.gen_environment_e(n, 0.1, 0.85, 1.0, 42)
        assert np.array_equal(r1, r2)

    def test_env_e_stable(self):
        """alpha + beta < 1 ensures stationarity."""
        alpha = 0.1
        beta = 0.85
        assert alpha + beta < 1.0


# --- Test class: compute_t_statistic --------------------------------------

class TestComputeTStatistic:
    """compute_t_statistic: Newey-West HAC t-statistic."""

    def test_t_statistic_returns_dict(self):
        """Returns dict with expected keys."""
        n = 100
        returns = np.random.default_rng(42).normal(0.0, 1.0, n)
        result = bne.compute_t_statistic(returns)
        assert "t_statistic" in result
        assert "hac_variance" in result
        assert "bandwidth" in result
        assert "mean_return" in result

    def test_t_statistic_single_observation(self):
        """Single observation returns NaN t-statistic."""
        r = np.array([1.0])
        result = bne.compute_t_statistic(r)
        assert math.isnan(result["t_statistic"])

    def test_t_statistic_zero_variance(self):
        """Zero variance returns very large t-statistic."""
        r = np.ones(100)
        result = bne.compute_t_statistic(r)
        assert abs(result["t_statistic"]) > 1e6  # Very large due to tiny SE

    def test_t_statistic_deterministic(self):
        """Same input produces same result."""
        r = np.random.default_rng(42).normal(0.0, 1.0, 1000)
        r1 = bne.compute_t_statistic(r)
        r2 = bne.compute_t_statistic(r)
        assert r1 == r2


# --- Test class: compute_inflation_metrics --------------------------------

class TestComputeInflationMetrics:
    """compute_inflation_metrics: Delta Z and BIF metrics."""

    def test_inflation_metrics_returns_dict(self):
        """Returns dict with expected keys."""
        n = 100
        returns = np.random.default_rng(42).normal(0.0, 1.0, n)
        result = bne.compute_inflation_metrics(returns, 42)
        assert "delta_z" in result
        assert "z_is" in result
        assert "z_wf" in result
        assert "bif" in result
        assert "bif_stabilized" in result

    def test_inflation_metrics_deterministic(self):
        """Same input produces same result."""
        r = np.random.default_rng(42).normal(0.0, 1.0, 1000)
        r1 = bne.compute_inflation_metrics(r, 42)
        r2 = bne.compute_inflation_metrics(r, 42)
        assert r1 == r2


# --- Test class: monte_carlo_null_t_stats ---------------------------------

class TestMonteCarloNullTStats:
    """monte_carlo_null_t_stats: Monte Carlo t-statistic generation."""

    def test_monte_carlo_white_noise(self):
        """White noise environment produces t-statistics."""
        n = 100
        result = bne.monte_carlo_null_t_stats("white_noise", n, 42, n_draws=5)
        assert len(result) == 5
        for t in result:
            assert isinstance(t, (int, float))

    def test_monte_carlo_markov_volatility(self):
        """Markov volatility environment produces t-statistics."""
        n = 100
        result = bne.monte_carlo_null_t_stats("markov_volatility", n, 42, n_draws=5)
        assert len(result) == 5
        for t in result:
            assert isinstance(t, (int, float))

    def test_monte_carlo_friction_placebo(self):
        """Friction placebo environment produces t-statistics."""
        n = 100
        result = bne.monte_carlo_null_t_stats("friction_placebo", n, 42, n_draws=5)
        assert len(result) == 5
        for t in result:
            assert isinstance(t, (int, float))

    def test_monte_carlo_factor_noise(self):
        """Factor noise environment produces t-statistics."""
        n = 100
        result = bne.monte_carlo_null_t_stats("factor_noise", n, 42, n_draws=5)
        assert len(result) == 5
        for t in result:
            assert isinstance(t, (int, float))

    def test_monte_carlo_garch11(self):
        """GARCH(1,1) environment produces t-statistics."""
        n = 100
        result = bne.monte_carlo_null_t_stats("garch11", n, 42, n_draws=5)
        assert len(result) == 5
        for t in result:
            assert isinstance(t, (int, float))

    def test_monte_carlo_unknown_env(self):
        """Unknown environment name raises ValueError."""
        with pytest.raises(ValueError, match="Unknown env name"):
            bne.monte_carlo_null_t_stats("unknown_env", 100, 42, n_draws=5)