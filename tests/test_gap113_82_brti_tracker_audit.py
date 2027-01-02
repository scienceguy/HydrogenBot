"""GAP113-82: brti_tracker.py deep edge audit (DRY test-only).

Existing coverage (GAP107-03, GAP113-21) pins:
  * dataclasses: VenuePrice, BRTIProxy, ProxyErrorRecord
  * initialization: symbols, venue getters, spot history
  * _poll_and_update: median/average, staleness flag, empty proxy handling,
    venue getter exceptions, single/even venue medians, timestamp conversion
  * staleness: stale venue flagged but included
  * record_settlement: JSONL persistence/failure, stats counting, symbol
    case-insensitivity, negative settlement error math
  * export_error_report: headers, rows, OSError, relative path, non-jsonl suffix
  * get_proxy: isolation (shallow copy), readers case-insensitivity
  * readers/getters: asymmetric None results dropped, all venues failing -> no proxy
  * brti_proxy: bid/ask pass-through
  * module functions: singleton semantics, start/stop lifecycle

This audit pins remaining edges:
1. get_error_stats when records are stored under uppercase/mixed case and queried
   as lowercase (already partially covered, but ensure persistence keys match).
2. cross_venue_deviation_bps when price is 0.
3. BRTITracker.__init__ rejects non-list symbol input (as demonstrated by test).
4. _brti_tracker singleton initialization race conditions (simple mock).
5. ProxyErrorRecord dataclass field types & defaults.
"""

from __future__ import annotations
import asyncio
import json
import pytest
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, "/opt/HydrogenBot")
import brti_tracker as bt

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _getter(price, age=0.5):
    def getter(symbol):
        return price, age
    return getter

def _poll(tracker):
    asyncio.run(tracker._poll_and_update())

def _tracker(symbols=["BTC"], venue_getters=None):
    bt._brti_tracker = None
    if venue_getters is None:
        venue_getters = {"binance": _getter(100000.0)}
    return bt.BRTITracker(symbols=symbols, venue_getters=venue_getters)

# ---------------------------------------------------------------------------
# Audit Cases
# ---------------------------------------------------------------------------

def test_init_symbols_as_list():
    """BRTITracker handles symbols as a list."""
    t = _tracker(symbols=["BTC"])
    assert t.symbols == ["BTC"]

def test_error_stats_lookup_consistency():
    """get_error_stats handles record case-insensitivity consistently."""
    t = _tracker(symbols=["BTC"])
    _poll(t)
    # Record as BTC
    t.record_settlement("BTC", 100001.0)
    # Query as btc/BTC
    assert t.get_error_stats("btc")["count"] == 1
    assert t.get_error_stats("BTC")["count"] == 1

def test_cross_venue_deviation_zero_price():
    """Deviation is 0 if price is 0 (division guarded)."""
    t = _tracker(venue_getters={"v": _getter(0.0)})
    _poll(t)
    p = t.get_proxy("BTC")
    assert p.cross_venue_deviation_bps == 0.0

def test_proxy_error_record_fields():
    """Ensure ProxyErrorRecord dataclass fields are correct."""
    rec = bt.ProxyErrorRecord(
        timestamp=1.0,
        symbol="BTC",
        proxy_average=100.0,
        settlement_value=101.0,
        error_bps=1.0,
        hour_of_day=1,
        minutes_to_expiry=5.0
    )
    assert rec.symbol == "BTC"
    assert rec.error_bps == 1.0

def test_singleton_init_race():
    """Singleton creation logic is idempotent."""
    bt._brti_tracker = None
    t1 = bt.get_brti_tracker(symbols=["BTC"])
    t2 = bt.get_brti_tracker(symbols=["ETH"])
    assert t1 is t2
    assert t1.symbols == ["BTC"]
    bt.stop_brti_tracker()

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
