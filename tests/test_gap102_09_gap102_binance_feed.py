#!/usr/bin/env python3
"""GAP102-09: Unit tests for binance_feed.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(spot_with_age, start_ws_streams, spot_price, get_price, price_sources,
composite_price) plus supporting symbols (_base_asset, _fallback_sources,
_klines_symbol, sigma_per_minute, composite_sigma, prob_above) and module
constants.
"""

import json
import math
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import binance_feed as bf  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_ws_stale_seconds_default(self):
        assert bf._WS_STALE_SECONDS == 1.0

    def test_binance_rest(self):
        assert bf.BINANCE_REST.startswith("https://")

    def test_binance_ws(self):
        assert bf.BINANCE_WS.startswith("wss://")

    def test_known_bases(self):
        assert "BTC" in bf._KNOWN_BASES
        assert "ETH" in bf._KNOWN_BASES
        assert "SOL" in bf._KNOWN_BASES


# =====================================================================
# _base_asset
# =====================================================================

class TestBaseAsset:
    def test_strip_usdt(self):
        assert bf._base_asset("BTCUSDT") == "BTC"

    def test_strip_usdc(self):
        assert bf._base_asset("ETHUSDC") == "ETH"

    def test_strip_usd(self):
        assert bf._base_asset("XRPUSD") == "XRP"

    def test_strip_dash_usd(self):
        assert bf._base_asset("SOL-USD") == "SOL"

    def test_unknown_base(self):
        assert bf._base_asset("FOOUSDT") is None

    def test_known_base_no_suffix(self):
        assert bf._base_asset("BTC") == "BTC"

    def test_lowercase(self):
        assert bf._base_asset("btcusdt") == "BTC"

    def test_commodity_not_known(self):
        assert bf._base_asset("GOLD") is None


# =====================================================================
# spot_with_age
# =====================================================================

class TestSpotWithAge:
    def setup_method(self):
        bf._ws_prices.clear()

    def test_no_entry(self):
        price, age = bf.spot_with_age("BTC")
        assert price is None
        assert age is None

    def test_has_entry(self):
        now = time.monotonic()
        bf._ws_prices["BINANCE:BTC"] = (50000.0, now)
        price, age = bf.spot_with_age("BTC")
        assert price == 50000.0
        assert age >= 0.0

    def test_venue_param(self):
        now = time.monotonic()
        bf._ws_prices["COINBASE:BTC"] = (50001.0, now)
        price, age = bf.spot_with_age("BTC", venue="coinbase")
        assert price == 50001.0
        assert age >= 0.0

    def test_stale_entry_still_returned(self):
        old = time.monotonic() - 100.0
        bf._ws_prices["BINANCE:BTC"] = (50000.0, old)
        price, age = bf.spot_with_age("BTC")
        assert price == 50000.0
        assert age > 90.0


# =====================================================================
# spot_price
# =====================================================================

class TestSpotPrice:
    def setup_method(self):
        bf._ws_prices.clear()

    def test_ws_price_preferred(self):
        now = time.monotonic()
        bf._ws_prices["BINANCE:BTC"] = (50000.0, now)
        with patch.object(bf, "composite_price", return_value=99999.0) as m:
            assert bf.spot_price("BTCUSDT") == 50000.0
            m.assert_not_called()

    def test_falls_back_to_composite(self):
        with patch.object(bf, "composite_price", return_value=50100.0) as m:
            assert bf.spot_price("BTCUSDT") == 50100.0
            m.assert_called_once_with("BTCUSDT")

    def test_composite_returns_none(self):
        with patch.object(bf, "composite_price", return_value=None):
            assert bf.spot_price("BTCUSDT") is None

    def test_ws_stale_uses_composite(self):
        old = time.monotonic() - 10.0
        bf._ws_prices["BINANCE:BTC"] = (50000.0, old)
        with patch.object(bf, "composite_price", return_value=50200.0) as m:
            assert bf.spot_price("BTCUSDT") == 50200.0


# =====================================================================
# get_price
# =====================================================================

class TestGetPrice:
    def _make_resp(self, data, status_ok=True):
        class Resp:
            def raise_for_status(self):
                if not status_ok:
                    raise Exception("down")
            def json(self):
                return data
        return Resp()

    def test_binance_success(self):
        with patch.object(bf._session, "get",
                          return_value=self._make_resp({"price": "50000.50"})):
            assert bf.get_price("BTCUSDT", timeout=5) == 50000.50

    def test_binance_failure_then_fallback(self):
        calls = []
        def fake_get(url, **kwargs):
            calls.append(url)
            if "binance" in url:
                return self._make_resp({}, status_ok=False)
            return self._make_resp({"data": [{"last": "50100.25"}]})
        with patch.object(bf._session, "get", side_effect=fake_get):
            px = bf.get_price("BTCUSDT", timeout=5)
            assert px == 50100.25
            assert any("binance" in u for u in calls)

    def test_all_sources_fail(self):
        with patch.object(bf._session, "get", side_effect=Exception("down")):
            assert bf.get_price("BTCUSDT", timeout=1) is None

    def test_unknown_base(self):
        with patch.object(bf._session, "get", side_effect=Exception("down")):
            assert bf.get_price("FOOUSDT", timeout=1) is None


# =====================================================================
# price_sources
# =====================================================================

class TestPriceSources:
    def test_binance_only(self):
        with patch.object(bf._session, "get",
                          return_value=self._make_resp_src({"price": "50000.0"})):
            out = bf.price_sources("BTCUSDT", timeout=5)
            assert "binance" in out
            assert out["binance"] == 50000.0

    def _make_resp_src(self, data):
        class Resp:
            def raise_for_status(self): pass
            def json(self): return data
        return Resp()

    def test_all_sources_fail(self):
        with patch.object(bf._session, "get", side_effect=Exception("down")):
            out = bf.price_sources("BTCUSDT", timeout=1)
            assert out == {}

    def test_records_tried(self):
        with patch.object(bf._session, "get",
                          return_value=self._make_resp_src({"price": "50000.0"})):
            bf.price_sources("BTCUSDT", timeout=5)
            assert "binance" in bf._LAST_SOURCES_TRIED


# =====================================================================
# composite_price
# =====================================================================

class TestCompositePrice:
    def test_median_odd(self):
        with patch.object(bf, "price_sources",
                          return_value={"a": 100.0, "b": 101.0, "c": 102.0}):
            assert bf.composite_price("BTCUSDT") == 101.0

    def test_median_even(self):
        with patch.object(bf, "price_sources",
                          return_value={"a": 100.0, "b": 102.0, "c": 104.0, "d": 106.0}):
            assert bf.composite_price("BTCUSDT") == 103.0

    def test_single_source(self):
        with patch.object(bf, "price_sources",
                          return_value={"binance": 50000.0}):
            assert bf.composite_price("BTCUSDT") == 50000.0

    def test_no_sources(self):
        with patch.object(bf, "price_sources", return_value={}):
            assert bf.composite_price("BTCUSDT") is None

    def test_skips_non_finite(self):
        with patch.object(bf, "price_sources",
                          return_value={"a": float("nan"), "b": 100.0, "c": 101.0}):
            assert bf.composite_price("BTCUSDT") == 100.5


# =====================================================================
# prob_above
# =====================================================================

class TestProbAbove:
    def test_basic(self):
        p = bf.prob_above(100.0, 100.0, 0.01, 60)
        assert 0.0 <= p <= 1.0

    def test_spot_above_strike(self):
        p_high = bf.prob_above(110.0, 100.0, 0.01, 60)
        p_low = bf.prob_above(90.0, 100.0, 0.01, 60)
        assert p_high > p_low

    def test_invalid_inputs_nan(self):
        assert math.isnan(bf.prob_above(0, 100, 0.01, 60))
        assert math.isnan(bf.prob_above(100, 0, 0.01, 60))
        assert math.isnan(bf.prob_above(100, 100, 0, 60))
        assert math.isnan(bf.prob_above(100, 100, 0.01, 0))

    def test_spot_equals_strike(self):
        p = bf.prob_above(100.0, 100.0, 0.01, 60)
        assert 0.0 < p < 1.0


# =====================================================================
# _fallback_sources
# =====================================================================

class TestFallbackSources:
    def test_btc_includes_kraken(self):
        sources = bf._fallback_sources("BTC")
        names = [s[0] for s in sources]
        assert "kraken" in names
        assert "okx" in names
        assert "gateio" in names
        assert "coinbase" in names
        assert "redstone" in names

    def test_sol_includes_kraken(self):
        sources = bf._fallback_sources("SOL")
        names = [s[0] for s in sources]
        assert "kraken" in names

    def test_all_have_url_and_picker(self):
        for name, url, pick in bf._fallback_sources("BTC"):
            assert name
            assert url.startswith("http")
            assert callable(pick)

    def test_pickers_work(self):
        sources = bf._fallback_sources("BTC")
        for name, url, pick in sources:
            if name == "okx":
                d = {"data": [{"last": "50000.5"}]}
                assert pick(d) == 50000.5
            elif name == "coinbase":
                d = {"price": "50001.0"}
                assert pick(d) == 50001.0


# =====================================================================
# _klines_symbol
# =====================================================================

class TestKlinesSymbol:
    def test_btcusdt(self):
        assert bf._klines_symbol("BTCUSDT") == "BTCUSDT"

    def test_known_no_suffix(self):
        assert bf._klines_symbol("BTC") == "BTC"

    def test_unknown(self):
        assert bf._klines_symbol("FOOUSDT") is None

    def test_gold_alias(self):
        assert bf._klines_symbol("GOLD") == "PAXGUSDT"

    def test_silver_no_pair(self):
        assert bf._klines_symbol("SILVER") is None

    def test_hype_no_pair(self):
        assert bf._klines_symbol("HYPE") is None


# =====================================================================
# sigma_per_minute
# =====================================================================

class TestSigmaPerMinute:
    def test_basic(self):
        closes = [100.0, 101.0, 102.0, 101.0, 100.0, 99.0, 98.0, 97.0, 98.0, 99.0, 100.0]
        klines = [[i, 0, 0, 0, c, 0] for i, c in enumerate(closes)]
        with patch.object(bf, "get_klines", return_value=klines):
            s = bf.sigma_per_minute("BTCUSDT", lookback=5)
            assert s is not None
            assert s > 0

    def test_not_enough_data(self):
        with patch.object(bf, "get_klines", return_value=[[0, 0, 0, 0, 100, 0]]):
            assert bf.sigma_per_minute("BTCUSDT") is None

    def test_returns_none_on_empty(self):
        with patch.object(bf, "get_klines", return_value=[]):
            assert bf.sigma_per_minute("BTCUSDT") is None


# =====================================================================
# composite_sigma
# =====================================================================

class TestCompositeSigma:
    def test_binance_first(self):
        with patch.object(bf, "sigma_per_minute", return_value=0.005):
            assert bf.composite_sigma("BTCUSDT") == 0.005

    def test_okx_fallback(self):
        class Resp:
            def raise_for_status(self): pass
            def json(self):
                return {"data": [
                    [1, 100, 101, 99, 100, 10],
                    [2, 100, 101, 99, 101, 10],
                    [3, 101, 102, 100, 102, 10],
                    [4, 102, 103, 101, 103, 10],
                    [5, 103, 104, 102, 104, 10],
                    [6, 104, 105, 103, 105, 10],
                ]}
        with patch.object(bf, "sigma_per_minute", return_value=None), \
             patch.object(bf._session, "get", return_value=Resp()):
            s = bf.composite_sigma("BTCUSDT")
            assert s is not None
            assert s > 0

    def test_both_fail(self):
        with patch.object(bf, "sigma_per_minute", return_value=None), \
             patch.object(bf._session, "get", side_effect=Exception("down")):
            assert bf.composite_sigma("BTCUSDT") is None


# =====================================================================
# get_klines
# =====================================================================

class TestGetKlines:
    def test_unknown_symbol(self):
        with patch.object(bf, "_klines_symbol", return_value=None):
            assert bf.get_klines("FOOUSDT") is None

    def test_success(self):
        class Resp:
            def raise_for_status(self): pass
            def json(self):
                return [[1, 100, 101, 99, 100, 10, 0, 0, 0, 0, 0, 0]]
        with patch.object(bf, "_klines_symbol", return_value="BTCUSDT"), \
             patch("binance_feed.requests.get", return_value=Resp()):
            klines = bf.get_klines("BTCUSDT")
            assert klines is not None
            assert len(klines) == 1

    def test_failure(self):
        with patch.object(bf, "_klines_symbol", return_value="BTCUSDT"), \
             patch("binance_feed.requests.get", side_effect=Exception("down")):
            assert bf.get_klines("BTCUSDT") is None


# =====================================================================
# start_ws_streams
# =====================================================================

class TestStartWsStreams:
    def test_already_started(self):
        bf._ws_started = True
        with patch.object(bf.threading, "Thread") as m_thread:
            bf.start_ws_streams(["BTC"])
            m_thread.assert_not_called()

    def test_websockets_not_installed(self):
        bf._ws_started = False
        with patch.dict("sys.modules", {"websockets": None}):
            with patch.object(bf.threading, "Thread") as m_thread:
                bf.start_ws_streams(["BTC"])
                m_thread.assert_not_called()
        assert bf._ws_started is True
