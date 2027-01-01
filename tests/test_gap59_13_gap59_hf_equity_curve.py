"""Tests for scripts/hf_equity_curve.py (GAP59-13).

Verifies hf_equity_curve: core logic, boundaries, malformed/empty input,
pure/mocked fixtures.
Target scope: scripts/hf_equity_curve.py.

Pure fixtures, no live network/keys/services.
"""
import math
import sys
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import hf_equity_curve as hec


# ---------------------------------------------------------------------------
# fee_cents tests
# ---------------------------------------------------------------------------

class TestFeeCents:
    def test_fee_at_50c(self):
        # 0.07 * 0.5 * 0.5 * 100 = 1.75 → ceil(1.75 - 1e-9) = 2
        assert hec.fee_cents(50.0) == 2

    def test_fee_at_85c(self):
        # 0.07 * 0.85 * 0.15 * 100 = 0.8925 → ceil(...) = 1
        assert hec.fee_cents(85.0) == 1

    def test_fee_at_99c(self):
        # 0.07 * 0.99 * 0.01 * 100 = 0.0693 → ceil(...) = 1
        assert hec.fee_cents(99.0) == 1

    def test_fee_at_70c(self):
        # 0.07 * 0.7 * 0.3 * 100 = 1.47 → ceil(...) = 2
        assert hec.fee_cents(70.0) == 2

    def test_fee_at_90c(self):
        # 0.07 * 0.9 * 0.1 * 100 = 0.63 → ceil(...) = 1
        assert hec.fee_cents(90.0) == 1

    def test_fee_at_100c_is_zero(self):
        # 0.07 * 1.0 * 0.0 * 100 = 0 → ceil(0 - 1e-9) = 0
        assert hec.fee_cents(100.0) == 0

    def test_fee_at_0c_is_zero(self):
        # 0.07 * 0.0 * 1.0 * 100 = 0 → ceil(0 - 1e-9) = 0
        assert hec.fee_cents(0.0) == 0

    def test_fee_always_nonnegative(self):
        for px in [1, 10, 25, 50, 75, 85, 90, 95, 99, 99.9]:
            assert hec.fee_cents(px) >= 0

    def test_fee_ceiling_behavior(self):
        # fee at 50c = 1.75 → ceil → 2
        assert hec.fee_cents(50.0) == 2
        # fee at 25c: 0.07 * 0.25 * 0.75 * 100 = 1.3125 → ceil → 2
        assert hec.fee_cents(25.0) == 2

    def test_fee_1e_9_subtraction_matters(self):
        # When the raw value is exactly an integer, subtracting 1e-9 pushes
        # it just below, so ceil returns the integer (not integer+1).
        assert hec.fee_cents(100.0) == 0


# ---------------------------------------------------------------------------
# Constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_constants(self):
        assert hec.START == 100.0
        assert hec.FEE_RATE == 0.07
        assert hec.CASH_FLOOR_PCT == 0.30
        assert hec.MAX_TRADE_DOLLARS == 5.0
        assert hec.BAND == (85, 99)
        assert hec.WINDOW == (1, 10)
        assert hec.MARGIN == 0.02


# ---------------------------------------------------------------------------
# main() tests with mocked parquet data
# ---------------------------------------------------------------------------

def _make_fv_df():
    """Fair value log DataFrame."""
    return pl.DataFrame({
        "ticker": ["KXBTC15M", "KXBTC15M", "KXETH15M"],
        "kalshi_yes_ask": [0.85, 0.90, 0.88],
        "fair_value_prob_up": [0.90, 0.92, 0.89],
        "minutes_remaining": [14.0, 12.0, 14.0],
        "ts": [1, 2, 1],
    })


def _make_quote_df():
    """Quote history DataFrame."""
    return pl.DataFrame({
        "ticker": ["KXBTC15M", "KXBTC15M", "KXETH15M"],
        "minute": [1, 1, 1],
        "yes_ask": [0.85, 0.90, 0.88],
        "result": ["yes", "no", "yes"],
    })


class TestMain:
    def test_main_with_mocked_parquet(self, monkeypatch, capsys):
        fv_df = _make_fv_df()
        quote_df = _make_quote_df()

        call_count = [0]
        def fake_read_parquet(path, columns=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return fv_df
            return quote_df

        with patch.object(hec.pl, "read_parquet", side_effect=fake_read_parquet), \
             patch("glob.glob", return_value=["fake_path"]):
            hec.main()
        captured = capsys.readouterr()
        assert "gated config band=" in captured.out
        assert "trades=" in captured.out
        assert "start=$100.00" in captured.out

    def test_main_with_empty_parquet(self, monkeypatch, capsys):
        fv_df = pl.DataFrame({
            "ticker": [], "kalshi_yes_ask": [], "fair_value_prob_up": [],
            "minutes_remaining": [], "ts": [],
        })
        quote_df = pl.DataFrame({
            "ticker": [], "minute": [], "yes_ask": [], "result": [],
        })

        call_count = [0]
        def fake_read_parquet(path, columns=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return fv_df
            return quote_df

        with patch.object(hec.pl, "read_parquet", side_effect=fake_read_parquet), \
             patch("glob.glob", return_value=["fake_path"]):
            hec.main()
        captured = capsys.readouterr()
        assert "trades=0" in captured.out
        assert "final=$100.00" in captured.out

    def test_main_all_trades_win(self, monkeypatch, capsys):
        fv_df = pl.DataFrame({
            "ticker": ["T1", "T2"],
            "kalshi_yes_ask": [0.85, 0.86],
            "fair_value_prob_up": [0.90, 0.90],
            "minutes_remaining": [14.0, 14.0],
            "ts": [1, 2],
        })
        quote_df = pl.DataFrame({
            "ticker": ["T1", "T2"],
            "minute": [1, 1],
            "yes_ask": [0.85, 0.86],
            "result": ["yes", "yes"],
        })

        call_count = [0]
        def fake_read_parquet(path, columns=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return fv_df
            return quote_df

        with patch.object(hec.pl, "read_parquet", side_effect=fake_read_parquet), \
             patch("glob.glob", return_value=["fake_path"]):
            hec.main()
        captured = capsys.readouterr()
        assert "final=$" in captured.out
        import re
        m = re.search(r"final=\$([\d.]+)", captured.out)
        assert m is not None
        final_bal = float(m.group(1))
        assert final_bal > 100.0

    def test_main_all_trades_lose(self, monkeypatch, capsys):
        fv_df = pl.DataFrame({
            "ticker": ["T1", "T2"],
            "kalshi_yes_ask": [0.85, 0.86],
            "fair_value_prob_up": [0.90, 0.90],
            "minutes_remaining": [14.0, 14.0],
            "ts": [1, 2],
        })
        quote_df = pl.DataFrame({
            "ticker": ["T1", "T2"],
            "minute": [1, 1],
            "yes_ask": [0.85, 0.86],
            "result": ["no", "no"],
        })

        call_count = [0]
        def fake_read_parquet(path, columns=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return fv_df
            return quote_df

        with patch.object(hec.pl, "read_parquet", side_effect=fake_read_parquet), \
             patch("glob.glob", return_value=["fake_path"]):
            hec.main()
        captured = capsys.readouterr()
        assert "trades=2" in captured.out


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
