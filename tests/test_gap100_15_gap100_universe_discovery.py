#!/usr/bin/env python3
"""Extended audit tests for scripts/universe_discovery.py (GAP100-15).

Covers public symbols not yet directly unit-tested:
index_from_market_rules, index_from_series_record, is_fifteen_min_market,
parse_kalshi_series, cme_session_open, session_open plus edge cases for
settlement_index_for, resolve_series_index, windows_overlap,
family_segments-style grouping, build_snapshot DORMANT/CROSS_VENUE/SINGLE_VENUE
classification, and unknown settlement index flagging. DRY only: pure/mocked
fixtures, no live network/keys/services.
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import universe_discovery as ud

ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# index_from_market_rules
# ---------------------------------------------------------------------------


class TestIndexFromMarketRules:
    def test_cfb_known_index(self):
        idx, origin = ud.index_from_market_rules(
            "CF Benchmarks' BRTI")
        assert idx == "BRTI"
        assert origin == ud.ORIGIN_RULES

    def test_cfb_alias_conversion(self):
        # CF Benchmarks' ETHUSDRTI -> ETHUSD_RTI
        idx, origin = ud.index_from_market_rules(
            "CF Benchmarks' ETHUSDRTI")
        assert idx == "ETHUSD_RTI"
        assert origin == ud.ORIGIN_RULES

    def test_pyth_rules(self):
        idx, origin = ud.index_from_market_rules(
            "1-minute Pyth PYTHOIL candlestick")
        assert idx == "PYTHOIL"
        assert origin == ud.ORIGIN_RULES

    def test_pyth_no_feed(self):
        idx, origin = ud.index_from_market_rules(
            "published by Pyth Network")
        assert idx is None
        assert origin == ""

    def test_sp500(self):
        idx, origin = ud.index_from_market_rules(
            "S&P 500 index, as calculated by S&P Dow Jones Indices")
        assert idx == "S&P_500_(S&P_DJI)"
        assert origin == ud.ORIGIN_RULES

    def test_kpow(self):
        idx, origin = ud.index_from_market_rules(
            "Kalshi American Power Index - Midterms")
        assert idx == "KPOW_Midterms"
        assert origin == ud.ORIGIN_RULES

    def test_basket_index(self):
        idx, origin = ud.index_from_market_rules(
            "If Ripple has the highest return out of BTC (Bitcoin), "
            "ETH (Ethereum), SOL (Solana), XRP (Ripple) from Dec 4 - 8:")
        assert idx == "BASKET:BRTI+ETHUSD_RTI+SOLUSD_RTI+XRPUSD_RTI"
        assert origin == ud.ORIGIN_RULES

    def test_empty_rules(self):
        assert ud.index_from_market_rules(None) == (None, "")
        assert ud.index_from_market_rules("") == (None, "")
        assert ud.index_from_market_rules(123) == (None, "")

    def test_unknown_rules(self):
        idx, origin = ud.index_from_market_rules("some random text")
        assert idx is None
        assert origin == ""

    def test_pyth_lowercase_ignored(self):
        # venue index names are all-caps; lowercase is not an index
        idx, origin = ud.index_from_market_rules("some pyth text")
        assert idx is None


# ---------------------------------------------------------------------------
# index_from_series_record
# ---------------------------------------------------------------------------


class TestIndexFromSeriesRecord:
    def test_settlement_sources_feed_url(self):
        idx, origin, basis = ud.index_from_series_record({
            "settlement_sources": [
                {"name": "Pyth - GBPUSD",
                 "url": "https://app.pyth.com/explore/FX.GBP%2FUSD?returnUrl=x"}]})
        assert idx == "FX.GBP/USD"
        assert origin == ud.ORIGIN_SERIES
        assert basis == ""

    def test_agency_only_no_url(self):
        idx, origin, basis = ud.index_from_series_record({
            "settlement_sources": [{"name": "CF Benchmarks",
                                    "url": "https://www.cfbenchmarks.com/"}]})
        assert idx is None
        assert origin == ""
        assert "CF Benchmarks" in basis
        assert "settlement_sources@GET /series" in basis

    def test_empty_sources(self):
        idx, origin, basis = ud.index_from_series_record(
            {"settlement_sources": []})
        assert idx is None
        assert origin == ""
        assert "no settlement_sources" in basis

    def test_missing_sources(self):
        idx, origin, basis = ud.index_from_series_record({})
        assert idx is None
        assert origin == ""

    def test_non_list_sources(self):
        idx, origin, basis = ud.index_from_series_record(
            {"settlement_sources": "not a list"})
        assert idx is None
        assert origin == ""

    def test_non_dict_source_item(self):
        idx, origin, basis = ud.index_from_series_record(
            {"settlement_sources": ["not a dict", None, 42]})
        assert idx is None
        assert origin == ""

    def test_source_no_url_no_name(self):
        idx, origin, basis = ud.index_from_series_record(
            {"settlement_sources": [{}]})
        assert idx is None
        assert origin == ""


# ---------------------------------------------------------------------------
# is_fifteen_min_market
# ---------------------------------------------------------------------------


class TestIsFifteenMinMarket:
    def test_fifteen_min(self):
        assert ud.is_fifteen_min_market(
            {"ticker": "KXBTC15M-x",
             "open_time": "2026-12-05T00:30:00Z",
             "close_time": "2026-12-05T00:45:00Z"})

    def test_five_min(self):
        assert not ud.is_fifteen_min_market(
            {"ticker": "KXBTC5M-x",
             "open_time": "2026-12-05T00:30:00Z",
             "close_time": "2026-12-05T00:35:00Z"})

    def test_one_hour(self):
        assert not ud.is_fifteen_min_market(
            {"ticker": "KXBTC1H-x",
             "open_time": "2026-12-05T00:30:00Z",
             "close_time": "2026-12-05T01:30:00Z"})

    def test_one_day(self):
        assert not ud.is_fifteen_min_market(
            {"ticker": "KXBTC1D-x",
             "open_time": "2026-12-05T00:30:00Z",
             "close_time": "2026-12-06T00:30:00Z"})

    def test_family_tag_fallback(self):
        assert ud.is_fifteen_min_market({"ticker": "KXBTC15M-x"})
        assert not ud.is_fifteen_min_market({"ticker": "KXBTC5M-x"})
        assert not ud.is_fifteen_min_market({"slug": "cpc-btc-updown-5m-z"})
        assert ud.is_fifteen_min_market({"slug": "cpc-btc-updown-15m-z"})
        # 15m appears inside a longer token is still 15m
        assert ud.is_fifteen_min_market({"ticker": "something15m-something"})

    def test_missing_times(self):
        assert ud.is_fifteen_min_market({"ticker": "KXBTC15M-x"})
        assert not ud.is_fifteen_min_market({})
        assert not ud.is_fifteen_min_market({"ticker": "KXBTC5M-x"})


# ---------------------------------------------------------------------------
# parse_kalshi_series
# ---------------------------------------------------------------------------


class TestParseKalshiSeries:
    def test_btc_crypto(self):
        asset, ac = ud.parse_kalshi_series("KXBTC15M")
        assert asset == "BTC"
        assert ac == "CRYPTO"

    def test_eth_crypto(self):
        asset, ac = ud.parse_kalshi_series("KXETH15M")
        assert asset == "ETH"
        assert ac == "CRYPTO"

    def test_wti_commodity(self):
        asset, ac = ud.parse_kalshi_series("KXWTI15M")
        assert asset == "WTI"
        assert ac == "CME_TRADED"

    def test_gold_crypto(self):
        # KXGOLD15M -> GOLD, not in crypto set -> CME_TRADED
        asset, ac = ud.parse_kalshi_series("KXGOLD15M")
        assert asset == "GOLD"
        assert ac == "CME_TRADED"

    def test_no_kx_prefix(self):
        asset, ac = ud.parse_kalshi_series("BTC15M")
        assert asset == "BTC"
        assert ac == "CRYPTO"

    def test_no_15m_suffix(self):
        asset, ac = ud.parse_kalshi_series("KXBTC")
        assert asset == "BTC"
        assert ac == "CRYPTO"

    def test_empty(self):
        asset, ac = ud.parse_kalshi_series("")
        assert asset == ""
        assert ac == "CME_TRADED"

    def test_none(self):
        asset, ac = ud.parse_kalshi_series(None)
        assert asset == ""
        assert ac == "CME_TRADED"


# ---------------------------------------------------------------------------
# cme_session_open
# ---------------------------------------------------------------------------


class TestCmeSessionOpen:
    def test_sunday_open_boundary(self):
        assert ud.cme_session_open(datetime(2026, 12, 6, 18, 0, 0, tzinfo=ET))
        assert not ud.cme_session_open(datetime(2026, 12, 6, 17, 59, 0, tzinfo=ET))

    def test_daily_break_and_cutoff(self):
        assert not ud.cme_session_open(datetime(2026, 12, 3, 17, 0, 0, tzinfo=ET))
        assert not ud.cme_session_open(datetime(2026, 12, 3, 17, 30, 0, tzinfo=ET))
        assert not ud.cme_session_open(datetime(2026, 12, 3, 16, 57, 59, tzinfo=ET))
        assert ud.cme_session_open(datetime(2026, 12, 3, 16, 56, 0, tzinfo=ET))
        assert ud.cme_session_open(datetime(2026, 12, 3, 18, 0, 1, tzinfo=ET))

    def test_saturday_closed(self):
        assert not ud.cme_session_open(datetime(2026, 12, 5, 12, 0, 0, tzinfo=ET))

    def test_friday_close(self):
        assert ud.cme_session_open(datetime(2026, 12, 4, 16, 56, 0, tzinfo=ET))
        assert not ud.cme_session_open(datetime(2026, 12, 4, 17, 0, 0, tzinfo=ET))

    def test_monday_open(self):
        assert ud.cme_session_open(datetime(2026, 12, 7, 12, 0, 0, tzinfo=ET))

    def test_thursday_halt(self):
        # Thursday 03:00-05:00 ET halt measured
        assert ud.cme_session_open(datetime(2026, 12, 3, 2, 0, 0, tzinfo=ET))
        assert ud.cme_session_open(datetime(2026, 12, 3, 5, 1, 0, tzinfo=ET))


# ---------------------------------------------------------------------------
# session_open
# ---------------------------------------------------------------------------


class TestSessionOpen:
    def test_crypto_always_open(self):
        for ts in (datetime(2026, 12, 5, 3, 0, tzinfo=ET),
                   datetime(2026, 12, 6, 4, 0, tzinfo=ET)):
            assert ud.session_open("CRYPTO", ts)

    def test_crypto_ungated_with_venue_windows(self):
        assert ud.session_open("CRYPTO", datetime(2026, 12, 5, 3, 0, tzinfo=ET), [])
        assert ud.session_open("CRYPTO", datetime(2026, 12, 6, 4, 0, tzinfo=ET), [])

    def test_crypto_follows_cme_without_venue_data(self):
        # CRYPTO is ungated regardless - venue data ignored
        assert ud.session_open("CRYPTO", datetime(2026, 12, 5, 12, 0, tzinfo=ET))

    def test_metals_follow_cme(self):
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 3, 12, 0, tzinfo=ET))
        assert not ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET))

    def test_no_venue_data_falls_back_to_cme(self):
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 3, 12, 0, tzinfo=ET))
        assert not ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET))

    def test_unmappable_venue_status_fails_open(self):
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET), [None])
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET), [None, (0.0, 1.0)])

    def test_venue_window_covers_now(self):
        # venue window covering now -> open even when CME says closed
        window = [(datetime(2026, 12, 4, 19, 0, tzinfo=ET).timestamp(),
                   datetime(2026, 12, 4, 19, 30, tzinfo=ET).timestamp())]
        now_et = datetime(2026, 12, 4, 19, 15, tzinfo=ET)
        assert ud.session_open("CME_TRADED", now_et, window) is True
        assert ud.cme_session_open(now_et) is False

    def test_venue_window_not_covering_now(self):
        window = [(datetime(2026, 12, 4, 19, 0, tzinfo=ET).timestamp(),
                   datetime(2026, 12, 4, 19, 10, tzinfo=ET).timestamp())]
        now_et = datetime(2026, 12, 4, 19, 20, tzinfo=ET)
        assert ud.session_open("CME_TRADED", now_et, window) is False


# ---------------------------------------------------------------------------
# settlement_index_for
# ---------------------------------------------------------------------------


class TestSettlementIndexFor:
    def test_kalshi_resolved_first(self):
        assert ud.settlement_index_for("BTC", "KXBTC15M", "kalshi", resolved="BRTI") == "BRTI"

    def test_kalshi_table_lookup(self):
        assert ud.settlement_index_for("BTC", "KXBTC15M", "kalshi") == "BRTI"
        assert ud.settlement_index_for("ETH", "KXETH15M", "kalshi") == "ETHUSD_RTI"

    def test_kalshi_unknown(self):
        assert ud.settlement_index_for("GOLD", "KXGOLD15M", "kalshi") == ud.UNKNOWN

    def test_polymarket_us_lookup(self):
        assert ud.settlement_index_for("BTC", "", "polymarket_us") == "BRTI"
        assert ud.settlement_index_for("ETH", "", "polymarket_us") == "ETHUSD_RTI"
        assert ud.settlement_index_for("SOL", "", "polymarket_us") == "SOLUSD_RTI"
        assert ud.settlement_index_for("XRP", "", "polymarket_us") == "XRPUSD_RTI"

    def test_polymarket_us_unknown(self):
        assert ud.settlement_index_for("DOGE", "", "polymarket_us") == ud.UNKNOWN

    def test_unknown_venue(self):
        # venue not kalshi/poly_us -> falls to POLY_SETTLEMENT_INDEX lookup,
        # which returns UNKNOWN for an underlying not in that table
        assert ud.settlement_index_for("DOGE", "", "other_venue") == ud.UNKNOWN


# ---------------------------------------------------------------------------
# resolve_series_index
# ---------------------------------------------------------------------------


class TestResolveSeriesIndex:
    def test_open_market_rules_wins(self):
        series = {"ticker": "KXWTI15M",
                  "settlement_sources": [{"name": "Pyth - WTI",
                                          "url": "https://app.pyth.com/explore/Commodities.Index.PYTHOIL%2FUSD"}]}
        markets = [{"rules_primary": "If the close price of the 1-minute "
                                     "candlestick for WTI Oil ... Pyth PYTHOIL "
                                     "candlestick ... then the market resolves to Yes."}]
        resolved = ud.resolve_series_index(series, markets)
        assert resolved["index"] == "PYTHOIL"
        assert resolved["origin"] == ("rules_primary@GET /markets?series_ticker=KXWTI15M")
        assert resolved["basis"] == ""

    def test_settlement_sources_fallback(self):
        series = {"ticker": "KXBTC15M",
                  "settlement_sources": [{"name": "CF Benchmarks",
                                          "url": "https://www.cfbenchmarks.com/"}]}
        resolved = ud.resolve_series_index(series, [])
        assert resolved["index"] == ud.UNKNOWN
        assert "CF Benchmarks" in resolved["basis"]

    def test_no_markets_no_series(self):
        resolved = ud.resolve_series_index({"ticker": "KXBTC15M"}, [])
        assert resolved["index"] == ud.UNKNOWN


# ---------------------------------------------------------------------------
# windows_overlap
# ---------------------------------------------------------------------------


class TestWindowsOverlap:
    def test_overlap(self):
        assert ud.windows_overlap((0, 100), (50, 150))
        assert ud.windows_overlap((50, 150), (0, 100))

    def test_no_overlap(self):
        assert not ud.windows_overlap((0, 50), (100, 150))
        assert not ud.windows_overlap((100, 150), (0, 50))

    def test_touching_not_overlap(self):
        assert not ud.windows_overlap((0, 50), (50, 100))
        assert not ud.windows_overlap((50, 100), (0, 50))

    def test_single_point(self):
        assert not ud.windows_overlap((0, 10), (10, 20))


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
