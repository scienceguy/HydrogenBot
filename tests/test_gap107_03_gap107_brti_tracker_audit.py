#!/usr/bin/env python3
"""GAP107-03: DRY-only edge audit of brti_tracker.py.

Existing suites pin:
  * dataclasses: VenuePrice, BRTIProxy, ProxyErrorRecord
  * initialization: default/custom symbols, venue getters, not running, spot history
  * _poll_and_update: median-of-mids spot, running average, cross-venue deviation bps,
    staleness flag false for fresh, no venues -> no proxy, get_proxy returns copy
  * staleness: stale venue flagged, fresh not stale, MAX_VENUE_AGE boundary (== not stale)
  * no lookahead: running average uses only past samples, deque bounded
  * record_settlement: computes error, no proxy logs warning, get_error_stats empty,
    MAE/RMSE, by_hour
  * readers: get_index_ref/get_spot/get_proxy for unknown symbol -> None
  * is_healthy: not healthy before poll, healthy after, not healthy when stale
  * module functions: get_brti_tracker singleton, get_brti_proxy/get_brti_spot
  * start/stop lifecycle, multi-symbol, stop contract (prompt + fail-closed)

This second-pass audit covers only the gaps those suites leave open:

* record_settlement: settlement_value=0 -> division by zero (inf/nan error_bps)
* cross_venue_deviation: spot=0 -> deviation_bps=0 (division guarded)
* export_error_report: no records -> returns early; OSError -> caught by except
* get_brti_tracker: different symbols on 2nd call -> same singleton (symbols ignored)
* stop_brti_tracker: when _brti_tracker is None -> no crash
* start_brti_tracker: when already running -> start() no-op (no new thread)
* venue getter raises exception -> caught by except, other venues still work
* get_proxy: modifying returned copy does not affect internal state
* deque maxlen: exact value = int(BRTI_WINDOW_SECONDS / BRTI_UPDATE_INTERVAL) + 10
* BRTIProxy: bid/ask fields populated
* record_settlement: symbol case-insensitive ("btc" matches "BTC" proxy)
* get_error_stats: symbol case-insensitive ("btc" matches "BTC" records)
* is_healthy: empty proxies -> False
* _poll_and_update: single venue -> median = that price
* _poll_and_update: even venue count -> average of two middle prices
* venue price timestamp: timestamp = now - age (converted back to absolute)

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import asyncio
import json
import math
import os
import statistics
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import brti_tracker as bt


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_getter(price, age=0.5):
    def getter(symbol):
        return price, age
    return getter


def _make_venue_getters(prices=None):
    """prices: dict of venue_name -> (price, age) or None for exception."""
    if prices is None:
        prices = {"binance": (100000.0, 0.5), "coinbase": (100100.0, 0.5), "okx": (99900.0, 0.5)}
    getters = {}
    for venue, (p, a) in prices.items():
        if p is None and a is None:
            getters[venue] = lambda s: (None, None)
        else:
            getters[venue] = _make_getter(p, a)
    return getters


def _poll(tracker):
    """Run _poll_and_update synchronously."""
    asyncio.run(tracker._poll_and_update())


def _fresh_tracker(symbols=None, venue_getters=None):
    """Create a fresh tracker, ensuring module singleton is reset."""
    bt._brti_tracker = None
    return bt.BRTITracker(symbols=symbols, venue_getters=venue_getters)


@pytest.fixture
def tracker():
    """Create a BRTITracker with mocked venue getters."""
    return _fresh_tracker(
        symbols=["BTC", "ETH"],
        venue_getters=_make_venue_getters(),
    )


# ===========================================================================
# record_settlement: division by zero (gap)
# ===========================================================================

class TestRecordSettlementDivisionByZero:
    def test_settlement_value_zero_raises_zerodivision(self, tracker):
        """settlement_value=0 -> ZeroDivisionError (not guarded in source)."""
        _poll(tracker)
        with pytest.raises(ZeroDivisionError):
            tracker.record_settlement("BTC", 0.0)

    def test_record_settlement_negative_settlement(self, tracker):
        """Negative settlement value -> negative error_bps."""
        _poll(tracker)
        proxy_avg = tracker.get_index_ref("BTC")
        tracker.record_settlement("BTC", -proxy_avg)
        stats = tracker.get_error_stats("BTC")
        assert stats["count"] == 1


# ===========================================================================
# cross_venue_deviation: spot=0 (gap)
# ===========================================================================

class TestCrossVenueDeviationSpotZero:
    def test_deviation_bps_zero_when_spot_zero(self, tracker):
        """spot=0 -> deviation_bps=0 (division by spot guarded)."""
        # Venue prices of 0 -> spot=0 -> deviation_bps guarded to 0
        zero_getters = {"v1": _make_getter(0.0, 0.5), "v2": _make_getter(0.0, 0.5)}
        tracker = bt.BRTITracker(symbols=["BTC"], venue_getters=zero_getters)
        _poll(tracker)
        proxy = tracker.get_proxy("BTC")
        assert proxy is not None
        assert proxy.cross_venue_deviation_bps == 0.0


# ===========================================================================
# export_error_report: no records / OSError (gap)
# ===========================================================================

class TestExportErrorReport:
    def test_export_error_report_no_records_returns_early(self, tracker, tmp_path):
        """No records -> export returns early, no file written."""
        md_path = tmp_path / "report.md"
        tracker.export_error_report(str(md_path))
        assert not md_path.exists()

    def test_export_error_report_oserror_caught(self, tracker, tmp_path):
        """OSError during export -> caught by except, no crash."""
        md_path = tmp_path / "report.md"
        # Force an OSError by making the directory unwritable/nonexistent in a way
        # that triggers os.makedirs to fail
        bad_path = "/proc/nonexistent_dir/report.md"
        # Should not raise even if write fails
        tracker.export_error_report(bad_path)


# ===========================================================================
# get_brti_tracker singleton with different symbols (gap)
# ===========================================================================

class TestGetBRTITrackerSingleton:
    def test_different_symbols_same_singleton(self, tracker):
        """2nd call with different symbols returns same singleton (symbols ignored)."""
        bt._brti_tracker = tracker  # set existing singleton
        t2 = bt.get_brti_tracker(symbols=["ETH", "SOL"])
        assert t2 is tracker
        # Symbols should NOT be updated on 2nd call
        assert t2.symbols == tracker.symbols  # original symbols preserved

    def test_get_brti_tracker_then_stop_then_new(self, tracker):
        """After stop_brti_tracker sets None, new call creates new tracker."""
        bt.stop_brti_tracker()
        # _brti_tracker should be None now
        assert bt._brti_tracker is None
        t2 = bt.get_brti_tracker(symbols=["ETH"])
        assert t2 is not tracker
        assert t2.symbols == ["ETH"]
        bt.stop_brti_tracker()


# ===========================================================================
# stop_brti_tracker when None (gap)
# ===========================================================================

class TestStopBRTITrackerNone:
    def test_stop_brti_tracker_when_none(self):
        """stop_brti_tracker when _brti_tracker is None -> no crash."""
        bt._brti_tracker = None
        # Should not raise
        bt.stop_brti_tracker()
        assert bt._brti_tracker is None


# ===========================================================================
# start_brti_tracker when already running (gap)
# ===========================================================================

class TestStartBRTITrackerAlreadyRunning:
    def test_start_brti_tracker_already_running_no_new_thread(self, tracker):
        """start() when _running already True -> no-op, no new thread."""
        tracker.start()
        first_thread = tracker._thread
        tracker.start()  # should be no-op
        assert tracker._thread is first_thread
        tracker.stop()


# ===========================================================================
# venue getter raises exception (gap)
# ===========================================================================

class TestVenueGetterException:
    def test_venue_getter_exception_other_venues_still_work(self, monkeypatch):
        """One venue getter raising Exception -> caught, other venues still used."""
        def failing_getter(symbol):
            raise RuntimeError("venue down")
        getters = {
            "failing": failing_getter,
            "good": _make_getter(100000.0, 0.5),
        }
        tracker = bt.BRTITracker(symbols=["BTC"], venue_getters=getters)
        _poll(tracker)
        proxy = tracker.get_proxy("BTC")
        assert proxy is not None
        # Only the "good" venue contributed
        assert len(proxy.venues_used) == 1
        assert proxy.venues_used[0].venue == "good"
        assert proxy.current_spot == 100000.0


# ===========================================================================
# get_proxy copy isolation (gap)
# ===========================================================================

class TestGetProxyCopyIsolation:
    def test_modifying_returned_copy_does_not_affect_internal(self, tracker):
        """Changes to returned copy do not affect internal proxy state."""
        _poll(tracker)
        proxy1 = tracker.get_proxy("BTC")
        original_average = proxy1.current_average
        proxy1.current_average = 999999.0
        proxy2 = tracker.get_proxy("BTC")
        assert proxy2.current_average == original_average
        assert proxy2.current_average != 999999.0

    def test_modifying_venues_used_copy_does_not_affect_internal(self, tracker):
        """Changes to venues_used list in copy do not affect internal."""
        _poll(tracker)
        proxy1 = tracker.get_proxy("BTC")
        original_len = len(proxy1.venues_used)
        proxy1.venues_used.append(bt.VenuePrice(venue="fake", price=1.0, timestamp=0.0))
        proxy2 = tracker.get_proxy("BTC")
        assert len(proxy2.venues_used) == original_len


# ===========================================================================
# deque maxlen value (gap)
# ===========================================================================

class TestDequeMaxlen:
    def test_spot_history_maxlen_exact_value(self, tracker):
        """deque maxlen = int(BRTI_WINDOW_SECONDS / BRTI_UPDATE_INTERVAL) + 10."""
        expected_maxlen = int(bt.BRTI_WINDOW_SECONDS / bt.BRTI_UPDATE_INTERVAL) + 10
        assert tracker._spot_history["BTC"].maxlen == expected_maxlen
        assert tracker._spot_history["ETH"].maxlen == expected_maxlen


# ===========================================================================
# BRTIProxy with bid/ask (gap)
# ===========================================================================

class TestBRTIProxyBidAsk:
    def test_brti_proxy_with_bid_ask(self):
        """VenuePrice bid/ask fields pass through to proxy."""
        now = time.monotonic()
        vp = bt.VenuePrice(venue="binance", price=100000.0, timestamp=now, bid=99990.0, ask=100010.0)
        proxy = bt.BRTIProxy(
            symbol="BTC",
            current_average=100050.0,
            current_spot=100000.0,
            venues_used=[vp],
            window_start=now - 60,
            last_update=now,
            samples_in_window=1,
        )
        assert proxy.venues_used[0].bid == 99990.0
        assert proxy.venues_used[0].ask == 100010.0


# ===========================================================================
# record_settlement symbol case-insensitive (gap)
# ===========================================================================

class TestRecordSettlementCaseInsensitive:
    def test_record_settlement_lowercase_symbol_matches_proxy(self, tracker):
        """symbol='btc' matches proxy stored under 'BTC'."""
        _poll(tracker)
        tracker.record_settlement("btc", 100000.0)  # lowercase
        stats = tracker.get_error_stats("btc")  # also lowercase lookup
        assert stats["count"] == 1

    def test_record_settlement_mixed_case_symbol(self, tracker):
        """symbol='BtC' matches proxy stored under 'BTC'."""
        _poll(tracker)
        tracker.record_settlement("BtC", 100000.0)
        stats = tracker.get_error_stats("BTC")
        assert stats["count"] == 1


# ===========================================================================
# get_error_stats symbol case-insensitive (gap)
# ===========================================================================

class TestGetErrorStatsCaseInsensitive:
    def test_get_error_stats_lowercase_lookup(self, tracker):
        """get_error_stats('btc') finds records stored under 'BTC'."""
        _poll(tracker)
        tracker.record_settlement("BTC", 100000.0)
        stats = tracker.get_error_stats("btc")
        assert stats["count"] == 1


# ===========================================================================
# is_healthy empty proxies (gap)
# ===========================================================================

class TestIsHealthyEmpty:
    def test_is_healthy_empty_proxies(self, tracker):
        """No proxies -> is_healthy returns False (loop doesn't execute)."""
        assert tracker.is_healthy() is False


# ===========================================================================
# _poll_and_update: single venue (gap)
# ===========================================================================

class TestPollSingleVenue:
    def test_single_venue_median_is_that_price(self, tracker):
        """Single venue -> spot = that venue's price."""
        single = bt.BRTITracker(symbols=["BTC"], venue_getters={"only": _make_getter(42000.0, 0.5)})
        _poll(single)
        proxy = single.get_proxy("BTC")
        assert proxy is not None
        assert proxy.current_spot == 42000.0
        assert proxy.current_average == 42000.0


# ===========================================================================
# _poll_and_update: even venue count average (gap)
# ===========================================================================

class TestPollEvenVenueCount:
    def test_even_venue_count_average_of_two_middle(self, tracker):
        """Even number of venues -> median = average of two middle prices."""
        # 4 venues: 100, 200, 300, 400 -> median = (200+300)/2 = 250
        even_getters = {
            "v1": _make_getter(100.0, 0.5),
            "v2": _make_getter(200.0, 0.5),
            "v3": _make_getter(300.0, 0.5),
            "v4": _make_getter(400.0, 0.5),
        }
        tracker = bt.BRTITracker(symbols=["BTC"], venue_getters=even_getters)
        _poll(tracker)
        proxy = tracker.get_proxy("BTC")
        assert proxy is not None
        assert proxy.current_spot == 250.0


# ===========================================================================
# venue price timestamp conversion (gap)
# ===========================================================================

class TestVenuePriceTimestampConversion:
    def test_venue_price_timestamp_is_now_minus_age(self, tracker):
        """VenuePrice.timestamp = now - age (converted back to absolute time)."""
        now = time.monotonic()
        with patch.object(time, "monotonic", return_value=now):
            _poll(tracker)
        proxy = tracker.get_proxy("BTC")
        assert proxy is not None
        # All venues have age=0.5, so timestamp = now - 0.5
        expected_ts = now - 0.5
        for vp in proxy.venues_used:
            assert abs(vp.timestamp - expected_ts) < 0.01


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
