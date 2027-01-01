#!/usr/bin/env python3
"""GAP101-16: tick_bus.py - public symbols and edge behaviour (DRY-only).

Covers Tick, Snapshot, VenueState, TickBus, get_tick_bus and start_tick_bus.
All tests are pure/mocked: no network, no WebSocket, no background thread.
Ingestion, snapshot building and gap detection are driven directly; the
module-level singleton is replaced with monkeypatch where isolation matters.

Pinned behaviour (all measured, not assumed):
  * Tick/Snapshot/VenueState are plain mutable dataclasses with per-instance
    defaults (timestamp via time.monotonic, venues/last_sequence_by_symbol
    per instance, not shared).
  * TickBus.__init__ upper-cases symbols, seeds both venues with None ticks,
    creates VenueState for binance/coinbase (disconnected, empty seq maps,
    zero counters) and empty snapshots/returns.
  * ingest_tick upper-cases the symbol, casts price/bid/ask to float, keeps
    None bid/ask, preserves venue_timestamp/sequence, updates the per-venue
    cache and creates a VenueState for an unknown venue.
  * ingest_trade appends newest-last with float casts; get_trade_tape returns
    the tape (newest last), truncated from the end by limit, [] when unknown.
  * index helpers: get_index_ref/get_index_with_age (value, small age),
    unknown -> (None, None) and stale; index_is_stale with a generous
    threshold is False after ingest.
  * subscribe/unsubscribe manage consumer queues (maxsize MAX_QUEUE_SIZE);
    unsubscribe of an absent queue is a no-op.
  * _publish_tick updates the cache and pushes to every consumer queue, dropping
    the oldest when a queue is full (white-box small queue).
  * _build_snapshots: median of mids across venues (odd/even), best bid = max
    bids / best ask = min asks, venues dict of fresh ticks, timestamp = max
    tick timestamp, staleness_flag False when all fresh; a stale-only snapshot
    keeps the price and sets staleness_flag True; get_atr/get_sigma return
    None for a stale snapshot even when set.
  * get_snapshot returns a copy (mutating it does not change the bus);
    unknown symbol -> None; get_snapshot_with_age -> (price, small age) or
    (None, None).
  * _check_gap is per symbol: first sequence seeds, +1 no gap, jump counts
    exactly the missing updates, a backwards sequence resets silently (no
    negative gap), None never advances the last sequence.
  * is_healthy: False with no connected venue; True when one venue is connected
    and recent; False when its last message is older than 2x staleness and no
    other venue is healthy.
  * get_tick_bus is a process singleton (second call with different symbols
    returns the first bus); start_tick_bus delegates to the singleton's start
    with the given symbols; stop_tick_bus stops and clears the singleton.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import tick_bus as tb  # noqa: E402


def _tick(venue="binance", price=100.0, bid=99.0, ask=101.0, symbol="BTC",
          seq=None):
    return tb.Tick(symbol=symbol, venue=venue, price=price, bid=bid, ask=ask,
                  sequence=seq)


def _ingest(bus, venue="binance", price=100.0, bid=99.0, ask=101.0,
            symbol="BTC", seq=None):
    return bus.ingest_tick(symbol, venue, price, bid=bid, ask=ask,
                          sequence=seq)


# ---------------------------------------------------------------------------
# Tick / Snapshot / VenueState
# ---------------------------------------------------------------------------
def test_tick_optional_fields_default_none_and_timestamp_fresh():
    before = time.monotonic()
    t = tb.Tick(symbol="BTC", venue="binance", price=100.0)
    after = time.monotonic()
    assert t.bid is None and t.ask is None
    assert t.venue_timestamp is None and t.sequence is None
    assert before <= t.timestamp <= after


def test_tick_two_instances_have_distinct_timestamps():
    a = tb.Tick(symbol="BTC", venue="binance", price=1.0)
    b = tb.Tick(symbol="BTC", venue="binance", price=1.0)
    assert b.timestamp >= a.timestamp


def test_snapshot_defaults_and_per_instance_venues():
    s1 = tb.Snapshot(symbol="BTC", price=100.0)
    s2 = tb.Snapshot(symbol="BTC", price=100.0)
    assert s1.bid is None and s1.ask is None
    assert s1.atr is None and s1.sigma_per_min is None
    assert s1.staleness_flag is False
    assert s1.venues == {} and s2.venues == {}
    assert s1.venues is not s2.venues  # no shared mutable default


def test_venue_state_defaults_and_per_instance_state():
    v1 = tb.VenueState(name="binance")
    v2 = tb.VenueState(name="coinbase")
    assert v1.connected is False
    assert v1.last_sequence_by_symbol == {} and v2.last_sequence_by_symbol == {}
    assert v1.last_sequence_by_symbol is not v2.last_sequence_by_symbol
    assert (v1.gaps_detected, v1.reconnect_count, v1.gaps_since_log) == (0, 0, 0)
    assert v1.last_message_at == 0.0 and v1.last_gap_log_at == 0.0


# ---------------------------------------------------------------------------
# TickBus construction
# ---------------------------------------------------------------------------
def test_tick_bus_init_normalizes_symbols_and_seeds_state():
    bus = tb.TickBus(["btc", "eth"])
    assert bus.symbols == ["BTC", "ETH"]
    assert set(bus._snapshots) == set()
    assert set(bus._venue_states) == {"binance", "coinbase"}
    for state in bus._venue_states.values():
        assert state.connected is False
        assert state.last_sequence_by_symbol == {}
        assert state.gaps_detected == 0
    for venue in ("binance", "coinbase"):
        assert set(bus._latest_ticks[venue]) == {"BTC", "ETH"}
        assert bus._latest_ticks[venue]["BTC"] is None
        assert bus._latest_ticks[venue]["ETH"] is None


def test_tick_bus_init_default_symbols_are_known_bases_uppercased():
    bus = tb.TickBus()
    assert set(bus.symbols) == tb.KNOWN_BASES
    assert all(s == s.upper() for s in bus.symbols)


# ---------------------------------------------------------------------------
# ingest_tick / ingest_trade / trade tape
# ---------------------------------------------------------------------------
def test_ingest_tick_normalizes_casts_and_updates_cache():
    bus = tb.TickBus(["BTC"])
    tick = _ingest(bus, "binance", "100.5", "99.5", "101.5", "btc", 42)
    assert tick.symbol == "BTC" and tick.venue == "binance"
    assert tick.price == 100.5 and tick.bid == 99.5 and tick.ask == 101.5
    assert tick.sequence == 42
    assert tick.venue_timestamp is None
    assert bus._latest_ticks["binance"]["BTC"] is tick
    assert bus.get_venue_state("binance") is not None
    assert bus.get_venue_state("binance").last_message_at > 0.0


def test_ingest_tick_unknown_venue_creates_state_and_keeps_none_quotes():
    bus = tb.TickBus(["BTC"])
    tick = _ingest(bus, "kraken", 100.0, None, None, "btc")
    assert tick.bid is None and tick.ask is None
    assert bus._latest_ticks["kraken"]["BTC"] is tick
    state = bus.get_venue_state("kraken")
    assert state is not None and state.name == "kraken"
    assert state.connected is False


def test_ingest_trade_appends_newest_last_with_float_fields():
    bus = tb.TickBus(["BTC"])
    t1 = bus.ingest_trade("btc", "binance", "100.0", "1.5", "buy")
    t2 = bus.ingest_trade("BTC", "coinbase", 101.0, 2.0, "sell")
    tape = bus.get_trade_tape("BTC")
    assert [t["price"] for t in tape] == [100.0, 101.0]
    assert [t["side"] for t in tape] == ["buy", "sell"]
    assert tape[0] is t1 and tape[1] is t2
    assert tape[0]["venue"] == "binance" and tape[0]["size"] == 1.5


def test_get_trade_tape_limit_takes_newest_and_unknown_is_empty():
    bus = tb.TickBus(["BTC"])
    for i in range(5):
        bus.ingest_trade("BTC", "binance", 100.0 + i, 1.0, "buy")
    assert [t["price"] for t in bus.get_trade_tape("BTC", 2)] == [103.0, 104.0]
    assert len(bus.get_trade_tape("BTC", 99)) == 5
    assert bus.get_trade_tape("NOPE") == []


def test_trade_tape_bounded_to_configured_size():
    bus = tb.TickBus(["BTC"])
    size = tb.TRADE_TAPE_SIZE
    for i in range(size + 25):
        bus.ingest_trade("BTC", "binance", float(i), 1.0, "buy")
    tape = bus.get_trade_tape("BTC")
    assert len(tape) == size
    assert tape[0]["price"] == 25.0  # oldest kept after size+25 appends
    assert tape[-1]["price"] == float(size + 24)


# ---------------------------------------------------------------------------
# index helpers
# ---------------------------------------------------------------------------
def test_index_ingest_ref_age_and_staleness():
    bus = tb.TickBus(["BTC"])
    assert bus.get_index_ref("BRTI") is None
    assert bus.get_index_with_age("BRTI") == (None, None)
    assert bus.index_is_stale("BRTI") is True

    bus.ingest_index("BRTI", 12345.5)
    assert bus.get_index_ref("BRTI") == 12345.5
    value, age = bus.get_index_with_age("BRTI")
    assert value == 12345.5
    assert 0.0 <= age < 5.0
    assert bus.index_is_stale("BRTI", stale_seconds=100) is False
    assert bus.index_is_stale("OTHER") is True


# ---------------------------------------------------------------------------
# subscribe / unsubscribe / _publish_tick
# ---------------------------------------------------------------------------
def test_subscribe_unsubscribe_manages_consumer_queues():
    bus = tb.TickBus(["BTC"])
    q = bus.subscribe()
    assert isinstance(q, asyncio.Queue)
    assert q.maxsize == tb.MAX_QUEUE_SIZE
    assert q in bus._consumer_queues
    bus.unsubscribe(q)
    assert q not in bus._consumer_queues
    bus.unsubscribe(q)  # no-op when absent


def test_publish_tick_updates_cache_and_drops_oldest_when_full():
    bus = tb.TickBus(["BTC"])
    small = asyncio.Queue(maxsize=2)
    bus._consumer_queues.append(small)
    for i in range(3):
        asyncio.run(bus._publish_tick(_tick(price=float(i))))
    assert small.qsize() == 2
    assert small.get_nowait().price == 1.0  # oldest dropped
    assert small.get_nowait().price == 2.0
    assert bus._latest_ticks["binance"]["BTC"].price == 2.0


# ---------------------------------------------------------------------------
# snapshot building / readers
# ---------------------------------------------------------------------------
def _build_with(bus, ticks):
    for t in ticks:
        bus._latest_ticks.setdefault(t.venue, {})[t.symbol] = t
    bus._build_snapshots()


def test_build_snapshots_median_best_bid_ask_and_venues():
    bus = tb.TickBus(["BTC"])
    _build_with(bus, [
        _tick("binance", 100.0, 99.0, 101.0),
        _tick("coinbase", 102.0, 102.0, 104.0),
        _tick("kraken", 101.0, 100.0, 102.0),
    ])
    snap = bus.get_snapshot("BTC")
    assert snap is not None
    assert snap.price == 101.0               # median of 100/101/102
    assert snap.bid == 102.0                 # max bid
    assert snap.ask == 101.0                 # min ask
    assert set(snap.venues) == {"binance", "coinbase", "kraken"}
    assert snap.staleness_flag is False
    assert snap.timestamp == max(t.timestamp for t in snap.venues.values())


def test_build_snapshots_even_count_averages_two_venues():
    bus = tb.TickBus(["BTC"])
    _build_with(bus, [
        _tick("binance", 100.0, 99.0, 101.0),
        _tick("coinbase", 104.0, 103.0, 105.0),
    ])
    snap = bus.get_snapshot("BTC")
    assert snap.price == 102.0               # mean of 100/104
    assert snap.bid == 103.0 and snap.ask == 101.0


def test_build_snapshots_stale_keeps_price_and_sets_flag():
    bus = tb.TickBus(["BTC"])
    stale = _tick("binance", 100.0, 99.0, 101.0)
    stale.timestamp = time.monotonic() - 10.0
    bus._latest_ticks["binance"]["BTC"] = stale
    bus._build_snapshots()
    snap = bus.get_snapshot("BTC")
    assert snap is not None
    assert snap.price == 100.0
    assert snap.staleness_flag is True


def test_get_snapshot_returns_copy_and_unknown_is_none():
    bus = tb.TickBus(["BTC"])
    _build_with(bus, [_tick("binance", 100.0, 99.0, 101.0)])
    snap = bus.get_snapshot("BTC")
    snap.price = 999.0
    snap.venues["binance"] = "mutated"
    snap.staleness_flag = True
    again = bus.get_snapshot("BTC")
    assert again.price == 100.0
    assert again.staleness_flag is False
    assert isinstance(again.venues["binance"], tb.Tick)
    assert bus.get_snapshot("NOPE") is None


def test_get_snapshot_with_age_fresh_and_unknown():
    bus = tb.TickBus(["BTC"])
    assert bus.get_snapshot_with_age("BTC") == (None, None)
    _build_with(bus, [_tick("binance", 100.0, 99.0, 101.0)])
    price, age = bus.get_snapshot_with_age("BTC")
    assert price == 100.0
    assert 0.0 <= age < 5.0
    assert bus.get_snapshot_with_age("NOPE") == (None, None)


def test_check_gap_per_symbol_counts_jumps_and_resets_backwards():
    bus = tb.TickBus(["BTC"])
    vs = bus.get_venue_state("binance")
    bus._check_gap(vs, "BTC", 10)
    assert vs.last_sequence_by_symbol["BTC"] == 10
    assert vs.gaps_detected == 0
    bus._check_gap(vs, "BTC", 11)                     # contiguous
    assert vs.gaps_detected == 0
    vs.last_gap_log_at = time.monotonic()  # keep the aggregate log from resetting
    bus._check_gap(vs, "BTC", 14)                     # skips 12,13 -> +2
    assert vs.gaps_detected == 2 and vs.gaps_since_log == 2
    bus._check_gap(vs, "BTC", 5)                      # backwards: reset, no negative
    assert vs.gaps_detected == 2
    assert vs.last_sequence_by_symbol["BTC"] == 5
    bus._check_gap(vs, "BTC", None)                   # None never advances
    assert vs.last_sequence_by_symbol["BTC"] == 5
    bus._check_gap(vs, "ETH", 7)                      # per-symbol domain
    assert vs.last_sequence_by_symbol["ETH"] == 7
    assert vs.gaps_detected == 2


def test_get_atr_get_sigma_require_fresh_snapshot():
    bus = tb.TickBus(["BTC"])
    _build_with(bus, [_tick("binance", 100.0, 99.0, 101.0)])
    assert bus.get_atr("BTC") is None      # built but no ATR yet
    assert bus.get_sigma("BTC") is None
    snap = bus.get_snapshot("BTC")
    assert snap.atr is None and snap.sigma_per_min is None
    bus._snapshots["BTC"].atr = 1.5
    bus._snapshots["BTC"].sigma_per_min = 0.002
    assert bus.get_atr("BTC") == 1.5
    assert bus.get_sigma("BTC") == 0.002
    # stale snapshot hides even populated ATR/sigma
    stale = _tick("binance", 100.0, 99.0, 101.0)
    stale.timestamp = time.monotonic() - 10.0
    bus._latest_ticks["binance"]["BTC"] = stale
    bus._build_snapshots()
    assert bus.get_snapshot("BTC").staleness_flag is True
    assert bus.get_atr("BTC") is None
    assert bus.get_sigma("BTC") is None


def test_is_healthy_connected_recent_and_stale():
    bus = tb.TickBus(["BTC"])
    assert bus.is_healthy() is False
    bs = bus.get_venue_state("binance")
    bs.connected = True
    bs.last_message_at = time.monotonic()
    assert bus.is_healthy() is True
    bs.last_message_at = time.monotonic() - 100.0
    assert bus.is_healthy() is False
    bus.get_venue_state("coinbase").connected = True
    bus.get_venue_state("coinbase").last_message_at = time.monotonic()
    assert bus.is_healthy() is True


# ---------------------------------------------------------------------------
# module singleton / start_tick_bus
# ---------------------------------------------------------------------------
def test_get_tick_bus_is_singleton_and_does_not_replace_existing(monkeypatch):
    monkeypatch.setattr(tb, "_tick_bus", None)
    first = tb.get_tick_bus(["btc"])
    assert isinstance(first, tb.TickBus)
    assert first.symbols == ["BTC"]
    second = tb.get_tick_bus(["eth"])
    assert second is first
    assert second.symbols == ["BTC"]  # existing singleton is not reconfigured


def test_start_tick_bus_delegates_to_singleton_start(monkeypatch):
    monkeypatch.setattr(tb, "_tick_bus", None)
    calls = []
    real_start = tb.TickBus.start

    def fake_start(self):
        calls.append(self)

    monkeypatch.setattr(tb.TickBus, "start", fake_start)
    try:
        tb.start_tick_bus(["btc"])
    finally:
        monkeypatch.setattr(tb.TickBus, "start", real_start)
    assert len(calls) == 1
    assert calls[0] is tb.get_tick_bus()
    assert calls[0].symbols == ["BTC"]


def test_stop_tick_bus_stops_and_clears_singleton(monkeypatch):
    monkeypatch.setattr(tb, "_tick_bus", tb.TickBus(["BTC"]))
    stopped = []
    monkeypatch.setattr(tb.TickBus, "stop", lambda self: stopped.append(self))
    tb.stop_tick_bus()
    assert len(stopped) == 1
    assert tb._tick_bus is None