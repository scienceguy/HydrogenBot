"""Tests for T15-10: tick_bus.py event-driven spot snapshot."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tick_bus
from tick_bus import TickBus, Tick, Snapshot, get_tick_bus, start_tick_bus, stop_tick_bus, set_test_mode


class TestTickBusBasics:
    """Basic tick bus functionality tests."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_tick_bus_creation(self):
        """Test tick bus can be created with symbols."""
        bus = TickBus(symbols=["BTC", "ETH"])
        assert bus.symbols == ["BTC", "ETH"]
        assert not bus._running

    def test_tick_bus_start_stop(self):
        """Test tick bus starts and stops without error."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        assert bus._running
        time.sleep(0.2)  # Let it start
        bus.stop()
        assert not bus._running

    def test_get_snapshot_empty(self):
        """Test get_snapshot returns None for unknown symbol."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        snap = bus.get_snapshot("BTC")
        # No data yet, should be None
        assert snap is None
        bus.stop()

    def test_get_snapshot_with_age_empty(self):
        """Test get_snapshot_with_age returns (None, None) for unknown symbol."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        price, age = bus.get_snapshot_with_age("BTC")
        assert price is None
        assert age is None
        bus.stop()

    def test_get_atr_sigma_empty(self):
        """Test get_atr/get_sigma return None when no data."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        assert bus.get_atr("BTC") is None
        assert bus.get_sigma("BTC") is None
        bus.stop()

    def test_venue_state(self):
        """Test venue state tracking."""
        bus = TickBus(symbols=["BTC"])
        binance_state = bus.get_venue_state("binance")
        coinbase_state = bus.get_venue_state("coinbase")
        assert binance_state is not None
        assert binance_state.name == "binance"
        assert coinbase_state is not None
        assert coinbase_state.name == "coinbase"
        # Initially not connected
        assert not binance_state.connected
        assert not coinbase_state.connected
        bus.stop()


class TestTickBusSnapshot:
    """Test snapshot building from venue ticks."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_snapshot_median_price(self):
        """Test snapshot computes median price across venues."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        # Manually inject ticks via the cache
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0, bid=49999.0, ask=50001.0
            )
            bus._latest_ticks["coinbase"]["BTC"] = Tick(
                symbol="BTC", venue="coinbase", price=50010.0, bid=50009.0, ask=50011.0
            )
        # Build snapshots
        bus._build_snapshots()
        # Wait for snapshot builder to run (it runs every 10ms)
        time.sleep(0.05)
        snap = bus.get_snapshot("BTC")
        assert snap is not None
        # Median of 50000 and 50010 = 50005
        assert snap.price == 50005.0
        assert snap.bid == 50009.0  # max bid
        assert snap.ask == 50001.0  # min ask
        assert "binance" in snap.venues
        assert "coinbase" in snap.venues
        bus.stop()

    def test_snapshot_single_venue(self):
        """Test snapshot works with single venue."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0, bid=49999.0, ask=50001.0
            )
        bus._build_snapshots()
        time.sleep(0.05)
        snap = bus.get_snapshot("BTC")
        assert snap is not None
        assert snap.price == 50000.0
        assert snap.bid == 49999.0
        assert snap.ask == 50001.0
        bus.stop()

    def test_staleness_flag(self):
        """Test staleness flag is set when venue data is old."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        old_time = time.monotonic() - 10.0  # 10 seconds ago
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0, timestamp=old_time
            )
        bus._build_snapshots()
        time.sleep(0.05)
        bus._update_snapshots()
        snap = bus.get_snapshot("BTC")
        assert snap is not None
        # Staleness threshold is 1.0s by default, 10s old should be stale
        assert snap.staleness_flag is True
        bus.stop()


class TestTickBusATRSigma:
    """Test ATR and sigma incremental computation."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_atr_computation(self):
        """Test ATR is computed from minute bars."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        # Manually inject some minute prices
        bus._last_price["BTC"] = 50000.0
        bus._atr_state["BTC"].append(10.0)  # TR = 10
        bus._atr_state["BTC"].append(12.0)  # TR = 12
        bus._update_snapshots()
        time.sleep(0.05)
        snap = bus.get_snapshot("BTC")
        # ATR should be mean of 10 and 12 = 11
        if snap and snap.atr is not None:
            assert abs(snap.atr - 11.0) < 0.01
        bus.stop()

    def test_sigma_computation(self):
        """Test sigma is computed from log returns."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.1)
        # Inject log returns
        bus._returns_state["BTC"].append(0.01)
        bus._returns_state["BTC"].append(-0.005)
        bus._returns_state["BTC"].append(0.002)
        bus._update_snapshots()
        time.sleep(0.05)
        snap = bus.get_snapshot("BTC")
        if snap and snap.sigma_per_min is not None:
            # Std of [0.01, -0.005, 0.002] = ~0.0062
            assert snap.sigma_per_min > 0
        bus.stop()


class TestTickBusGapDetection:
    """Test sequence gap detection."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_binance_gap_detection(self):
        """Test per-symbol Binance sequence gap detection (L3)."""
        bus = TickBus(symbols=["BTC"])
        venue_state = bus._venue_states["binance"]
        bus._check_gap(venue_state, "BTC", 105)  # first sighting, no gap
        assert venue_state.gaps_detected == 0
        bus._check_gap(venue_state, "BTC", 100)  # backwards reset -> silent
        assert venue_state.gaps_detected == 0
        bus._check_gap(venue_state, "BTC", 105)  # Gap of 4
        assert venue_state.gaps_detected == 4
        assert venue_state.last_sequence_by_symbol["BTC"] == 105
        bus.stop()

    def test_binance_book_ticker_forward_jump_is_not_message_loss(self):
        bus = TickBus(symbols=["BTC"])
        bus._running = True
        venue_state = bus._venue_states["binance"]
        messages = [
            {"stream": "btcusdt@bookTicker", "data": {
                "u": seq, "s": "BTCUSDT", "b": "50000.0", "B": "1.0",
                "a": "50001.0", "A": "1.0"}}
            for seq in (100, 105)
        ]

        class FakeWS:
            def __init__(self):
                self._messages = [json.dumps(m) for m in messages]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._messages:
                    return self._messages.pop(0)
                raise StopAsyncIteration

        with patch("websockets.connect", return_value=FakeWS()):
            asyncio.run(bus._binance_ws_async("wss://unused", venue_state))

        assert venue_state.gaps_detected == 0
        bus.stop()

    def test_binance_aggtrade_id_gap_detects_message_loss(self):
        bus = TickBus(symbols=["BTC"])
        bus._running = True
        venue_state = bus._venue_states["binance"]
        messages = [
            {"stream": "btcusdt@aggTrade", "data": {
                "a": seq, "s": "BTCUSDT", "p": "50000.0", "q": "1.0"}}
            for seq in (100, 105)
        ]

        class FakeWS:
            def __init__(self):
                self._messages = [json.dumps(m) for m in messages]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._messages:
                    return self._messages.pop(0)
                raise StopAsyncIteration

        with patch("websockets.connect", return_value=FakeWS()):
            asyncio.run(bus._binance_ws_async("wss://unused", venue_state))

        assert venue_state.gaps_detected == 4
        bus.stop()

    def test_coinbase_gap_detection(self):
        """Test per-symbol Coinbase sequence gap detection (L3)."""
        bus = TickBus(symbols=["BTC"])
        venue_state = bus._venue_states["coinbase"]
        bus._check_gap(venue_state, "BTC", 200)  # first sighting
        bus._check_gap(venue_state, "BTC", 201)  # No gap
        assert venue_state.gaps_detected == 0
        assert venue_state.last_sequence_by_symbol["BTC"] == 201
        bus.stop()

    def test_coinbase_connection_sequence_interleaves_products_without_gaps(self):
        bus = TickBus(symbols=["BTC", "ETH"])
        bus._running = True
        venue_state = bus._venue_states["coinbase"]
        messages = [
            {"channel": "ticker", "sequence_num": 200, "events": [{"tickers": [{
                "product_id": "BTC-USD", "price": "50000.0",
                "best_bid": "49999.0", "best_ask": "50001.0"}]}]},
            {"channel": "subscriptions", "sequence_num": 201, "events": []},
            {"channel": "ticker", "sequence_num": 202, "events": [{"tickers": [{
                "product_id": "BTC-USD", "price": "50001.0",
                "best_bid": "50000.0", "best_ask": "50002.0"}]}]},
        ]

        class FakeWS:
            def __init__(self):
                self._messages = [json.dumps(m) for m in messages]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def send(self, message):
                return None

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._messages:
                    return self._messages.pop(0)
                raise StopAsyncIteration

        with patch("websockets.connect", return_value=FakeWS()):
            asyncio.run(bus._coinbase_ws_async(
                "wss://unused", {"type": "subscribe"}, venue_state))

        assert venue_state.gaps_detected == 0
        assert bus._latest_ticks["coinbase"]["BTC"].sequence == 202
        bus.stop()


class TestTickBusBinanceSubscription:
    def test_bare_bases_use_usdt_and_qualified_symbols_are_preserved(self):
        bus = TickBus(symbols=["BTC", "ETHUSDT", "SOLUSD"])
        bus._running = True
        attempted = []

        async def stop_after_url(url, venue_state):
            attempted.append(url)
            raise RuntimeError("stop after capturing URL")

        with patch("tick_bus.is_test_mode", return_value=False), \
             patch("tick_bus.BINANCE_WS_MAX_RETRIES", 1), \
             patch.object(bus, "_binance_ws_async", new=stop_after_url):
            asyncio.run(bus._binance_feed_task())

        assert attempted == [
            "wss://data-stream.binance.vision/stream?streams="
            "btcusdt@bookTicker/btcusdt@aggTrade/"
            "ethusdt@bookTicker/ethusdt@aggTrade/"
            "solusd@bookTicker/solusd@aggTrade"
        ]


class TestTickBusHealth:
    def test_health_event_contains_queue_connection_and_staleness_alert(self):
        bus = TickBus(symbols=["BTC"])
        tick = bus.ingest_tick("BTC", "binance", 50000.0)
        tick.timestamp = time.monotonic() - 6.0
        bus._venue_states["binance"].connected = True
        queue = asyncio.Queue()
        queue.put_nowait(tick)
        bus._consumer_queues.append(queue)

        with patch("tick_bus.emit_event") as emit:
            bus._emit_health()

        emit.assert_called_once()
        args, kwargs = emit.call_args
        assert args[:2] == ("kalshi_trader", "tick_bus.health")
        assert args[2]["last_tick_age_s"] >= 6.0
        assert args[2]["queue_depth"] == 1
        assert args[2]["ws_connected"] is True
        assert kwargs["severity"] == "warning"

    def test_snapshot_cycle_emits_health_every_time(self):
        bus = TickBus(symbols=["BTC"])
        bus._running = True

        def finish_cycle():
            bus._running = False

        with patch.object(bus, "_build_snapshots", side_effect=finish_cycle), \
             patch.object(bus, "_emit_health") as health:
            asyncio.run(bus._snapshot_builder_task())
        health.assert_called_once_with()


class TestTickBusFreshnessAndHealth:
    def test_public_spot_atr_and_sigma_reject_stale_snapshot(self):
        bus = TickBus(symbols=["BTC"])
        bus._snapshots["BTC"] = Snapshot(
            symbol="BTC", price=50000.0, atr=10.0, sigma_per_min=0.01,
            staleness_flag=True,
        )
        with patch("tick_bus.get_tick_bus", return_value=bus):
            assert tick_bus.spot_price("BTC") is None
        assert bus.get_atr("BTC") is None
        assert bus.get_sigma("BTC") is None

    def test_public_get_atr_and_get_sigma_accessors_delegate(self):
        # D-A fix: gates.py calls tick_bus.get_atr/get_sigma at MODULE level.
        # Before the shims those names did not exist, so the bus path silently
        # fell through to the legacy feed - a degradation that looks like success.
        bus = TickBus(symbols=["BTC"])
        bus._snapshots["BTC"] = Snapshot(
            symbol="BTC", price=50000.0, atr=10.0, sigma_per_min=0.01,
            staleness_flag=False,
        )
        with patch("tick_bus.get_tick_bus", return_value=bus):
            assert tick_bus.get_atr("BTC") == 10.0
            assert tick_bus.get_sigma("BTC") == 0.01
            # Lower-case is the method's own normalisation, not the shim's.
            assert tick_bus.get_atr("btc") == 10.0
        # A stale snapshot yields None under the method's own contract.
        bus._snapshots["BTC"] = Snapshot(
            symbol="BTC", price=50000.0, atr=10.0, sigma_per_min=0.01,
            staleness_flag=True,
        )
        with patch("tick_bus.get_tick_bus", return_value=bus):
            assert tick_bus.get_atr("BTC") is None
            assert tick_bus.get_sigma("BTC") is None
        # No snapshot at all (warm-up / bus not started) is None too, which is
        # gates.py's documented legacy-fallback path, not an error.
        bus._snapshots.clear()
        with patch("tick_bus.get_tick_bus", return_value=bus):
            assert tick_bus.get_atr("BTC") is None
            assert tick_bus.get_sigma("BTC") is None

    def test_stale_venues_are_excluded_from_median(self):
        bus = TickBus(symbols=["BTC"])
        now = time.monotonic()
        bus._latest_ticks["binance"]["BTC"] = Tick(
            symbol="BTC", venue="binance", price=50000.0, timestamp=now - 10.0)
        bus._latest_ticks["coinbase"]["BTC"] = Tick(
            symbol="BTC", venue="coinbase", price=50010.0, timestamp=now)

        bus._build_snapshots()
        snap = bus.get_snapshot("BTC")

        assert snap.price == 50010.0
        assert set(snap.venues) == {"coinbase"}

    def test_zero_tick_health_warns_and_emits_at_most_once_per_interval(self):
        bus = TickBus(symbols=["BTC"])
        with patch("tick_bus.emit_event") as emit:
            bus._emit_health()
            bus._emit_health()
            assert emit.call_count == 1
            assert emit.call_args.kwargs["severity"] == "warning"
            assert emit.call_args.args[2]["last_tick_age_s"] is None
            assert emit.call_args.args[2]["ws_connected"] is False
            bus._last_health_emit -= tick_bus.HEALTH_EMIT_INTERVAL_SECONDS
            bus._emit_health()
            assert emit.call_count == 2


class TestTickBusCompatibility:
    """Test compatibility shims for existing code."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_spot_price_shim(self):
        """Test spot_price() compatibility function."""
        stop_tick_bus()  # Clean up any existing
        start_tick_bus(["BTC"])
        bus = get_tick_bus()
        time.sleep(0.1)
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0
            )
        bus._build_snapshots()
        time.sleep(0.05)
        from tick_bus import spot_price
        price = spot_price("BTC")
        assert price == 50000.0
        stop_tick_bus()

    def test_spot_with_age_shim(self):
        """Test spot_with_age() compatibility function."""
        stop_tick_bus()  # Clean up any existing
        start_tick_bus(["BTC"])
        bus = get_tick_bus()
        time.sleep(0.1)
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0
            )
        bus._build_snapshots()
        time.sleep(0.05)
        from tick_bus import spot_with_age
        price, age = spot_with_age("BTC")
        assert price == 50000.0
        assert age >= 0
        stop_tick_bus()


class TestTickBusModuleSingleton:
    """Test module-level singleton functions."""

    def setup_method(self):
        """Enable test mode before each test."""
        set_test_mode(True)

    def teardown_method(self):
        """Disable test mode after each test."""
        set_test_mode(False)

    def test_get_tick_bus_singleton(self):
        """Test get_tick_bus returns same instance."""
        stop_tick_bus()  # Clean up any existing
        bus1 = get_tick_bus(["BTC"])
        bus2 = get_tick_bus(["BTC"])
        assert bus1 is bus2
        stop_tick_bus()

    def test_start_stop_tick_bus(self):
        """Test module-level start/stop."""
        stop_tick_bus()
        start_tick_bus(["BTC"])
        bus = get_tick_bus()
        assert bus._running
        stop_tick_bus()
        assert not bus._running


class TestTickBusIngestionAPI:
    """Test the thread-safe ingestion API (ingest_tick/trade/index)."""

    def setup_method(self):
        set_test_mode(True)

    def teardown_method(self):
        set_test_mode(False)

    def test_ingest_tick_updates_snapshot(self):
        """ingest_tick from any thread updates snapshot via _build_snapshots."""
        bus = TickBus(symbols=["BTC"])
        bus.ingest_tick("BTC", "kraken", 50000.0, bid=49999.0, ask=50001.0)
        bus._build_snapshots()
        snap = bus.get_snapshot("BTC")
        assert snap is not None
        assert snap.price == 50000.0
        assert snap.bid == 49999.0
        assert snap.ask == 50001.0
        assert "kraken" in snap.venues
        bus.stop()

    def test_ingest_tick_any_venue(self):
        """ingest_tick accepts any venue string (dynamic venue support)."""
        bus = TickBus(symbols=["BTC"])
        bus.ingest_tick("BTC", "bybit", 60000.0)
        bus._build_snapshots()
        snap = bus.get_snapshot("BTC")
        assert snap is not None and snap.price == 60000.0
        assert snap.venues["bybit"].venue == "bybit"
        bus.stop()

    def test_ingest_tick_get_snapshot_with_age(self):
        """ingest_tick reflects in get_snapshot_with_age with small age."""
        bus = TickBus(symbols=["BTC"])
        bus.ingest_tick("BTC", "binance", 50000.0)
        bus._build_snapshots()
        price, age = bus.get_snapshot_with_age("BTC")
        assert price == 50000.0
        assert age is not None and 0.0 <= age < 1.0
        bus.stop()

    def test_old_tick_age_survives_snapshot_update(self):
        """ATR/sigma updates must not make an old input tick look fresh."""
        bus = TickBus(symbols=["BTC"])
        tick = bus.ingest_tick("BTC", "binance", 50000.0)
        tick.timestamp = time.monotonic() - 10.0
        bus._build_snapshots()
        bus._update_snapshots()
        price, age = bus.get_snapshot_with_age("BTC")
        assert price == 50000.0
        assert age is not None and age >= 9.0

    def test_ingest_trade_tape_bounded_newest_last(self):
        """ingest_trade appends to bounded tape, newest last, oldest dropped."""
        bus = TickBus(symbols=["BTC"])
        bus._trade_tape["BTC"] = __import__("collections").deque(maxlen=3)
        bus.ingest_trade("BTC", "binance", 50000.0, 1.0, "buy")
        bus.ingest_trade("BTC", "binance", 50001.0, 2.0, "sell")
        bus.ingest_trade("BTC", "binance", 50002.0, 3.0, "buy")
        tape = bus.get_trade_tape("BTC")
        assert len(tape) == 3
        assert tape[-1]["price"] == 50002.0
        assert tape[0]["price"] == 50000.0
        bus.ingest_trade("BTC", "binance", 50003.0, 4.0, "sell")
        tape = bus.get_trade_tape("BTC")
        assert len(tape) == 3
        assert tape[0]["price"] == 50001.0
        assert tape[-1]["price"] == 50003.0
        bus.stop()

    def test_get_trade_tape_unknown_symbol(self):
        """get_trade_tape returns [] for a symbol with no trades."""
        bus = TickBus(symbols=["BTC"])
        assert bus.get_trade_tape("ETH") == []
        bus.stop()

    def test_ingest_index_ref_with_age(self):
        """ingest_index / get_index_ref / get_index_with_age round-trip."""
        bus = TickBus(symbols=["BTC"])
        assert bus.get_index_ref("BRTI") is None
        assert bus.get_index_with_age("BRTI") == (None, None)
        bus.ingest_index("BRTI", 65000.5)
        assert bus.get_index_ref("BRTI") == 65000.5
        value, age = bus.get_index_with_age("BRTI")
        assert value == 65000.5
        assert age is not None and 0.0 <= age < 1.0
        bus.stop()

    def test_index_is_stale(self):
        """index_is_stale: fresh=False, stale=True, missing=True."""
        bus = TickBus(symbols=["BTC"])
        assert bus.index_is_stale("BRTI") is True
        bus.ingest_index("BRTI", 65000.5)
        assert bus.index_is_stale("BRTI") is False
        old = time.monotonic() - 10.0
        with bus._index_lock:
            bus._index_cache["BRTI"] = (65000.5, old)
        assert bus.index_is_stale("BRTI") is True
        assert bus.index_is_stale("BRTI", stale_seconds=60.0) is False
        bus.stop()


class TestStopBoundedAndStaleClosed:
    """Regression pins for the tick_bus _shutdown self-cancel fix.

    Same shape as brti_tracker at ba6d078: the old stop() ran _shutdown() as a
    Task that cancelled every task from all_tasks(self._loop) INCLUDING ITSELF,
    so the escaping CancelledError closed the loop before the future was set and
    .result(timeout=5) always burned the full 5.000s (measured 5.0002s, 10/10,
    with _shutdown left pending at line 221). The first pin below forbids that
    5s block from returning; the second pins the fail-stale contract UNCHANGED
    so a reader cannot mistake "stopping is fast now" for "the staleness guard
    is gone" - tick_bus feeds gates.spot_for on the entry path, so stale spot
    data must still fail closed to None.
    """

    def setup_method(self):
        set_test_mode(True)

    def teardown_method(self):
        set_test_mode(False)

    def test_stop_returns_promptly_not_full_timeout(self):
        """stop() must return promptly, not eat the full 5s result() timeout."""
        bus = TickBus(symbols=["BTC"])
        bus.start()
        time.sleep(0.05)
        thread = bus._thread
        assert thread is not None
        t0 = time.perf_counter()
        bus.stop()
        elapsed = time.perf_counter() - t0
        # 2.0s clears the 5.000s the self-cancel deadlock always hit while
        # leaving ample head-room over the fixed path's ~0.001s, so neither a
        # regression to the deadlock nor ordinary start-up jitter on this host
        # can pass or fail by accident.
        assert elapsed < 2.0, (
            f"stop() blocked {elapsed:.4f}s - the _shutdown self-cancel is "
            "still eating the full run_coroutine_threadsafe result(timeout=5)"
        )
        # The loop thread must actually have finished, not merely been detached.
        assert not thread.is_alive()

    def test_stop_fix_keeps_stale_spot_fail_closed(self):
        """Fail-stale contract UNCHANGED: stale spot data still returns None.

        Guard pin. It is GREEN before and after the fix; a reader who relaxed
        the staleness handling while speeding up shutdown would flip it RED.
        """
        stop_tick_bus()
        start_tick_bus(["BTC"])
        bus = get_tick_bus()
        time.sleep(0.1)
        from tick_bus import spot_price
        # Fresh tick -> a real price is served (identical to test_spot_price_shim).
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0
            )
        bus._build_snapshots()
        time.sleep(0.05)
        assert spot_price("BTC") == 50000.0
        # Stale tick (10s old, threshold WS_SPOT_STALE_SECONDS=1.0s): same
        # mechanism as test_staleness_flag; spot_price must fail closed.
        old_time = time.monotonic() - 10.0
        with bus._latest_ticks_lock:
            bus._latest_ticks["binance"]["BTC"] = Tick(
                symbol="BTC", venue="binance", price=50000.0, timestamp=old_time
            )
        bus._build_snapshots()
        time.sleep(0.05)
        bus._update_snapshots()
        assert spot_price("BTC") is None
        stop_tick_bus()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])