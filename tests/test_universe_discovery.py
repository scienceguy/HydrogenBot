"""Offline tests for the discovery-driven 15M universe service."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import universe_discovery as ud

ET = ZoneInfo("America/New_York")


def _market(ticker: str, start: str, end: str) -> dict:
    return {"ticker": ticker, "open_time": start, "close_time": end,
            "status": "active"}


SERIES_15M = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"},
              {"ticker": "KXETH15M", "frequency": "fifteen_min"},
              {"ticker": "KXGOLD15M", "frequency": "fifteen_min"},
              {"ticker": "KXBTC5M", "frequency": "five_min"},
              {"ticker": "KXBTC1H", "frequency": "hourly"}]

OPEN_15M = [
    _market("KXBTC15M-26DEC050045-45", "2026-12-05T00:30:00Z", "2026-12-05T00:45:00Z"),
]

POLY_15M = [{
    "slug": "cpc-btc-updown-15m-2026-12-05-0030z",
    "gameStartTime": "2026-12-05T00:30:00Z",
    "endDate": "2026-12-05T01:15:00Z",
    "active": True,
    "closed": False,
}]

NOW_ET = datetime(2026, 12, 5, 20, 0, 0)  # Friday 20:00 ET


class TestDurationFilter:
    def test_fifteen_included(self):
        assert ud.is_fifteen_min_market(
            _market("KXBTC15M-x", "2026-12-05T00:30:00Z", "2026-12-05T00:45:00Z"))

    @pytest.mark.parametrize("open_t,end_t", [
        ("2026-12-05T00:30:00Z", "2026-12-05T00:35:00Z"),   # 5m
        ("2026-12-05T00:30:00Z", "2026-12-05T01:30:00Z"),   # 1h
        ("2026-12-05T00:30:00Z", "2026-12-06T00:30:00Z"),   # 1d
    ])
    def test_non_fifteen_excluded(self, open_t, end_t):
        assert not ud.is_fifteen_min_market(_market("KXBTC15M-x", open_t, end_t))

    def test_family_tag_fallback_when_times_missing(self):
        assert ud.is_fifteen_min_market({"ticker": "KXBTC15M-x"})
        assert not ud.is_fifteen_min_market({"ticker": "KXBTC5M-x"})
        assert not ud.is_fifteen_min_market({"slug": "cpc-btc-updown-5m-z"})


class TestSessionGate:
    def test_sunday_open_boundary(self):
        assert ud.cme_session_open(datetime(2026, 12, 6, 18, 0, 0))   # Sun 18:00 ET
        assert not ud.cme_session_open(datetime(2026, 12, 6, 17, 59, 0))

    def test_daily_break_and_cutoff(self):
        assert not ud.cme_session_open(datetime(2026, 12, 3, 17, 0, 0))   # break start
        assert not ud.cme_session_open(datetime(2026, 12, 3, 17, 30, 0))  # in break
        assert not ud.cme_session_open(datetime(2026, 12, 3, 16, 57, 59))  # cutoff
        assert ud.cme_session_open(datetime(2026, 12, 3, 16, 56, 0))
        assert ud.cme_session_open(datetime(2026, 12, 3, 18, 0, 1))

    def test_saturday_closed(self):
        assert not ud.cme_session_open(datetime(2026, 12, 5, 12, 0, 0))

    def test_friday_close(self):
        assert ud.cme_session_open(datetime(2026, 12, 4, 16, 56, 0))
        assert not ud.cme_session_open(datetime(2026, 12, 4, 17, 0, 0))

    def test_crypto_always_open(self):
        for ts in (datetime(2026, 12, 5, 3, 0, 0), datetime(2026, 12, 6, 4, 0, 0)):
            assert ud.session_open("CRYPTO", ts)

    def test_metals_follow_cme(self):
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 3, 12, 0, 0))
        assert not ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, 0))


class TestSettlementIndexFromVenue:
    """Index resolution from the venue's own fields; strings verbatim from the
    2026-12-05 probe (rules_primary on GET /markets, settlement_sources on
    GET /series)."""

    def test_cfb_rules_named_index(self):
        pairs = [
            ("CF Benchmarks' BRTI", "BRTI"),          # recorder-verified pair 1
            ("CF Benchmarks' ETHUSDRTI", "ETHUSD_RTI"),  # recorder-verified pair 2
            ("CF Benchmarks' SOLUSDRTI", "SOLUSD_RTI"),
            ("CF Benchmarks' DOGEUSDRTI", "DOGEUSD_RTI"),
            ("CF Benchmarks' ZECUSDRTI", "ZECUSD_RTI"),
            ("CF Benchmarks' HYPEUSDRTI", "HYPEUSD_RTI"),
        ]
        for rules, expected in pairs:
            idx, origin = ud.index_from_market_rules(rules)
            assert idx == expected, rules
            assert origin == ud.ORIGIN_RULES

    def test_pyth_rules_named_feed(self):
        for rules, expected in [
            ("1-minute Pyth PYTHOIL candlestick", "PYTHOIL"),
            ("1-minute Pyth BRENT candlestick", "BRENT"),
            ("1-minute Pyth NATGAS candlestick", "NATGAS"),
            ("1-minute Pyth GOLD candlestick", "GOLD"),
        ]:
            idx, origin = ud.index_from_market_rules(rules)
            assert idx == expected, rules
            assert origin == ud.ORIGIN_RULES

    def test_pyth_rules_without_feed_is_not_resolved(self):
        # "as published by Pyth Network" names no feed: fall to settlement_sources
        idx, _ = ud.index_from_market_rules(
            "If the value of the EUR/USD exchange rate is at least the value "
            "of the EUR/USD exchange rate as published by Pyth Network at "
            "4:45 PM EST on December 4, 2026, then the market resolves to Yes.")
        assert idx is None

    def test_special_indices_and_basket(self):
        idx, _ = ud.index_from_market_rules(
            "If the value of the S&P 500 index, as calculated by S&P Dow "
            "Jones Indices, on Dec 4, 2026 at 4:00 PM EST is at least ...")
        assert idx == "S&P_500_(S&P_DJI)"
        idx, _ = ud.index_from_market_rules(
            "If the 15-minute time-weighted average of the Kalshi American "
            "Power Index - Midterms (KPOW Midterms) ending at 12:00 AM EST "
            "on November 4, 2026 is above -44.4, then the market resolves to Yes.")
        assert idx == "KPOW_Midterms"
        idx, _ = ud.index_from_market_rules(
            "If Ripple has the highest return out of BTC (Bitcoin), ETH "
            "(Ethereum), SOL (Solana), XRP (Ripple), and HYPE (Hyperliquid) "
            "from Dec 4 - 8:15PM EST to 8:30PM EST, then the market resolves to Yes.")
        assert idx == "BASKET:BRTI+ETHUSD_RTI+SOLUSD_RTI+XRPUSD_RTI+HYPEUSD_RTI"

    def test_series_settlement_sources_feed_url_wins(self):
        idx, origin, basis = ud.index_from_series_record({"settlement_sources": [
            {"name": "Pyth - GBPUSD",
             "url": "https://app.pyth.com/explore/FX.GBP%2FUSD?returnUrl=x"}]})
        assert idx == "FX.GBP/USD"
        assert origin == ud.ORIGIN_SERIES and basis == ""

    def test_agency_only_series_is_unknown_with_basis(self):
        resolved = ud.resolve_series_index(
            {"ticker": "KXADA15M",
             "settlement_sources": [{"name": "CF Benchmarks",
                                     "url": "https://www.cfbenchmarks.com/"}]},
            [])
        assert resolved["index"] == ud.UNKNOWN
        assert "CF Benchmarks" in resolved["basis"]
        assert "settlement_sources@GET /series" in resolved["basis"]

    def test_open_market_rules_beat_series_record(self):
        series = {"ticker": "KXWTI15M", "settlement_sources": [
            {"name": "Pyth - WTI",
             "url": "https://app.pyth.com/explore/Commodities.Index.PYTHOIL%2FUSD"}]}
        markets = [{"rules_primary": "If the close price of the 1-minute "
                                     "candlestick for WTI Oil ... Pyth PYTHOIL "
                                     "candlestick ... then the market resolves to Yes."}]
        resolved = ud.resolve_series_index(series, markets)
        assert resolved["index"] == "PYTHOIL"
        assert resolved["origin"] == \
            "rules_primary@GET /markets?series_ticker=KXWTI15M"


class TestVenueMeasuredSessionGate:
    """The gate agrees with the venue's measured status at frozen instants.
    Window pairs are the venue's own 15M market windows measured 2026-12-05
    from the full WTI15M/NATGAS15M/BRENT15M market catalogue; the CME column
    is the spec'd cme_session_open those same instants return."""

    # (label, ET instant, venue window or None, cme_calendar_says)
    FROZEN = [
        ("Fri 19:51 ET (escalated)", datetime(2026, 12, 4, 19, 51, tzinfo=ET),
         ("2026-12-05T00:45:00Z", "2026-12-05T01:00:00Z"), False),
        ("Fri 17:30 ET (daily break)", datetime(2026, 12, 4, 17, 30, tzinfo=ET),
         ("2026-12-04T22:30:00Z", "2026-12-04T22:45:00Z"), False),
        ("Fri 19:00 ET", datetime(2026, 11, 27, 19, 0, tzinfo=ET),
         ("2026-11-28T00:00:00Z", "2026-11-28T00:15:00Z"), False),
        ("Sat 12:00 ET (weekend)", datetime(2026, 11, 28, 12, 0, tzinfo=ET),
         None, False),
        ("Sun 12:00 ET (pre open)", datetime(2026, 11, 29, 12, 0, tzinfo=ET),
         None, False),
        ("Sun 18:00 ET (open)", datetime(2026, 11, 29, 18, 0, tzinfo=ET),
         ("2026-11-29T23:00:00Z", "2026-11-29T23:15:00Z"), True),
        ("Wed 12:00 ET (midweek)", datetime(2026, 12, 2, 12, 0, tzinfo=ET),
         ("2026-12-02T17:00:00Z", "2026-12-02T17:15:00Z"), True),
        ("Wed 17:30 ET (break)", datetime(2026, 12, 2, 17, 30, tzinfo=ET),
         ("2026-12-02T22:30:00Z", "2026-12-02T22:45:00Z"), False),
        ("Wed 16:58 ET (3-min cutoff)", datetime(2026, 12, 2, 16, 58, tzinfo=ET),
         ("2026-12-02T21:45:00Z", "2026-12-02T22:00:00Z"), False),
        ("Thu 03:15 ET (venue halt)", datetime(2026, 12, 3, 3, 15, tzinfo=ET),
         None, True),
        ("Thu 05:15 ET (halt over)", datetime(2026, 12, 3, 5, 15, tzinfo=ET),
         ("2026-12-03T10:15:00Z", "2026-12-03T10:30:00Z"), True),
    ]

    @staticmethod
    def _epoch(iso: str) -> float:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()

    @pytest.mark.parametrize("label,now_et,window,cme", [
        (l, n, w, c) for l, n, w, c in FROZEN])
    def test_gate_follows_venue_status(self, label, now_et, window, cme):
        windows = ([(self._epoch(window[0]), self._epoch(window[1]))]
                   if window else [])
        assert ud.session_open("CME_TRADED", now_et, windows) == bool(window), label
        assert ud.cme_session_open(now_et) is cme, label

    def test_no_venue_data_falls_back_to_cme_calendar(self):
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 3, 12, 0, tzinfo=ET))
        assert not ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET))

    def test_unmappable_venue_status_fails_open(self):
        # the venue lists an active market our parser has no window for:
        # blocking a live market on an assumption is the worse error.
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET),
                               [None])
        assert ud.session_open("CME_TRADED", datetime(2026, 12, 5, 12, 0, tzinfo=ET),
                               [None, (0.0, 1.0)])

    def test_crypto_ungated_with_venue_windows(self):
        assert ud.session_open("CRYPTO", datetime(2026, 12, 5, 3, 0, tzinfo=ET), [])
        assert ud.session_open("CRYPTO", datetime(2026, 12, 6, 4, 0, tzinfo=ET), [])

    def test_snapshot_gate_uses_venue_windows(self):
        """WTI at Fri 20:00 ET: the spec'd CME gate says closed, the venue has
        a window covering now (measured, 236,308 contracts in that window)."""
        series = [{"ticker": "KXWTI15M", "frequency": "fifteen_min",
                   "settlement_sources": [{"name": "Pyth - WTI",
                                            "url": "https://app.pyth.com/explore/"
                                                   "Commodities.Index.PYTHOIL%2FUSD"}]}]
        window = _market("KXWTI15M-26DEC050045-45",
                         "2026-12-05T00:45:00Z", "2026-12-05T01:00:00Z")
        window["rules_primary"] = ("If the close price of the 1-minute "
                                   "candlestick for WTI Oil ... Pyth PYTHOIL "
                                   "candlestick ... then the market resolves to Yes.")
        now_et = datetime(2026, 12, 4, 19, 51, tzinfo=ET)  # the escalated instant
        resolved = ud.resolve_series_index(series[0], [window])
        snap = ud.build_snapshot(series, [window], [], now_et,
                                 resolved_indexes={"KXWTI15M": resolved})
        wti = [e for e in snap["entries"] if e["underlying"] == "WTI"][0]
        assert not ud.cme_session_open(now_et)
        assert wti["session_open"] is True
        assert wti["settlement_index"]["kalshi"] == "PYTHOIL"
        assert wti["settlement_index_source"]["kalshi"]["origin"].startswith(
            "rules_primary@GET /markets")

    def test_snapshot_halted_weekend_is_closed(self):
        series = [{"ticker": "KXWTI15M", "frequency": "fifteen_min",
                   "settlement_sources": []}]
        resolved = {"KXWTI15M": {"index": ud.UNKNOWN, "origin": "",
                                 "basis": "GET /series returned no settlement_sources"}}
        snap = ud.build_snapshot(series, [], [],
                                 datetime(2026, 11, 28, 12, 0, tzinfo=ET),
                                 resolved_indexes=resolved)
        wti = [e for e in snap["entries"] if e["underlying"] == "WTI"][0]
        assert wti["session_open"] is False
        assert wti["settlement_index"]["kalshi"] == "UNKNOWN"
        assert snap["unresolved_settlement_index"] == [
            {"series": "KXWTI15M",
             "basis": "GET /series returned no settlement_sources"}]


class TestSnapshotAssembly:
    def test_cross_venue_and_dormant(self):
        snap = ud.build_snapshot(SERIES_15M, OPEN_15M, POLY_15M, NOW_ET)
        states = {e["underlying"]: e["state"] for e in snap["entries"]}
        assert states["BTC"] == "CROSS_VENUE"
        assert states["GOLD"] == "DORMANT"
        assert states["ETH"] == "DORMANT"
        assert snap["universe"] == ["KXBTC15M"]
        assert snap["counts"]["cross_venue"] == 1
        assert snap["counts"]["dormant"] == 2
        gold = [e for e in snap["entries"] if e["underlying"] == "GOLD"][0]
        assert gold["session_open"] is False  # Friday 20:00 ET, CME closed
        assert gold["settlement_index"]["kalshi"] == "UNKNOWN"
        btc = [e for e in snap["entries"] if e["underlying"] == "BTC"][0]
        assert btc["session_open"] is True
        assert btc["settlement_index"]["kalshi"] == "BRTI"
        assert btc["settlement_index"]["polymarket_us"] == "BRTI"
        assert btc["markets"]["kalshi"]["market_tickers"] == ["KXBTC15M-26DEC050045-45"]

    def test_single_venue_when_no_poly_book(self):
        snap = ud.build_snapshot(SERIES_15M, OPEN_15M, [], NOW_ET)
        btc = [e for e in snap["entries"] if e["underlying"] == "BTC"][0]
        assert btc["state"] == "SINGLE_VENUE"
        assert btc["venues"] == ["kalshi"]
        assert snap["counts"]["cross_venue"] == 0

    def test_single_venue_when_windows_do_not_overlap(self):
        off = [{"slug": "cpc-btc-updown-15m-2026-12-05-1200z",
                "gameStartTime": "2026-12-05T12:00:00Z",
                "endDate": "2026-12-05T12:45:00Z", "active": True, "closed": False}]
        snap = ud.build_snapshot(SERIES_15M, OPEN_15M, off, NOW_ET)
        btc = [e for e in snap["entries"] if e["underlying"] == "BTC"][0]
        assert btc["state"] == "SINGLE_VENUE"

    def test_non_15m_series_excluded_from_catalogue(self):
        snap = ud.build_snapshot(SERIES_15M, [], [], NOW_ET)
        assert "KXBTC5M" not in snap["dormant_series"]
        assert "KXBTC1H" not in snap["dormant_series"]
        assert snap["dormant_series"] == ["KXBTC15M", "KXETH15M", "KXGOLD15M"]

    def test_empty_venues_yield_empty_universe(self):
        snap = ud.build_snapshot([], [], [], NOW_ET)
        assert snap["entries"] == []
        assert snap["universe"] == []
        assert snap["dormant_series"] == []
        assert snap["unknown_settlement_index"] == []

    def test_unknown_settlement_index_flagged(self):
        snap = ud.build_snapshot(SERIES_15M, OPEN_15M, POLY_15M, NOW_ET)
        assert snap["unknown_settlement_index"] == ["kalshi:KXGOLD15M"]
        assert snap["counts"]["unknown_settlement_index"] == 1


class TestUniverseOrdering:
    """snap["universe"] is an ORDERED contract, not a set: it is the ranked
    list a consumer reads top-down, so its order is pinned here.

    The order is exactly:
      1. one entry per NON-DORMANT underlying that has a Kalshi market, as
         that series' 15M ticker ("KXXX15M"), ascending;
      2. then one entry per NON-DORMANT underlying with NO Kalshi market,
         as "POLY_US:<UNDERLYING>", ascending;
      3. no DORMANT underlying appears (it is visible only via
         dormant_series / entries);
      4. an underlying appears exactly once - a CROSS_VENUE one ships its
         Kalshi ticker and never also its POLY_US label;
      5. the order is a function of the snapshot's contents, never of the
         venue input order (that is what makes the ordered assertions in
         this file safe against a shared-state polluter).
    """

    SERIES = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"},
              {"ticker": "KXETH15M", "frequency": "fifteen_min"},
              {"ticker": "KXSOL15M", "frequency": "fifteen_min"}]
    BTC = _market("KXBTC15M-a", "2026-12-05T00:30:00Z", "2026-12-05T00:45:00Z")

    @staticmethod
    def _poly(slug: str, start: str, end: str) -> dict:
        return {"slug": slug, "gameStartTime": start, "endDate": end,
                "active": True, "closed": False}

    def test_order_is_sorted_kalshi_tickers_then_poly_only_labels(self):
        poly = [self._poly("cpc-eth-updown-15m-a", "2026-12-05T00:30:00Z",
                           "2026-12-05T00:45:00Z"),
                self._poly("cpc-xrp-updown-15m-a", "2026-12-05T00:30:00Z",
                           "2026-12-05T00:45:00Z")]
        snap = ud.build_snapshot(self.SERIES, [self.BTC], poly, NOW_ET)
        states = {e["underlying"]: e["state"] for e in snap["entries"]}
        assert states == {"BTC": "SINGLE_VENUE", "ETH": "SINGLE_VENUE",
                          "SOL": "DORMANT", "XRP": "SINGLE_VENUE"}
        # KXBTC15M has the only open Kalshi market; KXETH15M ships despite zero
        # open Kalshi windows because Polymarket US quotes it; XRP has no
        # Kalshi series so it ships as the POLY_US label, and SOL is DORMANT.
        assert snap["universe"] == ["KXBTC15M", "KXETH15M", "POLY_US:XRP"]
        assert snap["dormant_series"] == ["KXSOL15M"]

    def test_dormant_kalshi_with_open_poly_venue_still_ships_its_ticker(self):
        # boundary: a Kalshi series with no open market today is DORMANT on the
        # Kalshi side, but an open Polymarket US window keeps the underlying
        # live, so its ticker ships with zero Kalshi windows recorded.
        poly = [self._poly("cpc-eth-updown-15m-a", "2026-12-05T00:30:00Z",
                           "2026-12-05T00:45:00Z")]
        snap = ud.build_snapshot(self.SERIES, [], poly, NOW_ET)
        eth = [e for e in snap["entries"] if e["underlying"] == "ETH"][0]
        assert eth["state"] == "SINGLE_VENUE"
        assert eth["markets"]["kalshi"]["market_tickers"] == []
        assert eth["markets"]["kalshi"]["open_windows"] == 0
        assert snap["universe"] == ["KXETH15M"]
        assert snap["counts"]["dormant"] == 2      # BTC and SOL have no live side
        assert snap["dormant_series"] == ["KXBTC15M", "KXSOL15M"]

    def test_cross_venue_underlying_ships_one_kalshi_ticker_not_both_labels(self):
        snap = ud.build_snapshot(SERIES_15M, OPEN_15M, POLY_15M, NOW_ET)
        assert snap["universe"] == ["KXBTC15M"]
        assert "POLY_US:BTC" not in snap["universe"]
        assert len(snap["universe"]) == len(set(snap["universe"]))
        assert snap["counts"]["cross_venue"] == 1

    def test_duplicate_open_markets_collapse_to_one_ticker(self):
        second = _market("KXBTC15M-b", "2026-12-05T00:45:00Z",
                          "2026-12-05T01:00:00Z")
        snap = ud.build_snapshot(SERIES_15M, [self.BTC, second], [], NOW_ET)
        assert snap["universe"] == ["KXBTC15M"]
        btc = [e for e in snap["entries"] if e["underlying"] == "BTC"][0]
        assert btc["markets"]["kalshi"]["market_tickers"] == [self.BTC["ticker"],
                                                             second["ticker"]]

    def test_order_is_independent_of_input_permutation(self):
        poly = [self._poly("cpc-eth-updown-15m-a", "2026-12-05T00:30:00Z",
                           "2026-12-05T00:45:00Z"),
                self._poly("cpc-xrp-updown-15m-a", "2026-12-05T00:30:00Z",
                           "2026-12-05T00:45:00Z")]
        markets = [self.BTC, _market("KXSOL15M-a", "2026-12-05T00:30:00Z",
                                     "2026-12-05T00:45:00Z")]
        forward = ud.build_snapshot(self.SERIES, markets, poly, NOW_ET)
        reverse = ud.build_snapshot(list(reversed(self.SERIES)),
                                    list(reversed(markets)), list(reversed(poly)),
                                    NOW_ET)
        assert reverse["universe"] == forward["universe"]
        assert reverse["dormant_series"] == forward["dormant_series"]
        assert reverse["unknown_settlement_index"] == \
            forward["unknown_settlement_index"]
        assert [e["underlying"] for e in reverse["entries"]] == \
            [e["underlying"] for e in forward["entries"]]
        # the ordered lists are sorted, which is why permutation cannot move them
        assert forward["universe"] == sorted(forward["universe"])