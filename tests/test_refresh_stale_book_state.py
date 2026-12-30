"""Focused regression test: _refresh_stale_book_ts updates
get_state()._market_book_timestamps on valid refresh.

This test verifies the function binds `state = get_state()` locally and
stamps the receipt time after a successful venue fetch — it does NOT
fabricate freshness. All other tests in test_trader.py remain untouched.
"""
import time

import trader
from tests.test_trader import _mkts  # noqa: F401 (conftest autouse)


class _Client:
    """Minimal KalshiClient mock returning a fresh book."""
    def get_orderbook(self, ticker, depth=5):
        return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}


def test_refresh_updates_state_timestamps():
    """Prove _refresh_stale_book_ts updates get_state()._market_book_timestamps
    on a valid refresh.

    The function calls state = get_state() locally, reads the recorded timestamp,
    and after a successful venue fetch stamps stamps[market.ticker] = time.time().
    This test asserts the timestamp is updated to the current time.
    """
    # Ensure the singleton exists (conftest autouse does this, but be explicit)
    trader.get_state()

    market = _mkts()[0]
    # Set a stale timestamp on the singleton (well outside any max_age)
    trader.state._market_book_timestamps = {market.ticker: time.time() - 9.0}
    # Ensure the timestamps dict exists and is populated
    assert market.ticker in trader.state._market_book_timestamps

    result = trader._refresh_stale_book_ts(market, _Client())
    assert result is True, "valid refresh should return True"

    # The timestamp should have been updated to now (within tolerance)
    ts = trader.state._market_book_timestamps[market.ticker]
    age = time.time() - ts
    assert age < 2.0, f"refreshed timestamp should be current, age={age:.2f}s"


def test_refresh_fresh_candidate_makes_no_request():
    """A candidate whose recorded book timestamp is already fresh costs NO
    request - the refresh is issued only for stale candidates."""
    # Ensure the singleton exists
    trader.get_state()

    market = _mkts()[0]
    # Set a fresh timestamp (within max_age) on the singleton
    trader.state._market_book_timestamps = {market.ticker: time.time() - 0.2}

    assert trader._refresh_stale_book_ts(market, _Client()) is False


def test_refresh_failed_fetch_keeps_stale_timestamp():
    """Fail closed: a failing or empty refresh leaves the recorded stale
    timestamp untouched, so gate5 blocks exactly as before the fix."""
    # Ensure the singleton exists
    trader.get_state()

    stale = time.time() - 12.0

    class _Failing:
        def get_orderbook(self, ticker, depth=5):
            raise RuntimeError("venue 500")

    class _Empty:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [], "no": []}

    class _Malformed:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[85, 100.0]]}

    market = _mkts()[0]
    trader.state._market_book_timestamps = {market.ticker: stale}

    for client in (_Failing(), _Empty(), _Malformed()):
        trader.state._market_book_timestamps[market.ticker] = stale
        assert trader._refresh_stale_book_ts(market, client) is False
        assert trader.state._market_book_timestamps[market.ticker] == stale


def test_refresh_moved_quote_fails_closed():
    """A fresh book whose top-of-book moved must not freshen gate5 while the
    signal's entry price is still the stale quote; fail closed and keep stale."""
    # Ensure the singleton exists
    trader.get_state()

    stale = time.time() - 9.0

    class _Moved:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[83, 100.0]], "no": [[17, 100.0]]}

    market = _mkts()[0]  # recorded yes 85/86, no 14/15
    trader.state._market_book_timestamps = {market.ticker: stale}

    assert trader._refresh_stale_book_ts(market, _Moved()) is False
    assert trader.state._market_book_timestamps[market.ticker] == stale
    assert (market.yes_bid, market.yes_ask, market.no_bid, market.no_ask) == (85, 86, 14, 15)


def test_refresh_stricter_max_age_refreshes_sub_gate_stale_book():
    """Risk-time caller demands the 1.0s quote line while gate5 allows 10s:
    a 2s-old book stays untouched under the gate default and refreshes once
    with max_age=1.0."""
    # Ensure the singleton exists
    trader.get_state()

    market = _mkts()[0]
    trader.state._market_book_timestamps = {market.ticker: time.time() - 2.0}

    assert trader._refresh_stale_book_ts(market, _Client()) is False
    assert trader._refresh_stale_book_ts(market, _Client(), max_age=1.0) is True


def test_refresh_stamps_receipt_time_not_request_start():
    """A slow venue fetch must stamp when the response arrived, not when the
    request started; otherwise a >1s refresh still fails the 1.0s risk line."""
    # Ensure the singleton exists
    trader.get_state()

    market = _mkts()[0]
    trader.state._market_book_timestamps = {market.ticker: 100.0}
    import unittest.mock as um
    with um.patch.object(trader.time, "time", side_effect=[1000.0, 1001.2]):
        assert trader._refresh_stale_book_ts(market, _Client(), max_age=1.0) is True
        assert trader.state._market_book_timestamps[market.ticker] == 1001.2


def test_refresh_moved_quote_update_market_heals_cached_quotes():
    """When update_market=True a valid moved book updates the cached market quotes
    for the next cycle while this stale-priced signal still fails closed."""
    # Ensure the singleton exists
    trader.get_state()

    stale = time.time() - 9.0

    class _Moved:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[83, 100.0]], "no": [[17, 100.0]]}

    market = _mkts()[0]
    trader.state._market_book_timestamps = {market.ticker: stale}

    assert trader._refresh_stale_book_ts(market, _Moved(), update_market=True) is False
    # Stale timestamp preserved since signal still fails closed
    assert trader.state._market_book_timestamps[market.ticker] == stale
    # Cached quotes should have been healed for next cycle
    assert market.yes_bid == 83
    assert market.yes_ask == 83  # 100 - 17
    assert market.no_bid == 17
    assert market.no_ask == 17  # 100 - 83 = 17