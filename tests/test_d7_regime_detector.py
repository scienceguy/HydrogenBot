#!/usr/bin/env python3
"""Tests for D7 regime detector — price-band + time-left + side partitioning.

Validates D3's 18 pooled regimes: 3 price bands x 3 time-left buckets x 2 sides.
DRY only — read-only, no money-path edits, no pytest modifications, no commits.

Each test targets a single concern with clear before/after evidence.
"""

from __future__ import annotations

import math
import os
import sys
from collections import defaultdict
from pathlib import Path

import pytest

# Ensure edge_search is on path
sys.path.insert(0, "/opt/HydrogenBot/tools/edge_search")
from d6_cross_venue import (
    PRICE_BANDS,
    TIME_BUCKETS,
    SIDES,
    RV_EDGE_THRESHOLD_C,
    KALSHI_MAKER_FEE_PCT,
    KALSHI_TAKER_FEE_PCT,
    POLY_FEE_THETA_C,
    asset_from_ticker,
    expiry_from_ticker,
    match_poly_slug,
)


# ---------------------------------------------------------------------------
# Price bands (3 bands x 2 sides = 6 price-side combos)
# ---------------------------------------------------------------------------

class TestPriceBands:
    """3 price bands for regime partitioning."""

    def test_price_bands_defined(self):
        assert len(PRICE_BANDS) == 3
        assert PRICE_BANDS == [(70, 80), (81, 90), (91, 99)]

    def test_price_bands_valid_ranges(self):
        for low, high in PRICE_BANDS:
            assert low < high
            assert low >= 0
            assert high <= 100

    def test_price_bands_no_overlap(self):
        """Price bands should not overlap."""
        for i, (low1, high1) in enumerate(PRICE_BANDS):
            for j, (low2, high2) in enumerate(PRICE_BANDS):
                if i != j:
                    # Bands should not overlap
                    assert high1 <= low2 or high2 <= low1, \
                        f"Bands {i} ({low1}-{high1}) and {j} ({low2}-{high2}) overlap"


# ---------------------------------------------------------------------------
# Time buckets (3 buckets x 2 sides = 6 time-side combos)
# ---------------------------------------------------------------------------

class TestTimeBuckets:
    """3 time-left buckets for regime partitioning."""

    def test_time_buckets_defined(self):
        assert len(TIME_BUCKETS) == 3
        assert TIME_BUCKETS == [("early", 0, 300), ("mid", 300, 900), ("late", 900, 900000)]

    def test_time_bucket_ranges_valid(self):
        for label, start, end in TIME_BUCKETS:
            assert start < end
            assert start >= 0

    def test_time_buckets_no_gaps(self):
        """Time buckets should cover 0 to infinity without gaps."""
        # early: 0-300, mid: 300-900, late: 900+
        assert TIME_BUCKETS[0][2] == TIME_BUCKETS[1][1]  # 300 == 300
        assert TIME_BUCKETS[1][2] == TIME_BUCKETS[2][1]  # 900


# ---------------------------------------------------------------------------
# Sides (2 sides x regimes = 6 side-combos)
# ---------------------------------------------------------------------------

class TestSides:
    """2 trade sides for regime reporting."""

    def test_sides_defined(self):
        assert SIDES == ("BUY", "SELL")

    def test_sides_two_only(self):
        assert len(SIDES) == 2


# ---------------------------------------------------------------------------
# Regime count validation: 3 x 3 x 2 = 18
# ---------------------------------------------------------------------------

class TestRegimeCount:
    """18 pooled regimes = 3 price bands x 3 time buckets x 2 sides."""

    def test_full_regime_count(self):
        expected = len(PRICE_BANDS) * len(TIME_BUCKETS) * len(SIDES)
        assert expected == 18, f"Expected 18 regimes, got {expected}"

    def test_price_band_count(self):
        assert len(PRICE_BANDS) == 3

    def test_time_bucket_count(self):
        assert len(TIME_BUCKETS) == 3

    def test_side_count(self):
        assert len(SIDES) == 2


# ---------------------------------------------------------------------------
# Cross-venue RV thresholds
# ---------------------------------------------------------------------------

class TestRVThreshold:
    """Cross-venue edge must exceed threshold to be actionable."""

    def test_rv_threshold_positive(self):
        assert RV_EDGE_THRESHOLD_C > 0

    def test_rv_threshold_reasonable(self):
        assert RV_EDGE_THRESHOLD_C <= 5.0


# ---------------------------------------------------------------------------
# Asset/expiry/match helpers
# ---------------------------------------------------------------------------

class TestAssetExpiryHelpers:
    """Asset and expiry parsing helpers for regime matching."""

    def test_btc_asset(self):
        assert asset_from_ticker("KXBTC15M-26DEC300600-00") == "btc"

    def test_eth_asset(self):
        assert asset_from_ticker("KXETH15M-26DEC300600-00") == "eth"

    def test_valid_expiry_parse(self):
        assert expiry_from_ticker("KXBTC15M-26DEC300600-00") == "2026-12-30-0600z"

    def test_malformed_returns_none(self):
        assert asset_from_ticker("GARBAGE") is None
        assert expiry_from_ticker("GARBAGE") is None


# ---------------------------------------------------------------------------
# Integration: regime partitioning sanity
# ---------------------------------------------------------------------------

class TestRegimePartitioning:
    """Verify regime partitioning covers all combos."""

    def test_all_price_bands(self):
        for low, high in PRICE_BANDS:
            assert low >= 0 and high <= 100

    def test_all_time_buckets(self):
        for label, start, end in TIME_BUCKETS:
            assert start < end

    def test_all_sides(self):
        assert len(SIDES) == 2

    def test_regime_combo_naming(self):
        """Each regime combo should be uniquely identifiable."""
        regimes = []
        for pb in PRICE_BANDS:
            for tb in TIME_BUCKETS:
                for side in SIDES:
                    regimes.append((pb, tb, side))
        assert len(regimes) == 18
        # No duplicates
        assert len(set(regimes)) == 18


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
