"""GAP105-11: coinbase_feed.py second-pass edge audit.

Existing suites already pin the primary surface and are NOT duplicated here:
  * tests/test_gap48_02_gap48_coinbase_feed_parse.py (26 tests) - suffix
    parsing, cache set/get/stale/alias, 2x cleanup eviction, spot_price
    fresh/stale/absent, start_ws_streams idempotence and missing websockets,
    plus a re-implementation of the WS parse loop body.
  * tests/test_coinbase_reference.py, test_gap46_05_..., test_gap103_05_... -
    credential handling and reference/guard freshness around the feed.

Gaps this file fills (left open by the existing coverage):
  1. The real _coinbase_ws_async parser is never called: the gap48 test
     re-implements the loop body inline. New tests drive the actual coroutine
     with a fake websockets connection (string price, multiple tickers, missing
     price, non-ticker, missing events key, non-dict JSON, malformed JSON) and
     assert the subscribe payload is forwarded verbatim.
  2. Exact stale-threshold boundary: spot_price uses a strict '>', so a price
     exactly at _WS_STALE_SECONDS is fresh and just over is stale. The old
     tests use -2.0 and -0.01, never the boundary.
  3. Exact 2x cleanup boundary: _ws_set keeps ts >= now - 2*threshold, so an
     entry exactly at 2x survives and just over is evicted. The old test uses
     a 100s age.
  4. spot_with_age clamps a future timestamp to age 0.0 (never negative);
     untested.
  5. A legitimate 0.0 cached price must not be treated as missing
     (spot_with_age/spot_price test the tuple, not the price); untested.
  6. WS loop retry/backoff schedule is untested: doubling, the 60s sleep cap,
     reset-on-success, and exhaustion returning after exactly max_retries
     attempts.

REPORTED GAPS (pinned, not fixed; production source untouched):
  G1 _base_asset("BTC-USDT") is None. The suffix loop tries "USDT" before
     "-USD", so the hyphenated USDT form strips to "BTC-" and fails the known
     base check, although the docstring says it strips USDT and bare
     "BTCUSDT" works. Low severity: gates passes bare bases, so no current
     caller hits it.
  G2 The WS parser caches a non-finite price: float("NaN")/float("Infinity")
     succeed, so the cache and spot_price serve nan/inf with no finiteness
     check. gates._spot_from_coinbase returns any non-None value (it checks
     only `is not None`), so a nan price would reach the evaluation path.
     Reachable if the venue emits a non-finite price string.
  G3 start_ws_streams([]) starts the full universe: `symbols or
     list(_KNOWN_BASES)` treats the empty sequence as "use the default", so
     an explicit empty list cannot start zero streams.
"""
import asyncio
import json
import math
import sys
import types

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import coinbase_feed as cf


@pytest.fixture(autouse=True)
def reset_coinbase_state():
    """Isolate the module-level WS cache and started flag per test."""
    cf._ws_prices.clear()
    cf._ws_started = False
    yield
    cf._ws_prices.clear()
    cf._ws_started = False


class _Clock:
    """Deterministic stand-in for the time module (monotonic/time/sleep)."""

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
# Boundaries: stale threshold and the 2x cleanup cutoff
# ---------------------------------------------------------------------------

class TestCacheBoundaries:
    def test_spot_price_fresh_exactly_at_threshold(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(cf, "time", clock)
        monkeypatch.setattr(cf, "_WS_STALE_SECONDS", 1.0)
        cf._ws_set("BTC", 100.0)  # stamped at 1000.0
        clock.t += 1.0  # age == threshold exactly
        assert cf.spot_price("BTC") == 100.0  # strict '>' keeps equality fresh
        price, age = cf.spot_with_age("BTC")
        assert price == 100.0
        assert age == pytest.approx(1.0)

    def test_spot_price_stale_just_over_threshold(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(cf, "time", clock)
        monkeypatch.setattr(cf, "_WS_STALE_SECONDS", 1.0)
        cf._ws_set("BTC", 100.0)
        clock.t += 1.0 + 1e-6  # age just over threshold
        assert cf.spot_price("BTC") is None

    def test_ws_cleanup_keeps_entry_exactly_at_2x(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(cf, "time", clock)
        monkeypatch.setattr(cf, "_WS_STALE_SECONDS", 10.0)
        cf._ws_set("OLD", 1.0)  # ts 1000.0
        clock.t = 1020.0  # age exactly 20.0 == 2 * threshold
        with cf._ws_lock:
            cf._ws_prices["OLD"] = (1.0, 1000.0)
        cf._ws_set("NEW", 2.0)  # cutoff = 1000.0; ts == cutoff is kept
        assert "OLD" in cf._ws_prices

    def test_ws_cleanup_evicts_entry_just_over_2x(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(cf, "time", clock)
        monkeypatch.setattr(cf, "_WS_STALE_SECONDS", 10.0)
        cf._ws_set("OLD", 1.0)
        clock.t = 1020.000001  # age just over 20.0
        with cf._ws_lock:
            cf._ws_prices["OLD"] = (1.0, 999.999999)  # below the cutoff
        cf._ws_set("NEW", 2.0)  # cutoff = 1000.000001
        assert "OLD" not in cf._ws_prices

    def test_spot_with_age_future_timestamp_clamps_age_to_zero(self, monkeypatch):
        clock = _Clock(1000.0)
        monkeypatch.setattr(cf, "time", clock)
        with cf._ws_lock:
            cf._ws_prices["BTC"] = (5.0, clock.t + 100.0)
        price, age = cf.spot_with_age("BTC")
        assert price == 5.0
        assert age == 0.0  # max(0.0, ...) never returns a negative age

    def test_zero_price_is_not_missing(self):
        """A 0.0 quote is a value, not an absence; the tuple is truthy."""
        cf._ws_set("BTC", 0.0)
        assert cf.spot_price("BTC") == 0.0
        price, age = cf.spot_with_age("BTC")
        assert price == 0.0
        assert age >= 0.0


# ---------------------------------------------------------------------------
# The real _coinbase_ws_async parser (the gap48 test re-implements it)
# ---------------------------------------------------------------------------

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


def _feed(monkeypatch, messages, subscribe=None):
    created = _install_fake_websockets(monkeypatch, messages)
    if subscribe is None:
        subscribe = {"type": "subscribe", "channel": "ticker",
                     "product_ids": ["BTC-USD"]}
    asyncio.run(cf._coinbase_ws_async("wss://fake", subscribe))
    return created


def test_ws_async_forwards_subscribe_and_accepts_string_price(monkeypatch):
    subscribe = {"type": "subscribe", "channel": "ticker",
                 "product_ids": ["BTC-USD"]}
    created = _feed(
        monkeypatch,
        [json.dumps({"channel": "ticker", "events": [
            {"tickers": [{"product_id": "BTC-USD", "price": "50000.00"}]}
        ]})],
        subscribe,
    )
    assert len(created) == 1
    # The subscribe payload is sent verbatim, not rebuilt by the parser.
    assert json.loads(created[0].sent[0]) == subscribe
    assert cf.spot_price("BTC") == pytest.approx(50000.0)


def test_ws_async_skips_malformed_non_ticker_and_missing_price(monkeypatch):
    _feed(
        monkeypatch,
        [
            "not json",
            json.dumps([1, 2]),          # non-dict payload -> AttributeError, skipped
            json.dumps("null"),          # None payload -> skipped
            json.dumps({"channel": "ticker"}),  # no events key -> no-op
            json.dumps({"channel": "subscriptions", "events": []}),
            json.dumps({"channel": "ticker", "events": [
                {"tickers": [
                    {"product_id": "BTC-USD", "price": "100.0"},
                    {"product_id": "ETH-USD"},  # missing price -> skipped
                ]}
            ]}),
            json.dumps({"channel": "ticker", "events": [
                {"tickers": [{"product_id": "SOL-USD", "price": "200.0"}]}
            ]}),
        ],
    )
    # A malformed payload must not kill the stream: later ticks still apply.
    assert cf.spot_price("BTC") == pytest.approx(100.0)
    assert cf.spot_price("ETH") is None
    assert cf.spot_price("SOL") == pytest.approx(200.0)


def test_ws_async_non_finite_price_is_served(monkeypatch):
    """G2: float("NaN"/"Infinity") succeed, so the parser caches and serves
    non-finite prices with no finiteness check."""

    def feed_price(price):
        cf._ws_prices.clear()
        _feed(
            monkeypatch,
            [json.dumps({"channel": "ticker", "events": [
                {"tickers": [{"product_id": "BTC-USD", "price": price}]}
            ]})],
        )
        return cf.spot_price("BTC")

    nan_price = feed_price("NaN")
    assert nan_price is not None
    assert math.isnan(nan_price)
    inf_price = feed_price("Infinity")
    assert inf_price is not None
    assert math.isinf(inf_price)


# ---------------------------------------------------------------------------
# Gap G1: hyphenated USDT is not recognized
# ---------------------------------------------------------------------------

def test_base_asset_hyphenated_usdt_not_recognized():
    """G1: the loop tries "USDT" before "-USD", so "BTC-USDT" strips to
    "BTC-" and fails validation; bare "BTCUSDT" works. Docstring claims both
    USD/USDT/-USD stripping."""
    assert cf._base_asset("BTCUSDT") == "BTC"
    assert cf._base_asset("BTC-USDT") is None


# ---------------------------------------------------------------------------
# Gap G3 / start_ws_streams argument handling
# ---------------------------------------------------------------------------

def _patch_thread(monkeypatch):
    threads = []

    class _FakeThread:
        def __init__(self, target=None, args=(), **kwargs):
            self.target = target
            self.args = args
            self.kwargs = kwargs
            threads.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(cf.threading, "Thread", _FakeThread)
    return threads


def test_start_ws_streams_default_and_empty_list_fallbacks(monkeypatch):
    """Default (None) starts all known bases. G3: an explicit empty list also
    starts all of them because `symbols or list(_KNOWN_BASES)` treats [] as
    the default, so [] cannot request zero streams."""
    threads = _patch_thread(monkeypatch)
    monkeypatch.setattr(cf, "_ws_started", False)
    cf.start_ws_streams(None)
    assert len(threads) == 1
    assert set(threads[0].args[0]) == cf._KNOWN_BASES
    assert threads[0].kwargs["daemon"] is True
    assert threads[0].kwargs["name"] == "ws-coinbase"

    monkeypatch.setattr(cf, "_ws_started", False)
    cf.start_ws_streams([])
    assert len(threads) == 2
    assert set(threads[1].args[0]) == cf._KNOWN_BASES  # G3: [] -> full universe


def test_start_ws_streams_forwards_explicit_symbols(monkeypatch):
    threads = _patch_thread(monkeypatch)
    monkeypatch.setattr(cf, "_ws_started", False)
    cf.start_ws_streams(["BTC", "ETH"])
    assert list(threads[0].args[0]) == ["BTC", "ETH"]


# ---------------------------------------------------------------------------
# WS loop retry/backoff schedule
# ---------------------------------------------------------------------------

def _run_loop_with_fake_async(monkeypatch, fake_async, max_retries, t=1000.0):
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


def test_ws_loop_backoff_doubles_and_caps_sleep_at_60s(monkeypatch):
    """Deterministic schedule: with time.time() % 1 == 0.5 the jitter factor
    is 1.0, so sleeps double 2, 4, 8, 16, 32 and then hit the 60s sleep cap
    for the last two attempts. Exhaustion returns after max_retries attempts
    with no sleep after the final failure."""
    calls = {"n": 0}

    async def always_fail(*args, **kwargs):
        calls["n"] += 1
        raise ConnectionError("down")

    clock = _run_loop_with_fake_async(monkeypatch, always_fail, 8, t=1000.5)
    assert calls["n"] == 8
    assert clock.sleeps == pytest.approx([2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0])


def test_ws_loop_resets_backoff_after_successful_reconnect(monkeypatch):
    """Fail twice, succeed (resets backoff to 2.0), then fail three times to
    exhaust max_retries=3. Without the reset the last sleeps would be 6.4/12.8;
    the reset shows as 1.6/3.2 after the successful reconnect."""
    state = {"n": 0}

    async def fail_twice_then_ok(*args, **kwargs):
        state["n"] += 1
        if state["n"] <= 2:
            raise ConnectionError("down")
        return None

    clock = _run_loop_with_fake_async(monkeypatch, fail_twice_then_ok, 3)
    assert state["n"] == 6  # 2 fail + 1 success + 3 fail
    assert clock.sleeps == pytest.approx([1.6, 3.2, 1.6, 3.2])