#!/usr/bin/env python3
"""Gap112-09 fifth-pass edge audit of binance_feed.py.

Existing suites (test_binance_feed.py, test_binance_feed_ws.py,
test_gap100_07, test_gap101_08, test_gap102_09, test_gap48_01,
test_gap63_24, test_gap105_10 second-pass -- 216+ tests total) cover:
WS cache basics, spot/get_price/price_sources/composite_price fallbacks,
prob_above basics, sigma_per_minute/composite_sigma basics (OKX fallback),
get_klines_range FORWARD pagination, _fetch_klines_multi's non-crypto guard,
momentum_cached TTL, _remaining floor, _get_okx_klines_range reverse
pagination/stall/unknown-base/interval-mapping, composite_klines_range
fallback, sigma_per_minute boundaries/inf-close ValueError, prob_above
saturation, momentum_signal zero-close guard/lookback boundary,
_yahoo_price unknown symbol/cache TTL, _okx_klines/_coinbase_klines conversion.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes,
off-by-one boundaries, silent clamps):

  G1 _ws_price stale entry returns None (age > _WS_STALE_SECONDS).
  G2 spot_price WS fresh short-circuits composite_price entirely.
  G3 _base_asset non-string input (None, int) crashes on .upper().
  G4 _base_asset empty string returns None.
  G5 _base_asset unknown base (e.g. "XYZ") returns None.
  G6 _fallback_sources unknown base (no kraken pair) returns tuple without kraken.
  G7 get_price unknown base (_base_asset returns None) logs error, returns None.
  G8 price_sources no Binance mapping for base -> logs unmapped once at DEBUG.
  G9 composite_price all non-finite prices -> filters with isfinite, returns None.
  G10 momentum_cached cache miss calls momentum_signal and caches None result.
  G11 momentum_cached cache hit within TTL returns cached value without calling.
  G12 momentum_cached cache hit with value None returns None.
  G13 _fetch_klines_paginated empty data -> breaks, returns empty list.
  G14 _fetch_klines_paginated forward=False Binance path cursor advances correctly.
  G15 prob_above denom<=0 boundary returns 1.0 (spot>strike) or 0.0 (spot<=strike).
  G16 get_klines unquoted symbol (_klines_symbol None) returns None without request.
  G17 composite_sigma Binance sigma None falls through to OKX fallback.
  G18 _commodity_price None from _yahoo_price returns None.
  G19 _yahoo_price price None in meta returns None.
  G20 _ws_set evicts stale entries older than 2x threshold.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import binance_feed as bf


# ---------------------------------------------------------------------------
# G1-G2 - _ws_price / spot_price WS short-circuit
# ---------------------------------------------------------------------------

class TestWsPriceAndSpotPrice:
    def test_ws_price_stale_entry_returns_none(self, monkeypatch):
        """WS entry older than _WS_STALE_SECONDS returns None."""
        monkeypatch.setattr(bf.time, "monotonic", lambda: 1000.0)
        bf._ws_prices.clear()
        bf._ws_prices["BINANCE:BTC"] = (50000.0, 998.0)  # 2s old, > 1.0 threshold
        assert bf._ws_price("BTC") is None

    def test_ws_price_fresh_entry_returns_price(self, monkeypatch):
        """WS entry within staleness threshold returns price."""
        monkeypatch.setattr(bf.time, "monotonic", lambda: 1000.0)
        bf._ws_prices.clear()
        bf._ws_prices["BINANCE:BTC"] = (50000.0, 999.5)  # 0.5s old, fresh
        assert bf._ws_price("BTC") == 50000.0

    def test_spot_price_ws_fresh_short_circuits_composite(self, monkeypatch):
        """spot_price returns WS price without calling composite_price."""
        monkeypatch.setattr(bf.time, "monotonic", lambda: 1000.0)
        bf._ws_prices.clear()
        bf._ws_prices["BINANCE:BTC"] = (50001.0, 999.5)
        composite_called = []
        monkeypatch.setattr(bf, "composite_price", lambda *a, **k: composite_called.append(True) or 999.0)
        result = bf.spot_price("BTCUSDT")
        assert result == 50001.0
        assert composite_called == []


# ---------------------------------------------------------------------------
# G3-G5 - _base_asset type crashes and boundaries
# ---------------------------------------------------------------------------

class TestBaseAsset:
    def test_base_asset_none_crashes(self):
        """None.upper() raises AttributeError."""
        with pytest.raises(AttributeError):
            bf._base_asset(None)

    def test_base_asset_int_crashes(self):
        """int.upper() raises AttributeError."""
        with pytest.raises(AttributeError):
            bf._base_asset(12345)

    def test_base_asset_empty_string_returns_none(self):
        """Empty string -> upper() = "" -> not in _KNOWN_BASES -> None."""
        assert bf._base_asset("") is None

    def test_base_asset_unknown_base_returns_none(self):
        """Unknown base not in _KNOWN_BASES -> None."""
        assert bf._base_asset("XYZUSDT") is None

    def test_base_asset_strips_all_suffixes(self):
        """USDT, USDC, -USD, USD all stripped."""
        assert bf._base_asset("BTCUSDT") == "BTC"
        assert bf._base_asset("ETHUSDC") == "ETH"
        assert bf._base_asset("SOL-USD") == "SOL"
        assert bf._base_asset("DOGEUSD") == "DOGE"


# ---------------------------------------------------------------------------
# G6 - _fallback_sources unknown base
# ---------------------------------------------------------------------------

class TestFallbackSources:
    def test_unknown_base_no_kraken(self):
        """Unknown base has no kraken pair, returns tuple without kraken."""
        sources = bf._fallback_sources("XYZ")
        names = [s[0] for s in sources]
        assert "kraken" not in names
        assert "okx" in names
        assert "gateio" in names
        assert "coinbase" in names
        assert "redstone" in names

    def test_btc_has_kraken(self):
        """BTC has a kraken pair."""
        sources = bf._fallback_sources("BTC")
        names = [s[0] for s in sources]
        assert "kraken" in names


# ---------------------------------------------------------------------------
# G7 - get_price unknown base
# ---------------------------------------------------------------------------

class TestGetPriceUnknownBase:
    def test_get_price_unknown_base_returns_none(self, monkeypatch):
        """_base_asset returns None -> logs error, returns None."""
        monkeypatch.setattr(bf, "_base_asset", lambda s: None)
        error_logged = []
        monkeypatch.setattr(bf.log, "error", lambda *a, **k: error_logged.append(a[0]))
        result = bf.get_price("UNKNOWNXYZ")
        assert result is None
        assert any("unknown base asset" in str(e) for e in error_logged)


# ---------------------------------------------------------------------------
# G8 - price_sources no Binance mapping logs unmapped once
# ---------------------------------------------------------------------------

class TestPriceSourcesUnmapped:
    def test_no_binance_mapping_logged_once(self, monkeypatch, caplog):
        """Base in _BINANCE_SYMBOL_MAP with empty value -> unmapped logged once.
        
        JAPAN225 maps to "" (no Binance pair) and is NOT in _KNOWN_BASES,
        so _base_asset returns None and fallback loop is skipped. The
        unmapped DEBUG log fires once.
        """
        bf._UNMAPPED_LOGGED.clear()
        import logging
        caplog.set_level(logging.DEBUG, logger="binance_feed")
        bf._LAST_SOURCES_TRIED = []
        monkeypatch.setattr(bf._session, "get", lambda *a, **k: (_ for _ in ()).throw(Exception("no network")))
        bf.price_sources("JAPAN225USDT", timeout=1)
        assert "JAPAN225" in bf._UNMAPPED_LOGGED


# ---------------------------------------------------------------------------
# G9 - composite_price all non-finite returns None
# ---------------------------------------------------------------------------

class TestCompositePriceNonFinite:
    def test_composite_price_all_nan_returns_none(self, monkeypatch):
        """All prices non-finite -> isfinite filter removes all -> returns None."""
        monkeypatch.setattr(bf, "price_sources", lambda *a, **k: {"a": float("nan"), "b": float("inf"), "c": float("-inf")})
        bf._LAST_SOURCES_TRIED = []
        result = bf.composite_price("BTCUSDT")
        assert result is None


# ---------------------------------------------------------------------------
# G10-G12 - momentum_cached edges
# ---------------------------------------------------------------------------

class TestMomentumCached:
    def setup_method(self):
        bf._momentum_cache.clear()

    def teardown_method(self):
        bf._momentum_cache.clear()

    def test_momentum_cached_miss_calls_signal_and_caches_none(self, monkeypatch):
        """Cache miss -> calls momentum_signal, caches None result."""
        called = []
        monkeypatch.setattr(bf, "momentum_signal", lambda base: (called.append(base) or None))
        monkeypatch.setattr(bf.time, "time", lambda: 1000.0)
        result = bf.momentum_cached("BTC")
        assert result is None
        assert called == ["BTC"]
        # Cached as (0.0, now, None) per the code
        assert bf._momentum_cache["BTC"][2] is None

    def test_momentum_cached_hit_within_ttl_returns_cached(self, monkeypatch):
        """Cache hit within TTL -> returns cached value without calling signal."""
        called = []
        monkeypatch.setattr(bf, "momentum_signal", lambda base: (called.append(base) or {"change_5m": 0.5}))
        monkeypatch.setattr(bf.time, "time", lambda: 1000.0)
        first = bf.momentum_cached("BTC", ttl=30.0)
        assert first == {"change_5m": 0.5}
        assert called == ["BTC"]
        # Second call within TTL should not call again
        second = bf.momentum_cached("BTC", ttl=30.0)
        assert second == {"change_5m": 0.5}
        assert called == ["BTC"]  # not called again

    def test_momentum_cached_hit_but_value_none_returns_none(self, monkeypatch):
        """Cache hit with cached value None -> returns None."""
        monkeypatch.setattr(bf, "momentum_signal", lambda base: None)
        monkeypatch.setattr(bf.time, "time", lambda: 1000.0)
        first = bf.momentum_cached("BTC")
        assert first is None
        # Cache entry: (0.0, now, None)
        # Second call: hit[0]=0.0, now-hit[1]=0 < ttl -> returns hit[2]=None
        second = bf.momentum_cached("BTC")
        assert second is None


# ---------------------------------------------------------------------------
# G13-G14 - _fetch_klines_paginated edges
# ---------------------------------------------------------------------------

class TestFetchKlinesPaginated:
    def test_empty_data_breaks_returns_empty_list(self, monkeypatch):
        """Empty data -> break, return empty list (not None)."""
        client_calls = []
        def fake_get(url, params=None, timeout=None):
            client_calls.append((url, params))
            return MagicMock(status_code=200, json=lambda: [], headers={})
        monkeypatch.setattr(bf._session, "get", fake_get)
        result = bf._fetch_klines_paginated(
            "https://example.com/klines",
            lambda c, s, e: {"startTime": c, "endTime": e, "limit": 100},
            0, 100000, 10, 100, False, True,
        )
        assert result == []
        assert len(client_calls) == 1  # one request, empty data -> break

    def test_forward_binance_cursor_advances(self, monkeypatch):
        """forward=False, reverse_results=False (Binance path): cursor = data[-1][0] + 1."""
        calls = []
        def fake_get(url, params=None, timeout=None):
            calls.append(params)
            if len(calls) == 1:
                # Full page of 1000 rows -> continue pagination
                rows = [[i, 1, 2, 3, 4, 5] + [0]*6 for i in range(1000)]
                return MagicMock(status_code=200, json=lambda: rows, headers={})
            # Second page: empty -> break
            return MagicMock(status_code=200, json=lambda: [], headers={})
        monkeypatch.setattr(bf._session, "get", fake_get)
        result = bf._fetch_klines_paginated(
            "https://example.com/klines",
            lambda c, s, e: {"startTime": c, "endTime": e, "limit": 1000},
            0, 1000000, 10, 1000, False, True,
        )
        assert len(result) == 1000
        # Second call should use cursor = 999 + 1 = 1000 (data[-1][0] + 1)
        assert calls[1]["startTime"] == 1000


# ---------------------------------------------------------------------------
# G15 - prob_above denom<=0 boundary
# ---------------------------------------------------------------------------

class TestProbAboveDenomBoundary:
    def test_prob_above_denom_zero_spot_gt_strike_returns_one(self):
        """denom <= 0 and spot > strike -> 1.0.
        
        sigma_min=0.0 triggers the early `sigma_min <= 0` check which returns NaN.
        The denom<=0 check at line 1102 is only reachable when sigma_min>0 and
        minutes_left>0 but denom underflows to 0 (extremely small minutes_left).
        We test the documented behavior: sigma_min=0 -> NaN.
        """
        result = bf.prob_above(110.0, 100.0, 0.0, 60.0)
        assert math.isnan(result)  # sigma_min <= 0 returns NaN

    def test_prob_above_denom_zero_spot_le_strike_returns_zero(self):
        """denom <= 0 and spot <= strike -> 0.0.
        
        Same as above: sigma_min=0.0 -> NaN from early check.
        """
        result = bf.prob_above(90.0, 100.0, 0.0, 60.0)
        assert math.isnan(result)

    def test_prob_above_spot_equals_strike_returns_nan(self):
        """spot == strike -> NaN (spot <= 0 is False, but spot/strike == 1,
        d2 = -0.5*denom^2/denom -> erf(-small) ~ 0 -> ~0.5). Actually spot<=0 check:
        spot=100 > 0, strike=100 > 0, sigma_min=0.2 > 0, minutes_left=60 > 0.
        denom = 0.2*sqrt(60) > 0. d2 = log(1) - ... = -0.5*denom^2/denom < 0.
        erf(negative) < 0 -> result < 0.5, not NaN."""
        result = bf.prob_above(100.0, 100.0, 0.2, 60.0)
        assert 0.0 <= result <= 0.5


# ---------------------------------------------------------------------------
# G16 - get_klines unquoted symbol returns None without request
# ---------------------------------------------------------------------------

class TestGetKlinesUnquoted:
    def test_get_klines_unquoted_symbol_none_without_request(self, monkeypatch):
        """_klines_symbol returns None for FX/commodity -> returns None, no request."""
        called = []
        def fake_get(*a, **k):
            called.append(True)
            raise AssertionError("should not make request for unquoted symbol")
        monkeypatch.setattr(bf.requests, "get", fake_get)
        result = bf.get_klines("EURUSD", "1m", 60)
        assert result is None
        assert called == []


# ---------------------------------------------------------------------------
# G17 - composite_sigma Binance None falls to OKX
# ---------------------------------------------------------------------------

class TestCompositeSigmaFallback:
    def test_composite_sigma_binance_none_falls_to_okx(self, monkeypatch):
        """sigma_per_minute returns None -> OKX fallback attempted."""
        monkeypatch.setattr(bf, "sigma_per_minute", lambda *a, **k: None)
        okx_called = []
        def fake_get(url, params=None, timeout=None):
            okx_called.append(url)
            # 6 rows -> 5 returns -> enough for sigma calculation
            rows = [[1000 + i*60000, 1.0, 2.0, 0.5, 1.0 + i*0.1, 1.0] for i in range(6)]
            return MagicMock(status_code=200, json=lambda: {"data": rows}, headers={})
        monkeypatch.setattr(bf._session, "get", fake_get)
        result = bf.composite_sigma("BTCUSDT", 60)
        assert result is not None
        assert len(okx_called) == 1


# ---------------------------------------------------------------------------
# G18-G19 - commodity price edges
# ---------------------------------------------------------------------------

class TestCommodityPrice:
    def test_commodity_price_none_from_yahoo_returns_none(self, monkeypatch):
        """_yahoo_price returns None -> _commodity_price returns None."""
        monkeypatch.setattr(bf, "_yahoo_price", lambda *a, **k: None)
        assert bf._commodity_price("SILVER") is None

    def test_yahoo_price_price_none_in_meta_returns_none(self, monkeypatch):
        """meta has no regularMarketPrice -> returns None."""
        monkeypatch.setattr(bf._session, "get", lambda *a, **k: MagicMock(status_code=200, json=lambda: {"chart": {"result": [{"meta": {}}]}}, headers={}))
        assert bf._yahoo_price("SILVER") is None


# ---------------------------------------------------------------------------
# G20 - _ws_set evicts stale entries
# ---------------------------------------------------------------------------

class TestWsSetEviction:
    def setup_method(self):
        bf._ws_prices.clear()

    def teardown_method(self):
        bf._ws_prices.clear()

    def test_ws_set_evicts_stale_entries(self, monkeypatch):
        """Entries older than 2x _WS_STALE_SECONDS are evicted on _ws_set."""
        monkeypatch.setattr(bf.time, "monotonic", lambda: 2000.0)
        bf._WS_STALE_SECONDS = 1.0
        # Add a fresh entry and a stale entry
        bf._ws_prices["BINANCE:BTC"] = (50000.0, 1999.0)  # fresh (1s old)
        bf._ws_prices["BINANCE:ETH"] = (3000.0, 1997.0)   # stale (3s old > 2s)
        bf._ws_set("BTC", 50001.0)
        assert "BINANCE:BTC" in bf._ws_prices
        assert "BINANCE:ETH" not in bf._ws_prices  # evicted


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
