"""GAP113-55 deep edge audit: binance_us_client.py (DRY, test-only).

Complements tests/test_binance_us_client.py and
tests/test_gap108_21_gap108_binance_us_client_third_pass.py with edges those
suites leave open. Pure/mocked fixtures only; no network/keys/services.
ASCII only.
"""

import hashlib
import hmac
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import binance_us_client as b
from binance_us_client import (
    BASE_URL,
    BinanceUSAuthError,
    BinanceUSClient,
    RECV_WINDOW_MS,
)

FAKE_KEY = "TESTONLY-not-a-real-binance-key-0001"
FAKE_SECRET = "TESTONLY-not-a-real-binance-secret-0123456789abcdef"


def _client(key=FAKE_KEY, secret=FAKE_SECRET):
    return BinanceUSClient(api_key=key, api_secret=secret)


class _Resp:
    def __init__(self, payload=None, status=200, text=None, invalid_json=False):
        self.status_code = status
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")
        self._payload = payload
        self._invalid_json = invalid_json

    def json(self):
        if self._invalid_json:
            raise ValueError("No JSON object could be decoded")
        return self._payload


class _FakeSession:
    def __init__(self, payload=None, status=200, text=None, invalid_json=False):
        self.payload = payload
        self.status = status
        self.text = text
        self.invalid_json = invalid_json
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _Resp(self.payload, self.status, self.text, self.invalid_json)


# ---------------------------------------------------------------------------
# Constants / construction
# ---------------------------------------------------------------------------


def test_constants_and_construction():
    assert BASE_URL == "https://api.binance.us"
    assert RECV_WINDOW_MS == 5000
    c = BinanceUSClient()
    assert c.base_url == BASE_URL
    assert c._api_key == ""
    assert c._api_secret == ""
    assert c.session is not None
    assert BinanceUSAuthError.__mro__ and issubclass(BinanceUSAuthError, RuntimeError)


# ---------------------------------------------------------------------------
# _credentials resolution / caching / errors
# ---------------------------------------------------------------------------


def test_credentials_returns_passed_values_without_resolution():
    c = _client()
    assert c._credentials() == (FAKE_KEY, FAKE_SECRET)
    # cached: second call stable
    assert c._credentials() == (FAKE_KEY, FAKE_SECRET)


def test_credentials_resolves_from_config_and_caches(monkeypatch):
    monkeypatch.setattr(b.config, "BINANCE_US_API_KEY", "CFG-K", raising=False)
    monkeypatch.setattr(b.config, "BINANCE_US_API_SECRET", "CFG-S", raising=False)
    c = BinanceUSClient()
    assert c._credentials() == ("CFG-K", "CFG-S")
    # cached into instance
    assert c._api_key == "CFG-K"
    assert c._api_secret == "CFG-S"


def _patch_no_credentials(monkeypatch):
    """Force the credential resolver to yield nothing (deterministic missing path)."""
    monkeypatch.setattr(b, "_load_credential", lambda *a, **k: "")


def test_credentials_missing_key_raises_runtime_error_naming_knob(monkeypatch):
    _patch_no_credentials(monkeypatch)
    c = BinanceUSClient()
    with pytest.raises(RuntimeError) as exc:
        c._credentials()
    msg = str(exc.value)
    assert "BINANCE_US_API_KEY" in msg
    assert FAKE_KEY not in msg
    assert FAKE_SECRET not in msg


def test_credentials_missing_secret_raises_runtime_error_naming_knob(monkeypatch):
    _patch_no_credentials(monkeypatch)
    c = BinanceUSClient(api_key="CFG-K")
    with pytest.raises(RuntimeError) as exc:
        c._credentials()
    msg = str(exc.value)
    assert "BINANCE_US_API_SECRET" in msg
    assert "binance_secret_key.json" in msg


def test_credentials_does_not_raise_auth_error(monkeypatch):
    _patch_no_credentials(monkeypatch)
    c = BinanceUSClient()
    with pytest.raises(RuntimeError):
        c._credentials()
    # never BinanceUSAuthError
    try:
        c2 = BinanceUSClient()
        c2._credentials()
    except BinanceUSAuthError:
        pytest.fail("should be RuntimeError not auth error")
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# signed_params edge cases
# ---------------------------------------------------------------------------


def test_signed_params_does_not_mutate_input():
    params = {"symbol": "BTCUSD", "limit": 5}
    original = dict(params)
    _client().signed_params(params)
    assert params == original


def test_signed_params_deterministic():
    a = _client().signed_params({"a": 1, "b": 2})
    b2 = _client().signed_params({"a": 1, "b": 2})
    assert a == b2


def test_signed_params_missing_credentials_raises(monkeypatch):
    _patch_no_credentials(monkeypatch)
    c = BinanceUSClient()
    with pytest.raises(RuntimeError):
        c.signed_params({"timestamp": 1})


def test_signed_params_signature_length_64_hex():
    signed = _client().signed_params({"timestamp": 1})
    sig = signed["signature"]
    assert len(sig) == 64
    int(sig, 16)  # valid hex


# ---------------------------------------------------------------------------
# _get edge cases
# ---------------------------------------------------------------------------


def test_get_returns_parsed_json_and_uses_base_url():
    client = _client()
    session = _FakeSession({"foo": "bar"})
    client.session = session
    out = client._get("/api/v3/x", {"a": 1})
    assert out == {"foo": "bar"}
    url, kwargs = session.calls[-1]
    assert url.startswith("https://api.binance.us/api/v3/x?")
    assert kwargs["timeout"] == 10
    assert kwargs["headers"] == {"X-MBX-APIKEY": FAKE_KEY}


def test_get_propagates_auth_error():
    client = _client()
    session = _FakeSession({"msg": "bad"}, status=401)
    client.session = session
    with pytest.raises(BinanceUSAuthError):
        client._get("/api/v3/x", {})


# ---------------------------------------------------------------------------
# _handle edge cases
# ---------------------------------------------------------------------------


def test_handle_200_none_payload_returns_none():
    assert _client()._handle(_Resp(None, status=200), "GET /x") is None


def test_handle_200_invalid_json_short_text():
    out = _client()._handle(
        _Resp(None, status=200, text="short", invalid_json=True), "GET /x"
    )
    assert out == {"code": 200, "msg": "short"}


def test_handle_401_message_includes_what_and_status():
    with pytest.raises(BinanceUSAuthError) as exc:
        _client()._handle(_Resp({"msg": "x"}, status=401), "GET /api/v3/account")
    msg = str(exc.value)
    assert "401" in msg
    assert "GET /api/v3/account" in msg
    assert "authentication failed" in msg


def test_handle_403_message_includes_status():
    with pytest.raises(BinanceUSAuthError) as exc:
        _client()._handle(_Resp({}, status=403), "GET /x")
    assert "403" in str(exc.value)


def test_handle_5xx_message_includes_what():
    with pytest.raises(RuntimeError) as exc:
        _client()._handle(_Resp({"msg": "boom"}, status=503), "GET /y")
    msg = str(exc.value)
    assert "503" in msg
    assert "boom" in msg
    assert "GET /y" in msg


def test_handle_200_json_dict_returned_as_is():
    assert _client()._handle(_Resp({"a": 1}), "GET /x") == {"a": 1}


# ---------------------------------------------------------------------------
# Endpoint wiring edges
# ---------------------------------------------------------------------------


def test_get_account_returns_data():
    client = _client()
    session = _FakeSession({"balances": [{"asset": "BTC"}]})
    client.session = session
    assert client.get_account() == {"balances": [{"asset": "BTC"}]}


def test_get_open_orders_returns_list_and_forwards_symbol():
    client = _client()
    session = _FakeSession([])
    client.session = session
    assert client.get_open_orders(symbol="BTCUSD") == []
    params = {kv.split("=")[0]: kv.split("=")[1] for kv in session.calls[-1][0].split("?")[1].split("&") if "=" in kv}
    assert params["symbol"] == "BTCUSD"


def test_get_open_orders_empty_symbol_omits_symbol():
    client = _client()
    session = _FakeSession([])
    client.session = session
    client.get_open_orders(symbol="")
    assert "symbol=" not in session.calls[-1][0]
    client.get_open_orders(symbol=None)
    assert "symbol=" not in session.calls[-1][0]


def test_get_my_trades_returns_list_and_default_limit_500():
    client = _client()
    session = _FakeSession([])
    client.session = session
    assert client.get_my_trades() == []
    assert "limit=500" in session.calls[-1][0]


def test_get_my_trades_empty_symbol_omits_symbol():
    client = _client()
    session = _FakeSession([])
    client.session = session
    client.get_my_trades(symbol="")
    assert "symbol=" not in session.calls[-1][0]
    client.get_my_trades(symbol=None)
    assert "symbol=" not in session.calls[-1][0]


def test_get_exchange_info_default_passes_empty_params():
    client = _client()
    session = _FakeSession({"symbols": []})
    client.session = session
    out = client.get_exchange_info()
    assert out == {"symbols": []}
    url, kwargs = session.calls[-1]
    assert kwargs.get("params") == {}
    assert "signature=" not in url


def test_get_exchange_info_error_raises():
    client = _client()
    session = _FakeSession({"msg": "bad"}, status=400)
    client.session = session
    with pytest.raises(RuntimeError):
        client.get_exchange_info(symbol="BTCUSD")


def test_tradable_symbols_default_quotes():
    client = _client()
    client.session = _FakeSession({"symbols": [
        {"symbol": "BTCUSD", "status": "TRADING", "quoteAsset": "USD"},
        {"symbol": "ETHBTC", "status": "TRADING", "quoteAsset": "BTC"},
    ]})
    assert client.tradable_symbols() == ["BTCUSD"]


def test_tradable_symbols_status_must_be_trading_exact():
    client = _client()
    client.session = _FakeSession({"symbols": [
        {"symbol": "A", "status": "trading", "quoteAsset": "USD"},
        {"symbol": "B", "status": "TRADING", "quoteAsset": "USD"},
    ]})
    assert client.tradable_symbols() == ["B"]


def test_tradable_symbols_missing_symbols_key_returns_empty():
    client = _client()
    client.session = _FakeSession({})
    assert client.tradable_symbols() == []


def test_tradable_symbols_none_quotes_raises_typeerror():
    client = _client()
    client.session = _FakeSession({"symbols": []})
    with pytest.raises(TypeError):
        client.tradable_symbols(quotes=None)


def test_tradable_symbols_sorts_output():
    client = _client()
    client.session = _FakeSession({"symbols": [
        {"symbol": "ZUSD", "status": "TRADING", "quoteAsset": "USD"},
        {"symbol": "AUSD", "status": "TRADING", "quoteAsset": "USD"},
    ]})
    assert client.tradable_symbols() == ["AUSD", "ZUSD"]


# ---------------------------------------------------------------------------
# Read-only guard
# ---------------------------------------------------------------------------


def test_no_order_methods_public():
    forbidden = {"place_order", "cancel_order", "replace_order", "submit_order"}
    public = {n for n in dir(BinanceUSClient) if not n.startswith("_")}
    assert forbidden.isdisjoint(public)


def test_get_exchange_info_unsigned_no_timestamp():
    client = _client()
    session = _FakeSession({"symbols": []})
    client.session = session
    client.get_exchange_info(symbol="BTCUSD")
    url = session.calls[-1][0]
    assert "timestamp=" not in url
    assert "signature=" not in url
