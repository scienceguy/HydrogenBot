"""Price the partly observed 60-print BRTI settlement average."""

import math
import time
from collections import deque
from statistics import NormalDist


_NORMAL = NormalDist()

# MAD -> sigma for a normal sample; the realized-sigma estimator below is
# deliberately robust so one stray print cannot move the price.
_ROBUST_K = 1.4826
# Thin-sample guard: fewer recovered 1-second returns than this and the
# in-window estimate is noise, not a measurement, so the source falls back to
# the gates feed. shortcut: constant until ~2 weeks of all-asset tape exists.
_MIN_RETURNS = 10
# Memory: 59 in-window returns per settlement window, current + previous
# completed window only (older windows are a stale vol regime).
_RETURN_MEMORY = 118


def final_minute_yes_probability(
    strike: float,
    elapsed_sum: float,
    n: int,
    current_brti: float,
    sigma_per_second: float,
) -> float | None:
    """Return unrounded P(final 60-print average >= strike).

    Future prints follow zero-drift GBM from current_brti. Their sum is
    approximated by a lognormal with the exact GBM mean and covariance.
    Missing or invalid inputs return None rather than an invented price.
    """
    if (
        not isinstance(n, int)
        or isinstance(n, bool)
        or not 1 <= n <= 60
        or any(
            value is None
            for value in (strike, elapsed_sum, current_brti, sigma_per_second)
        )
    ):
        return None

    try:
        strike = float(strike)
        elapsed_sum = float(elapsed_sum)
        current_brti = float(current_brti)
        sigma_per_second = float(sigma_per_second)
    except (TypeError, ValueError):
        return None
    if (
        not all(
            math.isfinite(value)
            for value in (strike, elapsed_sum, current_brti, sigma_per_second)
        )
        or strike <= 0
        or elapsed_sum < 0
        or current_brti <= 0
        or sigma_per_second < 0
    ):
        return None

    remaining = 60 - n
    required_sum = 60.0 * strike - elapsed_sum
    if required_sum <= 0:
        return 1.0  # Nonnegative future prints cannot change the YES result.
    if remaining == 0:
        return 0.0

    mean = remaining * current_brti
    variance_factor = sigma_per_second * sigma_per_second
    try:
        # Cov(X_i, X_j) = S^2 * (exp(sigma^2 * min(i, j)) - 1).
        variance = current_brti * current_brti * sum(
            math.expm1(variance_factor * min(i, j))
            for i in range(1, remaining + 1)
            for j in range(1, remaining + 1)
        )
        if variance <= 0:
            return float(mean >= required_sum)  # Equality resolves YES.

        log_variance = math.log1p(variance / (mean * mean))
        log_mean = math.log(mean) - 0.5 * log_variance
        z = (log_mean - math.log(required_sum)) / math.sqrt(log_variance)
        return _NORMAL.cdf(z)
    except (OverflowError, ValueError, ZeroDivisionError):
        return None


def final_minute_yes_probability_from_cfb(
    ws,
    index_id: str,
    strike: float,
    sigma_per_second: float,
    now: float | None = None,
) -> float | None:
    """Adapt the in-progress Kalshi CFB window to the pricer."""
    try:
        now = time.time() if now is None else float(now)
        averages = ws.get_cfb_averages(index_id)
        window = averages.get("last_60s_windowed_average_15min")
        if not isinstance(window, dict):
            return None
        value = float(window["value"])
        received_ts = float(window["received_ts"])
        window_start_ms = float(window["window_start_ts_ms"])
        window_end_ms = float(window["window_end_ts_exclusive"])
        n = window["window_size"]
        trailing = averages.get("avg_60s_data")
        if (
            not all(math.isfinite(value) for value in (
                now, received_ts, window_start_ms, window_end_ms))
            or not isinstance(n, int)
            or isinstance(n, bool)
            or n == 0
            or window_end_ms != window_start_ms + n * 1000
            or now - received_ts > 2.0
            or (isinstance(trailing, dict) and trailing.get(
                "window_end_ts_exclusive") != window["window_end_ts_exclusive"])
        ):
            return None
        return final_minute_yes_probability(
            strike=strike,
            elapsed_sum=value * n,
            n=n,
            current_brti=ws.get_cfb_value(index_id),
            sigma_per_second=sigma_per_second,
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


class _WindowState:
    """Rolling recovery of the pricer's own in-window BRTI prints."""

    __slots__ = ("win", "n", "total", "last_price", "returns")

    def __init__(self):
        self.win = None          # window_start_ts_ms of the window in progress
        self.n = 0               # last observed window_size inside self.win
        self.total = 0.0         # last observed value * window_size
        self.last_price = None   # last exactly recovered print (None after a gap)
        self.returns = deque(maxlen=_RETURN_MEMORY)  # 1-second log returns


_PRINT_STATE: dict = {}


def _observe_prints(index_id: str, window: dict) -> _WindowState:
    """Recover new prints from consecutive running-mean observations.

    The settlement window's value is the running mean of its first n prints,
    so print_k = k*value_k - (k-1)*value_{k-1} and every recovered print is
    exact. A jump in n means prints we never observed: those prints cannot be
    recovered, so the return chain breaks there - a print is never
    manufactured from a gap. Returns pair only prints one second apart, so
    the seam between two settlement windows (841s) is excluded by
    construction.
    """
    state = _PRINT_STATE.setdefault(index_id, _WindowState())
    try:
        win = int(window["window_start_ts_ms"])
        n = int(window["window_size"])
        value = float(window["value"])
    except (KeyError, TypeError, ValueError):
        return state
    if win != state.win:
        state.win = win
        state.n = 0
        state.total = 0.0
        state.last_price = None
    step = n - state.n
    if step <= 0:
        return state  # stale or duplicate observation of the same window
    if step == 1:
        price = n * value - state.total
        if price > 0.0:
            if state.last_price is not None:
                state.returns.append(math.log(price / state.last_price))
            state.last_price = price
        else:
            state.last_price = None  # corrupt print: drop the chain
    else:
        state.last_price = None  # gap: the skipped prints never happened
    state.n = n
    state.total = n * value
    return state


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _robust_sigma(returns):
    """1.4826*MAD sigma estimate; None when the sample carries no spread."""
    if len(returns) < _MIN_RETURNS:
        return None
    median = _median(returns)
    sigma = _ROBUST_K * _median([abs(r - median) for r in returns])
    return sigma if math.isfinite(sigma) and sigma > 0.0 else None


def sigma_per_second_source(asset: str, ws, index_id: str):
    """Realized per-second log sigma for the final-minute pricer.

    Primary: the pricer's own in-window prints (current window plus the
    previous completed one), robust estimator, clamped per asset to the
    measured p10/p90 in config.FINAL_MINUTE_SIGMA_CLAMP. Fallback: the
    production gates feed's per-minute log vol (gates.sigma_per_min) divided
    by sqrt(60). None when neither source has a defensible number - the
    caller then skips the market instead of minting a price from nothing.
    """
    try:
        averages = ws.get_cfb_averages(index_id)
    except Exception:
        averages = None
    window = averages.get("last_60s_windowed_average_15min") \
        if isinstance(averages, dict) else None
    if isinstance(window, dict) and "value" in window:
        sigma = _robust_sigma(_observe_prints(index_id, window).returns)
        if sigma is not None:
            import config
            low, high = getattr(
                config, "FINAL_MINUTE_SIGMA_CLAMP", {}
            ).get(
                asset,
                getattr(config, "FINAL_MINUTE_SIGMA_CLAMP_DEFAULT",
                        (3.38e-05, 1.46e-04)),
            )
            return min(max(sigma, low), high)
    try:
        import gates as _gates
        per_min = _gates.sigma_per_min(asset)
    except Exception:
        per_min = None
    try:
        per_min = float(per_min)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(per_min) or per_min <= 0.0:
        return None
    return per_min / math.sqrt(60.0)
