"""Ranking markets (Coin Race) must never reach the scalar GBM path.

KXCRYPTOLEAD15M settles on argmax relative return across five coins with
tie payouts ($1/n rounded down), so P(S_T >= K) is structurally inapplicable.
The guard in gates.evaluate_entry denies on categorical custom_strike.
"""
from datetime import datetime, timezone
from unittest.mock import patch

import config
from gates import evaluate_entry
from market_finder import MarketInfo


def _coin_race_market():
    return MarketInfo(
        ticker="KXCRYPTOLEAD15M-26DEC141700-SOL", series="KXCRYPTOLEAD15M",
        close_time=datetime.now(timezone.utc), strike=0.0,
        strike_type="custom",
        yes_bid=14, yes_ask=15, no_bid=82, no_ask=83,
        yes_liquidity=100, no_liquidity=100, minutes_left=8.0,
        bracket_role="MAIN",
        raw={"event_ticker": "KXCRYPTOLEAD15M-26DEC141700",
             "custom_strike": {"Cryptocurrency": "SOL"}},
    )


def test_ranking_market_would_block_in_shadow_mode():
    with patch.object(config, "GATES_SHADOW_MODE", True):
        result = evaluate_entry(_coin_race_market())
    assert result.allowed  # shadow mode reports, does not enforce
    assert result.metrics.get("decision") == "would_block"
    assert any("ranking market" in r for r in result.reasons)


def test_ranking_market_denied_by_structure():
    # The repo .env baseline may run shadow mode; assert on the block reason
    # (and would_block), which carries in both modes.
    with patch.object(config, "GATES_SHADOW_MODE", False):
        result = evaluate_entry(_coin_race_market())
    assert not result.allowed
    assert any("ranking market" in r for r in result.reasons)


def test_numeric_custom_strike_not_denied_as_ranking():
    # A custom strike that is genuinely numeric (e.g. a threshold) keeps the
    # normal path; only the categorical dict is the ranking structure.
    mkt = _coin_race_market()
    mkt.raw = dict(mkt.raw, custom_strike={"Threshold": 67000.0})
    result = evaluate_entry(mkt)
    assert not any("ranking market" in r for r in result.reasons)


def test_plain_binary_market_not_denied_as_ranking():
    mkt = _coin_race_market()
    mkt.series = "KXBTC15M"
    mkt.ticker = "KXBTC15M-26DEC141700"
    mkt.strike_type = "greater"
    mkt.strike = 67000.0
    mkt.raw = {"event_ticker": "KXBTC15M-26DEC141700"}
    result = evaluate_entry(mkt)
    assert not any("ranking market" in r for r in result.reasons)
