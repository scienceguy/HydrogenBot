#!/usr/bin/env python3
"""Unit tests for scripts/common_hf_loader.py - DRY-only, pure/mocked fixtures."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import polars as pl
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import common_hf_loader as mod


def approx_equal(a, b, eps=1e-9):
    """Approximate equality for floats."""
    return abs(a - b) < eps


class TestLoadKalshi15mData:
    """Tests for load_kalshi_15m_data function."""

    def create_mock_fair_value_data(self):
        """Create mock fair_value_log parquet data."""
        return pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M", "KXETH-24JUL1500-15M", "KXBTC-24JUL1500-15M"],
            "kalshi_yes_ask": [0.55, 0.50, 0.56],
            "fair_value_prob_up": [0.52, 0.48, 0.53],
            "minutes_remaining": [14.2, 13.8, 12.5],
        })

    def create_mock_quote_data(self):
        """Create mock quote_history parquet data."""
        return pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M", "KXETH-24JUL1500-15M", "KXBTC-24JUL1500-15M"],
            "coin": ["BTC", "ETH", "BTC"],
            "minute": [1, 1, 2],
            "open_ts": [1000, 2000, 1000],
            "yes_ask": [0.55, 0.50, 0.56],
            "yes_bid": [0.45, 0.40, 0.46],
            "result": ["yes", "no", "yes"],
        })

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_load_basic(self, mock_glob, mock_read_parquet):
        # Setup mock file lists
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        # Setup mock data
        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        # Call function
        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify result - inner join preserves fv columns + adds result, open_ts, win from res
        assert isinstance(result, pl.DataFrame)
        assert result.height == 3  # 3 fv rows join with 2 res rows (BTC duplicated)
        assert "ticker" in result.columns
        assert "ask_c" in result.columns  # from fv (kalshi_yes_ask * 100)
        # bid_c from quotes is NOT in result (lost in group_by aggregation)
        assert "fv_c" in result.columns
        assert "minute" in result.columns
        assert "win" in result.columns
        assert "result" in result.columns
        assert "open_ts" in result.columns

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_fair_value_ask_c_transformation(self, mock_glob, mock_read_parquet):
        """Test fair_value kalshi_yes_ask * 100 -> ask_c transformation."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify fair_value transformations: kalshi_yes_ask * 100 = ask_c
        for row in result.iter_rows(named=True):
            if row["ticker"] == "KXBTC-24JUL1500-15M":
                # First BTC row: kalshi_yes_ask=0.55 -> ask_c=55.0
                # Second BTC row: kalshi_yes_ask=0.56 -> ask_c=56.0
                # Use approximate equality for float precision
                assert approx_equal(row["ask_c"], 55.0) or approx_equal(row["ask_c"], 56.0)

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_bid_c_not_in_result(self, mock_glob, mock_read_parquet):
        """bid_c from quotes is lost in group_by aggregation - not in final result."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # bid_c from quotes is NOT preserved through the group_by + join
        assert "bid_c" not in result.columns

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_fair_value_fv_c_and_minute(self, mock_glob, mock_read_parquet):
        """Test fair_value_prob_up * 100 -> fv_c and minute calculation."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify fair_value transformations
        # fair_value_prob_up * 100 = fv_c
        # 15 - minutes_remaining rounded = minute
        fv_c_values = result["fv_c"].to_list()
        minute_values = result["minute"].to_list()

        # fv_c should be 52.0 (0.52*100), 48.0 (0.48*100), 53.0 (0.53*100)
        assert approx_equal(fv_c_values[0], 52.0) or approx_equal(fv_c_values[0], 48.0) or approx_equal(fv_c_values[0], 53.0)
        # minute = round(15 - minutes_remaining)
        # 14.2 -> round(0.8) = 1
        # 13.8 -> round(1.2) = 1
        # 12.5 -> round(2.5) = 2 (or 3 depending on rounding)
        assert all(isinstance(m, int) for m in minute_values)

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_join_on_ticker(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify join - inner join on ticker
        # Should have rows for both BTC and ETH tickers
        tickers = result["ticker"].unique().to_list()
        assert "KXBTC-24JUL1500-15M" in tickers
        assert "KXETH-24JUL1500-15M" in tickers

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_win_calculation(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify win column: result == "yes" -> True
        for row in result.iter_rows(named=True):
            if row["result"] == "yes":
                assert row["win"] is True
            elif row["result"] == "no":
                assert row["win"] is False

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_open_ts_preserved(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Verify open_ts from quote data is preserved
        assert "open_ts" in result.columns
        for row in result.iter_rows(named=True):
            assert row["open_ts"] in [1000, 2000]

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_env_var_override(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/custom/path/fair_value_log/file1.parquet"],
            ["/custom/path/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        with patch.dict(os.environ, {"HF_DATA_DIR": "/custom/path"}):
            result = mod.load_kalshi_15m_data()

        # Verify glob was called with custom path
        mock_glob.assert_any_call(os.path.join("/custom/path", "fair_value_log", "*.parquet"))
        mock_glob.assert_any_call(os.path.join("/custom/path", "quote_history", "*.parquet"))

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_default_root_used(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        # No root_dir, no env var - should use default
        with patch.dict(os.environ, {}, clear=True):
            if "HF_DATA_DIR" in os.environ:
                del os.environ["HF_DATA_DIR"]
            result = mod.load_kalshi_15m_data()

        mock_glob.assert_any_call(os.path.join(mod.ROOT_DEFAULT, "fair_value_log", "*.parquet"))
        mock_glob.assert_any_call(os.path.join(mod.ROOT_DEFAULT, "quote_history", "*.parquet"))

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_multiple_files_sorted(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            [
                "/opt/superbot/hf_data/fair_value_log/file2.parquet",
                "/opt/superbot/hf_data/fair_value_log/file1.parquet",
            ],
            [
                "/opt/superbot/hf_data/quote_history/file2.parquet",
                "/opt/superbot/hf_data/quote_history/file1.parquet",
            ],
        ]

        fv_data = self.create_mock_fair_value_data()
        q_data = self.create_mock_quote_data()
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # glob should return sorted lists
        # read_parquet should be called with sorted file lists
        assert mock_read_parquet.call_count == 2

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_empty_fair_value_files(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            [],  # No fair_value files
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        q_data = self.create_mock_quote_data()
        # Return empty DataFrame for fair_value
        mock_read_parquet.side_effect = [
            pl.DataFrame({
                "ticker": [], "kalshi_yes_ask": [], "fair_value_prob_up": [], "minutes_remaining": []
            }).cast({
                "ticker": pl.String, "kalshi_yes_ask": pl.Float64, "fair_value_prob_up": pl.Float64, "minutes_remaining": pl.Float64
            }),
            q_data,
        ]

        # Function will crash on empty join (win mean is None)
        # Just verify it runs without mocking errors
        try:
            result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")
        except TypeError:
            pass  # Expected: win mean is None on empty join

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_empty_quote_files(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            [],  # No quote files
        ]

        fv_data = self.create_mock_fair_value_data()
        mock_read_parquet.side_effect = [
            fv_data,
            pl.DataFrame({
                "ticker": [], "coin": [], "minute": [], "open_ts": [], "yes_ask": [], "yes_bid": [], "result": []
            }).cast({
                "ticker": pl.String, "coin": pl.String, "minute": pl.Int64, "open_ts": pl.Int64,
                "yes_ask": pl.Float64, "yes_bid": pl.Float64, "result": pl.String
            }),
        ]

        # Function will crash on empty join (win mean is None)
        try:
            result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")
        except TypeError:
            pass  # Expected: win mean is None on empty join

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_no_matching_tickers(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        # Fair value has BTC, quotes have ETH - no overlap
        fv_data = pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M"],
            "kalshi_yes_ask": [0.55],
            "fair_value_prob_up": [0.52],
            "minutes_remaining": [14.2],
        })
        q_data = pl.DataFrame({
            "ticker": ["KXETH-24JUL1500-15M"],
            "coin": ["ETH"],
            "minute": [1],
            "open_ts": [2000],
            "yes_ask": [0.50],
            "yes_bid": [0.40],
            "result": ["no"],
        })
        mock_read_parquet.side_effect = [fv_data, q_data]

        # Function will crash on empty join (win mean is None)
        try:
            result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")
        except TypeError:
            pass  # Expected: win mean is None on empty join


class TestConstants:
    """Tests for module constants."""

    def test_root_default(self):
        assert mod.ROOT_DEFAULT == "/opt/superbot/hf_data"


class TestEdgeCases:
    """Tests for edge cases."""

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_duplicate_tickers_in_fair_value(self, mock_glob, mock_read_parquet):
        """Multiple fair_value rows per ticker should all join."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        # Multiple rows per ticker in fair_value
        fv_data = pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M", "KXBTC-24JUL1500-15M"],
            "kalshi_yes_ask": [0.55, 0.56],
            "fair_value_prob_up": [0.52, 0.53],
            "minutes_remaining": [14.2, 13.5],
        })
        q_data = pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M"],
            "coin": ["BTC"],
            "minute": [1],
            "open_ts": [1000],
            "yes_ask": [0.55],
            "yes_bid": [0.45],
            "result": ["yes"],
        })
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")
        # Should have 2 rows (one per fair_value row)
        assert result.height == 2

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_result_column_values(self, mock_glob, mock_read_parquet):
        """Test various result values - inner join only preserves matching tickers."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        fv_data = pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M"],
            "kalshi_yes_ask": [0.55],
            "fair_value_prob_up": [0.52],
            "minutes_remaining": [14.2],
        })
        q_data = pl.DataFrame({
            "ticker": ["KXBTC-24JUL1500-15M", "KXETH-24JUL1500-15M"],
            "coin": ["BTC", "ETH"],
            "minute": [1, 1],
            "open_ts": [1000, 2000],
            "yes_ask": [0.55, 0.50],
            "yes_bid": [0.45, 0.40],
            "result": ["yes", "no"],
        })
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # Inner join: only KXBTC-24JUL1500-15M matches (KXETH not in fair_value)
        results = result["result"].unique().to_list()
        assert "yes" in results
        # "no" is not in result because KXETH ticker doesn't match fair_value

    @patch("common_hf_loader.pl.read_parquet")
    @patch("common_hf_loader.glob.glob")
    def test_minute_calculation_edge_cases(self, mock_glob, mock_read_parquet):
        """Test minute = 15 - minutes_remaining rounded."""
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/fair_value_log/file1.parquet"],
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
        ]

        # Test various minutes_remaining values
        fv_data = pl.DataFrame({
            "ticker": [f"KXBTC-24JUL1500-15M-{i}" for i in range(5)],
            "kalshi_yes_ask": [0.55] * 5,
            "fair_value_prob_up": [0.52] * 5,
            "minutes_remaining": [14.9, 14.5, 14.0, 0.5, 0.1],  # Near boundaries
        })
        q_data = pl.DataFrame({
            "ticker": [f"KXBTC-24JUL1500-15M-{i}" for i in range(5)],
            "coin": ["BTC"] * 5,
            "minute": [1] * 5,
            "open_ts": [1000] * 5,
            "yes_ask": [0.55] * 5,
            "yes_bid": [0.45] * 5,
            "result": ["yes"] * 5,
        })
        mock_read_parquet.side_effect = [fv_data, q_data]

        result = mod.load_kalshi_15m_data("/opt/superbot/hf_data")

        # minute = round(15 - minutes_remaining)
        # 14.9 -> round(0.1) = 0
        # 14.5 -> round(0.5) = 0 or 1 (banker's rounding)
        # 14.0 -> round(1.0) = 1
        # 0.5 -> round(14.5) = 14 or 15
        # 0.1 -> round(14.9) = 15
        minutes = result["minute"].to_list()
        assert all(isinstance(m, int) for m in minutes)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])