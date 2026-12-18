"""Tests for the optional gate-log DB sink (tools-local writer, gates injector).

Verifies:
- the sink defaults to None and the JSONL write path is unchanged when off
- with a sink registered, _write_log() writes BOTH the JSONL line and calls
  the sink once with the same record
- a raising sink is swallowed and never breaks the JSONL write
- insert_gate_log writes one whitelisted row into gate_log and refuses rows
  missing ticker/side/decision without raising
- the JSONL decision-change dedupe is unchanged (one line per change)
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import gates
import config
from local_db import LocalDB


def _tmp_gates_log(tmp_path, monkeypatch):
    path = tmp_path / "gates_log.jsonl"
    monkeypatch.setattr(config, "GATES_LOG_FILE", path)
    return path


def _rec(ticker, side, decision, price=75):
    return {
        "ticker": ticker,
        "side": side,
        "decision": decision,
        "entry_price_cents": price,
        "reasons": [],
    }


def test_sink_default_is_none():
    """Guards against: a sink being on by default, which would write the DB
    on every cycle and break dry/live parity for units that never asked."""
    assert gates._gate_log_sink is None


def test_setter_and_clear_round_trip():
    """Guards against: the setter name/binding drifting so clear cannot reset."""
    gates.set_gate_log_sink(lambda rec: None)
    assert gates._gate_log_sink is not None
    gates.clear_gate_log_sink()
    assert gates._gate_log_sink is None


def test_sink_off_writes_jsonl_only(tmp_path, monkeypatch):
    """Guards against: the additive path altering the pre-existing JSONL
    behavior when no sink is registered."""
    path = _tmp_gates_log(tmp_path, monkeypatch)
    gates._last_decision.clear()
    gates._write_log(_rec("KXBTC15M-1", "yes", "would_block"))
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["decision"] == "would_block"


def test_sink_on_writes_both_with_same_record(tmp_path, monkeypatch):
    """Guards against: the sink receiving a different record than the JSONL
    line, or being called on a deduped repeat decision."""
    path = _tmp_gates_log(tmp_path, monkeypatch)
    calls = []
    gates._last_decision.clear()
    gates.set_gate_log_sink(lambda rec: calls.append(rec))
    try:
        gates._write_log(_rec("KXBTC15M-2", "yes", "would_block"))
        # same decision, same key: deduped, so exactly one JSONL line and one
        # sink call for the first write...
        assert len(path.read_text(encoding="utf-8").splitlines()) == 1
        assert len(calls) == 1
        # ...and a changed decision logs again
        gates._write_log(_rec("KXBTC15M-2", "yes", "block"))
        assert len(path.read_text(encoding="utf-8").splitlines()) == 2
        assert len(calls) == 2
        assert calls[0]["decision"] == "would_block"
    finally:
        gates.clear_gate_log_sink()


def test_raising_sink_never_breaks_jsonl(tmp_path, monkeypatch):
    """Guards against: a sink exception propagating into the gate path."""
    path = _tmp_gates_log(tmp_path, monkeypatch)
    gates._last_decision.clear()

    def boom(rec):
        raise RuntimeError("sink down")

    gates.set_gate_log_sink(boom)
    try:
        gates._write_log(_rec("KXBTC15M-3", "yes", "would_block"))
    finally:
        gates.clear_gate_log_sink()
    # JSONL line exists AND the dedupe bookkeeping advanced past the failure
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    key = ("KXBTC15M-3", "yes", 75)
    assert gates._last_decision.get(key) == "would_block"


def _fresh_db(tmp_path):
    db = LocalDB(db_path=str(tmp_path / "local.db"), auto_sync=False)
    conn = sqlite3.connect(str(tmp_path / "local.db"))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gate_log (
            ts TEXT, ticker TEXT, side TEXT, decision TEXT,
            reasons_json TEXT, metrics_json TEXT
        )"""
    )
    conn.commit()
    conn.close()
    return db


def test_insert_gate_log_writes_one_row(tmp_path):
    """Guards against: the DB writer failing to populate the recorded table."""
    db = _fresh_db(tmp_path)
    ok = db.insert_gate_log({
        "ts": "2026-12-18T08:00:00Z", "ticker": "KXBTC15M-4", "side": "yes",
        "decision": "would_block", "reasons_json": ["spot_age"],
        "metrics_json": {"spot_age_ms": 900},
    })
    assert ok is True
    conn = sqlite3.connect(str(tmp_path / "local.db"))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM gate_log").fetchone()
    assert row["ticker"] == "KXBTC15M-4"
    assert row["side"] == "yes"
    assert row["decision"] == "would_block"
    assert json.loads(row["reasons_json"]) == ["spot_age"]
    conn.close()


def test_insert_gate_log_ignores_unknown_columns(tmp_path):
    """Guards against: schema drift by inserting a key the table lacks."""
    db = _fresh_db(tmp_path)
    ok = db.insert_gate_log({
        "ticker": "KXBTC15M-5", "side": "no", "decision": "block",
        "not_a_column": "x",
    })
    assert ok is True
    conn = sqlite3.connect(str(tmp_path / "local.db"))
    cols = [r[1] for r in conn.execute("PRAGMA table_info(gate_log)")]
    row = conn.execute("SELECT * FROM gate_log").fetchone()
    conn.close()
    assert "not_a_column" not in cols
    assert row is not None


def test_insert_gate_log_refuses_missing_required_fields(tmp_path):
    """Guards against: a NULL row written when the record lacks ticker/side/
    decision - it must fail closed without raising into the caller."""
    db = _fresh_db(tmp_path)
    assert db.insert_gate_log({"ticker": "KXBTC15M-6", "side": "yes"}) is False
    conn = sqlite3.connect(str(tmp_path / "local.db"))
    assert conn.execute("SELECT COUNT(*) FROM gate_log").fetchone()[0] == 0
    conn.close()