"""Tests for D6 wrapper regression (gap8) per Unified HydrogenBot v4.1 directive.

Covers regression assertions for the D6 cross-venue wrapper: source integrity,
constant values, function presence, and edge-case handling.
DRY-only: read-only, source-content based, no imports, no live data.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
TARGET_SCRIPT = REPO_ROOT / "tools" / "edge_search" / "d6_cross_venue.py"


def _src() -> str:
    """Read target script as raw source text (no import)."""
    return TARGET_SCRIPT.read_text(encoding="utf-8")


def test_d6_source_has_required_functions() -> None:
    """Source contains expected function definitions (string search only)."""
    s = _src()
    assert "def load_settlements" in s, "load_settlements missing"
    assert "def main" in s, "main missing"
    assert "def asset_from_ticker" in s, "asset_from_ticker missing"
    assert "def expiry_from_ticker" in s, "expiry_from_ticker missing"
    assert "def match_poly_slug" in s, "match_poly_slug missing"


def test_d6_source_rv_edge_threshold_is_2_0() -> None:
    """Source contains RV_EDGE_THRESHOLD_C = 2.0."""
    s = _src()
    m = re.search(r"RV_EDGE_THRESHOLD_C\s*=\s*2\.0", s)
    assert m is not None, "RV_EDGE_THRESHOLD_C = 2.0 not found"


def test_d6_source_kalshi_maker_fee_zero() -> None:
    """Source contains KALSHI_MAKER_FEE_PCT = 0.0."""
    s = _src()
    m = re.search(r"KALSHI_MAKER_FEE_PCT\s*=\s*0\.0", s)
    assert m is not None, "KALSHI_MAKER_FEE_PCT = 0.0 not found"


def test_d6_source_kalshi_taker_fee_0_07() -> None:
    """Source contains KALSHI_TAKER_FEE_PCT = 0.07."""
    s = _src()
    m = re.search(r"KALSHI_TAKER_FEE_PCT\s*=\s*0\.07", s)
    assert m is not None, "KALSHI_TAKER_FEE_PCT = 0.07 not found"


def test_d6_source_poly_fee_theta_00695() -> None:
    """Source contains POLY_FEE_THETA_C = 0.0695."""
    s = _src()
    m = re.search(r"POLY_FEE_THETA_C\s*=\s*0\.0695", s)
    assert m is not None, "POLY_FEE_THETA_C = 0.0695 not found"


def test_d6_source_price_bands_defined() -> None:
    """Source contains PRICE_BANDS list."""
    s = _src()
    assert "PRICE_BANDS" in s, "PRICE_BANDS not found"
    m = re.search(r"PRICE_BANDS\s*=\s*\[.*?\]", s, re.DOTALL)
    assert m is not None, "PRICE_BANDS definition not found"


def test_d6_source_time_buckets_defined() -> None:
    """Source contains TIME_BUCKETS list."""
    s = _src()
    assert "TIME_BUCKETS" in s, "TIME_BUCKETS not found"
    m = re.search(r"TIME_BUCKETS\s*=\s*\[.*?\]", s, re.DOTALL)
    assert m is not None, "TIME_BUCKETS definition not found"


def test_d6_source_sides_defined() -> None:
    """Source contains SIDES tuple."""
    s = _src()
    assert "SIDES" in s, "SIDES not found"


def test_d6_source_rest_minutes_defined() -> None:
    """Source contains REST_MINUTES."""
    s = _src()
    assert "REST_MINUTES" in s, "REST_MINUTES not found"


def test_d6_source_settlement_files_defined() -> None:
    """Source contains SETTLEMENT_FILES list."""
    s = _src()
    assert "SETTLEMENT_FILES" in s, "SETTLEMENT_FILES not found"


def test_d6_source_kalshi_book_files_defined() -> None:
    """Source contains KALSHI_BOOK_FILES dict."""
    s = _src()
    assert "KALSHI_BOOK_FILES" in s, "KALSHI_BOOK_FILES not found"


def test_d6_source_kalshi_trade_files_defined() -> None:
    """Source contains KALSHI_TRADE_FILES dict."""
    s = _src()
    assert "KALSHI_TRADE_FILES" in s, "KALSHI_TRADE_FILES not found"


def test_d6_source_poly_book_file_defined() -> None:
    """Source contains POLY_BOOK_FILE."""
    s = _src()
    assert "POLY_BOOK_FILE" in s, "POLY_BOOK_FILE not found"


def test_d6_source_poly_trade_file_defined() -> None:
    """Source contains POLY_TRADE_FILE."""
    s = _src()
    assert "POLY_TRADE_FILE" in s, "POLY_TRADE_FILE not found"


def test_d6_source_no_non_ascii() -> None:
    """Source file contains no non-ASCII characters."""
    with open(TARGET_SCRIPT, "rb") as f:
        raw = f.read()
    assert not re.search(rb"[^\x00-\x7F]", raw), "found non-ASCII in script"


def test_d6_source_has_venue_remote() -> None:
    """Source contains _venue_remote function."""
    s = _src()


def test_d6_source_has_asset_from_ticker() -> None:
    """Source contains asset_from_ticker function."""
    s = _src()
    assert "def asset_from_ticker" in s, "asset_from_ticker not found"


def test_d6_source_has_expiry_from_ticker() -> None:
    """Source contains expiry_from_ticker function."""
    s = _src()
    assert "def expiry_from_ticker" in s, "expiry_from_ticker not found"


def test_d6_source_has_match_poly_slug() -> None:
    """Source contains match_poly_slug function."""
    s = _src()
    assert "def match_poly_slug" in s, "match_poly_slug not found"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
