#!/usr/bin/env python3
"""GAP113-60: DRY deep edge audit of kalshi_ws.py (root module).

Prior coverage is substantial and is NOT duplicated here:
- tests/test_kalshi_ws.py (45 tests): init defaults/demo/invalid env, auth
  headers format, subscription message formats, CFB subscription defaults/
  index_ids tracking while disconnected, CFB message parsing (60s average/
  settlement windows/5hz lean/index_id field/malformed data/missing symbol),
  CFB cache getters/staleness, index mapping constants, ticker/fill/order/
  orderbook/lifecycle message handling, unknown message type, cache getters,
  singleton lifecycle, dataclass defaults, orderbook seq gap/contiguous/
  snapshot reset.
- tests/test_gap48_03_gap48_kalshi_ws_parse.py (4 tests): malformed JSON,
  ticker parse, orderbook snapshot, delta gap.
- tests/test_gap112_18_gap112_kalshi_ws_fifth_pass.py (25 tests): auth
  headers None key, missing fill/order fields, empty subscribe, unknown
  channel KeyError, send without ws, get_fills since=0, missing market_ticker,
  trade missing msg, NaN stored, seq-zero sets last_seq, CFB nan/avg, etc.

This file pins only edges those suites left open. Every test is a
characterization of CURRENT behavior (test-only task, no production edits):

  P1  CFB main value uses a falsy `or` chain (current/value/price), so a
      legitimate index value of 0.0 is silently dropped in BOTH
      _handle_cfb_value and _handle_cfb_value_5hz, while the avg_60s window
      uses key presence ("value" in window) and DOES store 0.0. Asymmetric
      handling of zero within one message.
  P2  get_cfb_averages returns a SHALLOW copy: mutating a nested window dict
      in the returned object propagates back into the cache.
  P3  subscribe_ticker(None) and unsubscribe(channel, None) are unguarded and
      raise TypeError (no iterable) instead of being no-ops.
  P4  A "symbol" carried only in msg (not in the parsed payload) is never
      consulted: index_id stays None and the value is not cached, even though
      the payload path checks payload.get("symbol").
  P5  _handle_fill with no "msg" key at all caches a FillData with
      market_ticker=None and fill_id/order_id coerced to "None" (silent
      bad-data ingestion rather than an early return).
  P6  _handle_order with no "msg" key caches an OrderUpdate under the key
      "None", colliding with any other missing-id order.
  P7  _handle_market_positions with no ticker does not cache and does not
      invoke the callback (early return) -- pinned as the documented contract.
  P8  _handle_orderbook_snapshot stores yes_levels/no_levels as None when the
      wire sends null, instead of normalising to [].
  P9  _handle_cfb_value with a JSON string that decodes to a non-dict
      (e.g. "42") makes _parse_cfb_frame return None -> handler ignores it,
      no cache, no crash.
  P10 get_cfb_with_age clamps a future receive_ts to age 0.0 via max(0.0, ...),
      so a clock-skewed (future) index reports as perfectly fresh.

Fixtures build a KalshiWebSocket with mocked config/key loading (no real PEM,
no network). ASCII-only, compile-clean.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import kalshi_ws
from kalshi_ws import (
    KalshiWebSocket,
    WS_MSG_CFB_VALUE,
    WS_MSG_CFB_VALUE_5HZ,
    WS_MSG_ORDERBOOK_SNAPSHOT,
    WS_MSG_FILL,
    WS_MSG_ORDER,
    WS_MSG_MARKET_POSITIONS,
)


def _make_ws(monkeypatch):
    with patch("kalshi_ws.config.KALSHI_KEY_ID", "test-key-id"), \
         patch("kalshi_ws.config.KALSHI_KEY_FILE", "/tmp/test.pem"), \
         patch("kalshi_ws.config.KALSHI_PRIVATE_KEY_CONTENT", None), \
         patch("kalshi_ws.Path.exists", return_value=False):
        return KalshiWebSocket()


# ---------------------------------------------------------------------------
# P1: falsy `or` chain drops a legitimate 0.0 index value
# ---------------------------------------------------------------------------

def test_p1_cfb_main_value_zero_dropped_but_avg_zero_stored(monkeypatch):
    ws = _make_ws(monkeypatch)
    # main value 0.0 is dropped (falsy or chain)
    asyncio.run(ws._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {"index_id": "BRTI", "data": json.dumps({"value": 0.0})},
    }))
    assert ws.get_cfb_value("BRTI") is None

    # 5hz path has the same defect
    ws2 = _make_ws(monkeypatch)
    asyncio.run(ws2._handle_cfb_value_5hz({
        "type": WS_MSG_CFB_VALUE_5HZ,
        "msg": {"index_id": "BRTI", "data": json.dumps({"value": 0.0})},
    }))
    assert ws2.get_cfb_value("BRTI") is None

    # by contrast the avg_60s window uses key presence and stores 0.0
    ws3 = _make_ws(monkeypatch)
    asyncio.run(ws3._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {
            "index_id": "BRTI",
            "data": json.dumps({"value": 1.0}),
            "avg_60s_data": {"value": 0.0, "window_size": 3},
        },
    }))
    assert ws3.get_cfb_averages("BRTI")["avg_60s_data"]["value"] == 0.0

    # a non-zero value is still stored (sanity)
    ws4 = _make_ws(monkeypatch)
    asyncio.run(ws4._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {"index_id": "BRTI", "data": json.dumps({"value": 42.0})},
    }))
    assert ws4.get_cfb_value("BRTI") == 42.0


# ---------------------------------------------------------------------------
# P2: get_cfb_averages is a shallow copy
# ---------------------------------------------------------------------------

def test_p2_get_cfb_averages_shallow_copy_propagates_nested_mutation(monkeypatch):
    ws = _make_ws(monkeypatch)
    ws._cfb_avg_cache["BRTI"] = {"avg_60s_data": {"value": 1.0, "received_ts": time.time()}}
    snapshot = ws.get_cfb_averages("BRTI")
    snapshot["avg_60s_data"]["value"] = 999.0
    # nested mutation leaks back into the cache (shallow copy)
    assert ws.get_cfb_averages("BRTI")["avg_60s_data"]["value"] == 999.0


# ---------------------------------------------------------------------------
# P3: subscribe_ticker(None) / unsubscribe(channel, None) are unguarded
# ---------------------------------------------------------------------------

def test_p3_none_iterables_raise_typeerror(monkeypatch):
    ws = _make_ws(monkeypatch)
    with pytest.raises(TypeError):
        ws.subscribe_ticker(None)
    with pytest.raises(TypeError):
        ws.unsubscribe("ticker", None)


# ---------------------------------------------------------------------------
# P4: symbol carried only in msg is never consulted
# ---------------------------------------------------------------------------

def test_p4_msg_level_symbol_not_consulted(monkeypatch):
    ws = _make_ws(monkeypatch)
    asyncio.run(ws._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {"symbol": "SYM", "data": json.dumps({"value": 7.0})},
    }))
    # payload has no index_id/symbol and msg.symbol is not checked, so nothing cached
    assert ws.get_cfb_value("SYM") is None
    assert ws.get_cfb_index_ids() == []

    # contrast: symbol in the payload IS consulted
    ws2 = _make_ws(monkeypatch)
    asyncio.run(ws2._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {"data": json.dumps({"symbol": "SYM2", "value": 7.0})},
    }))
    assert ws2.get_cfb_value("SYM2") == 7.0


# ---------------------------------------------------------------------------
# P5: _handle_fill with no "msg" caches a FillData with None ticker
# ---------------------------------------------------------------------------

def test_p5_handle_fill_without_msg_caches_none_ticker(monkeypatch):
    ws = _make_ws(monkeypatch)
    asyncio.run(ws._handle_fill({"type": WS_MSG_FILL}))
    assert len(ws._fill_cache) == 1
    fd = ws._fill_cache[-1]
    assert fd.market_ticker is None
    assert fd.fill_id == "None"
    assert fd.order_id == "None"


# ---------------------------------------------------------------------------
# P6: _handle_order with no "msg" caches under the key "None"
# ---------------------------------------------------------------------------

def test_p6_handle_order_without_msg_cached_under_none(monkeypatch):
    ws = _make_ws(monkeypatch)
    asyncio.run(ws._handle_order({"type": WS_MSG_ORDER}))
    assert ws.get_order("None") is not None
    # a second missing-id order overwrites the first (key collision)
    ws2 = _make_ws(monkeypatch)
    asyncio.run(ws2._handle_order({"type": WS_MSG_ORDER}))
    asyncio.run(ws2._handle_order({"type": WS_MSG_ORDER}))
    assert len(ws2.get_orders()) == 1


# ---------------------------------------------------------------------------
# P7: _handle_market_positions with no ticker: not cached, callback not called
# ---------------------------------------------------------------------------

def test_p7_market_positions_without_ticker_not_cached_no_callback(monkeypatch):
    ws = _make_ws(monkeypatch)
    calls = []
    ws.set_market_positions_callback(lambda m: calls.append(m))
    asyncio.run(ws._handle_market_positions({"type": WS_MSG_MARKET_POSITIONS, "msg": {"position": "long"}}))
    assert ws.get_position("any") is None
    assert calls == []


# ---------------------------------------------------------------------------
# P8: _handle_orderbook_snapshot stores None levels as None (not [])
# ---------------------------------------------------------------------------

def test_p8_orderbook_snapshot_null_levels_stored_as_none(monkeypatch):
    ws = _make_ws(monkeypatch)
    asyncio.run(ws._handle_orderbook_snapshot({
        "type": WS_MSG_ORDERBOOK_SNAPSHOT,
        "msg": {"market_ticker": "T", "yes": None, "no": None},
    }))
    snap = ws.get_orderbook("T")
    assert snap is not None
    assert snap.yes_levels is None
    assert snap.no_levels is None


# ---------------------------------------------------------------------------
# P9: _handle_cfb_value with a non-dict JSON payload is ignored
# ---------------------------------------------------------------------------

def test_p9_cfb_value_non_dict_payload_ignored(monkeypatch):
    ws = _make_ws(monkeypatch)
    asyncio.run(ws._handle_cfb_value({
        "type": WS_MSG_CFB_VALUE,
        "msg": {"index_id": "BRTI", "data": "42"},
    }))
    assert ws.get_cfb_value("BRTI") is None
    assert ws.get_cfb_index_ids() == []


# ---------------------------------------------------------------------------
# P10: get_cfb_with_age clamps a future receive_ts to 0.0
# ---------------------------------------------------------------------------

def test_p10_get_cfb_with_age_clamps_future_timestamp(monkeypatch):
    ws = _make_ws(monkeypatch)
    ws._cfb_cache["BRTI"] = (100.0, time.time() + 1000.0)
    value, age = ws.get_cfb_with_age("BRTI")
    assert value == 100.0
    assert age == 0.0
