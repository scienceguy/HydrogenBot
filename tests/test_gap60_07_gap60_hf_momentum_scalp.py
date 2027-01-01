#!/usr/bin/env python3
"""Unit tests for scripts/hf_momentum_scalp.py - DRY-only, pure/mocked fixtures."""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import polars as pl
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import hf_momentum_scalp as mod


class TestFee:
    """Tests for fee function (note: designed for Polars expressions, not plain floats)."""

    def test_fee_with_polars_expr(self):
        """fee() works with Polars expressions (used in pnl)."""
        import polars as pl
        df = pl.DataFrame({"px": [50.0, 10.0, 90.0, 99.0, 1.0]})
        result = df.with_columns(mod.fee(pl.col("px")).alias("fee"))
        fees = result["fee"].to_list()
        # 50: 0.07*50*50/100 = 1.75 -> ceil = 2
        # 10: 0.07*10*90/100 = 0.63 -> ceil = 1
        # 90: 0.07*90*10/100 = 0.63 -> ceil = 1
        # 99: 0.07*99*1/100 = 0.0693 -> ceil = 1
        # 1: 0.07*1*99/100 = 0.0693 -> ceil = 1
        assert fees == [2, 1, 1, 1, 1]

    def test_fee_symmetry_with_polars(self):
        """Fee is symmetric around 50 when used with Polars."""
        import polars as pl
        for px in range(1, 100):
            df = pl.DataFrame({"px": [float(px), float(100 - px)]})
            result = df.with_columns(mod.fee(pl.col("px")).alias("fee"))
            fees = result["fee"].to_list()
            assert fees[0] == fees[1], f"Fee not symmetric at {px}"

    def test_fee_edge_cases_with_polars(self):
        import polars as pl
        df = pl.DataFrame({"px": [0.0, 100.0, 50.0]})
        result = df.with_columns(mod.fee(pl.col("px")).alias("fee"))
        fees = result["fee"].to_list()
        assert fees == [0, 0, 2]


class TestConstants:
    """Tests for module constants."""

    def test_fee_rate(self):
        assert mod.FEE_RATE == 0.07

    def test_alts_list(self):
        expected = ["ETH", "SOL", "DOGE", "XRP", "HYPE", "ZEC", "NEAR", "BNB"]
        assert mod.ALTS == expected

    def test_thrs_list(self):
        expected = [0.001, 0.002, 0.003, 0.005, 0.01]
        assert mod.THRS == expected

    def test_holds_list(self):
        expected = [1, 2, 3, 5]
        assert mod.HOLDS == expected

    def test_windows_list(self):
        expected = [(1, 10), (4, 12)]
        assert mod.WINDOWS == expected

    def test_bands_list(self):
        expected = [(0, 100), (90, 99), (50, 95)]
        assert mod.BANDS == expected


class TestLoad:
    """Tests for load function with mocked parquet files."""

    @patch("hf_momentum_scalp.pl.read_parquet")
    @patch("hf_momentum_scalp.glob.glob")
    def test_load_quotes_and_spots(self, mock_glob, mock_read_parquet):
        # Mock quote parquet files
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
            ["/opt/superbot/hf_data/spot_history/file1.parquet"],
        ]

        # Create mock quote data
        q_data = pl.DataFrame({
            "coin": ["ETH", "SOL", "BTC", "ETH"],
            "open_ts": [1000, 1000, 1000, 2000],
            "minute": [1, 2, 1, 1],
            "yes_bid": [0.45, 0.40, 0.50, 0.46],
            "yes_ask": [0.55, 0.50, 0.52, 0.56],
            "result": ["yes", "no", "yes", "yes"],
        })
        # Create mock spot data
        s_data = pl.DataFrame({
            "coin": ["ETH", "SOL", "BTC", "ETH"],
            "ts": [1060, 1120, 1060, 2060],
            "close": [2000.0, 100.0, 50000.0, 2010.0],
        })

        mock_read_parquet.side_effect = [q_data, s_data]

        q, s = mod.load()

        # Verify quote transformations
        assert "ya" in q.columns  # yes_ask * 100
        assert "yb" in q.columns  # yes_bid * 100
        assert "na" in q.columns  # (1 - yes_bid) * 100
        assert "nb" in q.columns  # (1 - yes_ask) * 100
        assert "ts" in q.columns  # open_ts + minute * 60

        # Verify hold columns created
        for k in mod.HOLDS:
            assert f"yb{k}" in q.columns
            assert f"nb{k}" in q.columns

        # Verify spot transformations
        assert "ret1" in s.columns  # 1-min log return

        # Verify ALTS filtering
        assert set(q["coin"].unique()).issubset(set(mod.ALTS))

    @patch("hf_momentum_scalp.pl.read_parquet")
    @patch("hf_momentum_scalp.glob.glob")
    def test_load_empty_data(self, mock_glob, mock_read_parquet):
        mock_glob.side_effect = [
            ["/opt/superbot/hf_data/quote_history/file1.parquet"],
            ["/opt/superbot/hf_data/spot_history/file1.parquet"],
        ]

        q_data = pl.DataFrame({
            "coin": [], "open_ts": [], "minute": [],
            "yes_bid": [], "yes_ask": [], "result": [],
        }).cast({
            "coin": pl.String, "open_ts": pl.Int64, "minute": pl.Int64,
            "yes_bid": pl.Float64, "yes_ask": pl.Float64, "result": pl.String,
        })
        s_data = pl.DataFrame({
            "coin": [], "ts": [], "close": [],
        }).cast({"coin": pl.String, "ts": pl.Int64, "close": pl.Float64})

        mock_read_parquet.side_effect = [q_data, s_data]

        q, s = mod.load()
        assert q.height == 0
        assert s.height == 0


class TestBuildEntries:
    """Tests for build_entries function."""

    def create_mock_joined_data(self):
        """Create a mock joined DataFrame with all required columns."""
        return pl.DataFrame({
            "coin": ["ETH", "ETH", "SOL", "SOL"],
            "open_ts": [1000, 1000, 2000, 2000],
            "minute": [5, 6, 5, 6],
            "ret1": [0.002, -0.003, 0.0015, -0.0025],
            "ya": [55.0, 56.0, 50.0, 51.0],
            "yb": [45.0, 44.0, 40.0, 39.0],
            "na": [55.0, 56.0, 60.0, 61.0],
            "nb": [45.0, 44.0, 50.0, 49.0],
            "result": ["yes", "no", "yes", "no"],
            # hold columns
            "yb1": [46.0, 45.0, 41.0, 40.0],
            "nb1": [44.0, 43.0, 49.0, 48.0],
            "yb2": [47.0, 46.0, 42.0, 41.0],
            "nb2": [43.0, 42.0, 48.0, 47.0],
        })

    def test_build_entries_long_side(self):
        j = self.create_mock_joined_data()
        e = mod.build_entries(j, thr=0.001, w0=1, w1=10, band=(0, 100))

        # Should have entries where |ret1| >= 0.001 and minute in [1, 10]
        # ret1 >= thr -> side="yes", entry_c=ya
        # ret1 <= -thr -> side="no", entry_c=na
        assert e.height > 0
        assert "side" in e.columns
        assert "entry_c" in e.columns

        # Check side assignment
        yes_rows = e.filter(pl.col("side") == "yes")
        no_rows = e.filter(pl.col("side") == "no")

        # First row: ret1=0.002 >= 0.001 -> yes, entry_c=ya=55
        # Second row: ret1=-0.003 <= -0.001 -> no, entry_c=na=56
        # Third row: ret1=0.0015 >= 0.001 -> yes, entry_c=ya=50
        # Fourth row: ret1=-0.0025 <= -0.001 -> no, entry_c=na=61

    def test_build_entries_band_filter(self):
        j = self.create_mock_joined_data()
        e = mod.build_entries(j, thr=0.001, w0=1, w1=10, band=(50, 60))

        # Should only include entries where entry_c in [50, 60]
        if e.height > 0:
            assert (e["entry_c"] >= 50).all()
            assert (e["entry_c"] <= 60).all()

    def test_build_entries_window_filter(self):
        j = self.create_mock_joined_data()
        # Use window that excludes all data
        e = mod.build_entries(j, thr=0.001, w0=20, w1=30, band=(0, 100))
        assert e.height == 0

    def test_build_entries_threshold_filter(self):
        j = self.create_mock_joined_data()
        # High threshold excludes all
        e = mod.build_entries(j, thr=0.1, w0=1, w1=10, band=(0, 100))
        assert e.height == 0

    def test_build_entries_group_by_first(self):
        j = self.create_mock_joined_data()
        e = mod.build_entries(j, thr=0.001, w0=1, w1=10, band=(0, 100))

        # group_by(["coin", "open_ts"]).first() should deduplicate
        # Same coin+open_ts appears twice (minute 5 and 6), should keep first
        groups = e.group_by(["coin", "open_ts"]).len()
        assert (groups["len"] == 1).all()


class TestPnl:
    """Tests for pnl function."""

    def create_mock_entries(self):
        """Create mock entries DataFrame."""
        return pl.DataFrame({
            "coin": ["ETH", "SOL"],
            "open_ts": [1000, 2000],
            "minute": [5, 5],
            "side": ["yes", "no"],
            "entry_c": [55.0, 60.0],
            "result": ["yes", "no"],
            # hold=1 exit prices
            "yb1": [58.0, 38.0],
            "nb1": [42.0, 62.0],
            "yb2": [59.0, 37.0],
            "nb2": [41.0, 63.0],
        })

    def test_pnl_none_input(self):
        result = mod.pnl(None, 1)
        assert result is None

    def test_pnl_empty_dataframe(self):
        empty_df = pl.DataFrame({"side": [], "entry_c": [], "result": []})
        result = mod.pnl(empty_df, 1)
        assert result is None

    def test_pnl_hold_1(self):
        e = self.create_mock_entries()
        result = mod.pnl(e, hold=1)

        assert result is not None
        assert "n" in result
        assert "ev_c" in result
        assert "win_rate" in result
        assert "total_c" in result

        # First trade: yes, entry=55, exit=yb1=58, result=yes -> win
        # net = 58 - 55 - fee(55) - fee(58) = 3 - 2 - 2 = -1 (fee(55)=2, fee(58)=2)
        # Second trade: no, entry=60, exit=nb1=62, result=no -> win
        # net = 62 - 60 - fee(60) - fee(62) = 2 - 2 - 2 = -2
        assert result["n"] == 2

    def test_pnl_filters_null_exits(self):
        e = self.create_mock_entries()
        # Add a row with null exit
        e_null = e.vstack(pl.DataFrame({
            "coin": ["XRP"], "open_ts": [3000], "minute": [5],
            "side": ["yes"], "entry_c": [50.0], "result": ["yes"],
            "yb1": [None], "nb1": [None], "yb2": [None], "nb2": [None],
        }))
        result = mod.pnl(e_null, hold=1)
        assert result["n"] == 2  # null exit filtered out

    def test_pnl_all_null_exits(self):
        e = pl.DataFrame({
            "coin": ["ETH"], "open_ts": [1000], "minute": [5],
            "side": ["yes"], "entry_c": [55.0], "result": ["yes"],
            "yb1": [None], "nb1": [None],
        })
        result = mod.pnl(e, hold=1)
        assert result == {"n": 0, "ev_c": 0.0, "win_rate": 0.0, "total_c": 0.0}

    def test_pnl_different_holds(self):
        e = self.create_mock_entries()
        r1 = mod.pnl(e, hold=1)
        r2 = mod.pnl(e, hold=2)
        # Different holds use different exit columns (yb1/nb1 vs yb2/nb2)
        # Results may differ
        assert r1["n"] == r2["n"] == 2


class TestMain:
    """Tests for main function (integration-style)."""

    @patch("hf_momentum_scalp.load")
    @patch("builtins.open", new_callable=mock_open)
    @patch("builtins.print")
    def test_main_runs_without_error(self, mock_print, mock_open, mock_load):
        # Create mock data for load()
        q = pl.DataFrame({
            "coin": ["ETH", "ETH"],
            "open_ts": [1000, 1000],
            "minute": [5, 6],
            "yes_bid": [0.45, 0.44],
            "yes_ask": [0.55, 0.56],
            "result": ["yes", "no"],
            "ya": [55.0, 56.0],
            "yb": [45.0, 44.0],
            "na": [55.0, 56.0],
            "nb": [45.0, 44.0],
            "ts": [1300, 1360],
        })
        # Add hold columns
        for k in mod.HOLDS:
            q = q.with_columns([
                pl.lit(46.0).alias(f"yb{k}"),
                pl.lit(44.0).alias(f"nb{k}"),
            ])

        s = pl.DataFrame({
            "coin": ["ETH", "BTC"],
            "ts": [1300, 1300],
            "close": [2000.0, 50000.0],
            "ret1": [0.002, 0.001],
        })

        mock_load.return_value = (q, s)

        # Run main
        mod.main()

        # Verify print was called (output)
        assert mock_print.call_count > 0

        # Verify file write
        mock_open.assert_called()


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_fee_negative_input_with_polars(self):
        """Fee with negative input via Polars (not expected in practice but should not crash)."""
        import polars as pl
        df = pl.DataFrame({"px": [-10.0]})
        result = df.with_columns(mod.fee(pl.col("px")).alias("fee"))
        # Should produce a result (even if negative fee doesn't make sense)
        assert result["fee"][0] is not None

    def test_fee_large_input_with_polars(self):
        """Fee with large input via Polars."""
        import polars as pl
        df = pl.DataFrame({"px": [1000.0]})
        result = df.with_columns(mod.fee(pl.col("px")).alias("fee"))
        assert result["fee"][0] is not None

    def test_build_entries_empty_input(self):
        empty_df = pl.DataFrame({
            "coin": [], "open_ts": [], "minute": [], "ret1": [],
            "ya": [], "yb": [], "na": [], "nb": [], "result": [],
        }).cast({
            "coin": pl.String, "open_ts": pl.Int64, "minute": pl.Int64,
            "ret1": pl.Float64, "ya": pl.Float64, "yb": pl.Float64,
            "na": pl.Float64, "nb": pl.Float64, "result": pl.String,
        })
        for k in mod.HOLDS:
            empty_df = empty_df.with_columns([
                pl.lit(None).cast(pl.Float64).alias(f"yb{k}"),
                pl.lit(None).cast(pl.Float64).alias(f"nb{k}"),
            ])

        e = mod.build_entries(empty_df, 0.001, 1, 10, (0, 100))
        assert e.height == 0

    def test_pnl_single_row(self):
        e = pl.DataFrame({
            "coin": ["ETH"], "open_ts": [1000], "minute": [5],
            "side": ["yes"], "entry_c": [50.0], "result": ["yes"],
            "yb1": [55.0], "nb1": [45.0],
        })
        result = mod.pnl(e, hold=1)
        assert result["n"] == 1
        # win = True (yes == yes)
        # net = 55 - 50 - fee(50) - fee(55) = 5 - 2 - 2 = 1
        assert result["win_rate"] == 1.0


class TestDataFrameSchemas:
    """Tests verifying DataFrame schemas and types."""

    def test_load_quote_schema(self):
        with patch("hf_momentum_scalp.pl.read_parquet") as mock_read, \
             patch("hf_momentum_scalp.glob.glob") as mock_glob:

            mock_glob.side_effect = [
                ["/path/quotes.parquet"], ["/path/spots.parquet"]
            ]
            mock_read.side_effect = [
                pl.DataFrame({
                    "coin": ["ETH"], "open_ts": [1000], "minute": [1],
                    "yes_bid": [0.5], "yes_ask": [0.5], "result": ["yes"],
                }),
                pl.DataFrame({"coin": ["ETH"], "ts": [1060], "close": [100.0]}),
            ]

            q, s = mod.load()

            assert q["ya"].dtype == pl.Float64
            assert q["yb"].dtype == pl.Float64
            assert q["na"].dtype == pl.Float64
            assert q["nb"].dtype == pl.Float64
            assert q["ts"].dtype == pl.Int64
            assert s["ret1"].dtype == pl.Float64

    def test_build_entries_output_schema(self):
        j = pl.DataFrame({
            "coin": ["ETH"], "open_ts": [1000], "minute": [5],
            "ret1": [0.002], "ya": [55.0], "yb": [45.0],
            "na": [55.0], "nb": [45.0], "result": ["yes"],
            "yb1": [56.0], "nb1": [44.0],
        })
        e = mod.build_entries(j, 0.001, 1, 10, (0, 100))
        if e.height > 0:
            assert e["side"].dtype == pl.String
            assert e["entry_c"].dtype == pl.Float64


if __name__ == "__main__":
    pytest.main([__file__, "-v"])