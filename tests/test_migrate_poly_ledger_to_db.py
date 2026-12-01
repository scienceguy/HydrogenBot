"""Regression tests for Polymarket JSONL settlement migration."""
import json

from local_db import LocalDB
from scripts import migrate_poly_ledger_to_db as migration


def _settlement(key="poly_settle:btc-up:ORD-9:2.5"):
    rec = {
        "event": "settlement",
        "settle_key": key,
        "slug": "btc-up",
        "side": "yes",
        "qty": 2.5,
        "settlement": 1.0,
        "payout": 2.5,
        "pnl": 1.25,
        "cash_after": 11.25,
        "timestamp": "2026-12-01T00:00:00+00:00",
    }
    if key is None:
        rec.pop("settle_key")
    return rec


def test_exact_production_row_cannot_be_applied_twice(tmp_path, monkeypatch):
    db = LocalDB(db_path=str(tmp_path / "poly.db"), auto_sync=False)
    rec = _settlement()
    assert db.apply_poly_settlement(
        rec["settle_key"], rec["slug"], rec["pnl"], {"cash": 11.25}) is True
    ledger = tmp_path / "poly_us_paper_ledger.jsonl"
    ledger.write_text(json.dumps(rec) + "\n")
    monkeypatch.setattr(migration, "get_local_db", lambda: db)

    assert migration.main(ledger) == 0
    assert migration.main(ledger) == 0

    row = db._get_conn().execute(
        "SELECT COUNT(*), SUM(realized_pnl_dollars) FROM pnl_ledger "
        "WHERE market_ticker = ?", (rec["slug"],)).fetchone()
    assert tuple(row) == (1, 1.25)
    db.close()


def test_row_without_production_key_is_quarantined(tmp_path, monkeypatch):
    db = LocalDB(db_path=str(tmp_path / "poly.db"), auto_sync=False)
    rec = _settlement(key=None)
    ledger = tmp_path / "poly_us_paper_ledger.jsonl"
    ledger.write_text(json.dumps(rec) + "\n")
    monkeypatch.setattr(migration, "get_local_db", lambda: db)

    assert migration.main(ledger) == 1

    assert db._get_conn().execute(
        "SELECT COUNT(*) FROM pnl_ledger").fetchone()[0] == 0
    row = db._get_conn().execute(
        "SELECT table_name, row_json, last_error FROM sync_quarantine").fetchone()
    assert row["table_name"] == "pnl_ledger"
    assert json.loads(row["row_json"]) == rec
    assert "settle_key" in row["last_error"]
    db.close()
