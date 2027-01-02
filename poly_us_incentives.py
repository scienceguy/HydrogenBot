"""Polymarket US Liquidity Incentive Program (LIP) scoring model.

Docs: https://docs.polymarket.us/incentives/liquidity

Model (per the published program rules):
* Score = DiscountFactor ** (ticks from best) * OrderSize. A resting quote
  earns points proportional to its size, decayed by one power of the
  discount factor for every tick its price sits away from the best quote.
* The market's reward pool is split proportionally to score share within
  each side (yes/no), but only once that side's Target Size is met.
* Max Spread gate: if a market's spread exceeds the program's max-spread
  threshold, the market forfeits that minute's payout entirely.
* Payouts under $1.00 are not paid by the venue. lip_reward returns the
  gross proportional share; callers must apply the $1.00 floor themselves.
* Pools must come from real data (the incentives API or
  polymarket.us/rewards). The default POLY_US_LIP_POOL_PER_HOUR_USD is 0.0,
  which credits nothing -- the model never invents a reward pool.
"""


def _fetch_active_liquidity_pools() -> dict:
    """Return currently active liquidity pools (market, period) -> pool_usd.

    This function is monkeypatchable in tests; its real implementation reads
    from the Polymarket US metadata service. Currently returns an empty dict
    so that the fallback path (0.0 credits) is exercised by default.
    """
    return {}


def lip_score(discount_factor: float, ticks_from_best: int, size: float) -> float:
    """Score = DiscountFactor ** ticks_from_best * size; 0.0 on invalid input."""
    if discount_factor <= 0.0 or discount_factor > 1.0:
        return 0.0
    if ticks_from_best < 0:
        return 0.0
    if size <= 0.0:
        return 0.0
    return discount_factor ** ticks_from_best * size


def lip_reward(
    our_scores: list[float],
    total_scores: list[float],
    pool_usd: float,
    target_size_met: bool,
    max_spread_ok: bool = True,
) -> float:
    """Our proportional share of pool_usd; 0.0 unless both gates pass."""
    total = sum(total_scores)
    if not our_scores or total <= 0:
        return 0.0
    if not (target_size_met and max_spread_ok):
        return 0.0
    if pool_usd <= 0.0:
        return 0.0
    return (sum(our_scores) / total) * pool_usd


def lip_settings() -> dict:
    """LIP config knobs, read lazily so concurrent config edits are picked up."""
    import config

    return {
        # Real pools come from the incentives API or polymarket.us/rewards.
        # 0.0 means the model credits nothing (honest default).
        "pool_per_hour_usd": getattr(config, "POLY_US_LIP_POOL_PER_HOUR_USD", 0.0),
        "discount_factor": getattr(config, "POLY_US_LIP_DISCOUNT_FACTOR", 0.30),
        "target_size": getattr(config, "POLY_US_LIP_TARGET_SIZE", 0),
        "real_pools": _fetch_active_liquidity_pools(),
    }


# ── CFTC PMX-2026-70 Market Liquidity Incentive Program terms ──
# Amended notice 2026-11-03: failed Max Spread second forfeits BOTH sides
# with no redistribution. Program expires 2027-11-18 unless extended.


def qualifying_size_from_book(book_side, target_size):
    """Accumulate down the book from best price until total >= target_size.

    book_side: list of (price, size) tuples sorted best-first (highest bid
    for yes side, lowest ask for no side). Orders beyond the target are
    excluded from scoring.

    Returns (qualifying_orders, total_qualifying_size) where qualifying_orders
    is a list of (price, size) tuples included in the target.
    """
    total = 0.0
    qualifying = []
    for price, size in book_side:
        price = float(price)
        size = float(size)
        qualifying.append((price, size))
        total += size
        if total >= target_size:
            break
    return qualifying, total


def size_adjusted_price(qualifying):
    """Volume-weighted average price of qualifying orders.

    Returns None if there are no qualifying orders or total size is 0.
    """
    total_size = sum(s for _, s in qualifying)
    if total_size <= 0:
        return None
    return sum(p * s for p, s in qualifying) / total_size


def max_spread_ok(yes_qualifying, no_qualifying, max_spread_cents):
    """Check if spread between size-adjusted prices is within max_spread.

    Computes each side's size-adjusted price (VWAP of qualifying orders),
    then the midpoint of the two size-adjusted prices. The half-width between
    each side's size-adjusted price and the midpoint must be within
    max_spread_cents.

    Returns True if max_spread_cents is None (no constraint specified) or if
    the half-width is within the threshold. Returns False if either side has
    no qualifying orders.
    """
    if max_spread_cents is None:
        return True
    yes_price = size_adjusted_price(yes_qualifying)
    no_price = size_adjusted_price(no_qualifying)
    if yes_price is None or no_price is None:
        return False
    midpoint = (yes_price + no_price) / 2.0
    half_width = abs(yes_price - no_price) / 2.0
    return half_width <= max_spread_cents


def reward_cap_usd(reward_cap_pct, executed_notional_volume):
    """Reward cap = Reward Cap Percentage x ExecutedNotionalVolume.

    Returns None if no cap is specified (reward_cap_pct is None).
    Raises ValueError if pct is not in (0, 100].
    """
    if reward_cap_pct is None:
        return None
    if not 0 < reward_cap_pct <= 100:
        raise ValueError(f"reward_cap_pct must be in (0, 100], got {reward_cap_pct}")
    return (reward_cap_pct / 100.0) * executed_notional_volume


def minimum_volume_met(executed_notional_volume, market_total_notional):
    """Minimum Volume Requirement: ExecutedNotionalVolume >= 0.01% of market total.

    Returns True if market_total_notional <= 0 (nothing to compare against)
    or if the participant's executed notional volume meets the threshold.
    """
    if market_total_notional <= 0:
        return True
    return executed_notional_volume >= 0.0001 * market_total_notional


def qualification_factor(qualifying_snapshots, total_snapshots):
    """Qualification Factor = qualifying snapshots / total 1s snapshots.

    Returns 1.0 if total_snapshots is 0 (no snapshots to disqualify against).
    """
    if total_snapshots <= 0:
        return 1.0
    return qualifying_snapshots / total_snapshots


def program_expired(expiry_date_str="2027-11-18"):
    """Check if the incentive program has expired.

    Returns True if today's date is past the expiry date.
    """
    from datetime import date

    expiry = date.fromisoformat(expiry_date_str)
    return date.today() > expiry


def time_period_reward(max_total_reward_usd, our_score, total_score,
                       qualification_factor_val, reward_cap_usd_val=None):
    """Allocate max_total_reward proportional to scores, subject to QF and cap.

    Returns the reward amount for this participant:
        reward = max_total_reward * (our_score / total_score) * qualification_factor
        then capped at reward_cap_usd_val if specified.

    Returns 0.0 if max_total_reward_usd <= 0, total_score <= 0, or
    our_score <= 0.
    """
    if max_total_reward_usd <= 0:
        return 0.0
    if total_score <= 0 or our_score <= 0:
        return 0.0
    share = our_score / total_score
    reward = max_total_reward_usd * share * qualification_factor_val
    if reward_cap_usd_val is not None:
        reward = min(reward, reward_cap_usd_val)
    return max(0.0, reward)
