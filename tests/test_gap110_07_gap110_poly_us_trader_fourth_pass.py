#!/usr/bin/env python3
"""Gap110-07 fourth-pass edge audit of poly_us_trader.py.

Existing suites (test_gap64_23 maker_refusal_reason, test_poly_us_trader,
test_poly_us_incentives, test_poly_us_stream, test_poly_us_tape_rotation,
test_poly_us_recorder_depth, test_poly_daily_slug_filter) cover:
maker_refusal_reason all classes, price_for_maker_entry, stream parse,
recorder, tape rotation, incentives score/reward/settings, daily slug filter
(keep/drop sets pinned against real slugs).

This file adds ONLY the gaps those leave open:

  G1 _amount_float(amount): None, missing "value", invalid value (non-numeric
     string, None value, list value), valid value strings.
  G2 _book_yes_prices(book): None input, non-dict input, current API format
     (marketData.bestBid/bestAsk), legacy format (bbo.yes_bid/yes_ask), empty
     dict, current format with missing fields falls to legacy.
  G3 _round_cents_half_even(dollars): banker's rounding at exact half-cent
     boundaries (0.005 -> 0.00, 0.015 -> 0.02, 0.025 -> 0.02), exact cents,
     negative values, very large values.
  G4 _refusal_float(value): None, non-numeric string, bool (True/False), valid
     numeric strings, valid numbers.
  G5 _poly_asset(slug, symbol): known asset from symbol, known asset from slug,
     unknown asset returns "", case insensitivity, empty symbol falls back to
     slug, unknown slug returns "".
  G6 _daily_crypto_slug_excluded(slug): empty/None slug, "-above-day-" slug,
     "-below-day-" slug, regular 15m slug, hourly updown slug, multi-match.
  G7 market_end_dt(market): windowEnd wins over endDate, endDate only,
     tz-naive date localized to UTC, invalid date string, missing both keys,
     empty dict, None candidate values.
  G8 _orch_rm_rerank_opportunities: config disabled returns base sort, empty
     list, single item, weights load exception -> fail-open base order, weights
     empty -> base order.
  G9 _sleep_with_watchdog: zero seconds returns immediately, small seconds,
     negative seconds returns immediately.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

# poly_us_trader imports polymarket_us_client which may not be installed;
# skip at module level rather than erroring.
pytest.importorskip("polymarket_us")

import poly_us_trader as put


# ---------------------------------------------------------------------------
# G1 - _amount_float
# ---------------------------------------------------------------------------

class TestAmountFloat:
    def test_none_returns_none(self):
        assert put._amount_float(None) is None

    def test_missing_value_returns_none(self):
        assert put._amount_float({"currency": "USD"}) is None

    def test_empty_dict_returns_none(self):
        assert put._amount_float({}) is None

    def test_valid_value_string(self):
        assert put._amount_float({"value": "0.0100", "currency": "USD"}) == 0.01

    def test_valid_value_float(self):
        assert put._amount_float({"value": 42.5}) == 42.5

    def test_non_numeric_value_returns_none(self):
        assert put._amount_float({"value": "not-a-number"}) is None

    def test_none_value_returns_none(self):
        assert put._amount_float({"value": None}) is None

    def test_list_value_returns_none(self):
        assert put._amount_float({"value": [1, 2, 3]}) is None


# ---------------------------------------------------------------------------
# G2 - _book_yes_prices
# ---------------------------------------------------------------------------

class TestBookYesPrices:
    def test_none_input(self):
        assert put._book_yes_prices(None) == (None, None)

    def test_non_dict_input(self):
        assert put._book_yes_prices("not a dict") == (None, None)
        assert put._book_yes_prices([1, 2, 3]) == (None, None)

    def test_empty_dict(self):
        assert put._book_yes_prices({}) == (None, None)

    def test_legacy_format(self):
        book = {"bbo": {"yes_bid": 0.50, "yes_ask": 0.52}}
        assert put._book_yes_prices(book) == (0.50, 0.52)

    def test_legacy_format_book_is_bbo(self):
        # When bbo is not a dict, the book itself is used
        book = {"yes_bid": 0.40, "yes_ask": 0.60}
        assert put._book_yes_prices(book) == (0.40, 0.60)

    def test_current_api_format(self):
        book = {
            "marketData": {
                "bestBid": {"value": "0.55", "currency": "USD"},
                "bestAsk": {"value": "0.57", "currency": "USD"},
            }
        }
        assert put._book_yes_prices(book) == (0.55, 0.57)

    def test_current_api_format_bid_only(self):
        book = {"marketData": {"bestBid": {"value": "0.55", "currency": "USD"}}}
        assert put._book_yes_prices(book) == (0.55, None)

    def test_current_api_format_ask_only(self):
        book = {"marketData": {"bestAsk": {"value": "0.57", "currency": "USD"}}}
        assert put._book_yes_prices(book) == (None, 0.57)

    def test_current_api_falls_back_to_legacy(self):
        # marketData present but no readable fields -> try legacy bbo
        book = {
            "marketData": {"bestBid": {"value": "bad"}},
            "bbo": {"yes_bid": 0.30, "yes_ask": 0.32},
        }
        assert put._book_yes_prices(book) == (0.30, 0.32)


# ---------------------------------------------------------------------------
# G3 - _round_cents_half_even
# ---------------------------------------------------------------------------

class TestRoundCentsHalfEven:
    def test_exact_half_cent_rounds_to_even(self):
        # 0.005 -> 0.00 (0 is even)
        assert put._round_cents_half_even(0.005) == 0.00
        # 0.015 -> 0.02 (2 is even)
        assert put._round_cents_half_even(0.015) == 0.02
        # 0.025 -> 0.02 (2 is even)
        assert put._round_cents_half_even(0.025) == 0.02
        # 0.035 -> 0.04 (4 is even)
        assert put._round_cents_half_even(0.035) == 0.04

    def test_exact_cents_unchanged(self):
        assert put._round_cents_half_even(0.10) == 0.10
        assert put._round_cents_half_even(1.00) == 1.00
        assert put._round_cents_half_even(123.45) == 123.45

    def test_round_up(self):
        assert put._round_cents_half_even(0.006) == 0.01
        assert put._round_cents_half_even(0.126) == 0.13

    def test_round_down(self):
        assert put._round_cents_half_even(0.004) == 0.00
        assert put._round_cents_half_even(0.124) == 0.12

    def test_negative_values(self):
        assert put._round_cents_half_even(-0.005) == -0.00  # -0.0 == 0.0
        assert put._round_cents_half_even(-0.015) == -0.02

    def test_zero(self):
        assert put._round_cents_half_even(0.0) == 0.0

    def test_very_large_value(self):
        assert put._round_cents_half_even(999999.995) == 1000000.0


# ---------------------------------------------------------------------------
# G4 - _refusal_float
# ---------------------------------------------------------------------------

class TestRefusalFloat:
    def test_none_returns_none(self):
        assert put._refusal_float(None) is None

    def test_non_numeric_string_returns_none(self):
        assert put._refusal_float("not-a-number") is None
        assert put._refusal_float("") is None

    def test_bool_true_returns_one(self):
        # bool is an int subclass; float(True) == 1.0
        assert put._refusal_float(True) == 1.0

    def test_bool_false_returns_zero(self):
        assert put._refusal_float(False) == 0.0

    def test_valid_numeric_string(self):
        assert put._refusal_float("0.50") == 0.50
        assert put._refusal_float("42") == 42.0

    def test_valid_number(self):
        assert put._refusal_float(0.50) == 0.50
        assert put._refusal_float(42) == 42.0

    def test_nan_returns_nan(self):
        # float("nan") succeeds, so NaN passes through
        result = put._refusal_float(float("nan"))
        assert math.isnan(result)


# ---------------------------------------------------------------------------
# G5 - _poly_asset
# ---------------------------------------------------------------------------

class TestPolyAsset:
    def setup_method(self):
        # _POLY_KNOWN_ASSETS = {"BTC", "ETH", "SOL", "XRP", "DOGE", "BNB",
        #                       "HYPE", "ZEC", "NEAR"}
        pass

    def test_known_asset_from_symbol(self):
        assert put._poly_asset("anything", symbol="BTC") == "BTC"

    def test_known_asset_from_slug(self):
        assert put._poly_asset("KXBTC15M-26NOV15-AB") == "BTC"

    def test_unknown_asset_returns_empty(self):
        assert put._poly_asset("KXUNKNOWN15M-AB") == ""

    def test_case_insensitive_symbol(self):
        assert put._poly_asset("anything", symbol="btc") == "BTC"

    def test_empty_symbol_falls_back_to_slug(self):
        assert put._poly_asset("KXETH15M-XY", symbol="") == "ETH"

    def test_unknown_slug_returns_empty(self):
        assert put._poly_asset("KXZZZ15M-AB") == ""

    def test_none_symbol(self):
        # symbol=None -> str(None or "") = "" -> falls back to slug
        assert put._poly_asset("KXBTC15M-XY", symbol=None) == "BTC"


# ---------------------------------------------------------------------------
# G6 - _daily_crypto_slug_excluded
# ---------------------------------------------------------------------------

class TestDailyCryptoSlugExcluded:
    def test_none_slug(self):
        assert put._daily_crypto_slug_excluded(None) is False

    def test_empty_slug(self):
        assert put._daily_crypto_slug_excluded("") is False

    def test_above_day_slug_excluded(self):
        assert put._daily_crypto_slug_excluded("BTC-above-day-26DEC") is True

    def test_below_day_slug_excluded(self):
        assert put._daily_crypto_slug_excluded("ETH-below-day-26DEC") is True

    def test_regular_slug_not_excluded(self):
        assert put._daily_crypto_slug_excluded("KXBTC15M-26NOV15-AB") is False

    def test_hourly_updown_not_excluded(self):
        assert put._daily_crypto_slug_excluded("KXBTC1H-26DEC15-AB") is False

    def test_multiple_above_day_matches(self):
        assert put._daily_crypto_slug_excluded("X-above-day-Y-above-day-Z") is True


# ---------------------------------------------------------------------------
# G7 - market_end_dt
# ---------------------------------------------------------------------------

class TestMarketEndDt:
    def test_window_end_wins_over_end_date(self):
        market = {
            "assetPriceTerms": {"windowEnd": "2026-12-30T10:00:00Z"},
            "endDate": "2026-12-31T10:00:00Z",
        }
        result = put.market_end_dt(market)
        assert result == datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)

    def test_end_date_only(self):
        market = {"endDate": "2026-12-31T15:30:00Z"}
        result = put.market_end_dt(market)
        assert result == datetime(2026, 12, 31, 15, 30, 0, tzinfo=timezone.utc)

    def test_tz_naive_localized_to_utc(self):
        market = {"endDate": "2026-12-31T15:30:00"}
        result = put.market_end_dt(market)
        assert result.tzinfo is not None
        assert result == datetime(2026, 12, 31, 15, 30, 0, tzinfo=timezone.utc)

    def test_invalid_date_returns_none(self):
        market = {"endDate": "not-a-date"}
        assert put.market_end_dt(market) is None

    def test_missing_both_keys(self):
        assert put.market_end_dt({}) is None

    def test_empty_dict(self):
        assert put.market_end_dt({}) is None

    def test_none_candidate_values(self):
        market = {"assetPriceTerms": {"windowEnd": None}, "endDate": None}
        assert put.market_end_dt(market) is None

    def test_window_end_invalid_end_date_valid(self):
        market = {
            "assetPriceTerms": {"windowEnd": "garbage"},
            "endDate": "2026-12-30T12:00:00Z",
        }
        result = put.market_end_dt(market)
        assert result == datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# G8 - _orch_rm_rerank_opportunities
# ---------------------------------------------------------------------------

class TestOrchRmRerank:
    def setup_method(self):
        # Reset config between tests
        self._orig_enabled = getattr(put.config, "ORCH_RM_RERANK_ENABLED", True)

    def teardown_method(self):
        put.config.ORCH_RM_RERANK_ENABLED = self._orig_enabled

    def test_disabled_returns_base_sort(self):
        put.config.ORCH_RM_RERANK_ENABLED = False
        opps = [{"price": 0.90}, {"price": 0.70}, {"price": 0.80}]
        result = put._orch_rm_rerank_opportunities(opps, lambda o: o["price"])
        # Base sort by price ascending
        assert [o["price"] for o in result] == [0.70, 0.80, 0.90]

    def test_empty_list(self):
        put.config.ORCH_RM_RERANK_ENABLED = False
        assert put._orch_rm_rerank_opportunities([], lambda o: o.get("x", 0)) == []

    def test_single_item(self):
        put.config.ORCH_RM_RERANK_ENABLED = False
        opps = [{"price": 0.50}]
        result = put._orch_rm_rerank_opportunities(opps, lambda o: o["price"])
        assert result == opps

    def test_weights_exception_fail_open(self, monkeypatch):
        put.config.ORCH_RM_RERANK_ENABLED = True

        def boom(*a, **k):
            raise ImportError("orch_rm not available")

        monkeypatch.setattr("scripts.orch_rm.load_reward_weights", boom)
        opps = [{"price": 0.90}, {"price": 0.70}]
        result = put._orch_rm_rerank_opportunities(opps, lambda o: o["price"])
        assert [o["price"] for o in result] == [0.70, 0.90]

    def test_weights_empty_fail_open(self, monkeypatch):
        put.config.ORCH_RM_RERANK_ENABLED = True

        def empty_weights(*a, **k):
            return {}

        monkeypatch.setattr("scripts.orch_rm.load_reward_weights", empty_weights)
        opps = [{"price": 0.90}, {"price": 0.70}]
        result = put._orch_rm_rerank_opportunities(opps, lambda o: o["price"])
        assert [o["price"] for o in result] == [0.70, 0.90]


# ---------------------------------------------------------------------------
# G9 - _sleep_with_watchdog
# ---------------------------------------------------------------------------

class TestSleepWithWatchdog:
    def test_zero_seconds_returns_immediately(self, monkeypatch):
        slept = []
        monkeypatch.setattr(put.time, "sleep", lambda s: slept.append(s))
        monkeypatch.setattr(put, "systemd_notify", lambda *a, **k: None)
        put._sleep_with_watchdog(0.0)
        assert slept == []

    def test_small_seconds_one_chunk(self, monkeypatch):
        slept = []
        monkeypatch.setattr(put.time, "sleep", lambda s: slept.append(s))
        monkeypatch.setattr(put, "systemd_notify", lambda *a, **k: None)
        put._sleep_with_watchdog(5.0, chunk=30.0)
        assert slept == [5.0]

    def test_negative_seconds_returns_immediately(self, monkeypatch):
        slept = []
        monkeypatch.setattr(put.time, "sleep", lambda s: slept.append(s))
        monkeypatch.setattr(put, "systemd_notify", lambda *a, **k: None)
        put._sleep_with_watchdog(-1.0)
        assert slept == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
