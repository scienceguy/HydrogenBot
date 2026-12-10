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
