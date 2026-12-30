"""
poly_us_stream.py — Polymarket US WebSocket streaming client.

Wraps the polymarket_us SDK WebSocket classes (MarketsWebSocket,
PrivateWebSocket) with a background asyncio thread, auto-reconnect, and
thread-safe caches for BBO (best bid/ask), full orderbook depth, orders,
positions, and balances.

Follows the same background-thread pattern as binance_feed.py.

Never places orders; never uses --live. Credentials are read from
polymarket_us_client (config → env → BW mirror).

Usage:
    stream = PolyStream()
    stream.start()                     # background daemon thread
    stream.track("cpc-btc-updown-15m-...")
    bbo = stream.get_bbo("cpc-btc-updown-15m-...")
    orderbook = stream.get_orderbook("cpc-btc-updown-15m-...")
    stream.stop()
"""

import asyncio
import itertools
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from polymarket_us.websocket import MarketsWebSocket, PrivateWebSocket

import polymarket_us_client

log = logging.getLogger(__name__)

WS_RECONNECT_BASE = 1.0
WS_RECONNECT_MAX = 30.0
WS_SUBSCRIBE_BATCH = 50
WS_IDLE_POLL_SECONDS = 0.5
# S-34: the venue allows a hard cap of 10 subscription REQUESTS per connection
# (per connection, not per symbol and not a rate limit). A per-slug subscribe
# spends 5 requests (lite, full, trades, orders, positions), so the house
# track() pattern burned the whole budget on about 2 symbols. Subscriptions are
# therefore spent in 50-symbol batches per channel, and the tracked set is
# rebuilt on a scheduled reconnect (churn) instead of per-slug untrack.
WS_SUBS_PER_CONNECTION = int(os.environ.get("POLY_STREAM_MAX_SUBS_PER_CONNECTION", "10") or 10)
# Scheduled churn: after this many seconds on one connection the stream closes
# and reconnects, which re-spends the (reset) per-connection subscription
# budget on the CURRENT tracked set. 0 disables rotation.
WS_STREAM_ROTATE_SECONDS = float(os.environ.get("POLY_STREAM_ROTATE_SECONDS", "300") or 0)
# Upper bound on the tracked set, so weekly churn cannot grow it without end.
# Eviction is oldest-first and never evicts a slug the caller is tracking now.
WS_MAX_TRACKED = int(os.environ.get("POLY_STREAM_MAX_TRACKED", "400") or 400)

# WS request ids must be unique per connection: the venue answers a duplicate
# with WebSocketError('request id already exists') and that subscription is
# silently lost. Ids were built from the wall clock, so a reconnect that
# re-subscribed inside the same millisecond reused the previous id (measured
# once per recorder restart). Uniqueness now comes from a process-global
# monotonic counter that never resets - not per connection - so a reconnect,
# a same-millisecond burst, and two instances in one process all draw
# strictly increasing values. The millisecond stays in the id as a
# log-correlation hint; nothing may depend on it for uniqueness.
# itertools.count().__next__ is a single C-level step, atomic under the GIL.
_WS_REQUEST_SEQ = itertools.count(1)


def _stream_request_id(prefix: str, tag: str = "") -> str:
    """Build one request id: <prefix>-<ms hint>[-<tag>]-<monotonic sequence>."""
    parts = [prefix, str(int(time.time() * 1000))]
    if tag:
        parts.append(tag)
    parts.append(str(next(_WS_REQUEST_SEQ)))
    return "-".join(parts)

@dataclass
class BBO:
    """Best bid/ask for a market (long-side / YES prices)."""

    slug: str
    yes_bid: Optional[float] = None
    yes_ask: Optional[float] = None
    updated_at: float = 0.0


@dataclass
class OrderBookLevel:
    """Single price level in the orderbook."""
    price: float
    size: float


@dataclass
class OrderBook:
    """Full orderbook depth for a market (both YES and NO sides)."""
    slug: str
    yes_bids: list[OrderBookLevel] = field(default_factory=list)   # bids on YES (descending price)
    yes_asks: list[OrderBookLevel] = field(default_factory=list)   # asks on YES (ascending price)
    no_bids: list[OrderBookLevel] = field(default_factory=list)    # bids on NO (descending price)
    no_asks: list[OrderBookLevel] = field(default_factory=list)    # asks on NO (ascending price)
    updated_at: float = 0.0


class PolyStream:
    """WebSocket streaming client for Polymarket US market + private data.

    Runs in a background daemon thread with its own asyncio event loop.
    Callers read from thread-safe caches; the background thread keeps the
    WebSocket connections alive and pushes updates into the caches.

    Graceful degradation: without credentials the stream never connects and
    get_bbo()/get_orderbook() always return None, so callers fall back to REST polling.
    """

    def __init__(
        self,
        key_id: str = "",
        secret_key: str = "",
        auto_start: bool = False,
        trade_log: str = "",
        subscribe_trades: bool = True,
    ):
        self.key_id = key_id
        self.secret_key = secret_key
        self._has_creds = bool(key_id and secret_key)
        # The trade tape belongs to the recorder; the trader reserves its
        # per-connection subscription budget for lite+full (the book path).
        self._want_trades = bool(subscribe_trades)

        # Optional public trade tape sink. Polymarket US has no historical
        # trade REST endpoint, so the only way to obtain a tape for fill
        # realism is to record the live SUBSCRIPTION_TYPE_TRADE feed.
        self._trade_log_path = trade_log
        self._trade_fp = None
        self._trade_lock = threading.Lock()
        self.trades_written = 0
        self.trades_deduped = 0
        # Reviewer condition C2: WS delivery is at-least-once, so reconnects
        # re-deliver prints. A bounded seen-key set drops duplicates instead of
        # corrupting the tape; the key is venue-side (recv_ts excluded).
        self._trade_seen: set = set()
        self._trade_seen_order: list = []
        self._trade_seen_cap = 200_000

        # Thread-safe caches
        self._bbo: dict[str, BBO] = {}
        self._bbo_lock = threading.RLock()
        self._orderbook: dict[str, OrderBook] = {}
        self._orderbook_lock = threading.RLock()
        self._order_cache: dict[str, dict] = {}
        self._position_cache: dict[str, dict] = {}
        self._balance_cache: dict[str, dict] = {}
        self._private_lock = threading.RLock()

        # Lifecycle
        self._running = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._connected = threading.Event()
        self._tracked_slugs: set[str] = set()
        self._tracked_slugs_lock = threading.RLock()
        # Insertion order = subscription priority when the per-connection
        # budget forces a subset (own slugs first, then the pruned ladder).
        self._tracked_order: list[str] = []
        # S-34: per-connection subscription budget accounting. Reset on every
        # connect; never decreases, because the venue's cap counts requests,
        # not live subscriptions.
        self._subs_spent: dict[str, int] = {"markets": 0, "private": 0}
        self._market_subbed: set[str] = set()
        self._private_subbed: set[str] = set()
        self._connected_since: float = 0.0
        # L5: last time any market/private message arrived. Dead-man's
        # switch: None (stream never expected) vs a stale timestamp.
        self.last_message_at: float = time.time()

        # WebSocket instances (set in _connect_and_subscribe)
        self._markets_ws = None
        self._private_ws = None

        if auto_start and self._has_creds:
            self.start()

    # ── lifecycle ────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the background websocket thread. Idempotent."""
        if self._running:
            return
        if not self._has_creds:
            log.warning("PolyStream: no Polymarket US credentials — stream disabled")
            return
        self._running = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="poly-us-stream")
        self._thread.start()

    def stop(self) -> None:
        """Stop the background thread and close websockets."""
        self._running = False
        self._stop.set()
        if self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._close_ws(), self._loop).result(timeout=5)
            except Exception as e:
                log.debug("PolyStream close error: %s", e)
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._thread = None
        self._connected.clear()
        with self._trade_lock:
            if self._trade_fp is not None:
                try:
                    self._trade_fp.close()
                except Exception:
                    pass
                self._trade_fp = None

    def _run_loop(self) -> None:
        """Background thread entry: runs asyncio event loop with reconnect."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._ws_reconnect_loop())
        finally:
            self._loop.close()
            self._loop = None

    async def _ws_reconnect_loop(self) -> None:
        """Reconnect loop: connect, subscribe, idle until stopped or error."""
        backoff = WS_RECONNECT_BASE
        while self._running and not self._stop.is_set():
            try:
                await self._connect_and_subscribe()
                backoff = WS_RECONNECT_BASE
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("PolyStream websocket error: %s — reconnecting in %.1fs", e, backoff)
                self._connected.clear()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, WS_RECONNECT_MAX)

    async def _connect_and_subscribe(self) -> None:
        """Connect both websockets and subscribe to tracked slugs."""
        markets_ws = MarketsWebSocket(key_id=self.key_id, secret_key=self.secret_key)
        private_ws = PrivateWebSocket(key_id=self.key_id, secret_key=self.secret_key)
        await markets_ws.connect()
        await private_ws.connect()
        self._markets_ws = markets_ws
        self._private_ws = private_ws
        self._connected.set()
        # Fresh connection = a fresh per-connection subscription budget.
        self._subs_spent = {"markets": 0, "private": 0}
        self._market_subbed = set()
        self._private_subbed = set()
        self._connected_since = time.time()

        # Message handlers
        markets_ws.on("market_data_lite", self._on_market_data_lite)
        markets_ws.on("market_data", self._on_market_data)  # Full orderbook depth
        markets_ws.on("trade", self._on_trade)
        markets_ws.on("error", self._on_ws_error)
        markets_ws.on("close", self._on_ws_close)
        private_ws.on("order_update", self._on_order_update)
        private_ws.on("position_update", self._on_position_update)
        private_ws.on("account_balance_update", self._on_balance_update)
        private_ws.on("error", self._on_ws_error)
        private_ws.on("close", self._on_ws_close)

        await self._resubscribe(markets_ws, private_ws)

        # Idle until connection drops, we're stopped, or the scheduled churn
        # fires (S-34: a new connection is the only way to re-spend the
        # per-connection subscription budget on the current tracked set).
        while self._running and not self._stop.is_set():
            await asyncio.sleep(WS_IDLE_POLL_SECONDS)
            if not markets_ws.is_connected or not private_ws.is_connected:
                break
            if (WS_STREAM_ROTATE_SECONDS > 0
                    and time.time() - self._connected_since >= WS_STREAM_ROTATE_SECONDS):
                log.info("PolyStream: scheduled churn reconnect after %.0fs "
                         "(subscription budget is per connection; a fresh "
                         "connection re-subscribes %d tracked slugs)",
                         WS_STREAM_ROTATE_SECONDS, len(self._tracked_slugs))
                break

    async def _resubscribe(self, markets_ws, private_ws) -> None:
        """Subscribe to all tracked slugs (after connect/reconnect).

        S-34: channels are spent in priority order (lite, full, trades, then
        private) in 50-symbol batches, and each connection stops at
        WS_SUBS_PER_CONNECTION requests. Tracks the caller's priority via
        _ordered_slugs(), so a budget-forced subset is the caller's own order.
        """
        slugs = self._ordered_slugs()
        if not slugs:
            await self._subscribe_balance(private_ws)
            return
        market_kinds = ("lite", "full") + (("trades",) if self._want_trades else ())
        private_kinds = ("orders", "positions")
        # Channels are INTERLEAVED per 50-symbol chunk (lite then full), so a
        # budget-forced subset still carries BOTH channels for the priority
        # symbols instead of starring full depth behind lite.
        await self._send_group(markets_ws, "markets", market_kinds, slugs)
        await self._send_group(private_ws, "private", private_kinds, slugs)
        await self._subscribe_balance(private_ws)

    def _ordered_slugs(self) -> list[str]:
        """Tracked slugs in priority order (insertion order; then any strays)."""
        with self._tracked_slugs_lock:
            seen = set()
            out: list[str] = []
            for s in self._tracked_order:
                if s in self._tracked_slugs and s not in seen:
                    seen.add(s)
                    out.append(s)
            for s in sorted(self._tracked_slugs):
                if s not in seen:
                    seen.add(s)
                    out.append(s)
            return out

    async def _send_group(self, ws, conn: str, kinds: tuple, slugs: list[str]) -> None:
        """Send channels in 50-slug chunks, budget-capped per connection.

        Stops before spending a request the connection does not have left; the
        remainder is picked up by the next scheduled churn reconnect. Channels
        are interleaved per chunk so a budget-forced subset keeps both lite and
        full for its highest-priority symbols.
        """
        if ws is None:
            return
        for i in range(0, len(slugs), WS_SUBSCRIBE_BATCH):
            batch = slugs[i : i + WS_SUBSCRIBE_BATCH]
            for kind in kinds:
                if self._subs_spent[conn] >= WS_SUBS_PER_CONNECTION:
                    log.info("PolyStream: %s subscription budget spent (%d/%d) - "
                             "%d of %d slugs deferred to the next churn reconnect",
                             conn, self._subs_spent[conn], WS_SUBS_PER_CONNECTION,
                             len(slugs) - i, len(slugs))
                    return
                req_id = _stream_request_id("stream", "%s-%d" % (kind, i))
                try:
                    if kind == "lite":
                        await ws.subscribe_market_data_lite(req_id, batch)
                    elif kind == "full":
                        await ws.subscribe_market_data(f"{req_id}-full", batch)
                    elif kind == "trades":
                        await ws.subscribe_trades(f"{req_id}-trd", batch)
                    elif kind == "orders":
                        await ws.subscribe_orders(req_id, batch)
                    elif kind == "positions":
                        await ws.subscribe_positions(req_id, batch)
                    else:
                        continue
                except Exception as e:
                    log.warning("PolyStream subscribe %s failed: %s (deferred)", kind, e)
                    return
                self._subs_spent[conn] += 1
                if conn == "markets":
                    self._market_subbed.update(batch)
                else:
                    self._private_subbed.update(batch)

    async def _subscribe_balance(self, private_ws) -> None:
        """Account-balance subscription: one private-connection request."""
        if private_ws is None:
            return
        if self._subs_spent["private"] >= WS_SUBS_PER_CONNECTION:
            return
        try:
            await private_ws.subscribe_account_balance(
                _stream_request_id("stream-balance"))
            self._subs_spent["private"] += 1
        except Exception as e:
            log.debug("PolyStream balance subscribe failed: %s", e)

    def track(self, slug: str) -> None:
        """Add a slug to the streaming subscription set."""
        with self._tracked_slugs_lock:
            if slug not in self._tracked_slugs:
                self._tracked_slugs.add(slug)
                self._tracked_order.append(slug)
        if self._connected.is_set() and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._subscribe_slug(slug), self._loop)
            except Exception as e:
                log.debug("PolyStream track %s subscribe deferred: %s", slug, e)

    def track_batch(self, slugs, private: bool = False) -> int:
        """Track many slugs at once WITHOUT spending a request per slug.

        S-34: the venue caps subscription REQUESTS per connection at
        WS_SUBS_PER_CONNECTION, so one request per slug burns the budget on
        ~2 symbols. This adds the slugs to the tracked set, then subscribes
        lite+full in WS_SUBSCRIBE_BATCH chunks (2 requests per chunk) while
        the connection still has budget. Whatever does not fit is picked up by
        the next scheduled churn reconnect, and _bbo_for_slug's REST fallback
        covers any slug in the meantime. Returns the number of new slugs.
        """
        keep: set[str] = set()
        new: list[str] = []
        with self._tracked_slugs_lock:
            for s in slugs or ():
                if not s or s in keep:
                    continue
                keep.add(s)
                if s not in self._tracked_slugs:
                    self._tracked_slugs.add(s)
                    self._tracked_order.append(s)
                    new.append(s)
            # Bound the tracked set: the thin-out is oldest-first and never
            # evicts a slug the caller is tracking right now.
            while len(self._tracked_slugs) > WS_MAX_TRACKED:
                evicted = False
                for idx, old in enumerate(self._tracked_order):
                    if old in keep:
                        continue
                    self._tracked_order.pop(idx)
                    self._tracked_slugs.discard(old)
                    evicted = True
                    break
                if not evicted:
                    break
        if new and self._connected.is_set() and self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    self._subscribe_new(new, private), self._loop)
            except Exception as e:
                log.debug("PolyStream track_batch subscribe deferred: %s", e)
        return len(new)

    async def _subscribe_new(self, slugs: list[str], private: bool) -> None:
        """Subscribe newly tracked slugs in budget-capped batches."""
        if not self._markets_ws:
            return
        missing_market = [s for s in slugs if s not in self._market_subbed]
        await self._send_group(self._markets_ws, "markets", ("lite", "full"), missing_market)
        if private and self._private_ws:
            missing_private = [s for s in slugs if s not in self._private_subbed]
            await self._send_group(self._private_ws, "private",
                                   ("orders", "positions"), missing_private)

    async def _subscribe_slug(self, slug: str) -> None:
        if not self._markets_ws or not self._private_ws:
            return
        req_id = _stream_request_id("stream-single")
        await self._markets_ws.subscribe_market_data_lite(req_id, [slug])
        await self._markets_ws.subscribe_market_data(f"{req_id}-full", [slug])
        await self._markets_ws.subscribe_trades(f"{req_id}-trd", [slug])
        await self._private_ws.subscribe_orders(req_id, [slug])
        await self._private_ws.subscribe_positions(req_id, [slug])

    # ── message handlers ─────────────────────────────────────────────

    def _mark_message(self) -> None:
        """Record that the feed delivered something (L5 dead-man switch)."""
        self.last_message_at = time.time()

    def _on_market_data_lite(self, message: dict) -> None:
        """Handle market data lite (best bid/ask) messages."""
        self._mark_message()
        lite = message.get("marketDataLite") or {}
        slug = lite.get("marketSlug")
        if not slug:
            return
        best_bid = lite.get("bestBid") or {}
        best_ask = lite.get("bestAsk") or {}
        yes_bid = self._amount_float(best_bid)
        yes_ask = self._amount_float(best_ask)
        with self._bbo_lock:
            self._bbo[slug] = BBO(
                slug=slug, yes_bid=yes_bid, yes_ask=yes_ask, updated_at=time.time()
            )

    def _on_market_data(self, message: dict) -> None:
        """Handle full orderbook (market_data) messages for depth probing."""
        self._mark_message()
        book = message.get("marketData") or {}
        slug = book.get("marketSlug")
        if not slug:
            return
        
        # Parse bids (YES side) and offers (NO side)
        # The SDK uses "bids" for YES bids and "offers" for YES asks
        # For NO side, we need to derive from complement or use separate fields if available
        yes_bids = []
        yes_asks = []
        no_bids = []
        no_asks = []
        
        for level in book.get("bids", []):
            price = self._amount_float(level.get("px"))
            size = self._safe_float(level.get("qty"))
            if price is not None and size is not None:
                yes_bids.append(OrderBookLevel(price=price, size=size))
        
        for level in book.get("offers", []):
            price = self._amount_float(level.get("px"))
            size = self._safe_float(level.get("qty"))
            if price is not None and size is not None:
                yes_asks.append(OrderBookLevel(price=price, size=size))
        
        # Sort: bids descending (highest first), asks ascending (lowest first)
        yes_bids.sort(key=lambda x: x.price, reverse=True)
        yes_asks.sort(key=lambda x: x.price)
        
        with self._orderbook_lock:
            self._orderbook[slug] = OrderBook(
                slug=slug,
                yes_bids=yes_bids,
                yes_asks=yes_asks,
                no_bids=no_bids,  # NO side not directly provided; can be derived if needed
                no_asks=no_asks,
                updated_at=time.time()
            )
        
        # Also update BBO from full orderbook for consistency
        if yes_bids:
            best_bid = yes_bids[0].price
        else:
            best_bid = None
        if yes_asks:
            best_ask = yes_asks[0].price
        else:
            best_ask = None
        
        with self._bbo_lock:
            self._bbo[slug] = BBO(
                slug=slug, yes_bid=best_bid, yes_ask=best_ask, updated_at=time.time()
            )

    @staticmethod
    def _amount_float(amount: dict | None) -> Optional[float]:
        if not amount or "value" not in amount:
            return None
        try:
            return float(amount["value"])
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _safe_float(val: any) -> Optional[float]:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _on_trade(self, message: dict) -> None:
        self._mark_message()
        trade = message.get("trade") or {}
        slug = trade.get("marketSlug")
        if not slug:
            return
        if not self._trade_log_path:
            log.debug("PolyStream trade %s: %s @ %s", slug, trade.get("quantity"), trade.get("price"))
            return
        maker = trade.get("maker") or {}
        taker = trade.get("taker") or {}
        record = {
            "slug": slug,
            "trade_time": trade.get("tradeTime"),
            "recv_ts": time.time(),
            "price": self._amount_float(trade.get("price")),
            "qty": self._amount_float(trade.get("quantity")),
            "maker_side": maker.get("side"),
            "maker_intent": maker.get("intent"),
            "taker_side": taker.get("side"),
            "taker_intent": taker.get("intent"),
        }
        try:
            with self._trade_lock:
                key = (record.get("slug"), record.get("trade_time"),
                       record.get("price"), record.get("qty"),
                       record.get("maker_side"), record.get("maker_intent"),
                       record.get("taker_side"), record.get("taker_intent"))
                if key in self._trade_seen:
                    self.trades_deduped += 1
                    return
                self._trade_seen.add(key)
                self._trade_seen_order.append(key)
                if len(self._trade_seen_order) > self._trade_seen_cap:
                    oldest = self._trade_seen_order.pop(0)
                    self._trade_seen.discard(oldest)
                if self._trade_fp is None:
                    parent = os.path.dirname(os.path.abspath(self._trade_log_path))
                    os.makedirs(parent, exist_ok=True)
                    self._trade_fp = open(self._trade_log_path, "a", encoding="utf-8")
                self._trade_fp.write(json.dumps(record, ensure_ascii=True) + "\n")
                self._trade_fp.flush()
                self.trades_written += 1
        except Exception as e:
            # Never let a disk problem kill the market-data stream.
            log.debug("PolyStream trade log write failed: %s", e)

    def _on_order_update(self, message: dict) -> None:
        """Handle order update messages from PrivateWebSocket.

        SDK Execution type has:
        - id: execution id
        - order: {id, marketSlug, state, cumQuantity, leavesQuantity, avgPx}
        - lastShares, lastPx, type
        """
        self._mark_message()
        update = message.get("orderSubscriptionUpdate") or {}
        execution = update.get("execution") or {}
        # Execution id (not order id)
        exec_id = execution.get("id")
        # Nested order object has the order details
        order = execution.get("order") or {}
        order_id = order.get("id")
        market_slug = order.get("marketSlug") or ""
        state = order.get("state") or ""  # ORDER_STATE_PENDING_NEW, ORDER_STATE_FILLED, etc.
        cum_qty = order.get("cumQuantity") or 0
        leaves_qty = order.get("leavesQuantity") or 0
        avg_px = order.get("avgPx")
        last_shares = execution.get("lastShares")
        last_px = execution.get("lastPx")
        exec_type = execution.get("type")

        if order_id:
            with self._private_lock:
                self._order_cache[str(order_id)] = {
                    "order_id": order_id,
                    "execution_id": exec_id,
                    "market_slug": market_slug,
                    "state": state,
                    "cum_quantity": cum_qty,
                    "leaves_quantity": leaves_qty,
                    "avg_price": avg_px,
                    "last_shares": last_shares,
                    "last_price": last_px,
                    "execution_type": exec_type,
                    "updated_at": time.time(),
                }
            # Call order state change callback outside the lock
            self._call_order_callback(self._order_cache[str(order_id)])

    def _on_position_update(self, message: dict) -> None:
        self._mark_message()
        update = message.get("positionSubscription") or {}
        after = update.get("afterPosition") or {}
        security_id = after.get("securityId") or ""
        if not security_id:
            before = update.get("beforePosition") or {}
            security_id = before.get("securityId") or ""
        if security_id:
            with self._private_lock:
                # Add updated_at for freshness tracking
                pos_data = dict(after)
                pos_data["updated_at"] = time.time()
                self._position_cache[str(security_id)] = pos_data

    def _on_balance_update(self, message: dict) -> None:
        self._mark_message()
        update = message.get("accountBalancesUpdate") or {}
        change = update.get("balanceChange") or {}
        after = change.get("afterBalance") or {}
        if after and after.get("currency"):
            with self._private_lock:
                # Add updated_at for freshness tracking
                bal_data = dict(after)
                bal_data["updated_at"] = time.time()
                self._balance_cache[after["currency"]] = bal_data

    def _on_ws_error(self, *args) -> None:
        log.warning("PolyStream websocket error: %s", args)

    def _on_ws_close(self, *args) -> None:
        self._connected.clear()

    async def _close_ws(self) -> None:
        if self._markets_ws:
            try:
                await self._markets_ws.close()
            except Exception:
                pass
        if self._private_ws:
            try:
                await self._private_ws.close()
            except Exception:
                pass

    # ── thread-safe reads ────────────────────────────────────────────

    def get_bbo(self, slug: str) -> Optional[BBO]:
        """Return the latest cached BBO for a slug, or None."""
        with self._bbo_lock:
            b = self._bbo.get(slug)
            if b is None:
                return None
            return BBO(
                slug=b.slug, yes_bid=b.yes_bid, yes_ask=b.yes_ask, updated_at=b.updated_at
            )

    def get_all_bbos(self) -> dict[str, BBO]:
        with self._bbo_lock:
            return {
                s: BBO(slug=b.slug, yes_bid=b.yes_bid, yes_ask=b.yes_ask, updated_at=b.updated_at)
                for s, b in self._bbo.items()
            }

    def get_orderbook(self, slug: str) -> Optional[OrderBook]:
        """Return the latest cached full orderbook for a slug, or None."""
        with self._orderbook_lock:
            ob = self._orderbook.get(slug)
            if ob is None:
                return None
            # Return a copy to avoid external mutation
            return OrderBook(
                slug=ob.slug,
                yes_bids=list(ob.yes_bids),
                yes_asks=list(ob.yes_asks),
                no_bids=list(ob.no_bids),
                no_asks=list(ob.no_asks),
                updated_at=ob.updated_at
            )

    def get_orderbook_depth(self, slug: str, levels: int = 10) -> Optional[dict]:
        """Return orderbook depth summary for a slug.
        
        Returns dict with:
        - yes_bids: list of [price, size] for top N levels
        - yes_asks: list of [price, size] for top N levels
        - spread: yes_ask - yes_bid (if both exist)
        - mid: (yes_bid + yes_ask) / 2 (if both exist)
        - updated_at: timestamp
        """
        ob = self.get_orderbook(slug)
        if not ob:
            return None
        
        yes_bids = [(lvl.price, lvl.size) for lvl in ob.yes_bids[:levels]]
        yes_asks = [(lvl.price, lvl.size) for lvl in ob.yes_asks[:levels]]
        
        spread = None
        mid = None
        if ob.yes_bids and ob.yes_asks:
            spread = ob.yes_asks[0].price - ob.yes_bids[0].price
            mid = (ob.yes_bids[0].price + ob.yes_asks[0].price) / 2
        
        return {
            "slug": slug,
            "yes_bids": yes_bids,
            "yes_asks": yes_asks,
            "spread": spread,
            "mid": mid,
            "updated_at": ob.updated_at,
        }

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def subscription_stats(self) -> dict:
        """S-34 measurement surface: requests spent and symbols covered.

        Read from any thread without touching the websockets; the driver and
        the operator use it to see the per-connection budget in use.
        """
        return {
            "markets_requests": self._subs_spent["markets"],
            "private_requests": self._subs_spent["private"],
            "budget_per_connection": WS_SUBS_PER_CONNECTION,
            "market_subbed": len(self._market_subbed),
            "private_subbed": len(self._private_subbed),
            "tracked": len(self._tracked_slugs),
            "connected": self._connected.is_set(),
        }

    def has_credentials(self) -> bool:
        return self._has_creds

    # J2: New methods to expose private stream data with freshness
    def get_order(self, order_id: str) -> Optional[dict]:
        """Return cached order by id with freshness age (seconds), or None."""
        with self._private_lock:
            cached = self._order_cache.get(order_id)
            if cached is None:
                return None
            result = dict(cached)
            result["age_seconds"] = time.time() - cached["updated_at"]
            return result

    def get_balance(self, currency: str = "USD") -> Optional[dict]:
        """Return cached balance by currency with freshness age, or None."""
        with self._private_lock:
            cached = self._balance_cache.get(currency)
            if cached is None:
                return None
            result = dict(cached)
            result["age_seconds"] = time.time() - cached.get("updated_at", 0) or 0
            return result

    def set_order_callback(self, callback) -> None:
        """Set a callback for order state changes: callback(order_dict).
        Called when an order update is processed. Non-raising."""
        self._order_callback = callback

    def _call_order_callback(self, order: dict) -> None:
        cb = getattr(self, "_order_callback", None)
        if cb:
            try:
                cb(order)
            except Exception as e:
                log.warning("PolyStream order callback failed: %s", e)

# Module-level singleton (created lazily by get_poly_stream)
_poly_stream: Optional[PolyStream] = None


def get_poly_stream() -> Optional[PolyStream]:
    """Return the module-level PolyStream, creating it if needed.

    Credentials are read from polymarket_us_client (config → env → BW mirror).
    Returns None when no credentials are configured — callers fall back to REST.

    S-34: this instance belongs to the TRADER, so it does not spend a
    subscription request on the trade channel - the tape is the recorder's
    (scripts/poly_us_recorder.py) and the trader reserves its 10 per-connection
    requests for lite+full, which is what the BBO/depth path reads.
    """
    # S-73: POLY_STREAM_ENABLED is checked by the trader (poly_us_trader.py),
    # not here. The stream always creates if credentials exist; the gate is
    # in the trader's cycle() and _bbo_for_slug.
    global _poly_stream
    if _poly_stream is None:
        key_id = polymarket_us_client._load_key_id()
        secret_key = polymarket_us_client._load_secret_key()
        _poly_stream = PolyStream(
            key_id=key_id,
            secret_key=secret_key,
            trade_log=os.environ.get("POLY_US_TRADE_LOG", ""),
            subscribe_trades=False,
        )
    return _poly_stream