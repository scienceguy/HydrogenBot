#!/usr/bin/env python3
"""GAP103-07: dataclass contract tests for polymarket_us_ws.py.

Focus: the six public data classes named by the task - MarketData,
MarketDataLite, TradeData, OrderUpdate, PositionUpdate, AccountBalanceUpdate.
Covers exact field names/order/defaults/factories (guards against renames or
default drift), required-vs-optional construction, missing-required TypeError,
timestamp default_factory freshness + explicit override, value preservation,
and dataclass equality.

GAP63-02 already covers the WebSocket handlers/caches/1000 caps and the
_balance_cache defect; this file pins the data-class contracts themselves.

Pure fixtures, no network/keys/services. DRY-only, ASCII, compile-clean.
"""

import dataclasses
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polymarket_us_ws as ws  # noqa: E402


_MISSING = dataclasses.MISSING


def _fields(cls):
    return dataclasses.fields(cls)


def _names(cls):
    return [f.name for f in _fields(cls)]


def _defaults(cls):
    return {f.name: f.default for f in _fields(cls)
            if f.default is not _MISSING}


def _factory(cls, name):
    return [f for f in _fields(cls) if f.name == name][0].default_factory


def _market_data(**kw):
    base = {"market_slug": "btc-up-down-15m-x", "bids": [], "offers": [],
            "state": "active"}
    base.update(kw)
    return ws.MarketData(**base)


# --- field contracts (names/order/defaults/factories) -----------------------


def test_marketdata_field_contract():
    assert _names(ws.MarketData) == [
        "market_slug", "bids", "offers", "state", "stats",
        "transact_time", "timestamp"]
    assert _defaults(ws.MarketData) == {"stats": None, "transact_time": None}
    ts = _factory(ws.MarketData, "timestamp")
    assert ts is not _MISSING
    assert [f for f in _fields(ws.MarketData) if f.name == "timestamp"][0].default is _MISSING


def test_market_data_lite_field_contract():
    assert _names(ws.MarketDataLite) == [
        "market_slug", "best_bid", "best_ask", "last_trade_px", "timestamp"]
    assert _defaults(ws.MarketDataLite) == {
        "best_bid": None, "best_ask": None, "last_trade_px": None}
    assert _factory(ws.MarketDataLite, "timestamp") is not _MISSING


def test_trade_data_field_contract():
    assert _names(ws.TradeData) == [
        "market_slug", "price", "quantity", "trade_time",
        "maker_side", "taker_side", "timestamp"]
    assert _defaults(ws.TradeData) == {}
    assert _factory(ws.TradeData, "timestamp") is not _MISSING


def test_order_update_field_contract():
    assert _names(ws.OrderUpdate) == [
        "order_id", "market_slug", "side", "price", "size", "status",
        "filled_size", "timestamp"]
    assert _defaults(ws.OrderUpdate) == {"filled_size": 0.0}
    assert _factory(ws.OrderUpdate, "timestamp") is not _MISSING


def test_position_update_field_contract():
    assert _names(ws.PositionUpdate) == [
        "market_slug", "size", "avg_price", "timestamp"]
    assert _defaults(ws.PositionUpdate) == {}
    assert _factory(ws.PositionUpdate, "timestamp") is not _MISSING


def test_account_balance_update_field_contract():
    assert _names(ws.AccountBalanceUpdate) == [
        "currency", "before", "after", "description", "update_time",
        "timestamp"]
    assert _defaults(ws.AccountBalanceUpdate) == {
        "before": None, "after": None, "description": "",
        "update_time": None}
    assert _factory(ws.AccountBalanceUpdate, "timestamp") is not _MISSING


def test_all_six_expose_timestamp_last_with_factory():
    for cls in (ws.MarketData, ws.MarketDataLite, ws.TradeData, ws.OrderUpdate,
                ws.PositionUpdate, ws.AccountBalanceUpdate):
        fields = _fields(cls)
        assert fields[-1].name == "timestamp", cls.__name__
        assert fields[-1].default is _MISSING
        assert fields[-1].default_factory is not _MISSING


# --- construction / required vs optional -------------------------------------


def test_marketdata_required_fields_and_values():
    bids = [{"px": 0.95, "qty": "100"}]
    offers = [{"px": 1.05, "qty": "50"}]
    d = _market_data(bids=bids, offers=offers, state="closed",
                     stats={"volume": 3}, transact_time="2026-12-30T07:00:00Z")
    assert d.market_slug == "btc-up-down-15m-x"
    assert d.bids is bids and d.offers is offers
    assert d.state == "closed"
    assert d.stats == {"volume": 3}
    assert d.transact_time == "2026-12-30T07:00:00Z"


def test_marketdata_optional_defaults():
    d = _market_data()
    assert d.stats is None and d.transact_time is None


def test_marketdata_timestamp_default_fresh_and_explicit():
    before = time.time()
    d = _market_data()
    after = time.time()
    assert isinstance(d.timestamp, float)
    assert before <= d.timestamp <= after
    fixed = 1_767_225_600.0
    assert _market_data(timestamp=fixed).timestamp == fixed


def test_market_data_lite_defaults_and_values():
    d = ws.MarketDataLite("btc-up-down-15m-x")
    assert (d.best_bid, d.best_ask, d.last_trade_px) == (None, None, None)
    full = ws.MarketDataLite(
        "eth-up-down-15m-y", best_bid=0.49, best_ask=0.51,
        last_trade_px=0.50, timestamp=123.5)
    assert (full.best_bid, full.best_ask, full.last_trade_px) == (0.49, 0.51, 0.50)
    assert full.timestamp == 123.5


def test_trade_data_required_fields_and_values():
    d = ws.TradeData(
        market_slug="btc-up-down-15m-x", price=0.51, quantity=7.5,
        trade_time="2026-12-30T07:00:00Z", maker_side="buy",
        taker_side="sell")
    assert (d.price, d.quantity) == (0.51, 7.5)
    assert (d.maker_side, d.taker_side) == ("buy", "sell")
    assert d.trade_time == "2026-12-30T07:00:00Z"


def test_trade_data_missing_required_raises():
    with pytest.raises(TypeError):
        ws.TradeData(market_slug="m", price=0.5, quantity=1.0,
                     trade_time="t", maker_side="buy")  # no taker_side


def test_trade_data_timestamp_default_and_override():
    before = time.time()
    d = ws.TradeData("m", 0.5, 1.0, "t", "buy", "sell")
    assert before <= d.timestamp <= time.time()
    assert ws.TradeData("m", 0.5, 1.0, "t", "buy", "sell",
                        timestamp=99.0).timestamp == 99.0


def test_order_update_defaults_filled_size_zero():
    d = ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0, "filled")
    assert d.filled_size == 0.0
    assert d.timestamp > 0


def test_order_update_filled_size_and_timestamp_override():
    d = ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0, "partial",
                       filled_size=3.0, timestamp=42.0)
    assert d.filled_size == 3.0 and d.timestamp == 42.0


def test_order_update_equality_includes_all_fields():
    a = ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0, "filled", 2.0, 7.0)
    b = ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0, "filled", 2.0, 7.0)
    c = ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0, "filled", 3.0, 7.0)
    assert a == b
    assert a != c


def test_order_update_missing_required_raises():
    with pytest.raises(TypeError):
        ws.OrderUpdate("o1", "m", "buy", 0.5, 10.0)  # no status


def test_position_update_values_and_defaults():
    d = ws.PositionUpdate("m", 12.0, 0.42)
    assert (d.size, d.avg_price) == (12.0, 0.42)
    assert isinstance(d.timestamp, float) and d.timestamp > 0
    assert ws.PositionUpdate("m", 0.0, 0.0, timestamp=5.0).timestamp == 5.0


def test_position_update_missing_required_raises():
    with pytest.raises(TypeError):
        ws.PositionUpdate("m", 12.0)  # no avg_price


def test_account_balance_update_defaults_and_values():
    d = ws.AccountBalanceUpdate("USD")
    assert (d.before, d.after, d.description, d.update_time) == (
        None, None, "", None)
    full = ws.AccountBalanceUpdate(
        "USD", before=100.0, after=90.0, description="trade",
        update_time="2026-12-30T07:00:00Z", timestamp=11.0)
    assert (full.before, full.after) == (100.0, 90.0)
    assert full.description == "trade"
    assert full.update_time == "2026-12-30T07:00:00Z"
    assert full.timestamp == 11.0


def test_account_balance_update_before_after_independent():
    assert ws.AccountBalanceUpdate("USD", after=5.0).before is None
    assert ws.AccountBalanceUpdate("USD", before=5.0).after is None


def test_account_balance_update_positional_order():
    # positional order guards the field order: currency, before, after,
    # description, update_time, timestamp
    d = ws.AccountBalanceUpdate("USD", 1.0, 2.0, "d", "t", 3.0)
    assert (d.currency, d.before, d.after, d.description,
            d.update_time, d.timestamp) == ("USD", 1.0, 2.0, "d", "t", 3.0)


def test_order_update_positional_order():
    d = ws.OrderUpdate("o", "m", "buy", 0.5, 2.0, "filled", 1.0, 8.0)
    assert (d.order_id, d.market_slug, d.side, d.price, d.size, d.status,
            d.filled_size, d.timestamp) == (
                "o", "m", "buy", 0.5, 2.0, "filled", 1.0, 8.0)
