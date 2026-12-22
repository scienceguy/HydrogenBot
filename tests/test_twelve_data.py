"""Unit tests for cmdty_stack.twelve_data (Twelve Data spot feed)."""

import json
from unittest.mock import patch

import pytest

from cmdty_stack.twelve_data import TwelveDataSpot, parse_price_response


def _make_urlopen_mock(status_code, json_data):
    """Create a mock for urllib.request.urlopen that returns a context manager."""

    class MockResponse:
        status = status_code
        _json = json_data

        def json(self):
            return self._json

        def raise_for_status(self):
            if status_code >= 400:
                raise Exception(f"HTTP {status_code}")

        def read(self):
            return json.dumps(self._json).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    return MockResponse()


def test_twelve_data_price_decode():
    """Valid Twelve Data price response decodes correctly."""
    payload = {"code": "200", "price": "28.50"}
    mock_resp = _make_urlopen_mock(200, payload)

    td = TwelveDataSpot(api_key="test_key")
    td._cache.clear()

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        q = td.get_latest_price("SILVER", now_ts=1005.0)
        # Verify the API key was passed in the URL
        called_url = mock_urlopen.call_args[0][0].full_url
        assert "apikey=test_key" in called_url
        assert "XAG%2FUSD" in called_url

    assert q is not None
    assert abs(q.price - 28.50) < 0.001
    assert q.twelve_data_symbol == "XAG/USD"
    assert q.futures_proxy is False
    assert q.source == "twelvedata"


def test_twelve_data_fail_closed_on_auth_error():
    """Twelve Data 401 auth error -> fail-closed None."""
    payload = {"code": "401", "message": "Unauthorized"}
    mock_resp = _make_urlopen_mock(200, payload)

    td = TwelveDataSpot(api_key="bad_key")
    td._cache.clear()

    with patch("urllib.request.urlopen", return_value=mock_resp):
        q = td.get_latest_price("SILVER", now_ts=1005.0)
    assert q is None


def test_twelve_data_fail_closed_on_http_error():
    """HTTP 500 -> fail-closed None."""

    class ErrorResp:
        status = 500

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    td = TwelveDataSpot(api_key="test_key")
    td._cache.clear()

    with patch("urllib.request.urlopen", return_value=ErrorResp()):
        q = td.get_latest_price("SILVER", now_ts=1005.0)
    assert q is None


def test_twelve_data_fail_closed_on_no_key():
    """No API key -> fail-closed None."""
    td = TwelveDataSpot(api_key="")
    td._cache.clear()

    q = td.get_latest_price("SILVER", now_ts=1005.0)
    assert q is None


def test_twelve_data_unknown_symbol():
    """Unknown symbol -> None."""
    td = TwelveDataSpot(api_key="test_key")
    td._cache.clear()

    q = td.get_latest_price("UNKNOWN", now_ts=1005.0)
    assert q is None


def test_parse_price_response():
    """parse_price_response valid parse."""
    parsed = parse_price_response("SILVER", "XAG/USD", {"price": "28.50"}, now_ts=1005.0, max_age_s=30.0)
    assert parsed is not None
    assert abs(parsed.price - 28.50) < 0.001


def test_parse_price_response_bad_price():
    """parse_price_response bad price -> None."""
    parsed = parse_price_response("SILVER", "XAG/USD", {"price": "not_a_number"}, now_ts=1005.0, max_age_s=30.0)
    assert parsed is None
