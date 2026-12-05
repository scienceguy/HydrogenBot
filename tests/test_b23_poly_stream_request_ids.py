"""B23: WS request ids must be unique per connection, never clock-derived.

Measured defect (2026-12-05): poly_us_stream built bulk subscribe request ids
as f"stream-{int(time.time() * 1000)}-{i}", so a reconnect that re-subscribed
inside the same millisecond reused the previous id. The venue answers a
duplicate with WebSocketError('request id already exists') and that
subscription is silently lost - observed once per recorder restart.

The fix routes every id through _stream_request_id(), whose uniqueness comes
from a process-global monotonic counter (itertools.count) that never resets.
The millisecond is kept in the id only as a log-correlation hint.

This test freezes the clock so every subscribe below lands in the SAME
millisecond and asserts the ids still differ.
"""
import asyncio
import types

import poly_us_stream

FROZEN_MS = 1796462393297  # the exact id the venue rejected, minus the index


class _Recorder:
    """Fake websocket pair: records (kind, request_id) for every subscribe."""

    def __init__(self):
        self.ids = []

    def _note(self, kind, rid, slugs=None):
        self.ids.append((kind, rid))

    async def subscribe_market_data_lite(self, rid, slugs):
        self._note("lite", rid)

    async def subscribe_market_data(self, rid, slugs):
        self._note("full", rid)

    async def subscribe_trades(self, rid, slugs):
        self._note("trades", rid)

    async def subscribe_orders(self, rid, slugs):
        self._note("orders", rid)

    async def subscribe_positions(self, rid, slugs):
        self._note("positions", rid)

    async def subscribe_account_balance(self, rid):
        self._note("balance", rid)


def _frozen_time():
    """A time module stand-in whose .time() never advances."""
    return types.SimpleNamespace(time=lambda: FROZEN_MS / 1000.0)


class _FakePolyStream(poly_us_stream.PolyStream):
    def start(self):
        self._running = True
        self._connected.set()

    def stop(self):
        self._running = False
        self._connected.clear()


def test_two_subscribes_in_the_same_millisecond_get_distinct_ids(monkeypatch):
    # Freeze the clock for id building only: poly_us_stream's own `time` name
    # is swapped, so no other clock in the process moves.
    monkeypatch.setattr(poly_us_stream, "time", _frozen_time())

    s = _FakePolyStream(key_id="kid", secret_key="secret")
    s.track("cpc-btc-updown-15m-a")
    markets, private = _Recorder(), _Recorder()

    # Two full re-subscriptions inside one (frozen) millisecond: this is the
    # reconnect that used to reuse "stream-<ms>-0" and lose the subscription.
    # One id is shared across the five channels of a batch (pre-existing
    # behaviour), so the contract is per (channel, request_id) pair: no pair
    # repeats, which is exactly what the venue dedupes on.
    asyncio.run(s._resubscribe(markets, private))
    first = list(markets.ids) + list(private.ids)
    m_mark, p_mark = len(markets.ids), len(private.ids)  # per-recorder marks
    asyncio.run(s._resubscribe(markets, private))
    second = (list(markets.ids)[m_mark:]
              + list(private.ids)[p_mark:])

    all_pairs = first + second
    assert len(all_pairs) == len(set(all_pairs)), (
        f"a (channel, request_id) pair repeated: {all_pairs}")
    assert first and second
    # Per channel, the id differs between the two subscribes even though the
    # clock is identical for both: uniqueness may not come from the ms.
    first_rids = {kind: rid for kind, rid in first}
    for kind, rid in second:
        assert rid != first_rids[kind], f"{kind} reused id {rid} in same ms"

    # The id format stays log-useful: same prefix, the ms hint is still there.
    for _, rid in all_pairs:
        assert rid.startswith("stream-"), rid
        assert str(FROZEN_MS) in rid, rid

    # The single-slug subscription path (track while connected) draws from the
    # same counter, so it cannot collide with the bulk path either.
    s._markets_ws = markets
    s._private_ws = private
    asyncio.run(s._subscribe_slug("cpc-btc-updown-15m-a"))
    asyncio.run(s._subscribe_slug("cpc-btc-updown-15m-a"))
    single_pairs = [pair for pair in markets.ids if pair not in set(all_pairs)]
    single_lite = [rid for kind, rid in single_pairs if kind == "lite"]
    assert len(single_lite) == 2 and single_lite[0] != single_lite[1]

    # A second PolyStream instance in the same process shares the counter, so
    # two instances cannot mint the same id either.
    other = _FakePolyStream(key_id="kid", secret_key="secret")
    other.track("cpc-btc-updown-15m-b")
    asyncio.run(other._resubscribe(markets, private))
    other_pairs = [pair for pair in markets.ids + private.ids
                   if pair not in set(all_pairs) | set(single_pairs)]
    assert other_pairs  # new ids were minted for the second instance
    every_pair = markets.ids + private.ids
    assert len(every_pair) == len(set(every_pair))


def test_request_ids_reject_the_wall_clock_across_instances(monkeypatch):
    """Direct contract of the helper: same ms, different ids, forever."""
    monkeypatch.setattr(poly_us_stream, "time", _frozen_time())
    ids = [poly_us_stream._stream_request_id("stream", "0") for _ in range(1000)]
    assert len(set(ids)) == 1000
    assert all(str(FROZEN_MS) in rid for rid in ids)
    # The millisecond is a hint only: strip it and the sequence still differs.
    assert len({rid.split(str(FROZEN_MS))[-1] for rid in ids}) == 1000