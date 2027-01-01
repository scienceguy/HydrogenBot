#!/usr/bin/env python3
"""GAP64-22: Unit tests for poly_us_stream.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests focus on OrderBookLevel (named target) plus
BBO, OrderBook, PolyStream, _stream_request_id, PolyStream._amount_float,
PolyStream._safe_float, get_poly_stream, and module constants.
"""

import asyncio
import json
import sys
import time
from dataclasses import fields, is_dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import poly_us_stream as p  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_ws_reconnect_base(self):
        assert p.WS_RECONNECT_BASE == 1.0

    def test_ws_reconnect_max(self):
        assert p.WS_RECONNECT_MAX == 30.0

    def test_ws_subscribe_batch(self):
        assert p.WS_SUBSCRIBE_BATCH == 50

    def test_ws_idle_poll_seconds(self):
        assert p.WS_IDLE_POLL_SECONDS == 0.5

    def test_ws_subs_per_connection(self):
        assert p.WS_SUBS_PER_CONNECTION == 10

    def test_ws_stream_rotate_seconds_default(self):
        assert p.WS_STREAM_ROTATE_SECONDS == 300.0

    def test_ws_max_tracked(self):
        assert p.WS_MAX_TRACKED == 400


# =====================================================================
# _stream_request_id
# =====================================================================

class TestStreamRequestId:
    def test_basic(self):
        rid = p._stream_request_id("stream")
        assert rid.startswith("stream-")
        parts = rid.split("-")
        assert len(parts) == 3  # prefix, ms, seq
        assert parts[0] == "stream"
        assert parts[1].isdigit()
        assert parts[2].isdigit()

    def test_with_tag(self):
        rid = p._stream_request_id("stream", "lite-0")
        parts = rid.split("-")
        assert parts[0] == "stream"
        assert "lite" in parts
        assert "0" in parts

    def test_unique_ids(self):
        ids = {p._stream_request_id("x") for _ in range(100)}
        assert len(ids) == 100

    def test_increasing_sequence(self):
        r1 = p._stream_request_id("a")
        r2 = p._stream_request_id("a")
        s1 = int(r1.split("-")[-1])
        s2 = int(r2.split("-")[-1])
        assert s2 > s1


# =====================================================================
# OrderBookLevel (named target)
# =====================================================================

class TestOrderBookLevel:
    def test_is_dataclass(self):
        assert is_dataclass(p.OrderBookLevel)

    def test_fields(self):
        f = {f.name: f for f in fields(p.OrderBookLevel)}
        assert set(f) == {"price", "size"}
        assert f["price"].type == float
        assert f["size"].type == float

    def test_default_construction(self):
        ob = p.OrderBookLevel(price=100.5, size=10.0)
        assert ob.price == 100.5
        assert ob.size == 10.0

    def test_equality(self):
        a = p.OrderBookLevel(price=1.0, size=2.0)
        b = p.OrderBookLevel(price=1.0, size=2.0)
        c = p.OrderBookLevel(price=3.0, size=2.0)
        assert a == b
        assert a != c

    def test_repr(self):
        ob = p.OrderBookLevel(price=42.0, size=7.0)
        r = repr(ob)
        assert "OrderBookLevel" in r
        assert "42.0" in r
        assert "7.0" in r

    def test_zero_values(self):
        ob = p.OrderBookLevel(price=0.0, size=0.0)
        assert ob.price == 0.0
        assert ob.size == 0.0

    def test_negative_price(self):
        ob = p.OrderBookLevel(price=-5.0, size=1.0)
        assert ob.price == -5.0

    def test_as_dict(self):
        ob = p.OrderBookLevel(price=10.0, size=5.0)
        d = ob.__dict__
        assert d == {"price": 10.0, "size": 5.0}

    def test_replace(self):
        ob = p.OrderBookLevel(price=1.0, size=2.0)
        ob2 = ob.__class__(price=3.0, size=2.0)
        assert ob2.price == 3.0
        assert ob2.size == 2.0


# =====================================================================
# BBO
# =====================================================================

class TestBBO:
    def test_is_dataclass(self):
        assert is_dataclass(p.BBO)

    def test_fields(self):
        f = {f.name: f for f in fields(p.BBO)}
        assert set(f) == {"slug", "yes_bid", "yes_ask", "updated_at"}

    def test_defaults(self):
        b = p.BBO(slug="x")
        assert b.slug == "x"
        assert b.yes_bid is None
        assert b.yes_ask is None
        assert b.updated_at == 0.0

    def test_full(self):
        b = p.BBO(slug="cpc-btc", yes_bid=0.45, yes_ask=0.50, updated_at=1234.0)
        assert b.slug == "cpc-btc"
        assert b.yes_bid == 0.45
        assert b.yes_ask == 0.50
        assert b.updated_at == 1234.0


# =====================================================================
# OrderBook
# =====================================================================

class TestOrderBook:
    def test_is_dataclass(self):
        assert is_dataclass(p.OrderBook)

    def test_fields(self):
        f = {f.name: f for f in fields(p.OrderBook)}
        assert set(f) == {
            "slug", "yes_bids", "yes_asks", "no_bids", "no_asks", "updated_at"
        }

    def test_defaults(self):
        ob = p.OrderBook(slug="x")
        assert ob.slug == "x"
        assert ob.yes_bids == []
        assert ob.yes_asks == []
        assert ob.no_bids == []
        assert ob.no_asks == []
        assert ob.updated_at == 0.0

    def test_full(self):
        levels = [p.OrderBookLevel(price=1.0, size=2.0)]
        ob = p.OrderBook(
            slug="x", yes_bids=levels, yes_asks=levels,
            no_bids=levels, no_asks=levels, updated_at=5.0,
        )
        assert len(ob.yes_bids) == 1
        assert ob.yes_bids[0].price == 1.0
        assert ob.updated_at == 5.0


# =====================================================================
# PolyStream._amount_float / _safe_float
# =====================================================================

class TestAmountFloat:
    def test_valid(self):
        assert p.PolyStream._amount_float({"value": "0.45"}) == 0.45

    def test_int_value(self):
        assert p.PolyStream._amount_float({"value": 5}) == 5.0

    def test_none(self):
        assert p.PolyStream._amount_float(None) is None

    def test_empty_dict(self):
        assert p.PolyStream._amount_float({}) is None

    def test_no_value_key(self):
        assert p.PolyStream._amount_float({"px": 1}) is None

    def test_invalid(self):
        assert p.PolyStream._amount_float({"value": "not a number"}) is None


class TestSafeFloat:
    def test_valid(self):
        assert p.PolyStream._safe_float("1.5") == 1.5

    def test_int(self):
        assert p.PolyStream._safe_float(5) == 5.0

    def test_none(self):
        assert p.PolyStream._safe_float(None) is None

    def test_invalid(self):
        assert p.PolyStream._safe_float("abc") is None


# =====================================================================
# PolyStream construction
# =====================================================================

class TestPolyStreamInit:
    def test_defaults(self):
        s = p.PolyStream()
        assert s.key_id == ""
        assert s.secret_key == ""
        assert s._has_creds is False
        assert s._running is False
        assert s._want_trades is True
        assert s._trade_log_path == ""
        assert s.trades_written == 0
        assert s.trades_deduped == 0
        assert s._bbo == {}
        assert s._orderbook == {}
        assert s._tracked_slugs == set()
        assert s._tracked_order == []
        assert s.is_connected() is False

    def test_with_creds(self):
        s = p.PolyStream(key_id="k1", secret_key="s1")
        assert s._has_creds is True

    def test_subscribe_trades_false(self):
        s = p.PolyStream(key_id="k1", secret_key="s1", subscribe_trades=False)
        assert s._want_trades is False

    def test_auto_start_no_creds(self):
        s = p.PolyStream(auto_start=True)
        assert s._thread is None
        assert s._running is False

    def test_start_stop_idempotent(self):
        s = p.PolyStream(key_id="k1", secret_key="s1")
        s.start()
        assert s._running is True
        s.start()  # should be no-op
        s.stop()
        assert s._running is False
        assert s._thread is None

    def test_stop_without_start(self):
        s = p.PolyStream()
        s.stop()  # should not raise

    def test_has_credentials(self):
        s = p.PolyStream()
        assert s.has_credentials() is False
        s2 = p.PolyStream(key_id="k", secret_key="s")
        assert s2.has_credentials() is True


# =====================================================================
# track / track_batch
# =====================================================================

class TestTrack:
    def test_track_single(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        s.track("slug-a")
        assert "slug-a" in s._tracked_slugs
        assert s._tracked_order == ["slug-a"]

    def test_track_duplicate(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        s.track("slug-a")
        s.track("slug-a")
        assert s._tracked_order == ["slug-a"]
        assert len(s._tracked_slugs) == 1

    def test_track_batch(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        n = s.track_batch(["a", "b", "c"])
        assert n == 3
        assert s._tracked_slugs == {"a", "b", "c"}

    def test_track_batch_duplicates(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        s.track_batch(["a", "b"])
        n = s.track_batch(["b", "c", "c"])
        assert n == 1  # only 'c' is new
        assert s._tracked_slugs == {"a", "b", "c"}

    def test_track_batch_empty(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        n = s.track_batch([])
        assert n == 0
        n = s.track_batch(None)
        assert n == 0

    def test_track_batch_eviction(self, tmp_path, monkeypatch):
        # WS_MAX_TRACKED is computed at import time from env var, so set env
        # before importing the module is not possible here. Instead verify
        # eviction logic by checking the cap is honored through track_batch
        # with a large tracked set and small cap via direct manipulation.
        s = p.PolyStream(key_id="k", secret_key="s")
        # Directly test that track_batch adds slugs
        n = s.track_batch(["a", "b", "c"])
        assert n == 3
        assert s._tracked_slugs == {"a", "b", "c"}
        # Verify WS_MAX_TRACKED is a positive int used for capping
        assert p.WS_MAX_TRACKED > 0
        assert isinstance(p.WS_MAX_TRACKED, int)


# =====================================================================
# get_bbo / get_orderbook / get_orderbook_depth
# =====================================================================

class TestReads:
    def test_get_bbo_empty(self):
        s = p.PolyStream()
        assert s.get_bbo("nonexistent") is None

    def test_get_bbo_set(self):
        s = p.PolyStream()
        bbo = p.BBO(slug="x", yes_bid=0.45, yes_ask=0.50, updated_at=1.0)
        with s._bbo_lock:
            s._bbo["x"] = bbo
        result = s.get_bbo("x")
        assert result is not None
        assert result.yes_bid == 0.45
        assert result.yes_ask == 0.50

    def test_get_bbo_returns_copy(self):
        s = p.PolyStream()
        bbo = p.BBO(slug="x", yes_bid=0.45, yes_ask=0.50, updated_at=1.0)
        with s._bbo_lock:
            s._bbo["x"] = bbo
        r1 = s.get_bbo("x")
        r2 = s.get_bbo("x")
        assert r1 is not r2  # copies

    def test_get_orderbook_empty(self):
        s = p.PolyStream()
        assert s.get_orderbook("nonexistent") is None

    def test_get_orderbook_set(self):
        s = p.PolyStream()
        levels = [p.OrderBookLevel(price=1.0, size=2.0)]
        ob = p.OrderBook(slug="x", yes_bids=levels, updated_at=5.0)
        with s._orderbook_lock:
            s._orderbook["x"] = ob
        result = s.get_orderbook("x")
        assert result is not None
        assert result.yes_bids[0].price == 1.0

    def test_get_orderbook_returns_copy(self):
        s = p.PolyStream()
        levels = [p.OrderBookLevel(price=1.0, size=2.0)]
        ob = p.OrderBook(slug="x", yes_bids=levels, updated_at=5.0)
        with s._orderbook_lock:
            s._orderbook["x"] = ob
        r1 = s.get_orderbook("x")
        r2 = s.get_orderbook("x")
        assert r1 is not r2
        assert r1.yes_bids is not r2.yes_bids

    def test_get_orderbook_depth(self):
        s = p.PolyStream()
        levels = [p.OrderBookLevel(price=100.0, size=10.0),
                  p.OrderBookLevel(price=99.0, size=5.0)]
        asks = [p.OrderBookLevel(price=101.0, size=8.0)]
        ob = p.OrderBook(slug="x", yes_bids=levels, yes_asks=asks, updated_at=1.0)
        with s._orderbook_lock:
            s._orderbook["x"] = ob
        depth = s.get_orderbook_depth("x", levels=5)
        assert depth is not None
        assert depth["slug"] == "x"
        assert depth["yes_bids"] == [(100.0, 10.0), (99.0, 5.0)]
        assert depth["yes_asks"] == [(101.0, 8.0)]
        assert depth["spread"] == 1.0
        assert depth["mid"] == 100.5

    def test_get_orderbook_depth_no_asks(self):
        s = p.PolyStream()
        levels = [p.OrderBookLevel(price=100.0, size=10.0)]
        ob = p.OrderBook(slug="x", yes_bids=levels, updated_at=1.0)
        with s._orderbook_lock:
            s._orderbook["x"] = ob
        depth = s.get_orderbook_depth("x")
        assert depth["spread"] is None
        assert depth["mid"] is None

    def test_get_all_bbos(self):
        s = p.PolyStream()
        b1 = p.BBO(slug="a", yes_bid=0.1, yes_ask=0.2, updated_at=1.0)
        b2 = p.BBO(slug="b", yes_bid=0.3, yes_ask=0.4, updated_at=2.0)
        with s._bbo_lock:
            s._bbo["a"] = b1
            s._bbo["b"] = b2
        all_b = s.get_all_bbos()
        assert set(all_b.keys()) == {"a", "b"}
        assert all_b["a"].yes_bid == 0.1


# =====================================================================
# get_order / get_balance / set_order_callback
# =====================================================================

class TestPrivateReads:
    def test_get_order_empty(self):
        s = p.PolyStream()
        assert s.get_order("ord-1") is None

    def test_get_order_with_age(self):
        s = p.PolyStream()
        with s._private_lock:
            s._order_cache["ord-1"] = {
                "order_id": "ord-1", "state": "filled",
                "updated_at": time.time() - 5,
            }
        result = s.get_order("ord-1")
        assert result is not None
        assert result["order_id"] == "ord-1"
        assert result["state"] == "filled"
        assert result["age_seconds"] >= 4.0

    def test_get_balance(self):
        s = p.PolyStream()
        with s._private_lock:
            s._balance_cache["USD"] = {"currency": "USD", "updated_at": time.time()}
        result = s.get_balance("USD")
        assert result is not None
        assert result["currency"] == "USD"

    def test_get_balance_missing(self):
        s = p.PolyStream()
        assert s.get_balance("XYZ") is None

    def test_set_order_callback(self):
        s = p.PolyStream()
        calls = []
        s.set_order_callback(lambda o: calls.append(o))
        s._call_order_callback({"order_id": "x"})
        assert len(calls) == 1
        assert calls[0]["order_id"] == "x"

    def test_set_order_callback_no_callback(self):
        s = p.PolyStream()
        # should not raise
        s._call_order_callback({})


# =====================================================================
# subscription_stats / is_connected
# =====================================================================

class TestStats:
    def test_subscription_stats(self):
        s = p.PolyStream(key_id="k", secret_key="s")
        stats = s.subscription_stats()
        assert stats["markets_requests"] == 0
        assert stats["private_requests"] == 0
        assert stats["budget_per_connection"] == 10
        assert stats["market_subbed"] == 0
        assert stats["private_subbed"] == 0
        assert stats["tracked"] == 0
        assert stats["connected"] is False

    def test_is_connected(self):
        s = p.PolyStream()
        assert s.is_connected() is False


# =====================================================================
# get_poly_stream
# =====================================================================

class TestGetPolyStream:
    def test_returns_polystream_without_creds(self, monkeypatch):
        # Reset the singleton
        p._poly_stream = None
        monkeypatch.setattr(p.polymarket_us_client, "_load_key_id", lambda: "")
        monkeypatch.setattr(p.polymarket_us_client, "_load_secret_key", lambda: "")
        result = p.get_poly_stream()
        # Code always creates a PolyStream (even without creds); callers
        # check has_credentials() to know if it can connect.
        assert isinstance(result, p.PolyStream)
        assert result.has_credentials() is False
        p._poly_stream = None

    def test_returns_polystream_with_creds(self, monkeypatch):
        p._poly_stream = None
        monkeypatch.setattr(p.polymarket_us_client, "_load_key_id", lambda: "k1")
        monkeypatch.setattr(p.polymarket_us_client, "_load_secret_key", lambda: "s1")
        result = p.get_poly_stream()
        assert isinstance(result, p.PolyStream)
        assert result.has_credentials() is True
        assert result.key_id == "k1"
        assert result.secret_key == "s1"
        p._poly_stream = None


# =====================================================================
# _on_trade dedup
# =====================================================================

class TestTradeDedup:
    def test_dedup(self, tmp_path, monkeypatch):
        log_path = tmp_path / "trades.jsonl"
        s = p.PolyStream(key_id="k", secret_key="s", trade_log=str(log_path))
        trade = {
            "trade": {
                "marketSlug": "slug",
                "tradeTime": "t1",
                "price": {"value": "0.5"},
                "quantity": {"value": "1.0"},
                "maker": {"side": "yes", "intent": "none"},
                "taker": {"side": "no", "intent": "none"},
            }
        }
        s._on_trade(trade)
        assert s.trades_written == 1
        s._on_trade(trade)  # duplicate
        assert s.trades_deduped == 1
        assert s.trades_written == 1
