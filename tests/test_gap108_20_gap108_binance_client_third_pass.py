#!/usr/bin/env python3
"""GAP108-20: binance_client.py - THIRD-PASS edge audit beyond existing suites.

Existing coverage (NOT duplicated): tests/test_gap46_02_gap46_binance_client_errors.py
(23 tests) pins BASE_URL, MIN_REQUEST_GAP, init/session configuration, get_price
success (float coercion from a numeric string) and every failure mode (timeout,
connection error, HTTP error, JSON error, missing price key), get_ticker and
get_orderbook success with expected keys and failure modes, get_price rate limit
(timing), mocked-time behavior, price/ticker timeout values, upper symbol
normalization, the get_client factory, the get_price wrapper, and ASCII-only.

This file fills ONLY edges those leave open (EP/BVA/error-guessing; no CLI/exit
surface - the module is imported classes/functions, exercised directly):

  GAP/current-behavior pins (documented, not asserted as contracts):
  1. Non-string symbols (None, 123, dict, list) are not validated: all three
     methods fail soft and return None via the broad except (AttributeError),
     not a TypeError.
  2. get_ticker/get_orderbook pass the JSON body through WITHOUT key
     validation: {} is returned as {} (identity), and a list [1, 2] is returned
     as-is - there is no "must be a dict with bids/asks" check.
  3. get_price treats a NULL price (None) and a NON-NUMERIC price string
     ("abc", "") as None (TypeError/ValueError caught) - the suite pins the
     missing key, not null or non-numeric values.
  4. get_orderbook forwards `limit` VERBATIM with no clamp or validation:
     0, -5, 12345, 10**9 and even float("inf") all reach params unchanged
     (the type hints are not enforced); the orderbook timeout (10s) is pinned
     separately (only price/ticker timeouts were covered).
  5. Symbol normalization is UPPER-ONLY with NO strip: "  btcusdt  " reaches
     the request as "  BTCUSDT  " (surrounding whitespace preserved).
  6. get_client returns the SAME singleton instance on every call; after
     resetting the module global a fresh client is created and then reused.
  7. The get_ticker/get_orderbook module wrappers delegate through get_client
     and forward the limit argument (only the get_price wrapper was covered).
  8. get_ticker and get_orderbook also enforce the rate limit (the suite pins
     _rate_limit only on get_price).

CONTROLS (must behave as documented):
  9. get_price returns a float for a float price value (the numeric path, not
     the string path covered elsewhere).
 10. The default orderbook limit (100) and timeout (10) behave as the
     signature says when the caller omits them.

DRY-only: pure/mocked fixtures, no live network/keys/services, no production
source edits. ASCII-only source.
"""

from __future__ import annotations

import sys
from unittest import mock

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
import binance_client as bc


class _FakeResp:
    """Minimal stand-in for requests.Response with a canned JSON body."""

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _make_client(payloads):
    """BinanceClient whose session.get returns canned payloads keyed by endpoint."""
    client = bc.BinanceClient()

    def fake_get(url, params=None, timeout=None, **kwargs):
        key = url.split("/api/v3/")[-1]
        return _FakeResp(payloads.get(key, {}))

    client.session.get = fake_get
    return client


def _make_capture_client(payload):
    """BinanceClient whose session.get records the single request and returns payload."""
    client = bc.BinanceClient()
    captured = {}

    def fake_get(url, params=None, timeout=None, **kwargs):
        captured["url"] = url
        captured["params"] = params
        captured["timeout"] = timeout
        return _FakeResp(payload)

    client.session.get = fake_get
    return client, captured


# ---------------------------------------------------------------------------
# Non-string symbols: no validation, fail soft (GAP pins 1 and 2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("symbol", [None, 123, {"a": 1}, ["BTCUSDT"]])
def test_get_price_non_string_symbol_returns_none(symbol):
    # GAP/no validation: non-string symbols hit AttributeError inside the broad
    # except and degrade to None instead of raising or coercing.
    client = _make_client({"ticker/price": {"price": "1.0"}})
    assert client.get_price(symbol) is None


@pytest.mark.parametrize("method", ["get_ticker", "get_orderbook"])
def test_ticker_and_orderbook_non_string_symbol_return_none(method):
    # GAP/no validation: the same fail-soft path applies to ticker/orderbook.
    client = _make_client({
        "ticker/24hr": {"lastPrice": "1"},
        "depth": {"bids": [], "asks": []},
    })
    assert getattr(client, method)(None) is None


# ---------------------------------------------------------------------------
# Null / non-numeric price values (GAP pin 3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("price", [None, "abc", ""])
def test_get_price_null_or_non_numeric_price_returns_none(price):
    # GAP/no validation: float(None) / float("abc") / float("") are caught and
    # become None; the existing suite pins only the missing key.
    client = _make_client({"ticker/price": {"price": price}})
    assert client.get_price("BTCUSDT") is None


# ---------------------------------------------------------------------------
# Ticker/orderbook pass-through without key validation (GAP pins 2 and 5)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [{}, [1, 2], {"lastPrice": "1"}])
def test_get_ticker_passes_payload_through_unvalidated(payload):
    # GAP/no key validation: the raw JSON body is returned by identity, even
    # when it is not a dict with the expected ticker keys.
    client = _make_client({"ticker/24hr": payload})
    assert client.get_ticker("BTCUSDT") is payload


def test_get_orderbook_empty_dict_passes_through():
    # GAP/no key validation: {} is returned as {} (not None); a bids/asks
    # requirement does not exist in the implementation.
    payload = {}
    client = _make_client({"depth": payload})
    assert client.get_orderbook("BTCUSDT") is payload


# ---------------------------------------------------------------------------
# get_orderbook limit: verbatim forwarding, no clamp/validation (GAP pin 4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("limit", [0, -5, 12345, 10 ** 9, float("inf")])
def test_get_orderbook_limit_forwarded_verbatim(limit):
    # GAP/no validation: limit reaches params unchanged (no clamp, no
    # type/finite check); the response still passes through by identity.
    payload = {"bids": [], "asks": []}
    client, captured = _make_capture_client(payload)
    assert client.get_orderbook("BTCUSDT", limit) is payload
    assert captured["params"]["symbol"] == "BTCUSDT"
    assert captured["params"]["limit"] == limit
    assert captured["timeout"] == 10


def test_get_orderbook_default_limit_and_timeout():
    # CONTROL: the signature defaults (limit=100, timeout=10) are used when the
    # caller omits them.
    payload = {"bids": [], "asks": []}
    client, captured = _make_capture_client(payload)
    assert client.get_orderbook("BTCUSDT") is payload
    assert captured["params"]["limit"] == 100
    assert captured["timeout"] == 10


# ---------------------------------------------------------------------------
# Symbol whitespace: upper-only, no strip (GAP pin 5)
# ---------------------------------------------------------------------------

def test_get_price_whitespace_symbol_not_stripped():
    # GAP/document: normalization is .upper() only, so surrounding whitespace
    # survives into the request params (no strip).
    client, captured = _make_capture_client({"price": "1.5"})
    assert client.get_price("  btcusdt  ") == 1.5
    assert captured["params"]["symbol"] == "  BTCUSDT  "


# ---------------------------------------------------------------------------
# Singleton factory and wrappers (GAP pins 6 and 7)
# ---------------------------------------------------------------------------

def test_get_client_singleton_identity_and_recreation():
    # GAP/document: repeated calls return the same instance; resetting the
    # module global forces one fresh client which is then reused.
    original = bc._client
    try:
        bc._client = None
        first = bc.get_client()
        second = bc.get_client()
        assert first is second
        assert original is None or first is not original
    finally:
        bc._client = original


class _FakeClient:
    """Stand-in client recording wrapper delegation calls."""

    def __init__(self):
        self.calls = []

    def get_ticker(self, symbol):
        self.calls.append(("get_ticker", symbol))
        return {"lastPrice": "1"}

    def get_orderbook(self, symbol, limit=100):
        self.calls.append(("get_orderbook", symbol, limit))
        return {"bids": [], "asks": []}


def test_wrappers_get_ticker_and_get_orderbook_delegate():
    # GAP/document: the module wrappers route through get_client and forward
    # the limit argument positionally (only get_price wrapper was covered).
    fake = _FakeClient()
    with mock.patch.object(bc, "get_client", return_value=fake):
        assert bc.get_ticker("BTCUSDT") == {"lastPrice": "1"}
        assert bc.get_orderbook("BTCUSDT", 7) == {"bids": [], "asks": []}
    assert fake.calls == [
        ("get_ticker", "BTCUSDT"),
        ("get_orderbook", "BTCUSDT", 7),
    ]


# ---------------------------------------------------------------------------
# Rate limit on ticker/orderbook (GAP pin 8)
# ---------------------------------------------------------------------------

def test_rate_limit_applied_to_ticker_and_orderbook():
    # GAP/document: _rate_limit is enforced by all three public methods; the
    # suite pins it only on get_price.
    client = bc.BinanceClient()
    client._rate_limit = mock.Mock()
    client.session.get = lambda url, params=None, timeout=None, **kwargs: _FakeResp(
        {"lastPrice": "1"} if url.endswith("ticker/24hr") else {"bids": [], "asks": []}
    )

    assert client.get_ticker("BTCUSDT") == {"lastPrice": "1"}
    assert client.get_orderbook("BTCUSDT") == {"bids": [], "asks": []}
    assert client._rate_limit.call_count == 2


# ---------------------------------------------------------------------------
# CONTROL: float price value (numeric path, not the string path)
# ---------------------------------------------------------------------------

def test_get_price_float_price_value_returns_float():
    # CONTROL: a JSON number price is coerced through the same float() path and
    # returns a float (distinct from the numeric-string case pinned elsewhere).
    client = _make_client({"ticker/price": {"price": 0.0001}})
    result = client.get_price("BTCUSDT")
    assert isinstance(result, float)
    assert result == 0.0001