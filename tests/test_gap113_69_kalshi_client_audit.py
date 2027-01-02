#!/usr/bin/env python3
"""Gap113-69 sixth-pass (deep edge) audit of kalshi_client.py.

Open edges left by prior passes (test_kalshi_client, second/third/fourth/
fifth pass): static price-conversion helpers (no_price_to_api_price,
yes_price_to_api_price, api_price_to_internal_no) are uncovered entirely;
transfer_interindex alias; fetch_all_historical_markets pagination termination;
get_orderbooks_batch empty-list short-circuit; get_cfbenchmarks_history
timestamp anchor; get_market_candlesticks passthrough; get_series passthrough;
get_target_balance_allocation passthrough; get_market passthrough; auto_rebalance
dry-run skip. This file pins only those.
"""
import threading
from unittest.mock import MagicMock

import pytest

import kalshi_client as kc
from kalshi_client import KalshiClient


def _client():
    client = KalshiClient.__new__(KalshiClient)
    client._privkey = MagicMock()
    client._privkey.sign.return_value = b"sig"
    client._api_path = "/trade-api/v2"
    client.base_url = "https://example.com/trade-api/v2"
    client.key_id = "test_key_id"
    client.request_count = 0
    client.session = MagicMock()
    client._verified = True
    client._last_req = 0.0
    client._last_balance_req = 0.0
    client._lock = threading.Lock()
    client._balance_cache = None
    client._balance_cache_ts = 0.0
    client._backoff = kc.rate_limit.Backoff(base=0.7, cap=30.0, max_attempts=5)
    client._markets_cache = {}
    client._markets_cache_lock = threading.Lock()
    return client


# --- static price helpers ---
class TestPriceHelpers:
    def test_no_price_valid(self):
        assert KalshiClient.no_price_to_api_price(85) == "0.1500"

    def test_no_price_boundary_1(self):
        assert KalshiClient.no_price_to_api_price(1) == "0.9900"

    def test_no_price_boundary_99(self):
        assert KalshiClient.no_price_to_api_price(99) == "0.0100"

    def test_no_price_invalid_raises(self):
        with pytest.raises(ValueError):
            KalshiClient.no_price_to_api_price(0)
        with pytest.raises(ValueError):
            KalshiClient.no_price_to_api_price(100)

    def test_yes_price_valid(self):
        assert KalshiClient.yes_price_to_api_price(61) == "0.6100"

    def test_yes_price_invalid_raises(self):
        with pytest.raises(ValueError):
            KalshiClient.yes_price_to_api_price(0)

    def test_api_price_to_internal_no_complement(self):
        assert KalshiClient.api_price_to_internal_no(15, is_complement=True) == 85

    def test_api_price_to_internal_no_direct(self):
        assert KalshiClient.api_price_to_internal_no(85, is_complement=False) == 85

    def test_api_price_to_internal_no_invalid_raises(self):
        with pytest.raises(ValueError):
            KalshiClient.api_price_to_internal_no(0)


# --- transfer_interindex alias ---
class TestTransferInterindex:
    def test_alias_delegates(self, monkeypatch):
        client = _client()
        captured = {}

        def fake(src, dst, amt):
            captured.update(src=src, dst=dst, amt=amt)
            return "tid-1"

        client.transfer_shard = fake
        assert client.transfer_interindex(0, 2, 5.0) == "tid-1"
        assert captured == {"src": 0, "dst": 2, "amt": 5.0}


# --- get_series ---
class TestGetSeries:
    def test_passthrough(self):
        client = _client()
        client._request = MagicMock(return_value={"series": [{"ticker": "S"}]})
        assert client.get_series(limit=5) == [{"ticker": "S"}]

    def test_missing_key(self):
        client = _client()
        client._request = MagicMock(return_value={})
        assert client.get_series() == []


# --- get_target_balance_allocation ---
class TestGetTargetBalanceAllocation:
    def test_passthrough(self):
        client = _client()
        client._request = MagicMock(return_value={"allocations": []})
        assert client.get_target_balance_allocation() == {"allocations": []}


# --- get_market ---
class TestGetMarket:
    def test_returns_market_key(self):
        client = _client()
        client._request = MagicMock(return_value={"market": {"ticker": "T"}})
        assert client.get_market("T") == {"ticker": "T"}

    def test_fallback_whole_response(self):
        client = _client()
        client._request = MagicMock(return_value={"ticker": "T"})
        assert client.get_market("T") == {"ticker": "T"}


# --- get_orderbooks_batch empty ---
class TestGetOrderbooksBatchEmpty:
    def test_empty_list_no_request(self):
        client = _client()
        client._request = MagicMock()
        assert client.get_orderbooks_batch([]) == {}
        client._request.assert_not_called()


# --- fetch_all_historical_markets pagination ---
class TestFetchAllHistorical:
    def test_stops_on_empty_page(self):
        client = _client()
        client.get_historical_markets = MagicMock(return_value={"markets": [], "cursor": ""})
        assert client.fetch_all_historical_markets(limit=10) == []

    def test_stops_when_no_cursor(self):
        client = _client()
        client.get_historical_markets = MagicMock(return_value={"markets": [{"m": 1}], "cursor": ""})
        assert client.fetch_all_historical_markets(limit=5) == [{"m": 1}]

    def test_respects_limit(self):
        client = _client()
        client.get_historical_markets = MagicMock(return_value={"markets": [{"m": 1}, {"m": 2}], "cursor": "c"})
        out = client.fetch_all_historical_markets(limit=2)
        assert len(out) == 2


# --- get_market_candlesticks ---
class TestCandlesticks:
    def test_passthrough_params(self):
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["path"] = path
            captured["params"] = params
            return {"candles": []}

        client._request = capture
        client.get_market_candlesticks("T", 100, 200, period_interval=60, limit=5)
        assert captured["path"] == "/historical/markets/T/candlesticks"
        assert captured["params"]["start_ts"] == 100
        assert captured["params"]["period_interval"] == 60


# --- get_cfbenchmarks_history timestamp anchor ---
class TestCFBenchmarksHistory:
    def test_empty_timestamp_omitted(self):
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["params"] = params
            return {}

        client._request = capture
        client.get_cfbenchmarks_history("BRTI", "HOUR", "")
        assert "timestamp" not in captured["params"]

    def test_timestamp_included(self):
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["params"] = params
            return {}

        client._request = capture
        client.get_cfbenchmarks_history("BRTI", "HOUR", "2027-01-01T00:00:00Z")
        assert captured["params"]["timestamp"] == "2027-01-01T00:00:00Z"


# --- auto_rebalance dry run skip ---
class TestAutoRebalanceDryRun:
    def test_dry_run_returns_false(self, monkeypatch):
        import config as _cfg
        monkeypatch.setattr(_cfg, "DRY_RUN", True, raising=False)
        client = _client()
        assert client.auto_rebalance_shards() is False
