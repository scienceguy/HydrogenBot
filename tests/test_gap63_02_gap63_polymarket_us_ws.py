#!/usr/bin/env python3
"""GAP63-02: Unit tests for polymarket_us_ws.py (public symbols not yet covered).

Focus: MarketDataLite, TradeData, AccountBalanceUpdate, PolymarketUSWebSocket,
get_default_ws, start_default_ws.

Covers:
  * dataclass shapes/defaults (lite trade, balance; timestamp default_factory)
  * __init__: keyword-only, credential precedence (explicit > config > env > BW),
    environment URL fallback (unknown env -> production), timers, empty caches
  * _load_credentials: explicit, env, BW mirror, RuntimeError when all missing
  * subscribe message construction: market/private types, uuid requestId,
    marketSlugs suppressed for ["*"] and empty, unknown channel warning/no send
  * subscribe_* state + connected guard (no send when not connected)
  * cache getters: lite/market/order/position, get_trades(since) and copy
    semantics, get_orders copy, get_balance last-match-or-None
  * handlers: market_data / market_data_lite / trade (1000 cap), order
    snapshot/update + _process_order (dict vs scalar amounts), position
    snapshot/update, balance snapshot/update (1000 cap), missing-slug no-ops,
    malformed private messages pinned as observed (sentinel entries)
  * _handle_rfq_event: no-op (logs only)
  * start/stop with fake threads (names/daemon, no double-start, stop joins
    and resets connected flags), is_connected combinations
  * get_default_ws singleton/construct, start_default_ws subscribe behavior,
    stop_default_ws reset

Pure/mocked fixtures, no live network/keys/services. DRY-only, ASCII,
compile-clean.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polymarket_us_ws as w  # noqa: E402
import config  # noqa: E402
import polymarket_us_client  # noqa: E402


def _ws(**kwargs):
    return w.PolymarketUSWebSocket(**kwargs)


def _patch_send(monkeypatch):
    """Run captured coroutines inline so FakeWS.send records the messages.

    Returns the list of coroutines handed to run_coroutine_threadsafe.
    """
    invocations = []

    def fake(coro, loop):
        invocations.append(coro)
        try:
            asyncio.new_event_loop().run_until_complete(coro)
        except Exception:
            coro.close()

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", fake)
    return invocations


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)


def _markets_ready(ws, monkeypatch):
    inv = _patch_send(monkeypatch)
    ws._markets_ws = FakeWS()
    ws._markets_loop = object()
    ws._markets_connected = True
    return ws._markets_ws, inv


def _private_ready(ws, monkeypatch):
    inv = _patch_send(monkeypatch)
    ws._private_ws = FakeWS()
    ws._private_loop = object()
    ws._private_connected = True
    return ws._private_ws, inv


def _sub(msg):
    return msg["subscribe"]


# --- dataclasses -----------------------------------------------------------

def test_market_data_lite_defaults_and_types():
    d = w.MarketDataLite("sl-1")
    assert d.market_slug == "sl-1"
    assert d.best_bid is None and d.best_ask is None and d.last_trade_px is None
    assert isinstance(d.timestamp, float)
    assert abs(d.timestamp - time.time()) < 5


def test_market_data_lite_values():
    d = w.MarketDataLite("sl-2", best_bid=0.1, best_ask=0.2, last_trade_px=0.15)
    assert (d.best_bid, d.best_ask, d.last_trade_px) == (0.1, 0.2, 0.15)


def test_trade_data_fields():
    d = w.TradeData("sl-3", 0.5, 3.0, "2027-01-01T00:00:00Z", "maker", "taker")
    assert (d.market_slug, d.price, d.quantity, d.trade_time) == (
        "sl-3", 0.5, 3.0, "2027-01-01T00:00:00Z")
    assert (d.maker_side, d.taker_side) == ("maker", "taker")
    assert isinstance(d.timestamp, float)


def test_account_balance_update_defaults_and_values():
    d = w.AccountBalanceUpdate("USD")
    assert d.before is None and d.after is None
    assert d.description == "" and d.update_time is None
    assert isinstance(d.timestamp, float)
    full = w.AccountBalanceUpdate(
        "EUR", before=1.0, after=2.0, description="deposit",
        update_time="2027-01-01T00:00:00Z")
    assert (full.currency, full.before, full.after) == ("EUR", 1.0, 2.0)
    assert full.description == "deposit"
    assert full.update_time == "2027-01-01T00:00:00Z"


# --- __init__ ---------------------------------------------------------------

def test_init_defaults_and_state(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "cfg-kid", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "cfg-sec", raising=False)
    ws = _ws()
    assert ws.key_id == "cfg-kid" and ws.secret_key == "cfg-sec"
    assert ws.environment == "production"
    assert ws.ws_base_url == w.WS_URLS["production"]
    assert ws._ping_interval == 20.0
    assert ws._reconnect_backoff == 5.0
    assert ws._max_reconnect_backoff == 60.0
    assert ws._market_subscriptions == {
        "market_data": set(), "market_data_lite": set(), "trade": set()}
    assert ws._private_subscriptions == {
        "order": set(), "position": set(),
        "account_balance": set(), "rfq": set()}
    assert ws._market_data_cache == {} and ws._trade_cache == []
    assert ws.is_connected() is False
    assert ws.is_markets_connected() is False
    assert ws.is_private_connected() is False


def test_init_explicit_credentials_override_config(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "cfg-kid", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "cfg-sec", raising=False)
    ws = _ws(key_id="k", secret_key="s")
    assert (ws.key_id, ws.secret_key) == ("k", "s")


def test_init_empty_string_falls_back_to_config(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "cfg-kid", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "cfg-sec", raising=False)
    ws = _ws(key_id="", secret_key="")
    assert (ws.key_id, ws.secret_key) == ("cfg-kid", "cfg-sec")


def test_init_environment_urls(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "k", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "s", raising=False)
    assert _ws(environment="demo").ws_base_url == w.WS_URLS["demo"]
    # unknown environment falls back to production
    assert _ws(environment="staging").ws_base_url == w.WS_URLS["production"]


def test_init_custom_timers(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "k", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "s", raising=False)
    ws = _ws(ping_interval=1.5, reconnect_backoff=2.0, max_reconnect_backoff=30.0)
    assert (ws._ping_interval, ws._reconnect_backoff,
            ws._max_reconnect_backoff) == (1.5, 2.0, 30.0)


# --- _load_credentials ------------------------------------------------------

def test_load_credentials_explicit(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "", raising=False)
    monkeypatch.delenv("POLYMARKET_KEY_ID", raising=False)
    monkeypatch.delenv("POLYMARKET_SECRET_KEY", raising=False)
    ws = _ws(key_id="ek", secret_key="es")
    assert ws._load_credentials() == ("ek", "es")


def test_load_credentials_env_fallback(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "", raising=False)
    monkeypatch.setenv("POLYMARKET_KEY_ID", "env-kid")
    monkeypatch.setenv("POLYMARKET_SECRET_KEY", "env-sec")
    ws = _ws()  # config empty -> env
    assert ws._load_credentials() == ("env-kid", "env-sec")


def test_load_credentials_bw_fallback(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "", raising=False)
    monkeypatch.delenv("POLYMARKET_KEY_ID", raising=False)
    monkeypatch.delenv("POLYMARKET_SECRET_KEY", raising=False)
    monkeypatch.setattr(polymarket_us_client, "_load_key_id", lambda: "bw-kid")
    monkeypatch.setattr(polymarket_us_client, "_load_secret_key", lambda: "bw-sec")
    ws = _ws()
    assert ws._load_credentials() == ("bw-kid", "bw-sec")


def test_load_credentials_raises_when_all_missing(monkeypatch):
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "", raising=False)
    monkeypatch.delenv("POLYMARKET_KEY_ID", raising=False)
    monkeypatch.delenv("POLYMARKET_SECRET_KEY", raising=False)
    monkeypatch.setattr(polymarket_us_client, "_load_key_id", lambda: None)
    monkeypatch.setattr(polymarket_us_client, "_load_secret_key", lambda: "")
    ws = _ws()
    with pytest.raises(RuntimeError, match="credentials not found"):
        ws._load_credentials()


# --- subscribe construction -------------------------------------------------

def test_subscribe_market_data_message(monkeypatch):
    ws = _ws()
    fake, inv = _markets_ready(ws, monkeypatch)
    ws.subscribe_market_data(["a", "b"])
    assert ws._market_subscriptions["market_data"] == {"a", "b"}
    assert len(inv) == 1 and len(fake.sent) == 1
    sub = _sub(fake.sent[0])
    assert sub["subscriptionType"] == w.SUB_MARKET_DATA
    assert sub["marketSlugs"] == ["a", "b"]
    assert isinstance(sub["requestId"], str) and sub["requestId"]


def test_subscribe_market_data_lite_and_trades_types(monkeypatch):
    ws = _ws()
    fake, inv = _markets_ready(ws, monkeypatch)
    ws.subscribe_market_data_lite(["l"])
    ws.subscribe_trades(["t"])
    assert [s["subscriptionType"] for s in (_sub(m) for m in fake.sent)] == [
        w.SUB_MARKET_DATA_LITE, w.SUB_TRADE]
    assert fake.sent[0]["subscribe"]["marketSlugs"] == ["l"]
    assert fake.sent[1]["subscribe"]["marketSlugs"] == ["t"]


def test_subscribe_private_order_star_omits_market_slugs(monkeypatch):
    ws = _ws()
    fake, inv = _private_ready(ws, monkeypatch)
    ws.subscribe_orders()
    assert ws._private_subscriptions["order"] == {"*"}
    assert len(inv) == 1
    assert "marketSlugs" not in _sub(fake.sent[0])
    assert _sub(fake.sent[0])["subscriptionType"] == w.SUB_ORDER


def test_subscribe_private_with_slugs_includes_market_slugs(monkeypatch):
    ws = _ws()
    fake, inv = _private_ready(ws, monkeypatch)
    ws.subscribe_orders(["x", "y"])
    assert ws._private_subscriptions["order"] == {"x", "y"}
    assert len(inv) == 1
    assert _sub(fake.sent[0])["marketSlugs"] == ["x", "y"]


def test_subscribe_all_private_channels(monkeypatch):
    ws = _ws()
    fake, inv = _private_ready(ws, monkeypatch)
    ws.subscribe_positions()
    ws.subscribe_account_balance()
    ws.subscribe_rfq()
    assert ws._private_subscriptions["position"] == {"*"}
    assert ws._private_subscriptions["account_balance"] == {"*"}
    assert ws._private_subscriptions["rfq"] == {"*"}
    assert len(inv) == 3
    assert [s["subscriptionType"] for s in (_sub(m) for m in fake.sent)] == [
        w.SUB_POSITION, w.SUB_ACCOUNT_BALANCE, w.SUB_RFQ]
    assert all("marketSlugs" not in s for s in (_sub(m) for m in fake.sent))


def test_subscribe_not_connected_sends_nothing(monkeypatch):
    ws = _ws()
    inv = _patch_send(monkeypatch)
    ws._markets_ws = FakeWS()
    ws._markets_loop = object()
    ws._markets_connected = False
    ws.subscribe_market_data(["a"])
    ws._private_ws = FakeWS()
    ws._private_loop = object()
    ws._private_connected = False
    ws.subscribe_orders()
    assert inv == []
    assert ws._market_subscriptions["market_data"] == {"a"}
    assert ws._private_subscriptions["order"] == {"*"}


def test_unknown_subscribe_channel_no_send(monkeypatch):
    ws = _ws()
    fake, inv = _markets_ready(ws, monkeypatch)
    pfake, pinv = _private_ready(ws, monkeypatch)
    ws._send_subscribe_markets("bogus", ["a"])
    ws._send_subscribe_private("bogus", ["a"])
    assert inv == [] and pinv == []
    assert fake.sent == [] and pfake.sent == []


def test_private_empty_slugs_omit_market_slugs(monkeypatch):
    ws = _ws()
    fake, inv = _private_ready(ws, monkeypatch)
    ws._send_subscribe_private("order", [])
    assert len(inv) == 1
    assert "marketSlugs" not in _sub(fake.sent[0])


# --- cache getters ----------------------------------------------------------

def test_cache_getters_hit_and_miss():
    ws = _ws()
    md = w.MarketDataLite("m1", best_bid=0.1)
    ws._market_data_lite_cache["m1"] = md
    assert ws.get_market_data_lite("m1") is md
    assert ws.get_market_data_lite("nope") is None
    assert ws.get_market_data("nope") is None
    assert ws.get_order("nope") is None
    assert ws.get_position("nope") is None
    assert ws.get_balance("USD") is None
    assert ws.get_orders() == []
    assert ws.get_trades() == []


def test_get_trades_since_and_copy():
    ws = _ws()
    for i in range(3):
        t = w.TradeData(f"m{i}", 1.0, 1.0, "t", "maker", "taker")
        t.timestamp = float(i)
        ws._trade_cache.append(t)
    assert len(ws.get_trades()) == 3
    assert [t.market_slug for t in ws.get_trades(since=1.0)] == ["m1", "m2"]
    copied = ws.get_trades()
    copied.append("junk")
    assert len(ws._trade_cache) == 3  # copy semantics


def test_get_orders_copy_and_get_balance_last_match():
    ws = _ws()
    o1 = w.OrderUpdate("o1", "m", "buy", 1.0, 2.0, "open")
    o2 = w.OrderUpdate("o2", "m", "sell", 3.0, 4.0, "filled")
    ws._order_cache["o1"] = o1
    ws._order_cache["o2"] = o2
    assert ws.get_order("o1") is o1
    orders = ws.get_orders()
    assert {o.order_id for o in orders} == {"o1", "o2"}
    orders.append("junk")
    assert len(ws._order_cache) == 2
    # NOTE: assigned as a list directly - the constructor inits _balance_cache
    # as {} (dict) and _process_balance's .append fails on it (see
    # test_balance_cache_init_is_dict_defect); the getter logic is what's tested here.
    ws._balance_cache = [
        w.AccountBalanceUpdate("USD", after=1.0),
        w.AccountBalanceUpdate("EUR", after=2.0),
        w.AccountBalanceUpdate("USD", after=3.0),
    ]
    assert ws.get_balance("USD").after == 3.0  # last match
    assert ws.get_balance("EUR").after == 2.0
    assert ws.get_balance("GBP") is None


# --- markets handlers -------------------------------------------------------

def test_handle_market_data_caches_and_calls_back():
    ws = _ws()
    seen = []
    ws.set_market_data_callback(seen.append)
    msg = {"marketData": {"marketSlug": "m1", "bids": [{"px": 0.1, "qty": "5"}],
                         "offers": [], "state": "active", "stats": {"x": 1},
                         "transactTime": "t1"}}
    ws._handle_market_data(msg)
    cached = ws.get_market_data("m1")
    assert cached is not None
    assert cached.bids == [{"px": 0.1, "qty": "5"}]
    assert cached.stats == {"x": 1} and cached.transact_time == "t1"
    assert seen == [cached]


def test_handle_market_data_missing_slug_noop():
    ws = _ws()
    seen = []
    ws.set_market_data_callback(seen.append)
    ws._handle_market_data({"marketData": {"bids": []}})
    assert ws.get_market_data("") is None
    assert seen == []


def test_handle_market_data_callback_error_swallowed():
    ws = _ws()

    def boom(_data):
        raise RuntimeError("callback boom")

    ws.set_market_data_callback(boom)
    ws._handle_market_data({"marketData": {"marketSlug": "m1"}})
    assert ws.get_market_data("m1") is not None  # cache still written


def test_handle_market_data_lite_floats_and_none():
    ws = _ws()
    ws._handle_market_data_lite({"marketDataLite": {
        "marketSlug": "m1", "bestBid": "0.3", "bestAsk": None,
        "lastTradePx": "0.25"}})
    d = ws.get_market_data_lite("m1")
    assert d.best_bid == 0.3 and isinstance(d.best_bid, float)
    assert d.best_ask is None and d.last_trade_px == 0.25


def test_handle_market_data_lite_missing_slug_noop():
    ws = _ws()
    ws._handle_market_data_lite({"marketDataLite": {"bestBid": 1}})
    assert ws.get_market_data_lite("") is None


def test_handle_trade_appends_and_parses_sides():
    ws = _ws()
    seen = []
    ws.set_trade_callback(seen.append)
    msg = {"trade": {"marketSlug": "m1", "price": "0.4", "quantity": "7",
                     "tradeTime": "tt",
                     "maker": {"side": "buy"}, "taker": {"side": "sell"}}}
    ws._handle_trade(msg)
    assert len(ws._trade_cache) == 1
    t = ws._trade_cache[0]
    assert (t.price, t.quantity) == (0.4, 7.0)
    assert (t.maker_side, t.taker_side) == ("buy", "sell")
    assert seen == [t]


def test_handle_trade_defaults_and_missing_slug_noop():
    ws = _ws()
    ws._handle_trade({"trade": {"marketSlug": "m1"}})
    t = ws._trade_cache[0]
    assert (t.price, t.quantity) == (0.0, 0.0)
    assert (t.maker_side, t.taker_side) == ("", "")
    before = len(ws._trade_cache)
    ws._handle_trade({"trade": {}})
    assert len(ws._trade_cache) == before


def test_handle_trade_caps_at_1000():
    ws = _ws()
    for i in range(1001):
        ws._handle_trade({"trade": {"marketSlug": "m", "price": "1",
                                   "quantity": str(i + 1)}})
    assert len(ws._trade_cache) == 1000
    assert ws._trade_cache[0].quantity == 2.0  # oldest dropped


# --- private handlers -------------------------------------------------------

def _order(**over):
    o = {"id": "o1", "marketSlug": "m1", "side": "buy",
         "price": {"value": "0.25"}, "quantity": "3",
         "status": "filled", "filledQuantity": {"value": "3"}}
    o.update(over)
    return o


def test_handle_order_snapshot_both_key_shapes():
    ws = _ws()
    seen = []
    ws.set_order_callback(seen.append)
    ws._handle_order_snapshot({"orderSubscriptionSnapshot": {"orders": [_order()]}})
    ws._handle_order_snapshot({"ordersSnapshot": {"orders": [_order(id="o2")]}})
    assert set(ws._order_cache) == {"o1", "o2"}
    assert seen[0].price == 0.25 and seen[0].filled_size == 3.0
    assert seen[1].order_id == "o2"


def test_handle_order_update_execution():
    ws = _ws()
    ws._handle_order_update({"orderSubscriptionUpdate": {
        "execution": _order(id="o9", status="open")}})
    assert ws.get_order("o9").status == "open"


def test_handle_order_update_legacy_key():
    ws = _ws()
    ws._handle_order_update({"orderUpdate": {"execution": _order(id="o10")}})
    assert ws.get_order("o10") is not None


def test_process_order_scalar_amounts_and_minimal():
    ws = _ws()
    ws._process_order({"id": "o1", "marketSlug": "m", "side": "sell",
                       "price": 0.5, "quantity": 2,
                       "status": "open", "filledQuantity": 1})
    d = ws.get_order("o1")
    assert (d.price, d.size, d.filled_size) == (0.5, 2.0, 1.0)
    # minimal dict -> defaults, pinned observed behavior
    ws._process_order({})
    minimal = ws.get_order("")
    assert (minimal.market_slug, minimal.side, minimal.status) == ("", "", "")
    assert (minimal.price, minimal.size, minimal.filled_size) == (0.0, 0.0, 0.0)


def test_handle_position_snapshot_dict():
    ws = _ws()
    seen = []
    ws.set_position_callback(seen.append)
    msg = {"positionSubscriptionSnapshot": {"positions": {
        "m1": {"size": {"value": "2"}, "avgPrice": {"value": "0.75"}},
        "m2": {"size": "1", "avgPrice": "0.5"},
    }}}
    ws._handle_position_snapshot(msg)
    assert set(ws._position_cache) == {"m1", "m2"}
    assert ws.get_position("m1").size == 2.0
    assert ws.get_position("m2").avg_price == 0.5
    assert len(seen) == 2


def test_handle_position_update_after_position_and_missing():
    ws = _ws()
    ws._handle_position_update({"positionSubscriptionUpdate": {
        "afterPosition": {"marketSlug": "m1",
                          "size": {"value": "4"}, "avgPrice": {"value": "0.6"}}}})
    assert ws.get_position("m1").size == 4.0
    # missing afterPosition -> no market slug -> no-op, pinned observed
    before = len(ws._position_cache)
    ws._handle_position_update({"positionUpdate": {}})
    assert len(ws._position_cache) == before


def test_handle_balance_snapshot_and_update():
    ws = _ws()
    ws._balance_cache = []  # workaround: constructor inits {} (dict); see defect test
    seen = []
    ws.set_balance_callback(seen.append)
    ws._handle_balance_snapshot({"accountBalancesSnapshot": {"balances": [
        {"currency": "USD", "currentBalance": {"value": "10.5"}},
        {"currency": "EUR", "currentBalance": "2"},
    ]}})
    assert ws.get_balance("USD").after == 10.5
    assert ws.get_balance("EUR").after == 2.0
    ws._handle_balance_update({"accountBalancesUpdate": {
        "balanceChange": {"afterBalance": {
            "currency": "USD", "currentBalance": {"value": "11"}}}}})
    assert ws.get_balance("USD").after == 11.0
    assert len(seen) == 3


def test_handle_balance_update_missing_after_balance_quirk():
    # pinned observed: missing afterBalance processes {} -> a zero/empty
    # sentinel balance is appended rather than ignored
    ws = _ws()
    ws._balance_cache = []  # see defect test: constructor inits {} (dict)
    before = len(ws._balance_cache)
    ws._handle_balance_update({"accountBalanceUpdate": {}})
    assert len(ws._balance_cache) == before + 1
    sentinel = ws._balance_cache[-1]
    assert sentinel.currency == "" and sentinel.after == 0.0


def test_handle_order_update_missing_execution_quirk():
    # pinned observed: missing "execution" processes {} -> sentinel "" order
    ws = _ws()
    before = len(ws._order_cache)
    ws._handle_order_update({})
    assert len(ws._order_cache) == before + 1
    assert ws.get_order("") is not None


def test_handle_rfq_event_is_noop():
    ws = _ws()
    before = (len(ws._trade_cache), len(ws._order_cache),
              len(ws._position_cache), len(ws._balance_cache))
    ws._handle_rfq_event({"anything": 1})
    after = (len(ws._trade_cache), len(ws._order_cache),
             len(ws._position_cache), len(ws._balance_cache))
    assert before == after


def test_balance_cache_init_is_dict_defect():
    # PRODUCTION DEFECT (reported, not fixed - DRY-only audit): _balance_cache
    # is initialized as {} (dict) though annotated List[AccountBalanceUpdate]
    # and appended to in _process_balance, so every balance update raises
    # AttributeError inside the handler's try/except and is swallowed:
    # balances never reach the cache and get_balance() always returns None.
    ws = _ws()
    assert isinstance(ws._balance_cache, dict)
    ws._handle_balance_snapshot({"accountBalancesSnapshot": {"balances": [
        {"currency": "USD", "currentBalance": {"value": "10"}}]}})
    assert isinstance(ws._balance_cache, dict)
    assert ws.get_balance("USD") is None


# --- connection state -------------------------------------------------------

def test_is_connected_combinations():
    ws = _ws()
    assert ws.is_connected() is False
    ws._markets_connected = True
    assert ws.is_connected() is False  # private still down
    ws._private_connected = True
    assert ws.is_connected() is True
    ws._markets_connected = False
    assert ws.is_connected() is False
    assert ws.is_markets_connected() is False
    assert ws.is_private_connected() is True


# --- start/stop with fake threads -------------------------------------------

class FakeThread:
    created = []

    def __init__(self, target, daemon=False, name=None):
        self.target = target
        self.daemon = daemon
        self.name = name
        self.alive = False
        self.joined = []
        FakeThread.created.append(self)

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.joined.append(timeout)


def test_start_creates_two_daemon_threads(monkeypatch):
    FakeThread.created = []
    monkeypatch.setattr(w.threading, "Thread", FakeThread)
    ws = _ws()
    ws.start()
    assert len(FakeThread.created) == 2
    names = {t.name for t in FakeThread.created}
    assert names == {"PolyUSWS-Markets", "PolyUSWS-Private"}
    assert all(t.daemon is True for t in FakeThread.created)
    funcs = {t.target.__func__.__name__ for t in FakeThread.created}
    assert funcs == {"_run_markets_loop", "_run_private_loop"}


def test_start_does_not_double_start(monkeypatch):
    FakeThread.created = []
    monkeypatch.setattr(w.threading, "Thread", FakeThread)
    ws = _ws()
    ws.start()
    first = list(FakeThread.created)
    ws.start()  # both alive now
    assert FakeThread.created == first


def test_stop_sets_event_joins_and_resets(monkeypatch):
    FakeThread.created = []
    monkeypatch.setattr(w.threading, "Thread", FakeThread)
    ws = _ws()
    ws.start()
    ws._markets_connected = True
    ws._private_connected = True
    ws._connected = True
    ws.stop(timeout=3.0)
    assert ws._stop_event.is_set()
    assert all(t.joined == [3.0] for t in FakeThread.created)
    assert ws.is_connected() is False
    assert ws.is_markets_connected() is False
    assert ws.is_private_connected() is False


# --- module-level default client --------------------------------------------

class FakeDefault:
    instances = []

    def __init__(self, *a, **k):
        self.started = False
        self.stopped = False
        self.subs = []
        FakeDefault.instances.append(self)

    def start(self):
        self.started = True

    def subscribe_market_data_lite(self, slugs):
        self.subs.append(("lite", list(slugs)))

    def subscribe_trades(self, slugs):
        self.subs.append(("trades", list(slugs)))

    def stop(self):
        self.stopped = True


def test_get_default_ws_singleton(monkeypatch):
    monkeypatch.setattr(w, "_default_ws", None)
    monkeypatch.setattr(w, "PolymarketUSWebSocket", FakeDefault)
    first = w.get_default_ws()
    second = w.get_default_ws()
    assert first is second
    assert isinstance(first, FakeDefault)
    monkeypatch.setattr(w, "_default_ws", None)


def test_get_default_ws_returns_cached_instance(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(w, "_default_ws", sentinel)
    assert w.get_default_ws() is sentinel


def test_start_default_ws_subscribes_when_slugs(monkeypatch):
    FakeDefault.instances = []
    monkeypatch.setattr(w, "_default_ws", None)
    monkeypatch.setattr(w, "PolymarketUSWebSocket", FakeDefault)
    w.start_default_ws(["m1", "m2"])
    ws = FakeDefault.instances[0]
    assert ws.started is True
    assert ws.subs == [("lite", ["m1", "m2"]), ("trades", ["m1", "m2"])]
    monkeypatch.setattr(w, "_default_ws", None)


def test_start_default_ws_without_slugs_only_starts(monkeypatch):
    FakeDefault.instances = []
    monkeypatch.setattr(w, "_default_ws", None)
    monkeypatch.setattr(w, "PolymarketUSWebSocket", FakeDefault)
    w.start_default_ws()
    ws = FakeDefault.instances[0]
    assert ws.started is True
    assert ws.subs == []


def test_stop_default_ws_resets_global(monkeypatch):
    FakeDefault.instances = []
    monkeypatch.setattr(w, "_default_ws", None)
    monkeypatch.setattr(w, "PolymarketUSWebSocket", FakeDefault)
    w.start_default_ws(["m"])
    ws = FakeDefault.instances[0]
    w.stop_default_ws()
    assert ws.stopped is True
    assert w._default_ws is None
    # idempotent when already None
    w.stop_default_ws()
