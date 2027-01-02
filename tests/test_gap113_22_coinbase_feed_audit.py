#!/usr/bin/env python3
"""
GAP113-22: coinbase_feed.py third-pass deep edge audit (DRY, test-only).

NOT restated from prior suites (left open, pinned here):
  * tests/test_gap48_02_gap48_coinbase_feed_parse.py - _base_asset suffixes
    (incl. USDC/bare/lowercase), _ws_set alias, cache set/get/stale/2x cleanup,
    spot_price fresh/stale/absent/unknown/none, start_ws_streams idempotence
    and missing websockets, plus a RE-IMPLEMENTATION of the WS parse loop body.
  * tests/test_gap105_11_gap105_coinbase_feed_second_pass.py - the REAL
    _coinbase_ws_async driven with STRING "-USD" prices, malformed/non-ticker/
    missing-price/non-finite messages, cache boundaries (stale/2x/future clamp/
    zero price), G1 hyphenated USDT, G2 non-finite, G3 empty-list default, and
    the retry/backoff schedule at the 1.0x jitter point (time%1 == 0.5).

This file pins ONLY input cases and boundaries those suites left open, on the
REAL _coinbase_ws_async / _coinbase_ws_loop:
  1. numeric (JSON number/int) price accepted via float() - prior parser tests
     use string prices only.
  2. explicit null or empty product_id is skipped and the stream continues -
     prior covers a missing price, not a null/empty product_id.
  3. hyphenated non-"-USD" product_ids ("BTC-PERP", "BTC-USDC") are cached
     under the full symbol but do NOT feed the base, so spot_price("<BASE>")
     stays None - the parser strips only "-USD" and _base_asset cannot resolve
     the hyphenated form. (Prior G1 is _base_asset("BTC-USDT") directly; this
     is the parser-level consequence for a ticker that never reaches the base.)
  4. a "tickers" container of the wrong type (dict) skips that message but the
     stream continues - prior covers non-dict JSON and missing price, not a
     wrong-typed nested container.
  5. retry jitter LOW bound: the schedule at integer time (time%1 == 0, 0.8x
     factor) is pinned; the prior suite pins only the 1.0x midpoint.

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import coinbase_feed as cf


@pytest.fixture(autouse=True)
def reset_coinbase_state():
    """Isolate the module-level WS cache per test."""
    cf._ws_prices.clear()
    cf._ws_started = False
    yield
    cf._ws_prices.clear()
    cf._ws_started = False


class _FakeWS:
    """Minimal websockets connection: async CM + async iterable of messages."""

    def __init__(self, messages):
        self._messages = list(messages)
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


def _install_fake_websockets(monkeypatch, messages):
    created = []
    mod = types.ModuleType("websockets")

    def connect(url, **kwargs):
        ws = _FakeWS(messages)
        created.append(ws)
        return ws

    mod.connect = connect
    monkeypatch.setitem(sys.modules, "websockets", mod)
    return created


def _feed(monkeypatch, messages):
    _install_fake_websockets(monkeypatch, messages)
    subscribe = {"type": "subscribe", "channel": "ticker",
                 "product_ids": ["BTC-USD"]}
    asyncio.run(cf._coinbase_ws_async("wss://fake", subscribe))


def _ticker(product_id, price):
    return json.dumps({"channel": "ticker", "events": [
        {"tickers": [{"product_id": product_id, "price": price}]}
    ]})


class _Clock:
    """Deterministic stand-in for the time module."""

    def __init__(self, t=1000.0):
        self.t = t
        self.sleeps = []

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)


# ---------------------------------------------------------------------------
# 1. numeric (JSON number/int) price accepted via float() - prior tests use
#    string prices only.
# ---------------------------------------------------------------------------


class TestNumericPriceAccepted:
    def test_float_price_accepted(self, monkeypatch):
        _feed(monkeypatch, [_ticker("BTC-USD", 50000.0)])
        assert cf.spot_price("BTC") == pytest.approx(50000.0)

    def test_int_price_accepted(self, monkeypatch):
        _feed(monkeypatch, [_ticker("BTC-USD", 50000)])
        assert cf.spot_price("BTC") == pytest.approx(50000.0)


# ---------------------------------------------------------------------------
# 2. explicit null / empty product_id skipped, stream continues - prior covers
#    a missing price, not a null/empty product_id.
# ---------------------------------------------------------------------------


class TestNullOrEmptyProductIdSkipped:
    def test_null_product_id_skipped_not_cached(self, monkeypatch):
        # product_id present but null: sym becomes None, never cached under BTC,
        # so a BTC-USD spot must stay None (not the ticker's 100.0).
        _feed(monkeypatch, [_ticker(None, "100.0")])
        assert cf.spot_price("BTC") is None

    def test_null_and_empty_product_id_stream_continues(self, monkeypatch):
        # A null product_id is skipped via the exception path and an empty one
        # via the falsy check; both must not kill the stream, so the following
        # valid BTC-USD tick still applies.
        _feed(monkeypatch, [_ticker(None, "100.0"),
                            _ticker("", "150.0"),
                            _ticker("BTC-USD", "200.0")])
        assert cf.spot_price("BTC") == pytest.approx(200.0)


# ---------------------------------------------------------------------------
# 3. hyphenated non-"-USD" product_ids do not feed the base - the parser
#    strips only "-USD" and _base_asset cannot resolve the hyphenated form.
#    Prior G1 is _base_asset("BTC-USDT") directly; this is parser-level.
# ---------------------------------------------------------------------------


class TestHyphenatedNonUsdProductIdDoesNotFeedBase:
    def test_perp_and_hyphenated_usdc_tickers_do_not_update_base(self, monkeypatch):
        # Non-"-USD" product_ids are cached under the full symbol only, so the
        # BASE price is untouched: spot_price("BTC") stays None for both.
        _feed(monkeypatch, [_ticker("BTC-PERP", "100.0")])
        assert cf.spot_price("BTC") is None
        _feed(monkeypatch, [_ticker("BTC-USDC", "300.0")])
        assert cf.spot_price("BTC") is None

    def test_clean_dash_usd_ticker_still_updates_base(self, monkeypatch):
        # Control: the SAME harness with a clean "-USD" product DOES update the
        # base, so the two assertions above are not a vacuous cache failure.
        _feed(monkeypatch, [_ticker("BTC-USD", "400.0")])
        assert cf.spot_price("BTC") == pytest.approx(400.0)


# ---------------------------------------------------------------------------
# 4. a "tickers" container of the wrong type (dict) skips that message but the
#    stream continues - prior covers non-dict JSON and missing price, not a
#    wrong-typed nested container.
# ---------------------------------------------------------------------------


class TestWrongTypedTickersContainer:
    def test_dict_tickers_skips_message_but_stream_continues(self, monkeypatch):
        bad = json.dumps({"channel": "ticker",
                          "events": [{"tickers": {"BTC-USD": {"price": "100.0"}}}]})
        good = _ticker("BTC-USD", "200.0")
        _feed(monkeypatch, [bad, good])
        # The dict-typed tickers message is skipped (its keys are strings, so
        # t.get raises and the per-message handler continues); the next valid
        # message still applies, so the stream is not dead.
        assert cf.spot_price("BTC") == pytest.approx(200.0)


# ---------------------------------------------------------------------------
# 5. retry jitter LOW bound: at integer time (time%1 == 0, 0.8x factor) the
#    schedule is pinned; the prior suite pins only the 1.0x midpoint (t%1==0.5).
# ---------------------------------------------------------------------------


class TestRetryJitterLowBound:
    def _run_loop(self, monkeypatch, fake_async, max_retries, t=1000.0):
        clock = _Clock(t)
        monkeypatch.setattr(cf, "time", clock)
        monkeypatch.setattr(cf, "_COINBASE_WS_MAX_RETRIES", max_retries)
        monkeypatch.setattr(cf, "_coinbase_ws_async", fake_async)
        loop = asyncio.new_event_loop()
        monkeypatch.setattr(cf.asyncio, "new_event_loop", lambda: loop)
        monkeypatch.setattr(cf.asyncio, "set_event_loop", lambda l: None)
        try:
            cf._coinbase_ws_loop(["BTC"])
        finally:
            loop.close()
        return clock

    def test_jitter_low_bound_integer_time_uses_0_8x(self, monkeypatch):
        calls = {"n": 0}

        async def always_fail(*args, **kwargs):
            calls["n"] += 1
            raise ConnectionError("down")

        # t=1000.0 -> time.time() % 1 == 0 -> jitter factor 0.8, so the first
        # backoff sleep is 0.8 * 2.0 = 1.6 and the schedule doubles at 0.8x.
        # max_retries=6 emits 5 sleeps (one per retry 1-5); the 6th failure
        # gives up without a trailing sleep. The prior suite pins t%1==0.5
        # (1.0x -> 2.0, 4.0, ...); this pins the LOW endpoint.
        clock = self._run_loop(monkeypatch, always_fail, 6, t=1000.0)
        assert calls["n"] == 6
        assert clock.sleeps == pytest.approx([1.6, 3.2, 6.4, 12.8, 25.6])
        # Exactly 0.8x the integer backoff schedule [2, 4, 8, 16, 32].
        assert clock.sleeps == pytest.approx([b * 0.8 for b in (2.0, 4.0, 8.0, 16.0, 32.0)])