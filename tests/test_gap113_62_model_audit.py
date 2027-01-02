#!/usr/bin/env python3
"""GAP113-62: DRY-only deep edge audit of model.py.

Prior suites mapped first (test_model.py, test_gap105_01, test_gap106_18,
test_gap108_24 third pass, test_gap110_11 fourth pass,
test_model_locked_share_independent, test_model_min_edge_floor,
test_ranking_model). This file pins only the edges those leave open:

  * gbm_probability is a plain alias of gbm_probability_yes_wins (same
    callable), so any rename of the primary must update callers that use
    the alias.
  * model_probability_from_market has NO momentum path: momentum (and
    locked_share with seconds_into_final_minute == 0) always returns None
    once past the flag-off early returns, because the only ws-present
    branch handles model_type == "gbm". A caller asking for a momentum
    probability gets None, not a number. Pinned as current behavior.
  * In the gbm flag-off branch, when both yes_bid and yes_ask are falsy,
    mid_yes is None, so model_probability_from_market returns 0.5 at the
    mid-None guard and never reaches the spot==strike gbm path (which
    would otherwise yield ~0.4993). With a positive yes_bid, the shortcut
    returns yes_bid/100 instead. Pinned as current behavior.
  * _black_scholes_d2_probability returns 0.5 when index_spot is
    non-positive (math.log raises ValueError on a negative/zero ratio).
    The public path masks this for spot/strike <= 0 earlier, but a
    negative index_bias_bps large enough to push index_spot <= 0 reaches
    the helper and yields 0.5 instead of 0.0/1.0.
  * model_probability_from_market range branch runs before the ws/flag
    logic, so a range ignores ws entirely (WSOK and WSNone identical)
    and is priced by the terminal-digital path, not the pricer.

Pure/mocked fixtures - no live network, keys, services, or production
source edits.
"""

import math
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import model  # noqa: E402
from market_finder import MarketInfo  # noqa: E402


def _market(mid_yes_bid=94, mid_yes_ask=96, minutes_left=15.0):
    return MarketInfo(
        ticker="KXBTC15M-MODEL", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=100.0,
        strike_type="greater", yes_bid=mid_yes_bid, yes_ask=mid_yes_ask,
        no_bid=4, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=minutes_left)


# =============================================================================
# alias identity
# =============================================================================

class TestAliasIdentity:
    def test_gbm_probability_is_same_callable_as_yes_wins(self):
        assert model.gbm_probability is model.gbm_probability_yes_wins
        assert model.gbm_probability(110.0, 100.0, 15.0) == \
            model.gbm_probability_yes_wins(110.0, 100.0, 15.0)


# =============================================================================
# momentum has no path in the dispatcher (reported gap)
# =============================================================================

class TestMomentumDispatcherGap:
    def test_momentum_returns_none_without_ws(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", False, raising=False)
        m = _market()
        assert model.model_probability_from_market(
            m, model_type="momentum", spot_price=105.0, strike=100.0,
            minutes_left=15.0, volatility=0.8, ws=None) is None

    def test_momentum_returns_none_even_with_ws(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", True, raising=False)
        m = _market()
        assert model.model_probability_from_market(
            m, model_type="momentum", spot_price=105.0, strike=100.0,
            minutes_left=15.0, volatility=0.8, ws=object()) is None

    def test_locked_share_with_zero_seconds_returns_none_without_ws(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", False, raising=False)
        m = _market()
        assert model.model_probability_from_market(
            m, model_type="locked_share", spot_price=105.0, strike=100.0,
            minutes_left=15.0, volatility=0.8,
            seconds_into_final_minute=0, ws=None) is None


# =============================================================================
# spot == strike mid handling
# =============================================================================

class TestSpotEqualsStrikeFallback:
    def test_spot_equals_strike_with_no_quotes_returns_half(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", False, raising=False)
        m = _market(mid_yes_bid=0, mid_yes_ask=0)
        result = model.model_probability_from_market(
            m, model_type="gbm", spot_price=100.0, strike=100.0,
            minutes_left=15.0, volatility=0.8,
            seconds_into_final_minute=0, ws=None)
        assert result == 0.5

    def test_spot_equals_strike_with_positive_bid_uses_market_mid(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", False, raising=False)
        m = _market(mid_yes_bid=60, mid_yes_ask=62)
        result = model.model_probability_from_market(
            m, model_type="gbm", spot_price=100.0, strike=100.0,
            minutes_left=15.0, volatility=0.8,
            seconds_into_final_minute=0, ws=None)
        assert result == 0.6


# =============================================================================
# _black_scholes_d2_probability non-positive index_spot edge
# =============================================================================

class TestBlackScholesHelperEdge:
    def test_non_positive_index_spot_returns_half(self):
        p = model._black_scholes_d2_probability(
            1.0 * (1.0 + (-10001) / 10_000.0), 100.0, 1.0 / (365 * 24 * 60),
            0.8, 0.05)
        assert p == 0.5

    def test_index_spot_zero_returns_half(self):
        p = model._black_scholes_d2_probability(0.0, 100.0, 1.0 / (365 * 24 * 60), 0.8, 0.05)
        assert p == 0.5


# =============================================================================
# range ignores ws (terminal digital path, not pricer)
# =============================================================================

class TestRangeIgnoresWs:
    def test_range_same_with_and_without_ws(self, monkeypatch):
        monkeypatch.setattr("config.FINAL_MINUTE_PRICER_ENABLED", True, raising=False)
        m = _market()
        a = model.model_probability_from_market(
            m, model_type="range", spot_price=105.0, strike=100.0,
            lower_strike=95.0, upper_strike=105.0, minutes_left=15.0,
            volatility=0.8, ws=None)
        b = model.model_probability_from_market(
            m, model_type="range", spot_price=105.0, strike=100.0,
            lower_strike=95.0, upper_strike=105.0, minutes_left=15.0,
            volatility=0.8, ws=object())
        assert a is not None and b is not None
        assert a == b
