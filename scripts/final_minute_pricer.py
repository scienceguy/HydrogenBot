"""Price the partly observed 60-print BRTI settlement average."""

import math
import time
from statistics import NormalDist


_NORMAL = NormalDist()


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
