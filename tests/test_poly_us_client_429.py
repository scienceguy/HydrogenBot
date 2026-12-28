"""Tests for polymarket_us_client.py 429 Retry-After handling.

All tests mock the polymarket_us SDK; no real network or auth is required.
"""
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock

import pytest

pytest.importorskip("polymarket_us")

import polymarket_us_client
from polymarket_us.errors import RateLimitError


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """Patch rate-limit token-bucket sleeps so they don't pollute time.sleep assertions."""
    monkeypatch.setattr(polymarket_us_client, "_enforce_rate_limit", lambda *a, **k: None)



def _make_exc(status_code, headers=None):
    """Exception with status_code on both the exception and .response."""
    exc = Exception("http error")
    exc.status_code = status_code
    r = MagicMock()
    r.status_code = status_code
    r.headers = headers or {}
    exc.response = r
    return exc


def _make_client_with_responses(side_effects):
    """Fake events client; records inner attempt count on _attempt_count."""
    fake_client = MagicMock()
    fake_events = MagicMock()
    attempt_count = [0]

    def retrieve(slug):
        attempt_count[0] += 1
        if attempt_count[0] <= len(side_effects):
            item = side_effects[attempt_count[0] - 1]
            if isinstance(item, Exception):
                raise item
            return item
        raise Exception("max attempts exceeded")

    fake_events.retrieve_by_slug = retrieve
    fake_client.events = fake_events
    fake_client._attempt_count = attempt_count
    return fake_client


def _make_client_search_responses(side_effects):
    """Fake search client; returns {"events": [...]} like the SDK."""
    fake_client = MagicMock()
    fake_search = MagicMock()
    attempt_count = [0]

    def query(payload):
        attempt_count[0] += 1
        if attempt_count[0] <= len(side_effects):
            item = side_effects[attempt_count[0] - 1]
            if isinstance(item, Exception):
                raise item
            if isinstance(item, list):
                return {"events": item}
            return item
        raise Exception("max attempts exceeded")

    fake_search.query = query
    fake_client.search = fake_search
    fake_client._attempt_count = attempt_count
    return fake_client


def _cloudflare_429_exc(retry_after="10"):
    r = MagicMock()
    r.status_code = 429
    r.headers = {"Retry-After": retry_after}
    r.json.side_effect = Exception("JSONDecodeError")
    r.text = "<html>cloudflare 429</html>"
    return RateLimitError("429 rate limit exceeded", response=r)


def test_retry_after_honored_get_event():
    exc1 = _make_exc(429, headers={"Retry-After": "2.5"})
    data2 = {"event": {"markets": [{"slug": "foo"}]}}
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([exc1, data2])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res.get("event", {}).get("markets")[0]["slug"] == "foo"
    sl.assert_called_once_with(2.5)
    assert mock_client.call_count == 1
    assert client._attempt_count[0] == 2


def test_fallback_exponential_get_event():
    exc1 = _make_exc(429)
    exc2 = _make_exc(429)
    data3 = {"event": {"markets": [{"slug": "foo"}]}}
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([exc1, exc2, data3])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == data3
    sleeps = [c[0][0] for c in sl.call_args_list]
    assert sleeps == [1.0, 2.0]
    assert client._attempt_count[0] == 3


def test_bounded_attempts_then_none_get_event():
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([_make_exc(429) for _ in range(3)])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep"):
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == {}
    assert client._attempt_count[0] == 3


def test_success_on_retry_get_event():
    exc1 = _make_exc(429)
    data2 = {"event": {"markets": [{"slug": "foo"}]}}
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([exc1, data2])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep"):
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == data2
    assert mock_client.call_count == 1
    assert client._attempt_count[0] == 2


def test_huge_retry_after_capped_at_8_get_event():
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses(
            [_make_exc(429, headers={"Retry-After": "3600"}) for _ in range(3)]
        )
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == {}
    assert client._attempt_count[0] == 3
    sleeps = [c[0][0] for c in sl.call_args_list]
    assert sleeps == [8.0, 8.0]


def test_retry_after_honored_search():
    exc1 = _make_exc(429, headers={"Retry-After": "1.0"})
    data2 = [{"slug": "btc-updown-15m"}]
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_search_responses([exc1, data2])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.search_events("BTC")
    assert res == data2
    sl.assert_called_once_with(1.0)
    assert client._attempt_count[0] == 2


def test_fallback_exponential_search():
    exc1 = _make_exc(429)
    exc2 = _make_exc(429)
    data3 = [{"slug": "eth-updown-15m"}]
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_search_responses([exc1, exc2, data3])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.search_events("ETH")
    assert res == data3
    sleeps = [c[0][0] for c in sl.call_args_list]
    assert sleeps == [1.0, 2.0]
    assert client._attempt_count[0] == 3


def test_bounded_attempts_then_none_search():
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_search_responses([_make_exc(429) for _ in range(3)])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep"):
            res = polymarket_us_client.search_events("SOL")
    assert res == []
    assert client._attempt_count[0] == 3


def test_success_on_retry_search():
    exc1 = _make_exc(429)
    data2 = [{"slug": "gold-updown-15m"}]
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_search_responses([exc1, data2])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep"):
            res = polymarket_us_client.search_events("GOLD")
    assert res == data2
    assert client._attempt_count[0] == 2


def test_huge_retry_after_capped_at_8_search():
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_search_responses(
            [_make_exc(429, headers={"Retry-After": "3600"}) for _ in range(3)]
        )
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.search_events("XRP")
    assert res == []
    assert client._attempt_count[0] == 3
    sleeps = [c[0][0] for c in sl.call_args_list]
    assert sleeps == [8.0, 8.0]


def test_retry_after_seconds_parses_numeric():
    assert polymarket_us_client._retry_after_seconds(
        _make_exc(429, headers={"Retry-After": "5"})
    ) == 5.0


def test_retry_after_seconds_parses_http_date():
    exc = _make_exc(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    with patch("polymarket_us_client.parsedate_to_datetime") as mock_parse:
        mock_parse.return_value = datetime(2015, 10, 21, 7, 28, 0, tzinfo=timezone.utc)
        assert polymarket_us_client._retry_after_seconds(exc) == 0.0


def test_retry_after_seconds_none_when_missing():
    assert polymarket_us_client._retry_after_seconds(_make_exc(429)) is None


def test_backoff_sequence():
    assert polymarket_us_client._BOOK_429_BACKOFF_S == (1.0, 2.0, 4.0)
    assert polymarket_us_client._BOOK_429_ATTEMPTS == 3


def test_retry_after_zero_uses_backoff_floor():
    exc = _make_exc(429, headers={"Retry-After": "0"})
    assert [polymarket_us_client._throttle_wait(exc, i) for i in range(3)] == [1.0, 2.0, 4.0]


def test_zero_retry_after_event_still_waits():
    exc1 = _make_exc(429, headers={"Retry-After": "0"})
    exc2 = _make_exc(429, headers={"Retry-After": "0"})
    data3 = {"event": {"markets": [{"slug": "foo"}]}}
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([exc1, exc2, data3])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == data3
    assert [c[0][0] for c in sl.call_args_list] == [1.0, 2.0]


def test_events_client_has_max_retries_zero():
    client = polymarket_us_client._get_events_unauth_client()
    assert client.max_retries == 0


def test_retry_after_html_body_not_jsondecodeerror():
    exc = _cloudflare_429_exc(retry_after="10")
    assert exc.status_code == 429
    assert exc.response.headers.get("Retry-After") == "10"
    assert polymarket_us_client._retry_after_seconds(exc) == 10.0
    with patch("polymarket_us_client._get_events_unauth_client") as mock_client:
        client = _make_client_with_responses([_cloudflare_429_exc("10") for _ in range(3)])
        mock_client.return_value = client
        with patch("polymarket_us_client.time.sleep") as sl:
            res = polymarket_us_client.get_event_by_slug("test-slug")
    assert res == {}
    assert client._attempt_count[0] == 3
    assert [c[0][0] for c in sl.call_args_list] == [8.0, 8.0]


def test_ttl_cache_amortizes_requests_within_ttl():
    from poly_us_trader import (
        _event_scan_get, _event_scan_put, _event_scan_cache, _EVENT_SCAN_TTL_SECONDS,
    )
    test_data = [{"slug": "btc-updown-15m-1", "closed": False}]
    assert _EVENT_SCAN_TTL_SECONDS == 60.0
    _event_scan_put(test_data)
    try:
        assert _event_scan_get() == test_data
    finally:
        _event_scan_cache.clear()


def test_events_unauth_client_cache_reset():
    assert hasattr(polymarket_us_client, "_cached_events_unauth_client")
    old = polymarket_us_client._cached_events_unauth_client
    try:
        polymarket_us_client.reload_credentials()
        assert polymarket_us_client._cached_events_unauth_client is None
    finally:
        polymarket_us_client._cached_events_unauth_client = old
