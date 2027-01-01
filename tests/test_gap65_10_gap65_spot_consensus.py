"""GAP65-10: spot_consensus.py - compute_spot_consensus, SpotConsensusProvider,
get_spot_consensus, _median and _maybe_record_tick.

DRY-only, pure/mocked fixtures: no network, no keys, no live services, no DB
writes (local_db is faked). Target scope: spot_consensus.py.

CONVENTION NOTE: compute_spot_consensus interprets VenuePrice.age_seconds as a
MONOTONIC TIMESTAMP (it computes age = now - age_seconds). This matches the
existing repo suite (tests/test_gap45_09_gap45_spot_consensus_no_fallback.py).
The provider docstring says getters return an AGE and the provider passes that
value through unchanged, so a genuine age from spot_with_age is read as a
timestamp and dropped as stale - reported separately as a finding, not asserted
here as correct.

ASCII only. No production edits.
"""
from __future__ import annotations

import sys
import time
import types

import pytest

import spot_consensus as sc


NOW = 1_000_000.0
MAX_AGE = sc.MAX_VENUE_AGE_SECONDS
MAX_DEV = sc.MAX_VENUE_DEVIATION_CENTS


def _vp(venue: str, price: float, age_ts: float, bid=None, ask=None) -> sc.VenuePrice:
    return sc.VenuePrice(venue=venue, price=price, age_seconds=age_ts, bid=bid, ask=ask)


def _fresh(venue: str, price: float, age: float = 0.1) -> sc.VenuePrice:
    """A venue price `age` seconds old, expressed in the timestamp convention."""
    return _vp(venue, price, NOW - age)


def _stale(venue: str, price: float, age: float = 100.0) -> sc.VenuePrice:
    return _vp(venue, price, NOW - age)


@pytest.fixture
def fixed_clock(monkeypatch):
    """Freeze time.monotonic so age boundaries are deterministic."""
    monkeypatch.setattr(sc.time, "monotonic", lambda: NOW)
    return NOW


# ---------- _median ----------

def test_median_empty_returns_none():
    assert sc._median([]) is None


def test_median_single_value():
    assert sc._median([42.5]) == 42.5


def test_median_odd_count_picks_middle():
    assert sc._median([1.0, 3.0, 2.0]) == 2.0


def test_median_even_count_averages_middle_two():
    assert sc._median([1.0, 2.0, 3.0, 4.0]) == 2.5


def test_median_unsorted_input_same_as_sorted():
    assert sc._median([9.0, 1.0, 5.0, 3.0, 7.0]) == sc._median([1.0, 3.0, 5.0, 7.0, 9.0])


# ---------- compute_spot_consensus: basics ----------

def test_compute_empty_venue_map_returns_none(fixed_clock):
    assert sc.compute_spot_consensus({}) is None


def test_compute_single_venue_returns_its_price(fixed_clock):
    result = sc.compute_spot_consensus({"binance": _vp("binance", 100.0, NOW - 0.2, bid=99.9, ask=100.1)})
    assert result is not None
    assert result.price == 100.0
    assert len(result.venues_used) == 1
    assert result.venues_used[0].venue == "binance"
    assert result.venues_used[0].bid == 99.9
    assert result.venues_used[0].ask == 100.1
    assert result.cross_venue_flag is False
    assert result.staleness_flag is False


def test_compute_median_of_three_venues(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.0),
        "coinbase": _fresh("coinbase", 102.0),
        "okx": _fresh("okx", 101.0),
    })
    assert result is not None
    assert result.price == 101.0
    assert len(result.venues_used) == 3


def test_compute_median_of_four_venues_averages_middle_two(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.0),
        "coinbase": _fresh("coinbase", 102.0),
        "okx": _fresh("okx", 104.0),
        "kraken": _fresh("kraken", 106.0),
    })
    assert result is not None
    assert result.price == (102.0 + 104.0) / 2.0


def test_compute_timestamp_matches_monotonic(fixed_clock):
    result = sc.compute_spot_consensus({"binance": _fresh("binance", 100.0)})
    assert result is not None
    assert result.timestamp == NOW


# ---------- compute_spot_consensus: staleness ----------

def test_compute_stale_venue_dropped_and_flagged(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.0, 0.1),
        "coinbase": _stale("coinbase", 200.0, MAX_AGE + 1),
    })
    assert result is not None
    assert result.price == 100.0
    assert [v.venue for v in result.venues_used] == ["binance"]
    assert result.staleness_flag is True
    assert result.cross_venue_flag is False


def test_compute_all_stale_returns_none(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _stale("binance", 100.0, MAX_AGE + 1),
        "coinbase": _stale("coinbase", 101.0, MAX_AGE + 1),
    })
    assert result is None


def test_compute_age_zero_is_treated_as_stale(fixed_clock):
    # age_seconds == 0 is falsy -> age becomes inf -> dropped
    result = sc.compute_spot_consensus({"binance": _vp("binance", 100.0, 0.0)})
    assert result is None


def test_compute_negative_age_is_treated_as_stale(fixed_clock):
    result = sc.compute_spot_consensus({"binance": _vp("binance", 100.0, -5.0)})
    assert result is None


def test_compute_age_exactly_at_max_age_is_fresh(fixed_clock):
    # the guard is strict: age == max_age is NOT stale
    result = sc.compute_spot_consensus({"binance": _vp("binance", 100.0, NOW - MAX_AGE)})
    assert result is not None
    assert result.staleness_flag is False


def test_compute_age_just_over_max_age_is_stale(fixed_clock):
    result = sc.compute_spot_consensus({"binance": _vp("binance", 100.0, NOW - (MAX_AGE + 0.001))})
    assert result is None


# ---------- compute_spot_consensus: cross-venue deviation ----------

def test_compute_cross_venue_flag_false_at_threshold(fixed_clock):
    # deviation == max_deviation_cents is not > threshold -> not flagged
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.00),
        "coinbase": _fresh("coinbase", 100.50),
    }, max_deviation_cents=MAX_DEV)
    assert result is not None
    assert result.cross_venue_flag is False


def test_compute_cross_venue_flag_true_above_threshold(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.00),
        "coinbase": _fresh("coinbase", 100.60),
    }, max_deviation_cents=MAX_DEV)
    assert result is not None
    assert result.cross_venue_flag is True


def test_compute_deviation_is_in_cents_not_dollars(fixed_clock):
    # 0.5 dollars = 50 cents, at the threshold -> not flagged; 0.6 dollars -> flagged
    within = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.00),
        "coinbase": _fresh("coinbase", 100.50),
    }, max_deviation_cents=50.0)
    above = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.00),
        "coinbase": _fresh("coinbase", 100.60),
    }, max_deviation_cents=50.0)
    assert within is not None and within.cross_venue_flag is False
    assert above is not None and above.cross_venue_flag is True


def test_compute_staleness_flag_true_but_price_uses_fresh_only(fixed_clock):
    result = sc.compute_spot_consensus({
        "binance": _fresh("binance", 100.0, 0.1),
        "coinbase": _stale("coinbase", 999.0, MAX_AGE + 1),
    }, max_deviation_cents=MAX_DEV)
    assert result is not None
    assert result.price == 100.0  # the stale 999 did not leak into the median
    assert result.staleness_flag is True
    assert result.cross_venue_flag is False


def test_compute_custom_thresholds_respected(fixed_clock):
    tight = sc.compute_spot_consensus(
        {"binance": _fresh("binance", 100.0), "coinbase": _fresh("coinbase", 100.10)},
        max_age_seconds=0.05,  # both stale at 0.1s old
        max_deviation_cents=1000.0,
    )
    assert tight is None
    loose = sc.compute_spot_consensus(
        {"binance": _fresh("binance", 100.0), "coinbase": _fresh("coinbase", 100.10)},
        max_age_seconds=5.0,
        max_deviation_cents=1.0,  # 10 cents > 1 cent -> flagged
    )
    assert loose is not None and loose.cross_venue_flag is True


# ---------- SpotConsensusProvider ----------

def _provider_with(*venues):
    p = sc.SpotConsensusProvider()
    for name, getter in venues:
        p.register_venue(name, getter)
    return p


def test_provider_no_venues_returns_none():
    assert sc.SpotConsensusProvider().get_consensus("BTC") is None


def test_provider_register_and_consensus(fixed_clock, monkeypatch):
    recorded = []
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda symbol, consensus: recorded.append(symbol))
    p = _provider_with(
        ("binance", lambda s: (100.0, NOW - 0.1)),
        ("coinbase", lambda s: (102.0, NOW - 0.1)),
        ("okx", lambda s: (101.0, NOW - 0.1)),
    )
    result = p.get_consensus("BTC")
    assert result is not None
    assert result.price == 101.0
    assert len(result.venues_used) == 3
    assert recorded == ["BTC"]  # persistence hook fired once


def test_provider_unregister_removes_venue(fixed_clock, monkeypatch):
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda *a: None)
    p = _provider_with(
        ("binance", lambda s: (100.0, NOW - 0.1)),
        ("coinbase", lambda s: (200.0, NOW - 0.1)),
    )
    assert p.get_consensus("BTC").price == 150.0
    p.unregister_venue("coinbase")
    assert p.get_consensus("BTC").price == 100.0
    p.unregister_venue("never-registered")  # idempotent


def test_provider_getter_exception_is_skipped(fixed_clock, monkeypatch):
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda *a: None)

    def boom(s):
        raise RuntimeError("venue down")

    p = _provider_with(("binance", boom), ("coinbase", lambda s: (100.0, NOW - 0.1)))
    result = p.get_consensus("BTC")
    assert result is not None
    assert [v.venue for v in result.venues_used] == ["coinbase"]


def test_provider_none_price_or_age_skipped(fixed_clock, monkeypatch):
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda *a: None)
    p = _provider_with(
        ("binance", lambda s: (None, None)),
        ("coinbase", lambda s: (100.0, None)),
        ("okx", lambda s: (101.0, NOW - 0.1)),
    )
    result = p.get_consensus("BTC")
    assert result is not None
    assert [v.venue for v in result.venues_used] == ["okx"]


def test_provider_duplicate_registration_last_wins(fixed_clock, monkeypatch):
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda *a: None)
    p = sc.SpotConsensusProvider()
    p.register_venue("binance", lambda s: (100.0, NOW - 0.1))
    p.register_venue("binance", lambda s: (101.0, NOW - 0.1))
    result = p.get_consensus("BTC")
    assert result is not None
    assert len(result.venues_used) == 1
    assert result.price == 101.0


def test_provider_instances_are_isolated(fixed_clock, monkeypatch):
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda *a: None)
    a = _provider_with(("binance", lambda s: (100.0, NOW - 0.1)))
    b = _provider_with(("coinbase", lambda s: (200.0, NOW - 0.1)))
    assert a.get_consensus("BTC").price == 100.0
    assert b.get_consensus("BTC").price == 200.0


# ---------- get_spot_consensus / get_provider ----------

def test_get_spot_consensus_delegates_to_default_provider(monkeypatch):
    sentinel = sc.SpotConsensus(
        price=123.0,
        venues_used=[_vp("binance", 123.0, NOW - 0.1)],
        cross_venue_flag=False,
        staleness_flag=False,
        timestamp=NOW,
    )

    class _FakeProvider:
        def __init__(self):
            self.symbols = []

        def get_consensus(self, symbol):
            self.symbols.append(symbol)
            return sentinel

    fake = _FakeProvider()
    monkeypatch.setattr(sc, "get_provider", lambda: fake)
    assert sc.get_spot_consensus("ETH") is sentinel
    assert fake.symbols == ["ETH"]


def test_get_spot_consensus_empty_default_returns_none(monkeypatch):
    monkeypatch.setattr(sc, "_default_provider", None)
    assert sc.get_spot_consensus("BTC") is None


def test_get_spot_consensus_end_to_end_with_registered_venue(fixed_clock, monkeypatch):
    recorded = []
    monkeypatch.setattr(sc, "_maybe_record_tick", lambda symbol, consensus: recorded.append(symbol))
    monkeypatch.setattr(sc, "_default_provider", None)
    provider = sc.get_provider()
    provider.register_venue("binance", lambda s: (100.0, NOW - 0.1))
    result = sc.get_spot_consensus("BTC")
    assert result is not None
    assert result.price == 100.0
    assert recorded == ["BTC"]


# ---------- _maybe_record_tick ----------

class _FakeDB:
    def __init__(self, raise_on_record=False):
        self.rows = []
        self.raise_on_record = raise_on_record

    def record_spot_tick(self, symbol, venue, price, bid, ask):
        if self.raise_on_record:
            raise RuntimeError("db down")
        self.rows.append((symbol, venue, price, bid, ask))


def _fake_local_db(monkeypatch, fake_db):
    fake_module = types.ModuleType("local_db")
    fake_module.get_local_db = lambda: fake_db
    monkeypatch.setitem(sys.modules, "local_db", fake_module)
    return fake_db


def test_maybe_record_tick_writes_one_row_per_venue(monkeypatch, fixed_clock):
    fake_db = _fake_local_db(monkeypatch, _FakeDB())
    monkeypatch.setattr(sc, "_last_tick_recorded", 0.0)
    monkeypatch.setattr(sc, "_TICK_MIN_INTERVAL_S", 10.0)
    consensus = sc.SpotConsensus(
        price=100.0,
        venues_used=[_vp("binance", 100.0, NOW - 0.1, bid=99.9, ask=100.1),
                     _vp("coinbase", 100.2, NOW - 0.2, bid=100.1, ask=100.3)],
        cross_venue_flag=False,
        staleness_flag=False,
        timestamp=NOW,
    )
    sc._maybe_record_tick("BTC", consensus)
    assert len(fake_db.rows) == 2
    assert ("BTC", "binance", 100.0, 99.9, 100.1) in fake_db.rows
    assert ("BTC", "coinbase", 100.2, 100.1, 100.3) in fake_db.rows


def test_maybe_record_tick_throttled_within_interval(monkeypatch, fixed_clock):
    fake_db = _fake_local_db(monkeypatch, _FakeDB())
    monkeypatch.setattr(sc, "_last_tick_recorded", 0.0)
    monkeypatch.setattr(sc, "_TICK_MIN_INTERVAL_S", 10.0)
    consensus = sc.SpotConsensus(
        price=100.0,
        venues_used=[_vp("binance", 100.0, NOW - 0.1)],
        cross_venue_flag=False,
        staleness_flag=False,
        timestamp=NOW,
    )
    sc._maybe_record_tick("BTC", consensus)
    assert len(fake_db.rows) == 1
    # same instant: throttled
    sc._maybe_record_tick("BTC", consensus)
    assert len(fake_db.rows) == 1
    # past the interval: writes again
    monkeypatch.setattr(sc.time, "monotonic", lambda: NOW + 10.0)
    sc._maybe_record_tick("BTC", consensus)
    assert len(fake_db.rows) == 2


def test_maybe_record_tick_swallows_db_errors(monkeypatch, fixed_clock):
    _fake_local_db(monkeypatch, _FakeDB(raise_on_record=True))
    monkeypatch.setattr(sc, "_last_tick_recorded", 0.0)
    monkeypatch.setattr(sc, "_TICK_MIN_INTERVAL_S", 10.0)
    consensus = sc.SpotConsensus(
        price=100.0,
        venues_used=[_vp("binance", 100.0, NOW - 0.1)],
        cross_venue_flag=False,
        staleness_flag=False,
        timestamp=NOW,
    )
    sc._maybe_record_tick("BTC", consensus)  # must not raise


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
