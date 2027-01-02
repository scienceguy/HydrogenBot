#!/usr/bin/env python3
"""GAP113-32: DRY-only deep edge audit of fund_tracker.py (sixth pass).

Prior coverage (test_fund_tracker.py, test_gap47_05_gap47_fund_tracker_math.py,
test_gap107_14_gap107_fund_tracker_audit.py) pins: balance reads both venues,
error venues, both fail, both ok-but-None, zero USD/no USD, move records and
rejects 0/negative/None/invalid direction, inf/nan/tiny/many-decimal amounts
via cmd_move, corrupt/blank ledger lines, append timestamp/multiple/extra
fields, ledger listing/empty/missing fields, and main dispatch/unknown
subcommand/amount 0. This pass does NOT restate those. It pins only NEW edges:

  A1 _read_kalshi_balance: the KalshiClient constructor is outside the try,
     so a constructor failure propagates instead of returning ok=False; a
     close() failure in the finally also propagates and masks a successful
     read. The same close() gap exists in _read_pm_balance.
  A2 _read_kalshi_balance: a non-numeric balance (the numeric string "12.5")
     fails round(...,2) inside the catch and returns ok=False with the
     TypeError text; _read_pm_balance with usd_cash_balance None does the
     same, and a raising get_account_balances returns ok=False.
  B1 cmd_balance: a nan/inf balance with ok=True is not rejected; it prints
     $nan/$inf and poisons TOTAL to nan/inf. A negative balance is accepted,
     prints "$-5.00" and nets in TOTAL.
  B2 cmd_move: -0.0 is rejected (<= 0) and writes nothing.
  B3 CLI: --amount 1e309/nan are accepted by argparse and written as
     non-standard JSON Infinity/NaN (json.dumps default allow_nan) with rc 0;
     a non-numeric or missing --amount/--direction exits 2 via argparse
     (not the command's rc=1); a scientific-notation negative like -1e3 exits
     2 as an option-like token instead of being validated.
  C1 _load_ledger: valid JSON non-object lines (null/[1,2]/"x"/42) are
     appended unvalidated, so cmd_ledger raises AttributeError on null; a
     UTF-8 BOM on the first line silently skips that entry; invalid UTF-8
     raises UnicodeDecodeError; a directory path raises IsADirectoryError.
  C2 _append_ledger: if the ledger lacks a trailing newline, the new entry is
     concatenated to the last line, the combined line fails to parse, and
     _load_ledger returns [] - both entries are lost (data-integrity bug).
  C3 cmd_ledger: a string/list amount raises ValueError/TypeError (bad
     format), None raises TypeError; it crashes after printing the header.
  C4 _append_ledger overwrites a caller-supplied ts with the server ts.
  C5 _load_ledger accepts Python-extended JSON tokens Infinity/NaN
     (json.loads default), which strict JSON rejects; cmd_ledger prints them.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""

from __future__ import annotations

import json
import math
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fund_tracker as ft  # noqa: E402


def _ledger_file(tmp_path, monkeypatch):
    p = tmp_path / "fund_ledger.jsonl"
    monkeypatch.setattr(ft, "LEDGER_FILE", p)
    return p


def _fake_kalshi_module(get_balance, close):
    m = types.ModuleType("kalshi_client")

    class Client:
        def __init__(self):
            pass

        def get_balance(self):
            return get_balance()

        def close(self):
            close()

    m.KalshiClient = Client
    return m


def _fake_kalshi_ctor_failing(message):
    m = types.ModuleType("kalshi_client")

    class Client:
        def __init__(self):
            raise RuntimeError(message)

        def get_balance(self):
            return 0.0

        def close(self):
            pass

    m.KalshiClient = Client
    return m


def _fake_pm_module(get_balances, usd_cash, close):
    m = types.ModuleType("polymarket_us_client")
    m.get_account_balances = get_balances
    m.usd_cash_balance = usd_cash
    m.close = close
    return m


# --- A1: constructor/close failures are not caught ---------------------------


def test_read_kalshi_balance_constructor_failure_propagates(monkeypatch):
    """A1: KalshiClient() is constructed outside the try, so a constructor
    error raises instead of returning ok=False."""
    monkeypatch.setitem(
        sys.modules, "kalshi_client",
        _fake_kalshi_ctor_failing("construct failed"),
    )
    with pytest.raises(RuntimeError, match="construct failed"):
        ft._read_kalshi_balance()


def test_read_kalshi_balance_close_failure_propagates_after_success(monkeypatch):
    """A1: the finally calls close(); a close error propagates and masks the
    successful read, so the function never returns ok=True."""

    def close():
        raise RuntimeError("close failed")

    monkeypatch.setitem(
        sys.modules, "kalshi_client",
        _fake_kalshi_module(lambda: 5.0, close),
    )
    with pytest.raises(RuntimeError, match="close failed"):
        ft._read_kalshi_balance()


def test_read_pm_balance_close_failure_propagates_after_success(monkeypatch):
    """A1: the same finally/close gap exists in _read_pm_balance; a close
    error propagates after the balance was read."""

    def close():
        raise RuntimeError("pm close failed")

    monkeypatch.setitem(
        sys.modules, "polymarket_us_client",
        _fake_pm_module(lambda: {"balances": []}, lambda d: 10.0, close),
    )
    with pytest.raises(RuntimeError, match="pm close failed"):
        ft._read_pm_balance()


# --- A2: non-numeric/None balances and reader failures ----------------------


def test_read_kalshi_balance_numeric_string_balance_returns_ok_false(monkeypatch):
    """A2: the numeric string "12.5" is not accepted by round(...,2); the
    catch returns ok=False with the TypeError text (no numeric parsing)."""
    monkeypatch.setitem(
        sys.modules, "kalshi_client",
        _fake_kalshi_module(lambda: "12.5", lambda: None),
    )
    r = ft._read_kalshi_balance()
    assert r["ok"] is False
    assert r["cash_dollars"] is None
    assert "__round__" in r["error"] or "str" in r["error"]


def test_read_pm_balance_none_usd_returns_ok_false(monkeypatch):
    """A2: usd_cash_balance returning None fails round(None, 2) inside the
    catch and returns ok=False."""
    monkeypatch.setitem(
        sys.modules, "polymarket_us_client",
        _fake_pm_module(lambda: {"balances": []}, lambda d: None, lambda: None),
    )
    r = ft._read_pm_balance()
    assert r["ok"] is False
    assert r["cash_dollars"] is None
    assert "__round__" in r["error"] or "NoneType" in r["error"]


def test_read_pm_balance_get_balances_failure_returns_ok_false(monkeypatch):
    """A2: a raising get_account_balances is caught by _read_pm_balance and
    surfaced as ok=False (the counterpart of the kalshi reader failure)."""

    def boom():
        raise RuntimeError("pm down")

    monkeypatch.setitem(
        sys.modules, "polymarket_us_client",
        _fake_pm_module(boom, lambda d: 0.0, lambda: None),
    )
    r = ft._read_pm_balance()
    assert r["ok"] is False
    assert r["cash_dollars"] is None
    assert "pm down" in r["error"]


# --- B1/B2: balance aggregation and move validation ------------------------


@pytest.mark.parametrize("bad,expected", [
    (float("inf"), "inf"),
    (float("nan"), "nan"),
])
def test_balance_nan_or_inf_balance_poisons_total(
        monkeypatch, capsys, bad, expected):
    """B1: a nan/inf balance with ok=True is not rejected; it prints
    $nan/$inf and poisons TOTAL to nan/inf."""
    monkeypatch.setattr(
        ft, "_read_kalshi_balance",
        lambda: {"venue": "kalshi", "cash_dollars": bad, "ok": True},
    )
    monkeypatch.setattr(
        ft, "_read_pm_balance",
        lambda: {"venue": "polymarket_us", "cash_dollars": 0.0, "ok": True},
    )
    assert ft.cmd_balance(None) == 0
    out = capsys.readouterr().out
    total_lines = [line for line in out.splitlines() if "TOTAL" in line]
    assert f"${expected}" in total_lines[0]


def test_balance_negative_balance_is_accepted_and_nets(monkeypatch, capsys):
    """B1: a negative balance is not rejected, prints "$-5.00", and nets in
    the TOTAL ($20.00 pm + -$5.00 kalshi = $15.00)."""
    monkeypatch.setattr(
        ft, "_read_kalshi_balance",
        lambda: {"venue": "kalshi", "cash_dollars": -5.0, "ok": True},
    )
    monkeypatch.setattr(
        ft, "_read_pm_balance",
        lambda: {"venue": "polymarket_us", "cash_dollars": 20.0, "ok": True},
    )
    assert ft.cmd_balance(None) == 0
    out = capsys.readouterr().out
    assert "$-5.00" in out
    assert "$15.00" in out


def test_move_negative_zero_rejected(tmp_path, monkeypatch, capsys):
    """B2: -0.0 <= 0 is True, so it is rejected and writes no ledger line."""
    p = _ledger_file(tmp_path, monkeypatch)
    rc = ft.cmd_move(
        SimpleNamespace(
            direction="kalshi_to_pm", amount=-0.0, note="",
        )
    )
    assert rc == 1
    assert not p.exists()
    assert "positive number" in capsys.readouterr().err


# --- B3: CLI parsing and non-standard JSON writes ---------------------------


@pytest.mark.parametrize("amount,token", [
    ("1e309", "Infinity"),
    ("nan", "NaN"),
])
def test_cli_nonfinite_amount_writes_nonstandard_json(
        tmp_path, monkeypatch, amount, token):
    """B3: argparse accepts 1e309/nan, and json.dumps' default allow_nan
    writes Infinity/NaN (non-standard JSON) with rc 0."""
    p = _ledger_file(tmp_path, monkeypatch)
    assert ft.main([
        "move", "--direction", "kalshi_to_pm", "--amount", amount,
    ]) == 0
    raw = p.read_text()
    assert token in raw
    entries = ft._load_ledger()
    assert len(entries) == 1
    if amount == "1e309":
        assert entries[0]["amount_dollars"] == float("inf")
    else:
        assert entries[0]["amount_dollars"] != entries[0]["amount_dollars"]


@pytest.mark.parametrize("argv", [
    ["move", "--direction", "kalshi_to_pm", "--amount", "abc"],
    ["move", "--amount", "5"],
    ["move", "--direction", "kalshi_to_pm"],
])
def test_cli_parse_errors_exit_2_without_ledger(tmp_path, monkeypatch, argv):
    """B3: a non-numeric or missing --amount/--direction exits 2 via argparse
    (not the command's rc=1) and writes no ledger line."""
    p = _ledger_file(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ei:
        ft.main(argv)
    assert ei.value.code == 2
    assert not p.exists()


def test_cli_scientific_negative_amount_is_treated_as_option(tmp_path, monkeypatch):
    """B3: -0.5 is accepted by argparse and rejected by validation (rc 1),
    while -1e3 looks option-like and exits 2 before validation - an argparse
    parsing gap for scientific-notation negatives."""
    p = _ledger_file(tmp_path, monkeypatch)
    assert ft.main([
        "move", "--direction", "kalshi_to_pm", "--amount", "-0.5",
    ]) == 1
    with pytest.raises(SystemExit) as ei:
        ft.main([
            "move", "--direction", "kalshi_to_pm", "--amount", "-1e3",
        ])
    assert ei.value.code == 2
    assert not p.exists()


# --- C1: ledger load schema/encoding/path edges -----------------------------


def test_load_ledger_accepts_non_object_json_then_cmd_ledger_raises(
        tmp_path, monkeypatch):
    """C1: valid JSON non-object lines (null/[1,2]/"x"/42) are appended
    unvalidated; cmd_ledger raises AttributeError on the first null."""
    p = _ledger_file(tmp_path, monkeypatch)
    p.write_text('null\n[1,2]\n"x"\n42\n')
    assert ft._load_ledger() == [None, [1, 2], "x", 42]
    with pytest.raises(AttributeError):
        ft.cmd_ledger(None)


def test_load_ledger_bom_first_line_is_silently_skipped(tmp_path, monkeypatch):
    """C1: a UTF-8 BOM on the first line makes json.loads fail, so that
    entry is silently dropped while the rest still load."""
    p = _ledger_file(tmp_path, monkeypatch)
    p.write_text(
        "\ufeff" + json.dumps({"direction": "kalshi_to_pm",
                               "amount_dollars": 1.0}) + "\n"
        + json.dumps({"direction": "pm_to_kalshi",
                      "amount_dollars": 2.0}) + "\n",
    )
    entries = ft._load_ledger()
    assert len(entries) == 1
    assert entries[0]["amount_dollars"] == 2.0  # first entry silently lost


def test_load_ledger_invalid_utf8_raises(tmp_path, monkeypatch):
    """C1: invalid UTF-8 raises UnicodeDecodeError; the read is not guarded
    and the ledger command crashes instead of skipping the line."""
    p = _ledger_file(tmp_path, monkeypatch)
    p.write_bytes(b"\xff\xfe\n")
    with pytest.raises(UnicodeDecodeError):
        ft._load_ledger()


def test_ledger_directory_raises_isadirectoryerror(tmp_path, monkeypatch):
    """C1: a directory at LEDGER_FILE raises IsADirectoryError (a missing
    file is gracefully empty; a directory is not)."""
    d = tmp_path / "ledger_dir"
    d.mkdir()
    monkeypatch.setattr(ft, "LEDGER_FILE", d)
    with pytest.raises(IsADirectoryError):
        ft.cmd_ledger(None)


# --- C2: append without a trailing newline is a data-integrity bug ----------


def test_append_ledger_without_trailing_newline_loses_both_entries(
        tmp_path, monkeypatch):
    """C2: appending to a file with no trailing newline concatenates the new
    JSON onto the last line; the combined line fails to parse and
    _load_ledger returns [], losing both entries."""
    p = _ledger_file(tmp_path, monkeypatch)
    first = {"direction": "kalshi_to_pm", "amount_dollars": 1.0}
    p.write_text(json.dumps(first))
    ft._append_ledger({"direction": "pm_to_kalshi", "amount_dollars": 2.0})
    raw = p.read_text()
    assert raw.startswith(json.dumps(first))
    assert raw.count("\n") == 1  # both objects on one line
    assert ft._load_ledger() == []  # both entries lost


# --- C3/C4/C5: ledger printing, ts overwrite, lenient JSON tokens ----------


@pytest.mark.parametrize("amount,exc", [
    ("10.00", ValueError),
    (None, TypeError),
    (["x"], TypeError),
])
def test_cmd_ledger_non_numeric_amount_raises(
        tmp_path, monkeypatch, amount, exc):
    """C3: a string/list amount raises ValueError/TypeError from the format
    spec and None raises TypeError; cmd_ledger crashes after the header."""
    p = _ledger_file(tmp_path, monkeypatch)
    p.write_text(json.dumps({
        "direction": "kalshi_to_pm", "amount_dollars": amount,
    }))
    with pytest.raises(exc):
        ft.cmd_ledger(None)


def test_append_ledger_overwrites_caller_ts(tmp_path, monkeypatch):
    """C4: a caller-supplied ts is overwritten by the server-side ts, so the
    ledger timestamp is always append time."""
    p = _ledger_file(tmp_path, monkeypatch)
    ft._append_ledger({
        "ts": "2000-01-01T00:00:00+00:00",
        "direction": "kalshi_to_pm",
        "amount_dollars": 3.0,
    })
    e = ft._load_ledger()[0]
    assert e["ts"] != "2000-01-01T00:00:00+00:00"
    assert e["amount_dollars"] == 3.0


def test_load_ledger_accepts_extended_json_infinity_nan_tokens(
        tmp_path, monkeypatch, capsys):
    """C5: json.loads' default accepts Infinity/NaN tokens that strict JSON
    rejects; cmd_ledger prints them without crashing."""
    p = _ledger_file(tmp_path, monkeypatch)
    p.write_text(
        '{"direction":"kalshi_to_pm","amount_dollars":Infinity}\n'
        '{"direction":"pm_to_kalshi","amount_dollars":NaN}\n',
    )
    entries = ft._load_ledger()
    assert entries[0]["amount_dollars"] == float("inf")
    assert math.isnan(entries[1]["amount_dollars"])
    assert ft.cmd_ledger(None) == 0
    out = capsys.readouterr().out
    assert "inf" in out and "nan" in out