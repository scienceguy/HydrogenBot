#!/usr/bin/env python3
"""GAP108-13 third-pass edge audit of poly_us_stream.py.

DRY-only, pure/mocked fixtures: in-memory caches and fake websocket
recorders, tmp files for the trade tape. No live network, keys or services.
No production edits.

Filled gaps (tests/test_poly_us_stream.py, tests/test_gap64_22_gap64_poly_us_stream.py
and tests/test_s34_batched_subscription.py leave these open):
1. _ordered_slugs: duplicates in _tracked_order removed, strays present in
   _tracked_slugs but not _tracked_order appended sorted, empty input.
2. track_batch: a string is iterated character-wise (finding, no string guard);
   tuple/generator inputs; non-string items (None/int) are tracked while ""
   is skipped; mixed str/int makes _ordered_slugs raise TypeError; exact
   WS_MAX_TRACKED eviction keeps the newest caller slug and preserves order;
   empty-string/duplicate no-op counts.
3. _send_group: None ws and empty slug lists are no-ops; already-capped
   connection spends nothing; a failure on the first channel stops before
   spending the second and leaves the books untouched; a failure on the second
   channel keeps the first channel's request/subscription and stops.
4. _subscribe_balance: None ws and precapped are no-ops; a raising subscribe
   is swallowed without spending the budget; success spends exactly one and
   uses a "stream-balance-" request id.
5. _subscribe_slug: both websockets present -> exactly five requests in the
   fixed order lite/full/trades/orders/positions with one-slug batches and a
   "stream-single" id; either websocket missing -> no requests at all.
6. _resubscribe: zero tracked slugs -> balance only; private budget exhausted
   -> no orders/positions/balance; per-channel budgets are independent
   (markets capped still subscribes private + balance).
7. get_order/get_balance: missing "updated_at" (KeyError for orders, huge age
   for balances because the default is 0), future timestamps give negative
   age, returned dicts are copies, and get_balance() defaults to USD.
8. set_order_callback/_call_order_callback: a raising callback is swallowed,
   None disables, and the callback receives the latest cached entry with
   updated_at.
9. _on_order_update: missing order id or execution order -> no cache/callback;
   an integer order id is stored under its string form so get_order(7) misses
   and get_order("7") hits (finding, inconsistent key type); execution without
   id yields execution_id None.
10. _on_position_update: falls back to beforePosition's securityId but caches
    the EMPTY after payload (finding, before quantities lost); both missing ->
    no cache; the input after dict is not mutated; overwrite works.
11. _on_balance_update: missing/empty currency or missing balanceChange -> no
    cache; overwrite works; the input dict is not mutated.
12. _on_market_data_lite: missing/empty marketDataLite -> no BBO; missing/None
    side -> that side None; non-numeric "NaN"/"inf" pass through (finding);
    empty slug ignored; replacement updates values.
13. _on_market_data: missing bids/offers keys -> empty book plus a BBO with
    None sides (not a None BBO); invalid levels (bad px, missing qty/px,
    None px) are skipped; empty levels -> BBO None/None; unsorted input is
    sorted and BBO uses the extremes; a missing slug does not clobber the
    existing book; explicit null bids raises TypeError (finding).
14. _amount_float/_safe_float: None/empty-string/list values -> None, bool
    True -> 1.0, non-dict string "value" -> None (subscript guarded).
15. _on_trade: missing trade/slug is a no-op; partial price/qty writes Nones;
    missing maker/taker writes Nones; swapped sides are a different dedupe
    key and are written twice; the 200k cap eviction through the handler
    re-emits the evicted old print on replay (finding); a write failure
    (path is a directory) is swallowed with zero writes; the record schema
    is exactly nine keys.
16. get_orderbook copy: the list is copied but OrderBookLevel objects are
    shared, so mutating a returned level leaks into the cache (finding).
17. Lifecycle: stop twice is safe; _on_trade after stop reopens and appends
    to the tape (finding).
18. get_poly_stream: singleton reuse (second call does not rebuild) and
    construction kwargs (subscribe_trades=False, POLY_US_TRADE_LOG trade_log,
    loaded key/secret), with an empty trade_log when the env var is unset.
19. _ws_reconnect_loop: exponential backoff 1s, 2s on repeated failures,
    _connected cleared, and backoff reset to the base 1s after a success
   (the next failure sleeps 1s, not 2s).
20. get_orderbook_depth levels bounds: 0 returns empty level lists while
   spread/mid still use the full book, a negative level drops the tail,
   and None/oversized mean the full book (existing GAP64-22 covers the
   default, no-asks and oversized=5 but not 0/negative/None).

Characterization tests pin current unguarded behavior for malformed inputs and
non-finite values; they are findings, not fixes.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import poly_us_stream as p


def _stream(**kwargs):
    kwargs.setdefault("key_id", "kid")
    kwargs.setdefault("secret_key", "secret")
    return p.PolyStream(**kwargs)


def _book_message(slug, bids, offers):
    return {"marketData": {"marketSlug": slug, "bids": bids, "offers": offers}}


def _level(price, qty):
    return {"px": {"value": str(price)}, "qty": str(qty)}


class _Recorder:
    """Fake websocket: records (kind, req_id, slugs) per subscribe call."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    async def _maybe_fail(self, kind):
        if self.fail == kind:
            raise RuntimeError(f"{kind}-fail")

    async def subscribe_market_data_lite(self, req_id, slugs):
        await self._maybe_fail("lite")
        self.calls.append(("lite", req_id, list(slugs)))

    async def subscribe_market_data(self, req_id, slugs):
        await self._maybe_fail("full")
        self.calls.append(("full", req_id, list(slugs)))

    async def subscribe_trades(self, req_id, slugs):
        await self._maybe_fail("trades")
        self.calls.append(("trades", req_id, list(slugs)))

    async def subscribe_orders(self, req_id, slugs):
        await self._maybe_fail("orders")
        self.calls.append(("orders", req_id, list(slugs)))

    async def subscribe_positions(self, req_id, slugs):
        await self._maybe_fail("positions")
        self.calls.append(("positions", req_id, list(slugs)))

    async def subscribe_account_balance(self, req_id):
        await self._maybe_fail("balance")
        self.calls.append(("balance", req_id, []))

    def kinds(self):
        return [c[0] for c in self.calls]


def _connected_stream(ws=None, private_ws=None, **kwargs):
    s = _stream(**kwargs)
    s._running = True
    s._connected.set()
    s._loop = None
    s._markets_ws = ws if ws is not None else _Recorder()
    s._private_ws = private_ws if private_ws is not None else _Recorder()
    return s


@pytest.fixture
def stream():
    s = _stream()
    yield s
    s._loop = None


# ---------------------------------------------------------------------------
# 1. _ordered_slugs: insertion order, duplicates, strays
# ---------------------------------------------------------------------------


class TestOrderedSlugs:
    def test_strays_sorted_after_insertion_order(self):
        s = _stream()
        with s._tracked_slugs_lock:
            s._tracked_slugs.update({"b", "a", "c"})
            s._tracked_order.extend(["c", "c", "a"])
        assert s._ordered_slugs() == ["c", "a", "b"]

    def test_empty(self):
        assert _stream()._ordered_slugs() == []

    def test_duplicates_in_order_removed(self):
        s = _stream()
        with s._tracked_slugs_lock:
            s._tracked_slugs.update({"x", "y"})
            s._tracked_order.extend(["x", "x", "y"])
        assert s._ordered_slugs() == ["x", "y"]


# ---------------------------------------------------------------------------
# 2. track_batch edge inputs and cap
# ---------------------------------------------------------------------------


class TestTrackBatchEdges:
    def test_string_is_iterated_characterwise(self):
        # Finding: no string guard, so a bare slug string tracks its characters.
        s = _stream()
        assert s.track_batch("abc") == 3
        assert s._tracked_slugs == {"a", "b", "c"}
        assert s._tracked_order == ["a", "b", "c"]

    def test_tuple_and_generator_inputs(self):
        s = _stream()
        assert s.track_batch(("a", "b")) == 2
        assert s.track_batch(x for x in ["c", "d"]) == 2
        assert s._tracked_order == ["a", "b", "c", "d"]

    def test_non_string_items_tracked_but_falsy_skipped(self):
        s = _stream()
        assert s.track_batch([None, 5, "", "a"]) == 2
        assert None not in s._tracked_slugs
        assert "" not in s._tracked_slugs
        assert 5 in s._tracked_slugs
        assert "a" in s._tracked_slugs
        assert s._tracked_order == [5, "a"]

    def test_mixed_str_int_ordered_slugs_raises_type_error(self):
        # Finding: sorted() over mixed str/int keys raises TypeError.
        s = _stream()
        s.track_batch([None, 5, "a"])
        with pytest.raises(TypeError):
            s._ordered_slugs()

    def test_exact_cap_evicts_oldest_but_never_current(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p, "WS_MAX_TRACKED", 3)
        s.track_batch(["a", "b", "c"])
        assert s.track_batch(["keep"]) == 1
        assert s._tracked_slugs == {"b", "c", "keep"}
        assert s._tracked_order == ["b", "c", "keep"]

    def test_empty_string_and_duplicates_add_nothing(self):
        s = _stream()
        s.track_batch(["a"])
        assert s.track_batch(["a", "", "a"]) == 0
        assert s._tracked_order == ["a"]


# ---------------------------------------------------------------------------
# 3. _send_group / _subscribe_balance / _subscribe_slug / _resubscribe
# ---------------------------------------------------------------------------


class TestSendGroupEdges:
    def test_none_websocket_is_noop(self):
        assert asyncio.run(_stream()._send_group(None, "markets", ("lite", "full"), ["a"])) is None

    def test_empty_slug_list_spends_nothing(self):
        s = _stream()
        ws = _Recorder()
        asyncio.run(s._send_group(ws, "markets", ("lite", "full"), []))
        assert ws.calls == []
        assert s._subs_spent["markets"] == 0

    def test_precapped_connection_spends_nothing(self):
        s = _stream()
        s._subs_spent["markets"] = p.WS_SUBS_PER_CONNECTION
        ws = _Recorder()
        asyncio.run(s._send_group(ws, "markets", ("lite", "full"), ["a"]))
        assert ws.calls == []
        assert s._subs_spent["markets"] == p.WS_SUBS_PER_CONNECTION

    def test_first_channel_failure_stops_before_second(self):
        s = _stream()
        ws = _Recorder(fail="lite")
        asyncio.run(s._send_group(ws, "markets", ("lite", "full"), ["a", "b"]))
        assert ws.calls == []
        assert s._subs_spent["markets"] == 0
        assert s._market_subbed == set()

    def test_second_channel_failure_keeps_first_channel_progress(self):
        s = _stream()
        ws = _Recorder(fail="full")
        asyncio.run(s._send_group(ws, "markets", ("lite", "full"), ["a", "b"]))
        assert ws.kinds() == ["lite"]
        assert s._subs_spent["markets"] == 1
        assert s._market_subbed == {"a", "b"}


class TestSubscribeBalanceEdges:
    def test_none_websocket_is_noop(self):
        assert asyncio.run(_stream()._subscribe_balance(None)) is None

    def test_precapped_does_not_call(self):
        s = _stream()
        s._subs_spent["private"] = p.WS_SUBS_PER_CONNECTION
        ws = _Recorder()
        asyncio.run(s._subscribe_balance(ws))
        assert ws.calls == []

    def test_subscribe_exception_is_swallowed_and_not_spent(self):
        s = _stream()
        ws = _Recorder(fail="balance")
        # The fake raises before recording, so the observable is the budget.
        assert asyncio.run(s._subscribe_balance(ws)) is None
        assert ws.calls == []
        assert s._subs_spent["private"] == 0

    def test_success_spends_one_with_balance_request_id(self):
        s = _stream()
        ws = _Recorder()
        asyncio.run(s._subscribe_balance(ws))
        assert s._subs_spent["private"] == 1
        assert ws.kinds() == ["balance"]
        assert ws.calls[0][1].startswith("stream-balance-")


class TestSubscribeSlugEdges:
    def test_five_requests_in_fixed_order(self):
        s = _connected_stream()
        asyncio.run(s._subscribe_slug("slug-x"))
        assert s._markets_ws.kinds() == ["lite", "full", "trades"]
        assert s._private_ws.kinds() == ["orders", "positions"]
        for ws in (s._markets_ws, s._private_ws):
            for kind, req_id, slugs in ws.calls:
                assert len(slugs) == 1
                assert slugs == ["slug-x"]
                assert req_id.startswith("stream-single")

    def test_missing_private_websocket_makes_no_requests(self):
        s = _connected_stream()
        s._private_ws = None
        asyncio.run(s._subscribe_slug("slug-x"))
        assert s._markets_ws.calls == []

    def test_missing_markets_websocket_makes_no_requests(self):
        s = _connected_stream()
        s._markets_ws = None
        asyncio.run(s._subscribe_slug("slug-x"))
        assert s._private_ws.calls == []


class TestResubscribeEdges:
    def test_zero_slugs_balance_only(self):
        s = _connected_stream()
        asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
        assert s._markets_ws.calls == []
        assert s._private_ws.kinds() == ["balance"]

    def test_private_budget_exhausted_skips_private_and_balance(self):
        s = _connected_stream()
        s._subs_spent["private"] = p.WS_SUBS_PER_CONNECTION
        s.track_batch(["a", "b"])
        asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
        assert s._private_ws.calls == []
        assert s._subs_spent["private"] == p.WS_SUBS_PER_CONNECTION

    def test_markets_capped_but_private_still_subscribed(self):
        s = _connected_stream()
        s._subs_spent["markets"] = p.WS_SUBS_PER_CONNECTION
        s.track_batch(["a", "b"])
        asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
        assert s._markets_ws.calls == []
        assert s._private_ws.kinds() == ["orders", "positions", "balance"]


# ---------------------------------------------------------------------------
# 7. get_order / get_balance edges
# ---------------------------------------------------------------------------


class TestPrivateReadEdges:
    def test_get_order_missing_updated_at_raises_key_error(self):
        s = _stream()
        with s._private_lock:
            s._order_cache["x"] = {"order_id": "x"}
        # Finding: the read assumes updated_at; a partial entry raises KeyError.
        with pytest.raises(KeyError):
            s.get_order("x")

    def test_get_order_copy_does_not_mutate_cache(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p.time, "time", lambda: 1000.0)
        with s._private_lock:
            s._order_cache["c"] = {"order_id": "c", "updated_at": 995.0}
        result = s.get_order("c")
        assert result is not s._order_cache["c"]
        assert result["age_seconds"] == 5.0
        assert "age_seconds" not in s._order_cache["c"]

    def test_get_order_future_timestamp_negative_age(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p.time, "time", lambda: 1000.0)
        with s._private_lock:
            s._order_cache["f"] = {"order_id": "f", "updated_at": 2000.0}
        assert s.get_order("f")["age_seconds"] == -1000.0

    def test_get_balance_missing_updated_at_uses_epoch_zero(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p.time, "time", lambda: 1000.0)
        with s._private_lock:
            s._balance_cache["USD"] = {"currency": "USD"}
        # Finding: the default is 0, so the age is ~now, not 0.
        assert s.get_balance("USD")["age_seconds"] == 1000.0

    def test_get_balance_default_currency_and_copy(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p.time, "time", lambda: 1000.0)
        with s._private_lock:
            s._balance_cache["USD"] = {"currency": "USD", "currentBalance": "USD",
                                       "updated_at": 998.0}
        result = s.get_balance()
        assert result is not s._balance_cache["USD"]
        assert result["age_seconds"] == 2.0
        result["currentBalance"] = "mutated"
        assert s._balance_cache["USD"]["currentBalance"] == "USD"

    def test_get_balance_empty_currency_direct_cache(self):
        s = _stream()
        with s._private_lock:
            s._balance_cache[""] = {"currency": "", "updated_at": 1.0}
        assert s.get_balance("") is not None


# ---------------------------------------------------------------------------
# 7b. get_orderbook_depth level bounds (0 / negative / None / oversized)
# ---------------------------------------------------------------------------


class TestDepthBoundsEdges:
    def _book_stream(self):
        s = _stream()
        ob = p.OrderBook(
            slug="x",
            yes_bids=[p.OrderBookLevel(price=0.9, size=1),
                      p.OrderBookLevel(price=0.8, size=2)],
            yes_asks=[p.OrderBookLevel(price=1.0, size=3),
                      p.OrderBookLevel(price=1.1, size=4)],
            updated_at=7.0,
        )
        s._orderbook["x"] = ob
        return s

    @pytest.mark.parametrize(
        "levels,expected_bids,expected_asks",
        [
            (0, [], []),
            (-1, [(0.9, 1)], [(1.0, 3)]),
            (None, [(0.9, 1), (0.8, 2)], [(1.0, 3), (1.1, 4)]),
            (99, [(0.9, 1), (0.8, 2)], [(1.0, 3), (1.1, 4)]),
            (2, [(0.9, 1), (0.8, 2)], [(1.0, 3), (1.1, 4)]),
            (1, [(0.9, 1)], [(1.0, 3)]),
        ],
    )
    def test_levels_bounds(self, levels, expected_bids, expected_asks):
        # Finding: 0 slices to empty while spread/mid still use the full book;
        # a negative level drops the tail; None and oversized mean full book.
        s = self._book_stream()
        d = s.get_orderbook_depth("x", levels=levels)
        assert d["yes_bids"] == expected_bids
        assert d["yes_asks"] == expected_asks
        assert d["spread"] == pytest.approx(0.1)
        assert d["mid"] == pytest.approx(0.95)


# ---------------------------------------------------------------------------
# 8/9. callback and _on_order_update edges
# ---------------------------------------------------------------------------


class TestCallbackAndOrderEdges:
    def test_raising_callback_is_swallowed(self):
        s = _stream()

        def boom(_order):
            raise RuntimeError("cb-fail")

        s.set_order_callback(boom)
        assert s._on_order_update(
            {"orderSubscriptionUpdate": {"execution": {"id": "e", "order": {"id": "o1"}}}}
        ) is None
        assert "o1" in s._order_cache

    def test_none_callback_disables(self):
        s = _stream()
        s.set_order_callback(lambda _o: None)
        s.set_order_callback(None)
        assert s._on_order_update(
            {"orderSubscriptionUpdate": {"execution": {"id": "e", "order": {"id": "o2"}}}}
        ) is None

    def test_callback_receives_latest_entry_with_timestamp(self, monkeypatch):
        s = _stream()
        monkeypatch.setattr(p.time, "time", lambda: 1234.0)
        calls = []
        s.set_order_callback(calls.append)
        s._on_order_update(
            {"orderSubscriptionUpdate": {"execution": {"id": "e9", "order": {"id": "o9", "state": "FILLED"}}}}
        )
        assert len(calls) == 1
        assert calls[0]["order_id"] == "o9"
        assert calls[0]["state"] == "FILLED"
        assert calls[0]["updated_at"] == 1234.0

    def test_missing_order_or_execution_caches_nothing(self):
        s = _stream()
        s._on_order_update({"orderSubscriptionUpdate": {"execution": {"id": "e1"}}})
        s._on_order_update({"orderSubscriptionUpdate": {"execution": {"id": "e2", "order": {}}}})
        s._on_order_update({})
        assert s._order_cache == {}

    def test_integer_order_id_stored_as_string(self):
        # Finding: the cache key is str(order_id) while get_order uses the
        # raw key, so int 7 and "7" address different entries.
        s = _stream()
        s._on_order_update(
            {"orderSubscriptionUpdate": {"execution": {"id": "e3", "order": {"id": 7}}}}
        )
        assert list(s._order_cache) == ["7"]
        assert s.get_order(7) is None
        assert s.get_order("7") is not None

    def test_execution_without_id_has_none_execution_id(self):
        s = _stream()
        s._on_order_update(
            {"orderSubscriptionUpdate": {"execution": {"order": {"id": "o4"}}}}
        )
        assert s._order_cache["o4"]["execution_id"] is None


# ---------------------------------------------------------------------------
# 10. _on_position_update edges
# ---------------------------------------------------------------------------


class TestPositionUpdateEdges:
    def test_fallback_caches_empty_after_payload_finding(self):
        # Finding: the before securityId is used as the key but the AFTER
        # (empty) payload is cached, so the before quantities are lost.
        s = _stream()
        s._on_position_update(
            {"positionSubscription": {
                "afterPosition": {},
                "beforePosition": {"securityId": "s1", "qty": "5"},
            }}
        )
        cached = s._position_cache["s1"]
        assert "qty" not in cached
        assert "securityId" not in cached

    def test_fallback_uses_before_id_but_caches_the_empty_after_finding(self):
        # Finding: the before securityId is the key, but the AFTER payload is
        # cached; here AFTER has an empty securityId, so the key is "s2" and
        # the cached payload carries no securityId field (its qty comes from
        # the empty AFTER, not the BEFORE quantity).
        s = _stream()
        s._on_position_update(
            {"positionSubscription": {
                "afterPosition": {"securityId": "", "qty": "3"},
                "beforePosition": {"securityId": "s2", "qty": "9"},
            }}
        )
        cached = s._position_cache["s2"]
        assert cached["securityId"] == ""
        assert cached["qty"] == "3"

    def test_both_missing_caches_nothing(self):
        s = _stream()
        s._on_position_update({"positionSubscription": {"afterPosition": {}, "beforePosition": {}}})
        assert s._position_cache == {}

    def test_input_after_not_mutated_and_overwrite(self):
        s = _stream()
        after = {"securityId": "s3", "qty": "7"}
        s._on_position_update({"positionSubscription": {"afterPosition": after, "beforePosition": {}}})
        assert "updated_at" not in after
        assert s._position_cache["s3"]["qty"] == "7"
        s._on_position_update(
            {"positionSubscription": {"afterPosition": {"securityId": "s3", "qty": "9"}, "beforePosition": {}}}
        )
        assert s._position_cache["s3"]["qty"] == "9"


# ---------------------------------------------------------------------------
# 11. _on_balance_update edges
# ---------------------------------------------------------------------------


class TestBalanceUpdateEdges:
    def _msg(self, after):
        return {"accountBalancesUpdate": {"balanceChange": {"afterBalance": after}}}

    def test_missing_currency_or_empty_after_caches_nothing(self):
        s = _stream()
        s._on_balance_update(self._msg({"currentBalance": "1"}))
        s._on_balance_update(self._msg({}))
        s._on_balance_update(self._msg({"currency": "", "currentBalance": "1"}))
        s._on_balance_update({"accountBalancesUpdate": {}})
        s._on_balance_update({})
        assert s._balance_cache == {}

    def test_overwrite_and_input_not_mutated(self):
        s = _stream()
        after = {"currency": "USD", "currentBalance": "5"}
        s._on_balance_update(self._msg(after))
        assert "updated_at" not in after
        s._on_balance_update(self._msg({"currency": "USD", "currentBalance": "6"}))
        assert s._balance_cache["USD"]["currentBalance"] == "6"
        assert s._balance_cache["USD"]["currency"] == "USD"


# ---------------------------------------------------------------------------
# 12/13. market data handler edges
# ---------------------------------------------------------------------------


class TestMarketDataLiteEdges:
    def test_missing_or_empty_market_data_lite(self):
        s = _stream()
        s._on_market_data_lite({})
        s._on_market_data_lite({"marketDataLite": {}})
        assert s.get_all_bbos() == {}

    def test_missing_or_none_side_gives_none_side(self):
        s = _stream()
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "s", "bestBid": {"value": "0.4"}}})
        assert s.get_bbo("s").yes_bid == 0.4
        assert s.get_bbo("s").yes_ask is None
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "s", "bestBid": None, "bestAsk": {"value": "0.6"}}})
        assert s.get_bbo("s").yes_bid is None
        assert s.get_bbo("s").yes_ask == 0.6

    def test_non_finite_values_pass_through(self):
        # Finding: no validation, so NaN/inf reach the BBO cache.
        s = _stream()
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "s", "bestBid": {"value": "NaN"}, "bestAsk": {"value": "inf"}}})
        bbo = s.get_bbo("s")
        assert math.isnan(bbo.yes_bid)
        assert bbo.yes_ask == float("inf")

    def test_empty_slug_ignored(self):
        s = _stream()
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "", "bestBid": {"value": "0.4"}}})
        assert s.get_all_bbos() == {}

    def test_replacement_updates_values(self):
        s = _stream()
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "s", "bestBid": {"value": "0.4"}, "bestAsk": {"value": "0.6"}}})
        old = s.get_bbo("s").updated_at
        s._on_market_data_lite({"marketDataLite": {"marketSlug": "s", "bestBid": {"value": "0.3"}, "bestAsk": {"value": "0.5"}}})
        bbo = s.get_bbo("s")
        assert (bbo.yes_bid, bbo.yes_ask) == (0.3, 0.5)
        assert bbo.updated_at >= old


class TestMarketDataEdges:
    def test_missing_bids_offers_keys_empty_book_and_bbo(self):
        s = _stream()
        s._on_market_data({"marketData": {"marketSlug": "s"}})
        ob = s.get_orderbook("s")
        assert ob is not None
        assert ob.yes_bids == [] and ob.yes_asks == []
        bbo = s.get_bbo("s")
        assert bbo is not None
        assert bbo.yes_bid is None and bbo.yes_ask is None

    def test_invalid_levels_skipped(self):
        s = _stream()
        s._on_market_data(_book_message("s", [
            _level(0.9, 1),
            {"px": "bad", "qty": "2"},
            {"px": {"value": "0.8"}},
            {"qty": "3"},
        ], [
            _level(1.1, 4),
            {"px": {"value": None}, "qty": "5"},
        ]))
        ob = s.get_orderbook("s")
        assert [(l.price, l.size) for l in ob.yes_bids] == [(0.9, 1.0)]
        assert [(l.price, l.size) for l in ob.yes_asks] == [(1.1, 4.0)]

    def test_empty_levels_give_bbo_none_sides(self):
        s = _stream()
        s._on_market_data(_book_message("s", [], []))
        bbo = s.get_bbo("s")
        assert bbo is not None
        assert bbo.yes_bid is None and bbo.yes_ask is None

    def test_unsorted_input_sorted_and_bbo_uses_extremes(self):
        s = _stream()
        s._on_market_data(_book_message("s", [
            _level(0.8, 1),
            _level(0.95, 2),
        ], [
            _level(1.2, 1),
            _level(1.05, 2),
        ]))
        ob = s.get_orderbook("s")
        assert [l.price for l in ob.yes_bids] == [0.95, 0.8]
        assert [l.price for l in ob.yes_asks] == [1.05, 1.2]
        bbo = s.get_bbo("s")
        assert (bbo.yes_bid, bbo.yes_ask) == (0.95, 1.05)

    def test_missing_slug_does_not_clobber_existing(self):
        s = _stream()
        s._on_market_data(_book_message("s", [_level(0.9, 1)], [_level(1.1, 1)]))
        before_bbo = s.get_bbo("s")
        before_book = s.get_orderbook("s")
        s._on_market_data({"marketData": {"bids": [], "offers": []}})
        after_bbo = s.get_bbo("s")
        after_book = s.get_orderbook("s")
        assert (after_bbo.yes_bid, after_bbo.yes_ask) == (before_bbo.yes_bid, before_bbo.yes_ask)
        assert after_bbo.updated_at == before_bbo.updated_at
        assert after_book.yes_bids == before_book.yes_bids

    def test_null_bids_raises_type_error(self):
        # Finding: no None guard on the bids/offers lists.
        s = _stream()
        with pytest.raises(TypeError):
            s._on_market_data({"marketData": {"marketSlug": "s", "bids": None, "offers": []}})


# ---------------------------------------------------------------------------
# 14. _amount_float / _safe_float edges
# ---------------------------------------------------------------------------


class TestAmountAndSafeFloatEdges:
    @pytest.mark.parametrize(
        "amount,expected",
        [
            ({"value": None}, None),
            ({"value": ""}, None),
            ({"value": [1]}, None),
            ({"value": True}, 1.0),
            ("value", None),
            (None, None),
            ({}, None),
        ],
    )
    def test_amount_float_edges(self, amount, expected):
        assert p.PolyStream._amount_float(amount) == expected

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("", None),
            (None, None),
            ([1], None),
            (True, 1.0),
            ("1.5", 1.5),
            (5, 5.0),
        ],
    )
    def test_safe_float_edges(self, value, expected):
        assert p.PolyStream._safe_float(value) == expected


# ---------------------------------------------------------------------------
# 15. _on_trade edges
# ---------------------------------------------------------------------------


class TestTradeEdges:
    def _stream_with_tape(self, tmp_path, name="t.jsonl"):
        return _stream(trade_log=str(tmp_path / name))

    def _trade(self, **kwargs):
        msg = {"marketSlug": "s", "tradeTime": "t", "price": {"value": "0.5"}, "quantity": {"value": "1"}}
        msg.update(kwargs)
        return {"trade": msg}

    def test_missing_trade_or_slug_is_noop(self, tmp_path):
        s = self._stream_with_tape(tmp_path)
        s._on_trade({})
        s._on_trade({"trade": {"price": {"value": "0.5"}}})
        assert s.trades_written == 0
        assert not (tmp_path / "t.jsonl").exists()

    def test_partial_price_qty_writes_none(self, tmp_path):
        s = self._stream_with_tape(tmp_path)
        s._on_trade({"trade": {"marketSlug": "s", "tradeTime": "t1"}})
        rec = json.loads((tmp_path / "t.jsonl").read_text().strip().splitlines()[-1])
        assert rec["price"] is None and rec["qty"] is None

    def test_missing_maker_taker_writes_none_sides(self, tmp_path):
        s = self._stream_with_tape(tmp_path)
        s._on_trade(self._trade(tradeTime="t2"))
        rec = json.loads((tmp_path / "t.jsonl").read_text().strip().splitlines()[-1])
        assert rec["maker_side"] is None and rec["taker_side"] is None
        assert rec["maker_intent"] is None and rec["taker_intent"] is None

    def test_swapped_sides_are_a_different_dedupe_key(self, tmp_path):
        s = self._stream_with_tape(tmp_path)
        base = {"marketSlug": "s", "tradeTime": "t3", "price": {"value": "0.5"}, "quantity": {"value": "1"}}
        s._on_trade({"trade": dict(base, maker={"side": "BUY"}, taker={"side": "SELL"})})
        s._on_trade({"trade": dict(base, maker={"side": "SELL"}, taker={"side": "BUY"})})
        assert s.trades_written == 2
        assert len((tmp_path / "t.jsonl").read_text().strip().splitlines()) == 2

    def test_cap_eviction_replays_emit_the_evicted_key(self, tmp_path):
        # Finding: the seen set is capped but the tape is not, and an evicted
        # key is written again on replay.
        s = self._stream_with_tape(tmp_path)
        s._trade_seen_cap = 3
        for i in range(5):
            s._on_trade(self._trade(tradeTime=f"t{i}"))
        assert (len(s._trade_seen_order), len(s._trade_seen)) == (3, 3)
        assert len((tmp_path / "t.jsonl").read_text().strip().splitlines()) == 5
        s._on_trade(self._trade(tradeTime="t0"))
        assert s.trades_written == 6
        assert len((tmp_path / "t.jsonl").read_text().strip().splitlines()) == 6
        assert len(s._trade_seen_order) == 3

    def test_write_failure_is_swallowed(self, tmp_path):
        s = _stream(trade_log=str(tmp_path))  # a directory, not a file
        s._on_trade(self._trade(tradeTime="tx"))
        assert s.trades_written == 0
        assert s._trade_fp is None

    def test_record_schema_is_exactly_nine_keys(self, tmp_path):
        s = self._stream_with_tape(tmp_path)
        s._on_trade(self._trade(
            tradeTime="tz",
            maker={"side": "B", "intent": "BI"},
            taker={"side": "S", "intent": "TI"},
        ))
        rec = json.loads((tmp_path / "t.jsonl").read_text().strip().splitlines()[-1])
        assert set(rec) == {
            "slug", "trade_time", "recv_ts", "price", "qty",
            "maker_side", "maker_intent", "taker_side", "taker_intent",
        }


# ---------------------------------------------------------------------------
# 16/17. shallow book copy and lifecycle
# ---------------------------------------------------------------------------


class TestBookCopyAndLifecycle:
    def test_returned_level_is_shared_with_cache(self):
        # Finding: get_orderbook copies the lists, not the level objects.
        s = _stream()
        s._on_market_data(_book_message("s", [_level(0.9, 1)], []))
        result = s.get_orderbook("s")
        assert result.yes_bids is not s._orderbook["s"].yes_bids
        assert result.yes_bids[0] is s._orderbook["s"].yes_bids[0]
        result.yes_bids[0].price = 0.1
        assert s._orderbook["s"].yes_bids[0].price == 0.1

    def test_stop_twice_and_reopen_after_stop(self, tmp_path):
        s = _stream(trade_log=str(tmp_path / "t.jsonl"))
        s.stop()
        s.stop()  # safe
        s._on_trade({"trade": {"marketSlug": "s", "tradeTime": "after",
                              "price": {"value": "0.5"}, "quantity": {"value": "1"}}})
        assert s.trades_written == 1
        assert (tmp_path / "t.jsonl").exists()


# ---------------------------------------------------------------------------
# 18. get_poly_stream singleton and kwargs
# ---------------------------------------------------------------------------


class TestGetPolyStreamSingleton:
    def test_singleton_reuse_and_kwargs(self, monkeypatch):
        captured = {}

        class FakeStream:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(p, "PolyStream", FakeStream)
        monkeypatch.setattr(p.polymarket_us_client, "_load_key_id", lambda: "kid")
        monkeypatch.setattr(p.polymarket_us_client, "_load_secret_key", lambda: "secret")
        monkeypatch.setenv("POLY_US_TRADE_LOG", "/tmp/trades.jsonl")
        monkeypatch.setattr(p, "_poly_stream", None)

        first = p.get_poly_stream()
        second = p.get_poly_stream()
        assert first is second
        assert captured["key_id"] == "kid"
        assert captured["secret_key"] == "secret"
        assert captured["trade_log"] == "/tmp/trades.jsonl"
        assert captured["subscribe_trades"] is False

    def test_default_trade_log_empty_and_no_trades_channel(self, monkeypatch):
        captured = {}

        class FakeStream:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(p, "PolyStream", FakeStream)
        monkeypatch.setattr(p.polymarket_us_client, "_load_key_id", lambda: "")
        monkeypatch.setattr(p.polymarket_us_client, "_load_secret_key", lambda: "")
        monkeypatch.delenv("POLY_US_TRADE_LOG", raising=False)
        monkeypatch.setattr(p, "_poly_stream", None)

        p.get_poly_stream()
        assert captured["trade_log"] == ""
        assert captured["subscribe_trades"] is False


# ---------------------------------------------------------------------------
# 19. _ws_reconnect_loop backoff and reset
# ---------------------------------------------------------------------------


class TestReconnectBackoff:
    def test_failures_exponential_then_stop(self, monkeypatch):
        s = _stream()
        s._running = True
        attempts = []

        async def boom():
            attempts.append(1)
            raise RuntimeError("connect-fail")

        delays = []

        async def fake_sleep(delay):
            delays.append(delay)
            if len(delays) >= 2:
                s._stop.set()

        monkeypatch.setattr(p.asyncio, "sleep", fake_sleep)
        s._connect_and_subscribe = boom
        asyncio.run(s._ws_reconnect_loop())
        assert delays == [1.0, 2.0]
        assert len(attempts) == 2
        assert s._connected.is_set() is False

    def test_success_resets_backoff_to_base_on_next_failure(self, monkeypatch):
        s = _stream()
        s._running = True
        calls = []

        async def flaky():
            calls.append(1)
            if 3 <= len(calls) < 4:
                return  # third attempt succeeds, resets backoff
            raise RuntimeError("fail")

        delays = []

        async def fake_sleep(delay):
            delays.append(delay)
            if len(delays) >= 3:
                s._stop.set()

        monkeypatch.setattr(p.asyncio, "sleep", fake_sleep)
        s._connect_and_subscribe = flaky
        asyncio.run(s._ws_reconnect_loop())
        # 1s, 2s after two failures; a success resets to base 1s; the fourth
        # attempt fails again and sleeps the base instead of 2s.
        assert delays == [1.0, 2.0, 1.0]
        assert len(calls) == 4
        assert s._connected.is_set() is False