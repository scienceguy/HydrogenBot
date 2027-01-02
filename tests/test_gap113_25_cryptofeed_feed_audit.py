#!/usr/bin/env python3
"""GAP113-25: DRY deep edge audit of cryptofeed_feed.py start/stop lifecycle.

Existing coverage that this file deliberately does NOT duplicate:
* tests/test_cryptofeed_feed.py - basic callbacks, test-mode start/stop
  idempotent, broken venue list (no-raise), import guard, public functions
  when unavailable.
* tests/test_gap107_08_gap107_cryptofeed_feed_audit.py - callback edges
  (None bid/ask, empty symbol/venue, negative/non-finite prices, tick_bus
  ImportError swallowed, ingest raising propagates), set_test_mode round-trip,
  env parsing, stop with _feed_thread None, _run_test_stub exit.
* tests/test_gap47_03_gap47_cryptofeed_feed_adapter.py - test-mode state
  machine and adapter callbacks.

This file pins only the open edges:
* start_cryptofeed non-test-mode matrix with mocked FeedHandler/exchanges:
  all-unknown venues (clean state, no thread, no add_feed), one venue failing
  exchange construction (remaining venue still starts), all failing (clean
  state, handler None), add_feed raising for one venue (remaining starts),
  FeedHandler constructor raising (propagates, stays not running, retry
  succeeds), duplicate venues (no dedupe: 2 add_feed calls), empty
  CRYPTOFEED_SYMBOLS (feeds still start with symbols=[]).
* _run_feed_handler: the thread wrapper clears _running in the finally block
  on ANY exit - a clean run() return or a run() exception - but keeps the
  handler reference, so there is no state where the function returned and the
  feed is still marked running.
* is_running on a dead thread returns False but leaves _running True, so a
  restart no-ops (GAP113-25-01 xfail tripwire, not asserted correct);
  stop_cryptofeed() recovers and clears handler/thread.
* counters: start resets both to 0 even when non-zero (test mode and real
  mode); a second start while running does not reset them; stop retains the
  last session's counters; get_status reports current module venue/symbol
  constants and the last counters.
* callback edges not covered by GAP107-08: receipt_timestamp 0/None/0.0 is
  falsy -> venue_timestamp None but the tick still ingests; a numeric bid
  0.0 is dropped as falsy while the string "0.0" is ingested with a 50.0
  mid; _on_trade passes negative size and uppercase side through unvalidated
  (side is lowercased, size is not checked); both callbacks no-op when the
  module import guard says cryptofeed is unavailable.

Pinned defects are xfail(strict=False) tripwires, never asserted correct.
All fixtures are pure/mocked: no sockets, no keys, no live services.
"""

import asyncio
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import cryptofeed_feed as cff  # noqa: E402


# =====================================================================
# Fixtures / helpers
# =====================================================================

@pytest.fixture(autouse=True)
def _reset_feed_state():
    """Leave the module in a clean, stopped state around every test."""
    cff.stop_cryptofeed()
    cff.set_test_mode(False)
    cff._feed_handler = None
    cff._feed_thread = None
    cff._ticks_ingested = 0
    cff._trades_ingested = 0
    yield
    cff.stop_cryptofeed()
    cff.set_test_mode(False)
    cff._feed_handler = None
    cff._feed_thread = None
    cff._ticks_ingested = 0
    cff._trades_ingested = 0


@pytest.fixture
def harness(monkeypatch):
    """Non-test-mode start with a blocking (never exiting) feed thread.

    FeedHandler, both exchanges and the venue/symbol lists are mocked, so no
    socket is opened. The thread blocks on ``release``; teardown stops and
    releases it.
    """
    cff.stop_cryptofeed()
    cff.set_test_mode(False)
    cff._ticks_ingested = 0
    cff._trades_ingested = 0

    release = threading.Event()
    handler = MagicMock()

    def blocking_run():
        release.wait(10)

    monkeypatch.setattr(cff, "_run_feed_handler", blocking_run)
    monkeypatch.setattr(cff, "FeedHandler", MagicMock(return_value=handler))
    monkeypatch.setattr(cff, "Coinbase", MagicMock())
    monkeypatch.setattr(cff, "Binance", MagicMock())
    monkeypatch.setattr(cff, "CRYPTOFEED_VENUES", ["COINBASE", "BINANCE"])
    monkeypatch.setattr(cff, "CRYPTOFEED_SYMBOLS", ["BTC-USD"])
    yield handler, release
    cff.stop_cryptofeed()
    release.set()


def _ticker(bid=100.0, ask=102.0, symbol="BTC-USD", exchange="COINBASE"):
    return type("T", (), {"symbol": symbol, "exchange": exchange,
                          "bid": bid, "ask": ask})()


def _trade(price=100.0, amount=1.0, side="buy", symbol="BTC-USD",
           exchange="COINBASE"):
    return type("T", (), {"symbol": symbol, "exchange": exchange,
                          "price": price, "amount": amount,
                          "side": side})()


# =====================================================================
# start_cryptofeed non-test-mode matrix (gap)
# =====================================================================

class TestStartMatrix:
    def test_all_unknown_venues_leaves_clean_state(self, monkeypatch):
        """Unknown venues only -> no thread, handler None, no add_feed call."""
        cff.stop_cryptofeed()
        cff.set_test_mode(False)
        handler = MagicMock()
        monkeypatch.setattr(cff, "FeedHandler", MagicMock(return_value=handler))
        monkeypatch.setattr(cff, "CRYPTOFEED_VENUES", ["NOTAVENUE"])

        cff.start_cryptofeed()

        assert cff.is_running() is False
        assert cff._feed_handler is None
        assert cff._feed_thread is None
        handler.add_feed.assert_not_called()

    def test_one_venue_exchange_failure_starts_remaining(self, monkeypatch, harness):
        """One exchange constructor raising skips that venue and starts the rest."""
        handler, _release = harness

        def boom(**kwargs):
            raise RuntimeError("exchange boom")

        monkeypatch.setattr(cff, "Coinbase", boom)

        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert cff._feed_handler is handler
        assert handler.add_feed.call_count == 1

    def test_all_venues_failing_leaves_clean_state(self, monkeypatch, harness):
        """Every venue failing -> handler None, not running, no thread."""
        handler, _release = harness

        def boom(**kwargs):
            raise RuntimeError("exchange boom")

        monkeypatch.setattr(cff, "Coinbase", boom)
        monkeypatch.setattr(cff, "Binance", boom)

        cff.start_cryptofeed()

        assert cff.is_running() is False
        assert cff._feed_handler is None
        assert cff._feed_thread is None
        handler.add_feed.assert_not_called()

    def test_add_feed_failure_skips_venue_and_starts_remaining(self, harness):
        """add_feed raising for one venue skips it and starts the rest."""
        handler, _release = harness
        handler.add_feed.side_effect = [RuntimeError("add boom"), None]

        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert handler.add_feed.call_count == 2

    def test_feed_handler_ctor_raise_propagates_and_retry_succeeds(
        self, monkeypatch, harness
    ):
        """FeedHandler() raising propagates and leaves the state not running;
        a retry with a working constructor starts normally (fail-loud, retry-
        safe)."""
        handler, _release = harness
        monkeypatch.setattr(
            cff, "FeedHandler", MagicMock(side_effect=RuntimeError("cfg boom"))
        )

        with pytest.raises(RuntimeError):
            cff.start_cryptofeed()

        assert cff._running is False
        assert cff._feed_handler is None

        monkeypatch.setattr(cff, "FeedHandler", MagicMock(return_value=handler))
        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert cff._feed_handler is handler

    def test_duplicate_venues_are_not_deduped(self, harness, monkeypatch):
        """CRYPTOFEED_VENUES duplicates are not deduped: one feed per entry."""
        handler, _release = harness
        monkeypatch.setattr(cff, "CRYPTOFEED_VENUES", ["COINBASE", "COINBASE"])

        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert handler.add_feed.call_count == 2

    def test_empty_symbols_still_add_feeds(self, harness, monkeypatch):
        """Empty CRYPTOFEED_SYMBOLS does not block startup; feeds are added
        with symbols=[] (current behavior, no validation)."""
        handler, _release = harness
        monkeypatch.setattr(cff, "CRYPTOFEED_SYMBOLS", [])

        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert handler.add_feed.call_count == 2


# =====================================================================
# counters / idempotence / stop semantics (gap)
# =====================================================================

class TestCountersAndStop:
    def test_start_resets_counters_when_nonzero(self, harness):
        """A successful start resets both session counters to 0."""
        _handler, _release = harness
        cff._ticks_ingested = 7
        cff._trades_ingested = 3

        cff.start_cryptofeed()

        assert cff.get_status()["ticks_ingested"] == 0
        assert cff.get_status()["trades_ingested"] == 0

    def test_second_start_while_running_is_noop_and_keeps_counters(self, harness):
        """The idempotence early return leaves counters and feeds untouched."""
        handler, _release = harness
        cff.start_cryptofeed()
        cff._ticks_ingested = 11
        cff._trades_ingested = 12

        cff.start_cryptofeed()

        assert cff.is_running() is True
        assert cff.get_status()["ticks_ingested"] == 11
        assert cff.get_status()["trades_ingested"] == 12
        assert handler.add_feed.call_count == 2  # no extra feeds from no-op

    def test_stop_retains_counters_and_clears_handler_thread(self, harness):
        """stop() clears handler/thread but keeps the last session counters."""
        _handler, _release = harness
        cff.start_cryptofeed()
        cff._ticks_ingested = 4
        cff._trades_ingested = 2

        cff.stop_cryptofeed()

        status = cff.get_status()
        assert status["running"] is False
        assert status["ticks_ingested"] == 4
        assert status["trades_ingested"] == 2
        assert cff._feed_handler is None
        assert cff._feed_thread is None

    def test_test_mode_start_resets_counters(self):
        """Test-mode start also resets counters (same code path contract)."""
        cff.stop_cryptofeed()
        cff.set_test_mode(True)
        try:
            cff._ticks_ingested = 5
            cff._trades_ingested = 6

            cff.start_cryptofeed()

            assert cff.get_status()["ticks_ingested"] == 0
            assert cff.get_status()["trades_ingested"] == 0
            assert cff.is_running() is True
        finally:
            cff.stop_cryptofeed()
            cff.set_test_mode(False)

    def test_test_mode_stop_clears_handler_thread_and_retains_counters(self):
        """Test-mode stop clears handler/thread and retains counters."""
        cff.stop_cryptofeed()
        cff.set_test_mode(True)
        try:
            cff.start_cryptofeed()
            assert cff._feed_handler is not None
            assert cff._feed_thread is not None
            cff._ticks_ingested = 2

            cff.stop_cryptofeed()

            assert cff._feed_handler is None
            assert cff._feed_thread is None
            assert cff.get_status()["running"] is False
            assert cff.get_status()["ticks_ingested"] == 2
        finally:
            cff.stop_cryptofeed()
            cff.set_test_mode(False)


# =====================================================================
# _run_feed_handler exception path (gap)
# =====================================================================

class TestRunFeedHandler:
    def test_run_feed_handler_exception_clears_running_keeps_handler(self):
        """run() raising sets _running False in the finally but keeps the
        handler reference (only the flag is cleared)."""
        cff.stop_cryptofeed()
        handler = MagicMock()
        handler.run.side_effect = RuntimeError("run boom")
        cff._feed_handler = handler
        cff._running = True
        try:
            cff._run_feed_handler()
            assert cff._running is False
            assert cff._feed_handler is handler
        finally:
            cff._feed_handler = None
            cff._running = False

    def test_run_feed_handler_clean_return_clears_running_keeps_handler(self):
        """A clean run() return also goes through the finally: _running is
        cleared on any thread exit (the flag mirrors thread exit, not just
        failure), and the handler reference is kept."""
        cff.stop_cryptofeed()
        handler = MagicMock()
        cff._feed_handler = handler
        cff._running = True
        try:
            cff._run_feed_handler()
            assert handler.run.call_count == 1
            assert cff._running is False
            assert cff._feed_handler is handler
        finally:
            cff._feed_handler = None
            cff._running = False


# =====================================================================
# dead thread / is_running recovery (gap)
# =====================================================================

class TestDeadThread:
    def test_is_running_false_for_dead_thread_and_stop_recovers(self):
        """is_running/get_status report False for a dead thread, and
        stop_cryptofeed() recovers the stale _running/handler/thread state."""
        cff.stop_cryptofeed()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        cff._running = True
        cff._feed_thread = dead
        cff._feed_handler = MagicMock()
        try:
            assert cff.is_running() is False
            assert cff.get_status()["running"] is False

            cff.stop_cryptofeed()

            assert cff._running is False
            assert cff._feed_thread is None
            assert cff._feed_handler is None
        finally:
            cff._running = False
            cff._feed_thread = None
            cff._feed_handler = None

    @pytest.mark.xfail(
        strict=False,
        reason="GAP113-25-01: a dead feed thread leaves _running True, so "
               "start_cryptofeed() no-ops and the feed stays unrecoverable "
               "without stop_cryptofeed(); desired: start detects the dead "
               "thread and restarts.",
    )
    def test_restart_after_dead_thread_should_recover(self):
        """Tripwire: restart after a dead thread should recover (currently
        a no-op)."""
        cff.stop_cryptofeed()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        cff._running = True
        cff._feed_thread = dead
        cff._feed_handler = MagicMock()
        try:
            cff.start_cryptofeed()
            assert cff.is_running() is True
        finally:
            cff._running = False
            cff._feed_thread = None
            cff._feed_handler = None


# =====================================================================
# get_status contents (gap)
# =====================================================================

class TestGetStatus:
    def test_get_status_reports_current_constants_and_counters(self, monkeypatch):
        """get_status reflects the current module venue/symbol constants and
        the last counters (not start-time snapshots)."""
        cff.stop_cryptofeed()
        cff._ticks_ingested = 1
        cff._trades_ingested = 2
        monkeypatch.setattr(cff, "CRYPTOFEED_VENUES", ["COINBASE"])
        monkeypatch.setattr(cff, "CRYPTOFEED_SYMBOLS", ["ETH-USD"])

        status = cff.get_status()

        assert status["venues"] == ["COINBASE"]
        assert status["symbols"] == ["ETH-USD"]
        assert status["running"] is False
        assert status["ticks_ingested"] == 1
        assert status["trades_ingested"] == 2


# =====================================================================
# callback edges not covered by GAP107-08 (gap)
# =====================================================================

class TestCallbackEdges:
    @pytest.mark.parametrize("ts", [0, None, 0.0])
    def test_ticker_receipt_timestamp_zero_is_falsy_but_ingests(self, ts):
        """A falsy receipt timestamp becomes venue_timestamp None but the tick
        is still ingested (the timestamp is optional, not a gate)."""
        bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=bus):
            asyncio.run(cff._on_ticker(_ticker(bid=100.0, ask=102.0), ts))
        bus.ingest_tick.assert_called_once()
        assert bus.ingest_tick.call_args.kwargs["venue_timestamp"] is None

    def test_ticker_numeric_zero_bid_dropped_but_string_zero_ingests(self):
        """Numeric bid 0.0 is falsy -> treated as missing (no ingest), while
        the string "0.0" is truthy and converts to 0.0, so the mid uses it.
        Characterizes the falsy-vs-string asymmetry; not asserted as a defect."""
        bus_zero = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=bus_zero):
            asyncio.run(cff._on_ticker(_ticker(bid=0.0, ask=100.0), 1.0))
        bus_zero.ingest_tick.assert_not_called()

        bus_str = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=bus_str):
            asyncio.run(cff._on_ticker(_ticker(bid="0.0", ask=100.0), 1.0))
        bus_str.ingest_tick.assert_called_once()
        kwargs = bus_str.ingest_tick.call_args.kwargs
        assert kwargs["bid"] == 0.0
        assert kwargs["price"] == 50.0

    def test_trade_negative_size_and_uppercase_side_pass_through(self):
        """_on_trade lowercases side but does not validate size: a negative
        size and an uppercase side both pass through unchanged after the
        lower() (current behavior, no size gate)."""
        bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=bus):
            asyncio.run(cff._on_trade(_trade(price=100.0, amount=-1.0, side="BUY"), 1.0))
        bus.ingest_trade.assert_called_once()
        kwargs = bus.ingest_trade.call_args.kwargs
        assert kwargs["size"] == -1.0
        assert kwargs["side"] == "buy"

    def test_callbacks_noop_when_cryptofeed_unavailable(self, monkeypatch):
        """With the import guard false, callbacks return without touching
        tick_bus or the counters (baseline covers start(), not callbacks)."""
        monkeypatch.setattr(cff, "_cryptofeed_available", False)
        cff._ticks_ingested = 0
        cff._trades_ingested = 0

        def must_not_call(*args, **kwargs):
            raise AssertionError("tick_bus must not be reached when cryptofeed is unavailable")

        with patch("tick_bus.get_tick_bus", side_effect=must_not_call):
            asyncio.run(cff._on_ticker(_ticker(), 1.0))
            asyncio.run(cff._on_trade(_trade(), 1.0))

        assert cff._ticks_ingested == 0
        assert cff._trades_ingested == 0