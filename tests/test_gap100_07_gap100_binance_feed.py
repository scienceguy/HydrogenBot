#!/usr/bin/env python3
"""GAP100-07: binance_feed.py extended audit - the six spot/price symbols no
test referenced as a unit target: spot_with_age, start_ws_streams, spot_price,
get_price, price_sources, composite_price.

Contract (from the module source):

spot_with_age(symbol, venue="binance") -> (price, age)
- (None, None) when the venue+symbol key has never ticked; otherwise the raw
  WS tick and its age in seconds (max(0, monotonic - ts)), regardless of the
  staleness guard. venue is part of the key ("BINANCE:BTCUSDT"), so a Coinbase
  tick never leaks into the Binance read; the base alias ("BTC" written for
  "BTCUSDT") resolves because _ws_set stores both.

start_ws_streams(symbols=None) -> None
- Idempotent: a second call returns without starting threads. Defaults to
  list(_KNOWN_BASES). Imports websockets; if missing, logs a warning, marks
  started and returns with no threads. Otherwise starts one daemon thread per
  feed named ws-<name> (binance, coinbase, and redstone when
  config.REDSTONE_ENABLED), each passing the symbols list.

spot_price(symbol="BTCUSDT") -> Optional[float]
- WS hit on the base asset -> that price, no REST. Otherwise composite_price
  with the original symbol (unknown bases have no WS entry and fall straight
  through).

get_price(symbol="BTCUSDT", timeout=10) -> Optional[float]
- Binance ticker/price first; on any failure walks _fallback_sources (okx,
  gateio, coinbase, redstone, kraken for BTC/ETH) and returns the first
  working quote; an unknown base logs an error and returns None; no source
  works returns None. The per-request timeout is the remaining budget floored
  to at least 1.

price_sources(symbol="BTCUSDT", timeout=10) -> Dict[str, float]
- Every reachable venue keyed by name: binance (through the symbol map, e.g.
  GOLD -> PAXGUSDT), the crypto fallbacks, and - only when nothing else
  returned - the commodity Yahoo path. Records the names tried in
  _LAST_SOURCES_TRIED. An unmapped symbol (SILVER) is skipped on Binance and
  has no crypto fallback, so it reaches the commodity leg.

composite_price(symbol="BTCUSDT", timeout=10) -> Optional[float]
- Median of the finite prices (mean of the two middle when even); None when
  no price is finite; warns when only one venue answered. Non-finite values
  are filtered before sorting.

Fixtures: fake HTTP sessions and fake WS loops; no live network, keys,
services or jobs. The only module state touched is _ws_prices (isolated per
test) and _LAST_SOURCES_TRIED (asserted, not assumed).

DRY-only: no production edits, no live calls.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time

import pytest

import binance_feed
import config


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class _RoutingSession:
    """HTTP session returning a payload per URL substring, else fails."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for needle, payload in self.routes:
            if needle in url:
                return _Resp(payload)
        raise AssertionError(f"unexpected GET {url}")


class _FailSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        raise RuntimeError(f"connection refused: {url}")


@pytest.fixture(autouse=True)
def _clean_ws():
    binance_feed._ws_prices.clear()
    yield
    binance_feed._ws_prices.clear()


# ---------------------------------------------------------------------------
# spot_with_age
# ---------------------------------------------------------------------------


class TestSpotWithAge:
    def test_absent_returns_none_pair(self):
        assert binance_feed.spot_with_age("BTCUSDT") == (None, None)

    def test_fresh_tick_returns_price_and_age(self):
        binance_feed._ws_set("BTCUSDT", 12345.0)
        price, age = binance_feed.spot_with_age("BTCUSDT")
        assert price == 12345.0
        assert age is not None and age >= 0.0

    def test_age_is_monotonic(self):
        binance_feed._ws_set("BTCUSDT", 1.0)
        _, first = binance_feed.spot_with_age("BTCUSDT")
        time.sleep(0.02)
        _, second = binance_feed.spot_with_age("BTCUSDT")
        assert second >= first >= 0.0
        assert second > 0.0

    def test_age_independent_of_staleness_guard(self, monkeypatch):
        # GAP-free contract: spot_with_age reports the raw age; the guard is
        # the caller's choice. A stale tick must still be returned.
        monkeypatch.setattr(binance_feed, "_WS_STALE_SECONDS", 0.0)
        binance_feed._ws_set("BTCUSDT", 77.0)
        price, age = binance_feed.spot_with_age("BTCUSDT")
        assert price == 77.0
        assert age > 0.0

    def test_venue_is_part_of_the_key(self):
        binance_feed._ws_set("BTCUSDT", 1.0, venue="binance")
        binance_feed._ws_set("BTCUSDT", 2.0, venue="coinbase")
        assert binance_feed.spot_with_age("BTCUSDT")[0] == 1.0
        assert binance_feed.spot_with_age("BTCUSDT", venue="coinbase")[0] == 2.0
        binance_feed._ws_prices.clear()
        assert binance_feed.spot_with_age("BTCUSDT") == (None, None)

    def test_base_alias_and_suffixed_symbol_resolve(self):
        # _ws_set stores the base key as well as the suffixed one
        binance_feed._ws_set("BTCUSDT", 5.0)
        assert binance_feed.spot_with_age("BTCUSDT")[0] == 5.0
        assert binance_feed.spot_with_age("BTC")[0] == 5.0

    def test_other_symbol_not_leaked(self):
        binance_feed._ws_set("ETHUSDT", 99.0)
        assert binance_feed.spot_with_age("BTCUSDT") == (None, None)
        assert binance_feed.spot_with_age("ETHUSDT")[0] == 99.0


# ---------------------------------------------------------------------------
# start_ws_streams
# ---------------------------------------------------------------------------


class _LoopRecorder:
    def __init__(self):
        self.calls = []
        self.events = {}

    def make(self, name):
        def fake(symbols):
            self.calls.append((name, list(symbols), threading.current_thread().name,
                               threading.current_thread().daemon))
            self.events.setdefault(name, threading.Event()).set()
        return fake

    def wait_all(self, timeout=5.0):
        for event in self.events.values():
            assert event.wait(timeout), "WS loop fake did not run"


class TestStartWsStreams:
    def _install(self, monkeypatch, rec, names=("binance", "coinbase")):
        for name in names:
            monkeypatch.setattr(binance_feed, f"_{name}_ws_loop", rec.make(name))

    def test_starts_one_thread_per_feed_with_symbols(self, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        self._install(monkeypatch, rec)
        binance_feed.start_ws_streams(["BTC", "ETH"])
        rec.wait_all()
        assert [c[0] for c in rec.calls] == ["binance", "coinbase"]
        assert all(c[1] == ["BTC", "ETH"] for c in rec.calls)
        assert "WS price stream started: binance" in caplog.text

    def test_threads_are_daemon_and_named_ws_feed(self, monkeypatch):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        self._install(monkeypatch, rec)
        binance_feed.start_ws_streams(["BTC"])
        rec.wait_all()
        by_name = {c[0]: c for c in rec.calls}
        assert set(by_name) == {"binance", "coinbase"}
        for name, _symbols, thread_name, daemon in by_name.values():
            assert thread_name == f"ws-{name}"
            assert daemon is True

    def test_defaults_to_all_known_bases(self, monkeypatch):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        monkeypatch.setattr(binance_feed, "_KNOWN_BASES", {"BTC", "ETH"})
        self._install(monkeypatch, rec)
        binance_feed.start_ws_streams()
        rec.wait_all()
        assert {tuple(sorted(c[1])) for c in rec.calls} == {("BTC", "ETH")}

    def test_redstone_added_only_when_enabled(self, monkeypatch):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        monkeypatch.setattr(config, "REDSTONE_ENABLED", True)
        self._install(monkeypatch, rec, names=("binance", "coinbase", "redstone"))
        binance_feed.start_ws_streams(["SOL"])
        rec.wait_all()
        assert sorted(c[0] for c in rec.calls) == ["binance", "coinbase", "redstone"]

    def test_redstone_omitted_when_disabled(self, monkeypatch):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        monkeypatch.setattr(config, "REDSTONE_ENABLED", False)
        self._install(monkeypatch, rec, names=("binance", "coinbase"))
        binance_feed.start_ws_streams(["SOL"])
        rec.wait_all()
        assert sorted(c[0] for c in rec.calls) == ["binance", "coinbase"]

    def test_idempotent_second_call_starts_nothing(self, monkeypatch):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        self._install(monkeypatch, rec)
        binance_feed.start_ws_streams(["BTC"])
        rec.wait_all()
        binance_feed.start_ws_streams(["ETH"])
        assert len(rec.calls) == 2  # the second call returned early
        assert all(c[1] == ["BTC"] for c in rec.calls)

    def test_missing_websockets_disables_streams(self, monkeypatch, caplog):
        rec = _LoopRecorder()
        monkeypatch.setattr(binance_feed, "_ws_started", False)
        self._install(monkeypatch, rec)
        monkeypatch.setitem(sys.modules, "websockets", None)
        binance_feed.start_ws_streams(["BTC"])
        assert rec.calls == []  # no feed thread started
        assert binance_feed._ws_started is True  # marked so it is not retried
        assert "websockets not installed" in caplog.text


# ---------------------------------------------------------------------------
# spot_price
# ---------------------------------------------------------------------------


class TestSpotPrice:
    def test_ws_hit_avoids_rest(self, monkeypatch):
        binance_feed._ws_set("BTCUSDT", 42.0)

        def _fail(*args, **kwargs):
            raise AssertionError("composite_price must not be called on a WS hit")

        monkeypatch.setattr(binance_feed, "composite_price", _fail)
        assert binance_feed.spot_price("BTCUSDT") == 42.0

    def test_ws_miss_falls_back_to_composite_with_original_symbol(self, monkeypatch):
        seen = {}

        def _composite(symbol, timeout=10):
            seen["symbol"] = symbol
            seen["timeout"] = timeout
            return 7.0

        monkeypatch.setattr(binance_feed, "composite_price", _composite)
        assert binance_feed.spot_price("ETHUSDT") == 7.0
        assert seen == {"symbol": "ETHUSDT", "timeout": 10}

    def test_ws_hit_on_base_alias(self, monkeypatch):
        binance_feed._ws_set("BTC", 3.0)

        def _fail(*args, **kwargs):
            raise AssertionError("composite_price must not be called on a WS hit")

        monkeypatch.setattr(binance_feed, "composite_price", _fail)
        assert binance_feed.spot_price("BTCUSDT") == 3.0

    def test_unknown_symbol_goes_straight_to_composite(self, monkeypatch):
        seen = {}

        def _composite(symbol, timeout=10):
            seen["symbol"] = symbol
            return 1.0

        monkeypatch.setattr(binance_feed, "composite_price", _composite)
        assert binance_feed.spot_price("NOTACRYPTOUSDT") == 1.0
        assert seen["symbol"] == "NOTACRYPTOUSDT"


# ---------------------------------------------------------------------------
# get_price
# ---------------------------------------------------------------------------


class TestGetPrice:
    def test_binance_rest_success(self, monkeypatch):
        session = _RoutingSession([("/ticker/price", {"price": "123.45"})])
        monkeypatch.setattr(binance_feed, "_session", session)
        assert binance_feed.get_price("BTCUSDT") == 123.45
        url, kwargs = session.calls[0]
        assert "/ticker/price" in url
        assert kwargs["params"] == {"symbol": "BTCUSDT"}
        assert 1 <= kwargs["timeout"] <= 10

    def test_binance_failure_falls_through_to_first_working_source(self, monkeypatch, caplog):
        # Binance must fail first, then OKX answers (okx is the first fallback)
        monkeypatch.setattr(binance_feed, "_session", _QueueSession(
            [RuntimeError("HTTP 451"), _Resp({"data": [{"last": "9.5"}]})]))
        assert binance_feed.get_price("BTCUSDT") == 9.5
        assert "using okx fallback price" in caplog.text

    def test_no_working_source_returns_none(self, monkeypatch):
        monkeypatch.setattr(binance_feed, "_session", _FailSession())
        assert binance_feed.get_price("BTCUSDT") is None

    def test_unknown_base_logs_and_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(binance_feed, "_session", _FailSession())
        assert binance_feed.get_price("NOTACRYPTOUSDT") is None
        assert "unknown base asset in symbol NOTACRYPTOUSDT" in caplog.text

    def test_timeout_budget_is_not_exceeded(self, monkeypatch):
        session = _RoutingSession([("/ticker/price", {"price": "1.0"})])
        monkeypatch.setattr(binance_feed, "_session", session)
        binance_feed.get_price("BTCUSDT", timeout=3)
        assert 1 <= session.calls[0][1]["timeout"] <= 3


class _QueueSession:
    """Returns items in order: a payload, or raise an exception instance."""

    def __init__(self, items):
        self.items = list(items)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


# ---------------------------------------------------------------------------
# price_sources
# ---------------------------------------------------------------------------


class TestPriceSources:
    def test_all_venues_keyed_by_name(self, monkeypatch):
        session = _RoutingSession([
            ("/ticker/price", {"price": "100.0"}),
            ("okx.com", {"data": [{"last": "101"}]}),
            ("gateio.ws", {"last": "102"}),
            ("exchange.coinbase.com", {"price": "103"}),
            ("redstone", [{"value": "104"}]),
            ("kraken.com", {"result": {"XBTUSD": {"c": ["105.0", "1"]}}}),
        ])
        monkeypatch.setattr(binance_feed, "_session", session)
        commodity_calls = []

        def _commodity(symbol, timeout=10):
            commodity_calls.append(symbol)
            return 999.0

        monkeypatch.setattr(binance_feed, "_commodity_price", _commodity)
        out = binance_feed.price_sources("BTCUSDT")
        assert out == {
            "binance": 100.0,
            "okx": 101.0,
            "gateio": 102.0,
            "coinbase": 103.0,
            "redstone": 104.0,
            "kraken": 105.0,
        }
        assert commodity_calls == []  # commodity only when nothing else returned
        assert binance_feed._LAST_SOURCES_TRIED == [
            "binance", "okx", "gateio", "coinbase", "redstone", "kraken",
        ]

    def test_binance_symbol_map_alias_is_used(self, monkeypatch):
        session = _RoutingSession([("/ticker/price", {"price": "2000.0"})])
        monkeypatch.setattr(binance_feed, "_session", session)
        out = binance_feed.price_sources("GOLDUSD")
        assert out == {"binance": 2000.0}
        # the mapped symbol (GOLD -> PAXGUSDT) is the query param, not the path
        assert session.calls[0][1]["params"]["symbol"] == "PAXGUSDT"
        assert len(session.calls) == 1  # no fallback for a non-crypto base

    def test_unmapped_symbol_goes_to_commodity_only(self, monkeypatch):
        monkeypatch.setattr(binance_feed, "_session", _FailSession())
        seen = []

        def _commodity(symbol, timeout=10):
            seen.append(symbol)
            return 50.0

        monkeypatch.setattr(binance_feed, "_commodity_price", _commodity)
        out = binance_feed.price_sources("SILVERUSDT")
        assert out == {"commodity": 50.0}
        assert seen == ["SILVERUSDT"]
        assert "binance" not in binance_feed._LAST_SOURCES_TRIED

    def test_all_sources_fail_returns_empty_dict(self, monkeypatch):
        monkeypatch.setattr(binance_feed, "_session", _FailSession())
        monkeypatch.setattr(binance_feed, "_commodity_price",
                            lambda symbol, timeout=10: None)
        assert binance_feed.price_sources("BTCUSDT") == {}
        assert "commodity" in binance_feed._LAST_SOURCES_TRIED
        assert "binance" in binance_feed._LAST_SOURCES_TRIED

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): price_sources strips USDT/USDC/USD but not '-USD', so "
        "BTC-USD builds the invalid Binance symbol BTC-USDT (its own "
        "_base_asset handles '-USD'), 400s and loses the venue before the "
        "fallbacks. If this XPASSes the gap is closed and the assertion "
        "becomes the contract."))
    def test_hyphen_suffix_stripped_before_binance_request(self, monkeypatch):
        # GAP: price_sources strips USDT/USDC/USD but not "-USD", so "BTC-USD"
        # builds the invalid Binance symbol "BTC-USDT" (its own _base_asset
        # handles "-USD"); the request 400s and the venue is lost before the
        # fallbacks run. If this XPASSes the gap is closed and the assertion
        # becomes the contract.
        session = _RoutingSession([("/ticker/price", {"price": "1.0"})])
        monkeypatch.setattr(binance_feed, "_session", session)
        monkeypatch.setattr(binance_feed, "_commodity_price",
                            lambda symbol, timeout=10: pytest.fail("no commodity path"))
        binance_feed.price_sources("BTC-USD")
        assert session.calls[0][1]["params"]["symbol"] == "BTCUSDT"

    def test_symbol_suffixes_stripped(self, monkeypatch):
        session = _RoutingSession([("/ticker/price", {"price": "3.0"})])
        monkeypatch.setattr(binance_feed, "_session", session)
        monkeypatch.setattr(binance_feed, "_commodity_price",
                            lambda symbol, timeout=10: pytest.fail("no commodity path"))
        assert binance_feed.price_sources("BTCUSD") == {"binance": 3.0}
        # the request used the bare base plus USDT, not the suffixed symbol
        assert session.calls[0][1]["params"]["symbol"] == "BTCUSDT"


# ---------------------------------------------------------------------------
# composite_price
# ---------------------------------------------------------------------------


class TestCompositePrice:
    def _patch_sources(self, monkeypatch, sources, calls=None):
        def _fake(symbol, timeout=10):
            if calls is not None:
                calls.append((symbol, timeout))
            return dict(sources)

        monkeypatch.setattr(binance_feed, "price_sources", _fake)

    def test_median_of_odd_count(self, monkeypatch):
        self._patch_sources(monkeypatch, {"a": 100.0, "b": 300.0, "c": 200.0})
        assert binance_feed.composite_price("BTCUSDT") == 200.0

    def test_median_of_even_count_averages_middle_two(self, monkeypatch):
        self._patch_sources(monkeypatch, {"a": 100.0, "b": 400.0, "c": 300.0, "d": 200.0})
        assert binance_feed.composite_price("BTCUSDT") == 250.0

    def test_non_finite_prices_filtered(self, monkeypatch):
        self._patch_sources(monkeypatch, {
            "a": float("nan"), "b": float("inf"), "c": 5.0, "d": 7.0,
        })
        assert binance_feed.composite_price("BTCUSDT") == 6.0

    def test_no_finite_price_returns_none_with_warning(self, monkeypatch, caplog):
        self._patch_sources(monkeypatch, {"a": float("nan"), "b": float("-inf")})
        assert binance_feed.composite_price("HYPEUSDT") is None
        assert "no valid prices for HYPEUSDT" in caplog.text

    def test_single_venue_warns_but_returns_it(self, monkeypatch, caplog):
        self._patch_sources(monkeypatch, {"only": 42.0})
        assert binance_feed.composite_price("BTCUSDT") == 42.0
        assert "only one venue available" in caplog.text

    def test_passes_symbol_and_timeout_through(self, monkeypatch):
        calls = []

        def _fake(symbol, timeout=10):
            calls.append((symbol, timeout))
            return {"a": 1.0, "b": 2.0}

        monkeypatch.setattr(binance_feed, "price_sources", _fake)
        assert binance_feed.composite_price("ETHUSDT", timeout=3) == 1.5
        assert calls == [("ETHUSDT", 3)]