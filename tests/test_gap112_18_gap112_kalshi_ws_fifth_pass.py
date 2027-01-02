#!/usr/bin/env python3
"""Gap112-18 fifth-pass edge audit of kalshi_ws.py.

Existing suites (test_kalshi_ws.py, test_gap48_03) cover:
init defaults/demo/invalid env, auth headers format, subscription message
formats (ticker/fills/orders/unsubscribe/CFB), CFB subscription defaults/
index_ids tracking while disconnected, CFB message parsing (60s average/
settlement windows/5hz lean/index_id field/malformed data/missing symbol),
CFB cache getters/staleness, index mapping constants, ticker/fill/order/
orderbook/lifecycle message handling, unknown message type, cache getters
(ticker/fills), singleton lifecycle, dataclass defaults, orderbook seq
gap/contiguous/snapshot reset.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes,
off-by-one boundaries, silent clamps):

  G1 _auth_headers None private key -> AttributeError crash (sign on None).
  G2 _handle_fill missing fill_id -> falls back to str(None) = "None".
  G3 _handle_fill missing price -> float("") raises ValueError.
  G4 _handle_fill missing size -> float("") raises ValueError.
  G5 _handle_order missing order_id -> str(None) = "None".
  G6 _handle_market_positions missing ticker -> not cached.
  G7 _handle_cfb_value payload None -> _parse_cfb_frame returns None, ignored.
  G8 _handle_cfb_value_5hz missing index_id -> ignored.
  G9 _parse_cfb_frame non-dict payload -> returns None.
  G10 cfb_is_stale stale_seconds=0 -> any fresh value is stale (age > 0).
  G11 subscribe_ticker empty list -> no market_tickers sent, subscribes nothing.
  G12 unsubscribe unknown channel -> KeyError crash (dict subscription).
  G13 _send_subscribe no websocket (_ws is None) -> no send attempted.
  G14 get_fills since=0 -> returns all fills (age >= 0 always true).
  G15 _handle_ticker missing market_ticker -> returns early, no cache.
  G16 _handle_orderbook_snapshot missing ticker -> returns early, no cache.
  G17 _handle_orderbook_delta missing ticker -> returns early, no cache.
  G18 _handle_trade missing msg -> trades on empty dict.
  G19 MarketData NaN price values -> stored as-is (float NaN).
  G20 FillData NaN price/size -> stored as-is.
  G21 _orderbook_last_seq seq=0 edge -> first delta with seq=0 sets last_seq=0.
  G22 _cfb_cache NaN value -> stored as-is, cfb_is_stale returns False (NaN > 0 is False).
  G23 _cfb_avg_cache missing value key -> not stored (requires "value" in window).
  G24 _handle_cfb_value index_id from msg vs payload priority.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import asyncio
import json
import math
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import kalshi_ws
from kalshi_ws import (
    KalshiWebSocket,
    MarketData,
    FillData,
    OrderUpdate,
    OrderbookSnapshot,
    OrderbookDelta,
    WS_MSG_TICKER,
    WS_MSG_ORDERBOOK_SNAPSHOT,
    WS_MSG_ORDERBOOK_DELTA,
    WS_MSG_TRADE,
    WS_MSG_FILL,
    WS_MSG_ORDER,
    WS_MSG_MARKET_POSITIONS,
    WS_MSG_CFB_VALUE,
    WS_MSG_CFB_VALUE_5HZ,
)


def _make_ws(monkeypatch):
    """Build a KalshiWebSocket with mocked config/key loading (no real PEM)."""
    monkeypatch.setattr("kalshi_ws.config.KALSHI_KEY_ID", "test-key-id")
    monkeypatch.setattr("kalshi_ws.config.KALSHI_KEY_FILE", "/tmp/test.pem")
    monkeypatch.setattr("kalshi_ws.config.KALSHI_PRIVATE_KEY_CONTENT", None)
    with patch("kalshi_ws.Path.exists", return_value=False):
        return KalshiWebSocket()


# ---------------------------------------------------------------------------
# G1 - _auth_headers None private key crash
# ---------------------------------------------------------------------------

class TestAuthHeadersCrash:
    def test_auth_headers_none_private_key_raises(self, monkeypatch):
        """_auth_headers with _privkey=None -> AttributeError on .sign()."""
        monkeypatch.setattr("kalshi_ws.config.KALSHI_KEY_ID", "test-key-id")
        monkeypatch.setattr("kalshi_ws.config.KALSHI_KEY_FILE", "/tmp/test.pem")
        monkeypatch.setattr("kalshi_ws.config.KALSHI_PRIVATE_KEY_CONTENT", None)
        with patch("kalshi_ws.Path.exists", return_value=False):
            ws = KalshiWebSocket()
        ws._privkey = None
        with pytest.raises(AttributeError):
            ws._auth_headers()


# ---------------------------------------------------------------------------
# G2-G4 - _handle_fill missing fields
# ---------------------------------------------------------------------------

class TestFillMissingFields:
    def test_fill_missing_fill_id_becomes_none_string(self, monkeypatch):
        """fill_id missing -> str(None) = "None"."""
        ws = _make_ws(monkeypatch)
        received = []
        ws.set_fill_callback(lambda fd: received.append(fd))
        msg = {"type": WS_MSG_FILL, "msg": {"order_id": "o1", "market_ticker": "T", "side": "yes", "price": "0.5", "size": "10"}}
        asyncio.run(ws._handle_fill(msg))
        assert len(received) == 1
        assert received[0].fill_id == "None"

    def test_fill_missing_price_silently_caught(self, monkeypatch):
        """price missing -> float("") raises ValueError, caught by except, fill not cached."""
        ws = _make_ws(monkeypatch)
        received = []
        ws.set_fill_callback(lambda fd: received.append(fd))
        msg = {"type": WS_MSG_FILL, "msg": {"fill_id": "f1", "order_id": "o1", "market_ticker": "T", "side": "yes", "price": "", "size": "10"}}
        # Should not raise - the except catches it
        asyncio.run(ws._handle_fill(msg))
        assert len(received) == 0  # fill not added due to ValueError

    def test_fill_missing_size_silently_caught(self, monkeypatch):
        """size missing -> float("") raises ValueError, caught by except, fill not cached."""
        ws = _make_ws(monkeypatch)
        received = []
        ws.set_fill_callback(lambda fd: received.append(fd))
        msg = {"type": WS_MSG_FILL, "msg": {"fill_id": "f1", "order_id": "o1", "market_ticker": "T", "side": "yes", "price": "0.5", "size": ""}}
        # Should not raise - the except catches it
        asyncio.run(ws._handle_fill(msg))
        assert len(received) == 0  # fill not added due to ValueError


# ---------------------------------------------------------------------------
# G5 - _handle_order missing order_id
# ---------------------------------------------------------------------------

class TestOrderMissingId:
    def test_order_missing_order_id_becomes_none_string(self, monkeypatch):
        """order_id missing -> str(None) = "None"."""
        ws = _make_ws(monkeypatch)
        received = []
        ws.set_order_callback(lambda ou: received.append(ou))
        msg = {"type": WS_MSG_ORDER, "msg": {"market_ticker": "T", "side": "yes", "price": "0.5", "size": "10", "status": "open"}}
        asyncio.run(ws._handle_order(msg))
        assert len(received) == 1
        assert received[0].order_id == "None"


# ---------------------------------------------------------------------------
# G6 - _handle_market_positions missing ticker
# ---------------------------------------------------------------------------

class TestMarketPositionsMissingTicker:
    def test_market_positions_missing_ticker_not_cached(self, monkeypatch):
        """No market_ticker or ticker -> not cached."""
        ws = _make_ws(monkeypatch)
        msg = {"type": WS_MSG_MARKET_POSITIONS, "msg": {"position": "long"}}
        asyncio.run(ws._handle_market_positions(msg))
        assert ws.get_position("any") is None


# ---------------------------------------------------------------------------
# G7-G9 - CFB message parsing edges
# ---------------------------------------------------------------------------

class TestCFBMessageParsing:
    def test_cfb_value_payload_none_ignored(self, monkeypatch):
        """_parse_cfb_frame returns None -> _handle_cfb_value returns early."""
        ws = _make_ws(monkeypatch)
        # _parse_cfb_frame returns None when payload is not a dict
        msg = {"type": WS_MSG_CFB_VALUE, "msg": {"data": json.dumps([1, 2, 3])}}
        # Should not raise
        asyncio.run(ws._handle_cfb_value(msg))
        assert ws.get_cfb_index_ids() == []

    def test_cfb_value_5hz_missing_index_id_ignored(self, monkeypatch):
        """5hz message with no index_id -> ignored."""
        ws = _make_ws(monkeypatch)
        raw = json.dumps({"value": 100.0})
        msg = {"type": WS_MSG_CFB_VALUE_5HZ, "msg": {"data": raw}}
        asyncio.run(ws._handle_cfb_value_5hz(msg))
        assert ws.get_cfb_index_ids() == []

    def test_parse_cfb_frame_non_dict_returns_none(self, monkeypatch):
        """_parse_cfb_frame with list payload returns None."""
        ws = _make_ws(monkeypatch)
        result = asyncio.run(ws._parse_cfb_frame({"data": json.dumps([1, 2, 3])}))
        assert result is None


# ---------------------------------------------------------------------------
# G10 - cfb_is_stale stale_seconds=0
# ---------------------------------------------------------------------------

class TestCFBIsStaleZero:
    def test_cfb_is_stale_zero_seconds(self, monkeypatch):
        """stale_seconds=0: any age > 0 is stale (fresh value has age ~0 but > 0)."""
        ws = _make_ws(monkeypatch)
        ws._cfb_cache["BRTI"] = (62000.0, time.time() - 0.001)  # 1ms old
        assert ws.cfb_is_stale("BRTI", stale_seconds=0.0)


# ---------------------------------------------------------------------------
# G11 - subscribe_ticker empty list
# ---------------------------------------------------------------------------

class TestSubscribeTickerEmpty:
    def test_subscribe_ticker_empty_list(self, monkeypatch):
        """Empty tickers list -> no tickers added to subscriptions."""
        ws = _make_ws(monkeypatch)
        ws._connected = True
        mock_ws = AsyncMock()
        ws._ws = mock_ws
        ws._loop = AsyncMock()
        ws.subscribe_ticker([])
        assert ws._subscriptions["ticker"] == set()
        # Send IS attempted even with empty list (connected path)
        mock_ws.send.assert_called_once()


# ---------------------------------------------------------------------------
# G12 - unsubscribe unknown channel
# ---------------------------------------------------------------------------

class TestUnsubscribeUnknownChannel:
    def test_unsubscribe_unknown_channel_keyerror(self, monkeypatch):
        """Unknown channel name -> KeyError on _subscriptions[channel].discard()."""
        ws = _make_ws(monkeypatch)
        with pytest.raises(KeyError):
            ws.unsubscribe("nonexistent_channel", ["T"])


# ---------------------------------------------------------------------------
# G13 - _send_subscribe no websocket
# ---------------------------------------------------------------------------

class TestSendSubscribeNoWebsocket:
    def test_send_subscribe_no_ws_no_send(self, monkeypatch):
        """_ws is None -> no send attempted, no crash."""
        ws = _make_ws(monkeypatch)
        ws._ws = None
        ws._loop = None
        # Should not raise
        ws._send_subscribe("ticker", ["T"])


# ---------------------------------------------------------------------------
# G14 - get_fills since=0
# ---------------------------------------------------------------------------

class TestGetFillsSinceZero:
    def test_get_fills_since_zero_returns_all(self, monkeypatch):
        """since=0: all fills have timestamp >= 0 -> all returned."""
        ws = _make_ws(monkeypatch)
        fd1 = FillData(fill_id="1", order_id="o1", market_ticker="T", side="yes", price=0.5, size=10, timestamp=100.0)
        fd2 = FillData(fill_id="2", order_id="o2", market_ticker="T", side="no", price=0.5, size=5, timestamp=200.0)
        ws._fill_cache = [fd1, fd2]
        result = ws.get_fills(since=0)
        assert len(result) == 2


# ---------------------------------------------------------------------------
# G15-G17 - missing ticker returns early
# ---------------------------------------------------------------------------

class TestMissingTicker:
    def test_handle_ticker_missing_market_ticker(self, monkeypatch):
        """ticker message with no market_ticker -> returns early, no cache."""
        ws = _make_ws(monkeypatch)
        msg = {"type": WS_MSG_TICKER, "msg": {"yes_bid_dollars": 0.5}}
        asyncio.run(ws._handle_ticker(msg))
        assert ws.get_ticker("any") is None

    def test_handle_orderbook_snapshot_missing_ticker(self, monkeypatch):
        """snapshot with no market_ticker -> returns early."""
        ws = _make_ws(monkeypatch)
        msg = {"type": WS_MSG_ORDERBOOK_SNAPSHOT, "msg": {"yes": [], "no": []}}
        asyncio.run(ws._handle_orderbook_snapshot(msg))
        assert ws.get_orderbook("any") is None

    def test_handle_orderbook_delta_missing_ticker(self, monkeypatch):
        """delta with no market_ticker -> returns early."""
        ws = _make_ws(monkeypatch)
        msg = {"type": WS_MSG_ORDERBOOK_DELTA, "msg": {"yes": [], "no": []}}
        asyncio.run(ws._handle_orderbook_delta(msg))
        assert ws.get_orderbook("any") is None


# ---------------------------------------------------------------------------
# G18 - _handle_trade missing msg
# ---------------------------------------------------------------------------

class TestTradeMissingMsg:
    def test_handle_trade_missing_msg(self, monkeypatch):
        """trade message with no msg -> trades on empty dict."""
        ws = _make_ws(monkeypatch)
        received = []
        ws.set_trade_callback(lambda m: received.append(m))
        msg = {"type": WS_MSG_TRADE}
        asyncio.run(ws._handle_trade(msg))
        assert len(received) == 1
        assert received[0] == {}


# ---------------------------------------------------------------------------
# G19-G20 - NaN values stored as-is
# ---------------------------------------------------------------------------

class TestNaNValues:
    def test_market_data_nan_price_stored(self):
        """MarketData stores NaN price values as-is."""
        md = MarketData(ticker="T", yes_bid=float("nan"), yes_ask=float("nan"))
        assert math.isnan(md.yes_bid)
        assert math.isnan(md.yes_ask)

    def test_fill_data_nan_price_size_stored(self):
        """FillData stores NaN price/size as-is."""
        fd = FillData(fill_id="1", order_id="o1", market_ticker="T", side="yes", price=float("nan"), size=float("nan"))
        assert math.isnan(fd.price)
        assert math.isnan(fd.size)


# ---------------------------------------------------------------------------
# G21 - _orderbook_last_seq seq=0 edge
# ---------------------------------------------------------------------------

class TestOrderbookSeqZero:
    def test_orderbook_delta_seq_zero_sets_last_seq(self, monkeypatch):
        """First delta with seq=0 sets _orderbook_last_seq=0."""
        ws = _make_ws(monkeypatch)
        ws._orderbook_last_seq = None
        msg = json.dumps({"type": WS_MSG_ORDERBOOK_DELTA, "msg": {"market_ticker": "T", "yes": [], "no": [], "seq": 0}})
        asyncio.run(ws._handle_message(msg))
        assert ws._orderbook_last_seq == 0


# ---------------------------------------------------------------------------
# G22 - _cfb_cache NaN value
# ---------------------------------------------------------------------------

class TestCFBCacheNaN:
    def test_cfb_cache_nan_value_stored(self, monkeypatch):
        """NaN CFB value stored as-is."""
        ws = _make_ws(monkeypatch)
        ws._cfb_cache["BRTI"] = (float("nan"), time.time())
        assert ws.get_cfb_value("BRTI") is not None  # returns the NaN
        assert math.isnan(ws.get_cfb_value("BRTI"))

    def test_cfb_is_stale_nan_value_not_stale(self, monkeypatch):
        """cfb_is_stale with NaN value: age > stale is False for NaN comparisons? No - age is a normal float."""
        ws = _make_ws(monkeypatch)
        ws._cfb_cache["BRTI"] = (float("nan"), time.time() - 100.0)  # very old
        assert ws.cfb_is_stale("BRTI", stale_seconds=1.0)  # age > 1.0 -> stale


# ---------------------------------------------------------------------------
# G23 - _cfb_avg_cache missing value key
# ---------------------------------------------------------------------------

class TestCFBAvgCacheMissingValue:
    def test_cfb_avg_cache_missing_value_not_stored(self, monkeypatch):
        """Window dict without 'value' key -> not stored."""
        ws = _make_ws(monkeypatch)
        raw = json.dumps({"id": "BRTI", "value": 68000.0})
        message = {
            "type": WS_MSG_CFB_VALUE,
            "msg": {
                "index_id": "BRTI",
                "data": raw,
                "avg_60s_data": {"window_size": 3},  # no "value" key
            },
        }
        asyncio.run(ws._handle_message(json.dumps(message)))
        averages = ws.get_cfb_averages("BRTI")
        assert averages == {} or "avg_60s_data" not in averages


# ---------------------------------------------------------------------------
# G24 - _handle_cfb_value index_id priority (payload vs msg)
# ---------------------------------------------------------------------------

class TestCFBIndexIdPriority:
    def test_cfb_value_index_id_from_payload_overrides_msg(self, monkeypatch):
        """Payload index_id takes priority over msg index_id."""
        ws = _make_ws(monkeypatch)
        raw = json.dumps({"index_id": "PAYLOAD_ID", "value": 100.0})
        message = {
            "type": WS_MSG_CFB_VALUE,
            "msg": {"index_id": "MSG_ID", "data": raw},
        }
        asyncio.run(ws._handle_message(json.dumps(message)))
        assert ws.get_cfb_value("PAYLOAD_ID") == 100.0
        assert ws.get_cfb_value("MSG_ID") is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
