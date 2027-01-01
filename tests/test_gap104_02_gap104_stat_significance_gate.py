#!/usr/bin/env python3
"""DRY-only unit tests for tools/stat_significance_gate.py (GAP104-02).

Covers all public symbols and edge behavior with pure/mocked fixtures.
No live network, keys, services, or production source edits.
"""

import math
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tools.stat_significance_gate as mod


class TestNormalizeVenue:
    """Tests for normalize_venue function."""

    def test_normalizes_kalshi_aliases(self):
        """Test normalizes kalshi venue aliases."""
        assert mod.normalize_venue("kalshi") == "kalshi"
        assert mod.normalize_venue("KALSHI") == "kalshi"
        assert mod.normalize_venue("  kalshi  ") == "kalshi"

    def test_normalizes_polymarket_us_aliases(self):
        """Test normalizes polymarket_us venue aliases."""
        assert mod.normalize_venue("polymarket_us") == "polymarket_us"
        assert mod.normalize_venue("polymarket") == "polymarket_us"
        assert mod.normalize_venue("polymarket-us") == "polymarket_us"
        assert mod.normalize_venue("pmus") == "polymarket_us"
        assert mod.normalize_venue("Polymarket_US") == "polymarket_us"

    def test_returns_unknown_venue_unchanged(self):
        """Test returns unknown venue unchanged (lowercased)."""
        assert mod.normalize_venue("unknown_venue") == "unknown_venue"
        assert mod.normalize_venue("OTHER") == "other"


class TestMakerFeeDollarsPerContract:
    """Tests for maker_fee_dollars_per_contract function."""

    def test_polymarket_us_returns_zero(self):
        """Test Polymarket US returns zero maker fee."""
        assert mod.maker_fee_dollars_per_contract("polymarket_us", 50) == 0.0
        assert mod.maker_fee_dollars_per_contract("polymarket", 50) == 0.0

    def test_kalshi_maker_free_series_returns_zero(self):
        """Test Kalshi maker-free series returns zero."""
        assert mod.maker_fee_dollars_per_contract("kalshi", 50, "KXBTC15M") == 0.0
        assert mod.maker_fee_dollars_per_contract("kalshi", 50, "KXETH15M") == 0.0

    def test_unknown_kalshi_series_raises(self):
        """Test unknown Kalshi series raises ValueError."""
        with pytest.raises(ValueError, match="unknown Kalshi series"):
            mod.maker_fee_dollars_per_contract("kalshi", 50, "KXUNKNOWN15M")

    def test_kalshi_without_ticker_raises(self):
        """Test Kalshi without ticker raises ValueError."""
        with pytest.raises(ValueError, match="Kalshi fee request without a ticker"):
            mod.maker_fee_dollars_per_contract("kalshi", 50, None)

    def test_unknown_venue_raises(self):
        """Test unknown venue raises ValueError."""
        with pytest.raises(ValueError, match="unknown venue"):
            mod.maker_fee_dollars_per_contract("unknown_venue", 50, "ticker")


class TestMakerFeeCentsPerContract:
    """Tests for maker_fee_cents_per_contract function."""

    def test_returns_maker_fee_dollars_times_100(self):
        """Test returns maker_fee_dollars_per_contract * 100."""
        with patch("tools.stat_significance_gate.maker_fee_dollars_per_contract", return_value=0.02):
            result = mod.maker_fee_cents_per_contract("kalshi", 50, "KXBTC15M")
            assert result == 2.0  # 0.02 * 100


class TestFeeCentsForRow:
    """Tests for fee_cents_for_row function."""

    def test_returns_supplied_fee_cents(self):
        """Test returns supplied fee_cents when present."""
        row = {"fee_cents": 5.5}
        result = mod.fee_cents_for_row(row)
        assert result == 5.5

    def test_returns_zero_for_missing_fee_cents(self):
        """Test computes fee when fee_cents not supplied."""
        row = {"venue": "polymarket_us", "entry_price_cents": 50, "ticker": "BTC"}
        result = mod.fee_cents_for_row(row)
        # Polymarket has zero maker fee
        assert result == 0.0

    def test_handles_contracts_column(self):
        """Test uses contracts column when present."""
        row = {
            "venue": "polymarket_us",
            "entry_price_cents": 50,
            "ticker": "BTC",
            "contracts": 10.0,
            "fee_cents": None
        }
        result = mod.fee_cents_for_row(row)
        # Polymarket has zero maker fee
        assert result == 0.0


class TestFeeCentsSeries:
    """Tests for fee_cents_series function."""

    def test_uses_supplied_fee_cents(self):
        """Test uses supplied fee_cents column when present."""
        df = pd.DataFrame({
            "venue": ["polymarket_us", "polymarket_us"],
            "entry_price_cents": [50, 60],
            "ticker": ["BTC", "ETH"],
            "fee_cents": [5.0, 3.0],
        })
        result = mod.fee_cents_series(df)
        assert list(result) == [5.0, 3.0]

    def test_computes_when_fee_cents_missing(self):
        """Test computes fee when fee_cents column missing."""
        df = pd.DataFrame({
            "venue": ["polymarket_us", "polymarket_us"],
            "entry_price_cents": [50, 60],
            "ticker": ["BTC", "ETH"],
        })
        result = mod.fee_cents_series(df)
        # Polymarket has zero maker fee
        assert list(result) == [0.0, 0.0]

    def test_handles_contracts_column(self):
        """Test uses contracts column for computation."""
        df = pd.DataFrame({
            "venue": ["polymarket_us", "kalshi"],
            "entry_price_cents": [50, 60],
            "ticker": ["BTC", "KXBTC15M"],
            "contracts": [2.0, 1.0],
        })
        result = mod.fee_cents_series(df)
        # Polymarket = 0, Kalshi KXBTC15M = 0 (maker free)
        assert list(result) == [0.0, 0.0]


class TestTimeframeFromTicker:
    """Tests for timeframe_from_ticker function."""

    def test_kalshi_ticker_15m(self):
        """Test Kalshi KX<ASSET>15M ticker."""
        assert mod.timeframe_from_ticker("KXBTC15M-26NOV15-50000") == "15m"
        assert mod.timeframe_from_ticker("KXETH15M") == "15m"

    def test_cpc_format(self):
        """Test cpc<ASSET>-updown-<timeframe> format."""
        assert mod.timeframe_from_ticker("cpceth-updown-1h-BTCUSDT") == "1h"
        assert mod.timeframe_from_ticker("cpcbtc-updown-5m") == "5m"

    def test_generic_timeframe_in_parts(self):
        """Test timeframe in later parts of ticker."""
        assert mod.timeframe_from_ticker("BTC-1h-20240101") == "1h"
        assert mod.timeframe_from_ticker("ETH-15m-something") == "15m"

    def test_returns_none_for_no_timeframe(self):
        """Test returns None when no timeframe found."""
        assert mod.timeframe_from_ticker("BTC") is None
        assert mod.timeframe_from_ticker("") is None
        assert mod.timeframe_from_ticker(None) is None


class TestNormalizeFillFrame:
    """Tests for normalize_fill_frame function."""

    def test_validates_required_columns(self):
        """Test validates required columns are present."""
        df = pd.DataFrame({"venue": ["kalshi"]})  # Missing required columns
        with pytest.raises(ValueError, match="missing required columns"):
            mod.normalize_fill_frame(df)

    def test_fills_defaults_for_missing_optional(self):
        """Test fills defaults for missing optional columns."""
        df = pd.DataFrame({
            "venue": ["kalshi"],
            "ticker": ["KXBTC15M"],
            "timeframe": ["15m"],
            "side": ["YES"],
            "entry_price_cents": [50.0],
            "filled": [True],
            "pnl_cents": [10.0],
            "outcome": [1.0],
            "markout_1s_cents": [0.5],
            "markout_5s_cents": [0.3],
            "markout_30s_cents": [0.1],
            "markout_60s_cents": [0.0],
            "sweep_or_noise": ["sweep"],
            "window_id": ["win_1"],
        })
        result = mod.normalize_fill_frame(df)
        assert "contracts" in result.columns
        assert "fee_cents" in result.columns
        assert "entry_ts" in result.columns
        assert "queue_ahead_initial" in result.columns

    def test_normalizes_venue(self):
        """Test normalizes venue column."""
        df = pd.DataFrame({
            "venue": ["KALSHI", "Polymarket_US"],
            "ticker": ["KXBTC15M", "BTC"],
            "timeframe": ["15m", "15m"],
            "side": ["YES", "YES"],
            "entry_price_cents": [50.0, 50.0],
            "filled": [True, True],
            "pnl_cents": [10.0, 5.0],
            "outcome": [1.0, 1.0],
            "markout_1s_cents": [0.5, 0.3],
            "markout_5s_cents": [0.3, 0.2],
            "markout_30s_cents": [0.1, 0.0],
            "markout_60s_cents": [0.0, 0.0],
            "sweep_or_noise": ["sweep", "sweep"],
            "window_id": ["win_1", "win_2"],
        })
        result = mod.normalize_fill_frame(df)
        assert list(result["venue"]) == ["kalshi", "polymarket_us"]

    def test_normalizes_outcome(self):
        """Test normalizes outcome labels to 1.0/0.0."""
        df = pd.DataFrame({
            "venue": ["kalshi"] * 4,
            "ticker": ["KXBTC15M"] * 4,
            "timeframe": ["15m"] * 4,
            "side": ["YES"] * 4,
            "entry_price_cents": [50.0] * 4,
            "filled": [True] * 4,
            "pnl_cents": [10.0] * 4,
            "outcome": ["yes", "no", True, False],
            "markout_1s_cents": [0.5] * 4,
            "markout_5s_cents": [0.3] * 4,
            "markout_30s_cents": [0.1] * 4,
            "markout_60s_cents": [0.0] * 4,
            "sweep_or_noise": ["sweep"] * 4,
            "window_id": ["win_1", "win_2", "win_3", "win_4"],
        })
        result = mod.normalize_fill_frame(df)
        assert list(result["outcome"]) == [1.0, 0.0, 1.0, 0.0]


class TestRowsFromHonestFillSimulator:
    """Tests for rows_from_honest_fill_simulator function."""

    def test_converts_simulator_rows(self):
        """Test converts simulator rows to canonical schema."""
        rows = [{
            "ticker": "KXBTC15M-26NOV15-50000",
            "entry_price_c": 50,
            "filled": True,
            "expiry_pnl_c": 5,
            "order_size": 10,
            "result": "yes",
            "fill_class": "sweep",
            "markout_1s_cents": 0.5,
            "markout_5s_cents": 0.3,
            "markout_30s_cents": 0.1,
            "markout_60s_cents": 0.0,
        }]
        result = mod.rows_from_honest_fill_simulator(rows)
        assert result["venue"].iloc[0] == "kalshi"
        assert result["timeframe"].iloc[0] == "15m"
        assert result["side"].iloc[0] == "YES"
        assert result["entry_price_cents"].iloc[0] == 50
        assert result["filled"].iloc[0] == True
        assert result["pnl_cents"].iloc[0] == 50.0  # 5 * 10
        assert result["outcome"].iloc[0] == 1.0
        assert result["sweep_or_noise"].iloc[0] == "sweep"
        assert result["window_id"].iloc[0] == "KXBTC15M-26NOV15-50000"

    def test_handles_missing_venue(self):
        """Test defaults venue to kalshi when missing."""
        rows = [{
            "ticker": "KXBTC15M",
            "filled": True,
            "expiry_pnl_c": 5,
            "order_size": 10,
            "result": "yes",
            "markout_1s_cents": 0.5,
            "markout_5s_cents": 0.3,
            "markout_30s_cents": 0.1,
            "markout_60s_cents": 0.0,
            "entry_price_c": 50,
            "fill_class": "sweep",
        }]
        result = mod.rows_from_honest_fill_simulator(rows, default_venue="polymarket_us")
        assert result["venue"].iloc[0] == "polymarket_us"

    def test_maps_fill_class(self):
        """Test maps fill_class to sweep_or_noise."""
        rows = [{
            "ticker": "KXBTC15M",
            "filled": True,
            "expiry_pnl_c": 5,
            "order_size": 10,
            "result": "yes",
            "fill_class": "informed_sweep",
            "markout_1s_cents": 0.5,
            "markout_5s_cents": 0.3,
            "markout_30s_cents": 0.1,
            "markout_60s_cents": 0.0,
            "entry_price_c": 50,
        }]
        result = mod.rows_from_honest_fill_simulator(rows)
        assert result["sweep_or_noise"].iloc[0] == "sweep"


class TestLoadCaptureSlices:
    """Tests for load_capture_slices function."""

    def test_loads_jsonl_lines(self, tmp_path):
        """Test loads JSONL lines from file."""
        p = tmp_path / "capture.jsonl"
        p.write_text('{"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50, "filled": true, "outcome": "yes", "pnl_cents": 10.0, "side": "YES", "sweep_or_noise": "sweep", "timeframe": "15m", "window_id": "win_1", "markout_1s_cents": 0.5, "markout_5s_cents": 0.3, "markout_30s_cents": 0.1, "markout_60s_cents": 0.0}\n{"venue": "polymarket", "ticker": "BTC", "entry_price_cents": 60, "filled": true, "outcome": "yes", "pnl_cents": 5.0, "side": "YES", "sweep_or_noise": "sweep", "timeframe": "15m", "window_id": "win_2", "markout_1s_cents": 0.5, "markout_5s_cents": 0.3, "markout_30s_cents": 0.1, "markout_60s_cents": 0.0}\n')
        
        result = mod.load_capture_slices(str(p))
        assert len(result) == 2
        assert result["venue"].iloc[0] == "kalshi"
        assert result["venue"].iloc[1] == "polymarket_us"

    def test_skips_non_fill_records(self, tmp_path):
        """Test skips records with record_type != fill."""
        p = tmp_path / "capture.jsonl"
        p.write_text('{"record_type": "fill", "venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50, "filled": true, "outcome": "yes", "pnl_cents": 10.0, "side": "YES", "sweep_or_noise": "sweep", "timeframe": "15m", "window_id": "win_1", "markout_1s_cents": 0.5, "markout_5s_cents": 0.3, "markout_30s_cents": 0.1, "markout_60s_cents": 0.0}\n{"record_type": "meta", "venue": "kalshi"}\n')
        
        result = mod.load_capture_slices(str(p))
        assert len(result) == 1
        assert result["venue"].iloc[0] == "kalshi"


class TestWriteReadFillPartition:
    """Tests for write_fill_partition and read_fill_partitions."""

    def test_write_and_read_partition(self, tmp_path):
        """Test writes and reads partition correctly."""
        df = pd.DataFrame({
            "venue": ["kalshi", "kalshi"],
            "ticker": ["KXBTC15M", "KXETH15M"],
            "timeframe": ["15m", "15m"],
            "side": ["YES", "YES"],
            "entry_price_cents": [50.0, 60.0],
            "filled": [True, True],
            "pnl_cents": [10.0, 5.0],
            "outcome": [1.0, 0.0],
            "markout_1s_cents": [0.5, 0.3],
            "markout_5s_cents": [0.3, 0.2],
            "markout_30s_cents": [0.1, 0.0],
            "markout_60s_cents": [0.0, 0.0],
            "sweep_or_noise": ["sweep", "sweep"],
            "window_id": ["win_1", "win_2"],
        })
        paths = mod.write_fill_partition(df, root=tmp_path)
        assert len(paths) == 1
        
        read_df = mod.read_fill_partitions(tmp_path)
        assert len(read_df) == 2
        assert list(read_df["ticker"]) == ["KXBTC15M", "KXETH15M"]

    def test_filters_by_venue_and_timeframe(self, tmp_path):
        """Test read_fill_partitions filters by venue and timeframe."""
        df = pd.DataFrame({
            "venue": ["kalshi", "polymarket_us"],
            "ticker": ["KXBTC15M", "BTC"],
            "timeframe": ["15m", "1h"],
            "side": ["YES", "YES"],
            "entry_price_cents": [50.0, 50.0],
            "filled": [True, True],
            "pnl_cents": [10.0, 5.0],
            "outcome": [1.0, 0.0],
            "markout_1s_cents": [0.5, 0.3],
            "markout_5s_cents": [0.3, 0.2],
            "markout_30s_cents": [0.1, 0.0],
            "markout_60s_cents": [0.0, 0.0],
            "sweep_or_noise": ["sweep", "sweep"],
            "window_id": ["win_1", "win_2"],
        })
        mod.write_fill_partition(df, root=tmp_path)
        
        # Filter by venue
        kalshi_df = mod.read_fill_partitions(tmp_path, venue="kalshi")
        assert len(kalshi_df) == 1
        assert kalshi_df["venue"].iloc[0] == "kalshi"
        
        # Filter by timeframe
        tf_15m = mod.read_fill_partitions(tmp_path, timeframe="15m")
        assert len(tf_15m) == 1
        assert tf_15m["timeframe"].iloc[0] == "15m"


class TestBucketCounts:
    """Tests for bucket_counts function."""

    def test_counts_fills_and_resolved_expiries(self):
        """Test counts fills and resolved expiries per bucket."""
        df = pd.DataFrame({
            "venue": ["kalshi", "kalshi", "kalshi", "polymarket_us"],
            "timeframe": ["15m", "15m", "1h", "15m"],
            "filled": [True, True, False, True],
            "outcome": [1.0, np.nan, 1.0, 1.0],
            "window_id": ["win_1", "win_2", "win_3", "win_4"],
            "ticker": ["KXBTC15M", "KXBTC15M", "KXBTC1h", "BTC"],
        })
        counts = mod.bucket_counts(df)
        
        # kalshi|15m: 2 fills (1 filled), 1 resolved expiry (win_1)
        assert counts[("kalshi", "15m")]["n_fill_rows"] == 2
        assert counts[("kalshi", "15m")]["n_filled"] == 2
        assert counts[("kalshi", "15m")]["n_resolved_expiries"] == 1
        
        # kalshi|1h: 1 fill (0 filled), 1 resolved expiry
        assert counts[("kalshi", "1h")]["n_fill_rows"] == 1
        assert counts[("kalshi", "1h")]["n_filled"] == 0
        assert counts[("kalshi", "1h")]["n_resolved_expiries"] == 1
        
        # polymarket_us|15m: 1 fill (1 filled), 1 resolved expiry
        assert counts[("polymarket_us", "15m")]["n_fill_rows"] == 1
        assert counts[("polymarket_us", "15m")]["n_filled"] == 1
        assert counts[("polymarket_us", "15m")]["n_resolved_expiries"] == 1


class TestSampleGate:
    """Tests for sample_gate function."""

    def _make_base_df(self, n=600):
        """Helper to create base DataFrame with all required columns."""
        return pd.DataFrame({
            "venue": ["kalshi"] * 300 + ["polymarket_us"] * 300,
            "timeframe": ["15m"] * 600,
            "filled": [True] * 600,
            "outcome": [1.0] * 600,
            "window_id": [f"win_{i}" for i in range(600)],
            "ticker": ["KXBTC15M"] * 300 + ["BTC"] * 300,
            "entry_price_cents": [50.0] * 600,
            "pnl_cents": [10.0] * 600,
            "side": ["YES"] * 600,
            "sweep_or_noise": ["sweep"] * 600,
            "markout_1s_cents": [0.5] * 600,
            "markout_5s_cents": [0.3] * 600,
            "markout_30s_cents": [2.0] * 600,
            "markout_60s_cents": [1.0] * 600,
        })

    def test_passes_when_floors_met(self):
        """Test passes when both floors met."""
        df = self._make_base_df(600)
        result = mod.sample_gate(df, min_fills=100, min_expiries=50)
        
        assert result["global"]["promote"] is True
        assert result["global"]["blocked"] is False
        assert "kalshi|15m" in result["buckets"]
        assert "polymarket_us|15m" in result["buckets"]

    def test_blocks_when_fill_floor_not_met(self):
        """Test blocks when fill floor not met."""
        df = pd.DataFrame({
            "venue": ["kalshi"] * 50,
            "timeframe": ["15m"] * 50,
            "filled": [True] * 50,
            "outcome": [1.0] * 50,
            "window_id": [f"win_{i}" for i in range(50)],
            "ticker": ["KXBTC15M"] * 50,
            "entry_price_cents": [50.0] * 50,
            "pnl_cents": [10.0] * 50,
            "side": ["YES"] * 50,
            "sweep_or_noise": ["sweep"] * 50,
            "markout_1s_cents": [0.5] * 50,
            "markout_5s_cents": [0.3] * 50,
            "markout_30s_cents": [2.0] * 50,
            "markout_60s_cents": [1.0] * 50,
        })
        result = mod.sample_gate(df, min_fills=100, min_expiries=50)
        
        assert result["global"]["promote"] is False
        assert result["global"]["blocked"] is True
        assert "bucket(s) below floor" in str(result["global"]["reasons"])

    def test_blocks_when_expiry_floor_not_met(self):
        """Test blocks when expiry floor not met."""
        df = pd.DataFrame({
            "venue": ["kalshi"] * 300,
            "timeframe": ["15m"] * 300,
            "filled": [True] * 300,
            "outcome": [1.0] * 300,
            "window_id": ["win_1"] * 300,  # Only 1 unique expiry
            "ticker": ["KXBTC15M"] * 300,
            "entry_price_cents": [50.0] * 300,
            "pnl_cents": [10.0] * 300,
            "side": ["YES"] * 300,
            "sweep_or_noise": ["sweep"] * 300,
            "markout_1s_cents": [0.5] * 300,
            "markout_5s_cents": [0.3] * 300,
            "markout_30s_cents": [2.0] * 300,
            "markout_60s_cents": [1.0] * 300,
        })
        result = mod.sample_gate(df, min_fills=100, min_expiries=50)
        
        assert result["global"]["promote"] is False
        assert result["global"]["blocked"] is True

    def test_handles_empty_buckets(self):
        """Test handles empty buckets gracefully."""
        df = pd.DataFrame({
            "venue": ["kalshi"] * 100,
            "timeframe": ["15m"] * 100,
            "filled": [True] * 100,
            "outcome": [1.0] * 100,
            "window_id": [f"win_{i}" for i in range(100)],
            "ticker": ["KXBTC15M"] * 100,
            "entry_price_cents": [50.0] * 100,
            "pnl_cents": [10.0] * 100,
            "side": ["YES"] * 100,
            "sweep_or_noise": ["sweep"] * 100,
            "markout_1s_cents": [0.5] * 100,
            "markout_5s_cents": [0.3] * 100,
            "markout_30s_cents": [2.0] * 100,
            "markout_60s_cents": [1.0] * 100,
        })
        result = mod.sample_gate(df)
        
        # Other declared buckets should be empty
        assert "kalshi|1h" in result["buckets"]
        assert "polymarket_us|15m" in result["buckets"]
        assert result["buckets"]["kalshi|1h"]["has_data"] is False


class TestHonestFillPnlCents:
    """Tests for honest_fill_pnl_cents function."""

    def test_returns_net_pnl_minus_fees(self):
        """Test returns pnl_cents minus fees for filled rows."""
        df = pd.DataFrame({
            "venue": ["polymarket_us", "polymarket_us"],
            "filled": [True, True],
            "pnl_cents": [10.0, 5.0],
            "entry_price_cents": [50, 60],
            "ticker": ["BTC", "ETH"],
            "side": ["YES", "YES"],
            "sweep_or_noise": ["sweep", "sweep"],
            "window_id": ["win_1", "win_2"],
            "markout_1s_cents": [0.5, 0.3],
            "markout_5s_cents": [0.3, 0.2],
            "markout_30s_cents": [2.0, 1.0],
            "markout_60s_cents": [1.0, 0.5],
            "outcome": [1.0, 1.0],
        })
        result = mod.honest_fill_pnl_cents(df)
        # Polymarket has zero maker fee
        assert list(result) == [10.0, 5.0]


class TestEquityMetrics:
    """Tests for equity_metrics function."""

    def test_returns_empty_for_empty_input(self):
        """Test returns empty metrics for empty input."""
        result = mod.equity_metrics([], [])
        assert result["n_trades"] == 0
        assert math.isnan(result["mean_net_pnl_cents"])
        assert result["sharpe"] == 0.0

    def test_computes_metrics_correctly(self):
        """Test computes equity metrics correctly."""
        # Varying returns to get positive sharpe
        pnl = [10.0, 20.0, 5.0, 15.0, 10.0]
        price = [50.0, 50.0, 50.0, 50.0, 50.0]
        result = mod.equity_metrics(pnl, price)
        
        assert result["n_trades"] == 5
        assert result["mean_net_pnl_cents"] == 12.0
        assert result["win_rate_pct"] == 100.0
        assert result["total_return_pct"] > 0
        # Sharpe should be > 0 with varying returns
        assert result["sharpe"] >= 0


class TestTradeLevelStatistics:
    """Tests for trade_level_statistics function."""

    def test_computes_bucket_stats(self):
        """Test computes statistics per bucket."""
        df = pd.DataFrame({
            "venue": ["kalshi"] * 10 + ["polymarket_us"] * 10,
            "timeframe": ["15m"] * 20,
            "filled": [True] * 20,
            "pnl_cents": [10.0] * 20,
            "entry_price_cents": [50.0] * 20,
            "outcome": [1.0] * 20,
            "ticker": ["KXBTC15M"] * 10 + ["BTC"] * 10,
            "side": ["YES"] * 20,
            "sweep_or_noise": ["sweep"] * 20,
            "window_id": [f"win_{i}" for i in range(20)],
            "markout_1s_cents": [0.5] * 20,
            "markout_5s_cents": [0.3] * 20,
            "markout_30s_cents": [0.1] * 20,
            "markout_60s_cents": [0.0] * 20,
        })
        stats = mod.trade_level_statistics(df)
        
        assert "kalshi|15m" in stats
        assert "polymarket_us|15m" in stats
        assert stats["kalshi|15m"]["ev_cents_per_contract"] > 0


class TestGeometricBlockLengths:
    """Tests for geometric_block_lengths function."""

    def test_returns_positive_integers(self):
        """Test returns positive integers with correct mean."""
        rng = np.random.default_rng(42)
        lengths = mod.geometric_block_lengths(10.0, 1000, rng)
        
        assert np.all(lengths >= 1)
        assert np.mean(lengths) > 5  # Should be around 10
        assert np.mean(lengths) < 15


class TestStationaryBlockIndices:
    """Tests for stationary_block_indices function."""

    def test_returns_length_n_indices(self):
        """Test returns length-n index array."""
        rng = np.random.default_rng(42)
        idx = mod.stationary_block_indices(100, 10.0, rng)
        
        assert idx.shape == (100,)
        assert np.all(idx >= 0)
        assert np.all(idx < 100)


class TestStationaryBlockBootstrap:
    """Tests for stationary_block_bootstrap function."""

    def test_returns_lcb95(self):
        """Test returns LCB95 for positive values."""
        values = [10.0, 11.0, 9.0, 10.5, 9.5] * 20  # Varying values
        result = mod.stationary_block_bootstrap(values, n_boot=100, mean_block=10.0, seed=42)
        
        assert result["n"] == 100
        assert result["lcb95"] > 0
        assert result["lcb95"] <= result["mean"]

    def test_returns_nan_for_empty(self):
        """Test returns NaN for empty input."""
        result = mod.stationary_block_bootstrap([], n_boot=100, seed=42)
        
        assert result["n"] == 0
        assert math.isnan(result["lcb95"])
        assert math.isnan(result["mean"])

    def test_frac_below_zero(self):
        """Test frac_below_zero for negative values."""
        values = [-5.0] * 50 + [10.0] * 50  # Mixed
        result = mod.stationary_block_bootstrap(values, n_boot=100, seed=42)
        
        assert 0 < result["frac_below_zero"] < 1


class TestBootstrapEvLcb:
    """Tests for bootstrap_ev_lcb function."""

    def test_returns_lcb95_for_bucket(self):
        """Test returns LCB95 for bucket."""
        # Use varying values so LCB95 < mean
        pnl_values = [10.0, 11.0, 9.0, 10.5, 9.5] * 20
        rows_df = pd.DataFrame({
            "venue": ["polymarket_us"] * 100,
            "timeframe": ["15m"] * 100,
            "filled": [True] * 100,
            "pnl_cents": pnl_values,
            "contracts": [1.0] * 100,
            "entry_price_cents": [50] * 100,
            "ticker": ["BTC"] * 100,
            "side": ["YES"] * 100,
            "sweep_or_noise": ["sweep"] * 100,
            "window_id": [f"win_{i}" for i in range(100)],
            "markout_1s_cents": [0.5] * 100,
            "markout_5s_cents": [0.3] * 100,
            "markout_30s_cents": [2.0] * 100,
            "markout_60s_cents": [1.0] * 100,
            "outcome": [1.0] * 100,
        })
        result = mod.bootstrap_ev_lcb(rows_df, n_boot=100, seed=42)
        
        assert result["n"] == 100
        assert result["ev_cents_per_contract"] > 0
        assert result["lcb95_cents_per_contract"] > 0
        assert result["lcb95_cents_per_contract"] < result["ev_cents_per_contract"]


class TestBenjaminiHochberg:
    """Tests for benjamini_hochberg function."""

    def test_empty_input(self):
        """Test handles empty input."""
        result = mod.benjamini_hochberg([])
        assert result["n_tests"] == 0
        assert len(result["reject"]) == 0

    def test_rejects_low_p_values(self):
        """Test rejects tests with low p-values."""
        p_values = [0.001, 0.01, 0.03, 0.2, 0.5]
        result = mod.benjamini_hochberg(p_values, alpha=0.05)
        
        assert result["n_tests"] == 5
        assert bool(result["reject"][0]) is True  # 0.001 rejected
        assert bool(result["reject"][1]) is True  # 0.01 rejected
        assert bool(result["reject"][2]) is True  # 0.03 rejected

    def test_no_false_positives_when_all_high(self):
        """Test no rejections when all p-values high."""
        p_values = [0.5, 0.6, 0.7, 0.8, 0.9]
        result = mod.benjamini_hochberg(p_values, alpha=0.05)
        
        assert not any(result["reject"])


class TestSubbandBands:
    """Tests for subband_bands function."""

    def test_slices_into_bands(self):
        """Test slices filled rows into price bands."""
        df = pd.DataFrame({
            "filled": [True] * 10,
            "pnl_cents": [10.0] * 10,
            "entry_price_cents": [72, 74, 76, 78, 82, 71, 79, 80, 84, 75],
        })
        bands = mod.subband_bands(df, bands=[(70, 75), (75, 80), (80, 85)])
        
        assert len(bands) == 3
        # 70-75: 72, 74, 71, 75 = 4 (inclusive upper bound)
        # 75-80: 76, 78, 79, 80, 75 = 5 (inclusive upper bound)
        # 80-85: 82, 84, 80 = 3 (inclusive upper bound, 80 falls in both 75-80 and 80-85)
        assert len(bands[0][1]) == 4
        assert len(bands[1][1]) == 5
        assert len(bands[2][1]) == 3


class TestSweepSubbandsWithFdr:
    """Tests for sweep_subbands_with_fdr function."""

    def test_runs_fdr_on_subbands(self):
        """Test runs FDR correction on subbands."""
        df = pd.DataFrame({
            "venue": ["polymarket_us"] * 100,
            "timeframe": ["15m"] * 100,
            "filled": [True] * 100,
            "pnl_cents": [10.0] * 100,
            "entry_price_cents": [75] * 100,
            "contracts": [1.0] * 100,
            "ticker": ["BTC"] * 100,
            "side": ["YES"] * 100,
            "sweep_or_noise": ["sweep"] * 100,
            "window_id": [f"win_{i}" for i in range(100)],
            "markout_1s_cents": [0.5] * 100,
            "markout_5s_cents": [0.3] * 100,
            "markout_30s_cents": [2.0] * 100,
            "markout_60s_cents": [1.0] * 100,
            "outcome": [1.0] * 100,
        })
        result = mod.sweep_subbands_with_fdr(df, n_boot=100, seed=42)
        
        assert "bands" in result
        assert "bh" in result
        assert result["n_promotable"] >= 0


class TestPassCriteria:
    """Tests for pass_criteria function."""

    def test_go_when_all_checks_pass(self):
        """Test GO verdict when all checks pass."""
        bucket_stats = {"max_dd_pct": 5.0}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        
        result = mod.pass_criteria(
            bucket_stats=bucket_stats,
            sample_gate_result=sample_gate_result,
            lcb95_cents_per_contract=5.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        
        assert result["verdict"] == "GO"
        assert result["ready"] is True
        assert len(result["reasons"]) == 0

    def test_no_go_when_lcb_negative(self):
        """Test NO-GO when LCB95 negative."""
        bucket_stats = {"max_dd_pct": 5.0}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        
        result = mod.pass_criteria(
            bucket_stats=bucket_stats,
            sample_gate_result=sample_gate_result,
            lcb95_cents_per_contract=-1.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        
        assert result["verdict"] == "NO-GO"
        assert result["ready"] is False
        assert any("LCB95" in r for r in result["reasons"])

    def test_no_go_when_markout_negative(self):
        """Test NO-GO when 30s markout negative."""
        bucket_stats = {"max_dd_pct": 5.0}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        
        result = mod.pass_criteria(
            bucket_stats=bucket_stats,
            sample_gate_result=sample_gate_result,
            lcb95_cents_per_contract=5.0,
            markout_30s_cents=-1.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        
        assert result["verdict"] == "NO-GO"
        assert any("markout_30s" in r for r in result["reasons"])

    def test_no_go_when_expiry_markout_negative(self):
        """Test NO-GO when expiry markout negative."""
        bucket_stats = {"max_dd_pct": 5.0}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        
        result = mod.pass_criteria(
            bucket_stats=bucket_stats,
            sample_gate_result=sample_gate_result,
            lcb95_cents_per_contract=5.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=-1.0,
            max_dd_pct=5.0,
        )
        
        assert result["verdict"] == "NO-GO"
        assert any("expiry markout" in r for r in result["reasons"])

    def test_no_go_when_drawdown_exceeds_shield(self):
        """Test NO-GO when drawdown exceeds shield."""
        bucket_stats = {"max_dd_pct": 12.0}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        
        result = mod.pass_criteria(
            bucket_stats=bucket_stats,
            sample_gate_result=sample_gate_result,
            lcb95_cents_per_contract=5.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=12.0,
        )
        
        assert result["verdict"] == "NO-GO"
        assert any("drawdown" in r for r in result["reasons"])


class TestEvaluateBucket:
    """Tests for evaluate_bucket function."""

    def test_runs_full_pipeline(self):
        """Test runs full Phase-2 pipeline for one bucket."""
        rows_df = pd.DataFrame({
            "venue": ["polymarket_us"] * 500,
            "timeframe": ["15m"] * 500,
            "filled": [True] * 500,
            "pnl_cents": [10.0] * 500,
            "entry_price_cents": [50] * 500,
            "outcome": [1.0] * 500,
            "contracts": [1.0] * 500,
            "ticker": ["BTC"] * 500,
            "side": ["YES"] * 500,
            "sweep_or_noise": ["sweep"] * 500,
            "window_id": [f"win_{i}" for i in range(500)],
            "markout_1s_cents": [0.5] * 500,
            "markout_5s_cents": [0.3] * 500,
            "markout_30s_cents": [2.0] * 500,
            "markout_60s_cents": [1.0] * 500,
            "outcome": [1.0] * 500,
        })
        result = mod.evaluate_bucket(rows_df, "polymarket_us", "15m", n_boot=100, seed=42)
        
        assert "bucket" in result
        assert "stats" in result
        assert "sample_gate" in result
        assert "bootstrap" in result
        assert "criteria" in result
        assert result["bucket"] == "polymarket_us|15m"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])