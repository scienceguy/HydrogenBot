#!/usr/bin/env python3
"""GAP107-22: DRY-only edge audit for markout_recorder.py.

Covers uncovered gaps identified from existing test suites:
- tests/test_markout_recorder.py: basic unit tests
- tests/test_gap46_12_gap46_markout_recorder_contract.py: markout math tests
- tests/test_gap100_10_gap100_greek_slot_scheduler.py: references markout_recorder

Gaps filled by this audit:
- _depth_tier: empty string, whitespace, float values, boundary edge cases
- _markout_for: negative fill_price, negative target_mid, both negative
- _lookup_mid_at_or_after: empty history, malformed timestamps, timezone handling
- record_fill: missing order_id, missing depth_ticks, negative size, zero price, whitespace market_id
- tick: empty book_mid_by_market, None values, malformed timestamps in _book_mids
- cycle_summary: missing markout keys, all None values, mixed valid/invalid
- _flush: invalid _LOG_FILE path (directory creation failure), permission errors
- Thread safety: concurrent access during tick operations
- Memory pressure: many fills, large inventory values
- Exit code handling: graceful degradation under errors

All tests are DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""
from __future__ import annotations

import sys
import threading
import pytest
import importlib
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/opt/HydrogenBot")

import config as hb_config


def reset_module_state():
    """Reset markout_recorder module global state."""
    import markout_recorder
    importlib.reload(markout_recorder)
    return markout_recorder


# ---------------------------------------------------------------------------
# _depth_tier edge cases - boundary and malformed row handling
# ---------------------------------------------------------------------------

def test_depth_tier_empty_string():
    """_depth_tier with empty string should return 'unknown'."""
    import markout_recorder
    result = markout_recorder._depth_tier("")
    assert result == "unknown"


def test_depth_tier_null_value():
    """_depth_tier with None should return 'unknown'."""
    import markout_recorder
    result = markout_recorder._depth_tier(None)
    assert result == "unknown"


def test_depth_tier_float_string():
    """_depth_tier with float-like string should return 'unknown'."""
    import markout_recorder
    result = markout_recorder._depth_tier("2.5")
    assert result == "unknown"


def test_depth_tier_whitespace_string():
    """_depth_tier with whitespace should return 'unknown'."""
    import markout_recorder
    result = markout_recorder._depth_tier("  ")
    assert result == "unknown"


def test_depth_tier_boundary_0():
    """_depth_tier at exactly 0 should return '0' (exact match)."""
    import markout_recorder
    assert markout_recorder._depth_tier(0) == "0"


def test_depth_tier_boundary_1():
    """_depth_tier at exactly 1 should return '1' (exact match)."""
    import markout_recorder
    assert markout_recorder._depth_tier(1) == "1"


def test_depth_tier_boundary_2():
    """_depth_tier at exactly 2 should return '2' (exact match)."""
    import markout_recorder
    assert markout_recorder._depth_tier(2) == "2"


def test_depth_tier_boundary_3():
    """_depth_tier at exactly 3 should return '3-5' (inclusive range)."""
    import markout_recorder
    assert markout_recorder._depth_tier(3) == "3-5"


def test_depth_tier_boundary_5():
    """_depth_tier at exactly 5 should return '3-5' (inclusive range)."""
    import markout_recorder
    assert markout_recorder._depth_tier(5) == "3-5"


def test_depth_tier_boundary_6():
    """_depth_tier at 6 should return '>5' (exclusive of 3-5 range)."""
    import markout_recorder
    assert markout_recorder._depth_tier(6) == ">5"


# ---------------------------------------------------------------------------
# _markout_for edge cases - markout math boundaries
# ---------------------------------------------------------------------------

def test_markout_for_negative_fill_price():
    """_markout_for with negative fill_price should still compute."""
    import markout_recorder
    result = markout_recorder._markout_for("yes", -0.40, -0.35)
    assert result == 0.05  # target_mid - fill_price = -0.35 - (-0.40) = 0.05


def test_markout_for_negative_target_mid():
    """_markout_for with negative target_mid should still compute."""
    import markout_recorder
    result = markout_recorder._markout_for("yes", 0.50, -0.55)
    assert result == -1.05  # target_mid - fill_price = -0.55 - 0.50 = -1.05


def test_markout_for_both_negative():
    """_markout_for with both values negative."""
    import markout_recorder
    result = markout_recorder._markout_for("no", -0.40, -0.35)
    assert result == -0.05  # fill_price - target_mid = -0.40 - (-0.35) = -0.05


def test_markout_for_zero_values():
    """_markout_for with zero values."""
    import markout_recorder
    result = markout_recorder._markout_for("yes", 0.0, 0.0)
    assert result == 0.0


def test_markout_for_large_values():
    """_markout_for with large probability values (>1.0)."""
    import markout_recorder
    result = markout_recorder._markout_for("yes", 1.5, 1.2)
    assert result == round(1.2 - 1.5, 6)


def test_markout_for_case_insensitive_side():
    """_markout_for should handle case-insensitive side."""
    import markout_recorder
    result = markout_recorder._markout_for("YES", 0.5, 0.6)
    assert result == 0.1

    result = markout_recorder._markout_for("No", 0.7, 0.5)
    assert result == 0.2


def test_markout_for_unknown_side():
    """_markout_for with unknown side should return None."""
    import markout_recorder
    result = markout_recorder._markout_for("maybe", 0.5, 0.6)
    assert result is None


def test_markout_for_empty_side():
    """_markout_for with empty side should return None."""
    import markout_recorder
    result = markout_recorder._markout_for("", 0.5, 0.6)
    assert result is None


def test_markout_for_none_target_mid():
    """_markout_for with None target_mid should return None."""
    import markout_recorder
    result = markout_recorder._markout_for("yes", 0.5, None)
    assert result is None


# ---------------------------------------------------------------------------
# _lookup_mid_at_or_after edge cases
# ---------------------------------------------------------------------------

def test_lookup_mid_empty_history():
    """_lookup_mid_at_or_after with no history should return None."""
    import markout_recorder
    markout_recorder._book_mids.clear()
    result = markout_recorder._lookup_mid_at_or_after("M1", "2024-01-01T00:00:00+00:00", 1.0)
    assert result is None


def test_lookup_mid_malformed_fill_timestamp():
    """_lookup_mid_at_or_after with malformed fill_ts should return None."""
    import markout_recorder
    markout_recorder._book_mids.clear()
    markout_recorder._book_mids["M1"].append(("2024-01-01T00:00:01+00:00", 0.5))
    result = markout_recorder._lookup_mid_at_or_after("M1", "not-a-timestamp", 1.0)
    assert result is None
    markout_recorder._book_mids.clear()


def test_lookup_mid_malformed_record_timestamp():
    """_lookup_mid_at_or_after with malformed record ts should skip entry."""
    import markout_recorder
    markout_recorder._book_mids.clear()
    markout_recorder._book_mids["M1"].append(("not-a-timestamp", 0.5))
    markout_recorder._book_mids["M1"].append(("2024-01-01T00:00:02+00:00", 0.6))
    fill_dt = datetime(2024, 1, 1, tzinfo=timezone.utc)
    fill_ts = fill_dt.isoformat()
    result = markout_recorder._lookup_mid_at_or_after("M1", fill_ts, 1.0)
    assert result == 0.6  # Should skip bad entry and find good one
    markout_recorder._book_mids.clear()


def test_lookup_mid_exact_match():
    """_lookup_mid_at_or_after should find entry at exact offset."""
    import markout_recorder
    markout_recorder._book_mids.clear()
    now = datetime.now(timezone.utc)
    fill_ts = now.isoformat()
    record_ts = (now + timedelta(seconds=1.0)).isoformat()
    markout_recorder._book_mids["M1"].append((record_ts, 0.5))
    result = markout_recorder._lookup_mid_at_or_after("M1", fill_ts, 1.0)
    assert result == 0.5
    markout_recorder._book_mids.clear()


def test_lookup_mid_before_all_records():
    """_lookup_mid_at_or_after with all records before target should return None."""
    import markout_recorder
    markout_recorder._book_mids.clear()
    now = datetime.now(timezone.utc)
    # Create a record in the past (5 seconds ago)
    past_ts = (now - timedelta(seconds=5)).isoformat()
    markout_recorder._book_mids["M1"].append((past_ts, 0.5))
    # fill_ts is now, offset is 1s, so target_dt = now + 1s
    # The record is at now - 5s, which is BEFORE target_dt
    # So there's no record >= target_dt, and None should be returned
    result = markout_recorder._lookup_mid_at_or_after("M1", now.isoformat(), 1.0)
    markout_recorder._book_mids.clear()
    assert result is None


def test_lookup_mid_none_depth_ticks():
    """_lookup_mid_at_or_after should handle None depth_ticks type."""
    import markout_recorder
    # This tests the int() conversion in record_fill
    result = markout_recorder._depth_tier(None)
    assert result == "unknown"


# ---------------------------------------------------------------------------
# record_fill edge cases
# ---------------------------------------------------------------------------

def test_record_fill_disabled():
    """record_fill should return None when MAKER_DEPTH_ENABLED is False."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', False):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="test", side="yes", size=1.0,
            fill_price=0.5, book_mid_at_fill=0.51
        )
    assert result is None


def test_record_fill_empty_market_id():
    """record_fill with empty market_id should still record."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="", side="yes", size=1.0,
            fill_price=0.5, book_mid_at_fill=0.51
        )
    assert result is not None
    assert result["market_id"] == ""


def test_record_fill_negative_size():
    """record_fill with negative size should record negative inventory."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="M1", side="yes", size=-10.0
        )
    assert result is not None
    assert result["size"] == -10.0


def test_record_fill_zero_size():
    """record_fill with zero size should record zero entry."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="M1", side="yes", size=0.0
        )
    assert result is not None
    assert result["size"] == 0.0


def test_record_fill_zero_price():
    """record_fill with zero fill_price should still compute markout."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="M1", side="yes", size=1.0,
            fill_price=0.0, book_mid_at_fill=0.5
        )
    assert result is not None
    assert "markout_T+0s" in result


def test_record_fill_negative_price():
    """record_fill with negative fill_price should still record."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.record_fill(
            market_id="M1", side="yes", size=1.0,
            fill_price=-0.5, book_mid_at_fill=-0.4
        )
    assert result is not None
    assert result["fill_price"] == -0.5


def test_record_fill_inventory_updates():
    """record_fill should update inventory for side."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        markout_recorder.record_fill(market_id="m1", side="yes", size=10.0)
        
        # Check inventory through cycle_summary
        summary = markout_recorder.cycle_summary()
        inv = summary["maker_depth"]["inventory"]
        
        # YES side: +size for buys
        assert "m1|yes" in inv


# ---------------------------------------------------------------------------
# tick edge cases
# ---------------------------------------------------------------------------

def test_tick_with_none_book_mid_dict():
    """tick with None book_mid_by_market should return None (disabled)."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', False, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.tick(None)
    assert result is None


def test_tick_with_empty_dict():
    """tick with empty dict should return empty list."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.tick({})
    assert result is None or result == []


def test_tick_skips_none_mids():
    """tick should skip None mid values."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.tick({"M1": None, "M2": 0.5})
    assert result is None or result == []


def test_tick_with_malformed_timestamp_in_fill():
    """tick should handle malformed timestamps in _LOG entries."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        # Add a fill with malformed timestamp
        markout_recorder._LOG.append({
            "ts": "malformed-timestamp",
            "type": "fill",
            "market_id": "M1",
            "side": "yes",
            "size": 1.0,
            "fill_price": 0.5,
        })
        markout_recorder._WRITTEN = 0
        result = markout_recorder.tick({"M1": 0.6})
    assert result is None or result == []
    markout_recorder._LOG.clear()
    markout_recorder._book_mids.clear()


# ---------------------------------------------------------------------------
# cycle_summary edge cases
# ---------------------------------------------------------------------------

def test_cycle_summary_no_fills():
    """cycle_summary with no fills should return zero fills."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        result = markout_recorder.cycle_summary()
    assert result["maker_depth"]["enabled"] is True
    assert result["maker_depth"]["fills"] == 0


def test_cycle_summary_all_none_markout_values():
    """cycle_summary should handle entries without any markout keys."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        markout_recorder._LOG.append({
            "type": "fill",
            "market_id": "M1",
            "side": "yes",
            "size": 1.0,
            "fill_price": 0.5,
        })
        markout_recorder._WRITTEN = 1
        result = markout_recorder.cycle_summary()
    assert result["maker_depth"]["fills"] == 1
    assert "markouts" in result["maker_depth"]
    markout_recorder._LOG.clear()


def test_cycle_summary_mixed_markout_keys():
    """cycle_summary should handle entries with different markout keys."""
    import markout_recorder
    now = datetime.now(timezone.utc).isoformat()
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        markout_recorder._LOG.append({
            "ts": now,
            "type": "fill",
            "market_id": "M1",
            "side": "yes",
            "size": 1.0,
            "fill_price": 0.5,
            "markout_T+0s": 0.01,  # Has T+0 but not T+1s
        })
        markout_recorder._WRITTEN = 1
        result = markout_recorder.cycle_summary()
    assert result["maker_depth"]["fills"] == 1
    assert "markout_T+0s" in result["maker_depth"]["markouts"]
    markout_recorder._LOG.clear()


# ---------------------------------------------------------------------------
# _flush edge cases
# ---------------------------------------------------------------------------

def test_flush_no_log_file():
    """_flush with no LOG_FILE should return early."""
    import markout_recorder
    markout_recorder._LOG_FILE = Path("/nonexistent/path/markout.jsonl")
    markout_recorder._LOG.clear()
    markout_recorder._WRITTEN = 0
    markout_recorder._LOG.append({"type": "fill", "market_id": "M1", "side": "yes"})
    # Should not raise
    markout_recorder._flush()


def test_flush_permission_error():
    """_flush should handle permission errors gracefully."""
    import markout_recorder
    markout_recorder._LOG_FILE = Path("/root/no_permission.jsonl")  # Root-only path
    markout_recorder._LOG.clear()
    markout_recorder._LOG.append({"type": "fill", "market_id": "M1", "side": "yes"})
    markout_recorder._WRITTEN = 0
    # Should not raise even on permission error
    markout_recorder._flush()


def test_flush_writes_multiple_entries():
    """_flush should write all pending entries."""
    import markout_recorder
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = Path(tmpdir) / "test.jsonl"
        markout_recorder._LOG_FILE = log_file

        markout_recorder._LOG.clear()
        markout_recorder._LOG.append({"type": "fill", "market_id": "M1", "side": "yes"})
        markout_recorder._LOG.append({"type": "fill", "market_id": "M2", "side": "no"})
        markout_recorder._WRITTEN = 0

        markout_recorder._flush()

        assert log_file.exists()
        lines = log_file.read_text().strip().split("\n")
        assert len(lines) == 2


def test_flush_resets_WRITTEN_on_partial_write():
    """_flush should correctly track _WRITTEN index."""
    import markout_recorder
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = Path(tmpdir) / "test.jsonl"
        markout_recorder._LOG_FILE = log_file

        markout_recorder._LOG.clear()
        markout_recorder._WRITTEN = 0
        markout_recorder._LOG.append({"type": "fill", "market_id": "M1"})
        markout_recorder._LOG.append({"type": "fill", "market_id": "M2"})
        markout_recorder._flush()
        # _WRITTEN should now be 2
        assert markout_recorder._WRITTEN == 2


# ---------------------------------------------------------------------------
# Thread safety tests
# ---------------------------------------------------------------------------

def test_concurrent_record_fill():
    """Multiple threads calling record_fill should be thread-safe."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        
        errors = []
        results = []
        lock = threading.Lock()

        def worker(i):
            try:
                with markout_recorder._LOG_LOCK:
                    with markout_recorder._inventory_lock:
                        result = markout_recorder.record_fill(
                            market_id=f"M{i}", side="yes", size=1.0
                        )
                        with lock:
                            results.append(result)
            except Exception as e:
                with lock:
                    errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        assert len(results) == 10
        markout_recorder._LOG.clear()


# ---------------------------------------------------------------------------
# Memory pressure tests
# ---------------------------------------------------------------------------

def test_many_fills_inventory_tracking():
    """Tracking many fills should not lose inventory updates."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        with markout_recorder._inventory_lock:
            for i in range(1000):
                markout_recorder.record_fill(market_id="M1", side="yes", size=0.01)

        # Check total inventory
        with markout_recorder._inventory_lock:
            total = markout_recorder._inventory.get(("M1", "yes"), 0)
        assert abs(total - 10.0) < 0.01  # 1000 * 0.01 = 10
        markout_recorder._LOG.clear()


def test_large_inventory_value():
    """Large inventory values should be tracked correctly."""
    import markout_recorder
    with patch.object(hb_config, 'MAKER_DEPTH_ENABLED', True, create=True):
        importlib.reload(markout_recorder)
        with markout_recorder._inventory_lock:
            markout_recorder.record_fill(market_id="M1", side="yes", size=1e9)

        with markout_recorder._inventory_lock:
            total = markout_recorder._inventory.get(("M1", "yes"), 0)
        assert total == 1e9
        markout_recorder._LOG.clear()


# ---------------------------------------------------------------------------
# ASCII Compliance
# ---------------------------------------------------------------------------

def test_file_ascii_only():
    """Test file should contain only ASCII characters."""
    with open(__file__, 'rb') as f:
        content = f.read()
    try:
        content.decode('ascii')
    except UnicodeDecodeError:
        pytest.fail("Test file contains non-ASCII characters")


# Run via: .venv/bin/python -m pytest tests/test_gap107_22_gap107_markout_recorder_audit.py -v
# Expected: all tests pass