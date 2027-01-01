#!/usr/bin/env python3
"""GAP101-14: scripts/universe_discovery.py - extended edge audit.

Covers edges of the six public symbols NOT already pinned by
tests/test_gap62_10_gap62_universe_discovery.py (basics + cutoff boundaries),
tests/test_gap100_15_gap100_universe_discovery.py (basics) and
tests/test_universe_discovery.py (venue-measured gate/snapshot):

  * index_from_market_rules: precedence (Pyth over basket, CFB over Pyth) and
    the CFB regex without an apostrophe.
  * index_from_series_record: multiple sources (a feed later in the list is
    used when the first source is agency-only), the joined agency basis when
    no source has a feed, and a nameless source that carries a feed.
  * is_fifteen_min_market: 899s/901s rejected (exactly 900 only), mixed UTC
    offsets still 900, unparseable times fall back to the slug.
  * parse_kalshi_series: degenerate "KX"/"KX15M" inputs yield an empty asset.
  * cme_session_open: the exact 18:00:00 break-end instant is open.
  * session_open: window boundaries (left inclusive, right exclusive), multiple
    windows (one covers), and an empty window list closes the CME gate.

CURRENT BEHAVIOR pinned where the code has no validation (not a desired
contract): parse_kalshi_series("KX"/"KX15M") -> ("", "CME_TRADED") and
session_open(..., []) -> False for a non-CRYPTO asset. build_snapshot pads
None for a listed side with fewer windows than markets, so an empty window
list only arises for a side with no venue markets (dormant).

Research (parallel-search 2026-01-01T20:32Z, 2 HTTP 200): CME Globex regular
hours are Sun 18:00 - Fri 17:00 ET with a Mon-Thu 17:00-18:00 ET break, so
the 18:00:00 boundary and the 16:57 cutoff are calendar facts; the Thursday
03:00-05:00 ET halt is venue data, not CME calendar, so cme_session_open
correctly stays a pure calendar and session_open uses venue windows. Kalshi
crypto settles on CF Benchmarks indexes named in rules_primary, validating the
index parsing. DRY-only: no production edits.

Pure/mocked: no file/network/keys/services.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import universe_discovery as ud

ET = ZoneInfo("America/New_York")


def _epoch(dt: datetime) -> float:
    return dt.timestamp()


# ---------------------------------------------------------------------------
# index_from_market_rules - precedence and regex edges
# ---------------------------------------------------------------------------


class TestIndexFromMarketRulesPrecedence:
    def test_pyth_beats_basket_when_both_present(self):
        # the Pyth branch runs before the basket branch
        idx, origin = ud.index_from_market_rules(
            "1-minute Pyth PYTHOIL candlestick ... highest return out of BTC "
            "and ETH from Dec 4 - 8:")
        assert idx == "PYTHOIL"
        assert origin == ud.ORIGIN_RULES

    def test_cfb_beats_pyth_when_both_present(self):
        # the CF Benchmarks branch runs before the Pyth branch
        idx, origin = ud.index_from_market_rules(
            "CF Benchmarks' BRTI index, also 1-minute Pyth PYTHOIL candlestick")
        assert idx == "BRTI"
        assert origin == ud.ORIGIN_RULES

    def test_cfb_regex_without_apostrophe(self):
        # the apostrophe in "Benchmarks'" is optional in the CFB regex
        idx, origin = ud.index_from_market_rules("CF Benchmarks BRTI index")
        assert idx == "BRTI"
        assert origin == ud.ORIGIN_RULES


# ---------------------------------------------------------------------------
# index_from_series_record - multiple sources
# ---------------------------------------------------------------------------


class TestIndexFromSeriesRecordMultiSource:
    def test_later_source_feed_used_when_first_agency_only(self):
        # feeds are collected across all sources; the first feed wins
        idx, origin, basis = ud.index_from_series_record({
            "settlement_sources": [
                {"name": "CF Benchmarks",
                 "url": "https://www.cfbenchmarks.com/"},
                {"name": "Pyth - X",
                 "url": "https://app.pyth.com/explore/X%2FY"}]})
        assert idx == "X/Y"
        assert origin == ud.ORIGIN_SERIES
        assert basis == ""

    def test_basis_joins_multiple_agency_names_when_no_feed(self):
        idx, origin, basis = ud.index_from_series_record({
            "settlement_sources": [
                {"name": "CF Benchmarks",
                 "url": "https://www.cfbenchmarks.com/"},
                {"name": "Pyth Network",
                 "url": "https://www.pyth.network/"}]})
        assert idx is None
        assert origin == ""
        # both names are joined with "; " inside the quoted agency list
        assert "CF Benchmarks; Pyth Network" in basis
        assert ud.ORIGIN_SERIES in basis

    def test_nameless_source_with_feed_still_resolves(self):
        idx, origin, basis = ud.index_from_series_record({
            "settlement_sources": [
                {"url": "https://app.pyth.com/explore/ABC%2FUSD"}]})
        assert idx == "ABC/USD"
        assert origin == ud.ORIGIN_SERIES
        assert basis == ""


# ---------------------------------------------------------------------------
# is_fifteen_min_market - off-by-one and timezone edges
# ---------------------------------------------------------------------------


class TestIsFifteenMinMarketOffByOne:
    def test_899_seconds_rejected(self):
        assert not ud.is_fifteen_min_market({
            "ticker": "KXBTC15M-x",
            "open_time": "2026-12-05T00:30:00Z",
            "close_time": "2026-12-05T00:44:59Z"})

    def test_901_seconds_rejected(self):
        assert not ud.is_fifteen_min_market({
            "ticker": "KXBTC15M-x",
            "open_time": "2026-12-05T00:30:00Z",
            "close_time": "2026-12-05T00:45:01Z"})

    def test_mixed_utc_offsets_still_900_seconds(self):
        # one end "Z", the other "+00:00": still exactly 900s apart
        assert ud.is_fifteen_min_market({
            "ticker": "KXBTC15M-x",
            "open_time": "2026-12-05T00:30:00Z",
            "close_time": "2026-12-05T00:45:00+00:00"})

    def test_unparseable_times_fall_back_to_slug(self):
        # both times unparseable: the venue tag decides, and the slug is
        # used when no ticker is present (ticker wins when both are)
        assert ud.is_fifteen_min_market({
            "slug": "cpc-btc-updown-15m-z",
            "open_time": "nope", "close_time": "also-nope"}) is True
        assert ud.is_fifteen_min_market({
            "slug": "cpc-btc-updown-5m-z",
            "open_time": "nope", "close_time": "also-nope"}) is False


# ---------------------------------------------------------------------------
# parse_kalshi_series - degenerate inputs
# ---------------------------------------------------------------------------


class TestParseKalshiSeriesDegenerate:
    def test_kx_and_kx15m_only_yield_empty_asset(self):
        # CURRENT BEHAVIOR (no validation): after stripping KX/15M the asset
        # is empty and the class defaults to CME_TRADED.
        assert ud.parse_kalshi_series("KX") == ("", "CME_TRADED")
        assert ud.parse_kalshi_series("KX15M") == ("", "CME_TRADED")


# ---------------------------------------------------------------------------
# cme_session_open - exact break-end boundary
# ---------------------------------------------------------------------------


class TestCmeSessionOpenExactBoundaries:
    def test_break_end_exact_1800_open(self):
        # the 17:00-18:00 ET break is half-open: 18:00:00 is back open
        assert ud.cme_session_open(
            datetime(2026, 12, 2, 18, 0, 0, tzinfo=ET)) is True


# ---------------------------------------------------------------------------
# session_open - window edges
# ---------------------------------------------------------------------------


class TestSessionOpenWindowEdges:
    def test_window_left_boundaries_inclusive_right_exclusive(self):
        # Friday 19:00-20:00 ET: the CME calendar is closed all evening, so
        # the venue window is the only reason for True
        windows = [(_epoch(datetime(2026, 12, 4, 19, 0, 0, tzinfo=ET)),
                    _epoch(datetime(2026, 12, 4, 20, 0, 0, tzinfo=ET)))]
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 4, 18, 59, 59, tzinfo=ET),
                               windows) is False
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 4, 19, 0, 0, tzinfo=ET),
                               windows) is True
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 4, 19, 59, 59, tzinfo=ET),
                               windows) is True
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 4, 20, 0, 0, tzinfo=ET),
                               windows) is False

    def test_multiple_windows_one_covers(self):
        # Wednesday 10:00-11:00 and 12:00-13:00; 11:30 is in neither and
        # the CME calendar is open, so False proves the window gate
        windows = [(_epoch(datetime(2026, 12, 2, 10, 0, 0, tzinfo=ET)),
                    _epoch(datetime(2026, 12, 2, 11, 0, 0, tzinfo=ET))),
                   (_epoch(datetime(2026, 12, 2, 12, 0, 0, tzinfo=ET)),
                    _epoch(datetime(2026, 12, 2, 13, 0, 0, tzinfo=ET)))]
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 2, 12, 30, tzinfo=ET),
                               windows) is True
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 2, 11, 30, tzinfo=ET),
                               windows) is False

    def test_empty_window_list_closes_cme_gate(self):
        # CURRENT BEHAVIOR: an empty window list closes a non-CRYPTO gate even
        # when the CME calendar is open (Wed 12:00 ET). build_snapshot pads
        # None for a listed side with fewer windows than markets, so [] only
        # arises for a side with no venue markets (dormant).
        assert ud.session_open("CME_TRADED",
                               datetime(2026, 12, 2, 12, 0, tzinfo=ET),
                               []) is False
        assert ud.cme_session_open(datetime(2026, 12, 2, 12, 0, tzinfo=ET)) is True