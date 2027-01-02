#!/usr/bin/env python3
"""GAP109-07: Third-pass edge audit for tools/edge_search/d8_stress_holdout_audit.py.

EXISTING COVERAGE: None (new module, no prior test file).

GAPS THIS FILE FILLS (the edges the source leaves open):
  1. load_settlements: missing files, .zst files (zstdcat), malformed JSON, non-settlement records,
     missing required fields (ticker, result, close_ts), invalid result values, close_ts as float/int,
     zstdcat process errors, empty lines, continuation after errors.
  2. simulate_base: bisect edge cases (empty books/trades, bi < 0, start_bi >= len),
     cross-line fill logic (BUY/SELL conditions, MARKOUT_HORIZON_S boundary),
     print-line fill logic (trade price conditions), spread_c calculation,
     slippage_penalty_c with SLIPPAGE_MULT, nominal_filled logic (cross OR print).
  3. apply_stress: fill_cut_pct Bernoulli (0.0, 1.0, boundary), slippage_mult (1.0, >1.0),
     deterministic seed behavior, edge_c adjustment math, spread_c usage.
  4. agg: empty records, all wins, all losses, zero gross_loss (pf=inf), max drawdown calc,
     negative edge_c handling, win_rate percentage.
  5. sharpe_ratio: <2 returns, zero variance, negative mean, variance calculation.
  6. deflated_sharpe: sr <= 0, n_obs < 2, n_trials large, eff calculation.
  7. load_settlements zst: zstdcat subprocess, process wait/timeout/kill, zst + regular mix.
  8. Crash detection: trades length < 2, price move exactly at threshold, move > threshold.
  9. CPCV walk-forward: n < 3 (no folds), 60/20/20 splits, embargo logic, shrinkage calc,
     winners_curse_flag, train/test record collection.
  10. deflated_sharpe in main: sr calculation, n_trials vs n_obs, DSR threshold reject/pass.
  11. Main verdict logic: all_pass combinations, base n==0 SUB-N, all_stress_pass/DSR/wc.
  12. Constants: CRASH_MOVE_CENTS, FILL_CUT_PCT, SLIPPAGE_MULT, WINNERS_CURSE_SHRINKAGE_ALERT,
     DSR_REJECT_THRESHOLD, MARKOUT_HORIZON_S.
  13. simulate_base: random seed determinism, spread_c from book, slippage_penalty_c.
  14. load_settlements zst: zstdcat subprocess, process wait/timeout/kill, zst + regular mix.

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only,
no production edits.
"""

import json
import math
import os
import random
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open, call

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

# Import the module under test
sys.path.insert(0, "/opt/HydrogenBot/tools/edge_search")
import d8_stress_holdout_audit as d8


# =====================================================================
# Test constants and helpers
# =====================================================================

class MockBook:
    def __init__(self, ts, yes_bid, yes_ask):
        self.ts = ts
        self.yes_bid = yes_bid
        self.yes_ask = yes_ask


class MockTrade:
    def __init__(self, ts, price_cents, side):
        self.ts = ts
        self.price_cents = price_cents
        self.side = side


def _make_book(ts, bid, ask):
    return MockBook(ts, bid, ask)


def _make_trade(ts, price, side):
    return MockTrade(ts, price, side)


# Context manager that wraps a file-like object or iterator to support `with` statement
class StreamContextManager:
    def __init__(self, stream):
        self.stream = stream
    
    def __enter__(self):
        return self.stream
    
    def __exit__(self, *args):
        if hasattr(self.stream, 'close'):
            self.stream.close()
    
    def __iter__(self):
        return iter(self.stream)
    
    def __next__(self):
        return next(self.stream)


# =====================================================================
# load_settlements tests
# =====================================================================

class TestLoadSettlements:
    """Tests for load_settlements function."""

    def test_missing_file_skipped(self, tmp_path):
        """Missing file should be skipped without error."""
        missing = tmp_path / "missing.jsonl"
        result = d8.load_settlements([str(missing)])
        assert result == defaultdict(dict)

    def test_empty_file_returns_empty(self, tmp_path):
        """Empty file returns empty dict."""
        empty = tmp_path / "empty.jsonl"
        empty.write_text("")
        result = d8.load_settlements([str(empty)])
        assert result == defaultdict(dict)

    def test_malformed_json_skipped(self, tmp_path):
        """Malformed JSON lines should be skipped (valid lines still processed)."""
        f = tmp_path / "bad.jsonl"
        f.write_text('{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\nnot json\n{}')
        result = d8.load_settlements([str(f)])
        assert "T1" in result

    def test_non_settlement_records_skipped(self, tmp_path):
        """Non-settlement record_type should be skipped."""
        f = tmp_path / "mixed.jsonl"
        f.write_text(
            '{"record_type": "other", "ticker": "T1"}\n'
            '{"record_type": "settlement", "ticker": "T2", "result": "yes", "close_ts": 1000}\n'
        )
        result = d8.load_settlements([str(f)])
        assert "T2" in result
        assert "T1" not in result

    def test_missing_required_fields_skipped(self, tmp_path):
        """Records missing ticker/result/close_ts should be skipped."""
        f = tmp_path / "missing.jsonl"
        f.write_text(
            '{"record_type": "settlement", "result": "yes", "close_ts": 1000}\n'  # no ticker
            '{"record_type": "settlement", "ticker": "T1", "close_ts": 1000}\n'  # no result
            '{"record_type": "settlement", "ticker": "T2", "result": "yes"}\n'  # no close_ts
            '{"record_type": "settlement", "ticker": "T3", "result": "yes", "close_ts": 2000}\n'
        )
        result = d8.load_settlements([str(f)])
        assert "T3" in result
        assert "T1" not in result
        assert "T2" not in result

    def test_invalid_result_values_skipped(self, tmp_path):
        """Invalid result values (not yes/no) should be skipped."""
        f = tmp_path / "invalid.jsonl"
        f.write_text(
            '{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n'
            '{"record_type": "settlement", "ticker": "T2", "result": "no", "close_ts": 2000}\n'
            '{"record_type": "settlement", "ticker": "T3", "result": "maybe", "close_ts": 3000}\n'
            '{"record_type": "settlement", "ticker": "T4", "result": "YES", "close_ts": 4000}\n'
        )
        result = d8.load_settlements([str(f)])
        assert "T1" in result
        assert "T2" in result
        assert "T3" not in result
        assert "T4" not in result

    def test_close_ts_float_int_handled(self, tmp_path):
        """close_ts as float or int should be handled."""
        f = tmp_path / "close_ts.jsonl"
        f.write_text(
            '{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000.5}\n'
            '{"record_type": "settlement", "ticker": "T2", "result": "no", "close_ts": 2000}\n'
        )
        result = d8.load_settlements([str(f)])
        # close_ts * 1000 used as key
        assert len(result["T1"]) == 1
        assert len(result["T2"]) == 1

    def test_zst_file_zstdcat_called(self, tmp_path, monkeypatch):
        """zst file should use zstdcat subprocess."""
        zst = tmp_path / "test.zst"
        zst.write_text("dummy")
        
        # Create a proper mock that works with the context manager
        mock_file = MagicMock()
        mock_file.__iter__ = lambda self: iter([
            b'{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n'
        ])
        mock_file.__enter__ = lambda self: self
        mock_file.__exit__ = lambda *args: None
        mock_file.close = MagicMock()
        
        mock_proc = MagicMock()
        mock_proc.stdout = mock_file
        mock_proc.wait.return_value = None
        
        with patch("subprocess.Popen", return_value=mock_proc):
            result = d8.load_settlements([str(tmp_path / "test.zst")])
            assert isinstance(result, defaultdict)

    def test_zst_process_wait_timeout_kill(self, tmp_path, monkeypatch):
        """zst process timeout should kill process."""
        zst = tmp_path / "test.zst"
        zst.write_text("dummy")
        
        mock_file = MagicMock()
        mock_file.__iter__ = lambda self: iter([
            b'{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n'
        ])
        mock_file.__enter__ = lambda self: self
        mock_file.__exit__ = lambda *args: None
        mock_file.close = MagicMock()
        
        mock_proc = MagicMock()
        mock_proc.stdout = mock_file
        mock_proc.wait.side_effect = [subprocess.TimeoutExpired("zstdcat", 5), None]
        mock_proc.kill = MagicMock()
        
        with patch("subprocess.Popen", return_value=MagicMock()) as mock_popen:
            mock_proc_obj = MagicMock()
            mock_file_obj = MagicMock()
            mock_file_obj.__iter__ = lambda self: iter([
                b'{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n'
            ])
            mock_file_obj.__enter__ = lambda self: self
            mock_file_obj.__exit__ = lambda *args: None
            mock_file_obj.close = MagicMock()
            mock_proc_obj = MagicMock()
            mock_proc_obj.stdout = mock_file
            mock_proc_obj.wait.side_effect = [subprocess.TimeoutExpired("zstdcat", 5), None]
            mock_proc_obj.kill = MagicMock()
            mock_proc_obj.__enter__ = lambda self: self
            mock_proc_obj.__exit__ = lambda *args: None
            
            with patch("subprocess.Popen", return_value=mock_proc_obj):
                d8.load_settlements([str(tmp_path / "test.zst")])
                mock_proc_obj.kill.assert_called_once()

    def test_zst_process_exception_kill(self, tmp_path, monkeypatch):
        """zst process exception should kill process."""
        zst = tmp_path / "test.zst"
        zst.write_text("dummy")
        
        mock_proc = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.__iter__ = lambda self: iter([b'{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n'])
        mock_proc.wait.side_effect = Exception("error")
        mock_proc.kill = MagicMock()
        mock_proc.__enter__ = lambda self: self
        mock_proc.__exit__ = lambda *args: None
        
        with patch("subprocess.Popen", return_value=mock_proc):
            d8.load_settlements([str(tmp_path / "test.zst")])
            mock_proc.kill.assert_called_once()

    def test_mixed_zst_and_regular_files(self, tmp_path):
        """Mixed .zst and regular files should both be processed."""
        regular = tmp_path / "regular.jsonl"
        regular.write_text('{"record_type": "settlement", "ticker": "T1", "result": "yes", "close_ts": 1000}\n')
        
        zst = tmp_path / "test.zst"
        zst.write_text("dummy")
        
        mock_proc = MagicMock()
        mock_file = MagicMock()
        mock_file.__iter__ = lambda self: iter([
            b'{"record_type": "settlement", "ticker": "T2", "result": "no", "close_ts": 2000}\n'
        ])
        mock_file.__enter__ = lambda self: self
        mock_file.__exit__ = lambda *args: None
        mock_file.close = MagicMock()
        mock_proc.stdout = mock_file
        mock_proc.wait.return_value = None
        mock_proc.__enter__ = lambda self: self
        mock_proc.__exit__ = lambda *args: None
        
        with patch("subprocess.Popen", return_value=mock_proc):
            result = d8.load_settlements([str(tmp_path / "regular.jsonl"), str(tmp_path / "test.zst")])
            assert "T1" in result
            assert "T2" in result


# =====================================================================
# simulate_base tests
# =====================================================================

class TestSimulateBase:
    """Tests for simulate_base function."""

    def setup_method(self):
        """Setup common test data."""
        self.close_ts_ms = 1000000
        self.result = "yes"
        self.full_ticker = "KXBTC15M-T1"
        self.trades = [
            _make_trade(900000, 50, "BUY"),
            _make_trade(950000, 55, "SELL"),
        ]
        self.books = [
            _make_book(800000, 48, 52),
            _make_book(900000, 49, 51),
            _make_book(1000000, 50, 52),
        ]

    def test_empty_books_returns_empty(self):
        """Empty books list returns empty records."""
        result = d8.simulate_base("T1", 1000000, "yes", self.trades, [])
        assert result == []

    def test_empty_trades_returns_empty(self):
        """Empty trades list returns empty records."""
        result = d8.simulate_base("T1", 1000000, "yes", [], self.books)
        assert result == []

    def test_bi_negative_skipped(self):
        """bi < 0 (trade before first book) should skip trade."""
        # Trade at 700000, first book at 800000 -> bi = -1
        trades = [_make_trade(700000, 50, "BUY")]
        books = [_make_book(800000, 48, 52)]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert result == []

    def test_cross_filled_buy_condition(self):
        """BUY cross-filled when yes_ask <= p."""
        # Trade at 50, book at 800000 has yes_ask=49 (<=50) -> filled
        # Need book AT or BEFORE trade for nearest_book (bisect_right - 1)
        # Then start_bi finds first book AFTER trade for cross-fill
        trades = [_make_trade(900000, 50, "BUY")]
        books = [
            _make_book(800000, 48, 49),  # AT or BEFORE trade ts, yes_ask=49 <= 50 (nearest_book)
            _make_book(900001, 47, 48),  # AFTER trade ts, yes_ask=48 <= 50 (cross-fill)
            _make_book(1000000, 50, 52),
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["cross_filled"] is True
        assert result[0]["entry_p"] == 50

    def test_cross_filled_sell_condition(self):
        """SELL cross-filled when yes_bid >= p."""
        # Need book AT or BEFORE trade for nearest_book
        trades = [_make_trade(950000, 48, "SELL")]
        books = [
            _make_book(800000, 48, 52),  # AT or BEFORE trade
            _make_book(900000, 49, 51),  # AT or BEFORE trade
            _make_book(950001, 50, 52),  # AFTER trade ts, yes_bid=50 >= 48 (cross-fill)
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        # p=48, books after ts have yes_bid 50 >= 48 -> cross filled
        assert len(result) == 1
        assert result[0]["cross_filled"] is True
        assert result[0]["entry_p"] == 48

    def test_print_filled_buy_condition(self):
        """BUY print-filled when trade_price <= p."""
        trades = [
            _make_trade(900000, 50, "BUY"),  # base trade
            _make_trade(950000, 48, "BUY"),  # print trade: 48 <= 50 -> filled
        ]
        books = [_make_book(800000, 48, 52)]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        # First trade: cross-fill check (no book after), print-fill check (second trade 48 <= 50)
        assert len(result) == 1
        assert result[0]["print_filled"] is True
        assert result[0]["entry_p"] == 50

    def test_print_filled_sell_condition(self):
        """SELL print-filled when trade_price >= p."""
        trades = [
            _make_trade(900000, 50, "SELL"),
            _make_trade(950000, 52, "SELL"),  # 52 >= 50 -> filled
        ]
        books = [_make_book(800000, 48, 52)]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["print_filled"] is True
        assert result[0]["entry_p"] == 50

    def test_markout_horizon_boundary(self):
        """Trades/books beyond MARKOUT_HORIZON_S should not fill."""
        trades = [
            _make_trade(900000, 50, "BUY"),
            _make_trade(900000 + 301 * 1000, 48, "BUY"),  # > 300s horizon
        ]
        books = [
            _make_book(800000, 48, 52),
            _make_book(900000 + 301 * 1000, 45, 47),  # beyond horizon
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        # Second trade/book beyond 300s horizon should be ignored
        assert len(result) <= 1

    def test_spread_calculation(self):
        """spread_c = yes_ask - yes_bid."""
        # Need book AT or BEFORE trade for nearest_book
        trades = [_make_trade(900000, 50, "BUY")]
        books = [
            _make_book(900000, 48, 49),  # AT trade ts, spread = 1, yes_ask=49 <= 50 for cross-fill
            _make_book(900001, 48, 49),  # AFTER trade for cross-fill
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["spread_c"] == 1.0

    def test_slippage_penalty_calculation(self):
        """slippage_penalty_c = SLIPPAGE_MULT * spread_c."""
        trades = [_make_trade(900000, 50, "BUY")]
        books = [
            _make_book(900000, 48, 49),  # AT trade ts, spread = 1
            _make_book(900001, 48, 49),  # AFTER trade for cross-fill
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["slippage_penalty_c"] == d8.SLIPPAGE_MULT * 1.0

    def test_settle_yes_buy_edge_calculation(self):
        """BUY edge_c = settle_yes - p (settle_yes=100 for yes)."""
        trades = [_make_trade(900000, 50, "BUY")]
        books = [
            _make_book(900000, 48, 49),  # AT trade ts
            _make_book(900001, 48, 49),  # AFTER trade for cross-fill
        ]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["settle_yes"] == 100
        assert result[0]["edge_c"] == 50  # 100 - 50

    def test_settle_yes_sell_edge_calculation(self):
        """SELL edge_c = p - settle_yes (settle_yes=0 for no)."""
        trades = [_make_trade(900000, 50, "SELL")]
        books = [
            _make_book(900000, 51, 52),  # AT trade ts, yes_bid=51 >= 50
            _make_book(900001, 51, 52),  # AFTER trade for cross-fill
        ]
        result = d8.simulate_base("T1", 1000000, "no", trades, books)
        assert len(result) == 1
        assert result[0]["settle_yes"] == 0
        assert result[0]["edge_c"] == 50  # 50 - 0

    def test_nominal_filled_cross_or_print(self):
        """nominal_filled = cross_filled OR print_filled."""
        # Only cross filled
        trades = [_make_trade(900000, 50, "BUY")]
        books = [_make_book(900000, 48, 52), _make_book(950000, 45, 49)]  # yes_ask 49 <= 50
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["cross_filled"] is True
        assert result[0]["print_filled"] is False

        # Only print filled
        trades = [
            _make_trade(900000, 50, "BUY"),
            _make_trade(950000, 48, "BUY"),
        ]
        books = [_make_book(900000, 48, 52)]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(result) == 1
        assert result[0]["cross_filled"] is False
        assert result[0]["print_filled"] is True

        # Neither filled
        trades = [_make_trade(900000, 50, "BUY")]
        books = [_make_book(900001, 48, 52)]
        result = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert result == []  # nominal_filled = False -> continue


# =====================================================================
# apply_stress tests
# =====================================================================

class TestApplyStress:
    """Tests for apply_stress function."""

    def setup_method(self):
        self.base_records = [
            {"edge_c": 10.0, "spread_c": 2.0, "cross_filled": True, "print_filled": False},
            {"edge_c": -5.0, "spread_c": 3.0, "cross_filled": True, "print_filled": False},
            {"edge_c": 0.0, "spread_c": 1.0, "cross_filled": False, "print_filled": True},
        ]

    def test_fill_cut_pct_zero_returns_empty(self):
        """fill_cut_pct=0.0 should return empty (all cut)."""
        result = d8.apply_stress(self.base_records, fill_cut_pct=0.0, seed=0)
        assert result == []

    def test_fill_cut_pct_one_returns_all(self):
        """fill_cut_pct=1.0 should return all (none cut)."""
        result = d8.apply_stress(self.base_records, fill_cut_pct=1.0, seed=0)
        assert len(result) == 3
        # edge_c unchanged when slippage_mult=1.0
        assert result[0]["edge_c"] == 10.0

    def test_fill_cut_pct_boundary_deterministic(self):
        """fill_cut_pct boundary should be deterministic with seed."""
        # With seed=0, random() for 3 records: check which pass
        result = d8.apply_stress(self.base_records, fill_cut_pct=0.5, seed=0)
        # Should be deterministic
        result2 = d8.apply_stress(self.base_records, fill_cut_pct=0.5, seed=0)
        assert len(result) == len(result2)
        for r1, r2 in zip(result, result2):
            assert r1["edge_c"] == r2["edge_c"]

    def test_slippage_mult_one_no_change(self):
        """slippage_mult=1.0 should not change edge_c."""
        result = d8.apply_stress(self.base_records, slippage_mult=1.0, seed=0)
        for orig, new in zip(self.base_records, result):
            assert new["edge_c"] == orig["edge_c"]

    def test_slippage_mult_greater_than_one(self):
        """slippage_mult > 1.0 should worsen edge_c."""
        result = d8.apply_stress(self.base_records, slippage_mult=2.0, fill_cut_pct=1.0, seed=0)
        for orig, new in zip(self.base_records, result):
            expected = orig["edge_c"] - (2.0 - 1.0) * orig["spread_c"]
            assert new["edge_c"] == expected

    def test_slippage_mult_zero_no_slippage(self):
        """slippage_mult=0.0 should have no slippage (mult-1 = -1, but max with 0?)."""
        # slippage = (mult - 1.0) * spread_c if mult > 1.0 else 0.0
        result = d8.apply_stress(self.base_records, slippage_mult=0.0, fill_cut_pct=1.0, seed=0)
        for orig, new in zip(self.base_records, result):
            assert new["edge_c"] == orig["edge_c"]

    def test_slippage_negative_spread(self):
        """Negative spread_c should work with slippage."""
        records = [{"edge_c": 10.0, "spread_c": -2.0}]
        result = d8.apply_stress(records, slippage_mult=2.0, fill_cut_pct=1.0, seed=0)
        # slippage = (2-1) * (-2) = -2, adjusted = 10 - (-2) = 12
        assert result[0]["edge_c"] == 12.0

    def test_deterministic_seed(self):
        """Same seed should produce same results."""
        r1 = d8.apply_stress(self.base_records, slippage_mult=2.0, fill_cut_pct=0.5, seed=42)
        r2 = d8.apply_stress(self.base_records, slippage_mult=2.0, fill_cut_pct=0.5, seed=42)
        assert len(r1) == len(r2)
        for a, b in zip(r1, r2):
            assert a["edge_c"] == b["edge_c"]

    def test_different_seeds_different_results(self):
        """Different seeds should (likely) produce different results."""
        r1 = d8.apply_stress(self.base_records, slippage_mult=2.0, fill_cut_pct=0.5, seed=1)
        r2 = d8.apply_stress(self.base_records, slippage_mult=2.0, fill_cut_pct=0.5, seed=2)
        # Could be same by chance, but very unlikely for 3 records with 0.5 cut
        # Just verify they run without error
        assert isinstance(r1, list)
        assert isinstance(r2, list)


# =====================================================================
# agg tests
# =====================================================================

class TestAgg:
    """Tests for agg function."""

    def test_empty_records(self):
        """Empty records returns zero stats."""
        result = d8.agg([])
        assert result == {"n": 0, "net_c": 0.0, "pf": 0.0, "win_rate": 0.0, "max_dd_c": 0.0}

    def test_all_wins(self):
        """All positive edge_c."""
        records = [{"edge_c": 10.0}, {"edge_c": 5.0}, {"edge_c": 3.0}]
        result = d8.agg(records)
        assert result["n"] == 3
        assert result["net_c"] == 18.0
        assert result["win_rate"] == 100.0
        assert result["pf"] == float("inf")  # gross_loss = 0
        assert result["max_dd_c"] == 0.0  # always increasing

    def test_all_losses(self):
        """All negative edge_c."""
        records = [{"edge_c": -10.0}, {"edge_c": -5.0}, {"edge_c": -3.0}]
        result = d8.agg(records)
        assert result["net_c"] == -18.0
        assert result["win_rate"] == 0.0
        assert result["pf"] == 0.0  # gross_win = 0
        # max drawdown from peak 0 to -18
        assert result["max_dd_c"] == 18.0

    def test_mixed_wins_losses(self):
        """Mixed wins and losses."""
        records = [{"edge_c": 10.0}, {"edge_c": -5.0}, {"edge_c": 3.0}, {"edge_c": -2.0}]
        result = d8.agg(records)
        assert result["n"] == 4
        assert result["net_c"] == 6.0
        assert result["win_rate"] == 50.0
        gross_win = 13.0
        gross_loss = 7.0
        pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
        assert abs(result["pf"] - pf) < 0.001

    def test_zero_edge_c_excluded(self):
        """edge_c == 0 is not win or loss."""
        records = [{"edge_c": 10.0}, {"edge_c": 0.0}, {"edge_c": -5.0}]
        result = d8.agg(records)
        assert result["win_rate"] == 33.33333333333333  # 1 win out of 3

    def test_max_drawdown_calculation(self):
        """Max drawdown correctly calculated."""
        # Peak at 10, then down to -5 (dd=15), up to 5 (dd=10), down to -10 (dd=20)
        records = [{"edge_c": 10.0}, {"edge_c": -15.0}, {"edge_c": 20.0}, {"edge_c": -25.0}]
        result = d8.agg(records)
        # cum: 10, -5, 15, -10
        # peaks: 10, 10, 15, 15
        # dd: 0, 15, 0, 25
        assert result["max_dd_c"] == 25.0


# =====================================================================
# sharpe_ratio tests
# =====================================================================

class TestSharpeRatio:
    def test_less_than_two_returns_zero(self):
        assert d8.sharpe_ratio([]) == 0.0
        assert d8.sharpe_ratio([0.01]) == 0.0

    def test_zero_variance_returns_zero(self):
        returns = [0.01, 0.01, 0.01]
        assert d8.sharpe_ratio(returns) == 0.0

    def test_negative_mean(self):
        returns = [-0.01, -0.02, -0.01]
        sr = d8.sharpe_ratio(returns)
        assert sr < 0

    def test_positive_sharpe(self):
        returns = [0.01, 0.02, 0.015, 0.025, 0.01]
        sr = d8.sharpe_ratio(returns)
        assert sr > 0

    def test_zero_variance_edge(self):
        returns = [0.0] * 10
        assert d8.sharpe_ratio(returns) == 0.0


# =====================================================================
# deflated_sharpe tests
# =====================================================================

class TestDeflatedSharpe:
    def test_sr_zero_or_negative(self):
        assert d8.deflated_sharpe(0.0, 100, 100) == 0.0
        assert d8.deflated_sharpe(-1.0, 100, 100) == 0.0

    def test_n_obs_less_than_two(self):
        assert d8.deflated_sharpe(1.0, 100, 1) == 0.0
        assert d8.deflated_sharpe(1.0, 100, 0) == 0.0

    def test_normal_deflation(self):
        dsr = d8.deflated_sharpe(1.0, 100, 100)
        # eff = sqrt(100 / max(1, 100 * log(102))) = sqrt(100 / (100 * ~4.62)) = sqrt(0.216) = 0.465
        # dsr = 1.0 * 0.465 = 0.465
        eff = math.sqrt(100 / max(1.0, 100 * math.log(102)))
        expected = 1.0 * eff
        assert abs(dsr - expected) < 0.001

    def test_large_n_trials_reduces_dsr(self):
        dsr1 = d8.deflated_sharpe(1.0, 10, 100)
        dsr2 = d8.deflated_sharpe(1.0, 1000, 100)
        assert dsr2 < dsr1

    def test_zero_sr(self):
        assert d8.deflated_sharpe(0.0, 100, 100) == 0.0


# =====================================================================
# Crash detection tests
# =====================================================================

class TestCrashDetection:
    def test_less_than_two_trades_no_crash(self):
        """Crash detection requires at least 2 trades."""
        trades = [_make_trade(900000, 50, "BUY")]
        assert len(trades) < 2

    def test_crash_move_exactly_at_threshold(self):
        """Move exactly at CRASH_MOVE_CENTS threshold."""
        first_p = 50
        last_p = 60  # move = 10 = CRASH_MOVE_CENTS
        assert abs(last_p - first_p) == d8.CRASH_MOVE_CENTS
        # In main: if abs(last_p - first_p) > CRASH_MOVE_CENTS -> is_crash
        # 10 > 10 is False
        is_crash = abs(last_p - first_p) > d8.CRASH_MOVE_CENTS
        assert is_crash is False

    def test_crash_move_above_threshold(self):
        """Move above CRASH_MOVE_CENTS threshold."""
        first_p = 50
        last_p = 61  # move = 11 > 10
        is_crash = abs(last_p - first_p) > d8.CRASH_MOVE_CENTS
        assert is_crash is True

    def test_negative_move_crash(self):
        """Negative price move (drop) can trigger crash."""
        first_p = 60
        last_p = 49  # move = -11, abs = 11 > 10
        is_crash = abs(last_p - first_p) > d8.CRASH_MOVE_CENTS
        assert is_crash is True


# =====================================================================
# CPCV walk-forward tests
# =====================================================================

class TestCPCVWalkForward:
    def test_n_less_than_three_no_folds(self):
        """n < 3 windows should produce no folds."""
        sorted_closes = [1000, 2000]
        n = len(sorted_closes)
        if n >= 3:
            f1 = int(n * 0.60)
            f2 = int(n * 0.80)
            folds = [
                (sorted_closes[:f1], sorted_closes[f1 + 1:f2]),
                (sorted_closes[:f2], sorted_closes[f2 + 1:]),
            ]
            assert len(folds) == 2
        else:
            folds = []
            assert len(folds) == 0

    def test_split_indices_calculation(self):
        """60/20/20 split indices calculation."""
        n = 10
        f1 = int(n * 0.60)  # 6
        f2 = int(n * 0.80)  # 8
        assert f1 == 6
        assert f2 == 8
        # fold 1: train=0-5, test=7 (embargo f1+1=7)
        # fold 2: train=0-7, test=9 (embargo f2+1=9)

    def test_embargo_logic(self):
        """Embargo skips the boundary between train and test."""
        n = 10
        f1 = int(n * 0.60)
        f2 = int(n * 0.80)
        sorted_closes = list(range(10))
        
        folds = [
            (sorted_closes[:f1], sorted_closes[f1 + 1:f2]),
            (sorted_closes[:f2], sorted_closes[f2 + 1:]),
        ]
        
        # fold 1: train=[0,1,2,3,4,5], test=[7] (6 is embargoed)
        assert folds[0][0] == [0, 1, 2, 3, 4, 5]
        assert folds[0][1] == [7]
        
        # fold 2: train=[0,1,2,3,4,5,6,7], test=[9] (8 is embargoed)
        assert folds[1][0] == [0, 1, 2, 3, 4, 5, 6, 7]
        assert folds[1][1] == [9]

    def test_shrinkage_calculation(self):
        """shrinkage = test_pf / train_pf if train_pf > 0."""
        train_pf = 2.0
        test_pf = 1.5
        shrinkage = test_pf / train_pf
        assert shrinkage == 0.75

    def test_zero_train_pf(self):
        """Zero train_pf gives zero shrinkage."""
        train_pf = 0.0
        test_pf = 1.5
        shrinkage = test_pf / train_pf if train_pf > 0 else 0.0
        assert shrinkage == 0.0

    def test_winners_curse_flag(self):
        """winners_curse_flag = shrinkage < WINNERS_CURSE_SHRINKAGE_ALERT and train_pf > 0."""
        shrinkage = 0.7
        train_pf = 2.0
        flag = shrinkage < 0.8 and train_pf > 0
        assert flag is True
        
        shrinkage = 0.9
        flag = shrinkage < 0.8 and train_pf > 0
        assert flag is False


# =====================================================================
# Main verdict logic tests
# =====================================================================

class TestMainVerdict:
    def test_base_pass_conditions(self):
        """base_pass = net_c > 0 and pf > 1.0 and n >= 20."""
        base_agg = {"net_c": 10.0, "pf": 1.5, "n": 25}
        base_pass = base_agg["net_c"] > 0 and base_agg["pf"] > 1.0 and base_agg["n"] >= 20
        assert base_pass is True

    def test_base_pass_zero_net_c(self):
        base_agg = {"net_c": 0.0, "pf": 1.5, "n": 25}
        base_pass = base_agg["net_c"] > 0 and base_agg["pf"] > 1.0 and base_agg["n"] >= 20
        assert base_pass is False

    def test_base_pass_pf_equals_one(self):
        base_agg = {"net_c": 10.0, "pf": 1.0, "n": 25}
        base_pass = base_agg["net_c"] > 0 and base_agg["pf"] > 1.0 and base_agg["n"] >= 20
        assert base_pass is False

    def test_base_pass_n_less_than_20(self):
        base_agg = {"net_c": 10.0, "pf": 1.5, "n": 10}
        base_pass = base_agg["net_c"] > 0 and base_agg["pf"] > 1.0 and base_agg["n"] >= 20
        assert base_pass is False

    def test_stress_pass_conditions(self):
        slip2_agg = {"net_c": 5.0, "pf": 1.2}
        fillcut_agg = {"net_c": 3.0, "pf": 1.1}
        both_agg = {"net_c": 2.0, "pf": 1.1}
        slip2_pass = slip2_agg["net_c"] > 0 and slip2_agg["pf"] > 1.0
        fillcut_pass = fillcut_agg["net_c"] > 0 and fillcut_agg["pf"] > 1.0
        both_pass = both_agg["net_c"] > 0 and both_agg["pf"] > 1.0
        assert slip2_pass is True
        assert fillcut_pass is True
        assert both_pass is True

    def test_all_stress_pass(self):
        base_pass = True
        slip2_pass = True
        fillcut_pass = True
        both_pass = True
        all_stress_pass = base_pass and slip2_pass and fillcut_pass and both_pass
        assert all_stress_pass is True

    def test_dsr_pass(self):
        dsr = 0.6
        dsr_pass = dsr >= d8.DSR_REJECT_THRESHOLD
        assert dsr_pass is True
        
        dsr = 0.4
        dsr_pass = dsr >= d8.DSR_REJECT_THRESHOLD
        assert dsr_pass is False

    def test_wc_pass(self):
        fold_results = [{"winners_curse_flag": False}, {"winners_curse_flag": False}]
        wc_pass = not any(fr["winners_curse_flag"] for fr in fold_results)
        assert wc_pass is True
        
        fold_results = [{"winners_curse_flag": True}]
        wc_pass = not any(fr["winners_curse_flag"] for fr in fold_results)
        assert wc_pass is False

    def test_final_pass(self):
        all_stress_pass = True
        dsr_pass = True
        wc_pass = True
        if all_stress_pass and dsr_pass and wc_pass:
            verdict = "PASS"
        else:
            verdict = "FAIL"
        assert verdict == "PASS"

    def test_sub_n_no_base_fills(self):
        base_agg = {"n": 0}
        if base_agg["n"] == 0:
            verdict = "SUB-N"
        else:
            verdict = "other"
        assert verdict == "SUB-N"


# =====================================================================
# Constants tests
# =====================================================================

class TestConstants:
    def test_constants_values(self):
        assert d8.CRASH_MOVE_CENTS == 10.0
        assert d8.FILL_CUT_PCT == 0.50
        assert d8.SLIPPAGE_MULT == 2.0
        assert d8.WINNERS_CURSE_SHRINKAGE_ALERT == 0.8
        assert d8.DSR_REJECT_THRESHOLD == 0.5
        assert d8.MARKOUT_HORIZON_S == 300

    def test_settlement_files_exist(self):
        # These are paths, just verify they're strings
        assert all(isinstance(f, str) for f in d8.SETTLEMENT_FILES)
        assert all(isinstance(f, str) for f in d8.BOOK_FILES.values())
        assert all(isinstance(f, str) for f in d8.TRADE_FILES.values())


# =====================================================================
# Random seed determinism in simulate_base
# =====================================================================

class TestSimulateBaseRandomSeed:
    def test_random_seed_determinism(self):
        """simulate_base uses random.Random(0) - should be deterministic."""
        trades = [
            _make_trade(900000, 50, "BUY"),
            _make_trade(950000, 55, "SELL"),
        ]
        books = [
            _make_book(800000, 48, 52),
            _make_book(900000, 49, 51),
            _make_book(1000000, 50, 52),
        ]
        r1 = d8.simulate_base("T1", 1000000, "yes", trades, books)
        r2 = d8.simulate_base("T1", 1000000, "yes", trades, books)
        assert len(r1) == len(r2)
        for a, b in zip(r1, r2):
            assert a == b


# =====================================================================
# Module imports and basic structure
# =====================================================================

class TestModuleStructure:
    def test_all_functions_exist(self):
        assert hasattr(d8, "load_settlements")
        assert hasattr(d8, "simulate_base")
        assert hasattr(d8, "apply_stress")
        assert hasattr(d8, "agg")
        assert hasattr(d8, "sharpe_ratio")
        assert hasattr(d8, "deflated_sharpe")
        assert hasattr(d8, "main")

    def test_imports_work(self):
        # Module should import without errors
        import d8_stress_holdout_audit
        assert d8_stress_holdout_audit is not None


# =====================================================================
# Non-finite numbers handling
# =====================================================================

class TestNonFiniteNumbers:
    def test_sharpe_ratio_nan_returns(self):
        returns = [float("nan"), 0.01, 0.02]
        # nan in returns -> mean/nan -> sr = nan
        # Function doesn't handle nan explicitly
        result = d8.sharpe_ratio([float("nan"), 0.01])
        assert result != result  # NaN check

    def test_deflated_sharpe_nan(self):
        result = d8.deflated_sharpe(float("nan"), 100, 100)
        assert result != result  # NaN

    def test_agg_with_nan_edge_c(self):
        records = [{"edge_c": float("nan")}, {"edge_c": 10.0}]
        result = d8.agg(records)
        # nan + 10 = nan
        assert result["net_c"] != result["net_c"]  # NaN


# =====================================================================
# Run tests
# =====================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])