"""Tests for binance_us_client.py - read-only Binance.us authenticated client.

No network, no real credentials. Signing vectors are pinned HMAC hex strings
computed offline with throwaway test keys; one vector cross-checks the
signature published in Binance.us's own docs. Recorded payloads are static
copies of documented response shapes.
"""

import inspect
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import binance_us_client
from binance_us_client import BinanceUSClient, BinanceUSAuthError

FAKE_KEY = "TESTONLY-not-a-real-binance-key-0001"
FAKE_SECRET = "TESTONLY-not-a-real-binance-secret-0123456789abcdef"

# Pinned: HMAC-SHA256 over the percent-encoded "symbol=BTCUSD&timestamp=1700000000000&recvWindow=5000"
# with FAKE_SECRET. Computed offline, hand-checked against the doc vector below.
PINNED_TRADES_SIG = "c05d30d69ea95a294be0b6b1b8ba42ca35b18dd2c779cbcd592049ef9b23d12b"
# Pinned: HMAC-SHA256 over "timestamp=1700000000000&recvWindow=5000" with FAKE_SECRET.
PINNED_ACCOUNT_SIG = "22ac7bca498a8644ac1393da5841030a2e0b71e56d13b16c4393cd1147c7ab16"
# Cross-check against the signature printed in https://docs.binance.us
# ("Signature Authentication", Example 1): this is Binance.us's own published vector.
DOC_SECRET = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
DOC_EXPECTED_SIG = "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"

# RECORDED payloads (documented response shapes), not live calls.
RECORDED_ACCOUNT = {
    "makerCommission": 15,
    "takerCommission": 15,
    "buyerCommission": 0,
    "sellerCommission": 0,
    "canTrade": True,
    "canWithdraw": False,
    "canDeposit": False,
    "updateTime": 1700000000000,
    "accountType": "SPOT",
    "balances": [
        {"asset": "BTC", "free": "0.00121000", "locked": "0.00000000"},
        {"asset": "USD", "free": "125.40000000", "locked": "0.00000000"},
        {"asset": "USDT", "free": "0.01000000", "locked": "0.00000000"},
    ],
}
RECORDED_OPEN_ORDERS = [
    {"symbol": "BTCUSD", "orderId": 12345, "clientOrderId": "abc",
     "price": "40000.00", "origQty": "0.001", "executedQty": "0.00000000",
     "status": "NEW", "timeInForce": "GTC", "type": "LIMIT", "side": "BUY",
     "time": 1700000000000, "isWorking": True},
]
RECORDED_MY_TRADES = [
    {"symbol": "BTCUSD", "id": 98765, "orderId": 12345, "price": "40100.00",
     "qty": "0.001", "quoteQty": "40.10", "commission": "0.00000015",
     "commissionAsset": "BTC", "time": 1700000005000, "isBuyer": True,
     "isMaker": False, "isBestMatch": True},
]


def _client_with_creds(tmp_path):
    """Build a client whose credentials resolve from temp files (600)."""
    key_file = tmp_path / "binance_api_key"
    key_file.write_text(FAKE_KEY + "\n")
    key_file.chmod(0o600)
    return BinanceUSClient(api_key=FAKE_KEY, api_secret=FAKE_SECRET)


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def _fake_session(payload, status_code=200):
    session = MagicMock()
    session.get.return_value = _FakeResponse(payload, status_code)
    return session


# -- (a) signing vectors -------------------------------------------------------

class TestSigningVectors:
    """HMAC hex is a pinned expected value, not a live call."""

    def test_pinned_trades_signature(self):
        client = BinanceUSClient(api_key=FAKE_KEY, api_secret=FAKE_SECRET)
        signed = client.signed_params(
            {"symbol": "BTCUSD", "timestamp": 1700000000000, "recvWindow": 5000})
        assert signed["signature"] == PINNED_TRADES_SIG
        assert len(signed["signature"]) == 64
        assert signed["symbol"] == "BTCUSD"

    def test_pinned_account_signature(self):
        client = BinanceUSClient(api_key=FAKE_KEY, api_secret=FAKE_SECRET)
        signed = client.signed_params(
            {"timestamp": 1700000000000, "recvWindow": 5000})
        assert signed["signature"] == PINNED_ACCOUNT_SIG

    def test_doc_published_vector_matches(self):
        """Reproduce the signature Binance.us prints in its own example."""
        client = BinanceUSClient(api_key="doc-key", api_secret=DOC_SECRET)
        signed = client.signed_params({
            "symbol": "LTCBTC", "side": "BUY", "type": "LIMIT",
            "timeInForce": "GTC", "quantity": 1, "price": 0.1,
            "recvWindow": 5000, "timestamp": 1499827319559,
        })
        assert signed["signature"] == DOC_EXPECTED_SIG

    def test_signature_is_hex_lowercase(self):
        client = BinanceUSClient(api_key=FAKE_KEY, api_secret=FAKE_SECRET)
        sig = client.signed_params({"timestamp": 1700000000000,
                                    "recvWindow": 5000})["signature"]
        assert sig == sig.lower()
        int(sig, 16)  # parses as hex


# -- (b) recorded payloads -> return shape --------------------------------------

class TestRecordedPayloads:
    def test_account_payload(self, tmp_path, monkeypatch):
        client = _client_with_creds(tmp_path)
        client.session = _fake_session(RECORDED_ACCOUNT)
        out = client.get_account()
        assert out["balances"][1]["asset"] == "USD"
        assert float(out["balances"][1]["free"]) == 125.40
        assert out["canTrade"] is True

    def test_open_orders_payload(self, tmp_path):
        client = _client_with_creds(tmp_path)
        client.session = _fake_session(RECORDED_OPEN_ORDERS)
        orders = client.get_open_orders()
        assert isinstance(orders, list)
        assert orders[0]["symbol"] == "BTCUSD"
        assert orders[0]["side"] == "BUY"

    def test_my_trades_payload(self, tmp_path):
        client = _client_with_creds(tmp_path)
        client.session = _fake_session(RECORDED_MY_TRADES)
        trades = client.get_my_trades(symbol="BTCUSD")
        assert trades[0]["id"] == 98765
        # signed URL carries percent-encoded params and the signature
        url = client.session.get.call_args[0][0]
        assert url.startswith("https://api.binance.us/api/v3/myTrades?")
        assert "symbol=BTCUSD" in url
        assert "signature=" in url
        assert "timestamp=" in url
        # X-MBX-APIKEY header present, and never the secret
        headers = client.session.get.call_args[1]["headers"]
        assert headers["X-MBX-APIKEY"] == FAKE_KEY
        assert FAKE_SECRET not in url

    def test_exchange_info_needs_no_key(self, monkeypatch):
        """Public discovery works with no credentials at all."""
        monkeypatch.setattr(binance_us_client.config, "BINANCE_US_API_KEY", "")
        monkeypatch.setattr(binance_us_client.config, "BINANCE_US_API_SECRET", "")
        monkeypatch.setattr(binance_us_client, "_BW_API_KEY_FILE",
                            Path("/nonexistent/binance_api.json"))
        monkeypatch.setattr(binance_us_client, "_BW_SECRET_KEY_FILE",
                            Path("/nonexistent/binance_secret_key.json"))
        client = BinanceUSClient()
        client.session = _fake_session({"symbols": [
            {"symbol": "BTCUSD", "status": "TRADING", "quoteAsset": "USD"},
            {"symbol": "ETHUSD", "status": "TRADING", "quoteAsset": "USD"},
            {"symbol": "BTCUSDT", "status": "HALT", "quoteAsset": "USDT"},
        ]})
        assert client.tradable_symbols() == ["BTCUSD", "ETHUSD"]
        sent_url = client.session.get.call_args[0][0]
        assert "signature=" not in sent_url


# -- (c) fail-closed on missing key file ---------------------------------------

class TestFailClosed:
    def _no_mirror(self, monkeypatch, tmp_path):
        monkeypatch.setattr(binance_us_client.config, "BINANCE_US_API_KEY", "")
        monkeypatch.setattr(binance_us_client.config, "BINANCE_US_API_SECRET", "")
        monkeypatch.setattr(binance_us_client, "_BW_API_KEY_FILE",
                            tmp_path / "missing_key.json")
        monkeypatch.setattr(binance_us_client, "_BW_SECRET_KEY_FILE",
                            tmp_path / "missing_secret.json")

    def test_missing_key_names_the_knob(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        client = BinanceUSClient()
        with pytest.raises(RuntimeError) as exc:
            client.get_account()
        assert "BINANCE_US_API_KEY" in str(exc.value)
        assert FAKE_SECRET not in str(exc.value)

    def test_missing_secret_names_the_knob(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        client = BinanceUSClient(api_key=FAKE_KEY, api_secret="")
        with pytest.raises(RuntimeError) as exc:
            client.get_my_trades()
        assert "BINANCE_US_API_SECRET" in str(exc.value)

    def test_no_traceback_style_error(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        client = BinanceUSClient()
        with pytest.raises(RuntimeError) as exc:
            client.get_open_orders()
        msg = str(exc.value)
        assert "Traceback" not in msg
        assert "~/.secrets/bw/" in msg  # tells the operator where to put it

    def test_auth_error_type(self, tmp_path):
        client = _client_with_creds(tmp_path)
        client.session = _fake_session({"code": -2015, "msg": "bad key"}, status_code=401)
        with pytest.raises(BinanceUSAuthError):
            client.get_account()


# -- (d) read-only guard -------------------------------------------------------

class TestReadOnlyGuard:
    _BANNED = ("place", "cancel", "submit", "create", "replace", "send",
               "edit", "delete", "post", "batch_cancel", "close_position",
               "order_new", "new_order")

    def test_no_order_mutation_public_names(self):
        public = [n for n in vars(binance_us_client) if not n.startswith("_")]
        offenders = [n for n in public
                     if callable(getattr(binance_us_client, n))
                     and any(b in n.lower() for b in self._BANNED)]
        assert offenders == []

    def test_no_write_verbs_in_source(self):
        src = inspect.getsource(binance_us_client)
        for verb in ('"POST"', "'POST'", '"DELETE"', "'DELETE'", '"PUT"', "'PUT'"):
            assert verb not in src
        assert "session.post" not in src
        assert "session.delete" not in src

    def test_only_get_is_sent(self, tmp_path):
        client = _client_with_creds(tmp_path)
        client.session = _fake_session(RECORDED_MY_TRADES)
        client.get_my_trades()
        assert client.session.get.call_count == 1
        assert client.session.post.called is False
        assert client.session.delete.called is False
        assert client.session.put.called is False


# -- (e) dry/live parity -------------------------------------------------------

class TestDryRunParity:
    def test_identical_signing_both_modes(self, monkeypatch):
        for dry in (True, False):
            monkeypatch.setattr(binance_us_client.config, "DRY_RUN", dry)
            client = BinanceUSClient(api_key=FAKE_KEY, api_secret=FAKE_SECRET)
            signed = client.signed_params(
                {"symbol": "BTCUSD", "timestamp": 1700000000000, "recvWindow": 5000})
            assert signed["signature"] == PINNED_TRADES_SIG

    def test_same_return_shape_both_modes(self, monkeypatch, tmp_path):
        results = {}
        for dry in (True, False):
            monkeypatch.setattr(binance_us_client.config, "DRY_RUN", dry)
            client = _client_with_creds(tmp_path)
            client.session = _fake_session(RECORDED_ACCOUNT)
            results[dry] = client.get_account()
        assert results[True] == results[False]

    def test_module_does_not_branch_on_dry_run(self):
        src = inspect.getsource(binance_us_client)
        assert "DRY_RUN" not in src  # one code path, by construction