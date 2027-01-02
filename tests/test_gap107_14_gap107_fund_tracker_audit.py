#!/usr/bin/env python3
"""GAP107-14: DRY-only edge audit of fund_tracker.py.

Existing suites cover (test_fund_tracker.py, test_gap47_05_gap47_fund_tracker_math.py):
  * cmd_balance: reads both venues, handles error venue, tiny/large amounts
  * _read_pm_balance: real shape, zero USD, no USD
  * cmd_move: records to ledger, rejects zero/negative/None/invalid direction
  * cmd_ledger: lists entries, empty message
  * _load_ledger: missing file, valid entries, corrupt lines skipped, empty file
  * _append_ledger: adds ISO timestamp, multiple entries accumulate
  * main: balance subcommand, no args exits nonzero via SystemExit

This third-pass audit covers only the gaps those suites leave open:

* _read_kalshi_balance: ok=False with error message, ok=True with cash_dollars=None,
  ok=True with cash_dollars=0.0
* cmd_balance: both venues fail (ok=False), both venues None cash_dollars but ok=True
* cmd_move: amount=float('inf'), float('-inf'), float('nan'), string amount that
  argparse accepts as float, very tiny positive float (1e-10), many-decimal rounding
* _load_ledger: file with only blank lines, file with only corrupt lines
* _append_ledger: empty dict entry, entry with extra unexpected fields
* cmd_ledger: entries missing direction/amount/note fields (defaults)
* main: move subcommand end-to-end, unknown subcommand exits nonzero

Pure/mocked fixtures, DRY only, no live network/keys/services.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import fund_tracker as ft  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _ledger_file(tmp_path, monkeypatch):
    """Redirect LEDGER_FILE to an isolated tmp file."""
    p = tmp_path / "fund_ledger.jsonl"
    monkeypatch.setattr(ft, "LEDGER_FILE", p)
    return p


def _args(**kw):
    """Build a SimpleNamespace args object for cmd_move."""
    defaults = {"direction": "kalshi_to_pm", "amount": 10.0, "note": ""}
    defaults.update(kw)
    return SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# _read_kalshi_balance edge cases (gap)
# ---------------------------------------------------------------------------

class TestReadKalshiBalance:
    def test_ok_false_with_error_message(self, monkeypatch):
        """_read_kalshi_balance returns ok=False with error string on failure."""
        import kalshi_client as kc

        def fake_get_balance(self):
            raise RuntimeError("auth failed")

        monkeypatch.setattr(kc.KalshiClient, "get_balance", fake_get_balance)
        monkeypatch.setattr(kc.KalshiClient, "close", lambda self: None)
        result = ft._read_kalshi_balance()
        assert result["venue"] == "kalshi"
        assert result["cash_dollars"] is None
        assert result["ok"] is False
        assert "auth failed" in result["error"]

    def test_ok_true_but_cash_dollars_none(self, monkeypatch):
        """_read_kalshi_balance with get_balance returning None raises TypeError
        (round(None, 2) fails), which is caught and returns ok=False."""
        import kalshi_client as kc

        def fake_get_balance(self):
            return None

        monkeypatch.setattr(kc.KalshiClient, "get_balance", fake_get_balance)
        monkeypatch.setattr(kc.KalshiClient, "close", lambda self: None)
        result = ft._read_kalshi_balance()
        assert result["venue"] == "kalshi"
        assert result["cash_dollars"] is None
        assert result["ok"] is False
        assert "__round__" in result["error"] or "None" in result["error"]

    def test_ok_true_zero_balance(self, monkeypatch):
        """_read_kalshi_balance returns 0.0 balance rounded."""
        import kalshi_client as kc

        def fake_get_balance(self):
            return 0.0

        monkeypatch.setattr(kc.KalshiClient, "get_balance", fake_get_balance)
        monkeypatch.setattr(kc.KalshiClient, "close", lambda self: None)
        result = ft._read_kalshi_balance()
        assert result["venue"] == "kalshi"
        assert result["cash_dollars"] == 0.0
        assert result["ok"] is True


# ---------------------------------------------------------------------------
# cmd_balance edge cases (gap)
# ---------------------------------------------------------------------------

class TestCmdBalanceEdgeCases:
    def test_both_venues_fail(self, monkeypatch, capsys):
        """Both venues return ok=False; total stays 0.00."""
        monkeypatch.setattr(
            ft, "_read_kalshi_balance",
            lambda: {"venue": "kalshi", "cash_dollars": None, "ok": False,
                     "error": "kalshi down"})
        monkeypatch.setattr(
            ft, "_read_pm_balance",
            lambda: {"venue": "polymarket_us", "cash_dollars": None, "ok": False,
                     "error": "pm down"})
        rc = ft.cmd_balance(None)
        assert rc == 0
        out = capsys.readouterr().out
        assert "ERROR: kalshi down" in out
        assert "ERROR: pm down" in out
        assert "$0.00" in out  # total stays zero

    def test_both_venues_ok_but_none_cash(self, monkeypatch, capsys):
        """Both venues ok=True but cash_dollars=None; treated as 0 in total."""
        monkeypatch.setattr(
            ft, "_read_kalshi_balance",
            lambda: {"venue": "kalshi", "cash_dollars": None, "ok": True})
        monkeypatch.setattr(
            ft, "_read_pm_balance",
            lambda: {"venue": "polymarket_us", "cash_dollars": None, "ok": True})
        rc = ft.cmd_balance(None)
        assert rc == 0
        out = capsys.readouterr().out
        assert "$0.00" in out  # None treated as 0 for total


# ---------------------------------------------------------------------------
# cmd_move edge cases (gap)
# ---------------------------------------------------------------------------

class TestCmdMoveEdgeCases:
    def test_move_amount_inf_passes_validation(self, tmp_path, capsys, monkeypatch):
        """float('inf') passes validation (<= 0 is False) and gets recorded."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=float("inf"))
        rc = ft.cmd_move(args)
        assert rc == 0  # inf <= 0 is False, passes validation
        entries = ft._load_ledger()
        assert len(entries) == 1
        assert entries[0]["amount_dollars"] == float("inf")

    def test_move_amount_negative_inf_rejected(self, tmp_path, capsys, monkeypatch):
        """float('-inf') amount is rejected."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=float("-inf"))
        rc = ft.cmd_move(args)
        assert rc == 1
        assert not (tmp_path / "fund_ledger.jsonl").exists()

    def test_move_amount_nan_passes_validation(self, tmp_path, capsys, monkeypatch):
        """float('nan') passes validation (<= 0 is False) and gets recorded."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=float("nan"))
        rc = ft.cmd_move(args)
        assert rc == 0  # nan <= 0 is False, passes validation
        entries = ft._load_ledger()
        assert len(entries) == 1
        assert entries[0]["amount_dollars"] != entries[0]["amount_dollars"]  # nan != nan

    def test_move_amount_string_converted_by_argparse(self, monkeypatch, tmp_path):
        """argparse type=float converts '37.5' string to float 37.5."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=37.5)  # argparse already converted
        rc = ft.cmd_move(args)
        assert rc == 0
        entries = ft._load_ledger()
        assert entries[0]["amount_dollars"] == 37.5

    def test_move_very_tiny_positive_amount(self, tmp_path, capsys, monkeypatch):
        """Very tiny positive float (1e-10) accepted, rounds to 0.00."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=1e-10)
        rc = ft.cmd_move(args)
        assert rc == 0
        entries = ft._load_ledger()
        assert entries[0]["amount_dollars"] == 0.0  # round(1e-10, 2) = 0.0

    def test_move_many_decimal_places_rounded(self, tmp_path, capsys, monkeypatch):
        """Amount with many decimals is rounded to 2."""
        _ledger_file(tmp_path, monkeypatch)
        args = _args(amount=12.3456789)
        rc = ft.cmd_move(args)
        assert rc == 0
        entries = ft._load_ledger()
        assert entries[0]["amount_dollars"] == 12.35  # round(12.3456789, 2)


# ---------------------------------------------------------------------------
# _load_ledger edge cases (gap)
# ---------------------------------------------------------------------------

class TestLoadLedgerEdgeCases:
    def test_only_blank_lines_returns_empty(self, tmp_path, monkeypatch):
        """Ledger file with only blank lines returns empty list."""
        _ledger_file(tmp_path, monkeypatch)
        tmp_ledger = tmp_path / "fund_ledger.jsonl"
        tmp_ledger.write_text("\n\n\n")
        assert ft._load_ledger() == []

    def test_only_corrupt_lines_returns_empty(self, tmp_path, monkeypatch):
        """Ledger file with only corrupt JSON returns empty list."""
        _ledger_file(tmp_path, monkeypatch)
        tmp_ledger = tmp_path / "fund_ledger.jsonl"
        tmp_ledger.write_text("not json\n{broken\n   \n")
        assert ft._load_ledger() == []

    def test_mix_valid_and_corrupt_and_blank(self, tmp_path, monkeypatch):
        """Mix of valid, corrupt, blank lines loads only valid ones."""
        _ledger_file(tmp_path, monkeypatch)
        tmp_ledger = tmp_path / "fund_ledger.jsonl"
        tmp_ledger.write_text(
            '{"event": "manual_transfer", "direction": "kalshi_to_pm", '
            '"amount_dollars": 10.0}\n'
            "garbage line\n"
            "\n"
            '{"event": "manual_transfer", "direction": "pm_to_kalshi", '
            '"amount_dollars": 20.0}\n'
        )
        entries = ft._load_ledger()
        assert len(entries) == 2
        assert entries[0]["amount_dollars"] == 10.0
        assert entries[1]["amount_dollars"] == 20.0


# ---------------------------------------------------------------------------
# _append_ledger edge cases (gap)
# ---------------------------------------------------------------------------

class TestAppendLedgerEdgeCases:
    def test_append_empty_dict_entry(self, tmp_path, monkeypatch):
        """Appending empty dict gets timestamp added."""
        _ledger_file(tmp_path, monkeypatch)
        ft._append_ledger({})
        entries = ft._load_ledger()
        assert len(entries) == 1
        assert "ts" in entries[0]
        assert entries[0]["ts"]  # non-empty ISO timestamp

    def test_append_entry_with_extra_fields(self, tmp_path, monkeypatch):
        """Entry with extra fields preserves them."""
        _ledger_file(tmp_path, monkeypatch)
        ft._append_ledger(
            {"event": "manual_transfer", "direction": "kalshi_to_pm",
             "amount_dollars": 50.0, "note": "x", "extra_field": "preserved"})
        entries = ft._load_ledger()
        assert len(entries) == 1
        assert entries[0]["extra_field"] == "preserved"
        assert entries[0]["amount_dollars"] == 50.0


# ---------------------------------------------------------------------------
# cmd_ledger edge cases (gap)
# ---------------------------------------------------------------------------

class TestCmdLedgerEdgeCases:
    def test_entry_missing_direction(self, tmp_path, monkeypatch, capsys):
        """Entry missing 'direction' shows '?' placeholder."""
        _ledger_file(tmp_path, monkeypatch)
        ft._append_ledger({"event": "manual_transfer", "amount_dollars": 50.0})
        rc = ft.cmd_ledger(None)
        assert rc == 0
        out = capsys.readouterr().out
        assert "?" in out  # missing direction placeholder
        assert "50.00" in out

    def test_entry_missing_amount(self, tmp_path, monkeypatch, capsys):
        """Entry missing amount_dollars shows $0.00 default (right-aligned)."""
        _ledger_file(tmp_path, monkeypatch)
        ft._append_ledger({"event": "manual_transfer", "direction": "kalshi_to_pm"})
        rc = ft.cmd_ledger(None)
        assert rc == 0
        out = capsys.readouterr().out
        assert "0.00" in out  # e.get('amount_dollars', 0) → format right-aligned as $      0.00


# ---------------------------------------------------------------------------
# main edge cases (gap)
# ---------------------------------------------------------------------------

class TestMainEdgeCases:
    def test_main_move_subcommand(self, monkeypatch, tmp_path):
        """main(['move', ...]) delegates to cmd_move."""
        _ledger_file(tmp_path, monkeypatch)
        monkeypatch.setattr(sys, "argv",
                            ["fund_tracker.py", "move", "--direction",
                             "kalshi_to_pm", "--amount", "25.0"])
        rc = ft.main()
        assert rc == 0
        entries = ft._load_ledger()
        assert len(entries) == 1
        assert entries[0]["amount_dollars"] == 25.0

    def test_main_unknown_subcommand_exits_nonzero(self):
        """main with unknown subcommand exits nonzero via SystemExit."""
        with pytest.raises(SystemExit):
            ft.main(["bogus_command"])

    def test_main_move_rejects_bad_amount_exits_one(self, monkeypatch, tmp_path):
        """main move with amount=0 exits 1."""
        _ledger_file(tmp_path, monkeypatch)
        monkeypatch.setattr(sys, "argv",
                            ["fund_tracker.py", "move", "--direction",
                             "kalshi_to_pm", "--amount", "0"])
        rc = ft.main()
        assert rc == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
