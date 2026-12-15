"""ranking_model.py - argmax ranking probabilities for Coin Race markets.

KXCRYPTOLEAD15M ("Coin Race 15 minutes") settles on WHICH coin has the
highest 15-minute relative return (CF Benchmarks 60s TWAPs), with ties
paying $1/number_tied rounded down to cents. P(S_T >= K) is structurally
inapplicable; the correct quantity is

    q_i = P(R_i > R_j for all j != i)   (+ tie-split expected payout)

Each return is modeled as lognormal-difference-normal: R_i = ln(S_i,end /
S_i,start) ~ N(0, sigma_i^2 * t) with a shared pairwise correlation rho
(crypto coins co-move; a single scalar rho is the minimal honest
parameterization until measured otherwise). q_i is estimated by Monte
Carlo with a FIXED seed so repeated calls on the same inputs are
deterministic.

DEFAULT-OFF: nothing wires this module into gates/signals yet. The
structural guard (gate0 ranking-market deny, commit b404e7dc) stays the
only live behavior for Coin Race until a measured before/after tape and
an independent review land. shortcut: single scalar rho + zero drift,
upgrade to measured pairwise correlations and drift when tape exists.

Calibration 2026-12-14 (lane Phi, 2,400 settled events, Binance 1m vol):
measured effective rho is 0.8040 over the calibration window and 0.7600
over the trailing 7 days, so the 0.80 default stands. The measured
per-pair dispersion (0.70-0.89) is a correlation-MATRIX proposal, which
this signature cannot express, not a default change; see
tests/test_ranking_calibration.py for the recorded metrics.
"""
from dataclasses import dataclass

import numpy as np


@dataclass
class RankingParams:
    """Inputs for one Coin Race event.

    spots: coin -> current spot price (dollars). Only relative values of
        spots matter for the return model, but the dict defines the
        outcome set (the sibling coin list).
    sigma_per_min: per-minute log-return volatility. One scalar applied
        to every coin, or a dict coin -> sigma for per-coin sigmas.
    minutes_left: window minutes remaining.
    rho: pairwise return correlation in [0, 1).
    """
    spots: dict
    sigma_per_min: object
    minutes_left: float
    rho: float = 0.80
    seed: int = 261118856  # arXiv id of the SIM contract, stable constant


def _sigma_for(params: RankingParams, coin: str) -> float:
    if isinstance(params.sigma_per_min, dict):
        return float(params.sigma_per_min[coin])
    return float(params.sigma_per_min)


def _return_covariance(params: RankingParams) -> np.ndarray:
    """Covariance of the per-coin log-returns over the remaining window."""
    coins = sorted(params.spots)
    t = params.minutes_left
    n = len(coins)
    sig = np.array([_sigma_for(params, c) for c in coins]) * np.sqrt(t)
    cov = np.outer(sig, sig) * float(params.rho)
    np.fill_diagonal(cov, sig ** 2)
    return coins, cov


def ranking_probabilities(params: RankingParams,
                          draws: int = 20000) -> dict:
    """Tie-aware expected payout per coin from a fixed-seed Monte Carlo.

    Returns {coin: q_i} where q_i sums to ~1.0 across the outcome set.
    Ties inside a 1e-12 relative epsilon split 1/n (measure-zero under
    continuous sampling, kept so the intent is explicit and testable).
    """
    if not params.spots:
        return {}
    if len(params.spots) < 2:
        return {c: 1.0 for c in params.spots}
    if params.minutes_left <= 0:
        raise ValueError("minutes_left must be positive")
    if not 0.0 <= params.rho < 1.0:
        raise ValueError("rho must be in [0, 1)")

    coins, cov = _return_covariance(params)
    rng = np.random.default_rng(params.seed)
    samples = rng.multivariate_normal(
        np.zeros(len(coins)), cov, size=draws, method="eigh")

    # Vectorized tie-aware payout: rtol-based isclose is sign-safe (a
    # multiplicative epsilon on a negative max excludes the max itself,
    # since top*(1-e) > top when top < 0)
    top = samples.max(axis=1, keepdims=True)
    tied = np.isclose(samples, top, rtol=1e-12, atol=0.0)
    share = 1.0 / tied.sum(axis=1)
    payout = (tied * share[:, None]).sum(axis=0)

    total = payout.sum()
    return {c: float(p / total) for c, p in zip(coins, payout)}
