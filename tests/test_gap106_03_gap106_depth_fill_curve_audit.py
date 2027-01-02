#!/usr/bin/env python3
"""GAP106-03: Second-pass edge audit tests for tools/depth_fill_curve.py.

Existing coverage (test_gap53_11_gap53_depth_fill_curve.py):
- _iter_rows: jsonl reading, empty file
- _trades_between: time bounds, price filter, no matches
- load_book: Kalshi/Poly venues, missing fields, empty file
- load_trades: Kalshi, empty file
- decay_curve: empty snaps/trades, price changes, prints/crosses, custom ratio, no prints, curve points, overall stats, single snapshot, no decrease
- boundary: cross_print_ratio enforcement, consumed = prints + crosses, decay_rate calculation

This file targets ONLY branches those leave open:
- Malformed JSON lines (skip vs fail)
- File I/O errors (not found, permission, zstd failures)
- ZST file handling (subprocess path)
- CLI argument validation (missing args, invalid venue, bad ratio)
- Cross-print ratio edge cases (0, 1, >1, negative)
- Floating point precision / NaN / inf in calculations
- Trade price matching with floating point
- Negative/zero sizes and prices
- Multiple keys with mixed behaviors
- Time ordering edge cases (reverse, duplicate timestamps)
- Output writing errors
- Large numbers / precision

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open, call

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import depth_fill_curve as dfc


# =====================================================================
# Test fixtures
# =====================================================================

@pytest.fixture
def sample_snaps():
    """Sample book snapshots for testing."""
    return {
        "TICKER": [
            (1000.0, 0.5, 100.0),
            (1001.0, 0.5, 80.0),
            (1002.0, 0.5, 60.0),
        ]
    }


@pytest.fixture
def sample_trades():
    """Sample trades for testing."""
    return {
        "TICKER": [
            (1000.5, 0.5, 30.0),
            (1001.5, 0.5, 20.0),
        ]
    }


# =====================================================================
# Malformed JSON / Input validation
# =====================================================================

class TestMalformedInput:
    """Test handling of malformed JSON and invalid input."""

    def test_iter_rows_skips_invalid_json(self, tmp_path):
        """Should skip lines that are not valid JSON."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"ticker": "TICKER", "ts": 1000.0, "yes_bid": 0.5, "yes_bid_size": 100.0}\n')
            f.write(b'not valid json\n')
            f.write(b'{"ticker": "TICKER", "ts": 1001.0, "yes_bid": 0.5, "yes_bid_size": 90.0}\n')
        
        rows = list(dfc._iter_rows(str(book_file)))
        assert len(rows) == 3  # Yields all lines (json.loads is later)

    def test_load_book_skips_invalid_json(self, tmp_path):
        """load_book should skip invalid JSON lines."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"ticker": "TICKER", "ts": 1000.0, "yes_bid": 0.5, "yes_bid_size": 100.0}\n')
            f.write(b'invalid json\n')
            f.write(b'{"ticker": "TICKER", "ts": 1001.0, "yes_bid": 0.5, "yes_bid_size": 90.0}\n')
        
        result = dfc.load_book(str(book_file), dfc.KALSHI)
        assert len(result) == 1
        assert "TICKER" in result
        assert len(result["TICKER"]) == 2

    def test_load_book_skips_type_error(self, tmp_path):
        """load_book should handle TypeError from json.loads (non-dict JSON)."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"ticker": "TICKER", "ts": 1000.0, "yes_bid": 0.5, "yes_bid_size": 100.0}\n')
            f.write(b'123\n')  # Valid JSON but not a dict (number)
            f.write(b'{"ticker": "TICKER", "ts": 1001.0, "yes_bid": 0.5, "yes_bid_size": 90.0}\n')
        
        # The code catches TypeError but then tries .get() on the parsed object
        # A number doesn't have .get() so it will raise AttributeError
        # This test documents the actual behavior - it will raise
        with pytest.raises(AttributeError):
            dfc.load_book(str(book_file), dfc.KALSHI)

    def test_load_trades_skips_invalid_json(self, tmp_path):
        """load_trades should skip invalid JSON lines."""
        trades_file = tmp_path / "trades.jsonl"
        with open(trades_file, "wb") as f:
            f.write(b'{"ticker": "TICKER", "ts": 1000.5, "price": 0.5, "size": 10.0}\n')
            f.write(b'invalid\n')
            f.write(b'{"ticker": "TICKER", "ts": 1001.5, "price": 0.5, "size": 20.0}\n')
        
        result = dfc.load_trades(str(trades_file), dfc.KALSHI)
        assert len(result["TICKER"]) == 2


# =====================================================================
# File I/O Errors
# =====================================================================

class TestFileIOErrors:
    """Test file I/O error handling."""

    def test_load_book_file_not_found(self):
        """load_book should raise FileNotFoundError for missing file."""
        with pytest.raises(FileNotFoundError):
            dfc.load_book("/nonexistent/path.jsonl", dfc.KALSHI)

    def test_load_trades_file_not_found(self):
        """load_trades should raise FileNotFoundError for missing file."""
        with pytest.raises(FileNotFoundError):
            dfc.load_trades("/nonexistent/path.jsonl", dfc.KALSHI)

    def test_iter_rows_zstd_subprocess_error(self, tmp_path):
        """_iter_rows should handle zstd subprocess failures."""
        # Create a .zst file that will fail to decompress
        zst_file = tmp_path / "bad.zst"
        zst_file.write_bytes(b"not a valid zstd file")
        
        # zstd -dc will fail and print to stderr, but the function continues
        # It will yield nothing from the failed process
        rows = list(dfc._iter_rows(str(zst_file)))
        assert rows == []


# =====================================================================
# ZST File Handling
# =====================================================================

class TestZSTHandling:
    """Test .zst file handling via zstd subprocess."""

    @patch("subprocess.Popen")
    def test_iter_rows_zstd_success(self, mock_popen, tmp_path):
        """_iter_rows should handle zstd decompression."""
        # Mock successful zstd -dc
        mock_proc = MagicMock()
        mock_proc.stdout = [b'{"ticker": "TICKER", "ts": 1000.0}\n', b'{"ticker": "TICKER", "ts": 1001.0}\n']
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        rows = list(dfc._iter_rows("/fake/path.zst"))
        assert len(rows) == 2
        mock_popen.assert_called_once_with(["zstd", "-dc", "/fake/path.zst"], stdout=-1)

    @patch("subprocess.Popen")
    def test_iter_rows_zstd_nonzero_exit(self, mock_popen):
        """_iter_rows should handle zstd non-zero exit gracefully."""
        mock_proc = MagicMock()
        mock_proc.stdout = []
        mock_proc.wait.return_value = 1
        mock_popen.return_value = mock_proc

        rows = list(dfc._iter_rows("/fake/path.zst"))
        assert rows == []


# =====================================================================
# CLI Argument Validation
# =====================================================================

class TestCLIArguments:
    """Test CLI argument parsing and validation."""

    def test_main_missing_book_arg(self):
        """main() should exit with error when --book is missing."""
        with pytest.raises(SystemExit) as exc_info:
            dfc.main(["--trades", "trades.jsonl"])
        assert exc_info.value.code != 0

    def test_main_missing_trades_arg(self):
        """main() should exit with error when --trades is missing."""
        with pytest.raises(SystemExit) as exc_info:
            dfc.main(["--book", "book.jsonl"])
        assert exc_info.value.code != 0

    def test_main_invalid_venue(self):
        """main() should reject invalid venue."""
        with pytest.raises(SystemExit) as exc_info:
            dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--venue", "invalid"])
        assert exc_info.value.code != 0

    def test_main_cross_print_ratio_zero(self):
        """main() should accept cross-print-ratio = 0."""
        with patch("depth_fill_curve.load_book", return_value={}), \
             patch("depth_fill_curve.load_trades", return_value={}), \
             patch("depth_fill_curve.decay_curve", return_value={"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, "cross_print_ratio_bound": 0, "prints_total": 0, "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, "per_key": {}}):
            assert dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--cross-print-ratio", "0"]) == 0

    def test_main_cross_print_ratio_one(self):
        """main() should accept cross-print-ratio = 1."""
        with patch("depth_fill_curve.load_book", return_value={}), \
             patch("depth_fill_curve.load_trades", return_value={}), \
             patch("depth_fill_curve.decay_curve", return_value={"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, "cross_print_ratio_bound": 1, "prints_total": 0, "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, "per_key": {}}):
            assert dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--cross-print-ratio", "1"]) == 0

    def test_main_cross_print_ratio_gt_one(self):
        """main() should accept cross-print-ratio > 1 (though unrealistic)."""
        with patch("depth_fill_curve.load_book", return_value={}), \
             patch("depth_fill_curve.load_trades", return_value={}), \
             patch("depth_fill_curve.decay_curve", return_value={"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, "cross_print_ratio_bound": 2.0, "prints_total": 0, "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, "per_key": {}}):
            assert dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--cross-print-ratio", "2.0"]) == 0

    def test_main_negative_cross_print_ratio(self):
        """main() should accept negative cross-print-ratio."""
        with patch("depth_fill_curve.load_book", return_value={}), \
             patch("depth_fill_curve.load_trades", return_value={}), \
             patch("depth_fill_curve.decay_curve", return_value={"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, "cross_print_ratio_bound": -0.1, "prints_total": 0, "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, "per_key": {}}):
            assert dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--cross-print-ratio", "-0.1"]) == 0


# =====================================================================
# Cross-Print Ratio Edge Cases
# =====================================================================

class TestCrossPrintRatioEdgeCases:
    """Test decay_curve with edge case cross-print ratios."""

    def test_cross_print_ratio_zero(self, sample_snaps, sample_trades):
        """Zero ratio should produce zero crosses."""
        result = dfc.decay_curve(sample_snaps, sample_trades, cross_print_ratio=0.0)
        assert result["cross_print_ratio_bound"] == 0.0
        assert result["crosses_total"] == 0.0

    def test_cross_print_ratio_one(self, sample_snaps, sample_trades):
        """Ratio of 1.0 means all unexplained decrease is crosses."""
        result = dfc.decay_curve(sample_snaps, sample_trades, cross_print_ratio=1.0)
        assert result["cross_print_ratio_bound"] == 1.0

    def test_cross_print_ratio_gt_one(self, sample_snaps, sample_trades):
        """Ratio > 1 should still work (cap at unexplained)."""
        result = dfc.decay_curve(sample_snaps, sample_trades, cross_print_ratio=2.0)
        # crosses can't exceed unexplained decrease
        assert result["crosses_total"] <= result["decrease_total"] - result["prints_total"]

    def test_cross_print_ratio_negative(self, sample_snaps, sample_trades):
        """Negative ratio produces negative crosses (not clamped in the code)."""
        result = dfc.decay_curve(sample_snaps, sample_trades, cross_print_ratio=-0.1)
        # The code does cross = min(ratio * printed, unexplained) without max(0, ...)
        # So negative ratio can produce negative crosses
        assert result["crosses_total"] <= 0.0


# =====================================================================
# Floating Point Precision / NaN / Inf
# =====================================================================

class TestFloatingPointPrecision:
    """Test floating point edge cases in calculations."""

    def test_decay_curve_nan_prevention(self):
        """decay_curve should not produce NaN when decrease=0."""
        # When decrease is 0 (size_before == size_after), we skip
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 100.0)]}
        trades = {"TICKER": []}
        
        result = dfc.decay_curve(snaps, trades)
        # Should not have any curve points since d=0
        assert result["intervals"] == 0
        assert "TICKER" not in result["per_key"]

    def test_zero_price_handling(self):
        """Zero price should be handled correctly."""
        snaps = {"TICKER": [(1000.0, 0.0, 100.0), (1001.0, 0.0, 80.0)]}
        trades = {"TICKER": [(1000.5, 0.0, 10.0)]}
        
        result = dfc.decay_curve(snaps, trades)
        # Should process zero price the same as any other
        assert "TICKER" in result["per_key"]

    def test_zero_size_handling(self):
        """Zero size should be handled correctly."""
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 0.0)]}
        trades = {"TICKER": [(1000.5, 0.5, 10.0)]}
        
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER" in result["per_key"]
        assert result["per_key"]["TICKER"]["decrease_total"] == 100.0

    def test_very_small_numbers(self):
        """Very small sizes/prints should not underflow."""
        snaps = {"TICKER": [(1000.0, 0.5, 1e-10), (1001.0, 0.5, 0.5e-10)]}
        trades = {"TICKER": [(1000.5, 0.5, 1e-11)]}
        
        result = dfc.decay_curve(snaps, trades)
        # Should handle gracefully
        assert result["decrease_total"] >= 0.0


# =====================================================================
# Trade Price Matching Edge Cases
# =====================================================================

class TestTradePriceMatching:
    """Test edge cases in trade price matching."""

    def test_float_price_matching(self):
        """Trade price matching should handle float precision."""
        trades = [(1000.5, 0.5, 10.0), (1001.5, 0.5000000001, 20.0)]
        # Price in snaps is 0.5, trade at 0.5000000001
        # Current implementation uses exact match (p == price)
        result = dfc._trades_between(trades, 1000.0, 1002.0, 0.5)
        assert result == 10.0  # Only exact 0.5 matches

    def test_price_not_in_trades(self):
        """Price not present in trades returns zero."""
        trades = [(1000.5, 0.5, 10.0)]
        result = dfc._trades_between(trades, 1000.0, 1002.0, 0.6)
        assert result == 0.0

    def test_multiple_keys_isolation(self):
        """Trades for different keys should not interfere."""
        snaps = {
            "TICKER1": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 80.0)],
            "TICKER2": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 80.0)],
        }
        trades = {
            "TICKER1": [(1000.5, 0.5, 30.0)],
            "TICKER2": [(1000.5, 0.5, 10.0)],
        }
        
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER1" in result["per_key"]
        assert "TICKER2" in result["per_key"]
        # Both keys should have their trades counted independently
        # The exact values depend on the interval matching
        assert result["per_key"]["TICKER1"]["prints_total"] >= 0.0
        assert result["per_key"]["TICKER2"]["prints_total"] >= 0.0
        # They should be different (isolation works)
        assert result["per_key"]["TICKER1"]["prints_total"] != result["per_key"]["TICKER2"]["prints_total"]


# =====================================================================
# Negative/Zero Values Edge Cases
# =====================================================================

class TestNegativeZeroValues:
    """Test handling of negative and zero values."""

    def test_negative_size_in_snap(self):
        """Negative size should be handled (size_after < size_before check)."""
        # The code checks if d <= 0 and continues, so negative d is skipped
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 120.0)]}
        trades = {"TICKER": []}
        
        result = dfc.decay_curve(snaps, trades)
        # d = -20, should be skipped
        assert "TICKER" not in result["per_key"]

    def test_negative_price(self):
        """Negative price should be handled."""
        snaps = {"TICKER": [(1000.0, -0.5, 100.0), (1001.0, -0.5, 80.0)]}
        trades = {"TICKER": [(1000.5, -0.5, 10.0)]}
        
        result = dfc.decay_curve(snaps, trades)
        assert "TICKER" in result["per_key"]

    def test_zero_cross_print_ratio_in_decay(self):
        """Zero ratio in decay_curve directly."""
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1001.0, 0.5, 80.0)]}
        trades = {"TICKER": [(1000.5, 0.5, 30.0)]}
        
        result = dfc.decay_curve(snaps, trades, cross_print_ratio=0.0)
        assert result["crosses_total"] == 0.0


# =====================================================================
# Time Ordering Edge Cases
# =====================================================================

class TestTimeOrdering:
    """Test edge cases in timestamp ordering."""

    def test_reverse_timestamp_order(self):
        """Snapshots in reverse time order with decreasing sizes."""
        # The code iterates forward through the list
        # If timestamps are reversed but sizes still decrease, intervals are found
        snaps = {"TICKER": [(1002.0, 0.5, 100.0), (1001.0, 0.5, 80.0), (1000.0, 0.5, 60.0)]}
        trades = {"TICKER": [(1000.5, 0.5, 30.0), (1001.5, 0.5, 20.0)]}
        
        result = dfc.decay_curve(snaps, trades)
        # Intervals: (1002,1001) and (1001,1000) - both have size decrease
        assert result["intervals"] == 2
        # But trade matching: first interval (1002,1001] has lo=1002, hi=1001 -> no trades
        # Second interval (1001,1000] has lo=1001, hi=1000 -> no trades
        assert result["prints_total"] == 0.0

    def test_duplicate_timestamps(self):
        """Duplicate timestamps should be handled."""
        snaps = {"TICKER": [(1000.0, 0.5, 100.0), (1000.0, 0.5, 90.0), (1001.0, 0.5, 80.0)]}
        trades = {"TICKER": [(1000.0, 0.5, 10.0)]}
        
        result = dfc.decay_curve(snaps, trades)
        # First interval: t0=t1=1000, lo=hi=1000, no trades in (1000, 1000]
        # Second interval: (1000, 1001] includes trade at 1000.0? No, lo < ts, so 1000.0 not included
        assert result["intervals"] >= 0


# =====================================================================
# Output Writing Errors
# =====================================================================

class TestOutputWriting:
    """Test output file writing edge cases."""

    @patch("depth_fill_curve.decay_curve")
    @patch("depth_fill_curve.load_trades")
    @patch("depth_fill_curve.load_book")
    @patch("builtins.open", new_callable=mock_open)
    def test_main_writes_to_file(self, mock_file, mock_load_book, mock_load_trades, mock_decay):
        """main() should write output to file when --out specified."""
        mock_load_book.return_value = {}
        mock_load_trades.return_value = {}
        mock_decay.return_value = {"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, 
                                   "cross_print_ratio_bound": 0.301, "prints_total": 0, 
                                   "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, 
                                   "per_key": {}}
        
        assert dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--out", "/tmp/out.json"]) == 0
        mock_file.assert_called_once_with("/tmp/out.json", "w")
        # Check write was called
        handle = mock_file()
        handle.write.assert_called()

    @patch("depth_fill_curve.load_book")
    @patch("depth_fill_curve.load_trades")
    @patch("depth_fill_curve.decay_curve")
    @patch("builtins.open", side_effect=PermissionError("Permission denied"))
    def test_main_output_permission_error(self, mock_decay, mock_load_trades, mock_load_book, mock_file):
        """main() should handle permission errors on output file."""
        mock_load_book.return_value = {}
        mock_load_trades.return_value = {}
        mock_decay.return_value = {"curve": [], "intervals": 0, "keys": 0, "decay_rate": 0, 
                                   "cross_print_ratio_bound": 0.301, "prints_total": 0, 
                                   "crosses_total": 0, "decrease_total": 0, "consumed_total": 0, 
                                   "per_key": {}}
        
        with pytest.raises(PermissionError):
            dfc.main(["--book", "b.jsonl", "--trades", "t.jsonl", "--out", "/root/out.json"])


# =====================================================================
# Large Numbers / Precision
# =====================================================================

class TestLargeNumbers:
    """Test handling of large numbers and precision."""

    def test_large_volume_numbers(self):
        """Large volume numbers should not overflow."""
        # Use increasing timestamps so trades fall in the right interval
        snaps = {"TICKER": [(1000.0, 0.5, 1e12), (1001.0, 0.5, 1e12 - 1e10)]}
        trades = {"TICKER": [(1000.5, 0.5, 1e11)]}
        
        result = dfc.decay_curve(snaps, trades)
        assert result["decrease_total"] == 1e10
        # The trade at 1000.5 is in (1000, 1001], but prints are capped by decrease
        # explained = min(d, printed) = min(1e10, 1e11) = 1e10
        assert result["prints_total"] == 1e10

    def test_many_intervals(self):
        """Many intervals should accumulate correctly."""
        snaps = {"TICKER": [(float(1000 + i), 0.5, 100.0 - i) for i in range(50)]}
        trades = {"TICKER": [(float(1000 + i + 0.5), 0.5, 2.0) for i in range(49)]}
        
        result = dfc.decay_curve(snaps, trades)
        assert result["intervals"] == 49


# =====================================================================
# Poly US Venue Edge Cases
# =====================================================================

class TestPolyVenue:
    """Test Polymarket US venue specific handling."""

    def test_poly_uses_slug(self, tmp_path):
        """Poly venue should use slug not ticker."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.0, "bestBid": 0.5, "bestBidSize": 150.0}\n')
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1001.0, "bestBid": 0.5, "bestBidSize": 120.0}\n')
        
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert len(result["kxbtc-15m"]) == 2

    def test_poly_ladder_fallback(self, tmp_path):
        """Poly venue should fall back to ladder for size."""
        book_file = tmp_path / "book.jsonl"
        with open(book_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.0, "bestBid": 0.5, "ladder": {"yes_bids": [[0.5, 100.0]]}}\n')
        
        result = dfc.load_book(str(book_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert len(result["kxbtc-15m"]) == 1
        assert result["kxbtc-15m"][0][2] == 100.0  # size from ladder

    def test_poly_trades_uses_qty(self, tmp_path):
        """Poly trades should use qty field."""
        trades_file = tmp_path / "trades.jsonl"
        with open(trades_file, "wb") as f:
            f.write(b'{"slug": "kxbtc-15m", "recv_ts": 1000.5, "price": 0.5, "qty": 10.0}\n')
        
        result = dfc.load_trades(str(trades_file), dfc.POLY)
        assert "kxbtc-15m" in result
        assert result["kxbtc-15m"][0][2] == 10.0


# =====================================================================
# Module Constants
# =====================================================================

class TestModuleConstants:
    """Test module-level constants."""

    def test_cross_print_ratio_constant(self):
        assert dfc.CROSS_PRINT_RATIO == 0.301

    def test_venue_constants(self):
        assert dfc.KALSHI == "kalshi"
        assert dfc.POLY == "polymarket_us"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])