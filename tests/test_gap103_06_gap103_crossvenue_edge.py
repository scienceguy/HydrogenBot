"""Extended audit tests for crossvenue_edge.py - the six public symbols.

GAP103-06 extended audit: get_cached_spot, get_spot_with_age,
get_shm_spot_with_age, get_cached_vol, extract_asset_and_strike,
extract_asset_and_range.

Existing coverage (test_gap47_01_gap47_crossvenue_edge_basis.py, ~60 tests plus
test_crossvenue_edge.py's 15) already exercises the main paths. This file
targets ONLY branches those leave uncovered:

- get_cached_spot: a feed that returns None (not raises) still falls back to a
  stale-but-within-max-age cache; a non-positive (0/negative) feed value is not
  cached and yields None.
- get_spot_with_age: symbol suffix stripping before the tick bus ("BTC-USD",
  "ETHUSDC"); a tick that HAS a price but an age beyond max_age returns
  (None, age) WITHOUT falling back to binance; SHM disabled skips the SHM call
  entirely; SHM returning None falls through to the tick bus.
- get_shm_spot_with_age: unknown index_id -> (None, None) without constructing
  the bus; degraded snap -> (None, age_ms/1000); fresh snap -> spot plus an
  age RECOMPUTED from source_ts_ms (not snap.age_ms); config defaults
  (CFB_INDEX_ID / CFB_SHM_MAX_AGE_SECONDS / CFB_SHM_PATH) and bus.close() in
  the finally.
- extract_asset_and_strike: endDate fallback when windowEnd is absent;
  priceToBeat fallback when "strike" is absent; a numeric (non-string) strike;
  a bad strike value that still yields symbol + end.
- extract_asset_and_range: zero/negative bounds rejected; a bad windowEnd with
  valid bounds returns the bounds and end_dt=None (only open tails/inverted/
  non-positive return all-None); missing asset symbol -> all None.

DRY-only: pure/mocked fixtures, tmp/in-memory stubs, no live network, keys or
services, no production source edits.
"""

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import crossvenue_edge
from core import shm_spot_bus


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch):
    """Isolate the module-level caches so tests cannot leak state into each other."""
    monkeypatch.setattr(crossvenue_edge, "_spot_cache", {})
    monkeypatch.setattr(crossvenue_edge, "_vol_cache", {})
    yield


def _fake_bus(read_result=None, read_error=None):
    """Stub ShmSpotBus: records read_slot/close calls, returns a fixed snap."""
    calls = {"read": [], "close": 0}

    class _Bus:
        def __init__(self, path=None, create=False):
            self.path = path
            self.create = create

        def read_slot(self, index_id, max_age_ms=None):
            calls["read"].append((index_id, max_age_ms))
            if read_error is not None:
                raise read_error
            return read_result

        def close(self):
            calls["close"] += 1

    return _Bus, calls


# ---------------------------------------------------------------------------
# get_cached_spot: None-return and non-positive feed values
# ---------------------------------------------------------------------------


def test_get_cached_spot_feed_none_falls_back_to_stale_within_max_age(monkeypatch):
    """A feed that returns None (instead of raising) still falls back to a
    cache entry younger than _SPOT_MAX_AGE_SECONDS."""
    now = time.time()
    crossvenue_edge._spot_cache["BTC"] = (now - 10.0, 67000.0)
    with patch.object(crossvenue_edge.binance_feed, "spot_price", return_value=None):
        assert crossvenue_edge.get_cached_spot("BTC") == 67000.0


def test_get_cached_spot_non_positive_feed_not_cached_returns_none():
    """A zero/negative feed value is not a usable spot: not cached, returns None;
    a later valid fetch is cached normally."""
    with patch.object(crossvenue_edge.binance_feed, "spot_price", return_value=0.0):
        assert crossvenue_edge.get_cached_spot("BTC") is None
    assert crossvenue_edge._spot_cache == {}

    with patch.object(crossvenue_edge.binance_feed, "spot_price", return_value=-1.0):
        assert crossvenue_edge.get_cached_spot("BTC") is None
    assert crossvenue_edge._spot_cache == {}

    with patch.object(crossvenue_edge.binance_feed, "spot_price", return_value=67000.0):
        assert crossvenue_edge.get_cached_spot("BTC") == 67000.0
    assert crossvenue_edge._spot_cache["BTC"][1] == 67000.0


# ---------------------------------------------------------------------------
# get_spot_with_age: suffix stripping, stale-price tick, SHM guards
# ---------------------------------------------------------------------------


def test_get_spot_with_age_strips_symbol_suffix_before_tick_bus():
    """The tick bus is queried with the base symbol: USDT/USDC/-USD/USD suffixes
    are stripped, and the tick's (price, age) is passed through."""
    seen = []

    class _Tick:
        def spot_with_age(self, symbol):
            seen.append(symbol)
            return 67000.0, 0.25

    with patch.object(crossvenue_edge, "TICK_BUS_AVAILABLE", True), \
            patch.object(crossvenue_edge, "tick_bus", _Tick()):
        assert crossvenue_edge.get_spot_with_age("BTC-USD", max_age_s=1.5) == (67000.0, 0.25)
        assert crossvenue_edge.get_spot_with_age("ETHUSDC", max_age_s=1.5) == (67000.0, 0.25)
        assert crossvenue_edge.get_spot_with_age("SOLUSDT", max_age_s=1.5) == (67000.0, 0.25)
    assert seen == ["BTC", "ETH", "SOL"]


def test_get_spot_with_age_tick_price_but_stale_age_returns_none_without_fallback():
    """A tick with a price but an age beyond max_age yields (None, age) and does
    NOT fall through to binance_feed (unlike a None-price tick)."""
    binance_calls = []

    def _binance_spot_with_age(symbol):
        binance_calls.append(symbol)
        return 11111.0, 0.1

    class _Tick:
        def spot_with_age(self, symbol):
            return 67000.0, 9.9  # price present, age stale

    with patch.object(crossvenue_edge, "TICK_BUS_AVAILABLE", True), \
            patch.object(crossvenue_edge, "tick_bus", _Tick()), \
            patch.object(crossvenue_edge.binance_feed, "spot_with_age",
                        side_effect=_binance_spot_with_age):
        price, age = crossvenue_edge.get_spot_with_age("BTC", max_age_s=1.5)
        assert price is None
        assert age == 9.9
    assert binance_calls == []  # no fallback when the tick has a price but is old


def test_get_spot_with_age_shm_disabled_skips_shm_call():
    """With CFB_SHM_ENABLED false the SHM bus is not consulted at all."""
    def _shm_should_not_be_called(*args, **kwargs):
        raise AssertionError("get_shm_spot_with_age must not be called when SHM is disabled")

    with patch.object(crossvenue_edge.config, "CFB_SHM_ENABLED", False), \
            patch.object(crossvenue_edge, "get_shm_spot_with_age",
                        side_effect=_shm_should_not_be_called), \
            patch.object(crossvenue_edge, "TICK_BUS_AVAILABLE", False), \
            patch.object(crossvenue_edge.binance_feed, "spot_with_age",
                        return_value=(67000.0, 0.5)):
        assert crossvenue_edge.get_spot_with_age("BTC", max_age_s=1.5) == (67000.0, 0.5)


def test_get_spot_with_age_shm_none_falls_through_to_tick_bus():
    """SHM enabled but returning (None, None) falls through to the tick bus."""
    class _Tick:
        def spot_with_age(self, symbol):
            return 67000.0, 0.3

    with patch.object(crossvenue_edge.config, "CFB_SHM_ENABLED", True), \
            patch.object(crossvenue_edge, "get_shm_spot_with_age",
                        return_value=(None, None)), \
            patch.object(crossvenue_edge, "TICK_BUS_AVAILABLE", True), \
            patch.object(crossvenue_edge, "tick_bus", _Tick()):
        assert crossvenue_edge.get_spot_with_age("BTC", max_age_s=1.5) == (67000.0, 0.3)


# ---------------------------------------------------------------------------
# get_shm_spot_with_age: index lookup, degraded snap, recomputed age, defaults
# ---------------------------------------------------------------------------


def test_get_shm_spot_with_age_unknown_index_returns_none_none():
    """An index_id absent from INDEX_SLOTS returns (None, None) and never
    constructs the bus."""
    constructed = []

    class _Bus:
        def __init__(self, *a, **k):
            constructed.append(a)

        def read_slot(self, *a, **k):
            raise AssertionError("read_slot must not be called for an unknown index")

        def close(self):
            pass

    with patch.object(shm_spot_bus, "ShmSpotBus", _Bus), \
            patch.object(shm_spot_bus, "INDEX_SLOTS", {"BRTI": 0}):
        price, age = crossvenue_edge.get_shm_spot_with_age("NOPE_INDEX")
        assert (price, age) == (None, None)
    assert constructed == []


def test_get_shm_spot_with_age_degraded_snap_returns_none_with_age():
    """A degraded snapshot is not a usable spot: (None, age_ms/1000)."""
    snap = SimpleNamespace(spot_usd=67000.0, degraded=True,
                          age_ms=1234.0, source_ts_ms=0)
    bus_cls, calls = _fake_bus(read_result=snap)
    with patch.object(shm_spot_bus, "ShmSpotBus", bus_cls), \
            patch.object(shm_spot_bus, "INDEX_SLOTS", {"BRTI": 0}):
        price, age = crossvenue_edge.get_shm_spot_with_age("BRTI", max_age_s=1.0)
        assert price is None
        assert age == pytest.approx(1.234)
    assert calls["read"] == [("BRTI", 1000.0)]
    assert calls["close"] == 1


def test_get_shm_spot_with_age_fresh_snap_recomputes_age_from_source_ts():
    """A valid snapshot returns its spot and an age recomputed from
    source_ts_ms, not the snapshot's own age_ms."""
    now_ms = int(time.time() * 1000)
    snap = SimpleNamespace(spot_usd=67000.0, degraded=False,
                          age_ms=999_999.0, source_ts_ms=now_ms - 250)
    bus_cls, calls = _fake_bus(read_result=snap)
    with patch.object(shm_spot_bus, "ShmSpotBus", bus_cls), \
            patch.object(shm_spot_bus, "INDEX_SLOTS", {"BRTI": 0}):
        price, age = crossvenue_edge.get_shm_spot_with_age("BRTI", max_age_s=2.0)
        assert price == 67000.0
        assert age == pytest.approx(0.25, abs=0.05)
    assert calls["read"] == [("BRTI", 2000.0)]
    assert calls["close"] == 1


def test_get_shm_spot_with_age_config_defaults_and_bus_closed_on_error():
    """Omitted max_age_s uses the hard-coded 1.0s default (the config default
    is only consulted when the argument is explicitly None); the bus is closed
    even when read_slot raises."""
    bus_cls, calls = _fake_bus(read_error=RuntimeError("shm read failed"))

    with patch.object(shm_spot_bus, "ShmSpotBus", bus_cls), \
            patch.object(shm_spot_bus, "INDEX_SLOTS", {"BRTI": 0, "ETHUSD_RTI": 1}), \
            patch.object(crossvenue_edge.config, "CFB_INDEX_ID", "ETHUSD_RTI"), \
            patch.object(crossvenue_edge.config, "CFB_SHM_MAX_AGE_SECONDS", 2.5), \
            patch.object(crossvenue_edge.config, "CFB_SHM_PATH", "/tmp/fake_shm"):
        with pytest.raises(RuntimeError):
            crossvenue_edge.get_shm_spot_with_age()  # omitted -> 1.0s default
        assert calls["read"] == [("ETHUSD_RTI", 1000.0)]
        assert calls["close"] == 1  # finally ran despite the exception

        with pytest.raises(RuntimeError):
            crossvenue_edge.get_shm_spot_with_age(max_age_s=None)  # explicit None -> config 2.5s
    assert calls["read"] == [("ETHUSD_RTI", 1000.0), ("ETHUSD_RTI", 2500.0)]
    assert calls["close"] == 2


# ---------------------------------------------------------------------------
# extract_asset_and_strike: endDate fallback, priceToBeat, numeric strike,
# bad-strike partial failure
# ---------------------------------------------------------------------------


def test_extract_asset_and_strike_enddate_fallback_when_windowend_absent():
    """windowEnd wins when present; when absent, endDate is used; when both are
    absent, end_dt is None but symbol/strike still extract."""
    base_terms = {"asset": {"symbol": "btc"}, "strike": {"value": "65000"}}

    s1, k1, e1 = crossvenue_edge.extract_asset_and_strike(
        {"assetPriceTerms": dict(base_terms, windowEnd="2026-12-31T00:00:00Z",
                               endDate="2027-01-01T00:00:00Z")}
    )
    assert (s1, k1) == ("BTC", 65000.0)
    assert e1.isoformat().startswith("2026-12-31")

    s2, k2, e2 = crossvenue_edge.extract_asset_and_strike(
        {"assetPriceTerms": base_terms, "endDate": "2027-01-01T00:00:00Z"}
    )
    assert (s2, k2) == ("BTC", 65000.0)
    assert e2.isoformat().startswith("2027-01-01")

    s3, k3, e3 = crossvenue_edge.extract_asset_and_strike(
        {"assetPriceTerms": dict(base_terms)}
    )
    assert (s3, k3) == ("BTC", 65000.0)
    assert e3 is None


def test_extract_asset_and_strike_price_to_beat_fallback():
    """With no 'strike' key, priceToBeat supplies the strike."""
    market = {
        "assetPriceTerms": {
            "asset": {"symbol": "btc"},
            "priceToBeat": {"value": "65000"},
            "windowEnd": "2026-12-31T00:00:00Z",
        }
    }
    symbol, strike, end_dt = crossvenue_edge.extract_asset_and_strike(market)
    assert symbol == "BTC"
    assert strike == 65000.0
    assert end_dt is not None


def test_extract_asset_and_strike_numeric_strike_and_bad_value_keeps_symbol():
    """A numeric strike parses like a string; a non-numeric strike value yields
    None for the strike but still returns symbol and end (partial failure)."""
    numeric = {"assetPriceTerms": {
        "asset": {"symbol": "btc"}, "strike": {"value": 65000.0},
        "windowEnd": "2026-12-31T00:00:00Z"}}
    s_num, k_num, e_num = crossvenue_edge.extract_asset_and_strike(numeric)
    assert s_num == "BTC"
    assert k_num == 65000.0
    assert e_num is not None

    bad = {"assetPriceTerms": {
        "asset": {"symbol": "btc"}, "strike": {"value": "not-a-number"},
        "windowEnd": "2026-12-31T00:00:00Z"}}
    symbol, strike, end_dt = crossvenue_edge.extract_asset_and_strike(bad)
    assert symbol == "BTC"
    assert strike is None
    assert end_dt is not None


# ---------------------------------------------------------------------------
# extract_asset_and_range: non-positive bounds, bad end with valid bounds,
# missing symbol
# ---------------------------------------------------------------------------


def test_extract_asset_and_range_zero_or_negative_bounds_rejected():
    """Zero or negative bounds are invalid (not just inverted): all None."""
    for lower, upper in ((0, "100"), ("0", "100"), ("-5", "100"), ("100", "-5")):
        market = {"assetPriceTerms": {
            "asset": {"symbol": "btc"},
            "rangeLower": {"value": str(lower)},
            "rangeUpper": {"value": str(upper)},
            "windowEnd": "2026-12-31T00:00:00Z",
        }}
        assert crossvenue_edge.extract_asset_and_range(market) == (
            None, None, None, None
        ), (lower, upper)


def test_extract_asset_and_range_bad_end_keeps_bounds():
    """Only open tails / inverted / non-positive bounds return all-None. A bad
    windowEnd with valid bounds returns the bounds and end_dt=None."""
    market = {"assetPriceTerms": {
        "asset": {"symbol": "btc"},
        "rangeLower": {"value": "65000"},
        "rangeUpper": {"value": "66000"},
        "windowEnd": "not-a-date",
    }}
    symbol, lower, upper, end_dt = crossvenue_edge.extract_asset_and_range(market)
    assert (symbol, lower, upper) == ("BTC", 65000.0, 66000.0)
    assert end_dt is None


def test_extract_asset_and_range_missing_symbol_returns_all_none():
    """A market with no asset symbol has no extractable range."""
    assert crossvenue_edge.extract_asset_and_range({}) == (None, None, None, None)
    assert crossvenue_edge.extract_asset_and_range(
        {"assetPriceTerms": {"rangeLower": {"value": "1"},
                             "rangeUpper": {"value": "2"}}}
    ) == (None, None, None, None)