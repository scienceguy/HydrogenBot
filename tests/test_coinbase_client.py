"""Tests for coinbase_client.py - read-only Coinbase Advanced Trade client.

No network, no real credentials. The ES256 JWT is built from an EC key
generated inside the test, its claims are pinned, and its signature is
verified with the matching public key. Recorded payloads are static copies
of documented response shapes.
"""

import base64
import inspect
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

import coinbase_client
from coinbase_client import build_jwt, CoinbaseClient, CoinbaseAuthError

# Throwaway EC key generated here; not a real credential.
_TEST_KEY_NAME = "organizations/00000000-0000-0000-0000-000000000000/apiKeys/deadbeef"
_PINNED_NOW = 1700000000

# RECORDED payloads (documented response shapes), not live calls.
RECORDED_ACCOUNTS = {
    "accounts": [
        {"uuid": "11111111-2222-3333-4444-555555555555", "name": "BTC Wallet",
         "currency": "BTC", "available_balance": {"value": "0.00121000",
                                                  "currency": "BTC"},
         "default": True, "active": True, "type": "ACCOUNT_TYPE_CRYPTO",
         "ready": True},
        {"uuid": "66666666-7777-8888-9999-000000000000", "name": "USD Wallet",
         "currency": "USD", "available_balance": {"value": "125.40",
                                                  "currency": "USD"},
         "default": False, "active": True, "type": "ACCOUNT_TYPE_FIAT",
         "ready": True},
    ],
}
RECORDED_ORDERS = {
    "orders": [
        {"order_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
         "product_id": "BTC-USD", "side": "BUY", "status": "OPEN",
         "order_type": "LIMIT", "limit_price": "40000.00",
         "base_size": "0.001", "filled_size": "0.00000000",
         "created_time": "2026-12-04T10:00:00Z"},
    ],
}
RECORDED_FILLS = {
    "fills": [
        {"trade_id": "12345678", "order_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
         "product_id": "BTC-USD", "price": "40100.00", "size": "0.001",
         "fee": "0.10", "liquidity_indicator": "TAKER",
         "trade_time": "2026-12-04T10:00:05Z"},
    ],
}


def _make_ec_key():
    return ec.generate_private_key(ec.SECP256R1())


def _pem(key) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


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


def _b64url_json(segment: str) -> dict:
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


# -- (a) signing vectors / JWT pinning -----------------------------------------

class TestJwtSigning:
    def test_claims_and_header_pinned(self):
        key = _make_ec_key()
        token = build_jwt(_TEST_KEY_NAME, key, "GET",
                          "/api/v3/brokerage/accounts", "api.coinbase.com",
                          now=_PINNED_NOW)
        header_b64, payload_b64, sig_b64 = token.split(".")
        header = _b64url_json(header_b64)
        payload = _b64url_json(payload_b64)
        assert header["alg"] == "ES256"
        assert header["typ"] == "JWT"
        assert header["kid"] == _TEST_KEY_NAME
        assert header["nonce"]  # present, random
        assert payload["sub"] == _TEST_KEY_NAME
        assert payload["iss"] == "cdp"
        assert payload["nbf"] == _PINNED_NOW
        assert payload["exp"] == _PINNED_NOW + 120
        assert payload["uri"] == "GET api.coinbase.com/api/v3/brokerage/accounts"
        # ES256 signature is raw R||S: exactly 64 bytes -> 86 base64url chars.
        assert len(base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))) == 64

    def test_signature_verifies_with_public_key(self):
        key = _make_ec_key()
        token = build_jwt(_TEST_KEY_NAME, key, "GET",
                          "/api/v3/brokerage/accounts", "api.coinbase.com",
                          now=_PINNED_NOW)
        header_b64, payload_b64, sig_b64 = token.split(".")
        sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        der = encode_dss_signature(r, s)
        key.public_key().verify(
            der, f"{header_b64}.{payload_b64}".encode(), ec.ECDSA(hashes.SHA256()))

    def test_nonce_differs_per_request(self):
        key = _make_ec_key()
        a = build_jwt(_TEST_KEY_NAME, key, "GET",
                      "/api/v3/brokerage/accounts", "api.coinbase.com",
                      now=_PINNED_NOW)
        b = build_jwt(_TEST_KEY_NAME, key, "GET",
                      "/api/v3/brokerage/accounts", "api.coinbase.com",
                      now=_PINNED_NOW)
        assert a != b  # nonce makes each request's token unique

    def test_uri_reflects_method_and_path(self):
        key = _make_ec_key()
        token = build_jwt(_TEST_KEY_NAME, key, "GET",
                          "/api/v3/brokerage/orders/historical/fills",
                          "api.coinbase.com", now=_PINNED_NOW)
        payload = _b64url_json(token.split(".")[1])
        assert payload["uri"].endswith("/api/v3/brokerage/orders/historical/fills")
        assert payload["uri"].startswith("GET ")


class TestPrivateKeyFormats:
    def test_accepts_bare_base64_material(self):
        """The Bitwarden mirror holds the CDP key file's raw base64 material.

        Format on this host (verified 2026-12-04): base64 of a 64-byte blob
        whose first 32 bytes are the P-256 scalar.
        """
        key = _make_ec_key()
        scalar = key.private_numbers().private_value.to_bytes(32, "big")
        for material in (
            base64.b64encode(scalar).decode(),
            base64.b64encode(scalar + b"\x11" * 32).decode(),
        ):
            parsed = CoinbaseClient._parse_private_key(material)
            token = build_jwt(_TEST_KEY_NAME, parsed, "GET",
                              "/api/v3/brokerage/accounts", "api.coinbase.com",
                              now=_PINNED_NOW)
            assert _b64url_json(token.split(".")[0])["alg"] == "ES256"

    def test_private_key_rejects_garbage(self):
        with pytest.raises(RuntimeError) as exc:
            CoinbaseClient._parse_private_key("not-a-key")
        assert "ES256/ECDSA" in str(exc.value)


# -- (b) recorded payloads -> return shape --------------------------------------

class TestRecordedPayloads:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_KEY", "")
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_SECRET", "")
        monkeypatch.setattr(coinbase_client, "_BW_API_KEY_FILE",
                            tmp_path / "missing_key.json")
        monkeypatch.setattr(coinbase_client, "_BW_PRIVATE_KEY_FILE",
                            tmp_path / "missing_pk.json")
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret=_pem(_make_ec_key()))
        c.session = _fake_session(RECORDED_ACCOUNTS)
        return c

    def test_accounts(self, client):
        accounts = client.get_accounts()
        assert len(accounts) == 2
        assert accounts[0]["currency"] == "BTC"
        assert float(accounts[1]["available_balance"]["value"]) == 125.40

    def test_bearer_header_and_signed_url(self, client):
        client.get_accounts()
        url = client.session.get.call_args[0][0]
        assert url.startswith("https://api.coinbase.com/api/v3/brokerage/accounts")
        auth = client.session.get.call_args[1]["headers"]["Authorization"]
        assert auth.startswith("Bearer ")
        # a real JWT: three base64url segments, header says ES256
        header = _b64url_json(auth.split(" ")[1].split(".")[0])
        assert header["alg"] == "ES256"
        assert header["kid"] == _TEST_KEY_NAME
        # the private key PEM never reaches the wire or the headers
        assert "BEGIN EC PRIVATE KEY" not in auth

    def test_orders_and_fills(self, monkeypatch, tmp_path):
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_KEY", "")
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_SECRET", "")
        monkeypatch.setattr(coinbase_client, "_BW_API_KEY_FILE",
                            tmp_path / "missing_key.json")
        monkeypatch.setattr(coinbase_client, "_BW_PRIVATE_KEY_FILE",
                            tmp_path / "missing_pk.json")
        key = _make_ec_key()
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret=_pem(key))
        c.session = _fake_session(RECORDED_ORDERS)
        orders = c.list_orders(product_id="BTC-USD")
        assert orders[0]["order_id"].startswith("aaaaaaaa")
        assert "product_id=BTC-USD" in c.session.get.call_args[0][0]
        c.session = _fake_session(RECORDED_FILLS)
        fills = c.list_fills()
        assert fills[0]["trade_id"] == "12345678"


# -- (c) fail-closed on missing key file ---------------------------------------

class TestFailClosed:
    def _no_mirror(self, monkeypatch, tmp_path):
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_KEY", "")
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_SECRET", "")
        monkeypatch.setattr(coinbase_client, "_BW_API_KEY_FILE",
                            tmp_path / "missing_key.json")
        monkeypatch.setattr(coinbase_client, "_BW_PRIVATE_KEY_FILE",
                            tmp_path / "missing_pk.json")

    def test_missing_key_names_the_knob(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        c = CoinbaseClient()
        with pytest.raises(RuntimeError) as exc:
            c.get_accounts()
        assert "COINBASE_API_KEY" in str(exc.value)
        assert "-----BEGIN" not in str(exc.value)

    def test_missing_secret_names_the_knob(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret="")
        with pytest.raises(RuntimeError) as exc:
            c.list_fills()
        assert "COINBASE_API_SECRET" in str(exc.value)

    def test_unparseable_key_is_one_clear_error(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret="not-a-pem")
        with pytest.raises(RuntimeError) as exc:
            c.get_accounts()
        assert "ES256" in str(exc.value)
        assert "Traceback" not in str(exc.value)
        assert "not-a-pem" not in str(exc.value)

    def test_auth_error_type(self, monkeypatch, tmp_path):
        self._no_mirror(monkeypatch, tmp_path)
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret=_pem(_make_ec_key()))
        c.session = _fake_session({"error": "Unauthorized"}, status_code=401)
        with pytest.raises(CoinbaseAuthError):
            c.get_accounts()


# -- (d) read-only guard -------------------------------------------------------

class TestReadOnlyGuard:
    _BANNED = ("place", "cancel", "submit", "create", "replace", "send",
               "edit", "delete", "post", "batch_cancel", "close_position",
               "order_new", "new_order")

    def test_no_order_mutation_public_names(self):
        public = [n for n in vars(coinbase_client) if not n.startswith("_")]
        offenders = [n for n in public
                     if callable(getattr(coinbase_client, n))
                     and any(b in n.lower() for b in self._BANNED)]
        assert offenders == []

    def test_no_write_verbs_in_source(self):
        src = inspect.getsource(coinbase_client)
        for verb in ('"POST"', "'POST'", '"DELETE"', "'DELETE'", '"PUT"', "'PUT'"):
            assert verb not in src
        assert "session.post" not in src
        assert "session.delete" not in src

    def test_only_get_is_sent(self, monkeypatch, tmp_path):
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_KEY", "")
        monkeypatch.setattr(coinbase_client.config, "COINBASE_API_SECRET", "")
        c = CoinbaseClient(api_key=_TEST_KEY_NAME, api_secret=_pem(_make_ec_key()))
        c.session = _fake_session(RECORDED_ORDERS)
        c.list_orders()
        assert c.session.get.call_count == 1
        assert c.session.post.called is False
        assert c.session.delete.called is False
        assert c.session.put.called is False


# -- (e) dry/live parity -------------------------------------------------------

class TestDryRunParity:
    def test_identical_claims_both_modes(self, monkeypatch):
        key = _make_ec_key()
        seen = {}
        for dry in (True, False):
            monkeypatch.setattr(coinbase_client.config, "DRY_RUN", dry)
            token = build_jwt(_TEST_KEY_NAME, key, "GET",
                              "/api/v3/brokerage/accounts", "api.coinbase.com",
                              now=_PINNED_NOW)
            seen[dry] = _b64url_json(token.split(".")[1])
        assert seen[True] == seen[False]

    def test_module_does_not_branch_on_dry_run(self):
        src = inspect.getsource(coinbase_client)
        assert "DRY_RUN" not in src  # one code path, by construction