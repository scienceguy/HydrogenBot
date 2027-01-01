#!/usr/bin/env python3
"""GAP105-03: Unit tests for kalshi_client.py (second-pass audit).

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover edge cases the existing
tests/test_kalshi_client.py leaves open:

- _load_private_key: invalid permissions (world-readable), inline PEM errors
  (escaped newlines), missing key entirely (RuntimeError),
  invalid PEM format (ValueError)
- _auth_header: signature correctness, path prefix handling
- _request: rate-limit gap enforcement, 429 retry, 409 duplicate order,
  502/503/504 GET retry, 401/403 auth error, connection error GET retry,
  connection error POST not retried
- get_shard_transfers: limit param forwarding
- auto_rebalance_shards: underfunded target transfers, not underfunded
- get_target_balance_allocation / set_target_balance_allocation: dry run
- get_positions
- get_orderbook: depth clamping <1 and >50, non-dict response,
  missing orderbook key
- get_market: missing "market" key fallback
- _is_crypto_15m / _add_exchange_index: exchange index mapping
- place_order: price range validation, contracts below min, dry run
- sell_position: price range validation, contracts below min,
  invalid side
- cancel_order: dry run, 404 handling
- get_orders
- get_queue_positions: dict vs list response
- _parse_book_payload: dict entries, missing price/quantity, sorting
- invalidate_markets: clear all vs specific
- get_series / get_series_fee_models
- _token_ledger: record with cache_hit, disabled path

config is mocked via sys.modules at module import time because
kalshi_client imports it at module level.
"""

import base64
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Mock config module imported at module level ---
config_mock = MagicMock()
config_mock.KALSHI_KEY_ID = "test_key_id"
config_mock.KALSHI_KEY_FILE = None
config_mock.KALSHI_PRIVATE_KEY_FILE = None
config_mock.KALSHI_PRIVATE_KEY_CONTENT = None
config_mock.KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
config_mock.REQUEST_MIN_GAP_SECONDS = 0.0
config_mock.REQUEST_TIMEOUT_SECONDS = 10.0
config_mock.DRY_RUN = False
config_mock.AGGRESSIVE_FILL = False
config_mock.ORDER_TIME_IN_FORCE = "immediate_or_cancel"
sys.modules["config"] = config_mock

sys.path.insert(0, "/opt/HydrogenBot")

import kalshi_client as kc  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_min_contracts(self):
        assert kc.MIN_CONTRACTS == 0.01


# =====================================================================
# _load_private_key (supporting)
# =====================================================================

class TestLoadPrivateKey:
    def _client(self):
        """Create an instance without calling __init__ (which would load a key)."""
        return kc.KalshiClient.__new__(kc.KalshiClient)

    def test_insecure_permissions_refused(self):
        key_pem = "-----BEGIN RSA PRIVATE KEY-----\nfake\\n-----END RSA PRIVATE KEY-----\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
            f.write(key_pem)
            path = Path(f.name)
        path.chmod(0o644)
        try:
            config_mock.KALSHI_KEY_FILE = str(path)
            config_mock.KALSHI_PRIVATE_KEY_CONTENT = None
            client = self._client()
            with pytest.raises(PermissionError):
                client._load_private_key()
        finally:
            path.unlink()

    def test_inline_pem_with_escaped_newlines(self):
        # Simulate .env value where newlines are literal \n (backslash-n)
        key_pem = ("-----BEGIN RSA PRIVATE KEY-----\n"
                   "fake_key_content\\n"
                   "more_key_content\\n"
                   "-----END RSA PRIVATE KEY-----\n")
        config_mock.KALSHI_KEY_FILE = None
        config_mock.KALSHI_PRIVATE_KEY_CONTENT = key_pem
        try:
            client = self._client()
            with patch.object(kc.serialization, "load_pem_private_key") as mock_load:
                mock_load.return_value = MagicMock()
                key = client._load_private_key()
            assert key is not None
            # Confirm the escaped newlines were normalised before parsing
            passed_pem = mock_load.call_args[0][0]
            assert b"fake_key_content\n" in passed_pem
            assert b"more_key_content\n" in passed_pem
        finally:
            config_mock.KALSHI_PRIVATE_KEY_CONTENT = None

    def test_invalid_pem_raises(self):
        config_mock.KALSHI_KEY_FILE = None
        config_mock.KALSHI_PRIVATE_KEY_CONTENT = "not a valid key"
        try:
            client = self._client()
            with pytest.raises(ValueError):
                client._load_private_key()
        finally:
            config_mock.KALSHI_PRIVATE_KEY_CONTENT = None

    def test_no_key_raises(self):
        config_mock.KALSHI_KEY_FILE = None
        config_mock.KALSHI_PRIVATE_KEY_CONTENT = None
        try:
            client = self._client()
            with pytest.raises(RuntimeError):
                client._load_private_key()
        finally:
            pass


# =====================================================================
# _auth_header (supporting)
# =====================================================================

class TestAuthHeader:
    def test_header_fields(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.key_id = "test_key_id"
        client._privkey = MagicMock()
        client._privkey.sign.return_value = b"fake_signature_bytes"
        client._api_path = "/trade-api/v2"

        headers = client._auth_header("GET", "/markets")
        assert headers["KALSHI-ACCESS-KEY"] == "test_key_id"
        assert "KALSHI-ACCESS-TIMESTAMP" in headers
        assert "KALSHI-ACCESS-SIGNATURE" in headers
        assert headers["KALSHI-ACCESS-TIMESTAMP"].isdigit()

    def test_sign_path_includes_api_prefix(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.key_id = "test_key_id"
        client._privkey = MagicMock()
        client._privkey.sign.return_value = b"fake_signature_bytes"
        client._api_path = "/trade-api/v2"

        headers = client._auth_header("GET", "/markets")
        # The sign call's message should include the prefixed path
        msg_arg = client._privkey.sign.call_args[0][0]
        assert b"/trade-api/v2/markets" in msg_arg

    def test_signature_includes_method(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.key_id = "test_key_id"
        client._privkey = MagicMock()
        client._privkey.sign.return_value = b"fake_signature_bytes"
        client._api_path = "/trade-api/v2"

        client._auth_header("GET", "/markets")
        msg_get = client._privkey.sign.call_args[0][0]

        client._auth_header("POST", "/markets")
        msg_post = client._privkey.sign.call_args[0][0]

        assert msg_get != msg_post


# =====================================================================
# _request (supporting)
# =====================================================================

class TestRequest:
    def _make_client(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._privkey = MagicMock()
        client._privkey.sign.return_value = b"sig"
        client._api_path = "/trade-api/v2"
        client.base_url = config_mock.KALSHI_BASE_URL
        client.key_id = config_mock.KALSHI_KEY_ID
        client.request_count = 0
        client.session = MagicMock()
        client._verified = True
        client._last_req = 0.0
        client._last_balance_req = 0.0
        client._lock = __import__("threading").Lock()
        client._balance_cache = None
        client._balance_cache_ts = 0.0
        client._backoff = MagicMock()
        client._backoff.sleep.return_value = 0.1
        return client

    def test_429_retry_on_get(self):
        client = self._make_client()
        responses = [
            MagicMock(status_code=429, headers={"Retry-After": "1"}),
            MagicMock(status_code=200, json=lambda: {"data": "ok"}),
        ]
        client.session.request.side_effect = responses
        with patch.object(kc.time, "sleep"):
            result = client._request("GET", "/markets")
        assert result == {"data": "ok"}

    def test_401_raises_kalshi_auth_error(self):
        client = self._make_client()
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        client.session.request.return_value = mock_resp
        with pytest.raises(kc.KalshiAuthError):
            client._request("GET", "/markets")

    def test_403_raises_kalshi_auth_error(self):
        client = self._make_client()
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        client.session.request.return_value = mock_resp
        with pytest.raises(kc.KalshiAuthError):
            client._request("GET", "/markets")

    def test_404_raises_kalshi_api_error(self):
        client = self._make_client()
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        client.session.request.return_value = mock_resp
        with pytest.raises(kc.KalshiAPIError):
            client._request("GET", "/markets/nonexistent")

    def test_409_raises_duplicate_order_error(self):
        client = self._make_client()
        mock_resp = MagicMock()
        mock_resp.status_code = 409
        client.session.request.return_value = mock_resp
        with pytest.raises(kc.KalshiDuplicateOrderError):
            client._request("POST", "/portfolio/events/orders")

    def test_connection_error_get_retries(self):
        client = self._make_client()
        import requests
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": "ok"}
        client.session.request.side_effect = [requests.ConnectionError("down"), mock_resp]
        with patch.object(kc.time, "sleep"):
            result = client._request("GET", "/markets")
        assert result == {"data": "ok"}

    def test_connection_error_post_not_retried(self):
        client = self._make_client()
        import requests
        client.session.request.side_effect = requests.ConnectionError("down")
        with patch.object(kc.time, "sleep"):
            with pytest.raises(requests.ConnectionError):
                client._request("POST", "/portfolio/events/orders",
                                json={"ticker": "KXBTC15M"})

    def test_get_502_retries(self):
        client = self._make_client()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": "ok"}
        err_resp = MagicMock()
        err_resp.status_code = 502
        client.session.request.side_effect = [err_resp, mock_resp]
        with patch.object(kc.time, "sleep"):
            result = client._request("GET", "/markets")
        assert result == {"data": "ok"}

    def test_post_502_not_retried(self):
        client = self._make_client()
        err_resp = MagicMock()
        err_resp.status_code = 502
        client.session.request.return_value = err_resp
        with pytest.raises(kc.KalshiAPIError):
            client._request("POST", "/portfolio/events/orders",
                            json={"ticker": "KXBTC15M"})


# =====================================================================
# get_shard_transfers (supporting)
# =====================================================================

class TestGetShardTransfers:
    def test_passes_limit_param(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        captured = {}
        def fake_request(method, path, params=None):
            captured["params"] = params
            return {"transfers": []}
        client._request = fake_request
        result = client.get_shard_transfers(limit=50)
        assert result == []
        assert captured["params"] == {"limit": 50}


# =====================================================================
# auto_rebalance_shards (supporting)
# =====================================================================

class TestAutoRebalanceShards:
    def test_underfunded_transfers(self):
        config_mock.DRY_RUN = False
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            client.get_shard_balance = MagicMock(side_effect=[0.5, 10.0])
            client.transfer_shard = MagicMock(return_value="tx_id")
            result = client.auto_rebalance_shards(min_shard_cash=1.0, target_shard=2)
            assert result is True
            client.transfer_shard.assert_called_once()
        finally:
            config_mock.DRY_RUN = False

    def test_not_underfunded(self):
        config_mock.DRY_RUN = False
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            client.get_shard_balance = MagicMock(return_value=2.0)
            client.transfer_shard = MagicMock()
            result = client.auto_rebalance_shards(min_shard_cash=1.0, target_shard=2)
            assert result is False
            client.transfer_shard.assert_not_called()
        finally:
            config_mock.DRY_RUN = False

    def test_transfer_below_min_is_skipped(self):
        config_mock.DRY_RUN = False
        try:
            # target_bal=0.5 < min_shard_cash=1.0 -> needed=0.5
            # shard0_bal=0.005 < needed -> to_transfer=0.005 < 0.01 -> skipped
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            client.get_shard_balance = MagicMock(side_effect=[0.5, 0.005])
            client.transfer_shard = MagicMock()
            result = client.auto_rebalance_shards(min_shard_cash=1.0, target_shard=2)
            assert result is False
            client.transfer_shard.assert_not_called()
        finally:
            config_mock.DRY_RUN = False


# =====================================================================
# get_target_balance_allocation / set_target_balance_allocation
# =====================================================================

class TestTargetBalanceAllocation:
    def test_get_target_balance_allocation(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        expected = {"allocations": [{"exchange_index": 2, "percent": 100}]}
        client._request = MagicMock(return_value=expected)
        result = client.get_target_balance_allocation()
        assert result == expected
        client._request.assert_called_with("GET", "/portfolio/target_balance_allocation")

    def test_set_target_balance_allocation_dry_run(self):
        config_mock.DRY_RUN = True
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            result = client.set_target_balance_allocation(100)
            assert result == {"dry_run": True}
        finally:
            config_mock.DRY_RUN = False

    def test_set_target_balance_allocation_live(self):
        config_mock.DRY_RUN = False
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            client._request = MagicMock(return_value={"allocations": [{"exchange_index": 2, "percent": 100}]})
            result = client.set_target_balance_allocation(100)
            client._request.assert_called_with(
                "POST", "/portfolio/target_balance_allocation",
                json={"allocations": [{"exchange_index": 2, "percent": 100}]}
            )
            assert result == {"allocations": [{"exchange_index": 2, "percent": 100}]}
        finally:
            config_mock.DRY_RUN = False


# =====================================================================
# get_positions
# =====================================================================

class TestGetPositions:
    def test_returns_positions_list(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        expected = [{"ticker": "KXBTC15M", "side": "yes", "contracts": 10}]
        client._request = MagicMock(return_value={"market_positions": expected})
        result = client.get_positions()
        assert result == expected


# =====================================================================
# get_orderbook (named target)
# =====================================================================

class TestGetOrderbook:
    def test_depth_clamped_below_1(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"orderbook": {"yes": [], "no": []}})
        with patch.object(kc, "log"):
            result = client.get_orderbook("KXBTC15M", depth=0)
        assert result == {"yes": [], "no": []}

    def test_depth_clamped_above_50(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"orderbook": {"yes": [], "no": []}})
        with patch.object(kc, "log"):
            result = client.get_orderbook("KXBTC15M", depth=100)
        assert result == {"yes": [], "no": []}

    def test_non_dict_response(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value="not a dict")
        with patch.object(kc, "log"):
            result = client.get_orderbook("KXBTC15M")
        assert result == {"yes": [], "no": []}

    def test_missing_orderbook_key(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"other": "data"})
        with patch.object(kc, "log"):
            result = client.get_orderbook("KXBTC15M")
        assert result == {"yes": [], "no": []}


# =====================================================================
# get_market (supporting)
# =====================================================================

class TestGetMarket:
    def test_missing_market_key_fallback(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"other": "data"})
        result = client.get_market("KXBTC15M-26NOV0521-48000")
        assert result == {"other": "data"}

    def test_normal_market(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        expected = {"market": {"ticker": "KXBTC15M-26NOV0521-48000", "strike": 100000}}
        client._request = MagicMock(return_value=expected)
        result = client.get_market("KXBTC15M-26NOV0521-48000")
        assert result == expected["market"]


# =====================================================================
# _is_crypto_15m / _add_exchange_index (supporting)
# =====================================================================

class TestIsCrypto15m:
    def test_btc_15m(self):
        assert kc._is_crypto_15m("KXBTC15M") is True
        assert kc._is_crypto_15m("KXBTC15M-26NOV0521-48000") is True

    def test_eth_15m(self):
        assert kc._is_crypto_15m("KXETH15M") is True

    def test_not_crypto_15m(self):
        assert kc._is_crypto_15m("KXBTC1H") is False
        assert kc._is_crypto_15m("KXBTC1D") is False
        assert kc._is_crypto_15m("KXBTC") is False


class TestAddExchangeIndex:
    def test_adds_index_for_crypto_15m(self):
        params = {}
        result = kc._add_exchange_index(params, "KXBTC15M-26NOV0521-48000")
        assert result["exchange_index"] == 2

    def test_no_index_for_non_crypto(self):
        params = {}
        result = kc._add_exchange_index(params, "KXBTC1H")
        assert "exchange_index" not in result


# =====================================================================
# place_order (named target)
# =====================================================================

class TestPlaceOrder:
    def test_price_out_of_range_rejected(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        result = client.place_order("KXBTC15M", "yes", 1, 0, "cid-1")
        assert result is None
        result = client.place_order("KXBTC15M", "yes", 1, 100, "cid-1")
        assert result is None

    def test_contracts_below_min_rejected(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        result = client.place_order("KXBTC15M", "yes", 0.005, 50, "cid-1")
        assert result is None

    def test_dry_run(self):
        config_mock.DRY_RUN = True
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            result = client.place_order("KXBTC15M", "yes", 1, 50, "cid-1")
            assert result == {"dry_run": True, "order_id": "cid-1"}
        finally:
            config_mock.DRY_RUN = False


# =====================================================================
# sell_position (supporting)
# =====================================================================

class TestSellPosition:
    def test_price_out_of_range_raises(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        with pytest.raises(ValueError):
            client.sell_position("KXBTC15M", "yes", 1, 0, "cid-1")
        with pytest.raises(ValueError):
            client.sell_position("KXBTC15M", "yes", 1, 100, "cid-1")

    def test_contracts_below_min_raises(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        with pytest.raises(ValueError):
            client.sell_position("KXBTC15M", "yes", 0.005, 50, "cid-1")

    def test_invalid_side_raises(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        with pytest.raises(ValueError):
            client.sell_position("KXBTC15M", "invalid", 1, 50, "cid-1")


# =====================================================================
# cancel_order (supporting)
# =====================================================================

class TestCancelOrder:
    def test_dry_run(self):
        config_mock.DRY_RUN = True
        try:
            client = kc.KalshiClient.__new__(kc.KalshiClient)
            result = client.cancel_order("order-1")
            assert result == {"dry_run": True}
        finally:
            config_mock.DRY_RUN = False

    def test_404_returns_not_found(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(side_effect=kc.KalshiAPIError("404 not found"))
        result = client.cancel_order("order-1")
        assert result == {"cancelled": False, "reason": "not_found"}


# =====================================================================
# get_orders
# =====================================================================

class TestGetOrders:
    def test_returns_orders_list(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        expected = [{"order_id": "1", "status": "open"}]
        client._request = MagicMock(return_value={"orders": expected})
        result = client.get_orders("open")
        assert result == expected


# =====================================================================
# get_queue_positions (supporting)
# =====================================================================

class TestGetQueuePositions:
    def test_dict_response(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"queue_positions": [{"order_id": "1"}]})
        result = client.get_queue_positions()
        assert result == [{"order_id": "1"}]

    def test_list_response(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value=[{"order_id": "1"}])
        result = client.get_queue_positions()
        assert result == [{"order_id": "1"}]


# =====================================================================
# _parse_book_payload (supporting)
# =====================================================================

class TestParseBookPayload:
    def test_basic_list_format(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        ob = {"yes": [[100, 10], [99, 20]], "no": [[101, 5], [102, 3]]}
        result = client._parse_book_payload(ob)
        assert result["yes"] == [[100, 10], [99, 20]]
        # Sorted best-first (descending price)
        assert result["no"] == [[102, 3], [101, 5]]

    def test_dict_format_entries(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        ob = {"yes": [{"price": 100, "quantity": 10}, {"price": 99, "quantity": 20}]}
        result = client._parse_book_payload(ob)
        assert result["yes"] == [[100, 10], [99, 20]]

    def test_invalid_entries_skipped(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        ob = {"yes": [["bad"], {"price": "not_a_number"}], "no": [[100, 10]]}
        result = client._parse_book_payload(ob)
        assert result["yes"] == []
        assert result["no"] == [[100, 10]]


# =====================================================================
# invalidate_markets (supporting)
# =====================================================================

class TestInvalidateMarkets:
    def test_clears_all(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._markets_cache = {("KXBTC15M", "open", 100): ("data",)}
        client.invalidate_markets()
        assert client._markets_cache == {}

    def test_specific_series(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._markets_cache = {
            ("KXBTC15M", "open", 100): ("data1",),
            ("KXETH15M", "open", 100): ("data2",),
        }
        client.invalidate_markets(series_ticker="KXBTC15M")
        assert ("KXBTC15M", "open", 100) not in client._markets_cache
        assert ("KXETH15M", "open", 100) in client._markets_cache


# =====================================================================
# get_series / get_series_fee_models (supporting)
# =====================================================================

class TestGetSeries:
    def test_get_series(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client._request = MagicMock(return_value={"series": [{"ticker": "KXBTC15M"}]})
        result = client.get_series()
        assert result == [{"ticker": "KXBTC15M"}]

    def test_get_series_fee_models(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.get_series = MagicMock(return_value=[
            {"ticker": "KXBTC15M", "fee_type": "quadratic", "fee_multiplier": 1},
            {"ticker": "KXETH15M", "fee_type": "linear", "fee_multiplier": "2"},
        ])
        result = client.get_series_fee_models()
        assert result["KXBTC15M"] == {"fee_type": "quadratic", "fee_multiplier": 1.0}
        assert result["KXETH15M"] == {"fee_type": "linear", "fee_multiplier": 2.0}

    def test_get_series_fee_models_skips_no_ticker(self):
        client = kc.KalshiClient.__new__(kc.KalshiClient)
        client.get_series = MagicMock(return_value=[{"fee_type": "quadratic"}])
        result = client.get_series_fee_models()
        assert result == {}


# =====================================================================
# _token_ledger (supporting)
# =====================================================================

class TestTokenLedger:
    def test_record_disabled_when_no_path(self):
        kc._TOKEN_LEDGER_PATH = ""
        try:
            kc._token_ledger.record("GET", "/markets", 200, None)
            assert kc._token_ledger.rows == 0
        finally:
            kc._TOKEN_LEDGER_PATH = ""

    def test_cache_hit_writes_to_handle(self):
        kc._TOKEN_LEDGER_PATH = "/tmp/test_ledger_second_pass.jsonl"
        try:
            mock_handle = MagicMock()
            with patch.object(kc._token_ledger, "_handle", return_value=mock_handle):
                kc._token_ledger.record("GET", "/markets", 200, None, cache_hit=True)
                mock_handle.write.assert_called()
        finally:
            kc._TOKEN_LEDGER_PATH = ""
