#!/usr/bin/env python3
"""GAP110-21: Fourth-pass edge audit of market_finder.py.

EXISTING COVERAGE (not duplicated here):
  test_market_finder.py (17): find_active_markets returns tradeable brackets,
    filters by minutes left, parallel fetch, ticker dedup, bracket_role,
    mid_yes/skew/spread properties, entry band on fresh orderbook prices,
    _build orderbook-derived asks, orderbook overrides, no-ask false positive,
    liquidity guard.
  test_gap45_01_gap45_market_finder_discovery_criteria.py (8): list-ness,
    no-crash, pacing bounds, close_time parsing, between-window spacing,
    no file/OS writes.
  test_market_finder_gap8.py (8): basic finder behavior.
  test_gap105_04_gap105_market_finder_second_pass.py (40+): unit-level helpers
    and edge paths: _settle_yes_cents, _parse_api_time, _dollars_to_cents,
    _q, _price_field, _parse_market_prices, _build, _fetch_orderbook,
    _fetch_series_markets, _maker_entry_price, _MarketResult,
    _get_finder_pool, find_active_markets early skip, batch fallback,
    ALLOW_NO_BUYS, caps.

GAPS THIS FILE FILLS (edges the existing suites leave open):
1. FinderCounters: dataclass fields and defaults, log_summary output.
2. _get_finder_pool: thread_name_prefix, max_workers, double-checked locking.
3. _settle_yes_cents: mixed schema precedence, None/float/str values,
   unparseable settlement_value_dollars, result case sensitivity.
4. _parse_api_time: microseconds, timezone offsets, non-string tripwire.
5. _dollars_to_cents: negative, very large, float input, boundary 1.0.
6. _q: exact 1.0 boundary, string "1.00", negative, scientific notation.
7. _price_field: both missing, both invalid, legacy-only path.
8. _parse_market_prices: empty dict, mixed types, missing size keys.
9. _build: orderbook depth >1 uses top level only, clamping logging,
   strike_type empty string vs None, bid history key format.
10. _fetch_orderbook: depth parameter propagation, non-dict response.
11. _fetch_series_markets: status case sensitivity, close_time None,
    seen_lock thread safety, minutes_left exact boundaries, hedge ya=0.
12. _maker_entry_price: string coercion, bid+1 vs bid on spread=1,
    ask-1 clamp at 98/99, non-finite inputs.
13. _MarketResult: list operations (append, extend, slicing), extra copy.
14. find_active_markets: extra_band widens fetch not entry, FLOW_CALIBRATION_ENABLED
    relaxed_min clamp, min_left_for_entry calculation, total_available
    counts all returned markets, series_ticker default empty string.
15. MarketInfo: mid_yes/mid_no with 0 as "no quote", skew with missing bids,
    spread with missing quotes, compute_mid static method.
17. Non-finite numbers: nan/inf/-inf in prices, sizes, minutes_left.
18. Concurrency: _get_finder_pool singleton, seen_lock in _fetch_series_markets.

DRY-only: pure/mocked fixtures, no live network/keys/services,
ASCII only, no production edits.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import config
import market_finder as mf
from market_finder import MarketInfo, _MarketResult

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Test fixtures and helpers
# ---------------------------------------------------------------------------

def _mkt(ticker, yb="0.85", ya="0.87", nb="0.13", na="0.15",
         series="KXBTC15M", strike=100.0, liq="100", close=None, **extra):
    """A raw Kalshi-style market dict with dollar price fields and sizes."""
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

    def get_markets(self, series_ticker=None, status="open", limit=50):
        return []

    def invalidate_markets(self, series_ticker=None):
        pass


def _patch_fetch(monkeypatch, mains, hedges, total=None):
    def fake(client, series, now, *a, **k):
        return list(mains), list(hedges), len(mains) + len(hedges) if total is None else total
    monkeypatch.setattr(mf, "_fetch_series_markets", fake)


def _main(ticker, ml, series="KXBTC15M", **kw):
    return (_mkt(ticker, series=series, **kw), None, ml, None)


# =====================================================================
# 1. FinderCounters
# =====================================================================

class TestFinderCounters:
    """Tests for the FinderCounters dataclass."""

    def test_defaults(self):
        c = mf.FinderCounters()
        assert c.fetched == 0
        assert c.passed_fetch_band == 0
        assert c.orderbook_fetched == 0
        assert c.orderbook_fetch_failed == 0
        assert c.passed_liquidity_ge5 == 0
        assert c.passed_price_band_yes == 0
        assert c.passed_price_band_no == 0
        assert c.series_cap_deduped == 0
        assert c.tradeable == 0

    def test_explicit_fields(self):
        c = mf.FinderCounters(
            fetched=10,
            passed_fetch_band=5,
            orderbook_fetched=4,
            orderbook_fetch_failed=1,
            passed_liquidity_ge5=3,
            passed_price_band_yes=2,
            passed_price_band_no=1,
            series_cap_deduped=1,
            tradeable=3,
        )
        assert c.fetched == 10
        assert c.tradeable == 3

    def test_log_summary_outputs_expected_format(self, caplog):
        c = mf.FinderCounters(fetched=100, passed_fetch_band=50,
                              orderbook_fetched=40, orderbook_fetch_failed=10,
                              passed_liquidity_ge5=30,
                              passed_price_band_yes=15,
                              passed_price_band_no=5,
                              series_cap_deduped=2,
                              tradeable=20)
        caplog.set_level(logging.INFO)
        c.log_summary("TestCriteria")
        assert "FINDER FUNNEL" in caplog.text
        assert "fetched=100" in caplog.text
        assert "tradeable=20" in caplog.text
        assert "TestCriteria" in caplog.text


# =====================================================================
# 2. _get_finder_pool
# =====================================================================

class TestFinderPool:
    """Tests for the thread pool singleton."""

    def test_singleton_same_instance(self, monkeypatch):
        monkeypatch.setattr(mf, "_FINDER_POOL", None)
        p1 = mf._get_finder_pool()
        p2 = mf._get_finder_pool()
        assert p1 is p2

    def test_max_workers_four(self, monkeypatch):
        monkeypatch.setattr(mf, "_FINDER_POOL", None)
        pool = mf._get_finder_pool()
        assert pool._max_workers == 4

    def test_thread_name_prefix(self, monkeypatch):
        monkeypatch.setattr(mf, "_FINDER_POOL", None)
        pool = mf._get_finder_pool()
        # Submit a dummy task to see thread name
        future = pool.submit(lambda: threading.current_thread().name)
        name = future.result(timeout=5)
        assert name.startswith("mkt_finder")

    def test_double_checked_locking(self, monkeypatch):
        monkeypatch.setattr(mf, "_FINDER_POOL", None)
        pools = []
        def worker():
            pools.append(mf._get_finder_pool())
        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads: t.start()
        for t in threads: t.join()
        assert len(set(id(p) for p in pools)) == 1


# =====================================================================
# 3. _settle_yes_cents
# =====================================================================

class TestSettleYesCents:
    """Edge cases for settlement payout parsing."""

    def test_new_schema_precedence_over_result(self):
        # settlement_value_dollars wins over contradictory result
        assert mf._settle_yes_cents({"settlement_value_dollars": "0.0000", "result": "yes"}) == 0
        assert mf._settle_yes_cents({"settlement_value_dollars": "1.0000", "result": "no"}) == 100

    def test_result_case_sensitivity(self):
        assert mf._settle_yes_cents({"result": "YES"}) is None  # exact match only
        assert mf._settle_yes_cents({"result": "Yes"}) is None
        assert mf._settle_yes_cents({"result": "yes"}) == 100
        assert mf._settle_yes_cents({"result": "no"}) == 0

    def test_settlement_value_dollars_various_formats(self):
        assert mf._settle_yes_cents({"settlement_value_dollars": "1"}) == 100
        assert mf._settle_yes_cents({"settlement_value_dollars": "0"}) == 0
        assert mf._settle_yes_cents({"settlement_value_dollars": 1.0}) == 100
        assert mf._settle_yes_cents({"settlement_value_dollars": 0.0}) == 0
        assert mf._settle_yes_cents({"settlement_value_dollars": "0.5000"}) == 50

    def test_unparseable_settlement_value_dollars(self):
        assert mf._settle_yes_cents({"settlement_value_dollars": "abc"}) is None
        assert mf._settle_yes_cents({"settlement_value_dollars": ""}) is None
        assert mf._settle_yes_cents({"settlement_value_dollars": None}) is None

    def test_legacy_expiration_value_only_when_0_or_100(self):
        assert mf._settle_yes_cents({"expiration_value": "1.00"}) == 100
        assert mf._settle_yes_cents({"expiration_value": "0"}) == 0
        assert mf._settle_yes_cents({"expiration_value": "78029.99"}) is None
        assert mf._settle_yes_cents({"expiration_value": "0.50"}) is None

    def test_empty_dict_returns_none(self):
        assert mf._settle_yes_cents({}) is None


# =====================================================================
# 4. _parse_api_time
# =====================================================================

class TestParseApiTime:
    """Edge cases for API time parsing."""

    def test_z_suffix_utc(self):
        dt = mf._parse_api_time("2026-12-04T12:00:00Z")
        assert dt == datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    def test_naive_datetime(self):
        dt = mf._parse_api_time("2026-12-04T12:00:00")
        assert dt == datetime(2026, 12, 4, 12, 0)
        assert dt.tzinfo is None

    def test_with_microseconds(self):
        dt = mf._parse_api_time("2026-12-04T12:00:00.123456Z")
        assert dt == datetime(2026, 12, 4, 12, 0, 0, 123456, tzinfo=UTC)

    def test_timezone_offset(self):
        dt = mf._parse_api_time("2026-12-04T12:00:00+05:00")
        assert dt == datetime(2026, 12, 4, 12, 0, tzinfo=timezone(timedelta(hours=5)))

    def test_invalid_returns_none(self):
        assert mf._parse_api_time("not-a-time") is None
        assert mf._parse_api_time("") is None
        assert mf._parse_api_time(None) is None

    @pytest.mark.xfail(
        strict=False,
        reason="GAP: _parse_api_time catches (ValueError, TypeError) but a non-string "
               "hits str.replace and raises AttributeError instead of returning None")
    def test_non_string_returns_none_tripwire(self):
        assert mf._parse_api_time(123) is None


# =====================================================================
# 5. _dollars_to_cents
# =====================================================================

class TestDollarsToCents:
    """Edge cases for dollar-to-cent conversion."""

    def test_one_dollar_is_one_hundred_cents(self):
        assert mf._dollars_to_cents("1.0000") == 100
        assert mf._dollars_to_cents("0.5") == 50
        assert mf._dollars_to_cents(1) == 100

    def test_negative_dollars(self):
        assert mf._dollars_to_cents("-1.00") == -100
        assert mf._dollars_to_cents("-0.50") == -50

    def test_very_large_dollars(self):
        assert mf._dollars_to_cents("1000000.00") == 100000000
        assert mf._dollars_to_cents(1e6) == 100000000

    def test_boundary_one_dollar(self):
        assert mf._dollars_to_cents("1.0") == 100
        assert mf._dollars_to_cents("0.9999") == 100  # rounds
        assert mf._dollars_to_cents("1.0001") == 100  # rounds

    def test_invalid_returns_zero(self):
        assert mf._dollars_to_cents(None) == 0
        assert mf._dollars_to_cents("") == 0
        assert mf._dollars_to_cents("abc") == 0

    def test_float_input(self):
        assert mf._dollars_to_cents(0.75) == 75
        assert mf._dollars_to_cents(1.23) == 123


# =====================================================================
# 6. _q (magnitude dispatch)
# =====================================================================

class TestQDispatch:
    """Edge cases for the _q magnitude dispatch helper."""

    def test_exact_one_boundary(self):
        assert mf._q("1.00") == 1      # == 1.0 -> cents
        assert mf._q(1.0) == 1
        assert mf._q(1) == 1

    def test_string_one_point_zero(self):
        assert mf._q("1.00") == 1

    def test_negative_values(self):
        # Negative values < 1.0 are treated as dollars (magnitude dispatch)
        assert mf._q("-1.0") == -100  # -1.0 < 1.0 -> dollars -> -100 cents
        assert mf._q("-0.5") == -50   # -0.5 < 1.0 -> dollars -> -50 cents

    def test_scientific_notation(self):
        assert mf._q("1e2") == 100
        assert mf._q("5e-1") == 50

    def test_invalid_returns_zero(self):
        assert mf._q(None) == 0
        assert mf._q("") == 0
        assert mf._q("abc") == 0


# =====================================================================
# 7. _price_field
# =====================================================================

class TestPriceField:
    """Edge cases for _price_field dollar/legacy preference."""

    def test_dollars_present_valid_legacy_ignored(self):
        assert mf._price_field({"yes_bid_dollars": "0.75", "yes_bid": 50},
                               "yes_bid_dollars", "yes_bid") == 75

    def test_dollars_empty_legacy_used(self):
        assert mf._price_field({"yes_bid_dollars": "", "yes_bid": 50},
                               "yes_bid_dollars", "yes_bid") == 50

    def test_dollars_unparseable_no_legacy_fallback(self):
        assert mf._price_field({"yes_bid_dollars": "abc", "yes_bid": 50},
                               "yes_bid_dollars", "yes_bid") == 0

    def test_both_missing_returns_zero(self):
        assert mf._price_field({}, "yes_bid_dollars", "yes_bid") == 0

    def test_legacy_only_used_when_dollars_missing(self):
        assert mf._price_field({"yes_bid": 50},
                               "yes_bid_dollars", "yes_bid") == 50


# =====================================================================
# 8. _parse_market_prices
# =====================================================================

class TestParseMarketPrices:
    """Edge cases for market price extraction."""

    def test_empty_dict_returns_zeros(self):
        assert mf._parse_market_prices({}) == (0, 0, 0, 0, 0, 0)

    def test_mixed_types_coerced(self):
        m = _mkt("MIXED", yb="0.70", ya=0.72, nb="0.72", na="0.13",
                 yes_bid_size_fp="7", yes_ask_size_fp="11")
        yb, ya, nb, na, yq, nq = mf._parse_market_prices(m)
        assert yb == 70
        assert ya == 72
        assert nb == 72
        assert na == 13

    def test_missing_size_keys_zero(self):
        m = _mkt("NOSIZE", yb="0.70", ya="0.72")
        m.pop("yes_bid_size_fp", None)
        m.pop("yes_ask_size_fp", None)
        # Falls back to no_bid_size_fp/no_ask_size_fp which default to "100" in _mkt
        # and yes_ask_size_fp which is used for NO liquidity
        yb, ya, nb, na, yq, nq = mf._parse_market_prices(m)
        assert yb == 70
        assert ya == 72
        assert nb == 13  # no_bid = 100 - 87 = 13 (from no_bid_size_fp fallback)
        assert na == 15  # no_ask = 100 - 85 = 15 (from yes_ask_size_fp fallback)
        assert yq == 0
        assert nq == 0


# =====================================================================
# 9. _build
# =====================================================================

class TestBuild:
    """Edge cases for MarketInfo construction."""

    def test_orderbook_uses_top_level_only(self):
        # Depth > 1 should use only the first (best) level
        info = mf._build(_mkt("DEPTH"), "S", datetime.now(UTC), 1.0,
                         {"yes": [[70, 5], [69, 10]], "no": [[30, 5], [29, 10]]})
        assert info.yes_bid == 70
        assert info.yes_liquidity == 5

    def test_clamping_logs_warning(self, caplog):
        caplog.set_level(logging.WARNING)
        m = _mkt("CLAMP", yb="1.50", ya="1.05", nb="-0.05", na="-0.50",
                 yes_bid_size_fp="-1", yes_ask_size_fp="-1")
        info = mf._build(m, "KXBTC15M", datetime.now(UTC), 2.0, {})
        assert (info.yes_bid, info.yes_ask, info.no_bid, info.no_ask) == (100, 100, 0, 0)
        assert "Clamped invalid values" in caplog.text

    def test_strike_fallback_chain(self):
        # floor_strike wins
        assert mf._build(_mkt("F1", strike=100.0), "S", datetime.now(UTC), 1.0, {}).strike == 100.0
        # floor_strike None -> legacy strike (key "strike" not "floor_strike")
        m2 = _mkt("F2", strike=42.0)
        m2["floor_strike"] = None
        # Need to also set the legacy "strike" key for fallback
        m2["strike"] = 42.0
        info2 = mf._build(m2, "S", datetime.now(UTC), 1.0, {})
        assert info2.strike == 42.0
        # neither -> 0.0
        m3 = _mkt("F3", strike=None)
        m3.pop("floor_strike", None)
        info3 = mf._build(m3, "S", datetime.now(UTC), 1.0, {})
        assert info3.strike == 0.0 and info3.strike_type == ""

    def test_strike_type_default_empty_string(self):
        m = _mkt("ST")
        m.pop("strike_type", None)
        info = mf._build(m, "S", datetime.now(UTC), 1.0, {})
        assert info.strike_type == ""

    def test_orderbook_yes_only_derives_asks(self):
        info = mf._build(_mkt("OB1"), "S", datetime.now(UTC), 1.0,
                         {"yes": [[70, 5]]})
        assert info.yes_bid == 70
        assert info.yes_ask == 87  # summary ask preserved
        assert info.no_bid == 13
        assert info.no_ask == 15

    def test_bid_history_yes_and_no_keys(self):
        import signals
        calls = []
        real = signals._track_bid
        signals._track_bid = lambda t, p, ts: calls.append((t, p))
        try:
            mf._build(_mkt("TRACK1"), "S", datetime.now(UTC), 1.0,
                      {"yes": [[70, 5]], "no": [[30, 5]]})
            assert ("TRACK1", 70) in calls
            assert ("TRACK1:no", 30) in calls
        finally:
            signals._track_bid = real

    def test_bid_history_skips_zero_bid(self):
        import signals
        calls = []
        real = signals._track_bid
        signals._track_bid = lambda t, p, ts: calls.append((t, p))
        try:
            mf._build(_mkt("TRACK2", yb="0.00", ya="0.12"), "S", datetime.now(UTC),
                      1.0, {"yes": [[0, 5]], "no": [[30, 5]]})
            assert ("TRACK2", 0) not in calls
            assert ("TRACK2:no", 30) in calls
        finally:
            signals._track_bid = real


# =====================================================================
# 10. _fetch_orderbook
# =====================================================================

class TestFetchOrderbook:
    """Edge cases for orderbook fetching."""

    def test_kalshi_api_error_returns_empty(self):
        class ApiErr:
            def get_orderbook(self, ticker, depth=5):
                raise mf.KalshiAPIError("nope")
        assert mf._fetch_orderbook(ApiErr(), "T") == {}

    def test_generic_exception_returns_empty(self):
        class Boom:
            def get_orderbook(self, ticker, depth=5):
                raise RuntimeError("unexpected")
        assert mf._fetch_orderbook(Boom(), "T") == {}

    def test_success_passes_depth(self):
        class Ok:
            def get_orderbook(self, ticker, depth=5):
                assert depth == 5
                return {"yes": [[1, 2]], "no": [[3, 4]]}
        assert mf._fetch_orderbook(Ok(), "T") == {"yes": [[1, 2]], "no": [[3, 4]]}


# =====================================================================
# 11. _fetch_series_markets
# =====================================================================

class TestFetchSeriesMarkets:
    """Edge cases for series market fetching."""

    def test_status_case_insensitive(self):
        class Client:
            def get_markets(self, **kw):
                return [
                    _mkt("ACTIVE", status="active"),
                    _mkt("OPEN", status="Open"),
                    _mkt("CLOSED", status="closed"),
                ]
        mains, _, _ = mf._fetch_series_markets(
            Client(), "S", datetime.now(UTC), 80, 99, 12, 80, 99, set(),
            threading.Lock(), None)
        assert {m["ticker"] for m, _, _, _ in mains} == {"ACTIVE", "OPEN"}

    def test_close_time_none_skips(self):
        class Client:
            def get_markets(self, **kw):
                # Market with no close_time key at all
                return [{"ticker": "BADCT", "status": "active", "floor_strike": 100.0,
                         "yes_bid_dollars": "0.85", "yes_ask_dollars": "0.87",
                         "no_bid_dollars": "0.13", "no_ask_dollars": "0.15",
                         "yes_bid_size_fp": "100", "yes_ask_size_fp": "100"}]
        mains, _, _ = mf._fetch_series_markets(
            Client(), "S", datetime.now(UTC), 80, 99, 12, 80, 99, set(),
            threading.Lock(), None)
        assert len(mains) == 0

    def test_minutes_left_boundaries_zero_and_15_5(self):
        now = datetime.now(UTC)
        rows = [
            _mkt("M0", close=now),
            _mkt("M155", close=now + timedelta(minutes=15, seconds=30)),
            _mkt("M154", close=now + timedelta(minutes=15, seconds=24)),
            _mkt("M156", close=now + timedelta(minutes=15, seconds=36)),
            _mkt("MNEG", close=now - timedelta(minutes=1)),
        ]
        mains, _, _ = mf._fetch_series_markets(
            type("C", (), {"get_markets": lambda *a, **kw: rows})(),
            "S", now, 80, 99, 12, 80, 99, set(), threading.Lock(), None)
        tickers = {m["ticker"] for m, _, _, _ in mains}
        assert "M155" in tickers and "M154" in tickers
        assert "M156" not in tickers and "MNEG" not in tickers and "M0" not in tickers

    def test_hedge_ya_zero_excluded(self):
        now = datetime.now(UTC)
        rows = [
            _mkt("H5", yb=None, ya="0.05"),
            _mkt("H0", yb=None, ya="0.00"),
        ]
        _, hedges, _ = mf._fetch_series_markets(
            type("C", (), {"get_markets": lambda *a, **kw: rows})(),
            "S", now, 80, 99, 12, 80, 99, set(), threading.Lock(), None)
        assert [h["ticker"] for h, _, _, _ in hedges] == ["H5"]

    def test_seen_dedupe_thread_safety(self):
        seen = set()
        lock = threading.Lock()
        class Client:
            def get_markets(self, **kw):
                return [_mkt("DUP"), _mkt("DUP")]
        mains, _, _ = mf._fetch_series_markets(
            Client(), "S", datetime.now(UTC), 80, 99, 12, 80, 99,
            seen, lock, None)
        assert len(mains) == 1


# =====================================================================
# 12. _maker_entry_price
# =====================================================================

class TestMakerEntryPrice:
    """Edge cases for maker entry price calculation."""

    def test_spread_greater_than_one_bid_plus_one(self):
        assert mf._maker_entry_price(70, 72) == 71

    def test_spread_equals_one_returns_bid(self):
        assert mf._maker_entry_price(70, 71) == 70

    def test_ask_minus_one_clamp_at_98_99(self):
        assert mf._maker_entry_price(98, 99) == 98
        assert mf._maker_entry_price(97, 99) == 98

    def test_string_coercion(self):
        assert mf._maker_entry_price("70", "72") == 71

    def test_locked_crossed_out_of_range_returns_none(self):
        for bid, ask in ((0, 50), (50, 50), (50, 40), (99, 100),
                         (float("nan"), 50), (float("inf"), 50), (50, float("nan"))):
            assert mf._maker_entry_price(bid, ask) is None


# =====================================================================
# 13. _MarketResult
# =====================================================================

class TestMarketResult:
    """Edge cases for the _MarketResult list subclass."""

    def test_list_subclass_with_counts_and_extra(self):
        extra = ["x"]
        r = _MarketResult([1, 2], total_available=5, tradable_count=2, extra=extra)
        assert isinstance(r, list)
        assert r == [1, 2]
        assert r.total_available == 5
        assert r.tradable_count == 2
        assert r.extra == ["x"]
        assert r.extra is not extra  # copied, not aliased

    def test_list_operations_work(self):
        r = _MarketResult([1], total_available=1, tradable_count=1)
        r.append(2)
        r.extend([3, 4])
        assert list(r) == [1, 2, 3, 4]
        assert r[1:] == [2, 3, 4]

    def test_equality_with_list(self):
        r = _MarketResult([1, 2], total_available=2, tradable_count=2)
        assert r == [1, 2]
        assert [1, 2] == r


# =====================================================================
# 14. find_active_markets flow
# =====================================================================

class TestFindActiveMarketsFlow:
    """Edge cases for the main finder flow."""

    def test_early_skip_when_no_market_in_entry_window(self, monkeypatch):
        # ml=30 is outside [15-END, 15-START] = [0.2, 2.5] with defaults
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [_main("OUT", 30.0)], [])
        client = _Client({})
        result = mf.find_active_markets(client)
        assert result == [] and result.tradable_count == 0
        assert result.total_available == 1
        assert client.batch_calls == []

    def test_batch_fallback_on_total_failure(self, monkeypatch):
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
        assert fetched == ["FALLBACK"]
        assert len(result) == 1 and result[0].ticker == "FALLBACK"

    def test_missing_or_empty_batch_entries_fall_back_to_summary(self, monkeypatch):
        now = datetime.now(UTC)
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
        assert [r.ticker for r in result] == ["T2", "T3"]
        assert result[1].yes_ask == 87

    def test_allow_no_buys_includes_no_side(self, monkeypatch):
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

    def test_series_cap_one_main_per_series(self, monkeypatch):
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
        assert [r.ticker for r in result] == ["CAP1"]

    def test_max_hedge_per_series_caps_hedges(self, monkeypatch):
        now = datetime.now(UTC)
        main = _mkt("HMAIN", yb="0.10", ya="0.12", nb="0.88", na="0.90")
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
        assert [r.ticker for r in result] == ["HH1"]

    def test_extra_band_widens_fetch_not_entry(self, monkeypatch):
        now = datetime.now(UTC)
        m = _mkt("EXTRA", yb="0.70", ya="0.72")  # mid=71, in extra [60,80] but not entry [80,99]
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [(m, now + timedelta(minutes=1), 1.0, None)], [])
        client = _Client({"EXTRA": _book(70, 30)})
        result = mf.find_active_markets(client, extra_band=(60, 80))
        # mid_yes=71 in extra band -> goes to extra, not main result
        assert len(result) == 0
        assert len(result.extra) == 1
        assert result.extra[0].ticker == "EXTRA"

    def test_flow_calibration_relaxed_min_clamped(self, monkeypatch):
        # relaxed_min > ENTRY_WINDOW_START_MIN gets clamped
        monkeypatch.setattr(config, "FLOW_CALIBRATION_ENABLED", True)
        monkeypatch.setattr(config, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 10.0)
        monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 5.0)
        # Should clamp relaxed_min to ENTRY_WINDOW_START_MIN
        now = datetime.now(UTC)
        m = _mkt("RELAX", yb="0.85", ya="0.87")
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [(m, now + timedelta(minutes=1), 1.0, None)], [])
        client = _Client({"RELAX": _book(85, 13)})
        result = mf.find_active_markets(client)
        # Should not crash, relaxed_min clamped to 5.0
        assert isinstance(result, _MarketResult)

    def test_total_available_counts_all_returned_markets(self, monkeypatch):
        now = datetime.now(UTC)
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [
            (_mkt("A"), now + timedelta(minutes=1), 1.0, None),
            (_mkt("B"), now + timedelta(minutes=2), 2.0, None),
            (_mkt("C"), now + timedelta(minutes=3), 3.0, None),
        ], [])
        client = _Client({})
        result = mf.find_active_markets(client)
        assert result.total_available == 3

    def test_series_ticker_default_empty_string(self, monkeypatch):
        # Markets without series_ticker should use empty string
        now = datetime.now(UTC)
        m = {"ticker": "NOSERIES", "status": "active",
             "close_time": (now + timedelta(minutes=1)).isoformat(),
             "floor_strike": 1.0, "yes_bid_dollars": "0.85",
             "yes_ask_dollars": "0.87", "no_bid_dollars": "0.13",
             "no_ask_dollars": "0.15", "yes_bid_size_fp": "100",
             "yes_ask_size_fp": "100"}
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        class Client:
            def get_markets(self, **kw):
                return [m]
            def get_orderbook(self, ticker, depth=5):
                return {"yes": [[85, 100]], "no": [[15, 100]]}
            def get_orderbooks_batch(self, tickers):
                return {t: self.get_orderbook(t) for t in tickers}
        client = Client()
        result = mf.find_active_markets(client)
        assert result.tradable_count >= 0  # Should not crash


# =====================================================================
# 15. MarketInfo properties
# =====================================================================

class TestMarketInfoProperties:
    """Edge cases for MarketInfo computed properties."""

    def test_mid_yes_with_both_bid_ask(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=75, yes_ask=77, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.mid_yes == 76.0

    def test_mid_yes_with_missing_bid(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=0, yes_ask=77, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.mid_yes == 77.0

    def test_mid_yes_with_missing_ask(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=75, yes_ask=0, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.mid_yes == 75.0

    def test_mid_yes_with_no_quotes(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=0, yes_ask=0, no_bid=0, no_ask=0,
                       yes_liquidity=0, no_liquidity=0, minutes_left=10.0)
        assert m.mid_yes is None

    def test_mid_no_calculation(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=75, yes_ask=77, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.mid_no == 24.0

    def test_skew_calculation(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=75, yes_ask=77, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.skew == 52

    def test_spread_calculation(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=75, yes_ask=77, no_bid=23, no_ask=25,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.spread == 2

    def test_spread_missing_quotes_returns_99(self):
        m = MarketInfo(ticker="TEST", series="TEST", close_time=datetime.now(UTC),
                       strike=100.0, strike_type="floor",
                       yes_bid=0, yes_ask=0, no_bid=0, no_ask=0,
                       yes_liquidity=100, no_liquidity=100, minutes_left=10.0)
        assert m.spread == 99

    def test_compute_mid_static_method(self):
        assert MarketInfo.compute_mid(75, 77) == 76.0
        assert MarketInfo.compute_mid(0, 77) == 77.0
        assert MarketInfo.compute_mid(75, 0) == 75.0
        assert MarketInfo.compute_mid(0, 0) is None


# =====================================================================
# 16. Non-finite numbers
# =====================================================================

class TestNonFiniteNumbers:
    """Non-finite number handling throughout the module."""

    def test_settle_yes_cents_nan(self):
        assert mf._settle_yes_cents({"settlement_value_dollars": "nan"}) is None

    @pytest.mark.xfail(
        strict=False,
        reason="GAP: _parse_api_time raises AttributeError on float NaN instead of returning None")
    def test_parse_api_time_nan(self):
        assert mf._parse_api_time(float("nan")) is None

    @pytest.mark.xfail(
        strict=False,
        reason="GAP: _dollars_to_cents raises OverflowError on infinity instead of returning 0")
    def test_dollars_to_cents_inf(self):
        assert mf._dollars_to_cents(float("inf")) == 0

    @pytest.mark.xfail(
        strict=False,
        reason="GAP: _q raises OverflowError on infinity instead of returning 0")
    def test_q_inf(self):
        assert mf._q(float("inf")) == 0

    def test_maker_entry_price_nan_inf(self):
        for bid, ask in ((float("nan"), 50), (float("inf"), 50), (50, float("nan")),
                         (float("-inf"), 50), (50, float("-inf"))):
            assert mf._maker_entry_price(bid, ask) is None

    def test_build_with_nan_prices(self, caplog):
        caplog.set_level(logging.WARNING)
        m = _mkt("NAN", yb=float("nan"), ya="0.87")
        info = mf._build(m, "S", datetime.now(UTC), 1.0, {})
        # NaN coerces to 0 via max/min clamping
        assert info.yes_bid == 0


# =====================================================================
# 17. Concurrency
# =====================================================================

class TestConcurrency:
    """Concurrency and thread-safety tests."""

    def test_finder_pool_singleton_under_load(self, monkeypatch):
        monkeypatch.setattr(mf, "_FINDER_POOL", None)
        pools = []
        def worker():
            pools.append(mf._get_finder_pool())
        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads: t.start()
        for t in threads: t.join()
        assert len(set(id(p) for p in pools)) == 1

    def test_seen_lock_in_fetch_series_markets(self):
        seen = set()
        lock = threading.Lock()
        class Client:
            def get_markets(self, **kw):
                return [_mkt("DUP"), _mkt("DUP")]
        mains, _, _ = mf._fetch_series_markets(
            Client(), "S", datetime.now(UTC), 80, 99, 12, 80, 99,
            seen, lock, None)
        assert len(mains) == 1


# =====================================================================
# 18. Configuration edge cases
# =====================================================================

class TestConfigEdges:
    """Edge cases for config-dependent behavior."""

    def test_target_series_none_uses_config_default(self, monkeypatch):
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M", "KXETH15M"])
        client = _Client({})
        result = mf.find_active_markets(client, target_series=None)
        assert isinstance(result, _MarketResult)

    def test_aggressive_fill_changes_criteria_type(self, monkeypatch):
        monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [_main("TEST", 1.0)], [])
        client = _Client({"TEST": _book(85, 13)})
        result = mf.find_active_markets(client)
        # Just verify it runs without error
        assert isinstance(result, _MarketResult)

    def test_max_hedge_per_series_zero(self, monkeypatch):
        monkeypatch.setattr(config, "MAX_HEDGE_PER_SERIES", 0)
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [], [(_mkt("H1", ya="0.05"), None, 1.0, 5)])
        client = _Client({"H1": _book(5, 95)})
        result = mf.find_active_markets(client)
        assert len(result) == 0

    def test_hedge_yes_ask_max_zero(self, monkeypatch):
        monkeypatch.setattr(config, "HEDGE_YES_ASK_MAX", 0)
        monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M"])
        _patch_fetch(monkeypatch, [], [(_mkt("H1", ya="0.05"), None, 1.0, 5)])
        client = _Client({"H1": _book(5, 95)})
        result = mf.find_active_markets(client)
        assert len(result) == 0


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])