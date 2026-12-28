"""Tests for refreshing cached MarketInfo.minutes_left each cycle."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import trader


def test_refresh_updates_stale_minutes_left():
    now = datetime(2026, 12, 28, 22, 50, tzinfo=timezone.utc)
    market = SimpleNamespace(close_time=now + timedelta(minutes=8), minutes_left=3.0)
    updated = trader._refresh_market_minutes_left([market], now_utc=now)
    assert updated == 1
    assert market.minutes_left == 8.0
    later = now + timedelta(minutes=3)
    trader._refresh_market_minutes_left([market], now_utc=later)
    assert market.minutes_left == 5.0


def test_refresh_handles_naive_and_missing_close_time():
    now = datetime(2026, 12, 28, 22, 50, tzinfo=timezone.utc)
    naive_market = SimpleNamespace(
        close_time=datetime(2026, 12, 28, 23, 0), minutes_left=0.0)
    missing = SimpleNamespace(close_time=None, minutes_left=7.0)
    updated = trader._refresh_market_minutes_left([naive_market, missing], now_utc=now)
    assert updated == 1
    assert naive_market.minutes_left == 10.0
    assert missing.minutes_left == 7.0


def test_refresh_drops_nonfinite_elapsed():
    now = datetime(2026, 12, 28, 22, 50, tzinfo=timezone.utc)
    market = SimpleNamespace(close_time=now + timedelta(minutes=5), minutes_left=5.0)
    assert trader._refresh_market_minutes_left([market], now_utc=now) == 1
    assert market.minutes_left == 5.0
