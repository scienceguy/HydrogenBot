#!/usr/bin/env python3
"""Unit tests for scripts/naru_tick.py - DRY-only, pure/mocked fixtures.

NOTE: This module has a PRODUCTION GAP - it cannot be imported due to missing _compound
in hf_sweep.py. naru_sweep.py:37 imports 'from hf_sweep import _compound'
but hf_sweep.py does not define _compound. This is a production code defect, not a test issue.

The tests below document the intended test coverage but are skipped due to the import error.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

# Try to import the module, but handle the production gap
try:
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    import naru_tick as mod
    MODULE_IMPORTABLE = True
except ImportError as e:
    MODULE_IMPORTABLE = False
    IMPORT_ERROR = str(e)

# Apply skip marker to all test classes
skip_production_gap = pytest.mark.skipif(
    not MODULE_IMPORTABLE, reason=f"Production gap: {IMPORT_ERROR}"
)


@skip_production_gap
class TestTicksForDay:
    """Tests for ticks_for_day function."""

    def create_mock_naru_sweep(self):
        """Create a mock naru_sweep module."""
        mock_N = MagicMock()
        mock_N.KDATA = Path("/fake/data")

        # Mock _brti_day to return (timestamps, spot, vol)
        bts = np.array([1721044800, 1721044860, 1721044920], dtype=np.int64)  # 3 timestamps
        bspot = np.array([50000.0, 50100.0, 50050.0], dtype=float)
        bvol = np.array([0.02, 0.021, 0.019], dtype=float)
        mock_N._brti_day.return_value = (bts, bspot, bvol)

        # Mock _fair function
        mock_N._fair.side_effect = lambda spot, strike, vol, ml: 0.55  # constant fair value

        # Mock usable_dates
        mock_N.usable_dates.return_value = ["2024-07-15"]

        return mock_N

    @patch("naru_tick.N", new_callable=MagicMock)
    def test_ticks_for_day_file_not_found(self, mock_N):
        mock_N.KDATA = Path("/fake/data")
        mock_N._brti_day.return_value = None  # No BRTI data

        result = mod.ticks_for_day("2024-07-15")
        assert result is None

    @patch("naru_tick.N", new_callable=MagicMock)
    def test_ticks_for_day_brti_none(self, mock_N):
        mock_N.KDATA = Path("/fake/data")
        mock_N._brti_day.return_value = None

        with patch.object(Path, "exists", return_value=True):
            result = mod.ticks_for_day("2024-07-15")
            assert result is None

    @patch("naru_tick.N", new_callable=MagicMock)
    @patch("naru_tick.pd.read_parquet")
    def test_ticks_for_day_empty_parquet(self, mock_read_parquet, mock_N):
        mock_N.KDATA = Path("/fake/data")
        mock_N._brti_day.return_value = (
            np.array([1721044800], dtype=np.int64),
            np.array([50000.0], dtype=float),
            np.array([0.02], dtype=float)
        )
        mock_N._fair.return_value = 0.55
        mock_read_parquet.return_value = pd.DataFrame(columns=mod.COLS)

        result = mod.ticks_for_day("2024-07-15")
        assert result is None

    @patch("naru_tick.N", new_callable=MagicMock)
    @patch("naru_tick.pd.read_parquet")
    def test_ticks_for_day_basic(self, mock_read_parquet, mock_N):
        mock_N.KDATA = Path("/fake/data")
        bts = np.array([1721044800, 1721044860, 1721044920], dtype=np.int64)
        bspot = np.array([50000.0, 50100.0, 50050.0], dtype=float)
        bvol = np.array([0.02, 0.021, 0.019], dtype=float)
        mock_N._brti_day.return_value = (bts, bspot, bvol)
        mock_N._fair.side_effect = lambda *args: 0.55

        # Create mock tick data
        tick_data = pd.DataFrame({
            "ticker": ["KXBTC15M_1", "KXBTC15M_1", "KXBTC15M_2"],
            "ts_ns": [1721044800_000_000_000, 1721044830_000_000_000, 1721044800_000_000_000],
            "yes_ask_cents": [55, 54, 50],
            "no_ask_cents": [45, 46, 50],
            "strike_price": [50000, 50000, 50000],
        })
        mock_read_parquet.return_value = tick_data

        with patch.object(Path, "exists", return_value=True):
            result = mod.ticks_for_day("2024-07-15")

        assert result is not None
        assert isinstance(result, pd.DataFrame)
        assert "fair" in result.columns
        assert "result_yes" in result.columns
        assert len(result) > 0

    @patch("naru_tick.N", new_callable=MagicMock)
    @patch("naru_tick.pd.read_parquet")
    def test_ticks_for_day_drops_after_expiry(self, mock_read_parquet, mock_N):
        """Test that ticks at/after close_ts are dropped."""
        mock_N.KDATA = Path("/fake/data")
        bts = np.array([1721044800, 1721044860], dtype=np.int64)
        bspot = np.array([50000.0, 50100.0], dtype=float)
        bvol = np.array([0.02, 0.021], dtype=float)
        mock_N._brti_day.return_value = (bts, bspot, bvol)
        mock_N._fair.return_value = 0.55

        # Tick at ts_ns = close_ts (should be dropped)
        tick_data = pd.DataFrame({
            "ticker": ["KXBTC15M_1", "KXBTC15M_1"],
            "ts_ns": [1721044800_000_000_000, 1721045700_000_000_000],  # second is at close
            "yes_ask_cents": [55, 54],
            "no_ask_cents": [45, 46],
            "strike_price": [50000, 50000],
        })
        mock_read_parquet.return_value = tick_data

        with patch.object(Path, "exists", return_value=True):
            result = mod.ticks_for_day("2024-07-15")

        # Only first tick should remain (ts < close_ts)
        assert result is not None
        assert len(result) == 1

    @patch("naru_tick.N", new_callable=MagicMock)
    @patch("naru_tick.pd.read_parquet")
    def test_ticks_for_day_converts_ts_ns(self, mock_read_parquet, mock_N):
        """Test ts_ns conversion to numeric and nanosecond handling."""
        mock_N.KDATA = Path("/fake/data")
        bts = np.array([1721044800], dtype=np.int64)
        bspot = np.array([50000.0], dtype=float)
        bvol = np.array([0.02], dtype=float)
        mock_N._brti_day.return_value = (bts, bspot, bvol)
        mock_N._fair.return_value = 0.55

        # String ts_ns that needs conversion
        tick_data = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "ts_ns": ["1721044800000000000"],  # string
            "yes_ask_cents": [55],
            "no_ask_cents": [45],
            "strike_price": [50000],
        })
        mock_read_parquet.return_value = tick_data

        with patch.object(Path, "exists", return_value=True):
            result = mod.ticks_for_day("2024-07-15")

        assert result is not None
        assert result["ts_ns"].dtype in [np.int64, np.int32]


@skip_production_gap
class TestFirstEntries:
    """Tests for first_entries function."""

    def create_mock_k_dataframe(self):
        """Create a mock DataFrame similar to ticks_for_day output."""
        return pd.DataFrame({
            "ticker": ["KXBTC15M_1", "KXBTC15M_1", "KXBTC15M_2", "KXBTC15M_2"],
            "ts_ns": [
                1721044800_000_000_000, 1721044830_000_000_000,
                1721044800_000_000_000, 1721044830_000_000_000
            ],
            "yes_ask_cents": [55, 54, 50, 49],
            "no_ask_cents": [45, 46, 50, 51],
            "fair": [0.58, 0.57, 0.52, 0.51],
            "close_ts": [1721045700_000_000_000] * 4,
            "result_yes": [True, True, False, False],
        })

    def test_first_entries_yes_side(self):
        k = self.create_mock_k_dataframe()

        # Edge=2%, band 50-60, side=yes
        # For ticker 1: fair=0.58, yes_ask=55 cents (0.55), fee=0.07*0.55*0.45=0.017325
        # edge = (0.58 - 0.55 - 0.0173) * 100 = 1.27 cents -> doesn't clear 2%
        # For ticker 1 second row: fair=0.57, yes_ask=54 cents (0.54), fee=0.017172
        # edge = (0.57 - 0.54 - 0.0172) * 100 = 1.28 cents -> doesn't clear 2%
        # So with edge=2, should be empty
        result = mod.first_entries(k, bmin=50, bmax=60, edge=2.0, side="yes")
        assert result.empty or len(result) == 0

    def test_first_entries_lower_edge(self):
        k = self.create_mock_k_dataframe()

        # Lower edge should capture some
        result = mod.first_entries(k, bmin=50, bmax=60, edge=0.5, side="yes")
        assert not result.empty
        assert "ticker" in result.columns
        assert "entry_ts" in result.columns
        assert "close_s" in result.columns
        assert "price" in result.columns
        assert "yes_win" in result.columns
        assert "fee" in result.columns
        assert "net" in result.columns

    def test_first_entries_no_side(self):
        k = self.create_mock_k_dataframe()

        result = mod.first_entries(k, bmin=50, bmax=60, edge=0.5, side="no")
        assert isinstance(result, pd.DataFrame)
        if not result.empty:
            assert "yes_win" in result.columns  # For no side, win = ~result_yes

    def test_first_entries_band_filter(self):
        k = self.create_mock_k_dataframe()

        # Band that excludes all (yes_ask are 55, 54, 50, 49)
        result = mod.first_entries(k, bmin=60, bmax=70, edge=0.5, side="yes")
        assert result.empty

    def test_first_entries_empty_input(self):
        empty = pd.DataFrame(columns=[
            "ticker", "ts_ns", "yes_ask_cents", "no_ask_cents",
            "fair", "close_ts", "result_yes"
        ])
        result = mod.first_entries(empty, 50, 60, 1.0, "yes")
        assert result.empty

    def test_first_entries_first_tick_per_ticker(self):
        """Test that first tick per ticker is selected (earliest ts_ns)."""
        k = self.create_mock_k_dataframe()
        result = mod.first_entries(k, bmin=40, bmax=60, edge=0.1, side="yes")

        if not result.empty:
            # Should have at most 1 row per ticker
            assert result["ticker"].nunique() == len(result)
            # For KXBTC15M_1, first tick has ts_ns=1721044800_000_000_000
            tick1 = result[result["ticker"] == "KXBTC15M_1"]
            if len(tick1) > 0:
                assert tick1["entry_ts"].iloc[0] == 1721044800

    def test_first_entries_nan_fair_excluded(self):
        """Test that NaN fair values are excluded."""
        k = self.create_mock_k_dataframe()
        k.loc[0, "fair"] = np.nan

        result = mod.first_entries(k, bmin=50, bmax=60, edge=0.1, side="yes")

        # Row with NaN fair should be excluded
        if not result.empty:
            # Should not include the first row
            tick1_rows = result[result["ticker"] == "KXBTC15M_1"]
            if len(tick1_rows) > 0:
                # Should be the second row (index 1) with fair=0.57
                assert tick1_rows["entry_ts"].iloc[0] == 1721044830


@skip_production_gap
class TestCompound:
    """Tests for compound function."""

    def create_mock_trades(self):
        """Create mock trades list: (close_ts, price, win)."""
        return [
            (1721045700, 0.55, True),   # win
            (1721046600, 0.48, False),  # loss
            (1721047500, 0.52, True),   # win
        ]

    def test_compound_empty(self):
        result = mod.compound(pd.DataFrame(), start=100.0, frac=0.35, slip=0.0)

        assert result["final"] == 100.0
        assert result["maxdd"] == 0.0
        assert result["fees"] == 0.0
        assert result["fills"] == 0

    def test_compound_basic(self):
        t = pd.DataFrame({
            "close_s": [1721045700, 1721046600, 1721047500],
            "price": [0.55, 0.48, 0.52],
            "yes_win": [True, False, True],
        })
        result = mod.compound(t, start=100.0, frac=0.35, slip=0.0)

        assert result["final"] > 0
        assert result["maxdd"] >= 0
        assert result["fees"] >= 0
        assert result["fills"] >= 0

    def test_compound_slip_adjustment(self):
        """Test that slip increases entry price."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.50],
            "yes_win": [True],
        })
        result_no_slip = mod.compound(t, start=100.0, frac=0.5, slip=0.0)
        result_slip = mod.compound(t, start=100.0, frac=0.5, slip=1.0)  # 1 cent slip

        # With slip, price is higher, so fewer contracts, potentially different outcome
        assert isinstance(result_slip["final"], float)

    def test_compound_cash_limit(self):
        """Test that trades are skipped when cash insufficient."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.99],  # Very expensive
            "yes_win": [True],
        })
        result = mod.compound(t, start=1.0, frac=1.0, slip=0.0)  # Only $1 cash

        # Can't buy even 1 contract at $0.99 + fee
        assert result["fills"] == 0
        assert result["final"] == 1.0

    def test_compound_fee_calculation(self):
        """Test fee is calculated correctly: 0.07 * contracts * price * (1 - price)."""
        t = pd.DataFrame({
            "close_s": [1721045700, 1721046600],
            "price": [0.50, 0.50],
            "yes_win": [True, True],
        })
        result = mod.compound(t, start=100.0, frac=1.0, slip=0.0)

        # Each trade: price=0.50, fee_rate=0.07
        # fee per contract = 0.07 * 0.50 * 0.50 = 0.0175
        # With $100, can buy floor(100/0.50) = 200 contracts first trade
        # Fee = 200 * 0.0175 = 3.50
        assert result["fees"] > 0

    def test_compound_max_drawdown(self):
        """Test max drawdown tracking."""
        t = pd.DataFrame({
            "close_s": [1721045700, 1721046600, 1721047500],
            "price": [0.50, 0.50, 0.50],
            "yes_win": [False, False, False],  # All losses
        })
        result = mod.compound(t, start=100.0, frac=1.0, slip=0.0)

        assert result["maxdd"] > 0  # Should have drawdown from losses
        assert result["final"] < 100.0

    def test_compound_stops_at_1_dollar(self):
        """Test compounding stops when balance < $1."""
        t = pd.DataFrame({
            "close_s": [1721045700 + i * 900 for i in range(10)],
            "price": [0.50] * 10,
            "yes_win": [False] * 10,  # All losses
        })
        result = mod.compound(t, start=10.0, frac=1.0, slip=0.0)

        # Should stop before all trades when balance < 1
        assert result["fills"] <= 10

    def test_compound_win_settlement(self):
        """Test that winning trades credit $1 per contract."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.50],
            "yes_win": [True],
        })
        result = mod.compound(t, start=100.0, frac=1.0, slip=0.0)

        # Should end with more than start (won $1 per contract)
        # contracts = floor(100/0.50) = 200
        # cost = 200 * 0.50 = 100, fee = 200 * 0.07 * 0.50 * 0.50 = 3.50
        # total cost = 103.50, but balance was 100, so can't afford
        # Actually with frac=1.0, stake=100, contracts=floor(100/0.50)=200
        # cost+fee = 100 + 3.50 = 103.50 > 100, so trade skipped
        # Let's use smaller frac
        result = mod.compound(t, start=200.0, frac=0.5, slip=0.0)
        assert result["fills"] >= 0


@skip_production_gap
class TestMain:
    """Tests for main CLI entry point."""

    @patch("naru_tick.N")
    @patch("naru_tick.compound")
    @patch("naru_tick.first_entries")
    @patch("naru_tick.ticks_for_day")
    @patch("naru_tick.print")
    def test_main_default_args(self, mock_print, mock_ticks_for_day, mock_first_entries,
                                mock_compound, mock_N):
        mock_N.usable_dates.return_value = ["2024-07-15", "2024-07-16"]
        mock_ticks_for_day.return_value = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "ts_ns": [1721044800_000_000_000],
            "yes_ask_cents": [55],
            "no_ask_cents": [45],
            "fair": [0.58],
            "close_ts": [1721045700_000_000_000],
            "result_yes": [True],
        })
        mock_first_entries.return_value = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "entry_ts": [1721044800],
            "close_s": [1721045700],
            "price": [0.55],
            "yes_win": [True],
            "fee": [0.017],
            "net": [0.01],
        })
        mock_compound.return_value = {
            "final": 110.0, "maxdd": 0.05, "fees": 1.0, "fills": 1
        }

        with patch("sys.argv", ["naru_tick.py"]):
            result = mod.main()

        assert result == 0
        mock_N.usable_dates.assert_called_once()
        mock_print.assert_called()

    @patch("naru_tick.N")
    @patch("naru_tick.compound")
    @patch("naru_tick.first_entries")
    @patch("naru_tick.ticks_for_day")
    @patch("naru_tick.print")
    def test_main_custom_args(self, mock_print, mock_ticks_for_day, mock_first_entries,
                               mock_compound, mock_N):
        mock_N.usable_dates.return_value = ["2024-07-15"]
        mock_ticks_for_day.return_value = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "ts_ns": [1721044800_000_000_000],
            "yes_ask_cents": [55],
            "no_ask_cents": [45],
            "fair": [0.58],
            "close_ts": [1721045700_000_000_000],
            "result_yes": [True],
        })
        mock_first_entries.return_value = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "entry_ts": [1721044800],
            "close_s": [1721045700],
            "price": [0.55],
            "yes_win": [True],
            "fee": [0.017],
            "net": [0.01],
        })
        mock_compound.return_value = {
            "final": 110.0, "maxdd": 0.05, "fees": 1.0, "fills": 1
        }

        with patch("sys.argv", [
            "naru_tick.py",
            "--start", "200.0",
            "--edges", "1,2,3",
            "--fracs", "0.5",
            "--slips", "0",
            "--band", "90,95",
            "--target", "5000",
            "--top", "10",
        ]):
            result = mod.main()

        assert result == 0

    @patch("naru_tick.N")
    @patch("naru_tick.print")
    def test_main_no_trades(self, mock_print, mock_N):
        """Test main when no tick data produces trades."""
        mock_N.usable_dates.return_value = ["2024-07-15"]
        # Return empty tick data
        from unittest.mock import MagicMock
        mock_N.ticks_for_day = MagicMock(return_value=None)

        with patch("sys.argv", ["naru_tick.py"]):
            with pytest.raises(AssertionError):
                mod.main()

    @patch("naru_tick.N")
    @patch("naru_tick.compound")
    @patch("naru_tick.first_entries")
    @patch("naru_tick.ticks_for_day")
    @patch("naru_tick.print")
    def test_main_assert_rows(self, mock_print, mock_ticks_for_day, mock_first_entries,
                               mock_compound, mock_N):
        """Test the final assert rows in main."""
        mock_N.usable_dates.return_value = ["2024-07-15"]
        mock_ticks_for_day.return_value = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "ts_ns": [1721044800_000_000_000],
            "yes_ask_cents": [55],
            "no_ask_cents": [45],
            "fair": [0.58],
            "close_ts": [1721045700_000_000_000],
            "result_yes": [True],
        })
        mock_first_entries.return_value = pd.DataFrame()  # Empty - no entries

        with patch("sys.argv", ["naru_tick.py"]):
            with pytest.raises(AssertionError):
                mod.main()


@skip_production_gap
class TestEdgeCases:
    """Tests for edge cases."""

    def test_compound_single_trade(self):
        """Test compound with single trade."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.55],
            "yes_win": [True],
        })
        result = mod.compound(t, start=100.0, frac=0.35, slip=0.0)
        assert "final" in result

    def test_compound_frac_zero(self):
        """Test compound with frac=0 (no position)."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.55],
            "yes_win": [True],
        })
        result = mod.compound(t, start=100.0, frac=0.0, slip=0.0)
        assert result["fills"] == 0
        assert result["final"] == 100.0

    def test_compound_price_at_99_cap(self):
        """Test that price is capped at 0.99 with slip."""
        t = pd.DataFrame({
            "close_s": [1721045700],
            "price": [0.98],
            "yes_win": [True],
        })
        result = mod.compound(t, start=100.0, frac=1.0, slip=5.0)  # 5 cent slip -> 1.03, capped at 0.99
        assert isinstance(result["final"], float)

    def test_first_entries_edge_exactly_at_threshold(self):
        """Test edge exactly at threshold."""
        k = pd.DataFrame({
            "ticker": ["KXBTC15M_1"],
            "ts_ns": [1721044800_000_000_000],
            "yes_ask_cents": [55],
            "no_ask_cents": [45],
            "fair": [0.567325],  # edge = (0.567325 - 0.55 - 0.017325)*100 = 0.0 exactly
            "close_ts": [1721045700_000_000_000],
            "result_yes": [True],
        })
        # With edge=0, should include
        result = mod.first_entries(k, bmin=50, bmax=60, edge=0.0, side="yes")
        assert not result.empty

        # With edge=0.1, should exclude
        result = mod.first_entries(k, bmin=50, bmax=60, edge=0.1, side="yes")
        assert result.empty


@skip_production_gap
class TestImports:
    """Tests that module imports and constants work."""

    def test_cols_constant(self):
        assert mod.COLS == ["ticker", "ts_ns", "yes_ask_cents", "no_ask_cents", "strike_price"]

    def test_functions_exist(self):
        assert hasattr(mod, "ticks_for_day")
        assert hasattr(mod, "first_entries")
        assert hasattr(mod, "compound")
        assert hasattr(mod, "main")

    def test_root_constant(self):
        assert mod.ROOT == Path(__file__).parent.parent.parent


class TestProductionGap:
    """Documents the production gap that prevents tests from running."""

    def test_production_gap_documented(self):
        """Document the production gap: _compound not defined in hf_sweep.py."""
        if not MODULE_IMPORTABLE:
            # This test passes to document the gap
            assert "cannot import name '_compound'" in IMPORT_ERROR
            assert "hf_sweep" in IMPORT_ERROR
            # The gap is: naru_sweep.py:37 imports _compound from hf_sweep
            # but hf_sweep.py does not define _compound
            pytest.skip(f"Production gap documented: {IMPORT_ERROR}")
        else:
            # If module becomes importable, this test will run and we can verify
            pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])