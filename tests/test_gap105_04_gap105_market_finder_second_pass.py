#!/usr/bin/env python3
"""GAP105-04 second-pass edge audit for market_finder.py (root module).

EXISTING COVERAGE (not duplicated here):
  tests/test_market_finder.py (17) covers the primary finder surface:
    find_active_markets returns tradeable brackets, filters by minutes left,
    parallel fetch, ticker dedup, bracket_role, mid_yes/skew/spread properties,
    the entry band on fresh orderbook prices, _build orderbook-derived asks,
    orderbook overrides, the no-ask false positive, and the liquidity guard.
  tests/test_market_finder_gap8.py and tests/test_market_finder_pace_gap4.py
  (8 each) cover list-ness, no-crash, pacing bounds, close_time parsing,
  between-window spacing, and no file/OS writes.

GAPS THIS FILE FILLS (unit-level helpers and edge paths the existing suites
never touch; grepped: settle_yes_cents/_parse_api_time/_dollars_to_cents/
_price_field/_parse_market_prices/_maker_entry_price/_fetch_orderbook/
_fetch_series_markets/_MarketResult/_get_finder_pool/extra_band/ALLOW_NO_BUYS
appear in 0 of those three files):
  1. _settle_yes_cents: new settlement_value_dollars schema vs result, legacy
     expiration_value accepted only when it already reads 0/100, invalid/unknown.
  2. _parse_api_time: "Z" vs naive vs invalid/empty; the non-string crash gap.
  3. _dollars_to_cents: the "1.0000" dollar field must be 100c, not 1c (the
     S-46 magnitude bug), with invalid/empty -> 0.
  4. _q: magnitude dispatch (dollars < 1 vs cents >= 1), invalid -> 0.
  5. _price_field: dollars preferred, legacy fallback only when the dollars
     field is empty, and NO fallback when it is present but unparseable (0).
  6. _parse_market_prices: yes_bid_size_fp vs yes_bid_size fallback, the
     yes_ask_size_fp NO-liquidity mapping, and no_bid_size ignored.
  7. _build: clamping of out-of-range prices/liquidity, strike floor_strike ->
     strike -> 0 with strike_type default, orderbook-derived asks and bid
     overrides (both sides and yes-only), and the YES/NO bid-history tracking
     with the "TICKER:no" key.
  8. _fetch_orderbook: KalshiAPIError and generic exceptions both return {} and
     the success path passes depth=5.
  9. _fetch_series_markets: 3 attempts with 0.5s/1.0s backoff, all-fail ->
     ([], [], 0), dedupe via `seen`, status/close_time filtering, the exact
     minutes_left boundaries (0 and 15.5 excluded-inclusive), the hedge band
     (1..HMAX) and the observed no-price-mid behaviour.
  10. _maker_entry_price: bid+1 vs bid on a 1-cent spread, the ask-1 clamp,
     and None for locked/crossed/out-of-range/non-finite/string-coercible input.
  11. _MarketResult: list subclass with total_available/tradable_count/extra
     and list equality.
  12. _get_finder_pool: singleton with max_workers=4.
  13. find_active_markets: the early orderbook skip when no market is in the
     entry window, the total-batch-failure per-market fallback, missing/empty
     batch entries falling back to summary prices, ALLOW_NO_BUYS including the
     NO side, the one-main-per-series cap, and MAX_HEDGE_PER_SERIES capping.

PINNED GAPS / PRECONDITIONS (documented, NOT asserted as correct behaviour):
  * _parse_api_time on a non-string (e.g. 123) raises AttributeError because
    only ValueError/TypeError are caught; a test tripwire is xfailed.
  * The `yb is None and ya is None -> mid 50.0` branch in _fetch_series_markets
    is unreachable: _q coerces every missing price to 0, so such a market is
    instead included with mid None through the yb <= 100-FETCH_MIN_P branch.
    Observed behaviour is asserted; the dead branch is reported, not "fixed".
  * _price_field returns 0 (no legacy fallback) when the dollars field is
    present but unparseable - measured, documented.
  * find_active_markets does not expose its FinderCounters, so the
    orderbook_fetch_failed accounting is asserted behaviourally (missing/empty
    batch entries fall back to summary), not by counter value.

Scope: production read-only (module imported, never edited). Pure/mocked
fixtures; no live network/keys/services; DRY only.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

import config
import market_finder as mf
from kalshi_client import KalshiAPIError
from market_finder import _MarketResult, MarketInfo

UTC = timezone.utc


def _mkt(ticker, yb="0.85", ya="0.87", nb="0.13", na="0.15",
         series="KXBTC15M", strike=100.0, liq="100", close=None, **extra):
    """A raw Kalshi-style market dict with dollar price fields and sizes.

    close defaults to now+2min so the market survives the minutes_left window;
    pass close=None-ish explicitly (or a past datetime) to test the filters.
    """
    if close is None:
        close = datetime.now(UTC) + timedelta(minutes=2)
    m = {
        "ticker": ticker,
        "series_ticker": series,
        "status": "active",
        "close_time": close.isoformat(),
        "floor_strike": strike,
        "yes_bid_dollars": yb,
        "yes_ask_dollars": ya,
        "no_bid_dollars": nb,
        "no_ask_dollars": na,
        "yes_bid_size_fp": liq,
        "yes_ask_size_fp": liq,
    }
    m.update(extra)
    return m


def _book(yb, nb, liq=100):
    return {"yes": [[yb, liq]], "no": [[nb, liq]]}


class _Client:
    """Minimal client: batch orderbooks (and a per-ticker fallback)."""

    def __init__(self, batch=None):
        self.batch = dict(batch or {})
        self.batch_calls = []

    def get_orderbooks_batch(self, tickers):
        self.batch_calls.append(list(tickers))
        return self.batch

    def get_orderbook(self, ticker, depth=5):
        return self.batch.get(ticker, {})


def _patch_fetch(monkeypatch, mains, hedges, total=None):
    def fake(client, series, now, *a, **k):
        return list(mains), list(hedges), len(mains) + len(hedges) if total is None else total
    monkeypatch.setattr(mf, "_fetch_series_markets", fake)


def _main(ticker, ml, series="KXBTC15M", **kw):
    return (_mkt(ticker, series=series, **kw), None, ml, None)


# ---------------------------------------------------------------------------
# _settle_yes_cents: new schema, result, legacy 0/100 fallback, unknown
# ---------------------------------------------------------------------------

def test_settle_yes_cents_new_schema_and_result_precedence():
    assert mf._settle_yes_cents({"settlement_value_dollars": "1.0000"}) == 100
    assert mf._settle_yes_cents({"settlement_value_dollars": "0.0000"}) == 0
    # new schema wins over a contradictory result
    assert mf._settle_yes_cents(
        {"settlement_value_dollars": "0.0000", "result": "yes"}) == 0
    assert mf._settle_yes_cents({"result": "yes"}) == 100
    assert mf._settle_yes_cents({"result": "no"}) == 0


def test_settle_yes_cents_legacy_fallback_only_for_zero_or_hundred():
    # expiration_value is the raw underlying price, not a payout...
    assert mf._settle_yes_cents({"expiration_value": "78029.99"}) is None
    # ...unless it already reads as 0/100
    assert mf._settle_yes_cents({"expiration_value": "1.00"}) == 100
    assert mf._settle_yes_cents({"expiration_value": "0"}) == 0
    # unparseable / missing -> unknown
    assert mf._settle_yes_cents({"expiration_value": "abc"}) is None
    assert mf._settle_yes_cents({}) is None


# ---------------------------------------------------------------------------
# _parse_api_time: Z vs naive vs malformed; non-string gap
# ---------------------------------------------------------------------------

def test_parse_api_time_z_naive_invalid_empty():
    z = mf._parse_api_time("2026-12-04T12:00:00Z")
    assert z == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    naive = mf._parse_api_time("2026-12-04T12:00:00")
    assert naive == datetime(2026, 12, 4, 12, 0)
    assert naive.tzinfo is None  # naive stays naive, not assumed UTC
    assert mf._parse_api_time("not-a-time") is None
    assert mf._parse_api_time("") is None
    assert mf._parse_api_time(None) is None


@pytest.mark.xfail(
    strict=False,
    reason="GAP: _parse_api_time catches (ValueError, TypeError) but a non-string "
           "hits str.replace and raises AttributeError instead of returning None")
def test_parse_api_time_non_string_returns_none_tripwire():
    assert mf._parse_api_time(123) is None


# ---------------------------------------------------------------------------
# _dollars_to_cents / _q / _price_field: magnitude dispatch
# ---------------------------------------------------------------------------

def test_dollars_to_cents_one_dollar_is_one_hundred_cents():
    # the S-46 regression: a "1.0000" dollar field must be 100c, not 1c
    assert mf._dollars_to_cents("1.0000") == 100
    assert mf._dollars_to_cents("0.5") == 50
    assert mf._dollars_to_cents(1) == 100
    assert mf._dollars_to_cents(None) == 0
    assert mf._dollars_to_cents("") == 0
    assert mf._dollars_to_cents("abc") == 0


def test_q_magnitude_dispatch_dollars_vs_cents():
    assert mf._q("0.75") == 75   # < 1 looks like dollars
    assert mf._q("75") == 75     # >= 1 looks like cents
    assert mf._q(1.0) == 1       # 1.0 is not < 1, so cents
    assert mf._q(0.5) == 50
    assert mf._q(None) == 0
    assert mf._q("") == 0
    assert mf._q("abc") == 0


def test_price_field_prefers_dollars_and_skips_fallback_on_invalid_dollars():
    # dollars present and valid -> legacy ignored
    assert mf._price_field({"yes_bid_dollars": "0.75", "yes_bid": 50},
                           "yes_bid_dollars", "yes_bid") == 75
    # dollars empty -> legacy cents
    assert mf._price_field({"yes_bid_dollars": "", "yes_bid": 50},
                           "yes_bid_dollars", "yes_bid") == 50
    # dollars present but unparseable -> 0, NO legacy fallback (pinned gap)
    assert mf._price_field({"yes_bid_dollars": "abc", "yes_bid": 50},
                           "yes_bid_dollars", "yes_bid") == 0


# ---------------------------------------------------------------------------
# _parse_market_prices: size key fallbacks and the NO-liquidity mapping
# ---------------------------------------------------------------------------

def test_parse_market_prices_size_key_fallbacks_and_ignores_no_bid_size():
    m = _mkt("SIZES", yb="0.70", ya="0.72", nb=None, na=None,
             yes_bid_size_fp="7", yes_bid_size="99",
             yes_ask_size_fp="11", no_bid_size="55")
    assert mf._parse_market_prices(m) == (70, 72, 0, 0, 7, 11)

    # fp keys absent -> legacy size keys, still no no_bid_size
    m2 = _mkt("SIZES2", yb="0.70", ya="0.72", nb=None, na=None, liq=None,
              yes_bid_size="9", yes_ask_size="13", no_bid_size="55")
    assert mf._parse_market_prices(m2) == (70, 72, 0, 0, 9, 13)

    # nothing sized -> zeros, no crash (fp keys absent)
    m3 = _mkt("SIZES3", yb="0.70", ya="0.72", nb=None, na=None, liq=None)
    assert mf._parse_market_prices(m3) == (70, 72, 0, 0, 0, 0)


# ---------------------------------------------------------------------------
# _build: clamping, strike fallback, orderbook asks, bid history
# ---------------------------------------------------------------------------

def test_build_clamps_out_of_range_prices_and_liquidity(caplog):
    caplog.set_level(logging.WARNING)
    m = _mkt("CLAMP", yb="1.50", ya="1.05", nb="-0.05", na="-0.50",
             yes_bid_size_fp="-1", yes_ask_size_fp="-1")
    info = mf._build(m, "KXBTC15M", datetime.now(UTC), 2.0, {})
    assert (info.yes_bid, info.yes_ask, info.no_bid, info.no_ask) == (100, 100, 0, 0)
    assert info.yes_liquidity == 0 and info.no_liquidity == 0
    assert "Clamped invalid values" in caplog.text
    assert "yes_bid=150" in caplog.text and "yes_liquidity=-100" in caplog.text


def test_build_strike_floor_then_legacy_then_zero_and_strike_type_default():
    # floor_strike wins
    assert mf._build(_mkt("F1", strike=100.0), "S", datetime.now(UTC), 1.0,
                     {}).strike == 100.0
    # floor_strike None -> legacy strike, with its strike_type
    m2 = _mkt("F3", strike=42.0)
    m2["floor_strike"] = None
    m2["strike"] = 42.0          # legacy key the fallback reads
    m2["strike_type"] = "daily"
    info2 = mf._build(m2, "S", datetime.now(UTC), 1.0, {})
    assert info2.strike == 42.0 and info2.strike_type == "daily"
    # neither strike field -> 0.0 and empty strike_type
    m3 = _mkt("F4", strike=None)
    m3.pop("floor_strike")
    info3 = mf._build(m3, "S", datetime.now(UTC), 1.0, {})
    assert info3.strike == 0.0 and info3.strike_type == ""


def test_build_orderbook_derives_asks_and_overrides_bids():
    # both sides: asks are derived from the opposite top bid, not summary
    info = mf._build(_mkt("OB1"), "S", datetime.now(UTC), 1.0,
                     {"yes": [[70, 5]], "no": [[30, 5]]})
    assert (info.yes_bid, info.yes_ask, info.no_bid, info.no_ask) == (70, 70, 30, 30)
    assert (info.yes_liquidity, info.no_liquidity) == (5, 5)
    # yes-only: bids from the book, asks stay on the summary
    info2 = mf._build(_mkt("OB2"), "S", datetime.now(UTC), 1.0,
                     {"yes": [[70, 5]]})
    assert (info2.yes_bid, info2.yes_ask) == (70, 87)
    assert (info2.no_bid, info2.no_ask) == (13, 15)


def test_build_tracks_yes_and_no_bid_history_and_skips_without_ticker():
    import signals

    calls = []
    real = signals._track_bid
    signals._track_bid = lambda t, p, ts: calls.append((t, p))
    try:
        mf._build(_mkt("TRACK1"), "S", datetime.now(UTC), 1.0,
                  {"yes": [[70, 5]], "no": [[30, 5]]})
        assert calls == [("TRACK1", 70), ("TRACK1:no", 30)]

        calls.clear()
        # zero YES bid -> no YES history call, NO still tracked
        mf._build(_mkt("TRACK2", yb="0.00", ya="0.12"), "S", datetime.now(UTC),
                  1.0, {"yes": [[0, 5]], "no": [[30, 5]]})
        assert calls == [("TRACK2:no", 30)]

        calls.clear()
        # no ticker -> nothing tracked
        mf._build({"series_ticker": "S", "floor_strike": 1}, "S",
                  datetime.now(UTC), 1.0, {"yes": [[70, 5]], "no": [[30, 5]]})
        assert calls == []
    finally:
        signals._track_bid = real


# ---------------------------------------------------------------------------
# _fetch_orderbook: both error shapes return {}, success passes depth=5
# ---------------------------------------------------------------------------

def test_fetch_orderbook_returns_empty_on_api_and_unexpected_errors():
    class ApiErr:
        def get_orderbook(self, ticker, depth=5):
            raise KalshiAPIError("nope")

    class Boom:
        def get_orderbook(self, ticker, depth=5):
            raise RuntimeError("unexpected")

    class Ok:
        def get_orderbook(self, ticker, depth=5):
            assert depth == 5
            return {"yes": [[1, 2]], "no": [[3, 4]]}

    assert mf._fetch_orderbook(ApiErr(), "T") == {}
    assert mf._fetch_orderbook(Boom(), "T") == {}
    assert mf._fetch_orderbook(Ok(), "T") == {"yes": [[1, 2]], "no": [[3, 4]]}


# ---------------------------------------------------------------------------
# _fetch_series_markets: retry/backoff, all-fail, filters, boundaries, hedges
# ---------------------------------------------------------------------------

def test_fetch_series_markets_retries_three_times_then_succeeds_with_backoff(
        monkeypatch):
    sleeps = []
    monkeypatch.setattr(mf.time, "sleep", lambda s: sleeps.append(s))

    class Flaky:
        def __init__(self):
            self.calls = 0

        def get_markets(self, **kw):
            self.calls += 1
            if self.calls < 3:
                raise KalshiAPIError("boom")
            return [_mkt("RETRY-1")]

    mains, hedges, total = mf._fetch_series_markets(
        Flaky(), "S", datetime.now(UTC), 80, 99, 12, 80, 99, set(),
        threading.Lock(), None)
    assert sleeps == [0.5, 1.0]           # 0.5 * 2**attempt, stops before the 3rd
    assert len(mains) == 1 and mains[0][0]["ticker"] == "RETRY-1"
    assert total == 1 and hedges == []


def test_fetch_series_markets_all_fail_returns_empty_and_zero_total(monkeypatch):
    monkeypatch.setattr(mf.time, "sleep", lambda s: None)

    class AlwaysFail:
        def get_markets(self, **kw):
            raise KalshiAPIError("down")

    assert mf._fetch_series_markets(
        AlwaysFail(), "S", datetime.now(UTC), 80, 99, 12, 80, 99, set(),
        threading.Lock(), None) == ([], [], 0)


def test_fetch_series_markets_filters_status_close_time_and_dedupes():
    now = datetime.now(UTC)
    raw = [
        _mkt("VALID"),
        _mkt("DUP"),
        _mkt("DUP"),                       # duplicate ticker -> skipped
        _mkt("CLOSED"),
        _mkt("BADCT"),
        _mkt("OLD"),
    ]
    raw[3]["status"] = "closed"
    raw[4]["close_time"] = "not-a-time"
    raw[5]["close_time"] = (now - timedelta(minutes=1)).isoformat()

    seen = set()
    counters = mf.FinderCounters()
    mains, hedges, total = mf._fetch_series_markets(
        _GetMarkets(raw), "S", now, 80, 99, 12,
        80, 99, seen, threading.Lock(), counters)

    assert [m["ticker"] for m, _, _, _ in mains] == ["VALID", "DUP"]
    # the first DUP is kept; the second was skipped by the `seen` dedupe
    assert total == len(raw)          # total counts every row returned
    assert counters.fetched == len(raw)
    assert len(seen) == len(raw) - 1  # the duplicate was the only skip


class _GetMarkets:
    def __init__(self, markets):
        self.markets = markets

    def get_markets(self, **kw):
        return self.markets


def test_fetch_series_markets_minutes_boundaries_zero_and_15_5():
    now = datetime.now(UTC)
    rows = [
        _mkt("M0", close=now),
        _mkt("M155", close=now + timedelta(minutes=15, seconds=30)),
        _mkt("M154", close=now + timedelta(minutes=15, seconds=24)),
        _mkt("M156", close=now + timedelta(minutes=15, seconds=36)),
        _mkt("MNEG", close=now - timedelta(minutes=1)),
    ]

    mains, _, total = mf._fetch_series_markets(
        _GetMarkets(rows), "S", now, 80, 99, 12, 80, 99, set(),
        threading.Lock(), None)

    tickers = [m["ticker"] for m, _, _, _ in mains]
    assert "M155" in tickers and "M154" in tickers   # 15.5 included (not > 15.5)
    assert "M156" not in tickers and "MNEG" not in tickers
    assert "M0" not in tickers                        # ml == 0 excluded
    assert total == len(rows)


def test_fetch_series_markets_hedge_band_and_unquoted_mid_none():
    now = datetime.now(UTC)
    unquoted = _mkt("UNQ", yb=None, ya=None, nb=None, na=None)
    hedge5 = _mkt("H5", yb=None, ya="0.05", nb=None, na=None)
    hedge0 = _mkt("H0", yb=None, ya="0.00", nb=None, na=None)
    hedge13 = _mkt("H13", yb=None, ya="0.13", nb=None, na=None)

    mains, hedges, _ = mf._fetch_series_markets(
        _GetMarkets([unquoted, hedge5, hedge0, hedge13]), "S", now, 80, 99, 12,
        80, 99, set(), threading.Lock(), None)

    # _q coerces missing prices to 0, so the mid-50.0 branch is unreachable:
    # every one of these enters the fetch band via yb <= 100-FETCH_MIN_P.
    assert {m["ticker"] for m, _, _, _ in mains} == {"UNQ", "H5", "H0", "H13"}
    # the unquoted market's mid is None (not 50.0) - documented dead branch
    assert [mid for m, _, _, mid in mains if m["ticker"] == "UNQ"] == [None]
    # only a 1..HMAX yes_ask hedges; 0 and 13 do not
    assert [h["ticker"] for h, _, _, _ in hedges] == ["H5"]


# ---------------------------------------------------------------------------
# _maker_entry_price: boundaries, clamp, rejections
# ---------------------------------------------------------------------------

def test_maker_entry_price_boundaries_and_rejects():
    assert mf._maker_entry_price(70, 72) == 71        # spread > 1 -> bid+1
    assert mf._maker_entry_price(70, 71) == 70        # spread 1 -> bid
    assert mf._maker_entry_price(98, 99) == 98        # ask-1 clamp
    assert mf._maker_entry_price("70", "72") == 71    # numeric strings coerce
    # locked / crossed / out of range / non-finite -> no honest quote
    for bid, ask in ((0, 50), (50, 50), (50, 40), (99, 100),
                     (float("nan"), 50), (float("inf"), 50), (50, float("nan"))):
        assert mf._maker_entry_price(bid, ask) is None


# ---------------------------------------------------------------------------
# _MarketResult / _get_finder_pool
# ---------------------------------------------------------------------------

def test_market_result_is_list_subclass_with_counts_and_extra():
    extra = ["x"]
    r = _MarketResult([1, 2], total_available=5, tradable_count=2, extra=extra)
    assert isinstance(r, list)
    assert r == [1, 2]              # plain list equality for existing callers
    assert r.total_available == 5
    assert r.tradable_count == 2
    assert r.extra == ["x"]
    assert r.extra is not extra     # copied, not aliased
    assert list(r) == [1, 2]


def test_get_finder_pool_is_a_singleton_with_four_workers(monkeypatch):
    monkeypatch.setattr(mf, "_FINDER_POOL", None)
    p1 = mf._get_finder_pool()
    p2 = mf._get_finder_pool()
    assert p1 is p2
    assert p1._max_workers == 4


# ---------------------------------------------------------------------------
# find_active_markets: early skip, batch fallback, ALLOW_NO_BUYS, caps
# ---------------------------------------------------------------------------

def test_find_active_markets_early_skips_orderbooks_outside_entry_window(
        monkeypatch):
    now = datetime.now(UTC)
    # ml 30 is outside [15-END, 15-START] = [0.2, 2.5] with the default window
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [_main("OUT", 30.0)], [])
    client = _Client({})

    result = mf.find_active_markets(client)

    assert result == [] and result.tradable_count == 0
    assert result.total_available == 1
    assert client.batch_calls == []      # early skip: no orderbook batch sent


def test_find_active_markets_batch_fallback_to_per_market_when_batch_empty(
        monkeypatch):
    now = datetime.now(UTC)
    m = _mkt("FALLBACK")
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [(m, now + timedelta(minutes=1), 1.0, None)], [])
    client = _Client({})

    fetched = []

    def fake_ob(client_, ticker, depth=5):
        fetched.append(ticker)
        return _book(85, 13)

    monkeypatch.setattr(mf, "_fetch_orderbook", fake_ob)

    result = mf.find_active_markets(client)

    assert client.batch_calls == [["FALLBACK"]]
    assert fetched == ["FALLBACK"]        # total batch failure -> per-market fan-out
    assert len(result) == 1 and result[0].ticker == "FALLBACK"
    assert result[0].yes_bid == 85 and result[0].yes_liquidity == 100


def test_find_active_markets_missing_or_empty_batch_entries_fall_back_to_summary(
        monkeypatch):
    now = datetime.now(UTC)
    # distinct series so the one-main-per-series cap does not collapse them
    t1 = _mkt("T1", series="KXBTC15M", yb="0.10", ya="0.12", nb="0.88", na="0.90")
    t2 = _mkt("T2", series="KXETH15M")
    t3 = _mkt("T3", series="KXSOL15M")
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [
        (t1, now + timedelta(minutes=1), 1.0, None),
        (t2, now + timedelta(minutes=2), 2.0, None),
        (t3, now + timedelta(minutes=3), 3.0, None),
    ], [])
    client = _Client({"T2": _book(85, 13), "T3": {"yes": [], "no": []}})

    result = mf.find_active_markets(client)

    # T1: missing batch entry -> summary (non-tradeable) -> excluded
    # T3: empty book -> summary (tradeable) -> included, no crash
    assert [r.ticker for r in result] == ["T2", "T3"]
    assert result[1].yes_ask == 87       # summary ask, not an empty book


def test_find_active_markets_allow_no_buys_includes_no_side(monkeypatch):
    now = datetime.now(UTC)
    m = _mkt("NO-SIDE", yb="0.10", ya="0.12", nb="0.88", na="0.90")
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [(m, now + timedelta(minutes=1), 1.0, None)], [])
    client = _Client({"NO-SIDE": _book(10, 88)})

    monkeypatch.setattr(config, "ALLOW_NO_BUYS", False)
    assert mf.find_active_markets(client) == []

    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    got = mf.find_active_markets(client)
    assert len(got) == 1 and got[0].ticker == "NO-SIDE"
    assert got[0].no_bid == 88 and got[0].no_ask == 90


def test_find_active_markets_series_cap_one_main_per_series(monkeypatch):
    now = datetime.now(UTC)
    t1 = _mkt("CAP1", strike=100.0)
    t2 = _mkt("CAP2", strike=200.0)
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [
        (t1, now + timedelta(minutes=1), 1.0, None),
        (t2, now + timedelta(minutes=2), 2.0, None),
    ], [])
    client = _Client({"CAP1": _book(85, 13), "CAP2": _book(85, 13)})

    result = mf.find_active_markets(client)

    assert [r.ticker for r in result] == ["CAP1"]   # second main deduped


def test_find_active_markets_max_hedge_per_series_caps_hedges(monkeypatch):
    now = datetime.now(UTC)
    main = _mkt("HMAIN", yb="0.10", ya="0.12", nb="0.88", na="0.90")  # non-tradeable
    h1 = _mkt("HH1", yb="0.05", ya="0.05")
    h2 = _mkt("HH2", yb="0.06", ya="0.06")
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
    _patch_fetch(monkeypatch, [
        (main, now + timedelta(minutes=1), 1.0, None),
    ], [(h1, now + timedelta(minutes=1), 1.0, 5),
        (h2, now + timedelta(minutes=1), 1.0, 6)])
    monkeypatch.setattr(config, "MAX_HEDGE_PER_SERIES", 1)
    monkeypatch.setattr(config, "HEDGE_YES_ASK_MAX", 12)
    client = _Client({"HMAIN": _book(10, 88), "HH1": _book(5, 95),
                      "HH2": _book(6, 94)})

    result = mf.find_active_markets(client)

    # sorted by ya, sliced to MAX_HEDGE_PER_SERIES * len(series) == 1
    assert [r.ticker for r in result] == ["HH1"]
    assert all(r.bracket_role == "HEDGE_NO" for r in result)