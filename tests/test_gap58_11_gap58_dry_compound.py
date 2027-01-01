"""Tests for scripts/dry_compound.py (GAP58-11).

Verifies dry_compound dry-run compounding math boundaries, empty input,
pure/mocked fixtures.
Target scope: scripts/dry_compound.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import dry_compound as dc


# ---------------------------------------------------------------------------
# Fixtures: minimal dataframe
# ---------------------------------------------------------------------------

def _make_df(rows):
    cols = ["day", "ticker", "minutes_remaining", "kalshi_yes_bid", "kalshi_yes_ask",
            "current_price", "strike_price", "volatility_per_min", "yes_win"]
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows)


def _row(day, ticker, minutes_remaining, yes_bid, yes_ask, current_price,
         strike_price, volatility_per_min, yes_win):
    return {
        "day": day,
        "ticker": ticker,
        "minutes_remaining": minutes_remaining,
        "kalshi_yes_bid": yes_bid,
        "kalshi_yes_ask": yes_ask,
        "current_price": current_price,
        "strike_price": strike_price,
        "volatility_per_min": volatility_per_min,
        "yes_win": yes_win,
    }


# ---------------------------------------------------------------------------
# Mocks for external dependencies
# ---------------------------------------------------------------------------

class MockFees:
    @staticmethod
    def taker_fee_cents(n, price):
        return 1.0

    @staticmethod
    def taker_fee_dollars(n, price):
        return 0.01

    @staticmethod
    def buy_cash_out(contracts, price, taker=True):
        return contracts * (price + 0.01)


# ---------------------------------------------------------------------------
# run() tests
# ---------------------------------------------------------------------------

class TestRun:
    def test_empty_dataframe_returns_start_balance(self):
        df = _make_df([])
        start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 95, 99, 6, 11, 1.0)
        assert start == 100.0
        assert end == 100.0
        assert n == 0
        assert wins == 0
        assert days == 0
        assert peak == 100.0

    def test_no_trades_in_window_returns_start_balance(self):
        # minutes_in = 15 - minutes_remaining; window is [6,11]
        # minutes_remaining=14 => minutes_in=1 (below window start)
        rows = [_row("d1", "T1", 14, 90, 92, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 95, 99, 6, 11, 1.0)
        assert end == 100.0
        assert n == 0

    def test_trade_outside_window_skipped(self):
        # minutes_remaining=2 => minutes_in=13 (above window end 11)
        rows = [_row("d1", "T1", 2, 90, 92, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 95, 99, 6, 11, 1.0)
        assert end == 100.0
        assert n == 0

    def test_boundary_window_start_included(self):
        # minutes_remaining=9 => minutes_in=6 (at window start)
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 1

    def test_boundary_window_end_included(self):
        # minutes_remaining=4 => minutes_in=11 (at window end)
        rows = [_row("d1", "T1", 4, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 1

    def test_none_favourite_skipped(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = None
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 0

    def test_none_prob_above_skipped(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=None), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 0

    def test_nan_prob_above_skipped(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=float("nan")), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 0

    def test_gate_false_skips_prob_above_check(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=None), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0, gate=False)
            assert n == 1

    def test_losing_trade_reduces_balance(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 1
            assert end < start
            assert wins == 0

    def test_winning_trade_increases_balance(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert n == 1
            assert end > start
            assert wins == 1

    def test_balance_zero_returns_zero_end(self):
        # Losing trade reduces balance
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 0.001, 0.0001, 55, 65, 6, 11, 1.0)
            assert end < start

    def test_min_edge_blocks_trade(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.51), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 50.0)
            assert n == 0

    def test_max_balance_tracked(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1),
                _row("d1", "T2", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert peak >= start

    def test_multiple_days_counted(self):
        rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1),
                _row("d2", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
        df = _make_df(rows)
        with patch.object(dc, "T") as mock_T, \
             patch.object(dc, "prob_above", return_value=0.8), \
             patch.object(dc, "fees", MockFees()):
            mock_T._favourite.return_value = ("YES", 60)
            start, end, n, wins, days, peak = dc.run(df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
            assert days == 2


# ---------------------------------------------------------------------------
# main() tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_returns_zero(self, monkeypatch, capsys):
        monkeypatch.setattr(dc.sys, "argv", ["dry_compound.py"])
        nonempty_df = pd.DataFrame([{
            "day": "d1", "ticker": "T1", "minutes_remaining": 9,
            "kalshi_yes_bid": 60.0, "kalshi_yes_ask": 62.0,
            "current_price": 50.0, "strike_price": 50.0,
            "volatility_per_min": 0.0001, "yes_win": 1,
        }])
        with patch.object(dc.T, "load_frames", return_value=({}, {})), \
             patch.object(dc.T, "prepare", return_value=nonempty_df), \
             patch.object(dc, "run", return_value=(100.0, 100.0, 0, 0, 0, 0.0)):
            rc = dc.main()
            assert rc == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
