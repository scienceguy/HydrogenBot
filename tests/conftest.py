"""Shared pytest fixtures.

B16: trader.state is created lazily by get_state() instead of at import time,
so this autouse fixture creates the singleton before each test. That keeps
monkeypatch.setattr(trader.state, ...) and wholesale
monkeypatch.setattr(trader, "state", ...) working as before.
"""
import sys
import tracemalloc

import pytest

# Enable tracemalloc so pytest captures the allocation traceback for
# PytestUnhandledThreadExceptionWarning (asyncio loop-cleanup warnings).
tracemalloc.start(10)

sys.argv = ["trader.py"]

import trader


@pytest.fixture(autouse=True)
def _trader_state_singleton():
    """Create the bot state singleton before every test."""
    trader.get_state()
    yield


@pytest.fixture(autouse=True)
def _empty_ws_price_cache():
    """Start every test with no live WS tick (Beta audit item 3, 2026-12-05).

    The entry path reads binance_feed's venue-keyed WS cache for the anti-spoof
    divergence guard, so a tick left behind by an earlier test would be a fresh
    price the guard can measure. Clearing it makes each test's feeds explicit:
    a test that wants the guard to pass seeds both venues itself.
    """
    import binance_feed
    binance_feed._ws_prices.clear()
    yield


@pytest.fixture(autouse=True)
def _empty_poly_book_ttl_caches():
    """Start every test with an empty per-slug book TTL cache (S-21, 2026-12-06).

    MEASURED, and it is the sixth order-dependence defect of its class - caused by
    MY OWN change, which is worth saying plainly. S-21 routed _depth_at_price's
    REST fallback through a module-global _book_ttl_cache so the bracket path
    stops re-fetching what the ladder fetched. That cache is module-global state,
    exactly like binance_feed's above, and the tests predate it: a test that leaks
    a cached book for a slug then makes the next test's patched (and raising)
    get_market_book unreachable - which is exactly how
    test_missing_book_fails_closed failed IN-FILE while passing alone
    (`_market_book` returned the leaked book, so no exception was raised and the
    depth was non-zero instead of 0.0). CLEARING both TTL caches per test restores
    every patch-the-client test to the isolation it was written for, which is the
    same remedy Beta applied to the WS price cache above and the same one Lane K
    applied to `_discovery_lists_cache`.
    """
    import poly_us_trader
    poly_us_trader._book_ttl_cache.clear()
    poly_us_trader._bbo_ttl_cache.clear()
    yield
    poly_us_trader._book_ttl_cache.clear()
    poly_us_trader._bbo_ttl_cache.clear()
