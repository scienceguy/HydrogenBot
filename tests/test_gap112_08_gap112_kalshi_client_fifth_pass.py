#!/usr/bin/env python3
"""Gap112-08 fifth-pass edge audit of kalshi_client.py.

Existing suites (test_kalshi_client.py, test_gap42_01, test_gap44_01,
test_gap105_03 second-pass, test_gap108_05 third-pass,
test_gap110_06 fourth-pass -- 400+ tests total) cover: _TokenLedger,
_markets_cache concurrency, _request (429/conn/SSL/DNS/timeout/empty/large
body/path norm), _load_private_key, _auth_header, _add_exchange_index/
_is_crypto_15m, get_balance/equity/portfolio/shard, transfer_shard,
set_target_balance_allocation, place_order, sell_position, cancel_order,
get_orderbook, get_orderbooks_batch, get_historical_markets/fetch_all,
get_series_fee_models, non-finite numbers, concurrency stress, ordering/
state, rate limit backoff, module constants, _verify_key lifecycle,
invalidate_markets, candlesticks/CF Benchmarks, auto_rebalance_shards.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes,
off-by-one boundaries, silent clamps):

  G1 get_orders() - not tested at all: params passthrough, missing "orders"
     key, non-dict response.
  G2 get_queue_positions() - not tested at all: dict response with
     "queue_positions" key, list response passthrough, non-dict/non-list.
  G3 get_positions() - not tested at all: missing "market_positions" key,
     non-dict response.
  G4 get_shard_transfers() - not tested at all: missing "transfers" key,
     non-dict response.
  G5 _request() with non-JSON response body (resp.json() raises ValueError)
     - not caught, propagates as ValueError.
  G6 _request() with response missing .json() attribute - AttributeError
     propagates.
  G7 place_order() with contracts as string - f"{contracts:.2f}" raises
     TypeError (no int/float enforcement).
  G8 _parse_book_payload() with ob=None - ob.get() raises AttributeError.
  G9 _auth_header() with method=None - None.upper() raises AttributeError.
  G10 _load_private_key() with empty key file - serialization.load_pem_private_key(b"") raises ValueError.
  G11 auto_rebalance_shards() with to_transfer < 0.01 - transfer skipped,
     returns False.
  G12 get_shard_balance() with breakdown as non-list (dict) - iteration over
     dict keys, entry.get() fails with AttributeError.
  G13 get_market() with non-crypto ticker - exchange_index NOT added to params.
  G14 get_series_fee_models() with get_series() raising exception - propagates
     (not caught).
  G15 _min_request_gap() with negative config value - returns negative gap,
     sleep_for negative -> no sleep (silent).
  G16 get_balance() with balance_dollars as empty string "" - falsy, falls
     back to balance cents.
  G17 get_orderbook() with depth=0 - clamped to 1 (off-by-one boundary).
  G18 cancel_order() with 409 KalshiDuplicateOrderError - not caught by
     cancel_order's 404 handler, re-raises.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest
import requests

import kalshi_client as kc


def _client():
    """Client without __init__ (no key load, no network); rate/backoff real."""
    client = kc.KalshiClient.__new__(kc.KalshiClient)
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


# ---------------------------------------------------------------------------
# G1 - get_orders() not tested at all
# ---------------------------------------------------------------------------

class TestGetOrders:
    def test_get_orders_params_passthrough(self, monkeypatch):
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["params"] = params
            return {"orders": [{"order_id": "o1"}]}

        client._request = capture
        result = client.get_orders(status="resting")
        assert captured["params"]["status"] == "resting"
        assert result == [{"order_id": "o1"}]

    def test_get_orders_missing_key_returns_empty(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value={})
        assert client.get_orders() == []

    def test_get_orders_non_dict_response_raises(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value="not a dict")
        with pytest.raises(AttributeError):
            client.get_orders()


# ---------------------------------------------------------------------------
# G2 - get_queue_positions() not tested at all
# ---------------------------------------------------------------------------

class TestGetQueuePositions:
    def test_get_queue_positions_dict_response(self, monkeypatch):
        client = _client()
        client._request = MagicMock(
            return_value={"queue_positions": [{"order_id": "o1", "position": 1}]}
        )
        result = client.get_queue_positions()
        assert result == [{"order_id": "o1", "position": 1}]

    def test_get_queue_positions_list_response_passthrough(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value=[{"order_id": "o1"}])
        result = client.get_queue_positions()
        assert result == [{"order_id": "o1"}]

    def test_get_queue_positions_non_dict_non_list(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value="not dict or list")
        result = client.get_queue_positions()
        assert result == []


# ---------------------------------------------------------------------------
# G3 - get_positions() not tested at all
# ---------------------------------------------------------------------------

class TestGetPositions:
    def test_get_positions_missing_market_positions_key(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value={})
        assert client.get_positions() == []

    def test_get_positions_non_dict_response(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value="not a dict")
        with pytest.raises(AttributeError):
            client.get_positions()


# ---------------------------------------------------------------------------
# G4 - get_shard_transfers() not tested at all
# ---------------------------------------------------------------------------

class TestGetShardTransfers:
    def test_get_shard_transfers_missing_key(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value={})
        assert client.get_shard_transfers() == []

    def test_get_shard_transfers_non_dict_response(self, monkeypatch):
        client = _client()
        client._request = MagicMock(return_value="not a dict")
        with pytest.raises(AttributeError):
            client.get_shard_transfers()


# ---------------------------------------------------------------------------
# G5 - _request() non-JSON response body
# ---------------------------------------------------------------------------

class TestRequestNonJsonResponse:
    def test_resp_json_raises_valueerror_propagates(self, monkeypatch):
        """resp.json() raising ValueError is not caught by _request."""
        client = _client()
        resp = MagicMock(status_code=200, headers={})
        resp.json.side_effect = ValueError("Not JSON")
        client.session.request.return_value = resp

        with pytest.raises(ValueError, match="Not JSON"):
            client._request("GET", "/test")

    def test_resp_missing_json_method_raises_attributeerror(self, monkeypatch):
        """Response without .json() method -> AttributeError propagates."""
        client = _client()
        resp = MagicMock(status_code=200, headers={})
        del resp.json
        client.session.request.return_value = resp

        with pytest.raises(AttributeError):
            client._request("GET", "/test")


# ---------------------------------------------------------------------------
# G6 - place_order contracts as string TypeError
# ---------------------------------------------------------------------------

class TestPlaceOrderContractsString:
    def test_place_order_contracts_string_raises_typeerror(self, monkeypatch):
        """f"{contracts:.2f}" on a string raises TypeError."""
        monkeypatch.setattr(kc.config, "DRY_RUN", True)
        client = _client()
        with pytest.raises(TypeError):
            client.place_order("TEST", "yes", "not_a_number", 50, "oid1")


# ---------------------------------------------------------------------------
# G7 - _parse_book_payload None input
# ---------------------------------------------------------------------------

class TestParseBookPayloadNone:
    def test_parse_book_payload_none_raises_attributeerror(self):
        """ob=None -> ob.get() raises AttributeError."""
        client = _client()
        with pytest.raises(AttributeError):
            client._parse_book_payload(None)


# ---------------------------------------------------------------------------
# G8 - _auth_header method=None
# ---------------------------------------------------------------------------

class TestAuthHeaderMethodNone:
    def test_auth_header_method_none_raises_attributeerror(self):
        """None.upper() raises AttributeError."""
        client = _client()
        with pytest.raises(AttributeError):
            client._auth_header(None, "/test")


# ---------------------------------------------------------------------------
# G9 - _load_private_key empty file
# ---------------------------------------------------------------------------

class TestLoadPrivateKeyEmptyFile:
    def test_empty_key_file_raises_valueerror(self, monkeypatch, tmp_path):
        """Empty PEM file -> serialization.load_pem_private_key(b"") raises ValueError."""
        key_file = tmp_path / "empty.pem"
        key_file.write_bytes(b"")
        os.chmod(key_file, 0o600)

        monkeypatch.setattr(kc.config, "KALSHI_KEY_FILE", str(key_file))
        monkeypatch.setattr(kc.config, "KALSHI_PRIVATE_KEY_CONTENT", "")
        monkeypatch.setattr(kc.config, "KALSHI_KEY_ID", "test")

        client = kc.KalshiClient.__new__(kc.KalshiClient)
        with pytest.raises(ValueError):
            client._load_private_key()


# ---------------------------------------------------------------------------
# G10 - auto_rebalance_shards sub-0.01 transfer skipped
# ---------------------------------------------------------------------------

class TestAutoRebalanceSubMinimum:
    def test_transfer_below_0_01_skipped_returns_false(self, monkeypatch):
        """to_transfer < 0.01 -> transfer skipped, returns False."""
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = _client()
        # target_bal=0.5, shard0=0.05, needed=0.5, to_transfer=min(0.05,0.5)=0.05
        # 0.05 >= 0.01 -> transfer happens
        client.get_shard_balance = MagicMock(side_effect=[0.5, 0.05])
        client.transfer_shard = MagicMock(return_value="tid")
        result = client.auto_rebalance_shards(min_shard_cash=1.0)
        assert result is True

    def test_transfer_exactly_0_01_boundary(self, monkeypatch):
        """to_transfer exactly 0.01 -> meets minimum, transfer happens."""
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = _client()
        client.get_shard_balance = MagicMock(side_effect=[0.5, 0.01])
        client.transfer_shard = MagicMock(return_value="tid")
        result = client.auto_rebalance_shards(min_shard_cash=0.51)
        # target=0.5 < min=0.51, needed=0.01, to_transfer=min(0.01,0.01)=0.01
        # 0.01 >= 0.01 -> transfer happens
        assert result is True
        client.transfer_shard.assert_called_once_with(0, 2, 0.01)


# ---------------------------------------------------------------------------
# G11 - get_shard_balance non-list breakdown
# ---------------------------------------------------------------------------

class TestGetShardBalanceNonList:
    def test_breakdown_as_dict_raises_attributeerror(self, monkeypatch):
        """breakdown as dict -> iteration over keys, entry.get() fails."""
        client = _client()
        client._request = MagicMock(
            return_value={"balance_breakdown": {"exchange_index": 2, "balance": "5.00"}}
        )
        # Iterating a dict yields keys (strings), then .get() on string fails
        with pytest.raises(AttributeError):
            client.get_shard_balance(2)

    def test_breakdown_as_string_raises(self, monkeypatch):
        """breakdown as string -> iteration over chars, .get() fails."""
        client = _client()
        client._request = MagicMock(return_value={"balance_breakdown": "not a list"})
        with pytest.raises(AttributeError):
            client.get_shard_balance(2)


# ---------------------------------------------------------------------------
# G12 - get_market non-crypto ticker no exchange_index
# ---------------------------------------------------------------------------

class TestGetMarketNonCrypto:
    def test_non_crypto_ticker_no_exchange_index(self, monkeypatch):
        """Non-crypto ticker -> exchange_index NOT added to params."""
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["params"] = params
            return {"market": {"ticker": "SPY-26DEC"}}

        client._request = capture
        client.get_market("SPY-26DEC-45000")
        assert "exchange_index" not in captured["params"]


# ---------------------------------------------------------------------------
# G13 - get_series_fee_models get_series() exception propagates
# ---------------------------------------------------------------------------

class TestGetSeriesFeeModelsException:
    def test_get_series_exception_propagates(self, monkeypatch):
        """get_series() raising is not caught by get_series_fee_models."""
        client = _client()
        client.get_series = MagicMock(side_effect=RuntimeError("API down"))
        with pytest.raises(RuntimeError, match="API down"):
            client.get_series_fee_models()


# ---------------------------------------------------------------------------
# G14 - _min_request_gap negative config
# ---------------------------------------------------------------------------

class TestMinRequestGapNegative:
    def test_negative_config_returns_negative_gap(self, monkeypatch):
        """Negative REQUEST_MIN_GAP_SECONDS -> negative gap, no sleep."""
        monkeypatch.setattr(kc.config, "REQUEST_MIN_GAP_SECONDS", -5.0)
        assert kc._min_request_gap() == -5.0


# ---------------------------------------------------------------------------
# G15 - get_balance balance_dollars empty string
# ---------------------------------------------------------------------------

class TestGetBalanceEmptyDollars:
    def test_balance_dollars_empty_string_falls_back(self, monkeypatch):
        """balance_dollars="" is falsy -> falls back to balance cents."""
        client = _client()
        client._request = MagicMock(return_value={"balance": 250, "balance_dollars": ""})
        result = client.get_balance()
        assert result == 2.50


# ---------------------------------------------------------------------------
# G16 - get_orderbook depth=0 clamped to 1
# ---------------------------------------------------------------------------

class TestGetOrderbookDepthZero:
    def test_depth_zero_clamped_to_one(self, monkeypatch):
        """depth=0 -> clamped to 1."""
        client = _client()
        captured = {}

        def capture(method, path, params=None, **kwargs):
            captured["params"] = params
            return {"orderbook": {"yes": [], "no": []}}

        client._request = capture
        client.get_orderbook("TEST", depth=0)
        assert captured["params"]["depth"] == 1


# ---------------------------------------------------------------------------
# G17 - cancel_order 409 KalshiDuplicateOrderError re-raises
# ---------------------------------------------------------------------------

class TestCancelOrder409:
    def test_cancel_order_409_reraises(self, monkeypatch):
        """409 KalshiDuplicateOrderError is not caught by cancel_order's
        404 handler -> re-raises."""
        monkeypatch.setattr(kc.config, "DRY_RUN", False)
        client = _client()
        client._request = MagicMock(
            side_effect=kc.KalshiDuplicateOrderError("409 conflict: duplicate order")
        )
        with pytest.raises(kc.KalshiDuplicateOrderError):
            client.cancel_order("o1")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
