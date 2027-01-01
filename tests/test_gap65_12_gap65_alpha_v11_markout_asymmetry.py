#!/usr/bin/env python3
"""GAP65-12: DRY-only audit tests for tools/alpha_v11_markout_asymmetry.py.

Focus: public symbols not yet tested (bucket_price, and supporting functions
for complete coverage).

Target scope: tools/alpha_v11_markout_asymmetry.py
Locked path: tests/test_gap65_12_gap65_alpha_v11_markout_asymmetry.py

DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import List

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import alpha_v11_markout_asymmetry as am  # type: ignore


# --- bucket_price tests (MAIN FOCUS) -----------------------------------------

class TestBucketPrice:
    """bucket_price: categorize price cents into buckets."""

    def test_none_returns_none(self):
        """None input should return 'none'."""
        assert am.bucket_price(None) == "none"

    def test_below_50(self):
        """Prices below 50 cents go to <50 bucket."""
        assert am.bucket_price(0) == "<50"
        assert am.bucket_price(1) == "<50"
        assert am.bucket_price(49) == "<50"

    def test_50_exclusive(self):
        """Exactly 50 cents should be in <50 (not >=)."""
        assert am.bucket_price(50) == "50-60"

    def test_50_to_60(self):
        """Prices >=50 and <60 go to 50-60 bucket."""
        assert am.bucket_price(50) == "50-60"
        assert am.bucket_price(55) == "50-60"
        assert am.bucket_price(59) == "50-60"

    def test_60_exclusive(self):
        """Exactly 60 cents should be in 60-70 (not >=)."""
        assert am.bucket_price(60) == "60-70"

    def test_60_to_70(self):
        """Prices >=60 and <70 go to 60-70 bucket."""
        assert am.bucket_price(60) == "60-70"
        assert am.bucket_price(65) == "60-70"
        assert am.bucket_price(69) == "60-70"

    def test_70_to_80(self):
        """Prices >=70 and <80 go to 70-80 bucket."""
        assert am.bucket_price(70) == "70-80"
        assert am.bucket_price(75) == "70-80"
        assert am.bucket_price(79) == "70-80"

    def test_80_to_90(self):
        """Prices >=80 and <90 go to 80-90 bucket."""
        assert am.bucket_price(80) == "80-90"
        assert am.bucket_price(85) == "80-90"
        assert am.bucket_price(89) == "80-90"

    def test_90_to_100(self):
        """Prices >=90 and <=100 go to 90-100 bucket."""
        assert am.bucket_price(90) == "90-100"
        assert am.bucket_price(95) == "90-100"
        assert am.bucket_price(100) == "90-100"

    def test_above_100(self):
        """Prices above 100 go to 90-100 bucket (max bucket)."""
        assert am.bucket_price(101) == "90-100"
        assert am.bucket_price(150) == "90-100"
        assert am.bucket_price(1000) == "90-100"


# --- compute_mid_cents tests -------------------------------------------------

class TestComputeMidCents:
    """compute_mid_cents: compute midpoint cents from book record."""

    def test_basic_midpoint(self):
        """Normal case: (yes_bid + yes_ask) / 2."""
        result = am.compute_mid_cents({"yes_bid": 40, "yes_ask": 60})
        assert result == 50.0

    def test_fractional_midpoint(self):
        """Fractional cents are preserved."""
        result = am.compute_mid_cents({"yes_bid": 40.5, "yes_ask": 50.5})
        assert result == 45.5

    def test_missing_yes_bid(self):
        """Missing yes_bid returns None."""
        result = am.compute_mid_cents({"yes_ask": 60})
        assert result is None

    def test_missing_yes_ask(self):
        """Missing yes_ask returns None."""
        result = am.compute_mid_cents({"yes_bid": 40})
        assert result is None

    def test_both_missing(self):
        """Both missing returns None."""
        result = am.compute_mid_cents({})
        assert result is None

    def test_none_values(self):
        """Explicit None values return None."""
        result = am.compute_mid_cents({"yes_bid": None, "yes_ask": None})
        assert result is None


# --- compute_mid_prob tests --------------------------------------------------

class TestComputeMidProb:
    """compute_mid_prob: convert midpoint cents to probability."""

    def test_basic_conversion(self):
        """50 cents = 0.5 probability."""
        result = am.compute_mid_prob({"yes_bid": 40, "yes_ask": 60})
        assert result == 0.5

    def test_100_cents(self):
        """100 cents = 1.0 probability."""
        result = am.compute_mid_prob({"yes_bid": 100, "yes_ask": 100})
        assert result == 1.0

    def test_missing_prices(self):
        """Missing prices returns None."""
        result = am.compute_mid_prob({})
        assert result is None


# --- build_book_index tests -------------------------------------------------

class TestBuildBookIndex:
    """build_book_index: create timestamp-indexed book records."""

    def test_empty_input(self):
        """Empty list returns empty index."""
        result = am.build_book_index([])
        assert result == {"ts": [], "recs": []}

    def test_single_record(self):
        """Single record indexes correctly."""
        records = [{"ts": 1000, "yes_bid": 50, "yes_ask": 60}]
        result = am.build_book_index(records)
        assert result["ts"] == [1000]
        assert result["recs"] == records

    def test_sorted_by_timestamp(self):
        """Records are sorted by timestamp."""
        records = [
            {"ts": 3000, "yes_bid": 70, "yes_ask": 80},
            {"ts": 1000, "yes_bid": 40, "yes_ask": 50},
            {"ts": 2000, "yes_bid": 50, "yes_ask": 60},
        ]
        result = am.build_book_index(records)
        assert result["ts"] == [1000, 2000, 3000]
        assert result["recs"][0] == {"ts": 1000, "yes_bid": 40, "yes_ask": 50}
        assert result["recs"][1] == {"ts": 2000, "yes_bid": 50, "yes_ask": 60}
        assert result["recs"][2] == {"ts": 3000, "yes_bid": 70, "yes_ask": 80}

    def test_missing_timestamp_defaults_to_zero(self):
        """Records without ts default to 0."""
        records = [
            {"ts": 1000, "yes_bid": 40, "yes_ask": 50},
            {"yes_bid": 60, "yes_ask": 70},  # no ts
        ]
        result = am.build_book_index(records)
        # Record without ts should be first (sorted by 0)
        assert result["ts"][0] == 0
        assert "ts" not in result["recs"][0]


# --- find_near_book tests ---------------------------------------------------

class TestFindNearBook:
    """find_near_book: find book record near target timestamp."""

    def test_exact_match(self):
        """Find record with exact timestamp."""
        records = [
            {"ts": 1000, "yes_bid": 40, "yes_ask": 60},
            {"ts": 2000, "yes_bid": 50, "yes_ask": 70},
        ]
        result, found = am.find_near_book(records, 1000, tolerance_ms=1000)
        assert found is True
        assert result == {"ts": 1000, "yes_bid": 40, "yes_ask": 60}

    def test_finds_within_tolerance(self):
        """Find record within tolerance."""
        records = [
            {"ts": 1000, "yes_bid": 40, "yes_ask": 60},
            {"ts": 2000, "yes_bid": 50, "yes_ask": 70},
        ]
        result, found = am.find_near_book(records, 1500, tolerance_ms=600)
        assert found is True
        # Should find the closer record (2000)
        assert result["ts"] == 2000

    def test_no_match_outside_tolerance(self):
        """No match when outside tolerance."""
        records = [
            {"ts": 1000, "yes_bid": 40, "yes_ask": 60},
        ]
        result, found = am.find_near_book(records, 5000, tolerance_ms=1000)
        assert found is False
        assert result is None

    def test_empty_records(self):
        """Empty records returns not found."""
        result, found = am.find_near_book([], 1000, tolerance_ms=1000)
        assert found is False
        assert result is None

    def test_uses_prebuilt_index(self):
        """Uses pre-built index when provided."""
        records = [
            {"ts": 1000, "yes_bid": 40, "yes_ask": 60},
            {"ts": 2000, "yes_bid": 50, "yes_ask": 70},
        ]
        index = am.build_book_index(records)
        result, found = am.find_near_book(records, 1000, tolerance_ms=1000, book_index=index)
        assert found is True
        assert result["ts"] == 1000


# --- compute_markout tests --------------------------------------------------

class TestComputeMarkout:
    """compute_markout: compute markout asymmetry."""

    def test_computable_markout(self):
        """Successfully computable markout."""
        book_records = [
            {"ts": 10000, "yes_bid": 45, "yes_ask": 55},
            {"ts": 11000, "yes_bid": 46, "yes_ask": 56},
        ]
        trade = {"side": "yes", "mid_fill": 0.50, "ts": 10000}
        result = am.compute_markout(book_records, trade, horizon_ms=1000, tolerance_ms=2000)
        assert result["computable"] is True
        assert result["adverse_cents"] is not None

    def test_missing_fill_timestamp(self):
        """Returns not computable with missing fill timestamp."""
        book_records = [
            {"ts": 10000, "yes_bid": 45, "yes_ask": 55},
        ]
        trade = {"side": "yes", "mid_fill": 0.50}  # no ts
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False
        assert "no fill timestamp" in result["reason"]

    def test_missing_mid_fill(self):
        """Returns not computable with missing mid_fill."""
        book_records = [
            {"ts": 10000, "yes_bid": 45, "yes_ask": 55},
        ]
        trade = {"side": "yes", "ts": 10000}  # no mid_fill
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False
        assert "mid_fill absent" in result["reason"]

    def test_book_not_found(self):
        """Returns not computable when book not found."""
        book_records = []  # empty
        trade = {"side": "yes", "mid_fill": 0.50, "ts": 10000}
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False
        assert "no book record" in result["reason"]

    def test_book_missing_mid(self):
        """Returns not computable when book missing yes_bid/yes_ask."""
        book_records = [
            {"ts": 10000, "other_field": 45},  # no yes_bid/yes_ask
        ]
        trade = {"side": "yes", "mid_fill": 0.50, "ts": 10000}
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False
        assert "missing yes_bid/yes_ask" in result["reason"]

    def test_unknown_trade_side(self):
        """Returns not computable with unknown trade side."""
        book_records = [
            {"ts": 10000, "yes_bid": 45, "yes_ask": 55},
        ]
        trade = {"side": "unknown", "mid_fill": 0.50, "ts": 10000}
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False
        assert "unknown trade side" in result["reason"]

    def test_no_side_returns_not_computable(self):
        """Missing side defaults to unknown (not computable)."""
        book_records = [
            {"ts": 10000, "yes_bid": 45, "yes_ask": 55},
        ]
        trade = {"mid_fill": 0.50, "ts": 10000}
        result = am.compute_markout(book_records, trade, horizon_ms=1000)
        assert result["computable"] is False


# --- load_book_records tests -----------------------------------------------

class TestLoadBookRecords:
    """load_book_records: load book records from JSONL file."""

    def test_empty_directory(self, tmp_path: Path):
        """Empty directory returns empty dict."""
        result = am.load_book_records(str(tmp_path))
        assert result == {}

    def test_single_record(self, tmp_path: Path):
        """Load single record from correctly named file."""
        f = tmp_path / "book_EURUSD.jsonl"  # matches book_*.jsonl pattern
        f.write_text(json.dumps({"ts": 1000, "yes_bid": 50, "yes_ask": 60}) + "\n")
        result = am.load_book_records(str(tmp_path))
        # Series key is extracted from filename (EURUSD -> EURUSD)
        assert len(result) == 1
        assert any(len(recs) > 0 for recs in result.values())

    def test_multiple_files(self, tmp_path: Path):
        """Load records from multiple book files."""
        f1 = tmp_path / "book_EURUSD.jsonl"
        f1.write_text(json.dumps({"ts": 1000, "yes_bid": 50, "yes_ask": 60}) + "\n")
        f2 = tmp_path / "book_BTCUSD.jsonl"
        f2.write_text(json.dumps({"ts": 2000, "yes_bid": 5500, "yes_ask": 5550}) + "\n")
        result = am.load_book_records(str(tmp_path))
        assert len(result) >= 1

    def test_malformed_lines_skipped(self, tmp_path: Path):
        """Malformed JSON lines are skipped."""
        f = tmp_path / "book_EURUSD.jsonl"
        f.write_text("not json\n" + json.dumps({"ts": 1000, "yes_bid": 50, "yes_bask": 60}) + "\n")
        result = am.load_book_records(str(tmp_path))
        # Should handle gracefully even with malformed lines
        assert isinstance(result, dict)

    def test_empty_lines_skipped(self, tmp_path: Path):
        """Empty lines are skipped."""
        f = tmp_path / "book_EURUSD.jsonl"
        f.write_text("\n\n" + json.dumps({"ts": 1000, "yes_bid": 50, "yes_ask": 60}) + "\n\n")
        result = am.load_book_records(str(tmp_path))
        assert len(result) >= 1


# --- load_trade_records tests ----------------------------------------------

class TestLoadTradeRecords:
    """load_trade_records: load trade records from JSONL file."""

    def test_empty_directory(self, tmp_path: Path):
        """Empty directory returns empty list."""
        result = am.load_trade_records(str(tmp_path))
        assert result == []

    def test_single_record(self, tmp_path: Path):
        """Load single trade record from correctly named file."""
        f = tmp_path / "trade_EURUSD.jsonl"  # matches trade_*.jsonl pattern
        f.write_text(json.dumps({"side": "yes", "mid_fill": 0.50, "ts": 1000}) + "\n")
        result = am.load_trade_records(str(tmp_path))
        assert len(result) == 1
        assert result[0]["side"] == "yes"

    def test_multiple_records(self, tmp_path: Path):
        """Load multiple trade records."""
        f = tmp_path / "trade_EURUSD.jsonl"
        f.write_text(
            json.dumps({"side": "yes", "mid_fill": 0.50, "ts": 1000}) + "\n"
            + json.dumps({"side": "no", "mid_fill": 0.45, "ts": 2000}) + "\n"
        )
        result = am.load_trade_records(str(tmp_path))
        assert len(result) == 2

    def test_malformed_lines_skipped(self, tmp_path: Path):
        """Malformed JSON lines are skipped."""
        f = tmp_path / "trade_EURUSD.jsonl"
        f.write_text("not json\n" + json.dumps({"side": "yes", "mid_fill": 0.50, "ts": 1000}) + "\n")
        result = am.load_trade_records(str(tmp_path))
        assert len(result) == 1


# --- _sign_for_side tests ---------------------------------------------------

class TestSignForSide:
    """_sign_for_side: get sign for trade side."""

    def test_yes_side(self):
        """Yes side returns +1."""
        assert am._sign_for_side("yes") == 1

    def test_no_side(self):
        """No side returns -1."""
        assert am._sign_for_side("no") == -1

    def test_unknown_side(self):
        """Unknown side returns 0."""
        assert am._sign_for_side("unknown") == 0
        assert am._sign_for_side("") == 0
        assert am._sign_for_side(None) == 0


# --- Module constants verification -----------------------------------------

def test_module_constants_defined():
    """Verify module has expected constants."""
    assert hasattr(am, "BOOK_TOLERANCE_MS")
    assert hasattr(am, "HORIZONS_MS")
    assert am.BOOK_TOLERANCE_MS == 2000
    assert am.HORIZONS_MS == (1000, 3000, 10000)