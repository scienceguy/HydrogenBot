"""Tests for stale-quote detection via quote_timestamp."""
import time
from datetime import datetime, timezone, timedelta

from market_finder import MarketInfo
from risk import RiskManager


def _make_market_info(close_time=None):
    if close_time is None:
        close_time = datetime.now(timezone.utc) + timedelta(minutes=5)
    return MarketInfo(
        ticker="KXBTC15M-TEST", series="KXBTC15M",
        close_time=close_time, strike=100.0, strike_type="greater",
        yes_bid=90, yes_ask=91, no_bid=9, no_ask=10,
        yes_liquidity=100, no_liquidity=100, minutes_left=5.0)


def test_stale_quote_timestamp_rejected():
    """MarketInfo with future close_time but stale quote_timestamp blocked."""
    rm = RiskManager()
    now = 1_700_000_000.0
    m = _make_market_info()
    # quote 2s old
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=now - 2.0) is True
    allowed, reason = rm.check(cash=100.0, exposure=0.0, trade_cost=1.0,
                               ticker="KXBTC15M-TEST", market=m, side="yes",
                               now=now, quote_timestamp=now - 2.0)
    assert allowed is False
    assert "stale" in reason.lower()


def test_fresh_quote_timestamp_passes():
    """Fresh quote_timestamp passes stale check."""
    rm = RiskManager()
    now = 1_700_000_000.0
    m = _make_market_info()
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=now - 0.2) is False


def test_future_quote_timestamp_rejected():
    """Future quote_timestamp rejected."""
    rm = RiskManager()
    now = 1_700_000_000.0
    m = _make_market_info()
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=now + 5.0) is True


def test_legacy_dict_no_quote_timestamp():
    """Legacy dict without quote_timestamp preserves close/open behavior."""
    rm = RiskManager()
    now = time.time()
    # past close_time rejected
    old_time = datetime.now(timezone.utc) - timedelta(seconds=2)
    market = {"close_time": old_time.isoformat()}
    assert rm._is_stale(market, max_age_seconds=1.0, now=now) is True
    # future close_time accepted
    future_time = datetime.now(timezone.utc) + timedelta(minutes=5)
    market2 = {"close_time": future_time.isoformat()}
    assert rm._is_stale(market2, max_age_seconds=1.0, now=now) is False


def test_marketinfo_no_timestamps_now_none_is_stale():
    """MarketInfo with no quote_timestamp and now=None is stale (fail-closed)."""
    rm = RiskManager()
    m = _make_market_info()
    assert rm._is_stale(m, max_age_seconds=1.0, now=None, quote_timestamp=None) is True


def test_nan_quote_timestamp_rejected():
    """NaN quote_timestamp rejected as stale."""
    rm = RiskManager()
    now = 1_700_000_000.0
    m = _make_market_info()
    import math
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=float("nan")) is True


def test_bool_quote_timestamp_rejected():
    """Bool quote_timestamp rejected as stale (bool is subclass of int)."""
    rm = RiskManager()
    now = 1_700_000_000.0
    m = _make_market_info()
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=True) is True
    assert rm._is_stale(m, max_age_seconds=1.0, now=now,
                        quote_timestamp=False) is True