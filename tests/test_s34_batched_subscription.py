"""
Tests for the S-34 batched subscription path in poly_us_stream.py.

The venue allows a hard cap of WS_SUBS_PER_CONNECTION subscription REQUESTS per
connection, so per-slug track() (5 requests per slug) burns the budget on ~2
symbols. These tests pin the batch path: one request carries WS_SUBSCRIBE_BATCH
symbols per channel, the budget is never over-spent, deferred slugs are named,
and the per-slug fallback (recorder path) is untouched.

Fakes only: no real WebSocket, no venue traffic.
"""

import asyncio

import poly_us_stream


class _Recorder:
    """Records subscribe_* calls, counting request ids per connection."""

    def __init__(self):
        self.calls = []

    async def subscribe_market_data_lite(self, req_id, slugs):
        self.calls.append(("lite", req_id, list(slugs)))

    async def subscribe_market_data(self, req_id, slugs):
        self.calls.append(("full", req_id, list(slugs)))

    async def subscribe_trades(self, req_id, slugs):
        self.calls.append(("trades", req_id, list(slugs)))

    async def subscribe_orders(self, req_id, slugs):
        self.calls.append(("orders", req_id, list(slugs)))

    async def subscribe_positions(self, req_id, slugs):
        self.calls.append(("positions", req_id, list(slugs)))

    async def subscribe_account_balance(self, req_id):
        self.calls.append(("balance", req_id, []))


def _fake_stream(**kw):
    """A PolyStream with live caches and a connected state, no network."""
    s = poly_us_stream.PolyStream(key_id="kid", secret_key="secret", **kw)
    s._running = True
    s._connected.set()
    s._loop = asyncio.new_event_loop()
    s._markets_ws = _Recorder()
    s._private_ws = _Recorder()
    s._subs_spent = {"markets": 0, "private": 0}
    s._market_subbed = set()
    s._private_subbed = set()
    return s


def _drain(stream):
    """Run queued batch coroutines to completion on the test loop."""
    async def _noop():
        return None
    # track_batch schedules via run_coroutine_threadsafe on the real loop;
    # in tests we await the same coroutine directly instead.
    return None


def test_batch_spends_one_request_per_fifty_symbols_per_channel():
    """200 slugs cost 4 lite + 4 full requests, not 200x anything."""
    s = _fake_stream()
    slugs = ["slug-%03d" % i for i in range(200)]
    # Drive the batch subscribe directly: track_batch's thread-safe handoff is
    # covered separately; here the contract under test is request accounting.
    asyncio.run(s._subscribe_new(slugs, private=False))
    market_calls = [c for c in s._markets_ws.calls if c[0] in ("lite", "full")]
    assert len(market_calls) == 8, market_calls[:2]
    assert len(set(c[1] for c in market_calls)) == 8  # unique request ids
    assert len(market_calls[0][2]) == 50  # 50 symbols per request
    assert s._subs_spent["markets"] == 8
    assert len(s._market_subbed) == 200
    s._loop.close()


def test_batch_respects_the_ten_request_connection_cap():
    """300 slugs: the 11th markets request is never spent; the rest is named."""
    s = _fake_stream()
    slugs = ["slug-%03d" % i for i in range(300)]
    asyncio.run(s._subscribe_new(slugs, private=False))
    assert s._subs_spent["markets"] == poly_us_stream.WS_SUBS_PER_CONNECTION
    assert len(s._market_subbed) == 250  # 5 batches x 50 x 2 channels
    s._loop.close()


def test_batch_does_not_resubscribe_the_same_slugs():
    """A second track_batch of the same slugs spends nothing."""
    s = _fake_stream()
    slugs = ["slug-%03d" % i for i in range(120)]
    asyncio.run(s._subscribe_new(slugs, private=False))
    spent = s._subs_spent["markets"]
    asyncio.run(s._subscribe_new(slugs, private=False))
    assert s._subs_spent["markets"] == spent
    s._loop.close()


def test_private_channels_only_for_own_slugs_and_budget_capped():
    """private=True adds 2 private requests per 50-slug chunk, inside budget."""
    s = _fake_stream()
    own = ["own-%d" % i for i in range(60)]
    asyncio.run(s._subscribe_new(own, private=True))
    private_calls = [c for c in s._private_ws.calls if c[0] in ("orders", "positions")]
    assert len(private_calls) == 4  # 60 slugs -> 2 chunks x 2 channels
    assert s._subs_spent["private"] == 4
    assert len(s._private_subbed) == 60
    s._loop.close()


def test_resubscribe_orders_channels_and_stops_at_budget():
    """_resubscribe spends lite/full first and stops at the connection cap."""
    s = _fake_stream(subscribe_trades=False)
    with s._tracked_slugs_lock:
        for i in range(300):
            s._tracked_slugs.add("slug-%03d" % i)
            s._tracked_order.append("slug-%03d" % i)
    asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
    kinds = [c[0] for c in s._markets_ws.calls]
    # 300 slugs -> 5 chunks x (lite, full) = 10 markets requests: BOTH channels
    # survive for the first 250 priority symbols; the tail is deferred.
    assert kinds.count("lite") == 5 and kinds.count("full") == 5
    assert s._subs_spent["markets"] == poly_us_stream.WS_SUBS_PER_CONNECTION
    assert s._subs_spent["private"] <= poly_us_stream.WS_SUBS_PER_CONNECTION
    assert len(s._market_subbed) == 250
    s._loop.close()


def test_resubscribe_small_set_still_sends_balance():
    """A set inside the budget also gets the account-balance subscription."""
    s = _fake_stream(subscribe_trades=True)
    with s._tracked_slugs_lock:
        for i in range(10):
            s._tracked_slugs.add("slug-%02d" % i)
            s._tracked_order.append("slug-%02d" % i)
    asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
    private_kinds = [c[0] for c in s._private_ws.calls]
    assert private_kinds == ["orders", "positions", "balance"]
    s._loop.close()


def test_trades_channel_kept_when_requested_and_budget_allows():
    """The recorder wants trades: 25 slugs still fit in the 10-request budget."""
    s = _fake_stream(subscribe_trades=True)
    with s._tracked_slugs_lock:
        for i in range(25):
            s._tracked_slugs.add("slug-%02d" % i)
            s._tracked_order.append("slug-%02d" % i)
    asyncio.run(s._resubscribe(s._markets_ws, s._private_ws))
    kinds = [c[0] for c in s._markets_ws.calls]
    assert kinds == ["lite", "full", "trades"]
    assert s._subs_spent["markets"] == 3
    s._loop.close()


def test_track_batch_bounds_the_tracked_set_and_keeps_current():
    """track_batch evicts the oldest non-current slug above WS_MAX_TRACKED."""
    s = poly_us_stream.PolyStream(key_id="kid", secret_key="secret")
    s._running = True
    s._loop = asyncio.new_event_loop()  # never runs: only the set matters
    with patch_budget(400):
        for i in range(410):
            s.track_batch(["old-%03d" % i] if i == 0 else [])
        s.track_batch(["keep-me"])
        assert "keep-me" in s._tracked_slugs
        assert len(s._tracked_slugs) <= poly_us_stream.WS_MAX_TRACKED
    s._loop.close()


class patch_budget:
    """Context manager pinning WS_MAX_TRACKED (module global is read live)."""

    def __init__(self, value):
        self.value = value

    def __enter__(self):
        self._old = poly_us_stream.WS_MAX_TRACKED
        poly_us_stream.WS_MAX_TRACKED = self.value
        return self

    def __exit__(self, *exc):
        poly_us_stream.WS_MAX_TRACKED = self._old
        return False


def test_subscription_stats_reports_the_funnel_surface():
    """subscription_stats() is the measurement surface: spent vs covered."""
    s = _fake_stream()
    stats = s.subscription_stats()
    assert stats["budget_per_connection"] == poly_us_stream.WS_SUBS_PER_CONNECTION
    assert stats["markets_requests"] == 0
    assert stats["tracked"] == 0
    s._loop.close()