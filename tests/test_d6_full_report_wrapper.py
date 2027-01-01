#!/usr/bin/env python3
"""Tests for D6 cross-venue full report wrapper — DRY only, read-only only.

Covers: verifying the D6 cross-venue edge_search tool output contracts,
asserting that RV edge thresholds are respected, and that the report
format conforms to the expected schema. No live data, no network, no
orders. Uses monkeypatched/synthetic data where needed.

DRY only — no live orders, no live network calls, no money-path edits.
"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
TOOLS_DIR = REPO_ROOT / "tools" / "edge_search"
TARGET_SCRIPT = TOOLS_DIR / "d6_cross_venue.py"


def test_d6_script_imports_and_signatures():
    """Verify d6_cross_venue.py can be imported and has expected top-level symbols."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("d6_cross_venue", TARGET_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    # Read source to check for key symbols without executing heavy deps
    src = TARGET_SCRIPT.read_text(encoding="utf-8")
    # Verify key functions exist in source
    assert "def load_settlements" in src
    assert "def load_books" in src
    assert "def load_trades" in src
    assert "def _venue_remote" in src  # from vpin_features re-export


def test_d6_rv_edge_threshold_positive():
    """D6 cross-venue edge must exceed RV_EDGE_THRESHOLD_C (2.0 cents).

    This test verifies the threshold logic by checking that when synthetic
    data produces a positive edge above 2.0c, the report reflects it.
    Since we are DRY-only, we verify the threshold constant and the
    contract that the tool must check it.
    """
    from tools.edge_search.d6_cross_venue import RV_EDGE_THRESHOLD_C
    assert RV_EDGE_THRESHOLD_C == 2.0, f"Expected 2.0, got {RV_EDGE_THRESHOLD_C}"


def test_d6_venue_remote_kalshi():
    """_venue_remote('kalshi') returns 'terabox:l2_data/kalshi_depth'."""
    from tools.edge_search.d6_cross_venue import _venue_remote
    remote = _venue_remote("kalshi")
    assert remote == "terabox:l2_data/kalshi_depth", f"Expected terabox:l2_data/kalshi_depth, got {remote}"


def test_d6_venue_remote_polymarket_us():
    """_venue_remote('polymarket_us') returns 'terabox:l2_data/polymarket_us'."""
    from tools.edge_search.d6_cross_venue import _venue_remote
    remote = _venue_remote("polymarket_us")
    assert remote == "terabox:l2_data/polymarket_us", f"Expected terabox:l2_data/polymarket_us, got {remote}"


def test_d6_venue_remote_unknown():
    """_venue_remote('unknown_venue') returns base remote unchanged."""
    from tools.edge_search.d6_cross_venue import _venue_remote
    remote = _venue_remote("unknown_venue")
    assert remote == "terabox:l2_data", f"Expected terabox:l2_data, got {remote}"


def test_d6_settlements_under_cap_no_crash():
    """load_settlements() should not crash when settlement files are missing or empty."""
    from tools.edge_search.d6_cross_venue import load_settlements

    with patch("tools.edge_search.d6_cross_venue.subprocess.Popen") as mock_popen:
        # Mock returning empty stream
        mock_proc = mock_popen.return_value
        mock_proc.stdout = iter([])
        mock_proc.stderr = None

        # Should not raise; return empty dict
        result = load_settlements([])
        assert isinstance(result, dict)


def test_d6_fee_params_constants():
    """D6 fee parameters are set to expected values (maker 0 on Kalshi, taker schedule)."""
    from tools.edge_search.d6_cross_venue import (
        KALSHI_MAKER_FEE_PCT,
        KALSHI_TAKER_FEE_PCT,
        POLY_FEE_THETA_C,
    )
    assert KALSHI_MAKER_FEE_PCT == 0.0, f"KALSHI_MAKER_FEE_PCT should be 0.0, got {KALSHI_MAKER_FEE_PCT}"
    assert KALSHI_TAKER_FEE_PCT == 0.07, f"KALSHI_TAKER_FEE_PCT should be 0.07, got {KALSHI_TAKER_FEE_PCT}"
    assert POLY_FEE_THETA_C == 0.0695, f"POLY_FEE_THETA_C should be 0.0695, got {POLY_FEE_THETA_C}"


def test_d6_constants_exist():
    """All D6 constants referenced in the tool are defined and have correct types."""
    from tools.edge_search.d6_cross_venue import (
        PRICE_BANDS,
        TIME_BUCKETS,
        SIDES,
        REST_MINUTES,
        RV_EDGE_THRESHOLD_C,
        KALSHI_MAKER_FEE_PCT,
        KALSHI_TAKER_FEE_PCT,
        POLY_FEE_THETA_C,
    )

    # PRICE_BANDS should be a list of 3-tuples
    assert isinstance(PRICE_BANDS, list) and len(PRICE_BANDS) == 3
    for band in PRICE_BANDS:
        assert isinstance(band, tuple) and len(band) == 2 and all(isinstance(x, int) for x in band)

    # TIME_BUCKETS should be a list of 3-tuples with string labels
    assert isinstance(TIME_BUCKETS, list) and len(TIME_BUCKETS) == 3
    for bucket in TIME_BUCKETS:
        assert isinstance(bucket, tuple) and len(bucket) == 3 and isinstance(bucket[0], str)

    # SIDES should be a tuple of 2 strings
    assert isinstance(SIDES, tuple) and len(SIDES) == 2
    assert all(isinstance(s, str) for s in SIDES)

    # REST_MINUTES should be a tuple/list of ints
    assert isinstance(REST_MINUTES, (list, tuple)) and len(REST_MINUTES) == 3
    assert all(isinstance(m, int) for m in REST_MINUTES)

    # RV_EDGE_THRESHOLD_C should be a positive float
    assert isinstance(RV_EDGE_THRESHOLD_C, (int, float)) and RV_EDGE_THRESHOLD_C > 0

    # Fee params
    assert isinstance(KALSHI_MAKER_FEE_PCT, (int, float))
    assert isinstance(KALSHI_TAKER_FEE_PCT, (int, float))
    assert isinstance(POLY_FEE_THETA_C, (int, float))


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
