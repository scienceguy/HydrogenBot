#!/usr/bin/env python3
"""
Build null environments for T17-08 falsification audit.

Generates five Gaussian/MARKOV/friction/factor/GARCH environments
and computes test statistics with Newey-West HAC correction.

The Monte Carlo null distribution uses a fixed seed (42) so results
are reproducible by any reader.
"""

import numpy as np
import json
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants & recorded parameters
# ---------------------------------------------------------------------------

RNG_SEED = 42  # recorded RNG seed; change only with explicit audit trail
N_BTC = 726_507  # number of samples (KXBTC15M)
N_ETH = 156_869  # number of samples (KXETH15M)
ALPHA = 0.05     # nominal significance level
BONFERRONI = 5   # number of environments (Bonferroni correction)

# Daily sigma from annual vol 0.20
DAILY_SIGMA = 0.20 / np.sqrt(252)

# ---------------------------------------------------------------------------
# Newey-West HAC bandwidth: L_n = floor(4 * (n/100)^(2/9))
# ---------------------------------------------------------------------------

def newey_west_bandwidth(n: int) -> int:
    return int(np.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))


# ---------------------------------------------------------------------------
# Vectorized Newey-West HAC variance with Bartlett kernel
# ---------------------------------------------------------------------------

def newey_west_hac_variance_vect(r: np.ndarray, L: int) -> float:
    """Newey-West HAC variance with Bartlett kernel.

    Returns the HAC variance of the mean of returns r.
    Formula: (1/n) * [gamma_0 + 2 * sum_{k=1}^L w(k) * gamma_k]
    where w(k) = 1 - k/(L+1) is the Bartlett kernel and gamma_k is the
    sample autocovariance at lag k.
    """
    n = r.shape[0]
    if n <= 1:
        return float("nan")

    r_c = r - np.mean(r)

    # Sample autocovariances gamma_0, ..., gamma_L
    max_k = min(L, n - 1)
    gammas = np.zeros(max_k + 1)
    gammas[0] = float(np.mean(r_c ** 2))
    for k in range(1, max_k + 1):
        gammas[k] = float(np.mean(r_c[:n-k] * r_c[k:]))

    # Bartlett kernel weights: w(k) = 1 - k/(L+1) for k = 1, ..., min(L, max_k)
    n_gammas = len(gammas) - 1  # number of lag autocovariances (excl gamma_0)
    k_vals = np.arange(1, n_gammas + 1)
    weights = 1.0 - k_vals / (L + 1.0)

    # Weighted sum of autocovariances (only up to available gammas)
    n_weights = min(len(weights), n_gammas)
    weighted_sum = float(np.sum(weights[:n_weights] * gammas[1:1+n_weights]))

    # HAC variance
    nw_var = (gammas[0] + 2.0 * weighted_sum) / n

    return float(nw_var)


# ---------------------------------------------------------------------------
# Lag-1 autocovariance
# ---------------------------------------------------------------------------

def lag1_autocovariance(r: np.ndarray) -> float:
    n = r.shape[0]
    if n <= 1:
        return float("nan")
    mean_r = float(np.mean(r))
    return float(np.mean((r[:-1] - mean_r) * (r[1:] - mean_r)))


# ---------------------------------------------------------------------------
# Environment generators
# ---------------------------------------------------------------------------

def gen_environment_a(n: int, daily_sigma: float, seed: int) -> np.ndarray:
    """Environment A: i.i.d. Gaussian zero-mean."""
    rng = np.random.default_rng(seed + 0)
    returns = rng.normal(0.0, daily_sigma, n)
    assert not np.any(np.isnan(returns)), "ENV-A: returns contain NaN"
    assert not np.any(np.isinf(returns)), "ENV-A: returns contain inf"
    assert np.isfinite(returns).all(), "ENV-A: returns not finite"
    return returns


def gen_environment_b(n: int, low_vol: float, high_vol: float,
                       p11: float, p22: float, seed: int) -> tuple:
    """Environment B: two-state Markov volatility with zero conditional mean."""
    rng = np.random.default_rng(seed + 1)

    # Generate Markov regime chain
    regimes = np.zeros(n, dtype=int)
    current = rng.choice([0, 1], p=[0.5, 0.5])
    regimes[0] = current
    for t in range(1, n):
        if current == 0:
            current = 0 if rng.random() < p11 else 1
        else:
            current = 1 if rng.random() < p22 else 0
        regimes[t] = current

    # Assign volatility per regime, then draw all returns at once
    vol = np.where(regimes == 0, low_vol, high_vol)
    innovations = rng.standard_normal(n)
    returns = innovations * vol

    assert not np.any(np.isnan(returns)), "ENV-B: returns contain NaN"
    assert not np.any(np.isinf(returns)), "ENV-B: returns contain inf"
    assert np.isfinite(returns).all(), "ENV-B: returns not finite"
    return returns, regimes


def gen_environment_c(n: int, theta: float, sigma_eps: float, seed: int) -> tuple:
    """Environment C: friction placebo.

    Latent efficient return: u_t = sigma_eps * eps_t (martingale-difference)
    Observed return:       r_t = u_t + theta * u_{t-1}
    """
    rng = np.random.default_rng(seed + 2)

    u = sigma_eps * rng.standard_normal(n)

    r = np.zeros(n)
    r[0] = u[0]
    r[1:] = u[1:] + theta * u[:-1]

    # defect (b): lag-1 autocovariance must be NEGATIVE
    autocov_1 = lag1_autocovariance(r)
    assert not np.isnan(autocov_1), "ENV-C: lag-1 autocovariance is NaN"
    assert autocov_1 < 0, (
        f"ENV-C: lag-1 autocovariance must be negative, got {autocov_1} >= 0"
    )

    # defect (a): no NaN, finite end-to-end
    assert not np.any(np.isnan(r)), "ENV-C: returns contain NaN"
    assert not np.any(np.isinf(r)), "ENV-C: returns contain inf"
    assert np.isfinite(r).all(), "ENV-C: returns not finite"

    return r, u, autocov_1


def gen_environment_d(n: int, beta: float, factor_vol: float,
                       idio_vol: float, seed: int) -> np.ndarray:
    """Environment D: one mean-zero factor plus idiosyncratic noise."""
    rng = np.random.default_rng(seed + 3)

    factor = rng.normal(0.0, factor_vol, n)
    idio = rng.normal(0.0, idio_vol, n)
    returns = beta * factor + idio

    assert not np.any(np.isnan(returns)), "ENV-D: returns contain NaN"
    assert not np.any(np.isinf(returns)), "ENV-D: returns contain inf"
    assert np.isfinite(returns).all(), "ENV-D: returns not finite"
    return returns


def gen_environment_e(n: int, alpha: float, beta_garch: float,
                       target_daily_variance: float, seed: int) -> np.ndarray:
    """Environment E: GARCH(1,1) with zero conditional mean.

    sigma_t^2 = omega + alpha * r_{t-1}^2 + beta * sigma_{t-1}^2
    omega = target_daily_variance * (1 - alpha - beta)
    r_t = sigma_t * eps_t  (zero conditional mean)
    """
    omega = target_daily_variance * (1.0 - alpha - beta_garch)

    rng = np.random.default_rng(seed + 4)

    r = np.zeros(n)
    sigma2 = np.zeros(n)
    sigma2[0] = target_daily_variance

    innovations = rng.standard_normal(n)

    for t in range(n):
        r[t] = np.sqrt(max(sigma2[t], 0.0)) * innovations[t]
        if t + 1 < n:
            sigma2[t + 1] = omega + alpha * r[t] ** 2 + beta_garch * sigma2[t]

    assert not np.any(np.isnan(r)), "ENV-E: returns contain NaN"
    assert not np.any(np.isinf(r)), "ENV-E: returns contain inf"
    assert np.isfinite(r).all(), "ENV-E: returns not finite"
    return r


# ---------------------------------------------------------------------------
# Test statistic: Newey-West HAC t-statistic of the mean return
# ---------------------------------------------------------------------------

def compute_t_statistic(returns: np.ndarray) -> dict:
    n = len(returns)
    L = newey_west_bandwidth(n)
    var_hac = newey_west_hac_variance_vect(returns, L)
    mean_ret = float(np.mean(returns))
    se_hac = np.sqrt(max(var_hac, 1e-30))
    t_stat = mean_ret / se_hac if se_hac > 0 else float("nan")
    return {
        "t_statistic": t_stat,
        "hac_variance": var_hac,
        "bandwidth": L,
        "mean_return": mean_ret,
    }


# ---------------------------------------------------------------------------
# Inflation metrics: Delta Z and BIF^stab_tau
# ---------------------------------------------------------------------------

def compute_inflation_metrics(returns: np.ndarray, seed: int) -> dict:
    n = len(returns)
    split_idx = n // 2  # 50/50 split

    is_returns = returns[:split_idx]
    wf_returns = returns[split_idx:]

    n_is = len(is_returns)
    n_wf = len(wf_returns)
    mean_is = float(np.mean(is_returns))
    std_is = float(np.std(is_returns, ddof=1)) if n_is > 1 else 0.0
    z_is = mean_is / (std_is / np.sqrt(n_is)) if std_is > 0 else 0.0

    mean_wf = float(np.mean(wf_returns))
    std_wf = float(np.std(wf_returns, ddof=1)) if n_wf > 1 else 0.0
    z_wf = mean_wf / (std_wf / np.sqrt(n_wf)) if std_wf > 0 else 0.0

    # Delta Z = Z*_IS - Z*_WF
    delta_z = z_is - z_wf

    # BIF^stab_tau: ratio with denominator floored at tau = 0.5
    # BIF = Delta Z / max(|Z_WF|, tau)  where tau = 0.5
    bif = delta_z / max(abs(z_wf), 0.5)

    return {
        "delta_z": delta_z,
        "z_is": z_is,
        "z_wf": z_wf,
        "bif": bif,
        "bif_stabilized": bif,
    }


# ---------------------------------------------------------------------------
# Monte Carlo null: vectorized t-statistic generation
# ---------------------------------------------------------------------------

def monte_carlo_null_t_stats(env_name: str, n: int, seed: int,
                              n_draws: int = 10) -> list:
    """Generate n_draws Monte Carlo t-statistics from the given environment.

    Uses a fixed seed derivation for reproducibility.
    Returns list of t-statistics (may contain NaN).
    """
    mc_t_stats = []
    for i in range(n_draws):
        draw_seed = seed * 1000000 + i + 1
        if env_name == "white_noise":
            returns = gen_environment_a(n, DAILY_SIGMA, draw_seed % 1000000 + 1)
        elif env_name == "markov_volatility":
            returns, _ = gen_environment_b(
                n, 0.10, 3.0 * 0.10, 0.98, 0.98, draw_seed % 1000000 + 1,
            )
        elif env_name == "friction_placebo":
            returns, _, _ = gen_environment_c(
                n, -0.5, DAILY_SIGMA, draw_seed % 1000000 + 1,
            )
        elif env_name == "factor_noise":
            returns = gen_environment_d(
                n, 1.0, DAILY_SIGMA, 0.10 / np.sqrt(252),
                draw_seed % 1000000 + 1,
            )
        elif env_name == "garch11":
            returns = gen_environment_e(
                n, 0.10, 0.85, DAILY_SIGMA ** 2,
                draw_seed % 1000000 + 1,
            )
        else:
            raise ValueError(f"Unknown env name: {env_name}")

        stat = compute_t_statistic(returns)
        mc_t_stats.append(stat["t_statistic"])
    return mc_t_stats


# ---------------------------------------------------------------------------
# Main: build and test all five environments
# ---------------------------------------------------------------------------

def main():
    output_dir = Path("scripts")
    output_dir.mkdir(parents=True, exist_ok=True)

    t0_total = time.time()

    manifest = {
        "seed": RNG_SEED,
        "n_environments": 5,
        "total_samples": {"BTC": N_BTC, "ETH": N_ETH},
        "environments": {},
    }

    # ---- Environment A: white noise ----
    t0 = time.time()
    returns_a = gen_environment_a(N_BTC, DAILY_SIGMA, RNG_SEED)
    stat_a = compute_t_statistic(returns_a)
    L_a = newey_west_bandwidth(N_BTC)
    infl_a = compute_inflation_metrics(returns_a, RNG_SEED)
    autocov_a = float(lag1_autocovariance(returns_a))
    t_elapsed = time.time() - t0
    print(f"  ENV-A: {t_elapsed:.1f}s (t_stat={stat_a['t_statistic']:.4f})")

    # Monte Carlo null for environment A
    mc_t_a = monte_carlo_null_t_stats("white_noise", N_BTC, RNG_SEED, n_draws=10)
    mc_t_a_valid = [t for t in mc_t_a if not (isinstance(t, float) and np.isnan(t))]
    bonf_threshold = 1.0 - ALPHA / BONFERRONI  # 0.99
    if mc_t_a_valid:
        q_idx = int(np.ceil(bonf_threshold * len(mc_t_a_valid))) - 1
        q_idx = max(0, min(q_idx, len(mc_t_a_valid) - 1))
        null_quantile_a = sorted(mc_t_a_valid)[q_idx]
    else:
        null_quantile_a = float("nan")

    observed_t_a = stat_a["t_statistic"]
    falsified_a = observed_t_a > null_quantile_a if not np.isnan(null_quantile_a) else False
    verdict_a = "FALSIFIED" if falsified_a else "SURVIVED"

    env_a_res = {
        "name": "white_noise",
        "n": N_BTC,
        "daily_sigma": float(DAILY_SIGMA),
        "t_statistic": observed_t_a,
        "hac_variance": stat_a["hac_variance"],
        "newey_west_bandwidth": L_a,
        "mean_return": stat_a["mean_return"],
        "monte_carlo_null_quantile": null_quantile_a,
        "mc_draws": len(mc_t_a),
        "verdict": verdict_a,
        "inflation_metrics": infl_a,
        "lag1_autocovariance": autocov_a,
    }

    # ---- Environment B: Markov volatility ----
    t0 = time.time()
    returns_b, regimes_b = gen_environment_b(
        N_BTC, low_vol=0.10, high_vol=3.0 * 0.10, p11=0.98, p22=0.98,
        seed=RNG_SEED,
    )
    stat_b = compute_t_statistic(returns_b)
    L_b = newey_west_bandwidth(N_BTC)
    infl_b = compute_inflation_metrics(returns_b, RNG_SEED)
    autocov_b = float(lag1_autocovariance(returns_b))
    t_elapsed = time.time() - t0
    print(f"  ENV-B: {t_elapsed:.1f}s (t_stat={stat_b['t_statistic']:.4f})")

    mc_t_b = monte_carlo_null_t_stats("markov_volatility", N_BTC, RNG_SEED, n_draws=10)
    mc_t_b_valid = [t for t in mc_t_b if not (isinstance(t, float) and np.isnan(t))]
    if mc_t_b_valid:
        q_idx = int(np.ceil(bonf_threshold * len(mc_t_b_valid))) - 1
        q_idx = max(0, min(q_idx, len(mc_t_b_valid) - 1))
        null_quantile_b = sorted(mc_t_b_valid)[q_idx]
    else:
        null_quantile_b = float("nan")

    observed_t_b = stat_b["t_statistic"]
    falsified_b = observed_t_b > null_quantile_b if not np.isnan(null_quantile_b) else False
    verdict_b = "FALSIFIED" if falsified_b else "SURVIVED"

    env_b_res = {
        "name": "markov_volatility",
        "n": N_BTC,
        "low_regime_vol": 0.10,
        "high_regime_vol": 3.0 * 0.10,
        "p11": 0.98,
        "p22": 0.98,
        "t_statistic": observed_t_b,
        "hac_variance": stat_b["hac_variance"],
        "newey_west_bandwidth": L_b,
        "mean_return": stat_b["mean_return"],
        "monte_carlo_null_quantile": null_quantile_b,
        "mc_draws": len(mc_t_b),
        "verdict": verdict_b,
        "inflation_metrics": infl_b,
        "lag1_autocovariance": autocov_b,
    }

    # ---- Environment C: friction placebo ----
    t0 = time.time()
    returns_c, u_c, autocov_1_c = gen_environment_c(
        N_BTC, theta=-0.5, sigma_eps=DAILY_SIGMA, seed=RNG_SEED,
    )
    stat_c = compute_t_statistic(returns_c)
    L_c = newey_west_bandwidth(N_BTC)
    infl_c = compute_inflation_metrics(returns_c, RNG_SEED)
    t_elapsed = time.time() - t0
    print(f"  ENV-C: {t_elapsed:.1f}s (t_stat={stat_c['t_statistic']:.4f})")

    mc_t_c = monte_carlo_null_t_stats("friction_placebo", N_BTC, RNG_SEED, n_draws=10)
    mc_t_c_valid = [t for t in mc_t_c if not (isinstance(t, float) and np.isnan(t))]
    if mc_t_c_valid:
        q_idx = int(np.ceil(bonf_threshold * len(mc_t_c_valid))) - 1
        q_idx = max(0, min(q_idx, len(mc_t_c_valid) - 1))
        null_quantile_c = sorted(mc_t_c_valid)[q_idx]
    else:
        null_quantile_c = float("nan")

    observed_t_c = stat_c["t_statistic"]
    falsified_c = observed_t_c > null_quantile_c if not np.isnan(null_quantile_c) else False
    verdict_c = "FALSIFIED" if falsified_c else "SURVIVED"

    env_c_res = {
        "name": "friction_placebo",
        "n": N_BTC,
        "theta": -0.5,
        "sigma_eps": float(DAILY_SIGMA),
        "t_statistic": observed_t_c,
        "hac_variance": stat_c["hac_variance"],
        "newey_west_bandwidth": L_c,
        "mean_return": stat_c["mean_return"],
        "monte_carlo_null_quantile": null_quantile_c,
        "mc_draws": len(mc_t_c),
        "verdict": verdict_c,
        "inflation_metrics": infl_c,
        "lag1_autocovariance": autocov_1_c,
    }

    # ---- Environment D: factor plus noise ----
    t0 = time.time()
    returns_d = gen_environment_d(
        N_BTC, beta=1.0, factor_vol=DAILY_SIGMA, idio_vol=0.10 / np.sqrt(252),
        seed=RNG_SEED,
    )
    stat_d = compute_t_statistic(returns_d)
    L_d = newey_west_bandwidth(N_BTC)
    infl_d = compute_inflation_metrics(returns_d, RNG_SEED)
    autocov_d = float(lag1_autocovariance(returns_d))
    t_elapsed = time.time() - t0
    print(f"  ENV-D: {t_elapsed:.1f}s (t_stat={stat_d['t_statistic']:.4f})")

    mc_t_d = monte_carlo_null_t_stats("factor_noise", N_BTC, RNG_SEED, n_draws=10)
    mc_t_d_valid = [t for t in mc_t_d if not (isinstance(t, float) and np.isnan(t))]
    if mc_t_d_valid:
        q_idx = int(np.ceil(bonf_threshold * len(mc_t_d_valid))) - 1
        q_idx = max(0, min(q_idx, len(mc_t_d_valid) - 1))
        null_quantile_d = sorted(mc_t_d_valid)[q_idx]
    else:
        null_quantile_d = float("nan")

    observed_t_d = stat_d["t_statistic"]
    falsified_d = observed_t_d > null_quantile_d if not np.isnan(null_quantile_d) else False
    verdict_d = "FALSIFIED" if falsified_d else "SURVIVED"

    env_d_res = {
        "name": "factor_noise",
        "n": N_BTC,
        "beta": 1.0,
        "factor_vol": float(DAILY_SIGMA),
        "idio_vol": float(0.10 / np.sqrt(252)),
        "t_statistic": observed_t_d,
        "hac_variance": stat_d["hac_variance"],
        "newey_west_bandwidth": L_d,
        "mean_return": stat_d["mean_return"],
        "monte_carlo_null_quantile": null_quantile_d,
        "mc_draws": len(mc_t_d),
        "verdict": verdict_d,
        "inflation_metrics": infl_d,
        "lag1_autocovariance": autocov_d,
    }

    # ---- Environment E: GARCH(1,1) ----
    t0 = time.time()
    returns_e = gen_environment_e(
        N_BTC, alpha=0.10, beta_garch=0.85,
        target_daily_variance=DAILY_SIGMA ** 2,
        seed=RNG_SEED,
    )
    stat_e = compute_t_statistic(returns_e)
    L_e = newey_west_bandwidth(N_BTC)
    infl_e = compute_inflation_metrics(returns_e, RNG_SEED)
    autocov_e = float(lag1_autocovariance(returns_e))
    t_elapsed = time.time() - t0
    print(f"  ENV-E: {t_elapsed:.1f}s (t_stat={stat_e['t_statistic']:.4f})")

    mc_t_e = monte_carlo_null_t_stats("garch11", N_BTC, RNG_SEED, n_draws=10)
    mc_t_e_valid = [t for t in mc_t_e if not (isinstance(t, float) and np.isnan(t))]
    if mc_t_e_valid:
        q_idx = int(np.ceil(bonf_threshold * len(mc_t_e_valid))) - 1
        q_idx = max(0, min(q_idx, len(mc_t_e_valid) - 1))
        null_quantile_e = sorted(mc_t_e_valid)[q_idx]
    else:
        null_quantile_e = float("nan")

    observed_t_e = stat_e["t_statistic"]
    falsified_e = observed_t_e > null_quantile_e if not np.isnan(null_quantile_e) else False
    verdict_e = "FALSIFIED" if falsified_e else "SURVIVED"

    env_e_res = {
        "name": "garch11",
        "n": N_BTC,
        "alpha": 0.10,
        "beta": 0.85,
        "alpha_beta": 0.95,
        "omega": float(DAILY_SIGMA ** 2 * (1.0 - 0.10 - 0.85)),
        "t_statistic": observed_t_e,
        "hac_variance": stat_e["hac_variance"],
        "newey_west_bandwidth": L_e,
        "mean_return": stat_e["mean_return"],
        "monte_carlo_null_quantile": null_quantile_e,
        "mc_draws": len(mc_t_e),
        "verdict": verdict_e,
        "inflation_metrics": infl_e,
        "lag1_autocovariance": autocov_e,
    }

    # ---- Record all environments in manifest ----
    manifest["environments"]["A_white_noise"] = env_a_res
    manifest["environments"]["B_markov_volatility"] = env_b_res
    manifest["environments"]["C_friction_placebo"] = env_c_res
    manifest["environments"]["D_factor_noise"] = env_d_res
    manifest["environments"]["E_garch11"] = env_e_res

    # ---- Bonferroni-corrected verdicts ----
    verdicts = {
        "A_white_noise": {
            "observed_t": env_a_res["t_statistic"],
            "null_quantile": env_a_res["monte_carlo_null_quantile"],
            "bonferroni_threshold": bonf_threshold,
            "mc_draws": env_a_res["mc_draws"],
            "verdict": env_a_res["verdict"],
        },
        "B_markov_volatility": {
            "observed_t": env_b_res["t_statistic"],
            "null_quantile": env_b_res["monte_carlo_null_quantile"],
            "bonferroni_threshold": bonf_threshold,
            "mc_draws": env_b_res["mc_draws"],
            "verdict": env_b_res["verdict"],
        },
        "C_friction_placebo": {
            "observed_t": env_c_res["t_statistic"],
            "null_quantile": env_c_res["monte_carlo_null_quantile"],
            "bonferroni_threshold": bonf_threshold,
            "mc_draws": env_c_res["mc_draws"],
            "verdict": env_c_res["verdict"],
        },
        "D_factor_noise": {
            "observed_t": env_d_res["t_statistic"],
            "null_quantile": env_d_res["monte_carlo_null_quantile"],
            "bonferroni_threshold": bonf_threshold,
            "mc_draws": env_d_res["mc_draws"],
            "verdict": env_d_res["verdict"],
        },
        "E_garch11": {
            "observed_t": env_e_res["t_statistic"],
            "null_quantile": env_e_res["monte_carlo_null_quantile"],
            "bonferroni_threshold": bonf_threshold,
            "mc_draws": env_e_res["mc_draws"],
            "verdict": env_e_res["verdict"],
        },
    }
    manifest["verdicts"] = verdicts

    # ---- Write manifest ----
    manifest_path = output_dir / "acceptance_manifest_t1708.json"
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)

    print(f"\nAcceptance manifest written to {manifest_path}")
    print()
    print("=" * 60)
    print("PER-ENVIRONMENT VERDICTS (Bonferroni-corrected)")
    print("=" * 60)
    for name, v in verdicts.items():
        env = manifest["environments"][name]
        print(f"  {name}: {v['verdict']}")
        print(f"    observed t-statistic: {v['observed_t']:.4f}")
        print(f"    null (1-alpha/5) quantile: {v['null_quantile']:.4f}")
        print(f"    HAC bandwidth: {env['newey_west_bandwidth']}")
        print(f"    lag-1 autocovariance: {env['lag1_autocovariance']:.6f}")
        print(f"    inflation Delta Z: {env['inflation_metrics']['delta_z']:.6f}")
        print(f"    inflation BIF^stab_tau: {env['inflation_metrics']['bif']:.6f}")
        print()

    # ---- Final honest position ----
    verdicts_dict = {name: v["verdict"] for name, v in verdicts.items()}
    any_falsified = any(v == "FALSIFIED" for v in verdicts_dict.values())

    if any_falsified:
        position = "FALSIFIED"
    else:
        position = "SURVIVED"

    total_elapsed = time.time() - t0_total
    print("=" * 60)
    print(f"HONEST POSITION: {position}")
    print("=" * 60)
    print(f"Total elapsed: {total_elapsed:.1f}s")
    print(
        "The pipeline "
        f"{position.lower()} Stage-1 martingale-difference null environments."
    )
    print()
    print("Per-environment details above. The manifest at")
    print(f"  {manifest_path}")
    print("lets a different reader re-run and reproduce everything.")

    return position


if __name__ == "__main__":
    main()