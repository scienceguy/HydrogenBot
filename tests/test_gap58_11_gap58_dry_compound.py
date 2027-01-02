"""Tests for scripts/dry_compound.py (GAP58-11).

Verifies dry_compound dry-run compounding math boundaries, empty input,
pure/mocked fixtures.
Target scope: scripts/dry_compound.py.

Pure fixtures, no live network/keys/services.

This extended pass adds gaps the first 16 did not pin (all characterizations;
production is not modified):

  * min_edge is a strict `<` skip: an EXACTLY-equal edge still trades (the
    boundary is not symmetric with the window boundaries, which are inclusive).
  * a NO side goes through 1.0 - p_yes and its own win test (yes_win == 0.0),
    not just the YES path.
  * one entry per market: the group is sorted by minutes_remaining DESCENDING
    and the first in-window row wins, then `break`s - so a later row for the
    same ticker (even a winner) never trades.
  * contracts can be fractional and BELOW 1 (sub-contract sizing): the loop
    only shrinks by 0.01 while the cost exceeds the stake, it never rounds to
    an integer, so a tiny stake still "trades" by a fraction of a contract.
  * peak == start when every trade loses (max_balance is only raised on a win
    path, and a losing first trade never moves it).
  * days counts every distinct day in the frame, including days with no
    eligible trade (it is not a count of active days).
  * the price conversion is int(round(quote * 100)) - Python half-to-even, so
    a 0.605 bid becomes 60c and a 0.625 ask becomes 62c, not 61/63.
  * the fatal-balance early return fires BEFORE n += 1: the trade that zeroes
    the balance is reported in the tuple as (start, 0.0, n, wins, days, 0.0)
    with n NOT counting it and peak 0.0.
  * main divides by start unconditionally, so --balance 0 raises
    ZeroDivisionError instead of reporting, and a profitable run prints the
    compound/trade line and the target extrapolation.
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
# Extended gaps: strict min_edge, the NO side, one entry per market, sub-contract
# sizing, peak on all-loss, days with no trades, half-to-even price ticks, the
# fatal-balance early return, and main's zero-balance / target-print paths.
# ---------------------------------------------------------------------------

def _run_mocked(df, favourite=("YES", 60), p=0.8, min_edge=1.0, gate=True,
                balance=100.0, pct=0.1, lo=55, hi=65, w_start=6, w_end=11):
    with patch.object(dc, "T") as mock_T, \
         patch.object(dc, "prob_above", return_value=p), \
         patch.object(dc, "fees", MockFees()):
        mock_T._favourite.return_value = favourite
        return dc.run(df, balance, pct, lo, hi, w_start, w_end, min_edge,
                      gate=gate)


def test_min_edge_exact_equal_still_trades_but_just_below_blocks():
    # the skip is a STRICT '<', so an exactly-equal edge trades - the mirror
    # image of the inclusive window boundaries, which are a different comparison
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
    df = _make_df(rows)
    # 51.0 - 60 - 1 = -10.0, exactly min_edge
    start, end, n, wins, days, peak = _run_mocked(df, p=0.51, min_edge=-10.0)
    assert n == 1 and wins == 1
    # 50.9 - 60 - 1 = -10.1, one tenth below -> blocked
    start, end, n, wins, days, peak = _run_mocked(df, p=0.509, min_edge=-10.0)
    assert n == 0 and wins == 0


def test_no_side_favourite_uses_the_complement_and_its_own_win():
    # side == "NO" trades 1.0 - p_yes and wins on yes_win == 0.0, not on 1.0
    win_df = _make_df([_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0)])
    start, end, n, wins, days, peak = _run_mocked(
        win_df, favourite=("NO", 40), min_edge=-1000.0)
    assert n == 1 and wins == 1 and end > start

    lose_df = _make_df([_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)])
    start, end, n, wins, days, peak = _run_mocked(
        lose_df, favourite=("NO", 40), min_edge=-1000.0)
    assert n == 1 and wins == 0 and end < start


def test_one_entry_per_market_uses_latest_remaining_first_then_breaks():
    # the group is sorted by minutes_remaining DESCENDING and the first
    # in-window row wins, then break - so the later (winner) row for the same
    # ticker never trades
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0),   # first: loss
            _row("d1", "T1", 4, 60, 62, 50.0, 50.0, 0.0001, 1)]   # never used
    df = _make_df(rows)
    start, end, n, wins, days, peak = _run_mocked(df)
    assert n == 1 and wins == 0 and end < start


def test_fractional_contracts_below_one_still_trade():
    # the sizing loop shrinks by 0.01 while the cost exceeds the stake but
    # never rounds to an integer, so a sub-contract stake still "trades"
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)]
    df = _make_df(rows)
    start, end, n, wins, days, peak = _run_mocked(df, pct=1e-9)
    assert n == 1 and wins == 1
    assert end != start
    assert abs(end - start) < 0.01  # a fraction of a cent, i.e. < 1 contract


def test_peak_equals_start_when_every_trade_loses():
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0),
            _row("d1", "T2", 9, 60, 62, 50.0, 50.0, 0.0001, 0)]
    df = _make_df(rows)
    start, end, n, wins, days, peak = _run_mocked(df)
    assert n == 2 and wins == 0
    assert end < start
    assert peak == start  # max_balance is only raised on a winning path


def test_days_counts_days_with_no_trades():
    # days is a count of distinct days IN THE FRAME, not of active days: d2
    # has only out-of-window rows and still counts
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1),
            _row("d2", "T1", 14, 60, 62, 50.0, 50.0, 0.0001, 1)]
    df = _make_df(rows)
    start, end, n, wins, days, peak = _run_mocked(df)
    assert days == 2 and n == 1 and wins == 1


def test_price_conversion_uses_half_to_even_rounding():
    # int(round(quote * 100)): Python's round is half-to-even, so 0.605 -> 60c
    # and 0.625 -> 62c, not 61/63
    rows = [_row("d1", "T1", 9, 0.605, 0.625, 50.0, 50.0, 0.0001, 1)]
    df = _make_df(rows)
    with patch.object(dc, "T") as mock_T, \
         patch.object(dc, "prob_above", return_value=0.8), \
         patch.object(dc, "fees", MockFees()):
        mock_T._favourite.return_value = ("YES", 60)
        start, end, n, wins, days, peak = dc.run(
            df, 100.0, 0.1, 55, 65, 6, 11, 1.0)
        assert n == 1
        assert mock_T._favourite.call_args.args[:2] == (60, 62)
        assert mock_T._favourite.call_args.args[2:] == (55, 65)


def test_fatal_balance_early_return_omits_the_fatal_trade():
    # the balance<=0 return fires BEFORE n += 1: the trade that zeroes the
    # balance is not counted, and peak is reported as 0.0 (not the max)
    rows = [_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 0)]
    df = _make_df(rows)
    start, end, n, wins, days, peak = _run_mocked(
        df, balance=1.0, pct=1.0, min_edge=-1000.0)
    assert start == 1.0 and end == 0.0
    assert n == 0 and wins == 0, "the fatal trade is not counted"
    assert days == 1 and peak == 0.0


def test_main_zero_balance_raises_zero_division_error(monkeypatch, capsys):
    # main prints end/start unconditionally, so a --balance 0 run dies with
    # ZeroDivisionError instead of reporting a 0.00x multiple
    monkeypatch.setattr(dc.sys, "argv", ["dry_compound.py", "--balance", "0"])
    df = _make_df([_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)])
    with patch.object(dc.T, "load_frames", return_value=({}, {})), \
         patch.object(dc.T, "prepare", return_value=df), \
         patch.object(dc, "run", return_value=(0.0, 0.0, 0, 0, 0, 0.0)):
        with pytest.raises(ZeroDivisionError):
            dc.main()


def test_main_prints_compound_per_trade_and_target_extrapolation(monkeypatch,
                                                                capsys):
    monkeypatch.setattr(dc.sys, "argv", ["dry_compound.py"])
    df = _make_df([_row("d1", "T1", 9, 60, 62, 50.0, 50.0, 0.0001, 1)])
    with patch.object(dc.T, "load_frames", return_value=({}, {})), \
         patch.object(dc.T, "prepare", return_value=df), \
         patch.object(dc, "run", return_value=(100.0, 200.0, 10, 6, 5, 250.0)):
        assert dc.main() == 0
    out = capsys.readouterr().out
    assert "(2.00x)" in out and "peak $250.00" in out
    assert "60.0% win" in out and "2.0/day" in out
    assert "compound/trade" in out
    # (200/100)**(1/10) - 1 ~ +7.177%
    assert "+7.177%" in out
    assert "to reach $10,000" in out
    assert "more trades" in out and "more days" in out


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
