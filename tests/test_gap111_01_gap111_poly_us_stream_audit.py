#!/usr/bin/env python3
"""GAP111-01: poly_us_stream fourth-pass edge audit.

DRY-only, in-process fixtures: no sockets, credentials, threads or services.
poly_us_stream.py (repo root) is tracked in HEAD and is not modified.

COVERAGE MAP (not duplicated):
- GAP108-13 third pass (895 lines): _ordered_slugs (strays sorted after
  insertion order, duplicates removed, string iterated charwise, tuple/
  generator inputs, falsy non-strings skipped, mixed str/int TypeError, cap
  eviction never evicts a current slug), _send_group/_subscribe_balance/
  _subscribe_slug happy paths and failures, _resubscribe, get_order/
  get_balance copies and ages, callback errors, all four handlers' happy and
  fallback paths, trade dedupe key/eviction/write failure/shape, stop/reopen,
  singleton, backoff reset.
- GAP64-22: constants/dataclasses, construction kwargs, start/stop idempotence,
  track/track_batch basics and eviction, get_bbo/get_orderbook copies and depth
  with default levels, get_order/get_balance basics, subscription_stats,
  is_connected, get_poly_stream, dedup.
- GAP48-05: order/position/balance update happy paths, null/zero quantities,
  execution id vs order id, overwrite, before/after fallbacks, non-string
  security id, non-dict nested "junk" (GAP48-05 xfails that as not-fatal
  today), _amount_float/_safe_float.
- GAP100-11 and test_poly_us_stream.py: recorder log/retry and the older stream
  basics (lite/full/trade handlers, depth summary, copies).

FILLED BY THIS FILE (every case was probed against the real module first):
1. get_orderbook_depth levels BVA: None returns ALL levels, not the default
   10 (12-level book: None -> 12, 10 -> 10); 0/False return empty level lists
   but still compute spread/mid from the full book; -1/-2 drop levels from the
   END (Python slice semantics, not the front); True means 1; non-int (2.5,
   "5") raises TypeError. No existing suite passes a non-default/negative/
   bool/None level count.
2. _subscribe_slug, the track() per-slug path, ignores both the per-connection
   budget and subscribe_trades: precapped (== WS_SUBS_PER_CONNECTION) it still
   sends all five requests and never increments _subs_spent, and a stream built
   with subscribe_trades=False still sends subscribe_trades. Characterization
   of the S-34 bypass on the per-slug path (the batched _send_group path
   does respect both).
3. _subscribe_new edges: markets_ws None returns BEFORE any private
   subscription (a private-only stream with no markets ws gets nothing);
   private_ws None with private=True still subscribes markets and skips
   private; already-subscribed slugs are filtered out of the batch and spend
   nothing (each missing batch is sent once per subscription type, so lite
   and full carry two identical batches).
4. _on_market_data with a non-list bids/offers (dict/str/int) raises
   AttributeError/TypeError instead of skipping; only missing/None keys are
   tolerated (GAP108-13). The exception type differs by input type.
5. _on_trade adds the dedupe key BEFORE opening/writing the tape, so a failed
   write (here: a directory in place of the tape path, which makes
   open(..., "a") raise IsADirectoryError and is swallowed) permanently
   suppresses the identical replay: trades_written stays 0 and the replay is
   counted deduped. Pinned as characterization, not fixed. The official SDK
   trade payload has no trade id, so the payload tuple is the only key.
6. track_batch accepts a truthy non-string slug (123) and tracks it; a later
   _ordered_slugs() on the mixed set raises TypeError from sorted(). The
   existing mixed-type test builds the set by hand; this goes through
   track_batch's missing type check.
7. _on_ws_close clears _connected and leaves every cache intact;
   _on_ws_error only logs and leaves all caches/state intact (returns None).
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import poly_us_stream as m
from poly_us_stream import PolyStream


def _stream(**kwargs):
    return PolyStream(key_id="k", secret_key="s", **kwargs)


class _FakeWS:
    """Records subscribe calls; every subscription method returns None."""

    def __init__(self):
        self.calls = []

    def _record(self, kind, *args):
        self.calls.append((kind, args))

    async def subscribe_market_data_lite(self, req_id, slugs):
        self._record("lite", req_id, slugs)

    async def subscribe_market_data(self, req_id, slugs):
        self._record("full", req_id, slugs)

    async def subscribe_trades(self, req_id, slugs):
        self._record("trades", req_id, slugs)

    async def subscribe_orders(self, req_id, slugs):
        self._record("orders", req_id, slugs)

    async def subscribe_positions(self, req_id, slugs):
        self._record("positions", req_id, slugs)

    async def subscribe_account_balance(self, req_id):
        self._record("balance", req_id)

    def kinds(self):
        return [c[0] for c in self.calls]

    def batches(self):
        return [c[1][1] for c in self.calls if len(c[1]) > 1]


def _depth_stream(n_bids=12, n_asks=12):
    s = _stream()
    bids = [m.OrderBookLevel(price=100 - i, size=1) for i in range(n_bids)]
    asks = [m.OrderBookLevel(price=101 + i, size=1) for i in range(n_asks)]
    s._orderbook["S"] = m.OrderBook(slug="S", yes_bids=bids, yes_asks=asks)
    return s


def _new_stream(markets_ws, private_ws, market_subbed=("S1",),
                private_subbed=("S1",)):
    s = _stream()
    s._markets_ws = markets_ws
    s._private_ws = private_ws
    s._market_subbed = set(market_subbed)
    s._private_subbed = set(private_subbed)
    s._subs_spent = {"markets": 0, "private": 0}
    return s


def _trade_msg():
    return {"trade": {"marketSlug": "S", "tradeTime": 1000,
                     "price": {"value": "50"}, "quantity": {"value": "3"},
                     "maker": {"side": "YES", "intent": "buy"},
                     "taker": {"side": "NO", "intent": "sell"}}}


# --- 1. get_orderbook_depth levels BVA --------------------------------------


def test_get_orderbook_depth_none_returns_all_levels_not_default_ten():
    s = _depth_stream(12, 12)
    assert len(s.get_orderbook_depth("S", None)["yes_bids"]) == 12
    assert len(s.get_orderbook_depth("S", None)["yes_asks"]) == 12
    # The default is 10, so explicit None is NOT the default.
    assert len(s.get_orderbook_depth("S", 10)["yes_bids"]) == 10
    assert len(s.get_orderbook_depth("S", 10)["yes_asks"]) == 10


def test_get_orderbook_depth_zero_levels_give_empty_lists_but_full_book_spread_mid():
    s = _depth_stream(3, 2)
    for lvl in (0, False):
        d = s.get_orderbook_depth("S", lvl)
        assert d["yes_bids"] == []
        assert d["yes_asks"] == []
        # spread/mid use the full book, not the (empty) level lists.
        assert d["spread"] == 1
        assert d["mid"] == 100.5


def test_get_orderbook_depth_negative_levels_drops_from_the_end():
    s = _depth_stream(5, 5)
    d = s.get_orderbook_depth("S", -1)
    assert len(d["yes_bids"]) == 4
    assert d["yes_bids"][-1][0] == 97        # 100..97; the 96 level dropped
    assert len(d["yes_asks"]) == 4
    assert d["yes_asks"][-1][0] == 104       # 101..104; the 105 ask dropped


def test_get_orderbook_depth_bool_levels_coerce_as_ints():
    s = _depth_stream(3, 2)
    assert len(s.get_orderbook_depth("S", True)["yes_bids"]) == 1
    assert len(s.get_orderbook_depth("S", False)["yes_bids"]) == 0


@pytest.mark.parametrize("levels", [2.5, "5"])
def test_get_orderbook_depth_non_integer_levels_raise_type_error(levels):
    s = _depth_stream(3, 2)
    with pytest.raises(TypeError, match="slice indices"):
        s.get_orderbook_depth("S", levels)


# --- 2/3. per-slug and batch subscription edges -----------------------------


def test_subscribe_slug_still_sends_trades_when_want_trades_false():
    s = _stream(subscribe_trades=False)
    s._markets_ws = _FakeWS()
    s._private_ws = _FakeWS()
    asyncio.run(s._subscribe_slug("S"))
    assert s._markets_ws.kinds() == ["lite", "full", "trades"]
    assert s._private_ws.kinds() == ["orders", "positions"]


def test_subscribe_slug_ignores_precapped_budget_and_never_spends_it():
    s = _stream()
    s._markets_ws = _FakeWS()
    s._private_ws = _FakeWS()
    s._subs_spent = {"markets": m.WS_SUBS_PER_CONNECTION,
                     "private": m.WS_SUBS_PER_CONNECTION}
    asyncio.run(s._subscribe_slug("S"))
    assert len(s._markets_ws.calls) == 3
    assert len(s._private_ws.calls) == 2
    # The per-slug path neither checks nor updates the budget.
    assert s._subs_spent == {"markets": m.WS_SUBS_PER_CONNECTION,
                            "private": m.WS_SUBS_PER_CONNECTION}


def test_subscribe_new_markets_ws_none_returns_before_private():
    s = _new_stream(None, _FakeWS(), private_subbed=())
    assert asyncio.run(s._subscribe_new(["S1", "S2"], False)) is None
    # The early return skips the private channel too: a private-only stream
    # with no markets ws gets no private subscription.
    assert s._private_ws.calls == []
    assert s._subs_spent == {"markets": 0, "private": 0}


def test_subscribe_new_private_ws_none_still_subscribes_markets():
    s = _new_stream(_FakeWS(), None, market_subbed=(), private_subbed=())
    asyncio.run(s._subscribe_new(["S1", "S2"], True))
    assert s._markets_ws.kinds() == ["lite", "full"]
    assert s._markets_ws.batches() == [["S1", "S2"], ["S1", "S2"]]
    assert s._subs_spent == {"markets": 2, "private": 0}


def test_subscribe_new_filters_already_subscribed_and_spends_only_missing():
    s = _new_stream(_FakeWS(), _FakeWS(),
                    market_subbed=("S1",), private_subbed=("S1",))
    asyncio.run(s._subscribe_new(["S1", "S2"], True))
    assert s._markets_ws.batches() == [["S2"], ["S2"]]
    assert s._private_ws.batches() == [["S2"], ["S2"]]
    assert s._subs_spent == {"markets": 2, "private": 2}


# --- 4. non-list bids/offers ----------------------------------------------


@pytest.mark.parametrize("bids,offers,exc", [
    ({"a": 1}, [], AttributeError),
    ("abc", [], AttributeError),
    (5, [], TypeError),
    ([], {"a": 1}, AttributeError),
])
def test_on_market_data_non_list_bids_or_offers_raise(bids, offers, exc):
    s = _stream()
    with pytest.raises(exc):
        s._on_market_data({"marketData": {"marketSlug": "S",
                                         "bids": bids, "offers": offers}})


# --- 5. trade dedupe key is committed before the write ---------------------


def test_on_trade_failed_write_permanently_dedups_the_replay(tmp_path):
    # A directory in place of the tape path makes open(..., "a") raise
    # IsADirectoryError, which the handler swallows. The key is added before
    # the write, so the identical replay is deduped and the tape stays empty:
    # the feed is never retried for that trade.
    tape = tmp_path / "tape.jsonl"
    tape.mkdir()
    s = _stream(trade_log=str(tape))
    s._on_trade(_trade_msg())
    assert s.trades_written == 0
    assert s.trades_deduped == 0
    s._on_trade(_trade_msg())
    assert s.trades_written == 0
    assert s.trades_deduped == 1


# --- 6/7. track_batch type check and ws control handlers --------------------


def test_track_batch_accepts_truthy_non_string_and_poisons_ordering():
    s = _stream()
    assert s.track_batch([123, "A"]) == 2
    assert s._tracked_slugs == {123, "A"}
    with pytest.raises(TypeError, match="not supported between instances"):
        s._ordered_slugs()


def test_on_ws_close_clears_connected_and_error_leaves_caches_intact():
    s = _stream()
    s._connected.set()
    s._bbo["S"] = m.BBO(slug="S", yes_bid=0.4, yes_ask=0.6, updated_at=1.0)
    s._on_ws_close()
    assert s.is_connected() is False
    assert s.get_bbo("S").yes_bid == 0.4
    assert s._on_ws_error("boom") is None
    assert s.get_bbo("S").yes_ask == 0.6