#!/usr/bin/env python3
"""GAP63-06: unit tests for crossvenue.py T15-31 up/down matcher.

Covers the public symbols no other test references:
  discover_kalshi_15m_events, fetch_kalshi_yes_no_mids,
  fetch_poly_us_updown_15m, match_updown_15m, print_updown_matches
plus the parsers (parse_kalshi_15m_event, parse_poly_us_updown_15m_slug),
the UpDownMatch dataclass and the window helpers they rely on.

DRY-only: every HTTP call is a fake, polymarket_us_client is injected through
sys.modules, and every window is built relative to the real clock with an
independent DST rule, so no test can go stale and nothing touches the network,
keys or services.

REPORTED GAPS: none. Two behaviours are pinned as characterisation, not gaps:
  * parse_poly_us_updown_15m_slug rejects a non-cpc- slug that parse_pm_slug
    accepts; match_updown_15m always builds cpc- slugs, so no live path is
    affected. Latent parser asymmetry only.
  * fetch_kalshi_yes_no_mids has no last_price fallback: a market with only
    last_price_dollars returns None even though a price exists.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/crossvenue.py")
_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
           "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "crossvenue_gap63_06", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()


# ---------------------------------------------------------------------------
# independent time helpers (do not reuse the module's DST rule)
# ---------------------------------------------------------------------------

def _et_offset_naive(naive: datetime) -> int:
    """US Eastern offset for a naive wall clock: -4 in DST, -5 otherwise."""
    y = naive.year
    second_sunday_mar = 8 + (6 - datetime(y, 3, 8).weekday()) % 7
    first_sunday_nov = 1 + (6 - datetime(y, 11, 1).weekday()) % 7
    dst_start = datetime(y, 3, second_sunday_mar, 2)
    dst_end = datetime(y, 11, first_sunday_nov, 2)
    return -4 if dst_start <= naive < dst_end else -5


def _et_naive_from_utc(dt_utc: datetime) -> datetime:
    naive = (dt_utc + timedelta(hours=-5)).replace(tzinfo=None)
    for _ in range(2):
        naive = (dt_utc + timedelta(hours=_et_offset_naive(naive))).replace(
            tzinfo=None)
    return naive


def _window(asset: str, start_utc: datetime):
    """(kalshi_ticker, poly_slug, et_start, et_end) for a UTC window start."""
    et_start = _et_naive_from_utc(start_utc)
    et_end = et_start + timedelta(minutes=15)
    ticker = "KX%s15M-%02d%s%02d%02d" % (
        asset, et_end.year % 100, _MONTHS[et_end.month - 1],
        et_end.day, et_end.hour * 100 + et_end.minute)
    slug = "cpc-%s-updown-15m-%s-%sz" % (
        asset.lower(), start_utc.strftime("%Y-%m-%d"),
        start_utc.strftime("%H%M"))
    return ticker, slug, et_start, et_end


def _future_start(hours: int) -> datetime:
    return (datetime.now(timezone.utc).replace(
        minute=0, second=0, microsecond=0) + timedelta(hours=hours))


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _mk_market(yes_bid=None, yes_ask=None, no_bid=None, no_ask=None, last=None):
    m = {}
    if yes_bid is not None:
        m["yes_bid_dollars"] = yes_bid
    if yes_ask is not None:
        m["yes_ask_dollars"] = yes_ask
    if no_bid is not None:
        m["no_bid_dollars"] = no_bid
    if no_ask is not None:
        m["no_ask_dollars"] = no_ask
    if last is not None:
        m["last_price_dollars"] = last
    return m


def _patch_get(monkeypatch, handler):
    calls = []

    def fake_get(url, params=None, timeout=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {}),
                      "timeout": timeout})
        return handler(url, params or {}, timeout)

    monkeypatch.setattr(CM.requests, "get", fake_get)
    return calls


def _patch_poly_client(monkeypatch, mapping=None, exc=None, record=None):
    fake = types.ModuleType("polymarket_us_client")

    def get_market_by_slug(slug):
        if record is not None:
            record.append(slug)
        if exc is not None:
            raise exc
        if mapping is not None and slug in mapping:
            return mapping[slug]
        raise AssertionError("unexpected slug: " + slug)

    fake.get_market_by_slug = get_market_by_slug
    monkeypatch.setitem(sys.modules, "polymarket_us_client", fake)


def _install_match_fakes(monkeypatch, tickers, kalshi_map, poly_map):
    record = []

    def fake_discover(timeout):
        record.append(("discover", timeout))
        return list(tickers)

    def fake_kalshi(ticker, timeout):
        record.append(("kalshi", ticker, timeout))
        return kalshi_map.get(ticker)

    def fake_poly(slug, timeout):
        record.append(("poly", slug, timeout))
        return poly_map.get(slug)

    monkeypatch.setattr(CM, "discover_kalshi_15m_events", fake_discover)
    monkeypatch.setattr(CM, "fetch_kalshi_yes_no_mids", fake_kalshi)
    monkeypatch.setattr(CM, "fetch_poly_us_updown_15m", fake_poly)
    return record


# ---------------------------------------------------------------------------
# parse_kalshi_15m_event
# ---------------------------------------------------------------------------

class TestParseKalshi15mEvent:
    def test_parse_kalshi_15m_event_close_is_window_end(self):
        asset, start, end = CM.parse_kalshi_15m_event("KXBTC15M-26NOV210730")
        assert asset == "BTC"
        assert start == datetime(2026, 11, 21, 7, 15)
        assert end == datetime(2026, 11, 21, 7, 30)
        assert start.tzinfo is None and end.tzinfo is None

    def test_parse_kalshi_15m_event_hour_boundary_previous_day_start(self):
        # 00:00 close on the 1st -> start 23:45 on the last day of October.
        asset, start, end = CM.parse_kalshi_15m_event("KXBTC15M-26NOV010000")
        assert asset == "BTC"
        assert start == datetime(2026, 10, 31, 23, 45)
        assert end == datetime(2026, 11, 1, 0, 0)

    def test_parse_kalshi_15m_event_invalid_inputs(self):
        assert CM.parse_kalshi_15m_event("KXBTC15M-26FOO210730") is None
        assert CM.parse_kalshi_15m_event("not-a-ticker") is None
        assert CM.parse_kalshi_15m_event("") is None


# ---------------------------------------------------------------------------
# parse_poly_us_updown_15m_slug
# ---------------------------------------------------------------------------

class TestParsePolyUsUpdown15mSlug:
    def test_parse_poly_us_updown_15m_slug_utc_start_to_et_window(self):
        asset, start, end = CM.parse_poly_us_updown_15m_slug(
            "cpc-btc-updown-15m-2026-11-20-1530z")
        assert asset == "BTC"
        assert start == datetime(2026, 11, 20, 10, 30)
        assert end == datetime(2026, 11, 20, 10, 45)
        assert start.tzinfo is None

    def test_parse_poly_us_updown_15m_slug_asset_and_summer_dst(self):
        # 19:45Z on 2026-07-15 is 15:45 EDT, not 14:45 EST.
        asset, start, end = CM.parse_poly_us_updown_15m_slug(
            "cpc-eth-updown-15m-2026-07-15-1945z")
        assert asset == "ETH"
        assert start == datetime(2026, 7, 15, 15, 45)
        assert end == datetime(2026, 7, 15, 16, 0)

    def test_parse_poly_us_updown_15m_slug_invalid(self):
        assert CM.parse_poly_us_updown_15m_slug(
            "btc-updown-15m-2026-11-20-1530z") is None
        assert CM.parse_poly_us_updown_15m_slug(
            "cpc-btc-updown-15m-2026-13-20-1530z") is None
        assert CM.parse_poly_us_updown_15m_slug("") is None

    def test_parse_poly_us_updown_15m_slug_non_cpc_rejected_but_parse_pm_slug_accepts(self):
        # Characterisation, not a gap: the two parsers disagree on the cpc-
        # prefix. match_updown_15m always builds cpc- slugs, so no live path
        # is affected; pinned so the asymmetry is visible, not "fixed".
        slug = "btc-updown-15m-2026-11-20-1530z"
        assert CM.parse_poly_us_updown_15m_slug(slug) is None
        assert CM.parse_pm_slug(slug) == ("BTC", datetime(2026, 11, 20, 10, 45))


# ---------------------------------------------------------------------------
# discover_kalshi_15m_events
# ---------------------------------------------------------------------------

class TestDiscoverKalshi15mEvents:
    def test_discover_kalshi_15m_events_aggregates_and_dedupes(self, monkeypatch):
        by_series = {
            "KXBTC15M": [{"event_ticker": "KXBTC15M-26NOV210730"},
                         {"event_ticker": "KXBTC15M-26NOV210715"}],
            "KXETH15M": [{"event_ticker": "KXETH15M-26NOV210730"},
                         {"event_ticker": "KXBTC15M-26NOV210730"}],  # dup
            "KXSOL15M": [],
            "KXXRP15M": [{"event_ticker": ""}],  # empty ticker ignored
        }
        calls = _patch_get(
            monkeypatch,
            lambda url, params, timeout: _Resp(
                {"events": by_series.get(params["series_ticker"], [])}))

        out = CM.discover_kalshi_15m_events(timeout=7)
        assert out == ["KXBTC15M-26NOV210730", "KXBTC15M-26NOV210715",
                       "KXETH15M-26NOV210730"]
        assert len(calls) == 4
        for c in calls:
            assert c["url"].endswith("/events")
            assert c["params"]["status"] == "open"
            assert c["params"]["limit"] == 200
            assert c["timeout"] == 7

    def test_discover_kalshi_15m_events_continues_after_one_series_fails(
            self, monkeypatch):
        def handler(url, params, timeout):
            if params["series_ticker"] == "KXETH15M":
                raise RuntimeError("boom")
            return _Resp({"events": [{"event_ticker":
                                     "KXBTC15M-26NOV210730"}]})

        _patch_get(monkeypatch, handler)
        assert CM.discover_kalshi_15m_events() == ["KXBTC15M-26NOV210730"]

    def test_discover_kalshi_15m_events_empty_is_empty_list(self, monkeypatch):
        _patch_get(monkeypatch,
                   lambda url, params, timeout: _Resp({"events": []}))
        assert CM.discover_kalshi_15m_events() == []


# ---------------------------------------------------------------------------
# fetch_kalshi_yes_no_mids
# ---------------------------------------------------------------------------

class TestFetchKalshiYesNoMids:
    def test_fetch_kalshi_yes_no_mids_averages_quotes(self, monkeypatch):
        calls = _patch_get(monkeypatch, lambda url, params, timeout: _Resp({
            "markets": [_mk_market(yes_bid=0.55, yes_ask=0.60,
                                  no_bid=0.40, no_ask=0.45)]}))
        assert CM.fetch_kalshi_yes_no_mids(
            "KXBTC15M-26NOV210730", timeout=3) == pytest.approx(
                (0.575, 0.425))
        assert calls[0]["url"].endswith("/markets")
        assert calls[0]["params"]["event_ticker"] == "KXBTC15M-26NOV210730"
        assert calls[0]["params"]["limit"] == 200
        assert calls[0]["timeout"] == 3

    def test_fetch_kalshi_yes_no_mids_last_price_only_is_none(self, monkeypatch):
        # Characterisation: no last_price fallback; a one-sided book is None
        # even when last_price_dollars is present.
        _patch_get(monkeypatch, lambda url, params, timeout: _Resp({
            "markets": [_mk_market(last=0.58)]}))
        assert CM.fetch_kalshi_yes_no_mids("KXBTC15M-26NOV210730") is None

    def test_fetch_kalshi_yes_no_mids_missing_one_side_is_none(self, monkeypatch):
        _patch_get(monkeypatch, lambda url, params, timeout: _Resp({
            "markets": [_mk_market(yes_bid=0.55, yes_ask=0.60)]}))
        assert CM.fetch_kalshi_yes_no_mids("KXBTC15M-26NOV210730") is None

    def test_fetch_kalshi_yes_no_mids_crossed_book_is_not_a_mid(self, monkeypatch):
        _patch_get(monkeypatch, lambda url, params, timeout: _Resp({
            "markets": [_mk_market(yes_bid=0.60, yes_ask=0.55,
                                  no_bid=0.40, no_ask=0.45)]}))
        assert CM.fetch_kalshi_yes_no_mids("KXBTC15M-26NOV210730") is None

    def test_fetch_kalshi_yes_no_mids_http_error_is_none(self, monkeypatch):
        def handler(url, params, timeout):
            raise RuntimeError("HTTP 500")

        _patch_get(monkeypatch, handler)
        assert CM.fetch_kalshi_yes_no_mids("KXBTC15M-26NOV210730") is None


# ---------------------------------------------------------------------------
# fetch_poly_us_updown_15m
# ---------------------------------------------------------------------------

class TestFetchPolyUsUpdown15m:
    def test_fetch_poly_us_updown_15m_market_sides(self, monkeypatch):
        seen = []
        _patch_poly_client(monkeypatch, record=seen, mapping={
            "cpc-btc-updown-15m-2026-11-20-1530z": {"market": {
                "marketSides": [
                    {"long": True, "marketSideType": "YES", "price": "0.57"},
                    {"long": False, "marketSideType": "NO", "price": "0.43"},
                ]}}})
        assert CM.fetch_poly_us_updown_15m(
            "cpc-btc-updown-15m-2026-11-20-1530z") == (0.57, 0.43)
        assert seen == ["cpc-btc-updown-15m-2026-11-20-1530z"]

    def test_fetch_poly_us_updown_15m_outcome_prices_fallback_bare_dict(
            self, monkeypatch):
        _patch_poly_client(monkeypatch, mapping={
            "cpc-eth-updown-15m-2026-11-20-1530z": {
                "outcomePrices": ["0.51", "0.49"]}})
        assert CM.fetch_poly_us_updown_15m(
            "cpc-eth-updown-15m-2026-11-20-1530z") == (0.51, 0.49)

    def test_fetch_poly_us_updown_15m_missing_side_is_none(self, monkeypatch):
        _patch_poly_client(monkeypatch, mapping={
            "cpc-btc-updown-15m-2026-11-20-1530z": {
                "marketSides": [{"long": True, "marketSideType": "YES",
                                 "price": "0.57"}],
                "outcomePrices": ["0.57"]}})
        assert CM.fetch_poly_us_updown_15m(
            "cpc-btc-updown-15m-2026-11-20-1530z") is None

    def test_fetch_poly_us_updown_15m_string_outcome_prices_is_none_gap(self, monkeypatch):
        # GAP (reported, not fixed): the live Polymarket US gateway sends
        # outcomePrices as a JSON-encoded string (pmxt#2616), but this fallback
        # only accepts a list, so a market with no marketSides returns None
        # instead of parsing it. Pinned, not worked around.
        _patch_poly_client(monkeypatch, mapping={
            "cpc-btc-updown-15m-2026-11-20-1530z": {
                "outcomePrices": "[\"0.57\",\"0.43\"]"}})
        assert CM.fetch_poly_us_updown_15m(
            "cpc-btc-updown-15m-2026-11-20-1530z") is None

    def test_fetch_poly_us_updown_15m_client_error_is_none(self, monkeypatch):
        _patch_poly_client(monkeypatch, exc=RuntimeError("429"))
        assert CM.fetch_poly_us_updown_15m(
            "cpc-btc-updown-15m-2026-11-20-1530z") is None

    def test_fetch_poly_us_updown_15m_module_unavailable_is_none(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "polymarket_us_client", None)
        assert CM.fetch_poly_us_updown_15m(
            "cpc-btc-updown-15m-2026-11-20-1530z") is None


# ---------------------------------------------------------------------------
# match_updown_15m
# ---------------------------------------------------------------------------

class TestMatchUpdown15m:
    def test_match_updown_15m_builds_slug_and_fields(self, monkeypatch):
        start_utc = _future_start(3)
        ticker, slug, et_start, et_end = _window("BTC", start_utc)
        record = _install_match_fakes(
            monkeypatch, [ticker], {ticker: (0.55, 0.44)},
            {slug: (0.57, 0.43)})

        matches = CM.match_updown_15m(timeout=11)
        assert len(matches) == 1
        m = matches[0]
        assert m.kalshi_event == ticker
        assert m.polymarket_slug == slug
        assert m.asset == "BTC"
        assert m.kalshi_yes_mid == 0.55 and m.kalshi_no_mid == 0.44
        assert m.poly_up_mid == 0.57 and m.poly_down_mid == 0.43
        assert m.deviation_cents == pytest.approx(-2.0)
        assert m.basis_risk_bps == 5.0
        assert m.tie_rule_risk is True
        assert m.window_start_et == et_start
        assert m.window_end_et == et_end
        assert m.minutes_left > 0
        assert record[0] == ("discover", 11)
        assert ("kalshi", ticker, 11) in record
        assert ("poly", slug, 11) in record

    def test_match_updown_15m_sorted_by_absolute_deviation(self, monkeypatch):
        t1, s1, _, _ = _window("BTC", _future_start(2))
        t2, s2, _, _ = _window("ETH", _future_start(6))
        _install_match_fakes(
            monkeypatch, [t1, t2],
            {t1: (0.50, 0.49), t2: (0.60, 0.39)},
            {s1: (0.55, 0.44), s2: (0.50, 0.49)})

        matches = CM.match_updown_15m()
        assert [m.kalshi_event for m in matches] == [t2, t1]
        assert matches[0].deviation_cents == pytest.approx(10.0)
        assert matches[1].deviation_cents == pytest.approx(-5.0)

    def test_match_updown_15m_skips_expired_window(self, monkeypatch):
        past_start = datetime.now(timezone.utc) - timedelta(hours=2)
        pticker, pslug, _, _ = _window("BTC", past_start)
        fticker, fslug, _, _ = _window("ETH", _future_start(3))
        record = _install_match_fakes(
            monkeypatch, [pticker, fticker],
            {pticker: (0.5, 0.5), fticker: (0.5, 0.5)},
            {pslug: (0.5, 0.5), fslug: (0.5, 0.5)})

        matches = CM.match_updown_15m()
        assert [m.kalshi_event for m in matches] == [fticker]
        assert ("kalshi", pticker, 20) not in record

    def test_match_updown_15m_skips_when_poly_missing(self, monkeypatch):
        t1, s1, _, _ = _window("BTC", _future_start(2))
        t2, s2, _, _ = _window("ETH", _future_start(6))
        _install_match_fakes(
            monkeypatch, [t1, t2],
            {t1: (0.5, 0.5), t2: (0.5, 0.5)},
            {s1: (0.5, 0.5)})  # s2 missing -> None -> skipped

        matches = CM.match_updown_15m()
        assert [m.kalshi_event for m in matches] == [t1]

    def test_match_updown_15m_skips_when_kalshi_missing(self, monkeypatch):
        t1, s1, _, _ = _window("BTC", _future_start(2))
        t2, s2, _, _ = _window("ETH", _future_start(6))
        _install_match_fakes(
            monkeypatch, [t1, t2],
            {t1: (0.5, 0.5)},  # t2 missing -> None -> skipped
            {s1: (0.5, 0.5), s2: (0.5, 0.5)})

        matches = CM.match_updown_15m()
        assert [m.kalshi_event for m in matches] == [t1]

    def test_match_updown_15m_skips_unparsable_ticker(self, monkeypatch):
        ticker, slug, _, _ = _window("BTC", _future_start(3))
        record = _install_match_fakes(
            monkeypatch, ["KXBTC15M-BADDATE", ticker],
            {ticker: (0.5, 0.5)}, {slug: (0.5, 0.5)})

        matches = CM.match_updown_15m()
        assert [m.kalshi_event for m in matches] == [ticker]
        assert ("kalshi", "KXBTC15M-BADDATE", 20) not in record

    def test_match_updown_15m_empty_discovery_is_empty(self, monkeypatch):
        _install_match_fakes(monkeypatch, [], {}, {})
        assert CM.match_updown_15m() == []


# ---------------------------------------------------------------------------
# print_updown_matches
# ---------------------------------------------------------------------------

def _mk_match(asset, event, slug, yes, up, dev, minutes_left, tie=True):
    return CM.UpDownMatch(
        kalshi_event=event, kalshi_yes_mid=yes, kalshi_no_mid=1.0 - yes,
        polymarket_slug=slug, poly_up_mid=up, poly_down_mid=1.0 - up,
        asset=asset, window_start_et=datetime(2026, 11, 20, 10, 30),
        window_end_et=datetime(2026, 11, 20, 10, 45),
        minutes_left=minutes_left, deviation_cents=dev,
        basis_risk_bps=5.0, tie_rule_risk=tie)


class TestPrintUpdownMatches:
    def test_print_updown_matches_empty(self, capsys):
        CM.print_updown_matches([])
        assert ("No Kalshi 15M / Polymarket US updown-15m pairs found."
                in capsys.readouterr().out)

    def test_print_updown_matches_rows_in_order(self, capsys):
        matches = [
            _mk_match("BTC", "KXBTC15M-26NOV210730",
                      "cpc-btc-updown-15m-2026-11-20-1530z",
                      0.55, 0.57, -2.0, 120),
            _mk_match("ETH", "KXETH15M-26NOV210730",
                      "cpc-eth-updown-15m-2026-11-20-1545z",
                      0.60, 0.50, 10.0, 95, tie=False),
        ]
        CM.print_updown_matches(matches)
        out = capsys.readouterr().out
        assert "Asset" in out and "Dev(c)" in out and "TieRisk" in out
        assert out.index("KXBTC15M-26NOV210730") < out.index(
            "KXETH15M-26NOV210730")
        assert "-2.0" in out and "+10.0" in out
        assert out.rstrip().endswith("No")

    def test_print_updown_matches_truncates_long_slug(self, capsys):
        long_slug = "cpc-btc-updown-15m-2026-11-20-1530z-000"
        CM.print_updown_matches([
            _mk_match("BTC", "KXBTC15M-26NOV210730", long_slug,
                      0.55, 0.57, -2.0, 120)])
        out = capsys.readouterr().out
        assert long_slug not in out
        assert long_slug[:38] in out