#!/usr/bin/env python3
"""Unit tests for tick_bus.py - DRY-only, pure/mocked fixtures.

Tests cover public symbols and core logic:
- Data classes: Tick, Snapshot, VenueState
- TickBus class: lifecycle, feed tasks, gap detection, tick publishing
- Snapshot builder, ATR/Sigma calculator
- Thread-safe readers: get_snapshot, get_snapshot_with_age, get_atr, get_sigma
- Module-level functions: get_tick_bus, start_tick_bus, stop_tick_bus, set_test_mode, is_test_mode
- Compatibility shims: spot_price, spot_with_age
"""

import sys
import os
import time
import math
import asyncio
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock, call, PropertyMock
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent))
import tick_bus as mod


class TestDataClasses:
    """Tests for data classes."""

    def test_tick_creation(self):
        """Test Tick dataclass creation with all fields."""
        tick = mod.Tick(
            symbol="BTC",
            venue="binance",
            price=50000.0,
            bid=49999.0,
            ask=50001.0,
            timestamp=1234567890.0,
            venue_timestamp=1234567890.1,
            sequence=12345,
        )
        
        assert tick.symbol == "BTC"
        assert tick.venue == "binance"
        assert tick.price == 50000.0
        assert tick.bid == 49999.0
        assert tick.ask == 50001.0
        assert tick.timestamp == 1234567890.0
        assert tick.venue_timestamp == 1234567890.1
        assert tick.sequence == 12345

    def test_tick_creation_minimal(self):
        """Test Tick creation with required fields only."""
        tick = mod.Tick(symbol="ETH", venue="coinbase", price=3000.0)
        
        assert tick.symbol == "ETH"
        assert tick.venue == "coinbase"
        assert tick.price == 3000.0
        assert tick.bid is None
        assert tick.ask is None
        assert tick.sequence is None

    def test_snapshot_creation(self):
        """Test Snapshot dataclass creation."""
        snap = mod.Snapshot(
            symbol="BTC",
            price=50000.0,
            bid=49999.0,
            ask=50001.0,
            venues={"binance": MagicMock()},
            timestamp=1234567890.0,
            atr=100.0,
            sigma_per_min=0.01,
            staleness_flag=False,
        )
        
        assert snap.symbol == "BTC"
        assert snap.price == 50000.0
        assert snap.bid == 49999.0
        assert snap.ask == 50001.0
        assert snap.atr == 100.0
        assert snap.sigma_per_min == 0.01
        assert snap.staleness_flag is False

    def test_snapshot_creation_minimal(self):
        """Test Snapshot creation with required fields."""
        snap = mod.Snapshot(symbol="BTC", price=50000.0)
        
        assert snap.symbol == "BTC"
        assert snap.price == 50000.0
        assert snap.bid is None
        assert snap.ask is None
        assert snap.venues == {}
        assert snap.atr is None
        assert snap.sigma_per_min is None
        assert snap.staleness_flag is False

    def test_venue_state_creation(self):
        """Test VenueState dataclass creation."""
        vs = mod.VenueState(name="binance")
        
        assert vs.name == "binance"
        assert vs.connected is False
        assert vs.last_sequence_by_symbol == {}
        assert vs.gaps_detected == 0
        assert vs.last_message_at == 0.0
        assert vs.reconnect_count == 0
        assert vs.last_gap_log_at == 0.0
        assert vs.gaps_since_log == 0


class TestTickBusInitialization:
    """Tests for TickBus initialization."""

    def test_init_default_symbols(self):
        """Test TickBus initializes with KNOWN_BASES by default."""
        bus = mod.TickBus()
        
        assert bus.symbols == list(mod.KNOWN_BASES)
        assert bus._running is False
        assert bus._thread is None
        assert bus._loop is None

    def test_init_custom_symbols(self):
        """Test TickBus initializes with custom symbols."""
        bus = mod.TickBus(["BTC", "ETH"])
        
        assert bus.symbols == ["BTC", "ETH"]

    def test_init_symbols_uppercased(self):
        """Test symbols are uppercased."""
        bus = mod.TickBus(["btc", "eth"])
        
        assert bus.symbols == ["BTC", "ETH"]

    def test_init_snapshots_empty(self):
        """Test _snapshots starts empty."""
        bus = mod.TickBus()
        
        assert bus._snapshots == {}

    def test_init_venue_states(self):
        """Test _venue_states initialized for binance and coinbase."""
        bus = mod.TickBus()
        
        assert "binance" in bus._venue_states
        assert "coinbase" in bus._venue_states
        assert isinstance(bus._venue_states["binance"], mod.VenueState)
        assert isinstance(bus._venue_states["coinbase"], mod.VenueState)

    def test_init_latest_ticks(self):
        """Test _latest_ticks initialized with None for each symbol/venue."""
        bus = mod.TickBus(["BTC", "ETH"])
        
        for venue in ("binance", "coinbase"):
            for sym in ("BTC", "ETH"):
                assert bus._latest_ticks[venue][sym] is None

    def test_init_atr_state(self):
        """Test ATR state initialized with correct window."""
        bus = mod.TickBus(["BTC"])
        
        assert "BTC" in bus._atr_state
        assert isinstance(bus._atr_state["BTC"], deque)
        assert bus._atr_state["BTC"].maxlen == mod.ATR_WINDOW

    def test_init_returns_state(self):
        """Test returns state initialized with correct window."""
        bus = mod.TickBus(["BTC"])
        
        assert "BTC" in bus._returns_state
        assert isinstance(bus._returns_state["BTC"], deque)
        assert bus._returns_state["BTC"].maxlen == mod.SIGMA_WINDOW

    def test_init_trade_tape(self):
        """Test trade tape initialized with correct size."""
        bus = mod.TickBus(["BTC"])
        
        assert "BTC" in bus._trade_tape
        assert isinstance(bus._trade_tape["BTC"], deque)
        assert bus._trade_tape["BTC"].maxlen == mod.TRADE_TAPE_SIZE

    def test_init_index_cache(self):
        """Test index cache starts empty."""
        bus = mod.TickBus()
        
        assert bus._index_cache == {}

    def test_init_consumer_queues(self):
        """Test consumer queues starts empty."""
        bus = mod.TickBus()
        
        assert bus._consumer_queues == []


class TestTickBusLifecycle:
    """Tests for TickBus start/stop lifecycle."""

    def test_start_idempotent(self):
        """Test start is idempotent."""
        bus = mod.TickBus()
        
        bus.start()
        assert bus._running is True
        assert bus._thread is not None
        
        bus.start()  # Second call
        assert bus._running is True
        
        bus.stop()

    def test_stop_when_not_running(self):
        """Test stop does nothing when not running."""
        bus = mod.TickBus()
        
        bus.stop()  # Should not raise
        assert bus._running is False

    def test_stop_waits_for_thread(self):
        """Test stop joins the thread."""
        bus = mod.TickBus()
        # Don't actually start - just test the stop logic with mocked thread
        bus._running = True
        mock_thread = MagicMock()
        bus._thread = mock_thread
        bus._loop = MagicMock()
        bus._loop.call_soon_threadsafe = MagicMock()
        
        # Need to mock _cancel_loop_tasks to avoid trying to cancel tasks on a mock loop
        bus._cancel_loop_tasks = MagicMock()
        
        bus.stop()
        
        mock_thread.join.assert_called_once_with(timeout=5)
        assert bus._running is False

    def test_cancel_loop_tasks(self):
        """Test _cancel_loop_tasks cancels all tasks."""
        bus = mod.TickBus()
        bus._loop = MagicMock()
        
        mock_task1 = MagicMock()
        mock_task2 = MagicMock()
        
        with patch("asyncio.all_tasks", return_value=[mock_task1, mock_task2]):
            bus._cancel_loop_tasks()
        
        mock_task1.cancel.assert_called_once()
        mock_task2.cancel.assert_called_once()


class TestGapDetection:
    """Tests for _check_gap method."""

    def test_check_gap_first_sequence(self):
        """Test first sequence for a symbol is recorded without gap."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        with patch("time.monotonic", return_value=100.0):
            bus._check_gap(venue_state, "BTC", 100)
        
        assert venue_state.last_sequence_by_symbol["BTC"] == 100
        assert venue_state.gaps_detected == 0

    def test_check_gap_none_sequence(self):
        """Test None sequence doesn't update last_sequence."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        with patch("time.monotonic", return_value=100.0):
            bus._check_gap(venue_state, "BTC", None)
        
        assert "BTC" not in venue_state.last_sequence_by_symbol

    def test_check_gap_consecutive(self):
        """Test consecutive sequences don't trigger gap."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        with patch("time.monotonic", return_value=100.0):
            bus._check_gap(venue_state, "BTC", 100)
            bus._check_gap(venue_state, "BTC", 101)
            bus._check_gap(venue_state, "BTC", 102)
        
        assert venue_state.gaps_detected == 0

    def test_check_gap_forward_jump(self):
        """Test forward jump triggers gap detection."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        # Set last_gap_log_at to current time to avoid immediate logging
        with patch("time.monotonic", return_value=30.0):
            venue_state.last_gap_log_at = 30.0
            bus._check_gap(venue_state, "BTC", 100)
            bus._check_gap(venue_state, "BTC", 105)  # Gap of 4
        
        assert venue_state.gaps_detected == 4
        assert venue_state.gaps_since_log == 4

    def test_check_gap_backward_jump(self):
        """Test backward jump resets silently (negative gap)."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        with patch("time.monotonic", return_value=100.0):
            bus._check_gap(venue_state, "BTC", 100)
            bus._check_gap(venue_state, "BTC", 95)  # Backwards
        
        assert venue_state.gaps_detected == 0
        assert venue_state.last_sequence_by_symbol["BTC"] == 95

    def test_check_gap_logs_aggregated(self):
        """Test gaps are logged aggregated per minute."""
        bus = mod.TickBus()
        venue_state = bus._venue_states["binance"]
        
        with patch("tick_bus.log") as mock_log, \
             patch("time.monotonic", return_value=30.0):
            
            # Set last_gap_log_at to current time to avoid immediate logging
            venue_state.last_gap_log_at = 30.0
            bus._check_gap(venue_state, "BTC", 100)
            bus._check_gap(venue_state, "BTC", 105)  # Gap of 4
            
            # Should not log yet (30 - 30 < 60)
            mock_log.warning.assert_not_called()
            
            # Simulate time passing > 60s
            with patch("time.monotonic", return_value=161.0):
                bus._check_gap(venue_state, "BTC", 110)  # Another gap
                
                mock_log.warning.assert_called_once()
                args = mock_log.warning.call_args[0]
                assert args[0] == "%s WS gaps: %d missed updates across symbols in last window (total %d)"
                assert venue_state.gaps_since_log == 0


class TestIngestTick:
    """Tests for ingest_tick method."""

    def test_ingest_tick_basic(self):
        """Test basic tick ingestion."""
        bus = mod.TickBus(["BTC"])
        
        tick = bus.ingest_tick("BTC", "binance", 50000.0, 49999.0, 50001.0)
        
        assert tick.symbol == "BTC"
        assert tick.venue == "binance"
        assert tick.price == 50000.0
        assert tick.bid == 49999.0
        assert tick.ask == 50001.0

    def test_ingest_tick_uppercases_symbol(self):
        """Test symbol is uppercased."""
        bus = mod.TickBus()
        
        tick = bus.ingest_tick("btc", "binance", 50000.0)
        
        assert tick.symbol == "BTC"

    def test_ingest_tick_converts_to_float(self):
        """Test numeric fields are converted to float."""
        bus = mod.TickBus()
        
        tick = bus.ingest_tick("BTC", "binance", "50000.0", "49999.0", "50001.0")
        
        assert tick.price == 50000.0
        assert tick.bid == 49999.0
        assert tick.ask == 50001.0

    def test_ingest_tick_optional_fields_none(self):
        """Test optional fields default to None."""
        bus = mod.TickBus()
        
        tick = bus.ingest_tick("BTC", "binance", 50000.0)
        
        assert tick.bid is None
        assert tick.ask is None
        assert tick.venue_timestamp is None
        assert tick.sequence is None

    def test_ingest_tick_updates_latest_ticks(self):
        """Test _latest_ticks cache is updated."""
        bus = mod.TickBus(["BTC"])
        
        bus.ingest_tick("BTC", "binance", 50000.0)
        
        assert bus._latest_ticks["binance"]["BTC"] is not None
        assert bus._latest_ticks["binance"]["BTC"].price == 50000.0

    def test_ingest_tick_creates_new_venue(self):
        """Test new venue is added to _latest_ticks and _venue_states."""
        bus = mod.TickBus(["BTC"])
        
        bus.ingest_tick("BTC", "kraken", 50000.0)
        
        assert "kraken" in bus._latest_ticks
        assert "kraken" in bus._venue_states
        assert bus._latest_ticks["kraken"]["BTC"].price == 50000.0

    def test_ingest_tick_updates_venue_state_timestamp(self):
        """Test venue state last_message_at is updated."""
        bus = mod.TickBus(["BTC"])
        
        bus.ingest_tick("BTC", "binance", 50000.0)
        
        assert bus._venue_states["binance"].last_message_at > 0


class TestIngestTrade:
    """Tests for ingest_trade method."""

    def test_ingest_trade_basic(self):
        """Test basic trade ingestion."""
        bus = mod.TickBus(["BTC"])
        
        trade = bus.ingest_trade("BTC", "binance", 50000.0, 1.5, "buy")
        
        assert trade["symbol"] == "BTC"
        assert trade["venue"] == "binance"
        assert trade["price"] == 50000.0
        assert trade["size"] == 1.5
        assert trade["side"] == "buy"

    def test_ingest_trade_adds_to_tape(self):
        """Test trade is added to bounded tape."""
        bus = mod.TickBus(["BTC"])
        
        bus.ingest_trade("BTC", "binance", 50000.0, 1.5, "buy")
        bus.ingest_trade("BTC", "binance", 50001.0, 2.0, "sell")
        
        tape = bus.get_trade_tape("BTC")
        assert len(tape) == 2
        assert tape[0]["price"] == 50000.0
        assert tape[1]["price"] == 50001.0

    def test_ingest_trade_tape_bounded(self):
        """Test trade tape respects maxlen."""
        bus = mod.TickBus(["BTC"])
        
        # Add more trades than TRADE_TAPE_SIZE
        for i in range(mod.TRADE_TAPE_SIZE + 10):
            bus.ingest_trade("BTC", "binance", 50000.0 + i, 1.0, "buy")
        
        tape = bus.get_trade_tape("BTC")
        assert len(tape) == mod.TRADE_TAPE_SIZE
        # Should keep newest
        assert tape[-1]["price"] == 50000.0 + mod.TRADE_TAPE_SIZE + 9


class TestTradeTape:
    """Tests for get_trade_tape method."""

    def test_get_trade_tape_empty(self):
        """Test empty tape returns empty list."""
        bus = mod.TickBus(["BTC"])
        
        result = bus.get_trade_tape("BTC")
        
        assert result == []

    def test_get_trade_tape_with_limit(self):
        """Test get_trade_tape with limit."""
        bus = mod.TickBus(["BTC"])
        
        for i in range(10):
            bus.ingest_trade("BTC", "binance", 50000.0 + i, 1.0, "buy")
        
        result = bus.get_trade_tape("BTC", limit=3)
        
        assert len(result) == 3
        # Should return newest 3
        assert result[-1]["price"] == 50009.0

    def test_get_trade_tape_unknown_symbol(self):
        """Test get_trade_tape for unknown symbol returns empty."""
        bus = mod.TickBus(["BTC"])
        
        result = bus.get_trade_tape("UNKNOWN")
        
        assert result == []


class TestIndexIngestion:
    """Tests for CF Benchmarks index ingestion."""

    def test_ingest_index(self):
        """Test index ingestion."""
        bus = mod.TickBus()
        
        bus.ingest_index("BRTI", 50000.0, 1234567890.0)
        
        assert bus.get_index_ref("BRTI") == 50000.0

    def test_get_index_ref_unknown(self):
        """Test get_index_ref for unknown index."""
        bus = mod.TickBus()
        
        assert bus.get_index_ref("UNKNOWN") is None

    def test_get_index_with_age(self):
        """Test get_index_with_age returns value and age."""
        bus = mod.TickBus()
        
        with patch("time.monotonic", return_value=1000.0):
            bus.ingest_index("BRTI", 50000.0)
        
        with patch("time.monotonic", return_value=1005.0):
            value, age = bus.get_index_with_age("BRTI")
        
        assert value == 50000.0
        assert age == 5.0

    def test_get_index_with_age_unknown(self):
        """Test get_index_with_age for unknown index."""
        bus = mod.TickBus()
        
        value, age = bus.get_index_with_age("UNKNOWN")
        
        assert value is None
        assert age is None

    def test_index_is_stale_no_value(self):
        """Test index_is_stale returns True for unknown index."""
        bus = mod.TickBus()
        
        assert bus.index_is_stale("UNKNOWN") is True

    def test_index_is_stale_fresh(self):
        """Test index_is_stale returns False for fresh index."""
        bus = mod.TickBus()
        
        with patch("time.monotonic", return_value=1000.0):
            bus.ingest_index("BRTI", 50000.0)
        
        with patch("time.monotonic", return_value=1005.0):
            assert bus.index_is_stale("BRTI", stale_seconds=10.0) is False

    def test_index_is_stale_old(self):
        """Test index_is_stale returns True for stale index."""
        bus = mod.TickBus()
        
        with patch("time.monotonic", return_value=1000.0):
            bus.ingest_index("BRTI", 50000.0, 980.0)
        
        assert bus.index_is_stale("BRTI", stale_seconds=10.0) is True


class TestSnapshotBuilder:
    """Tests for _build_snapshots method."""

    def test_build_snapshots_no_ticks(self):
        """Test snapshot builder with no ticks."""
        bus = mod.TickBus(["BTC"])
        
        bus._build_snapshots()
        
        assert "BTC" not in bus._snapshots

    def test_build_snapshots_single_venue(self):
        """Test snapshot with single venue tick."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            tick = mod.Tick(symbol="BTC", venue="binance", price=50000.0, bid=49999.0, ask=50001.0, timestamp=999.5)
            bus._latest_ticks["binance"]["BTC"] = tick
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap is not None
        assert snap.price == 50000.0
        assert snap.bid == 49999.0
        assert snap.ask == 50001.0
        assert "binance" in snap.venues

    def test_build_snapshots_multiple_venues_median(self):
        """Test snapshot uses median price across venues."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._latest_ticks["coinbase"]["BTC"] = mod.Tick(symbol="BTC", venue="coinbase", price=50010.0, timestamp=999.5)
            # Add a third venue dynamically
            bus._latest_ticks["kraken"] = {"BTC": mod.Tick(symbol="BTC", venue="kraken", price=50020.0, timestamp=999.5)}
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.price == 50010.0  # Median of 50000, 50010, 50020

    def test_build_snapshots_even_venues_median(self):
        """Test median with even number of venues."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._latest_ticks["coinbase"]["BTC"] = mod.Tick(symbol="BTC", venue="coinbase", price=50020.0, timestamp=999.5)
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.price == 50010.0  # Median of 50000, 50020

    def test_build_snapshots_best_bid_ask(self):
        """Test best bid/ask across venues."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, bid=49999.0, ask=50001.0, timestamp=999.5)
            bus._latest_ticks["coinbase"]["BTC"] = mod.Tick(symbol="BTC", venue="coinbase", price=50010.0, bid=50005.0, ask=50015.0, timestamp=999.5)
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.bid == 50005.0  # Best (highest) bid
        assert snap.ask == 50001.0  # Best (lowest) ask

    def test_build_snapshots_stale_ticks_excluded(self):
        """Test stale ticks are excluded from fresh snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            # Fresh tick
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            # Stale tick (> WS_SPOT_STALE_SECONDS)
            bus._latest_ticks["coinbase"]["BTC"] = mod.Tick(symbol="BTC", venue="coinbase", price=50010.0, timestamp=998.0)
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.price == 50000.0
        assert "coinbase" not in snap.venues
        assert snap.staleness_flag is False

    def test_build_snapshots_all_stale_creates_stale_snapshot(self):
        """Test all stale ticks create explicitly stale snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=998.0)
            bus._build_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap is not None
        assert snap.price == 50000.0
        assert snap.staleness_flag is True

    def test_build_snapshots_updates_existing(self):
        """Test existing snapshot is updated in place."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        snap1 = bus._snapshots["BTC"]
        
        with patch("time.monotonic", return_value=1001.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50010.0, timestamp=1000.5)
            bus._build_snapshots()
        
        snap2 = bus._snapshots["BTC"]
        assert snap2 is snap1  # Same object updated
        assert snap2.price == 50010.0


class TestATRCalculator:
    """Tests for ATR/Sigma calculation."""

    def test_atr_calculation(self):
        """Test ATR is computed from true ranges."""
        bus = mod.TickBus(["BTC"])
        
        # First create a snapshot
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        # Add some true ranges
        bus._atr_state["BTC"].extend([100.0, 150.0, 200.0])
        
        bus._update_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.atr == 150.0  # Mean of 100, 150, 200

    def test_sigma_calculation(self):
        """Test sigma is computed from log returns."""
        bus = mod.TickBus(["BTC"])
        
        # First create a snapshot
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        # Add some log returns
        rets = [0.01, -0.01, 0.02, -0.02, 0.015]
        bus._returns_state["BTC"].extend(rets)
        
        bus._update_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.sigma_per_min is not None
        # Sample std of returns
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        expected = math.sqrt(var)
        assert abs(snap.sigma_per_min - expected) < 1e-10

    def test_sigma_insufficient_returns(self):
        """Test sigma is None with < 2 returns."""
        bus = mod.TickBus(["BTC"])
        
        # First create a snapshot
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        bus._returns_state["BTC"].append(0.01)
        bus._update_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.sigma_per_min is None

    def test_staleness_flag_updated(self):
        """Test staleness flag is updated based on tick age."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
            bus._update_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.staleness_flag is False

    def test_staleness_flag_stale(self):
        """Test staleness flag True when all ticks stale."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=998.0)
            bus._build_snapshots()
            bus._update_snapshots()
        
        snap = bus._snapshots.get("BTC")
        assert snap.staleness_flag is True


class TestThreadSafeReaders:
    """Tests for thread-safe reader methods."""

    def test_get_snapshot_returns_copy(self):
        """Test get_snapshot returns a copy."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        snap = bus.get_snapshot("BTC")
        
        assert snap is not None
        assert snap.price == 50000.0
        # Verify it's a copy by checking venues dict is separate
        assert snap.venues is not bus._snapshots["BTC"].venues

    def test_get_snapshot_unknown_symbol(self):
        """Test get_snapshot returns None for unknown symbol."""
        bus = mod.TickBus(["BTC"])
        
        result = bus.get_snapshot("UNKNOWN")
        
        assert result is None

    def test_get_snapshot_with_age(self):
        """Test get_snapshot_with_age returns price and age."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
        
        with patch("time.monotonic", return_value=1000.5):
            price, age = bus.get_snapshot_with_age("BTC")
        
        assert price == 50000.0
        # snapshot timestamp is max of tick timestamps = 999.5
        # age = 1000.5 - 999.5 = 1.0
        assert age == 1.0

    def test_get_snapshot_with_age_unknown(self):
        """Test get_snapshot_with_age returns (None, None) for unknown."""
        bus = mod.TickBus(["BTC"])
        
        price, age = bus.get_snapshot_with_age("UNKNOWN")
        
        assert price is None
        assert age is None

    def test_get_atr_fresh(self):
        """Test get_atr returns ATR for fresh snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
            bus._atr_state["BTC"].extend([100.0, 150.0])
            bus._update_snapshots()
        
        atr = bus.get_atr("BTC")
        
        assert atr == 125.0

    def test_get_atr_stale_returns_none(self):
        """Test get_atr returns None for stale snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=998.0)
            bus._build_snapshots()
            bus._atr_state["BTC"].extend([100.0])
            bus._update_snapshots()
        
        atr = bus.get_atr("BTC")
        
        assert atr is None

    def test_get_atr_no_snapshot(self):
        """Test get_atr returns None when no snapshot."""
        bus = mod.TickBus(["BTC"])
        
        atr = bus.get_atr("BTC")
        
        assert atr is None

    def test_get_sigma_fresh(self):
        """Test get_sigma returns sigma for fresh snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._build_snapshots()
            rets = [0.01, -0.01, 0.02, -0.02]
            bus._returns_state["BTC"].extend(rets)
            bus._update_snapshots()
        
        sigma = bus.get_sigma("BTC")
        
        assert sigma is not None

    def test_get_sigma_stale_returns_none(self):
        """Test get_sigma returns None for stale snapshot."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=998.0)
            bus._build_snapshots()
            rets = [0.01, -0.01]
            bus._returns_state["BTC"].extend(rets)
            bus._update_snapshots()
        
        sigma = bus.get_sigma("BTC")
        
        assert sigma is None

    def test_get_venue_state(self):
        """Test get_venue_state returns VenueState."""
        bus = mod.TickBus()
        
        state = bus.get_venue_state("binance")
        
        assert state is not None
        assert state.name == "binance"

    def test_get_venue_state_unknown(self):
        """Test get_venue_state returns None for unknown venue."""
        bus = mod.TickBus()
        
        state = bus.get_venue_state("unknown")
        
        assert state is None

    def test_is_healthy_connected_recent(self):
        """Test is_healthy returns True when venue connected and recent."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._venue_states["binance"].connected = True
            bus._venue_states["binance"].last_message_at = 999.5
        
        with patch("time.monotonic", return_value=1000.0):
            assert bus.is_healthy() is True

    def test_is_healthy_connected_stale(self):
        """Test is_healthy returns False when venue connected but stale."""
        bus = mod.TickBus(["BTC"])
        
        with patch("time.monotonic", return_value=1000.0):
            bus._venue_states["binance"].connected = True
            bus._venue_states["binance"].last_message_at = 995.0  # > 2 * WS_SPOT_STALE_SECONDS
        
        assert bus.is_healthy() is False

    def test_is_healthy_not_connected(self):
        """Test is_healthy returns False when no venue connected."""
        bus = mod.TickBus(["BTC"])
        
        assert bus.is_healthy() is False


class TestConsumerQueues:
    """Tests for subscribe/unsubscribe."""

    def test_subscribe_creates_queue(self):
        """Test subscribe creates and returns queue."""
        bus = mod.TickBus()
        
        queue = bus.subscribe()
        
        assert isinstance(queue, asyncio.Queue)
        assert queue.maxsize == mod.MAX_QUEUE_SIZE
        assert queue in bus._consumer_queues

    def test_unsubscribe_removes_queue(self):
        """Test unsubscribe removes queue."""
        bus = mod.TickBus()
        
        queue = bus.subscribe()
        bus.unsubscribe(queue)
        
        assert queue not in bus._consumer_queues

    def test_unsubscribe_unknown_queue(self):
        """Test unsubscribe handles unknown queue gracefully."""
        bus = mod.TickBus()
        
        queue = asyncio.Queue()
        bus.unsubscribe(queue)  # Should not raise
        
        assert len(bus._consumer_queues) == 0


class TestModuleLevelFunctions:
    """Tests for module-level functions."""

    def test_get_tick_bus_creates_singleton(self):
        """Test get_tick_bus creates singleton."""
        with patch("tick_bus._tick_bus", None):
            bus1 = mod.get_tick_bus(["BTC"])
            bus2 = mod.get_tick_bus(["ETH"])
            
            assert bus1 is bus2

    def test_get_tick_bus_returns_existing(self):
        """Test get_tick_bus returns existing bus."""
        mock_bus = MagicMock()
        with patch("tick_bus._tick_bus", mock_bus):
            bus = mod.get_tick_bus()
            
            assert bus is mock_bus

    def test_start_tick_bus(self):
        """Test start_tick_bus starts the bus."""
        mock_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=mock_bus):
            mod.start_tick_bus(["BTC"])
        
        mock_bus.start.assert_called_once()

    def test_stop_tick_bus(self):
        """Test stop_tick_bus stops and clears singleton."""
        mock_bus = MagicMock()
        with patch("tick_bus._tick_bus", mock_bus):
            mod.stop_tick_bus()
        
        mock_bus.stop.assert_called_once()

    def test_stop_tick_bus_none(self):
        """Test stop_tick_bus handles None."""
        with patch("tick_bus._tick_bus", None):
            mod.stop_tick_bus()  # Should not raise

    def test_set_test_mode(self):
        """Test set_test_mode sets global."""
        mod.set_test_mode(True)
        assert mod.is_test_mode() is True
        
        mod.set_test_mode(False)
        assert mod.is_test_mode() is False

    def test_is_test_mode(self):
        """Test is_test_mode returns global."""
        mod.set_test_mode(True)
        assert mod.is_test_mode() is True
        
        mod.set_test_mode(False)
        assert mod.is_test_mode() is False


class TestCompatibilityShims:
    """Tests for compatibility shims."""

    def test_spot_price_fresh(self):
        """Test spot_price returns price for fresh snapshot."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_snap = MagicMock()
            mock_snap.price = 50000.0
            mock_snap.staleness_flag = False
            mock_bus.get_snapshot.return_value = mock_snap
            mock_get_bus.return_value = mock_bus
            
            price = mod.spot_price("BTC")
            
            assert price == 50000.0

    def test_spot_price_stale(self):
        """Test spot_price returns None for stale snapshot."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_snap = MagicMock()
            mock_snap.price = 50000.0
            mock_snap.staleness_flag = True
            mock_bus.get_snapshot.return_value = mock_snap
            mock_get_bus.return_value = mock_bus
            
            price = mod.spot_price("BTC")
            
            assert price is None

    def test_spot_price_no_snapshot(self):
        """Test spot_price returns None when no snapshot."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_bus.get_snapshot.return_value = None
            mock_get_bus.return_value = mock_bus
            
            price = mod.spot_price("BTC")
            
            assert price is None

    def test_spot_with_age(self):
        """Test spot_with_age delegates to bus."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_bus.get_snapshot_with_age.return_value = (50000.0, 0.5)
            mock_get_bus.return_value = mock_bus
            
            price, age = mod.spot_with_age("BTC")
            
            assert price == 50000.0
            assert age == 0.5

    def test_get_atr_shim(self):
        """Test get_atr shim delegates to bus."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_bus.get_atr.return_value = 100.0
            mock_get_bus.return_value = mock_bus
            
            atr = mod.get_atr("BTC")
            
            assert atr == 100.0

    def test_get_sigma_shim(self):
        """Test get_sigma shim delegates to bus."""
        with patch("tick_bus.get_tick_bus") as mock_get_bus:
            mock_bus = MagicMock()
            mock_bus.get_sigma.return_value = 0.01
            mock_get_bus.return_value = mock_bus
            
            sigma = mod.get_sigma("BTC")
            
            assert sigma == 0.01


class TestPublishTick:
    """Tests for _publish_tick."""

    @pytest.mark.asyncio
    async def test_publish_tick_updates_venue_state(self):
        """Test _publish_tick updates venue state timestamp."""
        bus = mod.TickBus(["BTC"])
        
        tick = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=1000.0)
        
        with patch("time.monotonic", return_value=1000.0):
            await bus._publish_tick(tick)
        
        assert bus._venue_states["binance"].last_message_at == 1000.0

    @pytest.mark.asyncio
    async def test_publish_tick_updates_latest_ticks(self):
        """Test _publish_tick updates _latest_ticks cache."""
        bus = mod.TickBus(["BTC"])
        
        tick = mod.Tick(symbol="BTC", venue="binance", price=50000.0)
        
        await bus._publish_tick(tick)
        
        assert bus._latest_ticks["binance"]["BTC"] is tick

    @pytest.mark.asyncio
    async def test_publish_tick_pushes_to_consumer_queues(self):
        """Test _publish_tick pushes to consumer queues."""
        bus = mod.TickBus(["BTC"])
        
        queue = asyncio.Queue(maxsize=10)
        bus._consumer_queues.append(queue)
        
        tick = mod.Tick(symbol="BTC", venue="binance", price=50000.0)
        
        await bus._publish_tick(tick)
        
        assert not queue.empty()
        retrieved = await queue.get()
        assert retrieved is tick

    @pytest.mark.asyncio
    async def test_publish_tick_drops_oldest_when_full(self):
        """Test _publish_tick drops oldest when queue full."""
        bus = mod.TickBus(["BTC"])
        
        queue = asyncio.Queue(maxsize=2)
        bus._consumer_queues.append(queue)
        
        # Fill queue
        await queue.put(mod.Tick(symbol="BTC", venue="binance", price=1.0))
        await queue.put(mod.Tick(symbol="BTC", venue="binance", price=2.0))
        
        # Publish new tick - should drop oldest
        tick = mod.Tick(symbol="BTC", venue="binance", price=3.0)
        await bus._publish_tick(tick)
        
        assert queue.qsize() == 2
        # Oldest (1.0) should be dropped
        items = []
        while not queue.empty():
            items.append(await queue.get())
        assert all(t.price != 1.0 for t in items)


class TestEmitHealth:
    """Tests for _emit_health."""

    def test_emit_health_coalesced(self):
        """Test _emit_health respects coalescing interval."""
        bus = mod.TickBus(["BTC"])
        
        with patch("tick_bus.time.monotonic", return_value=1000.0):
            bus._last_health_emit = 999.0  # 1s ago
            with patch("tick_bus.emit_event") as mock_emit:
                bus._emit_health()
        
        mock_emit.assert_not_called()

    def test_emit_health_emits_when_interval_passed(self):
        """Test _emit_health emits when interval passed."""
        bus = mod.TickBus(["BTC"])
        
        with patch("tick_bus.time.monotonic", return_value=1000.0):
            bus._last_health_emit = 990.0  # 10s ago
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=999.5)
            bus._venue_states["binance"].connected = True
            
            with patch("tick_bus.emit_event") as mock_emit:
                bus._emit_health()
        
        mock_emit.assert_called_once()
        args = mock_emit.call_args
        assert args[1]["key"] == "tick_bus.health"

    def test_emit_health_unhealthy(self):
        """Test _emit_health emits warning when unhealthy."""
        bus = mod.TickBus(["BTC"])
        
        with patch("tick_bus.time.monotonic", return_value=1000.0):
            bus._last_health_emit = 990.0  # 10s ago
            bus._latest_ticks["binance"]["BTC"] = mod.Tick(symbol="BTC", venue="binance", price=50000.0, timestamp=990.0)  # Stale
            bus._venue_states["binance"].connected = False
            
            with patch("tick_bus.emit_event") as mock_emit:
                bus._emit_health()
        
        mock_emit.assert_called_once()
        assert mock_emit.call_args[1]["severity"] == "warning"


class TestConstants:
    """Tests for module constants."""

    def test_constants_exist(self):
        assert mod.MAX_QUEUE_SIZE == int(os.environ.get("TICK_BUS_MAX_QUEUE", "10000"))
        assert mod.WS_SPOT_STALE_SECONDS == float(os.environ.get("WS_SPOT_STALE_SECONDS", "1.0"))
        assert mod.HEALTH_EMIT_INTERVAL_SECONDS == float(os.environ.get("TICK_BUS_HEALTH_SECONDS", "5.0"))
        assert mod.ATR_WINDOW == int(os.environ.get("TICK_BUS_ATR_WINDOW", "60"))
        assert mod.SIGMA_WINDOW == int(os.environ.get("TICK_BUS_SIGMA_WINDOW", "60"))
        assert mod.TRADE_TAPE_SIZE == int(os.environ.get("TRADE_TAPE_SIZE", "500"))


class TestImports:
    """Tests that module imports work."""

    def test_all_public_symbols_exist(self):
        assert hasattr(mod, "Tick")
        assert hasattr(mod, "Snapshot")
        assert hasattr(mod, "VenueState")
        assert hasattr(mod, "TickBus")
        assert hasattr(mod, "get_tick_bus")
        assert hasattr(mod, "start_tick_bus")
        assert hasattr(mod, "stop_tick_bus")
        assert hasattr(mod, "set_test_mode")
        assert hasattr(mod, "is_test_mode")
        assert hasattr(mod, "spot_price")
        assert hasattr(mod, "spot_with_age")
        assert hasattr(mod, "get_atr")
        assert hasattr(mod, "get_sigma")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])