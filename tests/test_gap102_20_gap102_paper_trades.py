#!/usr/bin/env python3
"""GAP102-20 DRY-only extended audit: tests/test_gap102_20_gap102_paper_trades.py

Tests for scripts/paper_trades.py: verify public symbols and edge behavior.

Target scope: scripts/paper_trades.py
Locked path: tests/test_gap102_20_gap102_paper_trades.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import scripts.paper_trades as pt


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def sample_row():
    """Sample row for testing."""
    return {
        "event": "KXBTC15M-26NOV15-AB",
        "ts": "2026-11-15T21:00:00Z",
        "minutes_left": 5.0,
        "fair": 0.5234,
        "strike": 0.50,
        "sigma_min": 0.15,
        "kalshi_bid": 0.51,
        "kalshi_ask": 0.52,
        "kalshi": 0.515,
        "poly_bid": None,
        "poly_ask": None,
        "poly": None,
        "asset": "BTC",
    }


# ============================================================================
# minutes_elapsed tests
# ============================================================================

class TestMinutesElapsed:
    """Tests for minutes_elapsed()."""

    def test_zero_minutes_left(self):
        """Returns 15 for 0 minutes left."""
        result = pt.minutes_elapsed(0)
        assert result == 15

    def test_full_window(self):
        """Returns 0 for 15 minutes left."""
        result = pt.minutes_elapsed(15)
        assert result == 0

    def test_mid_window(self):
        """Returns correct value for mid-window minutes left."""
        result = pt.minutes_elapsed(7.5)
        assert result == 8  # rounds

    def test_handles_float_input(self):
        """Handles float input correctly."""
        result = pt.minutes_elapsed(5.5)
        assert result == 10  # rounds(15 - 5.5) = 9.5 -> 10

    def test_handles_negative_input(self):
        """Handles negative input (edge case)."""
        result = pt.minutes_elapsed(-1)
        assert result == 16  # rounds(15 - (-1)) = 16


# ============================================================================
# load_index_ticks tests
# ============================================================================

class TestLoadIndexTicks:
    """Tests for load_index_ticks()."""

    def test_loads_json_lines(self, tmp_path):
        """Loads JSON lines into dict keyed by asset."""
        file_path = tmp_path / "index.jsonl"
        with open(file_path, "w") as f:
            f.write('{"asset": "BTC", "time": 1699900000000, "value": 40000.0}\n')
            f.write('{"asset": "ETH", "time": 1699900100000, "value": 3000.0}\n')
        
        result = pt.load_index_ticks(str(file_path))
        assert "BTC" in result
        assert "ETH" in result
        assert len(result["BTC"]) == 1
        assert len(result["ETH"]) == 1

    def test_groups_by_asset(self, tmp_path):
        """Groups multiple ticks by asset."""
        file_path = tmp_path / "index.jsonl"
        with open(file_path, "w") as f:
            f.write('{"asset": "BTC", "time": 1699900000000, "value": 40000.0}\n')
            f.write('{"asset": "BTC", "time": 1699900100000, "value": 40010.0}\n')
        
        result = pt.load_index_ticks(str(file_path))
        assert len(result["BTC"]) == 2

    def test_handles_missing_asset(self, tmp_path):
        """Missing asset goes to 'default' key."""
        file_path = tmp_path / "index.jsonl"
        with open(file_path, "w") as f:
            f.write('{"time": 1699900000000, "value": 40000.0}\n')
        
        result = pt.load_index_ticks(str(file_path))
        assert "default" in result
        assert len(result["default"]) == 1

    def test_handles_empty_file(self, tmp_path):
        """Returns empty dict for empty file."""
        file_path = tmp_path / "index.jsonl"
        file_path.write_text("")
        
        result = pt.load_index_ticks(str(file_path))
        assert result == {}

    def test_sorts_ticks(self, tmp_path):
        """Sorts ticks by time."""
        file_path = tmp_path / "index.jsonl"
        with open(file_path, "w") as f:
            f.write('{"asset": "BTC", "time": 1699900100000, "value": 40010.0}\n')
            f.write('{"asset": "BTC", "time": 1699900000000, "value": 40000.0}\n')
        
        result = pt.load_index_ticks(str(file_path))
        # Should be sorted by time
        assert result["BTC"][0][0] < result["BTC"][1][0]


# ============================================================================
# index_spot_at tests
# ============================================================================

class TestIndexSpotAt:
    """Tests for index_spot_at()."""

    def test_returns_exact_match(self):
        """Returns value when timestamp matches exactly."""
        ticks = {"BTC": [(100.0, 40000.0), (200.0, 40100.0)]}
        result = pt.index_spot_at(ticks, "BTC", 100.0)
        assert result == 40000.0

    def test_returns_nearest_before_within_tolerance(self):
        """Returns nearest timestamp value within tolerance."""
        ticks = {"BTC": [(100.0, 40000.0), (200.0, 40100.0)]}
        result = pt.index_spot_at(ticks, "BTC", 140.0, tol=45.0)
        assert result == 40000.0  # 40s from 100, within tol 45s

    def test_returns_nearest_after_within_tolerance(self):
        """Returns nearest timestamp when query is after."""
        ticks = {"BTC": [(100.0, 40000.0), (200.0, 40100.0)]}
        result = pt.index_spot_at(ticks, "BTC", 160.0, tol=45.0)
        assert result == 40100.0  # 40s from 200, within tol 45s

    def test_returns_none_outside_tolerance(self):
        """Returns None when outside tolerance."""
        ticks = {"BTC": [(100.0, 40000.0)]}
        result = pt.index_spot_at(ticks, "BTC", 200.0, tol=45.0)
        assert result is None  # 100s away, default tol 45s

    def test_returns_value_within_tolerance(self):
        """Returns value within tolerance."""
        ticks = {"BTC": [(100.0, 40000.0)]}
        result = pt.index_spot_at(ticks, "BTC", 140.0, tol=45.0)
        assert result == 40000.0  # 40s away, tol 45s

    def test_handles_missing_asset(self):
        """Returns None for missing asset."""
        ticks = {"ETH": [(100.0, 3000.0)]}
        result = pt.index_spot_at(ticks, "BTC", 100.0)
        assert result is None

    def test_handles_missing_default_asset(self):
        """Falls back to 'default' key."""
        ticks = {"default": [(100.0, 40000.0)]}
        result = pt.index_spot_at(ticks, "BTC", 100.0)
        assert result == 40000.0

    def test_handles_empty_ticks(self):
        """Returns None for empty ticks dict."""
        result = pt.index_spot_at({}, "BTC", 100.0)
        assert result is None

    def test_handles_empty_array(self):
        """Returns None for empty ticks array."""
        ticks = {"BTC": []}
        result = pt.index_spot_at(ticks, "BTC", 100.0)
        assert result is None


# ============================================================================
# row_fair tests
# ============================================================================

class TestRowFair:
    """Tests for row_fair()."""

    def test_returns_feed_value_when_no_index(self, sample_row):
        """Returns feed fair value when index is None."""
        result, source = pt.row_fair(sample_row, index=None)
        assert result == 0.5234
        assert source == "feed"

    def test_returns_feed_when_no_index_price(self, sample_row):
        """Returns feed when index price not available."""
        ticks = {"BTC": []}  # empty ticks
        result, source = pt.row_fair(sample_row, index=ticks)
        assert result == 0.5234
        assert source == "feed"


# ============================================================================
# row_ts tests
# ============================================================================

class TestRowTs:
    """Tests for row_ts()."""

    def test_parses_iso_timestamp(self, sample_row):
        """Parses ISO timestamp with Z suffix."""
        result = pt.row_ts(sample_row)
        expected = datetime(2026, 11, 15, 21, 0, 0).timestamp()
        assert result == expected

    def test_returns_unix_timestamp(self, sample_row):
        """Returns float timestamp."""
        result = pt.row_ts(sample_row)
        assert isinstance(result, float)


# ============================================================================
# quote tests
# ============================================================================

class TestQuote:
    """Tests for quote()."""

    def test_returns_bid_ask_mid(self):
        """Returns (bid, ask, mid) tuple."""
        row = {"kalshi_bid": 0.51, "kalshi_ask": 0.52, "kalshi": 0.515}
        result = pt.quote(row, "kalshi")
        assert result == (0.51, 0.52, 0.515)

    def test_returns_none_for_missing_bid(self):
        """Returns None when bid is missing."""
        row = {"kalshi_ask": 0.52, "kalshi": 0.515}
        result = pt.quote(row, "kalshi")
        assert result is None

    def test_returns_none_for_missing_ask(self):
        """Returns None when ask is missing."""
        row = {"kalshi_bid": 0.51, "kalshi": 0.515}
        result = pt.quote(row, "kalshi")
        assert result is None

    def test_returns_none_for_missing_mid(self):
        """Returns None when mid is missing."""
        row = {"kalshi_bid": 0.51, "kalshi_ask": 0.52}
        result = pt.quote(row, "kalshi")
        assert result is None

    def test_handles_none_values(self):
        """Handles None values in bid/ask/mid."""
        row = {"kalshi_bid": None, "kalshi_ask": 0.52, "kalshi": 0.515}
        result = pt.quote(row, "kalshi")
        assert result is None

    def test_handles_missing_venue_key(self):
        """Returns None when venue key is missing."""
        row = {"bid": 0.51, "ask": 0.52, "kalshi": 0.515}
        result = pt.quote(row, "poly")
        assert result is None


# ============================================================================
# Module constants tests
# ============================================================================

class TestModuleConstants:
    """Tests for module-level constants."""

    def test_max_spread_defined(self):
        """MAX_SPREAD is defined."""
        assert hasattr(pt, "MAX_SPREAD")
        assert pt.MAX_SPREAD == 0.08

    def test_max_spread_value(self):
        """MAX_SPREAD has correct value."""
        assert pt.MAX_SPREAD > 0


# ============================================================================
# Entry point tests
# ============================================================================

class TestMain:
    """Tests for main() entry point."""

    def test_missing_file_argument_exits(self):
        """main() without --file argument exits."""
        import sys
        with pytest.raises(SystemExit):
            with patch.object(sys, "argv", ["paper_trades"]):
                pt.main()

    def test_mode_validation(self):
        """Only accepts valid mode values."""
        import sys
        with pytest.raises(SystemExit):
            with patch.object(sys, "argv", ["paper_trades", "--file", "/dev/null", "--mode", "invalid"]):
                pt.main()

    def test_venue_validation(self):
        """Only accepts kalshi or poly."""
        import sys
        with pytest.raises(SystemExit):
            with patch.object(sys, "argv", ["paper_trades", "--file", "/dev/null", "--venue", "invalid"]):
                pt.main()

    def test_settle_validation(self):
        """Only accepts api or none."""
        import sys
        with pytest.raises(SystemExit):
            with patch.object(sys, "argv", ["paper_trades", "--file", "/dev/null", "--settle", "invalid"]):
                pt.main()


# ============================================================================
# Edge case tests
# ============================================================================

class TestEdgeCases:
    """Edge case tests."""

    def test_quote_with_zero_mid(self):
        """Handles zero mid price."""
        row = {"kalshi_bid": 0.0, "kalshi_ask": 0.0, "kalshi": 0.0}
        result = pt.quote(row, "kalshi")
        assert result == (0.0, 0.0, 0.0)

    def test_row_ts_handles_microseconds(self):
        """Handles timestamps with microseconds."""
        row = {"ts": "2026-11-15T21:00:00.123456Z"}
        result = pt.row_ts(row)
        assert isinstance(result, float)

    def test_index_spot_at_uses_tolerance(self):
        """Tolerance parameter affects result."""
        ticks = {"BTC": [(100.0, 40000.0)]}
        # Within tolerance
        result1 = pt.index_spot_at(ticks, "BTC", 140.0, tol=45.0)
        assert result1 == 40000.0
        # Outside tolerance
        result2 = pt.index_spot_at(ticks, "BTC", 146.0, tol=45.0)
        assert result2 is None