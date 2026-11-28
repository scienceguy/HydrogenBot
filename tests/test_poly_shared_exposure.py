import time
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("polymarket_us")

import config
import local_db
import poly_us_trader as put
from local_db import LocalDB


def _shared_db(tmp_path):
    db = LocalDB(db_path=str(tmp_path / "shared.db"), auto_sync=False)
    assert hasattr(db, "upsert_venue_snapshot")
    now = time.time()
    for venue in ("kalshi", "polymarket_us"):
        assert db.upsert_venue_snapshot(
            venue=venue, mode="dry", cash=35.0, exposure=0.0,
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
            initial_cash=35.0, reset=True, live_mode=False)
    trader.state["window_budget"] = 1.05
    trader.preview_order = MagicMock(return_value=True)
    return trader


def _opp(slug):
    return {
        "slug": slug, "question": "Q", "side": "yes", "price": 0.91,
        "ref_prob": 0.98, "depth_at_price": 1000.0, "symbol": "BTC",
    }


def _patch_caller(monkeypatch, db):
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "POLY_CORRELATED_EXPOSURE_PCT", 0.02,
                        raising=False)
    book = {"bbo": {"yes_bid": "0.89", "yes_ask": "0.90"}}
    return patch("poly_us_trader.polymarket_us_client.get_market_book",
                 return_value=book)


def test_pending_poly_reservation_blocks_second_worker(tmp_path, monkeypatch):
    db = _shared_db(tmp_path)
    assert db.record_order_intent(
        order_id="poly-first", ticker="btc-first", side="yes",
        price_cents=91, contracts=1, dollar_risk=0.92,
        venue="polymarket_us", mode="dry", asset="BTC",
        correlated_cap_pct=0.02)
    second = _worker(tmp_path, monkeypatch, "second")

    with _patch_caller(monkeypatch, db):
        assert second.execute_paper_trade(_opp("btc-second")) is False

    assert second.state["positions"] == []


def test_kalshi_reservation_blocks_poly_worker(tmp_path, monkeypatch):
    db = _shared_db(tmp_path)
    assert db.record_order_intent(
        order_id="kalshi-worker", ticker="KXBTC15M-X", side="yes",
        price_cents=90, contracts=1, dollar_risk=0.5,
        venue="kalshi", mode="dry", asset="BTC", correlated_cap_pct=0.02)
    worker = _worker(tmp_path, monkeypatch, "poly")

    with _patch_caller(monkeypatch, db):
        assert worker.execute_paper_trade(_opp("btc-poly")) is False

    assert worker.state["positions"] == []


def test_pending_resting_order_is_not_double_counted_in_snapshot(
        tmp_path, monkeypatch):
    db = _shared_db(tmp_path)
    now = time.time()
    for venue in ("kalshi", "polymarket_us"):
        assert db.upsert_venue_snapshot(
            venue=venue, mode="live", cash=200.0, exposure=0.0,
            exposures={"BTC": 0.0}, source_ts=now)
    assert db.record_order_intent(
        order_id="poly-pending", ticker="btc-resting", side="yes",
        price_cents=90, contracts=20, dollar_risk=20.0,
        venue="polymarket_us", mode="live", asset="BTC",
        correlated_cap_pct=0.20)
    worker = _worker(tmp_path, monkeypatch, "live-resting")
    worker.live_mode = True
    worker.state["cash"] = 180.0
    worker.state["resting_orders"] = [{
        "client_order_id": "poly-pending", "slug": "btc-resting",
        "symbol": "BTC", "state": "resting", "cost": 20.0,
    }]

    assert worker._publish_exposure_snapshot(db, "BTC") is True
    snapshots = db.load_fresh_snapshots("live")
    assert snapshots["polymarket_us"].exposures["BTC"] == 0.0
    assert db.record_order_intent(
        order_id="poly-second", ticker="btc-second", side="yes",
        price_cents=90, contracts=40, dollar_risk=40.0,
        venue="polymarket_us", mode="live", asset="BTC",
        correlated_cap_pct=0.20)


def test_shared_exposure_db_is_distinct_from_venue_local_db(
        tmp_path, monkeypatch):
    local_path = tmp_path / "poly-local.db"
    shared_path = tmp_path / "shared-exposure.db"
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(local_path))
    monkeypatch.setenv("SUPERBOT_SHARED_EXPOSURE_DB_PATH", str(shared_path))
    monkeypatch.setattr(local_db, "_local_dbs", {})
    monkeypatch.setattr(local_db, "_shared_exposure_dbs", {})

    venue_db = local_db.get_local_db()
    shared_db = local_db.get_shared_exposure_db()

    assert venue_db is not shared_db
    assert venue_db.db_path == str(local_path)
    assert shared_db.db_path == str(shared_path)
    assert local_db.get_shared_exposure_db() is shared_db
