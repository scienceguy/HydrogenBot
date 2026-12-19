"""Tests for predict_fun_client.py - read-only Predict.fun API client.

No network, no real credentials. All REST calls are mocked.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import predict_fun_client
from predict_fun_client import PredictFunClient

FAKE_API_KEY = "TESTONLY-predict-fun-key-0001"

RECORDED_MARKETS = [
    {
        "id": "btc-updown-15m-2026-12-19-0645z",
        "question": "Will BTC be above $100,000 at 2026-12-19 06:45 UTC?",
        "asset": {"symbol": "BTC"},
        "strike": {"value": 100000},
        "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW",
        "windowEnd": "2026-12-19T06:45:00Z",
        "outcomePrices": ["0.87", "0.13"],
    },
    {
        "id": "eth-updown-15m-2026-12-19-0700z",
        "question": "Will ETH be above $4,000 at 2026-12-19 07:00 UTC?",
        "asset": {"symbol": "ETH"},
        "strike": {"value": 4000},
        "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW",
        "windowEnd": "2026-12-19T07:00:00Z",
        "outcomePrices": ["0.85", "0.15"],
    },
]

RECORDED_MARKET_DETAIL = {
    "id": "btc-updown-15m-2026-12-19-0645z",
    "question": "Will BTC be above $100,000 at 2026-12-19 06:45 UTC?",
    "asset": {"symbol": "BTC"},
    "strike": {"value": 100000},
    "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW",
    "windowEnd": "2026-12-19T06:45:00Z",
    "outcomePrices": ["0.87", "0.13"],
}


def test_client_initialization_without_key():
    """Client initializes with empty API key when none configured."""
    with patch.object(predict_fun_client, "_load_api_key", return_value=""):
        client = PredictFunClient()
        assert client._api_key == ""


def test_client_initialization_with_key():
    """Client uses provided API key."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    assert client._api_key == FAKE_API_KEY


def test_get_markets_success(monkeypatch):
    """get_markets returns parsed JSON list on 200."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = RECORDED_MARKETS
    monkeypatch.setattr(client.session, "get", lambda *a, **k: mock_resp)
    result = client.get_markets()
    assert result == RECORDED_MARKETS
    assert len(result) == 2


def test_get_markets_non_200_raises(monkeypatch):
    """get_markets raises RuntimeError on non-200."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "Internal Server Error"
    monkeypatch.setattr(client.session, "get", lambda *a, **k: mock_resp)
    with pytest.raises(RuntimeError):
        client.get_markets()


def test_get_market_found(monkeypatch):
    """get_market returns detail for existing market."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = RECORDED_MARKET_DETAIL
    monkeypatch.setattr(client.session, "get", lambda *a, **k: mock_resp)
    result = client.get_market("btc-updown-15m-2026-12-19-0645z")
    assert result == RECORDED_MARKET_DETAIL


def test_get_market_not_found(monkeypatch):
    """get_market returns None for 404."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    mock_resp = MagicMock()
    mock_resp.status_code = 404
    monkeypatch.setattr(client.session, "get", lambda *a, **k: mock_resp)
    result = client.get_market("nonexistent-market")
    assert result is None


def test_ws_price_cache():
    """WS price cache stores and retrieves prices."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    # Directly manipulate cache (simulating WS message arrival)
    with client._ws_lock:
        client._ws_price_cache["btc-updown-15m-2026-12-19-0645z"] = 0.87
    assert client.get_ws_price("btc-updown-15m-2026-12-19-0645z") == 0.87
    assert client.get_ws_price("nonexistent") is None


def test_read_only_no_order_methods():
    """Client exposes no order-placement methods (read-only by construction)."""
    client = PredictFunClient(api_key=FAKE_API_KEY)
    forbidden = ["place_order", "cancel_order", "replace_order", "create_order"]
    for name in forbidden:
        assert not hasattr(client, name), f"Client must not expose {name}"
