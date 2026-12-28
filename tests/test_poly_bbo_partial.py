"""Focused tests for the partial-BBO fix in _bbo_for_slug.

A partial stream/REST quote (one side None) must NOT short-circuit the
fallback chain and must NOT be cached, so the maker path (which needs both
sides) can still recover a complete two-sided quote.
"""
import time
from unittest.mock import MagicMock

import pytest

from poly_us_stream import BBO


def _put():
    import poly_us_trader as put
    return put


@pytest.fixture(autouse=True)
def _clear_ttl_caches():
    put = _put()
    put._bbo_ttl_cache.clear()
    put._book_ttl_cache.clear()
    yield
    put._bbo_ttl_cache.clear()
    put._book_ttl_cache.clear()


def test_partial_stream_bbo_falls_through_to_rest(monkeypatch):
    """Partial stream quote (bid only) must fall through to REST and return
    the complete REST quote; REST must be called."""
    put = _put()
    slug = "cpc-btc-updown-15m-partial-stream"
    stream = MagicMock()
    stream.is_connected.return_value = True
    stream.get_bbo.return_value = BBO(slug=slug, yes_bid=0.71, yes_ask=None,
                                     updated_at=time.time())
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(return_value={"bbo": {"yes_bid": "0.70", "yes_ask": "0.74"}})
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)

    rest.assert_called_once_with(slug)
    assert (bid, ask) == (0.70, 0.74)


def test_complete_stream_bbo_returns_without_rest(monkeypatch):
    """Complete stream quote returns without any REST call."""
    put = _put()
    slug = "cpc-btc-updown-15m-complete-stream"
    stream = MagicMock()
    stream.is_connected.return_value = True
    stream.get_bbo.return_value = BBO(slug=slug, yes_bid=0.71, yes_ask=0.74,
                                     updated_at=time.time())
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(side_effect=AssertionError("REST must not be called"))
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)

    assert (bid, ask) == (0.71, 0.74)
    rest.assert_not_called()


def test_partial_rest_quote_not_cached(monkeypatch):
    """A partial REST quote must not populate the TTL cache."""
    put = _put()
    slug = "cpc-btc-updown-15m-partial-rest"
    stream = MagicMock()
    stream.is_connected.return_value = False
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(return_value={"marketData": {"bestBid": {"value": "0.60"}, "bestAsk": None}})
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)
    assert (bid, ask) == (0.60, None)
    assert put._bbo_ttl_get(slug) is None
    # Second call must re-fetch (cache was not populated).
    put._bbo_for_slug(slug)
    assert rest.call_count == 2


def test_complete_rest_quote_cached(monkeypatch):
    """A complete REST quote is cached; the second call does not re-fetch."""
    put = _put()
    slug = "cpc-btc-updown-15m-complete-rest"
    stream = MagicMock()
    stream.is_connected.return_value = False
    monkeypatch.setattr(put.poly_us_stream, "get_poly_stream", lambda: stream)
    rest = MagicMock(return_value={"bbo": {"yes_bid": "0.60", "yes_ask": "0.63"}})
    monkeypatch.setattr(put.polymarket_us_client, "get_market_book", rest)

    bid, ask = put._bbo_for_slug(slug)
    assert (bid, ask) == (0.60, 0.63)
    bid2, ask2 = put._bbo_for_slug(slug)
    assert (bid2, ask2) == (0.60, 0.63)
    assert rest.call_count == 1
