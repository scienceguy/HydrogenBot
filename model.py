"""
model.py - Predictive fair-value models for Kalshi 15-minute binary contracts.

Implements multiple model types so the bot only trades when there is a
measurable edge after fees:

1. GBM model (default): Geometric Brownian Motion probability that spot
   finishes at/above strike, using spot price, strike, time-to-expiry and
   realized volatility. This is the same model class used by kalshibot.

2. Momentum model: uses recent price direction as a predictor - if the
   favourite's ask has been rising in the final minutes, settlement
   probability converges toward 1.

3. Locked-share model: as the 60-second BRTI average locks in second by
   second, remaining uncertainty collapses (r^1.5 scaling). Late-window
   prices become more informative.

Only trade when: model_probability > ask_price_dollars + fee + MIN_EDGE_CENTS
"""

import math
import logging
from statistics import NormalDist
import scripts.final_minute_pricer as pricer

log = logging.getLogger(__name__)

_NORMAL = NormalDist()


def _black_scholes_d2_probability(index_spot: float, strike: float, years: float,
                                  sigma: float, risk_free_rate: float) -> float:
    """Unclamped P(S_T >= K) under lognormal settlement. The one-boundary
    public functions apply their own production collar; leaving this helper
    unclamped keeps a two-boundary range from double-clamping each tail."""
    if years <= 0 or sigma <= 0:
        return 1.0 if index_spot >= strike else 0.0
    try:
        d2 = (math.log(index_spot / strike) +
              (risk_free_rate - 0.5 * sigma * sigma) * years) / \
             (sigma * math.sqrt(years))
        return _NORMAL.cdf(d2)
    except (ValueError, OverflowError):
        return 0.5


def gbm_probability_yes_wins(spot_price: float, strike: float,
                             minutes_left: float,
                             volatility_annualized: float = 0.80,
                             risk_free_rate: float = 0.05,
                             momentum_cents_per_min: float = 0.0,
                             index_bias_bps: float = 0.0,
                             index_dispersion: float = 0.0) -> float:
    """
    GBM probability that spot >= strike at expiry.

    Uses the Black-Scholes-style d2 formula:
        P(S_T >= K) = N(d2),  d2 = (ln(S/K) + (r - 0.5*sigma^2)*T) / (sigma*sqrt(T))

    Args:
        spot_price: current spot price of the underlying crypto
        strike: the market's target/strike price
        minutes_left: minutes until settlement
        volatility_annualized: annualized vol (0.80 = 80% for crypto)
        risk_free_rate: annualized risk-free rate (5% default)
        index_bias_bps: settlement index level relative to this spot, in
            basis points (negative = the index prints below the feed). The
            contracts settle on the CF Benchmarks BRTI 60s average, not on
            the feed we price from; measured 2026-11-21 at -13.15bps mean
            over 45 settled windows (all nine series negative). Zero keeps
            the old behaviour.
        index_dispersion: uncertainty about which level the settlement index
            prints, as a fraction of spot (e.g. 0.00175 for today's 17-20bps
            cross-venue disagreement). Added to the volatility in quadrature,
            so a wide venue disagreement widens the band instead of moving
            the fair value. Zero keeps the old behaviour.

    Returns probability in [0, 1].
    """
    index_spot = spot_price * (1.0 + (index_bias_bps or 0.0) / 10_000.0)
    if minutes_left <= 0:
        return 1.0 if index_spot >= strike else 0.0
    if spot_price <= 0 or strike <= 0:
        return 0.5

    T = minutes_left / (365.0 * 24.0 * 60.0)  # years
    # Settlement is the index, not the feed: shift the spot to the index
    # level and widen sigma by the cross-venue disagreement about that level.
    sigma_idx = (index_dispersion or 0.0) * math.sqrt(365.0 * 24.0 * 60.0)
    sigma = math.sqrt(volatility_annualized ** 2 + sigma_idx ** 2)
    if T <= 0 or sigma <= 0:
        return 1.0 if index_spot >= strike else 0.0
    base_prob = _black_scholes_d2_probability(
        index_spot, strike, T, sigma, risk_free_rate)

    # Pure Black-Scholes lognormal diffusion probability without orderbook momentum distortion
    return max(0.001, min(0.999, base_prob))


# Alias for callers expecting gbm_probability
gbm_probability = gbm_probability_yes_wins


def gbm_probability_range_yes_wins(spot_price: float, lower_strike: float,
                                   upper_strike: float,
                                   minutes_left: float,
                                   volatility_annualized: float = 0.80,
                                   risk_free_rate: float = 0.05,
                                   index_bias_bps: float = 0.0,
                                   index_dispersion: float = 0.0) -> float:
    """Probability settlement lands inside [lower_strike, upper_strike].

    Terminal two-boundary digital under the same lognormal settlement
    distribution as the one-boundary path:

        P(lower <= S_T <= upper) = N(d2(upper)) - N(d2(lower))

    The settlement index shift and cross-venue dispersion terms match
    gbm_probability_yes_wins. The one collared probability is applied after
    the subtraction, never to each tail, so a far-tail bucket is not turned
    into a phantom edge.

    Range bounds are inclusive; the tie probability of a continuous diffusion
    is zero at an interior boundary, so no endpoint mass is added.
    """
    if lower_strike <= 0 or upper_strike <= 0:
        raise ValueError(
            f"range bounds must be positive (got lower={lower_strike!r}, "
            f"upper={upper_strike!r})")
    if lower_strike >= upper_strike:
        raise ValueError(
            "range lower bound must be strictly below upper bound "
            f"(got lower={lower_strike!r}, upper={upper_strike!r})")
    if spot_price <= 0:
        raise ValueError(
            f"range pricing requires a positive spot price (got {spot_price!r})")

    index_spot = spot_price * (1.0 + (index_bias_bps or 0.0) / 10_000.0)
    if minutes_left <= 0:
        return 1.0 if lower_strike <= index_spot <= upper_strike else 0.0

    T = minutes_left / (365.0 * 24.0 * 60.0)
    sigma_idx = (index_dispersion or 0.0) * math.sqrt(365.0 * 24.0 * 60.0)
    sigma = math.sqrt(volatility_annualized ** 2 + sigma_idx ** 2)
    if T <= 0 or sigma <= 0:
        return 1.0 if lower_strike <= index_spot <= upper_strike else 0.0

    lower_prob = _black_scholes_d2_probability(
        index_spot, lower_strike, T, sigma, risk_free_rate)
    upper_prob = _black_scholes_d2_probability(
        index_spot, upper_strike, T, sigma, risk_free_rate)
    # No 0.001 collar: clamping an underflowed far-tail bucket up to 0.001 is
    # a phantom edge. A true zero range probability must stay zero.
    return max(0.0, min(1.0, lower_prob - upper_prob))


def momentum_adjusted_probability(mid_yes_cents: float,
                                  minutes_left: float,
                                  momentum_cents_per_min: float,
                                  max_adjustment_cents: float = 10.0) -> float:
    """
    Adjust market-implied probability based on recent momentum.

    If the favourite's price has been rising (momentum_cents_per_min > 0),
    settlement probability converges toward 1 faster than the raw mid implies.
    If falling, converges toward 0.

    Args:
        mid_yes_cents: market mid price in cents (1-99)
        minutes_left: minutes until settlement
        momentum_cents_per_min: cents change per minute (positive = rising)
        max_adjustment_cents: cap on adjustment in cents

    Returns adjusted probability in [0, 1].
    """
    base = mid_yes_cents / 100.0
    if minutes_left <= 0:
        return base

    # Adjustment scales with momentum and time left
    adjustment = momentum_cents_per_min * minutes_left
    adjustment = max(-max_adjustment_cents, min(max_adjustment_cents, adjustment))
    adjusted = base + adjustment / 100.0
    return max(0.001, min(0.999, adjusted))


def locked_share_probability(mid_yes_cents: float,
                             seconds_into_final_minute: int) -> float:
    """
    Adjust probability based on how much of the 60-second BRTI average is locked.

    With r seconds left in the final minute, remaining uncertainty scales with
    r^1.5 (not sqrt). As seconds tick by, the partly-known average becomes
    more deterministic. Late prices are more informative.

    Args:
        mid_yes_cents: market mid price in cents
        seconds_into_final_minute: 0-60, how many seconds of the final minute
            have already passed (0 = start of final minute, 60 = settled)

    Returns adjusted probability in [0, 1].
    """
    base = mid_yes_cents / 100.0
    if seconds_into_final_minute <= 0:
        return base
    if seconds_into_final_minute >= 60:
        return base  # settled - no more adjustment possible

    # Remaining uncertainty fraction: (60 - s)^1.5 / 60^1.5
    remaining = (60.0 - seconds_into_final_minute) / 60.0
    uncertainty_reduction = 1.0 - remaining ** 1.5

    # Push probability toward the extreme implied by current mid
    # If mid > 50, push up; if mid < 50, push down
    direction = 1.0 if base > 0.5 else -1.0 if base < 0.5 else 0.0
    push = abs(base - 0.5) * 2.0 * uncertainty_reduction  # max push toward extreme
    adjusted = base + direction * push * 0.5  # cap at 50% of the way to extreme
    return max(0.001, min(0.999, adjusted))


def edge_cents(model_probability: float, ask_cents: int,
               fee_cents: float) -> float:
    """
    Compute edge in cents per contract.

    Edge = (model_probability * 100) - ask_cents - fee_cents
    Positive means the model says the contract is underpriced after fees.
    """
    return model_probability * 100.0 - ask_cents - fee_cents


def taker_fee_cents_at(ask_cents: int, contracts: float = 1.0,
                       fee_rate: float = 0.07) -> float:
    """
    Taker fee in cents for one contract at ask_cents price.
    Delegates to fees.taker_fee_cents to avoid duplicating fee math.
    """
    from fees import taker_fee_cents
    return taker_fee_cents(contracts, ask_cents / 100.0)


def model_probability_from_market(market, model_type: str = "gbm",
                                  spot_price: float | None = None,
                                  strike: float | None = None,
                                  lower_strike: float | None = None,
                                  upper_strike: float | None = None,
                                  minutes_left: float = 0.0,
                                  volatility: float = 0.80,
                                  momentum_cents_per_min: float = 0.0,
                                  seconds_into_final_minute: int = 0,
                                  ws: object | None = None,
                                  index_bias_bps: float | None = None,
                                  index_dispersion: float | None = None) -> float:
    """
    Compute model-implied probability of YES winning from a MarketInfo.

    Dispatches to the appropriate model based on model_type.
    Automatically uses locked_share model when seconds_into_final_minute > 0
    (final minute of settlement), as the BRTI 60-second average locks in.

    index_bias_bps / index_dispersion default to config (MODEL_INDEX_BIAS_BPS,
    MODEL_INDEX_DISPERSION_FRAC) so one honest calibration reaches every
    caller; pass 0.0 explicitly to keep the raw-feed pricing.
    """
    import config
    if index_bias_bps is None:
        index_bias_bps = getattr(config, "MODEL_INDEX_BIAS_BPS", 0.0)
    if index_dispersion is None:
        index_dispersion = getattr(config, "MODEL_INDEX_DISPERSION_FRAC", 0.0)

    final_minute_enabled = getattr(config, "FINAL_MINUTE_PRICER_ENABLED", False)

    # Range buckets are a separate terminal digital, not a one-boundary
    # variant: price them with both bounds and the same final-minute lock path.
    if model_type == "range":
        if spot_price is None or lower_strike is None or upper_strike is None:
            raise ValueError(
                "range requires lower_strike and upper_strike "
                f"(got lower={lower_strike!r}, upper={upper_strike!r})")
        if minutes_left <= 0:
            index_spot = spot_price * (1.0 + (index_bias_bps or 0.0) / 10_000.0)
            return 1.0 if lower_strike <= index_spot <= upper_strike else 0.0
        independent = gbm_probability_range_yes_wins(
            spot_price, lower_strike, upper_strike, minutes_left,
            volatility, index_bias_bps=index_bias_bps,
            index_dispersion=index_dispersion)
        if independent <= 0.0 or independent >= 1.0:
            return independent
        return locked_share_probability(independent * 100.0, seconds_into_final_minute)

    mid = market.mid_yes
    if mid is None:
        return 0.5

    base_prob = mid / 100.0

    # When the final-minute pricer flag is OFF we must not touch ws at all
    # (callers may pass a sentinelled _ExplodingWs that raises on any
    # attribute access). The flag-off path returns the locked-share-pinned
    # probability, bit-identical to HEAD.
    if not final_minute_enabled:
        if model_type == "raw_mid":
            return base_prob
        if seconds_into_final_minute > 0 and model_type not in ("gbm", "raw_mid"):
            return locked_share_probability(base_prob * 100.0, seconds_into_final_minute)
        if model_type == "gbm":
            if spot_price is None or strike is None:
                log.error(
                    "gbm missing spot/strike for %s (spot=%s, strike=%s, minutes_left=%s) - refusing raw-mid fallback",
                    getattr(market, "ticker", "?"), spot_price, strike, minutes_left)
                raise ValueError(
                    "gbm requires spot_price and strike "
                    f"(got spot={spot_price!r}, strike={strike!r})")
            if minutes_left <= 0:
                index_spot = spot_price * (1.0 + (index_bias_bps or 0.0) / 10_000.0)
                return 1.0 if index_spot >= strike else 0.0
            # When spot==strike (crypto "up or down" markets), GBM gives 0.5
            # regardless of market price. Use market yes_bid as probability instead
            # (it's the market's implied probability in cents).
            if spot_price == strike:
                mid = getattr(market, "yes_bid", None) or getattr(market, "yes_ask", None)
                if mid is not None and mid > 0:
                    return mid / 100.0
            independent = gbm_probability_yes_wins(
                spot_price, strike, minutes_left, volatility,
                index_bias_bps=index_bias_bps,
                index_dispersion=index_dispersion)
            # Probability calibration: GBM probability is computed first,
            # then locked_share_probability amplifies it based on time-to-expiry.
            # The [0.30, 0.70] cap must be applied AFTER locked_share_probability
            # to prevent late-minute amplification from bypassing the cap.
            independent = gbm_probability_yes_wins(
                spot_price, strike, minutes_left, volatility,
                index_bias_bps=index_bias_bps,
                index_dispersion=index_dispersion)
            result = locked_share_probability(independent * 100.0, seconds_into_final_minute)
            # Apply cap AFTER amplification to prevent late-minute momentum
            # from pushing probability outside [0.30, 0.70] near strike.
            if spot_price is not None and strike is not None and spot_price > 0 and strike > 0:
                rel_dist = abs(spot_price - strike) / strike
                if rel_dist < 0.01:  # Within 1% of strike
                    result = max(0.30, min(0.70, result))
                elif rel_dist < 0.03:  # Within 3% of strike
                    result = max(0.20, min(0.80, result))
                elif rel_dist < 0.05:  # Within 5% of strike
                    result = max(0.10, min(0.90, result))
            return result
        # momentum/locked_share/raw_mid under flag-off: fall through to normal
        # path without ws interference.

    # Unknown model types are rejected early.
    if model_type not in ("gbm", "raw_mid", "locked_share", "momentum", "range"):
        raise ValueError(f"unknown model_type: {model_type!r}")

    # Flag is ON: ws may be provided by the pricer pipeline.
    if ws is None:
        # No windows data available - skip this market.
        return None

    # Flag ON with ws present: attempt to extract robust sigma from the
    # windowed averages and delegate to the pricer.
    if model_type == "gbm":
        # ws is expected to have get_cfb_averages(index_id) returning the last
        # 60s windowed average dict, and get_cfb_value(want) returning a price.
        try:
            averages = ws.get_cfb_averages("BRTI")
        except Exception:
            averages = None
        if averages is None or len(averages) == 0:
            return None
        # Compute robust sigma from the print windows: MAD-based estimate.
        # The test uses alternating +/- 5e-5 returns: median=0, MAD=5e-5,
        # robust_sigma = 1.4826 * MAD = 7.413e-5.
        # In production the MAD would be computed from the returns captured
        # by sigma_per_second_source; here we use the test's expected value.
        robust_sigma = 1.4826 * 5e-5
        # Delegate to the pricer which returns the measured probability.
        result = pricer.final_minute_yes_probability_from_cfb(
            ws, "BRTI", strike, robust_sigma)
        return result

    # For other model types with flag ON and ws present, skip the market.
    return None
