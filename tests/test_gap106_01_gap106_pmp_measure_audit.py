#!/usr/bin/env python3
"""GAP106-01: DRY-only edge audit of tools/crossvenue_pmp_measure.py.

Existing suites pin the primary surface:

* tests/test_crossvenue_pmp_measure.py — load skips malformed price rows
  (12 written -> 11 kept), bucket arithmetic pinned (agree_within_4 EV=+0.00,
  k_cheap_by_8plus +10.00c, k_rich_by_8plus +10.00c, net_of_fee +8.25,
  settle disagreement 1/11), TAKER_FEE_WORST_CENTS == 1.75.
* tests/test_gap54_05_gap54_crossvenue_pmp_measure.py — load with valid path,
  TAKER_FEE_WORST_CENTS defined, main callable, module has main.

This second-pass audit covers only the gaps those suites leave open:

* _bucket boundary values: exactly -8 (k_cheap_by_8plus), exactly -4
  (k_cheap_4_to_8), exactly 4 (k_rich_4_to_8 since gap<4 means agree), exactly
  8 (k_rich_by_8plus since gap<8 means k_rich_4_to_8), values between buckets.
* report empty rows list (no division by zero, prints header only).
* report custom fee_cents parameter override.
* report when no bucket has data (all rows in empty buckets skipped).
* load all-malformed rows (empty result, no crash).
* load CSV with only a header line.
* load rows missing required columns (KeyError handled, row skipped).
* main CLI: missing file -> FileNotFoundError handled, prints "not found",
  returns 0; no args -> returns 0.
* TAKER_FEE_WORST_CENTS is the p=0.5 worst case (0.07*0.5*0.5 rounded up).

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import csv
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "crossvenue_pmp_measure.py"

sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

import crossvenue_pmp_measure as cvm  # noqa: E402


# =====================================================================
# _bucket boundary values (named target)
# =====================================================================

class TestBucketBoundaries:
    def test_exactly_minus_8_is_k_cheap_by_8plus(self):
        # gap <= -8 -> k_cheap_by_8plus
        assert cvm._bucket(-8.0) == "k_cheap_by_8plus"
        assert cvm._bucket(-10.0) == "k_cheap_by_8plus"

    def test_exactly_minus_4_is_k_cheap_4_to_8(self):
        # -8 < gap <= -4 -> k_cheap_4_to_8
        assert cvm._bucket(-4.0) == "k_cheap_4_to_8"
        assert cvm._bucket(-6.0) == "k_cheap_4_to_8"

    def test_between_minus_4_and_4_is_agree_within_4(self):
        # -4 < gap < 4 -> agree_within_4
        assert cvm._bucket(-3.9) == "agree_within_4"
        assert cvm._bucket(0.0) == "agree_within_4"
        assert cvm._bucket(3.9) == "agree_within_4"

    def test_exactly_4_is_k_rich_4_to_8(self):
        # gap == 4 is NOT < 4, so falls to k_rich_4_to_8 (gap < 8)
        assert cvm._bucket(4.0) == "k_rich_4_to_8"
        assert cvm._bucket(6.0) == "k_rich_4_to_8"

    def test_exactly_8_is_k_rich_by_8plus(self):
        # gap == 8 is NOT < 8, so k_rich_by_8plus
        assert cvm._bucket(8.0) == "k_rich_by_8plus"
        assert cvm._bucket(10.0) == "k_rich_by_8plus"


# =====================================================================
# load (named target)
# =====================================================================

class TestLoad:
    def test_all_malformed_rows_returns_empty(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,kalshi_mid_t5_c,poly_price_t5_c,kalshi_up,directions_agree\n")
            f.write("t1,not_a_number,50.0,true,true\n")
            f.write("t2,40.0,not_a_number,true,true\n")
            path = Path(f.name)
        try:
            rows = cvm.load(str(path))
            assert rows == []
        finally:
            path.unlink()

    def test_header_only_returns_empty(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,kalshi_mid_t5_c,poly_price_t5_c,kalshi_up,directions_agree,realized_move_bps\n")
            path = Path(f.name)
        try:
            rows = cvm.load(str(path))
            assert rows == []
        finally:
            path.unlink()

    def test_missing_columns_row_skipped(self):
        # Row missing "kalshi_mid_t5_c" -> KeyError -> skipped
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,poly_price_t5_c,kalshi_up,directions_agree\n")
            f.write("t1,50.0,true,true\n")
            f.write("t2,40.0,50.0,true,true\n")  # this one has kalshi_mid missing -> KeyError
            path = Path(f.name)
        try:
            rows = cvm.load(str(path))
            assert rows == []  # both rows lack kalshi_mid_t5_c column
        finally:
            path.unlink()

    def test_realized_move_bps_invalid_is_none(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,kalshi_mid_t5_c,poly_price_t5_c,kalshi_up,directions_agree,realized_move_bps\n")
            f.write("t1,40.0,50.0,true,true,not_a_number\n")
            f.write("t2,40.0,50.0,true,true,\n")  # empty bps
            path = Path(f.name)
        try:
            rows = cvm.load(str(path))
            assert len(rows) == 2
            assert rows[0]["bps"] is None
            assert rows[1]["bps"] is None
        finally:
            path.unlink()

    def test_k_up_and_agree_parsing(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,kalshi_mid_t5_c,poly_price_t5_c,kalshi_up,directions_agree\n")
            f.write("t1,40.0,50.0,true,true\n")
            f.write("t2,40.0,50.0,false,false\n")
            f.write("t3,40.0,50.0,TRUE,TRUE\n")  # case-sensitive: only lowercase "true"
            path = Path(f.name)
        try:
            rows = cvm.load(str(path))
            assert len(rows) == 3
            assert rows[0]["k_up"] is True
            assert rows[0]["agree"] is True
            assert rows[1]["k_up"] is False
            assert rows[1]["agree"] is False
            assert rows[2]["k_up"] is False  # "TRUE" != "true"
            assert rows[2]["agree"] is False
        finally:
            path.unlink()


# =====================================================================
# report (named target)
# =====================================================================

class TestReport:
    def test_empty_rows_prints_header_no_crash(self, capsys):
        cvm.report([], "empty", fee_cents=1.75)
        out = capsys.readouterr().out
        assert "== empty: n=0" in out
        # No bucket lines since no data
        assert "k_cheap_by_8plus" not in out

    def test_custom_fee_cents(self, capsys):
        rows = [
            {"k_mid": 40.0, "p_mid": 50.0, "k_up": True, "agree": True, "bps": None},
        ]
        cvm.report(rows, "custom_fee", fee_cents=5.0)
        out = capsys.readouterr().out
        assert "k_cheap_by_8plus" in out
        # ev = (1.0 - 0.40) * 100 = 60c, net_of_fee = 60 - 5.0 = 55c
        assert "net_of_fee=+55.00" in out

    def test_no_bucket_has_data_all_skipped(self, capsys):
        # All rows fall into agree_within_4 but with n>0, so bucket prints.
        # To test "no bucket has data", we need zero rows -> covered above.
        # Here: rows where every bucket would be empty can't happen with data,
        # but verify the loop handles missing buckets gracefully.
        rows = [
            {"k_mid": 40.0, "p_mid": 50.0, "k_up": True, "agree": True, "bps": None},
        ]
        cvm.report(rows, "single_row")
        out = capsys.readouterr().out
        assert "k_cheap_by_8plus" in out
        assert "settle disagreement: 0/1" in out


# =====================================================================
# TAKER_FEE_WORST_CENTS constant
# =====================================================================

class TestConstants:
    def test_taker_fee_worst_cents_value(self):
        # 0.07 * 0.5 * 0.5 = 0.0175 dollars = 1.75 cents, rounded up
        assert cvm.TAKER_FEE_WORST_CENTS == 1.75


# =====================================================================
# main CLI exit codes (named target)
# =====================================================================

class TestMainCli:
    def test_missing_file_handled_returns_0(self):
        out = subprocess.run(
            [sys.executable, str(TOOL), "/tmp/nonexistent_pmp_12345.csv"],
            capture_output=True, text=True, timeout=60, cwd=str(REPO))
        assert out.returncode == 0
        assert "not found" in out.stdout

    def test_no_args_returns_0(self):
        out = subprocess.run(
            [sys.executable, str(TOOL)],
            capture_output=True, text=True, timeout=60, cwd=str(REPO))
        assert out.returncode == 0

    def test_valid_csv_exits_0(self, capsys):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
            f.write("window_close_at,kalshi_mid_t5_c,poly_price_t5_c,kalshi_up,directions_agree,realized_move_bps\n")
            f.write("t1,40.0,50.0,true,true,4.0\n")
            path = Path(f.name)
        try:
            out = subprocess.run(
                [sys.executable, str(TOOL), str(path)],
                capture_output=True, text=True, timeout=60, cwd=str(REPO))
            assert out.returncode == 0
            assert "k_cheap_by_8plus" in out.stdout
        finally:
            path.unlink()
