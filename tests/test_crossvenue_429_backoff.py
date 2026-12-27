"""Tests for crossvenue._fetch_kalshi_ladder_http 429 backoff (mocks only)."""
import time
from unittest.mock import patch, MagicMock

import pytest

import crossvenue


def _resp(status, headers=None, json_data=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    if status >= 400:
        exc = Exception("http error")
        exc.response = r
        r.raise_for_status.side_effect = exc
    else:
        r.raise_for_status.return_value = None
        r.json.return_value = {"markets": json_data or []}
    return r


def test_retry_after_honored():
    r429 = _resp(429, headers={"Retry-After": "2.5"})
    r200 = _resp(200, json_data=[{"strike_type": "greater", "floor_strike": 100.0,
                                    "yes_bid_dollars": "0.5", "yes_ask_dollars": "0.52"}])
    with patch("crossvenue.requests.get", side_effect=[r429, r200]) as m, \
         patch("crossvenue.time.sleep") as sl:
        res = crossvenue._fetch_kalshi_ladder_http("KXBTCD-26NOV1200", 5.0)
    assert res is not None
    sl.assert_called_once_with(2.5)
    assert m.call_count == 2


def test_fallback_exponential():
    r429 = _resp(429, headers={})
    r200 = _resp(200, json_data=[{"strike_type": "greater", "floor_strike": 100.0,
                                    "yes_bid_dollars": "0.5", "yes_ask_dollars": "0.52"}])
    with patch("crossvenue.requests.get", side_effect=[r429, r200]) as m, \
         patch("crossvenue.time.sleep") as sl:
        res = crossvenue._fetch_kalshi_ladder_http("KXBTCD-26NOV1200", 5.0)
    assert res is not None
    sl.assert_called_once_with(1.0)


def test_bounded_attempts_then_none():
    r429 = _resp(429, headers={})
    with patch("crossvenue.requests.get", side_effect=[r429, r429, r429]) as m, \
         patch("crossvenue.time.sleep"):
        res = crossvenue._fetch_kalshi_ladder_http("KXBTCD-26NOV1200", 5.0)
    assert res is None
    assert m.call_count == 3


def test_success_on_retry():
    r429 = _resp(429, headers={})
    r200 = _resp(200, json_data=[{"strike_type": "greater", "floor_strike": 100.0,
                                    "yes_bid_dollars": "0.5", "yes_ask_dollars": "0.52"}])
    with patch("crossvenue.requests.get", side_effect=[r429, r200]) as m, \
         patch("crossvenue.time.sleep"):
        res = crossvenue._fetch_kalshi_ladder_http("KXBTCD-26NOV1200", 5.0)
    assert res is not None
    assert m.call_count == 2


def test_huge_retry_after_capped_at_8():
    """Retry-After 3600 must sleep at most 8.0, not 3600; 3 attempts, returns None."""
    r429 = _resp(429, headers={"Retry-After": "3600"})
    with patch("crossvenue.requests.get", side_effect=[r429, r429, r429]) as m, \
         patch("crossvenue.time.sleep") as sl:
        res = crossvenue._fetch_kalshi_ladder_http("KXBTCD-26NOV1200", 5.0)
    assert res is None
    assert m.call_count == 3
    # Only the first two attempts sleep; the third (last) gives up immediately.
    # The first sleep should be capped at 8.0, not 3600.
    called_with = [call[0][0] for call in sl.call_args_list]
    assert all(w <= 8.0 for w in called_with), f"sleep values exceeded cap: {called_with}"


def test_parse_kalshi_event_none():
    # unparseable ticker returns None without network call
    with patch("crossvenue.requests.get") as m:
        res = crossvenue._fetch_kalshi_ladder_http("garbage", 5.0)
    assert res is None
    m.assert_not_called()
