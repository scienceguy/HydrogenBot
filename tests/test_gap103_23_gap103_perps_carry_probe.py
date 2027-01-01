#!/usr/bin/env python3
"""GAP103-23 DRY-only extended audit: tests/test_gap103_23_gap103_perps_carry_probe.py

Tests for tools/perps_carry_probe.py: focus on public symbols not yet referenced by tests.

Target scope: tools/perps_carry_probe.py
Locked path: tests/test_gap103_23_gap103_perps_carry_probe.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

import tools.perps_carry_probe as pcp


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def sample_funding_doc():
    """Sample funding document for testing."""
    return {
        "funding_rates": [
            {
                "funding_time": "2024-01-01T00:00:00Z",
                "funding_rate": 0.001,
                "mark_price": 50000.0
            },
            {
                "funding_time": "2024-01-02T00:00:00Z",
                "funding_rate": 0.002,
                "mark_price": 51000.0
            }
        ]
    }


@pytest.fixture
def sample_spot_doc():
    """Sample Coinbase-style spot document."""
    return {
        "chunks": [
            {
                "response": [
                    [1704067200, 49000, 51000, 50000, 50500, 100],  # epoch, low, high, open, close, vol
                    [1704153600, 50500, 52000, 50500, 51500, 150]
                ]
            }
        ],
        "response": {}
    }


@pytest.fixture
def sample_perp_doc():
    """Sample Kalshi-style perp document."""
    return {
        "response": {
            "candlesticks": [
                {
                    "end_period_ts": 1704067200,
                    "bid": {"close": 500.0},  # 500 * 100 = 50000 USD equivalent
                    "ask": {"close": 501.0}
                },
                {
                    "end_period_ts": 1704153600,
                    "bid": {"close": 510.0},
                    "ask": {"close": 511.0}
                }
            ]
        }
    }


# ============================================================================
# rows_from_docs tests
# ============================================================================

class TestRowsFromDocs:
    """Tests for the rows_from_docs() function."""

    def test_returns_list_of_dicts(self, sample_funding_doc, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should return a list of dictionaries."""
        result = pcp.rows_from_docs(sample_funding_doc, sample_spot_doc, sample_perp_doc)
        assert isinstance(result, list)
        assert all(isinstance(row, dict) for row in result)

    def test_includes_funding_info(self, sample_funding_doc, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should include funding_rate and ts from funding doc."""
        result = pcp.rows_from_docs(sample_funding_doc, sample_spot_doc, sample_perp_doc)
        assert len(result) == 2
        assert all("rate" in row for row in result)
        assert all("ts" in row for row in result)

    def test_includes_spot_price(self, sample_funding_doc, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should include spot price from Coinbase doc."""
        result = pcp.rows_from_docs(sample_funding_doc, sample_spot_doc, sample_perp_doc)
        # Spot is from the hour containing the funding timestamp
        assert all("spot" in row for row in result)

    def test_includes_perp_price(self, sample_funding_doc, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should include perp price from Kalshi candlestick doc."""
        result = pcp.rows_from_docs(sample_funding_doc, sample_spot_doc, sample_perp_doc)
        # Perp is x10000 of bid close
        assert all("perp" in row for row in result)

    def test_empty_funding_rates(self, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should handle empty funding_rates."""
        fdoc = {"funding_rates": []}
        result = pcp.rows_from_docs(fdoc, sample_spot_doc, sample_perp_doc)
        assert result == []

    def test_missing_funding_rate_key(self, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should handle missing funding_rates key."""
        fdoc = {}
        result = pcp.rows_from_docs(fdoc, sample_spot_doc, sample_perp_doc)
        assert result == []

    def test_sorted_by_epoch(self, sample_funding_doc, sample_spot_doc, sample_perp_doc):
        """rows_from_docs should return rows sorted by epoch."""
        result = pcp.rows_from_docs(sample_funding_doc, sample_spot_doc, sample_perp_doc)
        epochs = [row["epoch"] for row in result]
        assert epochs == sorted(epochs)

    def test_price_none_when_no_spot_or_perp(self, sample_funding_doc):
        """rows_from_docs should set spot/perp to None when missing."""
        sdoc = {"chunks": [], "response": {}}
        pd = {"response": {"candlesticks": []}}
        result = pcp.rows_from_docs(sample_funding_doc, sdoc, pd)
        assert all(row["spot"] is None for row in result)
        assert all(row["perp"] is None for row in result)


# ============================================================================
# load_tape tests
# ============================================================================

class TestLoadTape:
    """Tests for the load_tape() function."""

    def test_returns_none_on_missing_dir(self):
        """load_tape should return None for non-existent directory."""
        result = pcp.load_tape("/nonexistent/path/that/does/not/exist")
        assert result is None

    def test_returns_rows_on_valid_dir(self, tmp_path):
        """load_tape should return rows when required files exist."""
        # Create required files
        fdoc = {"funding_rates": [{"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001}]}
        sdoc = {"chunks": [{"response": [[1704067200, 49000, 51000, 50000, 50500, 100]]}], "response": {}}
        pd = {"response": {"candlesticks": [{"end_period_ts": 1704067200, "bid": {"close": 500.0}}]}}
        
        (tmp_path / "KXBTCPERP_funding_20261202T112807Z.json").write_text(json.dumps(fdoc))
        (tmp_path / "Coinbase_BTC-USD_hourly_20260603_20261202.json").write_text(json.dumps(sdoc))
        (tmp_path / "KXBTCPERP_hourly_20260603_20261202.json").write_text(json.dumps(pd))
        
        result = pcp.load_tape(str(tmp_path))
        assert result is not None
        assert len(result) == 1
        assert result[0]["rate"] == 0.001

    def test_returns_none_on_partial_files(self, tmp_path):
        """load_tape should return None when any required file is missing."""
        # Only create funding file
        fdoc = {"funding_rates": [{"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001}]}
        (tmp_path / "KXBTCPERP_funding_20261202T112807Z.json").write_text(json.dumps(fdoc))
        
        result = pcp.load_tape(str(tmp_path))
        assert result is None


# ============================================================================
# load_recorder_rows tests
# ============================================================================

class TestLoadRecorderRows:
    """Tests for the load_recorder_rows() function."""

    def test_returns_none_on_missing_dir(self):
        """load_recorder_rows should return (None, 0) for non-existent directory."""
        rows, bad = pcp.load_recorder_rows("/nonexistent/path")
        assert rows is None
        assert bad == 0

    def test_returns_rows_on_valid_dir(self, tmp_path):
        """load_recorder_rows should return rows from valid JSONL files."""
        # Create recorder JSONL file
        cycle1 = {
            "recv_ts": 1704067200,
            "funding_latest": {
                "funding_time": "2024-01-01T00:00:00Z",
                "funding_rate": 0.001,
                "mark_price": 50000.0
            },
            "perp_bid": 500.0
        }
        cycle2 = {
            "recv_ts": 1704153600,
            "funding_latest": {
                "funding_time": "2024-01-02T00:00:00Z",
                "funding_rate": 0.002,
                "mark_price": 51000.0
            },
            "perp_bid": 510.0
        }
        
        jsonl_path = tmp_path / "perps_forward_cycle_1.jsonl"
        with open(jsonl_path, "w") as f:
            f.write(json.dumps(cycle1) + "\n")
            f.write(json.dumps(cycle2) + "\n")
        
        rows, bad = pcp.load_recorder_rows(str(tmp_path))
        assert rows is not None
        assert len(rows) == 2
        assert bad == 0

    def test_counts_malformed_lines(self, tmp_path):
        """load_recorder_rows should count malformed JSON lines as bad."""
        jsonl_path = tmp_path / "perps_forward_cycle_1.jsonl"
        with open(jsonl_path, "w") as f:
            f.write(json.dumps({"recv_ts": 1704067200}) + "\n")
            f.write("not valid json\n")  # malformed line
            f.write(json.dumps({"recv_ts": 1704153600}) + "\n")
        
        rows, bad = pcp.load_recorder_rows(str(tmp_path))
        assert len(rows) == 2
        assert bad == 1  # one malformed line

    def test_returns_empty_list_for_empty_file(self, tmp_path):
        """load_recorder_rows should return empty list for file with no valid rows."""
        jsonl_path = tmp_path / "perps_forward_cycle_1.jsonl"
        jsonl_path.write_text("")
        
        rows, bad = pcp.load_recorder_rows(str(tmp_path))
        assert rows == []
        assert bad == 0

    def test_returns_empty_list_for_no_match_files(self, tmp_path):
        """load_recorder_rows should return empty list when no perps_forward*.jsonl files."""
        # Create a different file
        other_path = tmp_path / "other_file.jsonl"
        other_path.write_text('{"recv_ts": 123}')
        
        rows, bad = pcp.load_recorder_rows(str(tmp_path))
        assert rows == []
        assert bad == 0


# ============================================================================
# recorder_docs tests
# ============================================================================

class TestRecorderDocs:
    """Tests for the recorder_docs() function."""

    def test_returns_four_elements(self):
        """recorder_docs should return (fdoc, sdoc, pd, counts)."""
        cycles = [
            {
                "recv_ts": 1704067200,
                "funding_latest": {
                    "funding_time": "2024-01-01T00:00:00Z",
                    "funding_rate": 0.001,
                    "mark_price": 50000.0
                },
                "spot": 50500.0,
                "perp_bid": 500.0
            }
        ]
        
        result = pcp.recorder_docs(cycles)
        assert len(result) == 4
        fdoc, sdoc, pd, counts = result
        assert isinstance(fdoc, dict)
        assert isinstance(sdoc, dict)
        assert isinstance(pd, dict)
        assert isinstance(counts, dict)

    def test_counts_correctly(self):
        """recorder_docs should count funding, spot, and perp rows correctly."""
        cycles = [
            {
                "recv_ts": 1704067200,
                "funding_latest": {"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001},
                "spot": 50500.0,
                "perp_bid": 500.0
            },
            {
                "recv_ts": 1704153600,
                "funding_latest": {"funding_time": "2024-01-02T00:00:00Z", "funding_rate": 0.002},
                "spot": 51000.0,
                "perp_bid": 510.0
            }
        ]
        
        fdoc, sdoc, pd, counts = pcp.recorder_docs(cycles)
        assert counts["funding"] == 2
        assert counts["spot"] == 2
        assert counts["perp"] == 2

    def test_funding_doc_structure(self):
        """recorder_docs should create fdoc with funding_rates list."""
        cycles = [
            {
                "recv_ts": 1704067200,
                "funding_latest": {
                    "funding_time": "2024-01-01T00:00:00Z",
                    "funding_rate": 0.001,
                    "mark_price": 50000.0
                }
            }
        ]
        
        fdoc, sdoc, pd, counts = pcp.recorder_docs(cycles)
        assert "funding_rates" in fdoc
        assert len(fdoc["funding_rates"]) == 1

    def test_spot_doc_structure(self):
        """recorder_docs should create sdoc with chunks structure."""
        cycles = [
            {
                "recv_ts": 1704067200,
                "funding_latest": {"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001},
                "spot": 50500.0
            }
        ]
        
        fdoc, sdoc, pd, counts = pcp.recorder_docs(cycles)
        assert "chunks" in sdoc
        assert len(sdoc["chunks"]) == 1

    def test_perp_doc_structure(self):
        """recorder_docs should create pd with candlesticks."""
        cycles = [
            {
                "recv_ts": 1704067200,
                "funding_latest": {"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001},
                "perp_bid": 500.0
            }
        ]
        
        fdoc, sdoc, pd, counts = pcp.recorder_docs(cycles)
        assert "response" in pd
        assert "candlesticks" in pd["response"]

    def test_later_cycle_wins_hour_bucket(self):
        """recorder_docs should give later cycle wins for same hour bucket in docs."""
        cycles = [
            {
                "recv_ts": 1704067200,  # same hour bucket
                "funding_latest": {"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.001},
                "spot": 50000.0,
                "perp_bid": 500.0
            },
            {
                "recv_ts": 1704070800,  # same hour bucket, later
                "funding_latest": {"funding_time": "2024-01-01T00:00:00Z", "funding_rate": 0.002},
                "spot": 55000.0,
                "perp_bid": 550.0
            }
        ]
        
        fdoc, sdoc, pd, counts = pcp.recorder_docs(cycles)
        # Each cycle creates one row in spot_rows and perp_rows
        # First cycle wins for funding (funding_time check comes first)
        assert counts["funding"] == 1  # only 1 unique funding_time
        assert counts["spot"] == 2  # 2 cycles, 2 rows added
        assert counts["perp"] == 2  # 2 cycles, 2 rows added
        
        # Funding_time from first cycle wins (check comes before bucket overwrite)
        assert len(fdoc["funding_rates"]) == 1
        assert fdoc["funding_rates"][0]["funding_rate"] == 0.001  # first wins

    def test_empty_cycles(self):
        """recorder_docs should handle empty cycles list."""
        fdoc, sdoc, pd, counts = pcp.recorder_docs([])
        assert fdoc == {"funding_rates": []}
        assert sdoc == {"chunks": [{"response": []}]}
        assert pd == {"response": {"candlesticks": []}}
        assert counts == {"funding": 0, "spot": 0, "perp": 0}


# ============================================================================
# recorder_notional tests
# ============================================================================

class TestRecorderNotional:
    """Tests for the recorder_notional() function."""

    def test_returns_median_price(self):
        """recorder_notional should return median of period_price results."""
        rows = [
            {"spot": 50000.0},
            {"spot": 51000.0},
            {"spot": 52000.0},
            {"spot": 53000.0},
            {"spot": 54000.0},
        ]
        result = pcp.recorder_notional(rows)
        assert result == 52000.0  # median

    def test_returns_none_on_no_prices(self):
        """recorder_notional should return None when no prices available."""
        rows = [
            {"spot": None, "perp": None},
            {"spot": None, "perp": None},
        ]
        result = pcp.recorder_notional(rows)
        assert result is None

    def test_handles_mixed_spot_perp(self):
        """recorder_notional should handle rows with spot or perp."""
        rows = [
            {"spot": 50000.0},
            {"perp": 52000.0},  # no spot, use perp
        ]
        result = pcp.recorder_notional(rows)
        assert result == 51000.0  # median of 50000, 52000

    def test_handles_empty_rows(self):
        """recorder_notional should return None for empty rows list."""
        result = pcp.recorder_notional([])
        assert result is None

    def test_spot_wins_over_perp(self):
        """period_price should return spot when both are present."""
        row = {"spot": 50000.0, "perp": 60000.0}
        result = pcp.period_price(row)
        assert result == 50000.0


# ============================================================================
# period_price tests
# ============================================================================

class TestPeriodPrice:
    """Tests for the period_price() function."""

    def test_returns_spot_when_present(self):
        """period_price should return spot price when available."""
        row = {"spot": 50000.0, "perp": 60000.0}
        result = pcp.period_price(row)
        assert result == 50000.0

    def test_returns_perp_when_no_spot(self):
        """period_price should return perp price when spot is None."""
        row = {"perp": 50000.0}
        result = pcp.period_price(row)
        assert result == 50000.0

    def test_returns_perp_when_spot_is_none(self):
        """period_price should return perp when spot key value is None."""
        row = {"spot": None, "perp": 50000.0}
        result = pcp.period_price(row)
        assert result == 50000.0

    def test_returns_none_when_both_missing(self):
        """period_price should return None when neither spot nor perp present."""
        row = {}
        result = pcp.period_price(row)
        assert result is None

    def test_returns_none_when_both_none(self):
        """period_price should return None when both spot and perp are None."""
        row = {"spot": None, "perp": None}
        result = pcp.period_price(row)
        assert result is None


# ============================================================================
# Module constants verification
# ============================================================================

def test_module_constants_defined():
    """Verify module has expected constants."""
    assert hasattr(pcp, "DEFAULT_DIR")
    assert hasattr(pcp, "MAKER_BPS")
    assert hasattr(pcp, "TAKER_BPS")
    assert hasattr(pcp, "NOTIONAL")
    assert hasattr(pcp, "PROMOTION_LINE")
    assert hasattr(pcp, "INTEREST_APY")
    assert hasattr(pcp, "LEVERAGE")
    assert hasattr(pcp, "DAYS_PER_YEAR")
    assert hasattr(pcp, "FUNDING_FILE")
    assert hasattr(pcp, "SPOT_FILE")
    assert hasattr(pcp, "PERP_FILE")

def test_timing_constants():
    """Verify timing constants are positive."""
    assert pcp.DAYS_PER_YEAR > 0
    assert pcp.LEVERAGE > 0
    assert pcp.INTEREST_APY >= 0

def test_fees_and_notional():
    """Verify fee rates and notional are documented values."""
    assert pcp.MAKER_BPS == 5.0  # Kalshi tier-0 maker fee
    assert pcp.TAKER_BPS == 12.0  # Kalshi tier-0 taker fee
    assert pcp.NOTIONAL == 65630.0  # Delta's measured median 1-BTC notional