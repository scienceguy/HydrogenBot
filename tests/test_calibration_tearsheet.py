"""Tests for scripts/calibration_tearsheet.py (read-only, tmp_path only)."""
import json
import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import scripts.calibration_tearsheet as ct


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL,
        action TEXT DEFAULT 'buy',
        contracts REAL NOT NULL,
        price_cents INTEGER NOT NULL,
        order_id TEXT,
        status TEXT,
        fees_dollars REAL,
        fill_price_cents INTEGER,
        outcome_won INTEGER,
        pnl_dollars REAL,
        settled_at TEXT,
        edge REAL,
        minutes_left REAL
    )""")
    for r in rows:
        conn.execute(
            "INSERT INTO orders (id, ts, ticker, side, action, contracts, price_cents, "
            "status, fees_dollars, fill_price_cents, outcome_won, pnl_dollars, "
            "settled_at, edge, minutes_left) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            r,
        )
    conn.commit()
    conn.close()


def test_combined_counts_pf_net_dd(tmp_path):
    kdb = str(tmp_path / "k.db")
    pdb = str(tmp_path / "p.db")
    # kalshi: 2 wins +1, 1 loss -0.5
    _make_db(kdb, [
        (1, "2026-01-01T00:00:00", "K1", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T01:00:00", 2.0, 10.0),
        (2, "2026-01-01T00:00:00", "K2", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T02:00:00", 2.0, 10.0),
        (3, "2026-01-01T00:00:00", "K3", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 0, -0.5, "2026-01-01T03:00:00", 2.0, 10.0),
    ])
    # poly: 1 win +0.5
    _make_db(pdb, [
        (1, "2026-01-01T00:00:00", "P1", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 0.5, "2026-01-01T01:30:00", 1.0, 10.0),
    ])
    ts = ct.build_tearsheet(kdb, pdb, None)
    assert ts["kalshi"]["n"] == 3
    assert ts["polymarket_us"]["n"] == 1
    c = ts["combined"]
    assert c["n"] == 4
    assert c["wins"] == 3
    assert c["losses"] == 1
    assert abs(c["net_pnl"] - 2.0) < 1e-9
    # pf = 2.5 / 0.5 = 5.0
    assert abs(c["profit_factor"] - 5.0) < 1e-9
    # max drawdown: cum sequence 1,2,1.5,2.0 -> peak 2, min 1.5 -> dd 0.5
    assert abs(c["max_drawdown_dollars"] - 0.5) < 1e-9


def test_pf_zero_when_no_gains_and_losses(tmp_path):
    db = str(tmp_path / "x.db")
    _make_db(db, [
        (1, "2026-01-01T00:00:00", "X", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 0, -1.0, "2026-01-01T01:00:00", None, None),
        (2, "2026-01-01T00:00:00", "Y", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 0, -2.0, "2026-01-01T02:00:00", None, None),
    ])
    ts = ct.build_tearsheet(db, str(tmp_path / "missing.db"), None)
    assert ts["combined"]["profit_factor"] == 0.0


def test_missing_db_graceful(tmp_path):
    ts = ct.build_tearsheet(str(tmp_path / "nope.db"), str(tmp_path / "nope2.db"), None)
    assert ts["combined"]["n"] == 0
    assert ts["kalshi"]["n"] == 0


def test_check_rollback_exit_codes(tmp_path):
    # insufficient data
    kdb = str(tmp_path / "k.db")
    _make_db(kdb, [
        (1, "2026-01-01T00:00:00", "K1", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T01:00:00", None, None),
    ])
    code = ct.main(["--kalshi-db", kdb, "--poly-db", str(tmp_path / "m.db"), "--check"])
    assert code == 0

    # negative net -> rollback
    kdb2 = str(tmp_path / "k2.db")
    rows = []
    for i in range(20):
        rows.append((i + 1, "2026-01-01T00:00:00", "K%d" % i, "yes", "buy", 1.0, 50, "settled", 0.0, 50, 0, -1.0, "2026-01-01T%02d:00:00" % (i % 24), None, None))
    _make_db(kdb2, rows)
    code = ct.main(["--kalshi-db", kdb2, "--poly-db", str(tmp_path / "m.db"), "--check"])
    assert code == 1

    # positive cohort -> pass
    kdb3 = str(tmp_path / "k3.db")
    rows = []
    for i in range(20):
        rows.append((i + 1, "2026-01-01T00:00:00", "K%d" % i, "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T%02d:00:00" % (i % 24), None, None))
    _make_db(kdb3, rows)
    code = ct.main(["--kalshi-db", kdb3, "--poly-db", str(tmp_path / "m.db"), "--check"])
    assert code == 0


def test_weights_missing_graceful(tmp_path):
    db = str(tmp_path / "k.db")
    _make_db(db, [
        (1, "2026-01-01T00:00:00", "K1", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T01:00:00", None, None),
    ])
    ts = ct.build_tearsheet(db, str(tmp_path / "m.db"), str(tmp_path / "no_weights.json"))
    # reward_summary may be None or dict with nulls; must not raise
    assert ts["reward_summary"] is None or isinstance(ts["reward_summary"], dict)


def test_json_output(tmp_path, capsys):
    db = str(tmp_path / "k.db")
    _make_db(db, [
        (1, "2026-01-01T00:00:00", "K1", "yes", "buy", 1.0, 50, "settled", 0.0, 50, 1, 1.0, "2026-01-01T01:00:00", None, None),
    ])
    rc = ct.main(["--kalshi-db", db, "--poly-db", str(tmp_path / "m.db"), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    obj = json.loads(out)
    assert "combined" in obj
