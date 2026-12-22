# Hard Per-Trade Max Risk Cap Proposal

## Problem

Order 164 (KXBTC15M-26DEC220530-30 NO @86c) sized at 199.24 contracts = $171.35 + $1.68 fee = **$173.03 risk**, which is **17.3% of a $1,000 bankroll** — more than 2x the -8% daily halt limit ($80). The trade was not blocked because:

1. `MAX_TRADE_DOLLARS = 25000.0` (config.py:889) is non-binding
2. `PER_TRADE_PCT = 0.01` (config.py:926) would give $10 cap, but `kelly_size()` (risk.py:332) only caps at `MAX_TRADE_DOLLARS`, not at `PER_TRADE_PCT`
3. `per_trade_cap = min(per_trade_cap, kelly_dollars)` (risk.py:549) should limit to $10, but `.env` may override `PER_TRADE_PCT` higher

## Proposed Fix

Add `MAX_TRADE_RISK_DOLLARS` config (default $50, 5% of $1,000 bankroll) as an additional cap in `risk.py:max_trade_dollars()`:

```python
# Hard per-trade max risk cap — well under the -8% daily halt limit
max_trade_risk = config.MAX_TRADE_RISK_DOLLARS  # e.g. $50
return min(exposure_room, cash_room, per_trade_cap, config.MAX_TRADE_DOLLARS, max_trade_risk)
```

## Config

Add to `.env`:
```
MAX_TRADE_RISK_DOLLARS=50.0
```

## Review Requirement

**This is a risk-cap/sizing-bound change and requires different-identity Tier 1 review per AGENTS.md §5-alt.** Self-review is NOT permitted for this change.

## Verification

Before enabling Kalshi trader:
1. Confirm `MAX_TRADE_RISK_DOLLARS` caps trade cost at $50 (5% of $1k bankroll)
2. Confirm Order 164 would have been sized at ~58 contracts ($50/86c) instead of 199.24 contracts ($173.03)
3. Run `pytest tests/test_risk.py -q -m "not data"` — all tests pass
4. Independent reviewer verifies the diff line-by-line
