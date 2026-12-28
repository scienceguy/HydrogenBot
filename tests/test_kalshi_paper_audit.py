"""Tests for scripts/kalshi_paper_audit.py (read-only, tmp_path only)."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "kalshi_paper_audit.py"


def _write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def _state(path, pnl, ledger):
    _write_json(path, {
        "start_balance": 100.0,
        "pnl": pnl,
        "settlement_pnl": pnl,
        "exit_pnl": 0.0,
        "ledger": ledger,
    })


def _entry(pnl, ts):
    return {"type": "settlement", "pnl": pnl, "ts": ts, "reason": "settlement"}


def _make_db(path, settled=(), executed=(), ledger_rows=()):
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            ts TEXT,
            ticker TEXT,
            side TEXT,
            action TEXT,
            contracts REAL,
            price_cents INTEGER,
            order_id TEXT,
            status TEXT,
            fees_dollars REAL,
            fill_price_cents INTEGER,
            outcome_won INTEGER,
            pnl_dollars REAL,
            settled_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE pnl_ledger (
            idempotency_key TEXT,
            market_ticker TEXT,
            realized_pnl_dollars REAL,
            fee_dollars REAL,
            applied_at TEXT,
            source TEXT
        )
    """)
    for status, rows in (("settled", settled), ("executed", executed)):
        for i, (settled_at, pnl, fee) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO orders (id, ts, ticker, side, action, contracts, "
                "price_cents, order_id, status, fees_dollars, fill_price_cents, "
                "outcome_won, pnl_dollars, settled_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (i if status == "settled" else 1000 + i,
                 settled_at, "KXBTC15M-TEST", "yes", "buy", 1.0, 50,
                 "order-%s-%d" % (status, i), status, fee, 50,
                 1 if pnl and pnl > 0 else 0, pnl, settled_at),
            )
    for key, ticker, pnl, fee, ts, source in ledger_rows:
        conn.execute(
            "INSERT INTO pnl_ledger (idempotency_key, market_ticker, "
            "realized_pnl_dollars, fee_dollars, applied_at, source) VALUES "
            "(?,?,?,?,?,?)",
            (key, ticker, pnl, fee, ts, source),
        )
    conn.commit()
    conn.close()


def _run(state_path, db_path, json_out=False):
    cmd = [sys.executable, str(SCRIPT), "--state", str(state_path), "--db", str(db_path)]
    if json_out:
        cmd.append("--json")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def test_clean_match_exits_zero(tmp_path):
    state = tmp_path / "state.json"
    db = tmp_path / "db.sqlite"
    _state(state, -1.7, [
        _entry(-0.5, 1798111200),  # 2026-12-24T12:00:00Z
        _entry(-1.2, 1798114800),  # 2026-12-24T13:00:00Z
    ])
    _make_db(
        db,
        settled=[("2026-12-24T12:00:00+00:00", -0.5, 0.01),
                 ("2026-12-24T13:00:00+00:00", -1.2, 0.02)],
        ledger_rows=[
            ("settle:1", "KXBTC15M-TEST", -0.5, 0.01, "2026-12-24T12:00:00+00:00", "local"),
            ("settle:2", "KXBTC15M-TEST", -1.2, 0.02, "2026-12-24T13:00:00+00:00", "local"),
        ],
    )
    res = _run(state, db, json_out=True)
    assert res.returncode == 0, res.stderr
    report = json.loads(res.stdout)
    assert report["ok"] is True
    assert report["state"]["ledger_pnl_sum"] == -1.7
    assert report["pre_cutoff"]["settled_count"] == 0


def test_epoch_reset_gap_detected(tmp_path):
    state = tmp_path / "state.json"
    db = tmp_path / "db.sqlite"
    _state(state, 0.8, [_entry(0.8, 1798125600)])  # 2026-12-24T16:00:00Z
    _make_db(
        db,
        settled=[("2026-12-24T12:00:00+00:00", -1.7, 0.01),
                 ("2026-12-24T13:00:00+00:00", -1.2, 0.02)],
        ledger_rows=[
            ("settle:1", "KXBTC15M-TEST", -1.7, 0.01, "2026-12-24T12:00:00+00:00", "local"),
            ("settle:2", "KXBTC15M-TEST", -1.2, 0.02, "2026-12-24T13:00:00+00:00", "local"),
        ],
    )
    res = _run(state, db, json_out=True)
    assert res.returncode == 1
    report = json.loads(res.stdout)
    assert report["ok"] is False
    assert report["pre_cutoff"]["settled_count"] == 2
    assert report["pre_cutoff"]["pnl"] == -2.9


def test_executed_orders_and_exit_ledger_reported(tmp_path):
    state = tmp_path / "state.json"
    db = tmp_path / "db.sqlite"
    _state(state, -1.5, [_entry(-1.5, 1798111200)])
    _make_db(
        db,
        settled=[("2026-12-24T12:00:00+00:00", -1.5, 0.01)],
        executed=[("2026-12-07T01:20:46+00:00", None, 0.0)],
        ledger_rows=[
            ("settle:1", "KXBTC15M-TEST", -1.5, 0.01, "2026-12-24T12:00:00+00:00", "local"),
            ("exit:9", "KXBTC15M-TEST", -0.14, 0.01, "2026-12-07T01:21:00+00:00", "legacy"),
        ],
    )
    res = _run(state, db, json_out=True)
    assert res.returncode == 1
    report = json.loads(res.stdout)
    assert report["executed_orders_count"] == 1
    assert report["exit_ledger_rows"] == {"count": 1, "pnl": -0.14}
    assert report["gaps"]["pnl_ledger_matches_settled"] is False


def test_no_write_invariant(tmp_path):
    state = tmp_path / "state.json"
    db = tmp_path / "db.sqlite"
    _state(state, -1.5, [_entry(-1.5, 1798111200)])
    _make_db(
        db,
        settled=[("2026-12-24T12:00:00+00:00", -1.5, 0.01)],
        ledger_rows=[("settle:1", "KXBTC15M-TEST", -1.5, 0.01,
                      "2026-12-24T12:00:00+00:00", "local")],
    )
    state_before = hashlib.sha256(state.read_bytes()).hexdigest()
    db_before = hashlib.sha256(db.read_bytes()).hexdigest()
    res = _run(state, db)
    assert res.returncode == 0, res.stderr
    assert hashlib.sha256(state.read_bytes()).hexdigest() == state_before
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_before


def test_missing_state_and_db_fail_cleanly(tmp_path):
    db = tmp_path / "db.sqlite"
    _make_db(db)
    state = tmp_path / "state.json"
    res = _run(state, db)
    assert res.returncode == 1
    assert "ERROR" in res.stderr
    assert "Traceback" not in res.stderr

    state.write_text(json.dumps({
        "start_balance": 100.0, "pnl": 0.0,
        "settlement_pnl": 0.0, "exit_pnl": 0.0, "ledger": [],
    }), encoding="utf-8")
    res = _run(state, tmp_path / "missing.sqlite")
    assert res.returncode == 1
    assert "ERROR" in res.stderr
    assert "Traceback" not in res.stderr
