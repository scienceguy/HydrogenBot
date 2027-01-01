#!/usr/bin/env python3
"""GAP63-14: coinbase_reference.py - Coinbase reference anchor.

Focus: the public symbols not yet covered by tests - CoinbaseCredentials
(frozen dataclass: redacted repr + bearer_token), ensure_reference_stream
(delegates to coinbase_feed.start_ws_streams) and read_pair (reads the two
venue caches through binance_feed.spot_with_age).

All tests are pure/mocked: a stub signer stands in for the Ed25519 signer, and
fake coinbase_feed / binance_feed modules are injected into sys.modules, so no
network, keys, services or real feed imports are involved. DRY-only, ASCII,
compile-clean.

Pinned behaviour (all measured, not assumed):
  * bearer_token builds header {typ: JWT, alg: ES256, kid: key_name} and a
    payload with sub=key_name, iss="coinbase-cloud", nbf=now, exp=now+120,
    aud=["brokerage"], uri="<METHOD> <host><path>"; the signature is over the
    two b64url segments joined by "."; the default host comes from
    COINBASE_API_BASE_URL (api-sandbox.coinbase.com unless overridden);
  * repr() is redacted and the dataclass is frozen;
  * ensure_reference_stream(symbols=None) delegates verbatim to
    coinbase_feed.start_ws_streams(symbols) (idempotent there);
  * read_pair(symbol="BTC") returns (fast, fast_age, ref, ref_age) from
    binance_feed.spot_with_age for venue="binance" then venue="coinbase",
    including the all-None no-data tuple and a single missing venue.

Known production gaps this suite records but does not fix (DRY-only audit):
  * bearer_token emits header alg ES256 while _load_signer builds an Ed25519
    signer - CDP docs/SDK select EdDSA for Ed25519 keys and ES256 for ECDSA
    keys, so the real signer/algorithm pair disagrees.
  * iss is "coinbase-cloud"; CDP docs/SDK use iss "cdp" with the full key
    name in kid/sub.
"""
from __future__ import annotations

import base64
import dataclasses
import json
import sys
import time
import types
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/coinbase_reference.py")
_spec = __import__("importlib.util").util.spec_from_file_location(
    "_gap63_14_coinbase_reference", TOOL_PATH)
c = __import__("importlib.util").util.module_from_spec(_spec)
_spec.loader.exec_module(c)  # __name__ != "__main__": no side effects

DEFAULT_HOST = "api-sandbox.coinbase.com"  # COINBASE_API_BASE_URL default


class _Signer:
    """Stands in for the Ed25519 signer: records the signing input, returns a
    fixed signature. No cryptography needed for the token-construction tests."""

    def __init__(self, sig=b"FIXED_SIG"):
        self.sig = sig
        self.inputs = []

    def sign(self, data: bytes) -> bytes:
        self.inputs.append(data)
        return self.sig


def _unb64(segment: str) -> dict:
    pad = "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(segment + pad))


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _install_fake_binance(monkeypatch, fake_spot):
    """Inject a pure binance_feed module; read_pair's in-function import picks it up."""
    mod = types.ModuleType("binance_feed")
    mod.spot_with_age = fake_spot
    monkeypatch.setitem(sys.modules, "binance_feed", mod)


def _install_fake_coinbase_feed(monkeypatch, recorder):
    mod = types.ModuleType("coinbase_feed")
    mod.start_ws_streams = recorder
    monkeypatch.setitem(sys.modules, "coinbase_feed", mod)


@pytest.fixture
def creds():
    return c.CoinbaseCredentials(key_name="keyabc123", _signer=_Signer())


# ---------------------------------------------------------------------------
# CoinbaseCredentials: repr redaction + frozen
# ---------------------------------------------------------------------------
def test_repr_redacts_key_name_and_signer(creds):
    text = repr(creds)
    assert "REDACTED" in text
    assert "keyabc123" not in text
    assert str(creds) == text  # str falls back to __repr__


def test_credentials_are_frozen(creds):
    with pytest.raises(dataclasses.FrozenInstanceError):
        creds.key_name = "other"  # type: ignore[machine]


# ---------------------------------------------------------------------------
# CoinbaseCredentials.bearer_token
# ---------------------------------------------------------------------------
def test_bearer_token_structure_and_claims(creds):
    token = creds.bearer_token("get", "/products/BTC-USD/ticker")
    parts = token.split(".")
    assert len(parts) == 3

    header = _unb64(parts[0])
    assert header["alg"] == "ES256"
    assert header["typ"] == "JWT"
    assert header["kid"] == "keyabc123"

    payload = _unb64(parts[1])
    assert payload["sub"] == "keyabc123"
    assert payload["iss"] == "coinbase-cloud"
    assert payload["aud"] == ["brokerage"]
    assert payload["uri"] == f"GET {DEFAULT_HOST}/products/BTC-USD/ticker"
    assert payload["exp"] - payload["nbf"] == 120
    assert abs(payload["nbf"] - time.time()) <= 5  # minted "now"

    # the signature is over the two-segment signing input (bytes), and is the
    # signer's output for exactly that input
    assert creds._signer.inputs == [(parts[0] + "." + parts[1]).encode()]
    assert parts[2] == _b64url(creds._signer.sig)


def test_bearer_token_binds_method_path_and_host(creds):
    get = _unb64(creds.bearer_token("get", "/a").split(".")[1])
    post = _unb64(creds.bearer_token("post", "/b").split(".")[1])
    assert get["uri"] == f"GET {DEFAULT_HOST}/a"
    assert post["uri"] == f"POST {DEFAULT_HOST}/b"
    assert get["uri"] != post["uri"]

    custom = _unb64(
        creds.bearer_token("delete", "/c", host="api.example.com").split(".")[1])
    assert custom["uri"] == "DELETE api.example.com/c"


def test_bearer_token_default_host_follows_constant(monkeypatch, creds):
    monkeypatch.setattr(c, "COINBASE_API_BASE_URL",
                        "https://api.example.com/root")
    payload = _unb64(creds.bearer_token("get", "/x").split(".")[1])
    assert payload["uri"] == "GET api.example.com/root/x"


# ---------------------------------------------------------------------------
# ensure_reference_stream: idempotent delegation to the WS starter
# ---------------------------------------------------------------------------
def test_ensure_reference_stream_delegates_symbols(monkeypatch):
    calls = []

    def recorder(symbols=None):
        calls.append(symbols)

    _install_fake_coinbase_feed(monkeypatch, recorder)
    c.ensure_reference_stream()
    c.ensure_reference_stream(["BTC", "ETH"])
    assert calls == [None, ["BTC", "ETH"]]


# ---------------------------------------------------------------------------
# read_pair: both venues, per-symbol, and the no-data tuple
# ---------------------------------------------------------------------------
def test_read_pair_returns_fast_and_reference(monkeypatch):
    calls = []

    def fake_spot(symbol, venue=None):
        calls.append((symbol, venue))
        return {"binance": (100.0, 0.5), "coinbase": (100.2, 0.7)}[venue]

    _install_fake_binance(monkeypatch, fake_spot)
    assert c.read_pair("BTC") == (100.0, 0.5, 100.2, 0.7)
    assert calls == [("BTC", "binance"), ("BTC", "coinbase")]


def test_read_pair_passes_symbol_through(monkeypatch):
    seen = []

    def fake_spot(symbol, venue=None):
        seen.append((symbol, venue))
        return 1.0, 0.1

    _install_fake_binance(monkeypatch, fake_spot)
    assert c.read_pair("ETH") == (1.0, 0.1, 1.0, 0.1)
    assert seen == [("ETH", "binance"), ("ETH", "coinbase")]


def test_read_pair_default_symbol_is_btc(monkeypatch):
    seen = []

    def fake_spot(symbol, venue=None):
        seen.append(symbol)
        return 5.0, 0.2

    _install_fake_binance(monkeypatch, fake_spot)
    assert c.read_pair() == (5.0, 0.2, 5.0, 0.2)
    assert seen == ["BTC", "BTC"]


def test_read_pair_no_data_returns_nones(monkeypatch):
    _install_fake_binance(monkeypatch, lambda symbol, venue=None: (None, None))
    assert c.read_pair("BTC") == (None, None, None, None)


def test_read_pair_one_venue_missing(monkeypatch):
    def fake_spot(symbol, venue=None):
        return (None, None) if venue == "coinbase" else (100.0, 0.3)

    _install_fake_binance(monkeypatch, fake_spot)
    assert c.read_pair("BTC") == (100.0, 0.3, None, None)