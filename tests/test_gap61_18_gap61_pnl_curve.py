"""Unit tests for scripts/pnl_curve.py (DRY, throwaway tmp SQLite, no services/keys).

The script is a top-level CLI with no functions and no __main__ guard, so each
test executes it via runpy.run_path with patched sys.argv and a throwaway
pnl_ledger SQLite DB in tmp_path; stdout is captured by capsys. The script only
SELECTs from pnl_ledger - it never writes - so the fixtures are read-only in
effect. No network/keys/services.

Pinned behaviors:
  * header (settled_at/market/pnl$/cum$), then rows sampled as: first 8, last
    12, and every 10th (i+1) % 10 == 0; each row prints pnl with %.4f and the
    running cumulative with %.3f.
  * summary line: trades=N  wins=W (P%)  final_cum=$X.XXXX  mean=$Y.YYYY/trade,
    where wins counts pnl > 0 (zero is not a win) and mean = cum / trades.
  * rows print in created_at order (ORDER BY), not insertion order.
  * empty ledger, or a --since filter matching nothing, prints exactly
    "no ledger rows" and exits 0.
  * --since filters by string comparison created_at >= value.
  * missing pnl_ledger table raises sqlite3.OperationalError (non-zero exit).
"""

import runpy
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pnl_curve.py"


def _make_db(tmp_path, rows):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE pnl_ledger (created_at TEXT, market_ticker TEXT, "
                 "realized_pnl_dollars REAL)")
    conn.executemany("INSERT INTO pnl_ledger VALUES (?,?,?)", rows)
    conn.commit()
    conn.close()
    return db


def _run(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["pnl_curve.py", *argv])
    try:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    except SystemExit as e:
        return e.code
    return None


def _run_expect_error(monkeypatch, capsys, argv, exc):
    monkeypatch.setattr(sys, "argv", ["pnl_curve.py", *argv])
    with pytest.raises(exc):
        runpy.run_path(str(SCRIPT), run_name="__main__")


# ---------------------------------------------------------------- core curve


def test_small_fixture_curve_and_summary(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [
        ("2024-01-01 00:00:00", "BTC15M", 10.0),
        ("2024-01-01 01:00:00", "ETH15M", -2.0),
        ("2024-01-01 02:00:00", "SOL15M", 5.0),
    ])
    assert _run(monkeypatch, capsys, [str(db)]) is None
    out = capsys.readouterr().out
    assert "settled_at" in out and "cum$" in out
    assert "10.0000" in out          # row 1 pnl
    assert "13.000" in out           # cumulative after row 3 (%.3f)
    assert ("trades=3  wins=2 (67%)  final_cum=$13.0000  mean=$4.3333/trade"
            in out)


def test_rows_ordered_by_created_at_not_insertion(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [
        ("2024-01-01 02:00:00", "LATE", 5.0),
        ("2024-01-01 00:00:00", "EARLY", 10.0),
        ("2024-01-01 01:00:00", "MID", -2.0),
    ])
    assert _run(monkeypatch, capsys, [str(db)]) is None
    out = capsys.readouterr().out
    assert out.index("EARLY") < out.index("MID") < out.index("LATE")
    assert ("trades=3  wins=2 (67%)  final_cum=$13.0000  mean=$4.3333/trade"
            in out)


def test_zero_pnl_is_not_a_win(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [
        ("2024-01-01 00:00:00", "A", 10.0),
        ("2024-01-01 01:00:00", "B", 0.0),
        ("2024-01-01 02:00:00", "C", -5.0),
    ])
    assert _run(monkeypatch, capsys, [str(db)]) is None
    out = capsys.readouterr().out
    assert ("trades=3  wins=1 (33%)  final_cum=$5.0000  mean=$1.6667/trade"
            in out)


def test_all_losses_wins_zero(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [
        ("2024-01-01 00:00:00", "A", -1.0),
        ("2024-01-01 01:00:00", "B", -2.0),
    ])
    assert _run(monkeypatch, capsys, [str(db)]) is None
    out = capsys.readouterr().out
    assert ("trades=2  wins=0 (0%)  final_cum=$-3.0000  mean=$-1.5000/trade"
            in out)


def test_large_n_sampling_rule(monkeypatch, capsys, tmp_path):
    rows = [(f"2024-01-01 {h:02d}:00:00", f"T{i:02d}", 1.0)
            for i, h in enumerate(range(25))]
    db = _make_db(tmp_path, rows)
    assert _run(monkeypatch, capsys, [str(db)]) is None
    out = capsys.readouterr().out
    assert ("trades=25  wins=25 (100%)  final_cum=$25.0000  mean=$1.0000/trade"
            in out)
    for i in (0, 7, 9, 13, 24):       # first 8, every 10th, last 12
        assert f"T{i:02d}" in out
    for i in (8, 12):                 # none of: <8, >=len-12, (i+1)%10==0
        assert f"T{i:02d}" not in out


# ------------------------------------------------------------------- --since


def test_since_filters_rows(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [
        ("2024-01-01 00:00:00", "EARLY", 10.0),
        ("2024-01-03 00:00:00", "LATE", 5.0),
    ])
    assert _run(monkeypatch, capsys, [str(db), "--since",
                                     "2024-01-02 00:00:00"]) is None
    out = capsys.readouterr().out
    assert "LATE" in out
    assert "EARLY" not in out
    assert ("trades=1  wins=1 (100%)  final_cum=$5.0000  mean=$5.0000/trade"
            in out)


def test_since_matching_nothing_prints_no_rows(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [("2024-01-01 00:00:00", "EARLY", 10.0)])
    assert _run(monkeypatch, capsys, [str(db), "--since",
                                     "2025-01-01 00:00:00"]) == 0
    assert capsys.readouterr().out == "no ledger rows\n"


# ------------------------------------------------------------------- malformed


def test_empty_ledger_prints_no_rows_and_exits_zero(monkeypatch, capsys, tmp_path):
    db = _make_db(tmp_path, [])
    assert _run(monkeypatch, capsys, [str(db)]) == 0
    assert capsys.readouterr().out == "no ledger rows\n"


def test_missing_table_raises_operational_error(monkeypatch, capsys, tmp_path):
    db = tmp_path / "empty.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE other (x INTEGER)")
    conn.commit()
    conn.close()
    _run_expect_error(monkeypatch, capsys, [str(db)],
                      sqlite3.OperationalError)