"""GAP113-43: binance_client.py deep edge audit (DRY test-only).

Existing coverage:
- tests/test_gap46_02_gap46_binance_client_errors.py
- tests/test_gap108_20_gap108_binance_client_third_pass.py

Pinned edges:
1. BinanceClient initialization session.
2. HTTPError handling returning None.
3. Timeout exception handling returning None.
4. ConnectionError handling returning None.
5. _rate_limit enforcement timing boundary.
"""

from __future__ import annotations

import time
from unittest import mock
import requests
import pytest

import binance_client as bc


def test_binance_client_init_headers():
    """BinanceClient initializes session properly."""
    client = bc.BinanceClient()
    assert isinstance(client.session, requests.Session)


def test_get_price_http_error_returns_none():
    """get_price returns None when requests raise HTTPError."""
    client = bc.BinanceClient()
    resp = mock.Mock()
    resp.raise_for_status.side_effect = requests.exceptions.HTTPError("404 Not Found")
    client.session.get = mock.Mock(return_value=resp)

    assert client.get_price("BTCUSDT") is None


def test_get_ticker_timeout_returns_none():
    """get_ticker returns None when a timeout exception occurs."""
    client = bc.BinanceClient()
    client.session.get = mock.Mock(side_effect=requests.exceptions.Timeout("Timeout"))

    assert client.get_ticker("BTCUSDT") is None


def test_get_orderbook_connection_error_returns_none():
    """get_orderbook returns None on ConnectionError."""
    client = bc.BinanceClient()
    client.session.get = mock.Mock(side_effect=requests.exceptions.ConnectionError("Refused"))

    assert client.get_orderbook("BTCUSDT") is None


def test_rate_limit_enforced():
    """_rate_limit sleeps if requests occur within MIN_REQUEST_GAP."""
    client = bc.BinanceClient()
    client.last_request_time = time.time()

    with mock.patch("time.sleep") as mock_sleep:
        client._rate_limit()
        mock_sleep.assert_called_once()
