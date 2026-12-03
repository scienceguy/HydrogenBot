from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass(frozen=True)
class L2Snapshot:
    timestamp_ms: int
    bid_prices: tuple[float, ...]   # Best bid first (in dollars, e.g., 0.78)
    bid_sizes: tuple[float, ...]
    ask_prices: tuple[float, ...]   # Best ask first (in dollars, e.g., 0.80)
    ask_sizes: tuple[float, ...]
    spot_price: float               # Underlying index/spot price


@dataclass(frozen=True)
class MicrostructureSignal:
    vwm_price: float
    vwm_drift: float          # Positive = moving AGAINST target favorite side
    obi_l3: float             # [-1, +1] multi-level book imbalance aligned to target side
    realized_vol_sec: float   # Per-sqrt-second volatility
    hurst: float              # < 0.45 mean-reverting, > 0.55 trending
    strike_z: float           # Signed distance-to-strike Z-score
    p_model: float            # Calibrated win probability [0.01, 0.99]


TIMEFRAME_WINDOW_TICKS = {
    "5m": 8,     # ~12s lookback at 1.5s spacing
    "15m": 12,   # ~18s lookback
    "1h": 40,    # ~60s lookback
    "1d": 120,   # ~3m lookback
}


def compute_vwm_and_obi(
    bid_prices: Sequence[float],
    bid_sizes: Sequence[float],
    ask_prices: Sequence[float],
    ask_sizes: Sequence[float],
    levels: int = 3,
) -> tuple[float, float]:
    """Compute top-of-book Volume-Weighted Microprice and L3 decayed OBI.

    Hot path: the 1/2/3-level cases are unrolled - the generator form measured
    ~59% of tracker time under cProfile.
    """
    if not bid_prices or not ask_prices:
        return 0.5, 0.0

    b0, a0 = bid_prices[0], ask_prices[0]
    qb0, qa0 = bid_sizes[0], ask_sizes[0]
    denom0 = qb0 + qa0
    vwm = ((b0 * qa0) + (a0 * qb0)) / denom0 if denom0 > 0 else 0.5 * (b0 + a0)

    n = min(levels, len(bid_sizes), len(ask_sizes))
    if n >= 3:
        w_bid = bid_sizes[0] + 0.5 * bid_sizes[1] + 0.25 * bid_sizes[2]
        w_ask = ask_sizes[0] + 0.5 * ask_sizes[1] + 0.25 * ask_sizes[2]
    elif n == 2:
        w_bid = bid_sizes[0] + 0.5 * bid_sizes[1]
        w_ask = ask_sizes[0] + 0.5 * ask_sizes[1]
    elif n == 1:
        w_bid = bid_sizes[0]
        w_ask = ask_sizes[0]
    else:
        w_bid = w_ask = 0.0
    tot = w_bid + w_ask
    obi = (w_bid - w_ask) / tot if tot > 0 else 0.0
    return vwm, obi


def compute_fast_hurst(prices: np.ndarray) -> float:
    """Fast vectorized R/S Hurst estimator over short rolling spot series."""
    n = prices.size
    if n < 8:
        return 0.50

    returns = np.diff(np.log(np.maximum(prices, 1e-9)))
    std = float(np.std(returns))
    if std < 1e-12:
        return 0.40

    mean_adj = returns - np.mean(returns)
    cum_dev = np.cumsum(mean_adj)
    r_range = float(np.max(cum_dev) - np.min(cum_dev))
    rs = r_range / std
    if rs <= 0:
        return 0.50
    hurst = math.log(rs) / math.log(n)
    return float(np.clip(hurst, 0.15, 0.85))


# Instantaneous (bar-close) order-book imbalance coefficient for p_model.
# Measured (aperiodic.io, Dec 2026: 2 years BTC-ETH-SOL perps, 210k bars):
# D10-D1 next-5m spread ~1.3bps, hit rate 52.6% vs 49.7% - real but below
# taker round-trip fees; bar-AVERAGE imbalance carries zero signal. The
# original 0.025 (2.5c) coefficient was ~20x the measured effect and made
# ob_weight dominate entry decisions.
OBI_COEFF = 0.002


def _norm_cdf(z: float) -> float:
    """Fast standard normal CDF via math.erf."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


class _Ring:
    """Fixed-capacity numpy ring buffer with O(1) append and ordered read."""

    __slots__ = ("buf", "cap", "count", "pos")

    def __init__(self, cap: int, dtype=np.float64) -> None:
        self.buf = np.zeros(cap, dtype=dtype)
        self.cap = cap
        self.count = 0
        self.pos = 0

    def append(self, value: float) -> None:
        self.buf[self.pos] = value
        self.pos = (self.pos + 1) % self.cap
        if self.count < self.cap:
            self.count += 1

    def ordered(self) -> np.ndarray:
        """Oldest-to-newest view of the live elements."""
        if self.count < self.cap:
            return self.buf[:self.count]
        return np.concatenate((self.buf[self.pos:], self.buf[:self.pos]))

    def at_from_newest(self, idx_from_newest: int) -> float:
        """Element `idx_from_newest` steps back from the newest (0 = newest)."""
        newest = (self.pos - 1) % self.cap
        return self.buf[(newest - idx_from_newest) % self.cap]


class RollingMicrostructureTracker:
    """Zero-allocation hot-path feature extractor per market/underlying.

    Ring buffers + a running per-step variance contribution keep every update
    O(1); np.asarray(deque) per call measured ~3.4ms p95 on ARM, over the
    2.0ms hot-path budget.
    """

    def __init__(self, timeframe: str = "15m", max_len: int = 160) -> None:
        self.timeframe = timeframe
        self.window = TIMEFRAME_WINDOW_TICKS.get(timeframe, 12)
        self._vwm = _Ring(max_len)
        self._spots = _Ring(max_len)
        self._ts = _Ring(max_len)
        # Per-step variance contribution (log_ret^2 / dt), kept so the running
        # vol mean stays O(1) as old steps are evicted.
        self._contrib = _Ring(max_len)
        self._contrib_sum = 0.0

    def _recent_spots(self, n: int) -> np.ndarray:
        """Newest n spots, oldest-to-newest, without touching the full buffer."""
        n = min(n, self._spots.count)
        if n == 0:
            return np.empty(0)
        newest = (self._spots.pos - 1) % self._spots.cap
        start = (newest - (n - 1)) % self._spots.cap
        if start <= newest:
            return self._spots.buf[start:newest + 1]
        return np.concatenate((self._spots.buf[start:], self._spots.buf[:newest + 1]))

    def update_and_extract(
        self,
        snap: L2Snapshot,
        side: str,               # "YES" or "NO"
        strike_price: float,
        secs_to_expiry: float,
        min_vol_floor: float = 1e-5,
    ) -> MicrostructureSignal:
        vwm_yes, obi_yes = compute_vwm_and_obi(
            snap.bid_prices, snap.bid_sizes, snap.ask_prices, snap.ask_sizes
        )

        prev_spot = self._spots.at_from_newest(0) if self._spots.count else None
        prev_ts = self._ts.at_from_newest(0) if self._ts.count else None

        self._vwm.append(vwm_yes)
        self._spots.append(snap.spot_price)
        self._ts.append(snap.timestamp_ms)

        target_vwm = vwm_yes if side == "YES" else (1.0 - vwm_yes)
        aligned_obi = obi_yes if side == "YES" else -obi_yes

        if self._vwm.count >= 2:
            back = min(self.window, self._vwm.count - 1)
            past_vwm_yes = self._vwm.at_from_newest(back)
            past_target_vwm = past_vwm_yes if side == "YES" else (1.0 - past_vwm_yes)
            vwm_drift = past_target_vwm - target_vwm
        else:
            vwm_drift = 0.0

        if self._spots.count >= 4:
            if prev_spot is not None and prev_ts is not None:
                dt = max((snap.timestamp_ms - prev_ts) / 1000.0, 0.05)
                log_ret = math.log(max(snap.spot_price, 1e-9) / max(prev_spot, 1e-9))
                contrib = (log_ret * log_ret) / dt
                if self._contrib.count == self._contrib.cap:
                    self._contrib_sum -= self._contrib.buf[self._contrib.pos]
                self._contrib.append(contrib)
                self._contrib_sum += contrib
            if self._contrib.count >= 3:
                vol_per_sqrt_sec = math.sqrt(self._contrib_sum / self._contrib.count)
                vol_per_sqrt_sec = max(vol_per_sqrt_sec, min_vol_floor)
            else:
                vol_per_sqrt_sec = 0.00035
        else:
            vol_per_sqrt_sec = 0.00035

        hurst = compute_fast_hurst(self._recent_spots(max(self.window, 16)))

        if secs_to_expiry > 0 and strike_price > 0 and snap.spot_price > 0:
            # Dimensionless log-return Z (Black-Scholes standardization); the
            # original dollars-over-fractional form gave |z| ~ 1e4.
            log_ratio = (
                math.log(snap.spot_price / strike_price)
                if side == "YES"
                else math.log(strike_price / snap.spot_price)
            )
            strike_z = log_ratio / (vol_per_sqrt_sec * math.sqrt(secs_to_expiry))
        else:
            strike_z = 0.0

        base_prob = _norm_cdf(strike_z)
        micro_adj = (OBI_COEFF * aligned_obi) - (0.35 * max(vwm_drift, 0.0))
        regime_adj = -0.015 if hurst > 0.55 else (0.005 if hurst < 0.45 else 0.0)
        p_model = float(np.clip(base_prob + micro_adj + regime_adj, 0.01, 0.99))

        return MicrostructureSignal(
            vwm_price=round(target_vwm, 4),
            vwm_drift=round(vwm_drift, 4),
            obi_l3=round(aligned_obi, 4),
            realized_vol_sec=vol_per_sqrt_sec,
            hurst=round(hurst, 4),
            strike_z=round(strike_z, 4),
            p_model=round(p_model, 4),
        )
