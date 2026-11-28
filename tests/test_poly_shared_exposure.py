import time
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("polymarket_us")

import config
import poly_us_trader as put
from local_db import LocalDB


def _shared_db(tmp_path):
    db = LocalDB(db_path=str(tmp_path / "shared.db"), auto_sync=False)
    if not hasattr(db, "upsert_venue_snapshot"):
        pytest.skip("coordinated shared-exposure SQLite API is not at this base")
    now = time.time()
    for venue in ("kalshi", "polymarket_us"):
        assert db.upsert_venue_snapshot(
            venue=venue, mode="dry", cash=100.0, exposure=0.0,
            exposures={"BTC": 0.0}, source_ts=now)
    return db


def _worker(tmp_path, monkeypatch, name):
    state = tmp_path / f"{name}.json"
    ledger = tmp_path / f"{name}.jsonl"
    with patch.object(put, "STATE_FILE", state), \
         patch.object(put, "LEDGER_FILE", ledger), \
         patch.object(put, "DATA_DIR", tmp_path), \
         patch.object(put.polymarket_us_client, "_get_client",
                      lambda: MagicMock()), \
         patch.object(put.polymarket_us_client, "_get_authenticated_client",
                      lambda: MagicMock()), \
         patch.object(put.polymarket_us_client, "health_check", lambda: True):
        trader = put.PolyUSPaperTrader(
            initial_cash=1000.0, reset=True, live_mode=False)
    trader.state["window_budget"] = 40.0
    trader.preview_order = MagicMock(return_value=True)
    return trader


def _opp(slug):
    return {
        "slug": slug, "question": "Q", "side": "yes", "price": 0.89,
        "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC",
    }


def _patch_caller(monkeypatch, db):
    monkeypatch.setattr(put, "get_local_db", lambda path=None: db)
    monkeypatch.setattr(config, "POLY_CORRELATED_EXPOSURE_PCT", 0.20)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    return patch("poly_us_trader.polymarket_us_client.get_market_book",
                 return_value=book)


def test_two_poly_workers_cannot_exceed_shared_cap(tmp_path, monkeypatch):
    db = _shared_db(tmp_path)
    first = _worker(tmp_path, monkeypatch, "first")
    second = _worker(tmp_path, monkeypatch, "second")

    with _patch_caller(monkeypatch, db):
        assert first.execute_paper_trade(_opp("btc-first")) is True
        assert second.execute_paper_trade(_opp("btc-second")) is False

    assert len(first.state["positions"]) == 1
    assert second.state["positions"] == []


def test_kalshi_reservation_blocks_poly_worker(tmp_path, monkeypatch):
    db = _shared_db(tmp_path)
    assert db.record_order_intent(
        order_id="kalshi-worker", ticker="KXBTC15M-X", side="yes",
        price_cents=90, contracts=30, dollar_risk=30.0,
        venue="kalshi", mode="dry", asset="BTC", correlated_cap_pct=0.20)
    worker = _worker(tmp_path, monkeypatch, "poly")

    with _patch_caller(monkeypatch, db):
        assert worker.execute_paper_trade(_opp("btc-poly")) is False

    assert worker.state["positions"] == []
