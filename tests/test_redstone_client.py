"""Tests for redstone_client.py - read-only RedStone gateway client.

No network, no real credentials. The gateway replies are stubbed with a fake
session; recorded payloads are static copies of documented response shapes
(redstone-api docs/HTTP_API.md + src/types.ts PriceData). ASCII-only by
project rule.
"""

import inspect
import json
from unittest.mock import MagicMock

import pytest

import redstone_client
from redstone_client import (RedstoneAuthError, RedstoneClient,
                             parse_prices)

_TEST_KEY = "rs_gateway_key_not_a_real_credential_0001"

# RECORDED payloads (documented response shapes), not live calls.
# docs/HTTP_API.md: GET /prices returns a LIST of price objects.
RECORDED_LIST = [
    {"symbol": "BTC", "provider": "redstone", "value": 58953.39,
     "timestamp": 1617152802779, "permawebTx": "V8FUU0BG4kVOJwKWHzgkn1aEFm",
     "source": {"coingecko": 58900.0, "uniswap": 58953.39}},
    {"symbol": "BTC", "provider": "redstone", "value": 58900.00,
     "timestamp": 1617152799000, "permawebTx": "OlderTxAAAAAAAAAAAAAAAAAAAAAA",
     "source": {"coingecko": 58880.0}},
]
# npm package getAllPrices shape: {symbol: price-object}.
RECORDED_MAP = {
    "BTC": {"symbol": "BTC", "provider": "redstone", "value": 58953.39,
            "timestamp": 1617152802779, "permawebTx": "V8FUU0BG4kVOJwKWHzgkn1aEFm"},
    "ETH": {"symbol": "ETH", "provider": "redstone", "value": 1856.75,
            "timestamp": 1617152802779, "permawebTx": "EthTxBBBBBBBBBBBBBBBBBBBBBB"},
}
RECORDED_EMPTY = []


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


def _client(monkeypatch, tmp_path, payload=RECORDED_LIST, status_code=200,
            api_key=_TEST_KEY):
    """A keyed client with no credential fallback and a stubbed session."""
    monkeypatch.setattr(redstone_client.config, "REDSTONE_API_KEY", "")
    monkeypatch.setattr(redstone_client, "_BW_API_KEY_FILE",
                        tmp_path / "missing_key.json")
    c = RedstoneClient(api_key=api_key)
    c.session = _fake_session(payload, status_code)
    return c


# -- (a) auth header and URL shape ---------------------------------------------

class TestAuthShape:
    def test_api_key_header_and_url(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        prices = c.get_prices("BTC")
        url = c.session.get.call_args[0][0]
        headers = c.session.get.call_args[1]["headers"]
        assert headers["x-api-key"] == _TEST_KEY
        assert url.startswith("https://api.gateway.redstone.finance/prices?")
        assert "symbol=BTC" in url
        assert "provider=redstone" in url
        assert "limit=1" in url
        assert len(prices) == 2

    def test_base_url_knob_overrides_host(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        c.base_url = "https://gateway.example.test/"
        c.get_prices("BTC")
        url = c.session.get.call_args[0][0]
        assert url.startswith("https://gateway.example.test/prices?")

    def test_key_never_in_url_or_log(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        c.get_prices("BTC")
        url = c.session.get.call_args[0][0]
        assert _TEST_KEY not in url  # header only
        assert _TEST_KEY not in redstone_client.__doc__


# -- (b) recorded payload parse ------------------------------------------------

class TestPayloadParse:
    def test_list_shape_newest_wins(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path, RECORDED_LIST)
        price = c.get_price("BTC")
        assert float(price["value"]) == 58953.39
        assert price["timestamp"] == 1617152802779

    def test_map_shape(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path, RECORDED_MAP)
        prices = c.get_prices(["BTC", "ETH"])
        assert sorted(p["symbol"] for p in prices) == ["BTC", "ETH"]
        price = c.get_price("ETH")
        assert float(price["value"]) == 1856.75

    def test_symbol_filter(self):
        items = parse_prices(RECORDED_LIST, "ETH")
        assert items == []  # nothing to guess from: an empty result is data

    def test_empty_payload_is_empty(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path, RECORDED_EMPTY)
        assert c.get_prices("BTC") == []
        assert c.get_price("BTC") == {}

    def test_garbage_payload_is_empty(self):
        assert parse_prices("not-a-payload") == []
        assert parse_prices(None) == []
        assert parse_prices([{"symbol": "BTC"}]) == [{"symbol": "BTC"}]

    def test_missing_value_is_empty(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path, [{"symbol": "BTC",
                                             "timestamp": 1617152802779}])
        assert c.get_price("BTC") == {}  # no value means no trade, by rule 1


# -- (c) fail-closed on missing key --------------------------------------------

class TestFailClosed:
    def _no_credential(self, monkeypatch, tmp_path):
        monkeypatch.setattr(redstone_client.config, "REDSTONE_API_KEY", "")
        monkeypatch.delenv("REDSTONE_API_KEY", raising=False)
        monkeypatch.setattr(redstone_client, "_BW_API_KEY_FILE",
                            tmp_path / "missing_key.json")

    def test_missing_key_names_the_knob(self, monkeypatch, tmp_path):
        self._no_credential(monkeypatch, tmp_path)
        c = RedstoneClient()
        with pytest.raises(RuntimeError) as exc:
            c.get_prices("BTC")
        msg = str(exc.value)
        assert "REDSTONE_API_KEY" in msg
        assert "redstone_api_key.json" in msg
        assert _TEST_KEY not in msg

    def test_no_request_sent_without_key(self, monkeypatch, tmp_path):
        self._no_credential(monkeypatch, tmp_path)
        c = RedstoneClient()
        c.session = _fake_session(RECORDED_LIST)
        with pytest.raises(RuntimeError):
            c.get_prices("BTC")
        assert c.session.get.called is False

    def test_auth_error_type(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path, {"error": "Unauthorized"},
                    status_code=401)
        with pytest.raises(RedstoneAuthError):
            c.get_prices("BTC")

    def test_non_json_is_one_clear_error(self, monkeypatch, tmp_path):
        class _BadJson(_FakeResponse):
            def json(self):
                raise ValueError("no json")
        c = _client(monkeypatch, tmp_path)
        c.session = MagicMock()
        c.session.get.return_value = _BadJson(None)
        with pytest.raises(RuntimeError) as exc:
            c.get_prices("BTC")
        assert "non-JSON" in str(exc.value)
        assert "Traceback" not in str(exc.value)


# -- (d) read-only guard -------------------------------------------------------

class TestReadOnlyGuard:
    _BANNED = ("place", "cancel", "submit", "create", "replace", "send",
               "edit", "delete", "post", "order_new", "new_order")

    def test_no_order_mutation_public_names(self):
        public = [n for n in vars(redstone_client) if not n.startswith("_")]
        offenders = [n for n in public
                     if callable(getattr(redstone_client, n))
                     and any(b in n.lower() for b in self._BANNED)]
        assert offenders == []

    def test_no_write_verbs_in_source(self):
        src = inspect.getsource(redstone_client)
        for verb in ('"POST"', "'POST'", '"DELETE"', "'DELETE'", '"PUT"', "'PUT'"):
            assert verb not in src
        assert "session.post" not in src
        assert "session.delete" not in src
        assert "session.put" not in src

    def test_only_get_is_sent(self, monkeypatch, tmp_path):
        c = _client(monkeypatch, tmp_path)
        c.get_prices("BTC")
        assert c.session.get.call_count == 1
        assert c.session.post.called is False
        assert c.session.delete.called is False
        assert c.session.put.called is False


# -- (e) dry/live parity -------------------------------------------------------

class TestDryRunParity:
    def test_identical_request_both_modes(self, monkeypatch, tmp_path):
        seen = {}
        for dry in (True, False):
            monkeypatch.setattr(redstone_client.config, "DRY_RUN", dry)
            c = _client(monkeypatch, tmp_path)
            c.get_prices("BTC")
            seen[dry] = (c.session.get.call_args[0][0],
                         c.session.get.call_args[1]["headers"])
        assert seen[True] == seen[False]

    def test_module_does_not_branch_on_dry_run(self):
        src = inspect.getsource(redstone_client)
        assert "DRY_RUN" not in src  # one code path, by construction