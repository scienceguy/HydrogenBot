#!/usr/bin/env python3
"""GAP62-10: scripts/universe_discovery.py audit (DRY only, pure/mocked fixtures).

The module is a cold-path discovery step. Its documented pure surface (no
wall-clock, no network) is unit-tested here with frozen times and fake
payloads, plus the snapshot assembler and the --once / poll CLI with the
venue layer stubbed.

Covered:

  is_fifteen_min_market   900s open/close -> True; 5m/1h/1d -> False; missing
                          or unparseable times fall back to the ticker/slug
                          family tag (15M vs 5m)
  _family_says_15m        the 15m-not-5m family rule
  parse_kalshi_series     KX...15M -> (asset, CRYPTO|CME_TRADED), case-insensitive,
                          no-suffix and empty-input edges
  cme_session_open        Sat closed; Sun >= 18:00 open; Fri >= 17:00 closed;
                          daily 17:00-18:00 ET break incl. the 3-min cutoff
                          boundary (16:57:00 closed / 16:56:59 open)
  session_open            CRYPTO ungated; venue_windows None -> CME calendar;
                          None inside windows -> fail open; else any window
                          covering now
  settlement_index_for    resolved wins; kalshi table then UNKNOWN; poly table
                          then UNKNOWN (lower-cased underlying)
                          NOTE: the module docstring also names 'classify' as a
                          pure function, but no such symbol exists in the file
                          (doc/impl mismatch, not tested - reported)
  index_from_market_rules CF Benchmarks (+BTC->BRTI alias), S&P 500, all-caps
                          Pyth, KPOW, basket (>=2 coins), "Pyth Network" names
                          no symbol -> (None, ""), non-string/empty -> (None, "")
  _cfb_alias              ETHUSDRTI -> ETHUSD_RTI, BRTI unchanged
  index_from_series_record /resolve_series_index   /series settlement_sources
                          feed URL -> index; names without feed -> UNKNOWN basis;
                          no sources -> basis; priority open market -> settled
                          market -> series record -> UNKNOWN
  _venue_status_windows   windows < listed markets appends None (fail open);
                          empty side -> []
  windows_overlap         touching endpoints do NOT overlap
  build_snapshot          empty inputs -> empty universe; kalshi single venue
                          with index/source; dormant series kept + listed in
                          dormant_series; poly-only -> POLY_US: in universe;
                          CROSS_VENUE on window overlap; counts + unknown index
                          + unresolved detail + exchange_status -> shard status
  main                    --once prints one JSON and rc0; discover failure rc1
                          with no stdout; poll loop repeats, stays stdout-silent
  discover_once           stubbed kalshi_client + fetchers writes the snapshot
                          JSON and returns it

No live network, no keys: the venue layer is stubbed or monkeypatched; the
only sockets are loopback-free (none opened).
"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import universe_discovery as ud  # noqa: E402

UTC = timezone.utc
ET = timezone(timedelta(hours=-5))  # fixed winter offset; only local fields matter


def _dt(y, m, d, H=0, M=0, S=0, tz=UTC):
    return datetime(y, m, d, H, M, S, tzinfo=tz)


def _iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(dt):
    return dt.timestamp()


NOW = _dt(2026, 12, 1, 12, 0, 0)  # Tuesday 12:00 UTC


# ---------------------------------------------------------------- 15M market
class TestIsFifteenMinMarket:
    def test_exactly_900s_is_15m(self):
        m = {"open_time": _iso(_dt(2026, 12, 1, 12, 0)),
             "close_time": _iso(_dt(2026, 12, 1, 12, 15))}
        assert ud.is_fifteen_min_market(m) is True

    def test_300s_is_not(self):
        m = {"open_time": _iso(_dt(2026, 12, 1, 12, 0)),
             "close_time": _iso(_dt(2026, 12, 1, 12, 5))}
        assert ud.is_fifteen_min_market(m) is False

    def test_3600s_is_not(self):
        m = {"open_time": _iso(_dt(2026, 12, 1, 12, 0)),
             "close_time": _iso(_dt(2026, 12, 1, 13, 0))}
        assert ud.is_fifteen_min_market(m) is False

    def test_missing_times_fall_back_to_ticker(self):
        m = {"ticker": "KXBTC15M-2601011200-000"}
        assert ud.is_fifteen_min_market(m) is True

    def test_missing_times_fall_back_to_slug(self):
        m = {"slug": "kxbtc15m-2601011200"}
        assert ud.is_fifteen_min_market(m) is True

    def test_missing_times_5m_ticker_is_not(self):
        m = {"ticker": "KXBTC5M-2601011200-000"}
        assert ud.is_fifteen_min_market(m) is False

    def test_unparseable_times_fall_back(self):
        m = {"open_time": "not-a-date",
             "close_time": _iso(_dt(2026, 12, 1, 12, 15)),
             "ticker": "KXBTC15M-2601011200-000"}
        assert ud.is_fifteen_min_market(m) is True

    def test_family_rule_15m_not_5m(self):
        assert ud._family_says_15m("KXBTC15M") is True
        assert ud._family_says_15m("kxbtc15m-x") is True
        assert ud._family_says_15m("KXBTC5M") is False
        # a name containing both tokens: the 5m part disqualifies it
        assert ud._family_says_15m("KXBTC15M5M") is False


# ---------------------------------------------------------------- series parse
class TestParseKalshiSeries:
    def test_crypto(self):
        assert ud.parse_kalshi_series("KXBTC15M") == ("BTC", "CRYPTO")
        assert ud.parse_kalshi_series("KXSOL15M") == ("SOL", "CRYPTO")

    def test_cme_traded(self):
        assert ud.parse_kalshi_series("KXWTI15M") == ("WTI", "CME_TRADED")
        assert ud.parse_kalshi_series("KXEUR15M") == ("EUR", "CME_TRADED")

    def test_lowercase_and_index_prefix(self):
        assert ud.parse_kalshi_series("kxbtc15m") == ("BTC", "CRYPTO")

    def test_no_suffix(self):
        assert ud.parse_kalshi_series("KXBTC") == ("BTC", "CRYPTO")

    def test_crypto_index_symbols(self):
        assert ud.parse_kalshi_series("KXCRYPTOCOMP15M") == ("CRYPTOCOMP", "CRYPTO")

    def test_empty(self):
        assert ud.parse_kalshi_series("") == ("", "CME_TRADED")


# ---------------------------------------------------------------- CME calendar
class TestCmeSessionOpen:
    def test_saturday_closed(self):
        assert ud.cme_session_open(_dt(2026, 12, 5, 12, 0, 0, ET)) is False  # Sat

    def test_sunday_before_1800_closed(self):
        assert ud.cme_session_open(_dt(2026, 12, 6, 17, 59, 0, ET)) is False  # Sun

    def test_sunday_from_1800_open(self):
        assert ud.cme_session_open(_dt(2026, 12, 6, 18, 0, 0, ET)) is True

    def test_friday_after_1700_closed(self):
        assert ud.cme_session_open(_dt(2026, 12, 4, 17, 0, 0, ET)) is False  # Fri

    def test_friday_before_cutoff_open(self):
        # Friday before the settlement cutoff (16:56:59) is open
        assert ud.cme_session_open(_dt(2026, 12, 4, 16, 56, 59, ET)) is True

    def test_friday_in_settlement_cutoff_closed(self):
        # the 3-minute pre-settlement cutoff applies on Friday too
        assert ud.cme_session_open(_dt(2026, 12, 4, 16, 57, 0, ET)) is False
        assert ud.cme_session_open(_dt(2026, 12, 4, 16, 59, 0, ET)) is False

    def test_weekday_break_closed(self):
        assert ud.cme_session_open(_dt(2026, 12, 2, 17, 30, 0, ET)) is False  # Wed

    def test_weekday_open(self):
        assert ud.cme_session_open(_dt(2026, 12, 2, 12, 0, 0, ET)) is True  # Wed

    def test_settlement_cutoff_boundary(self):
        # 17:00-180s = 16:57:00 is inside the break+cutoff -> closed
        assert ud.cme_session_open(_dt(2026, 12, 2, 16, 57, 0, ET)) is False
        # one second before the cutoff -> open
        assert ud.cme_session_open(_dt(2026, 12, 2, 16, 56, 59, ET)) is True


# ---------------------------------------------------------------- session gate
class TestSessionOpen:
    def test_crypto_ungated(self):
        assert ud.session_open("CRYPTO", _dt(2026, 12, 5, 3, 0, 0, ET)) is True

    def test_none_windows_uses_cme_calendar(self):
        # Sunday 12:00 ET: CME closed, no venue windows -> False
        assert ud.session_open("CME_TRADED", _dt(2026, 12, 6, 12, 0, 0, ET),
                              None) is False
        # Sunday 20:00 ET: CME open -> True
        assert ud.session_open("CME_TRADED", _dt(2026, 12, 6, 20, 0, 0, ET),
                              None) is True

    def test_none_inside_windows_fails_open(self):
        now = _dt(2026, 12, 2, 20, 0, 0, ET)  # Wednesday, outside CME hours? no: open anyway
        # use a Sunday so the calendar would say closed, but a None window fails open
        sunday = _dt(2026, 12, 6, 12, 0, 0, ET)
        assert ud.session_open("CME_TRADED", sunday, [None]) is True

    def test_window_covering_now(self):
        now = _dt(2026, 12, 2, 12, 0, 0, ET)
        windows = [(_epoch(_dt(2026, 12, 2, 11, 0, 0, ET)),
                    _epoch(_dt(2026, 12, 2, 13, 0, 0, ET)))]
        assert ud.session_open("CME_TRADED", now, windows) is True

    def test_no_window_covering_now(self):
        now = _dt(2026, 12, 2, 12, 0, 0, ET)
        windows = [(_epoch(_dt(2026, 12, 2, 13, 0, 0, ET)),
                    _epoch(_dt(2026, 12, 2, 15, 0, 0, ET)))]
        assert ud.session_open("CME_TRADED", now, windows) is False


# ---------------------------------------------------------------- settlement index
class TestSettlementIndexFor:
    def test_resolved_wins(self):
        assert ud.settlement_index_for("BTC", "KXBTC15M", "kalshi",
                                      resolved="CUSTOM_IDX") == "CUSTOM_IDX"

    def test_kalshi_table(self):
        assert ud.settlement_index_for("BTC", "KXBTC15M", "kalshi") == "BRTI"
        assert ud.settlement_index_for("ETH", "KXETH15M", "kalshi") == "ETHUSD_RTI"

    def test_kalshi_unknown(self):
        assert ud.settlement_index_for("SOL", "KXSOL15M", "kalshi") == "UNKNOWN"

    def test_poly_table_lowercases(self):
        assert ud.settlement_index_for("btc", "", "polymarket_us") == "BRTI"
        assert ud.settlement_index_for("SOL", "", "polymarket_us") == "SOLUSD_RTI"

    def test_poly_unknown(self):
        assert ud.settlement_index_for("noux", "", "polymarket_us") == "UNKNOWN"


class TestCfbAlias:
    def test_usdrti_form(self):
        assert ud._cfb_alias("ETHUSDRTI") == "ETHUSD_RTI"
        assert ud._cfb_alias("SOLUSDRTI") == "SOLUSD_RTI"

    def test_brti_unchanged(self):
        assert ud._cfb_alias("BRTI") == "BRTI"


class TestIndexFromMarketRules:
    def test_cfb_index(self):
        idx, origin = ud.index_from_market_rules("CF Benchmarks' SOLUSDRTI")
        assert idx == "SOLUSD_RTI"
        assert origin == ud.ORIGIN_RULES

    def test_cfb_btc_alias(self):
        idx, _ = ud.index_from_market_rules("CF Benchmarks' BRTI")
        assert idx == "BRTI"

    def test_sp500(self):
        idx, _ = ud.index_from_market_rules(
            "S&P 500 index, as calculated by S&P Dow Jones Indices")
        assert idx == "S&P_500_(S&P_DJI)"

    def test_pyth_all_caps(self):
        idx, _ = ud.index_from_market_rules("1-minute Pyth PYTHOIL candlestick")
        assert idx == "PYTHOIL"

    def test_pyth_network_names_no_symbol(self):
        # "Pyth Network" has no all-caps feed symbol -> no index
        assert ud.index_from_market_rules("FX rules published by Pyth Network") == (
            None, "")

    def test_kpow(self):
        idx, _ = ud.index_from_market_rules("Kalshi American Power Index")
        assert idx == "KPOW_Midterms"

    def test_basket_two_coins(self):
        idx, _ = ud.index_from_market_rules(
            "highest return out of BTC and ETH from a curated basket")
        assert idx == "BASKET:BRTI+ETHUSD_RTI"

    def test_basket_single_coin_is_none(self):
        assert ud.index_from_market_rules(
            "highest return out of BTC from a basket") == (None, "")

    def test_none_and_empty(self):
        assert ud.index_from_market_rules(None) == (None, "")
        assert ud.index_from_market_rules("") == (None, "")
        assert ud.index_from_market_rules(123) == (None, "")


class TestIndexFromSeriesRecord:
    def test_feed_url_gives_index(self):
        series = {"settlement_sources": [
            {"name": "CF Benchmarks' SOLUSDRTI",
             "url": "https://cfe/explore/SOLUSD_RTI"}]}
        idx, origin, basis = ud.index_from_series_record(series)
        assert idx == "SOLUSD_RTI"
        assert origin == ud.ORIGIN_SERIES
        assert basis == ""

    def test_url_is_unquoted(self):
        series = {"settlement_sources": [
            {"name": "x", "url": "https://x/explore/A%2FB"}]}
        idx, _, _ = ud.index_from_series_record(series)
        assert idx == "A/B"

    def test_no_sources(self):
        assert ud.index_from_series_record({}) == (
            None, "", "GET /series returned no settlement_sources")

    def test_sources_not_a_list(self):
        assert ud.index_from_series_record({"settlement_sources": "x"}) == (
            None, "", "GET /series returned no settlement_sources")

    def test_names_without_feed_basis(self):
        series = {"settlement_sources": [{"name": "Pyth Network", "url": ""}]}
        idx, origin, basis = ud.index_from_series_record(series)
        assert idx is None and origin == ""
        assert "venue names source" in basis and "Pyth Network" in basis

    def test_non_dict_entries_skipped(self):
        series = {"settlement_sources": ["junk", 7, {"name": "n", "url": ""}]}
        idx, _, basis = ud.index_from_series_record(series)
        assert idx is None
        assert "unnamed" in basis or "n" in basis


class TestResolveSeriesIndex:
    def test_open_market_rules_first(self):
        series = {"ticker": "KXSOL15M"}
        markets = [{"rules_primary": "CF Benchmarks' SOLUSDRTI"}]
        out = ud.resolve_series_index(series, markets)
        assert out["index"] == "SOLUSD_RTI"
        assert out["origin"] == ud.ORIGIN_RULES.format(ticker="KXSOL15M")
        assert out["basis"] == ""

    def test_settled_market_without_rules_falls_to_series_record(self):
        series = {"ticker": "KXSOL15M",
                  "settlement_sources": [{"name": "n",
                                         "url": "https://x/explore/Z"}]}
        # market rules empty -> falls through to the series record
        out = ud.resolve_series_index(series, [{"rules_primary": ""}])
        assert out["index"] == "Z"
        assert out["origin"] == ud.ORIGIN_SERIES

    def test_series_record_last(self):
        series = {"ticker": "KXSOL15M",
                  "settlement_sources": [{"name": "n", "url": "https://x/explore/Z"}]}
        out = ud.resolve_series_index(series, [])
        assert out["index"] == "Z"
        assert out["origin"] == ud.ORIGIN_SERIES

    def test_all_fail_unknown_with_basis(self):
        series = {"ticker": "KXSOL15M"}
        out = ud.resolve_series_index(series, [{"rules_primary": "no index here"}])
        assert out["index"] == "UNKNOWN"
        assert out["origin"] == ""
        assert out["basis"]


# ---------------------------------------------------------------- windows / status
class TestWindowsOverlap:
    def test_overlap(self):
        assert ud.windows_overlap((0, 10), (5, 15)) is True

    def test_disjoint(self):
        assert ud.windows_overlap((0, 5), (5, 10)) is False  # touching
        assert ud.windows_overlap((0, 5), (6, 10)) is False

    def test_contained(self):
        assert ud.windows_overlap((0, 100), (10, 20)) is True


class TestVenueStatusWindows:
    def test_fewer_windows_than_markets_appends_none(self):
        side = {"venue_markets": ["a", "b"], "windows": [(0, 1)]}
        assert ud._venue_status_windows(side) == [(0, 1), None]

    def test_equal_counts_ok(self):
        side = {"venue_markets": ["a", "b"], "windows": [(0, 1), (2, 3)]}
        assert ud._venue_status_windows(side) == [(0, 1), (2, 3)]

    def test_empty_side(self):
        assert ud._venue_status_windows({}) == []
        assert ud._venue_status_windows(None) == []


# ---------------------------------------------------------------- snapshot
def _kalshi_market(ticker_suffix, open_dt, close_dt, rules=None):
    m = {"ticker": f"KXBTC15M-{ticker_suffix}",
         "open_time": _iso(open_dt), "close_time": _iso(close_dt)}
    if rules is not None:
        m["rules_primary"] = rules
    return m


class TestBuildSnapshot:
    def test_empty_inputs(self):
        snap = ud.build_snapshot([], [], [], NOW)
        assert snap["schema"] == "universe.discovery/1"
        assert snap["counts"] == {"cross_venue": 0, "single_venue": 0,
                                 "dormant": 0, "unknown_settlement_index": 0}
        assert snap["universe"] == []
        assert snap["entries"] == []
        assert snap["dormant_series"] == []
        assert snap["unknown_settlement_index"] == []
        assert snap["unresolved_settlement_index"] == []
        assert snap["exchange_status"] is None
        assert snap["venue_shard_status"] == {}
        assert snap["generated_at_et"] == NOW.isoformat()
        assert isinstance(snap["generated_at_ts"], float)

    def test_kalshi_single_venue_with_index(self):
        series = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"}]
        markets = [_kalshi_market("2601011200-000",
                                 _dt(2026, 12, 1, 12, 0), _dt(2026, 12, 1, 12, 15))]
        resolved = {"KXBTC15M": {"index": "BRTI", "origin": "rules_primary@x",
                                "basis": ""}}
        snap = ud.build_snapshot(series, markets, [], NOW, resolved_indexes=resolved)
        btc = next(e for e in snap["entries"] if e["underlying"] == "BTC")
        assert btc["state"] == "SINGLE_VENUE"
        assert btc["venues"] == ["kalshi"]
        assert btc["asset_class"] == "CRYPTO"
        assert btc["session_open"] is True
        assert btc["markets"]["kalshi"]["series"] == "KXBTC15M"
        assert btc["markets"]["kalshi"]["market_tickers"] == ["KXBTC15M-2601011200-000"]
        assert btc["markets"]["kalshi"]["open_windows"] == 1
        assert btc["settlement_index"]["kalshi"] == "BRTI"
        assert btc["settlement_index_source"]["kalshi"]["origin"] == "rules_primary@x"
        assert snap["counts"]["single_venue"] == 1
        assert snap["counts"]["dormant"] == 0
        assert snap["universe"] == ["KXBTC15M"]

    def test_dormant_series_kept_and_listed(self):
        series = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"},
                  {"ticker": "KXSOL15M", "frequency": "fifteen_min"}]
        markets = [_kalshi_market("2601011200-000",
                                 _dt(2026, 12, 1, 12, 0), _dt(2026, 12, 1, 12, 15))]
        resolved = {"KXBTC15M": {"index": "BRTI", "origin": "o", "basis": ""},
                   "KXSOL15M": {"index": "UNKNOWN", "origin": "",
                                "basis": "venue names source but no feed"}}
        snap = ud.build_snapshot(series, markets, [], NOW, resolved_indexes=resolved)
        sol = next(e for e in snap["entries"] if e["underlying"] == "SOL")
        assert sol["state"] == "DORMANT"
        assert sol["venues"] == ["kalshi"]
        assert sol["markets"]["kalshi"]["market_tickers"] == []
        assert sol["markets"]["kalshi"]["open_windows"] == 0
        assert sol["settlement_index"]["kalshi"] == "UNKNOWN"
        assert snap["dormant_series"] == ["KXSOL15M"]
        assert "KXSOL15M" not in snap["universe"]
        assert "kalshi:KXSOL15M" in snap["unknown_settlement_index"]
        assert snap["counts"]["dormant"] == 1
        assert snap["counts"]["unknown_settlement_index"] == 1
        assert snap["unresolved_settlement_index"] == [
            {"series": "KXSOL15M", "basis": "venue names source but no feed"}]

    def test_poly_only_entry(self):
        poly = [{"slug": "btc-updown-15m-1234",
                 "gameStartTime": _iso(_dt(2026, 12, 1, 12, 0)),
                 "endDate": _iso(_dt(2026, 12, 1, 12, 15))}]
        snap = ud.build_snapshot([], [], poly, NOW)
        btc = next(e for e in snap["entries"] if e["underlying"] == "BTC")
        assert btc["state"] == "SINGLE_VENUE"
        assert btc["venues"] == ["polymarket_us"]
        assert btc["asset_class"] == "CRYPTO"
        assert btc["markets"]["polymarket_us"]["slugs"] == ["btc-updown-15m-1234"]
        assert btc["settlement_index"]["polymarket_us"] == "BRTI"
        assert snap["universe"] == ["POLY_US:BTC"]
        assert snap["counts"]["single_venue"] == 1

    def test_cross_venue_on_window_overlap(self):
        series = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"}]
        kmarket = _kalshi_market("2601011200-000",
                                _dt(2026, 12, 1, 12, 0), _dt(2026, 12, 1, 12, 15))
        poly = [{"slug": "btc-updown-15m-999",
                 "gameStartTime": _iso(_dt(2026, 12, 1, 12, 5)),
                 "endDate": _iso(_dt(2026, 12, 1, 12, 20))}]
        snap = ud.build_snapshot(series, [kmarket], poly, NOW)
        btc = next(e for e in snap["entries"] if e["underlying"] == "BTC")
        assert btc["state"] == "CROSS_VENUE"
        assert btc["venues"] == ["kalshi", "polymarket_us"]
        assert snap["counts"]["cross_venue"] == 1
        assert snap["universe"] == ["KXBTC15M"]

    def test_disjoint_windows_not_cross(self):
        series = [{"ticker": "KXBTC15M", "frequency": "fifteen_min"}]
        kmarket = _kalshi_market("2601011200-000",
                                _dt(2026, 12, 1, 12, 0), _dt(2026, 12, 1, 12, 15))
        poly = [{"slug": "btc-updown-15m-999",
                 "gameStartTime": _iso(_dt(2026, 12, 1, 13, 0)),
                 "endDate": _iso(_dt(2026, 12, 1, 13, 15))}]
        snap = ud.build_snapshot(series, [kmarket], poly, NOW)
        btc = next(e for e in snap["entries"] if e["underlying"] == "BTC")
        assert btc["state"] == "SINGLE_VENUE"

    def test_exchange_status_shards(self):
        es = {"exchange_index_statuses": [
            {"exchange_index": "BRTI", "status": "ok"},
            {"exchange_index": None, "status": "skip"},
            "not-a-dict",
        ]}
        snap = ud.build_snapshot([], [], [], NOW, exchange_status=es)
        assert snap["exchange_status"] is es
        assert snap["venue_shard_status"] == {"BRTI": {"exchange_index": "BRTI",
                                                      "status": "ok"}}

    def test_cme_traded_dormant_not_session_open(self):
        # a dormant CME_TRADED series has no open windows -> gate False
        series = [{"ticker": "KXWTI15M", "frequency": "fifteen_min"}]
        snap = ud.build_snapshot(series, [], [], NOW)
        wti = next(e for e in snap["entries"] if e["underlying"] == "WTI")
        assert wti["state"] == "DORMANT"
        assert wti["session_open"] is False
        assert wti["settlement_index"]["kalshi"] == "UNKNOWN"


# ---------------------------------------------------------------- CLI
class TestMain:
    def test_once_prints_json_and_rc0(self, monkeypatch, capsys, tmp_path):
        snap = {"counts": {"cross_venue": 1, "single_venue": 2, "dormant": 3,
                          "unknown_settlement_index": 4},
                "universe": ["A", "B"]}
        monkeypatch.setattr(ud, "discover_once", lambda out_path: snap)
        rc = ud.main(["--once", "--out", str(tmp_path / "u.json")])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["out"] == str(tmp_path / "u.json")
        assert payload["counts"] == snap["counts"]
        assert payload["universe_size"] == 2

    def test_once_failure_rc1_no_stdout(self, monkeypatch, capsys):
        def boom(out_path):
            raise RuntimeError("venue down")

        monkeypatch.setattr(ud, "discover_once", boom)
        rc = ud.main(["--once"])
        assert rc == 1
        assert capsys.readouterr().out == ""

    def test_poll_loop_repeats_and_stays_silent(self, monkeypatch, capsys):
        calls = {"n": 0}
        sleeps = []

        def fake_discover(out_path):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise KeyboardInterrupt
            return {"counts": {"cross_venue": 0, "single_venue": 1, "dormant": 0,
                              "unknown_settlement_index": 0},
                    "universe": ["X"]}

        monkeypatch.setattr(ud, "discover_once", fake_discover)
        monkeypatch.setattr(ud.time, "sleep", lambda s: sleeps.append(s))

        with pytest.raises(KeyboardInterrupt):
            ud.main(["--poll", "60"])
        assert calls["n"] == 3
        assert sleeps == [60, 60]
        assert capsys.readouterr().out == ""  # poll loop stays stdout-silent


# ---------------------------------------------------------------- discover_once
class TestDiscoverOnce:
    def test_writes_snapshot_and_returns_it(self, monkeypatch, tmp_path):
        class FakeClient:
            def __init__(self):
                self.closed = False

            def _request(self, method, path):
                return {"exchange_index_statuses": []}

            def close(self):
                self.closed = True

        monkeypatch.setitem(sys.modules, "kalshi_client",
                          types.SimpleNamespace(KalshiClient=FakeClient))
        monkeypatch.setattr(ud, "fetch_kalshi_universe",
                            lambda client: ([{"ticker": "KXBTC15M",
                                             "frequency": "fifteen_min"}], [], {}))
        monkeypatch.setattr(ud, "fetch_poly_us_markets", lambda: [])

        out = tmp_path / "nested" / "u.json"
        snap = ud.discover_once(out, now_et=NOW)
        assert out.exists()
        assert json.loads(out.read_text())["schema"] == "universe.discovery/1"
        assert snap["counts"]["single_venue"] == 0
        assert snap["exchange_status"] == {"exchange_index_statuses": []}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])