"""Pure-unit tests for the FLOW_CALIBRATION finder early-skip reachability fix.

Bug: market_finder.find_active_markets early-skips orderbook fetches when no
market's minutes_left is in the normal entry band. FLOW_CALIBRATION_ENABLED
relaxes the elapsed window lower bound in signals._entry_window_ok for YES-only
signals, but the finder skipped before signals ran, so relaxed-band markets were
never fetched and trader.py early-returned on the empty finder result.

These tests use a fake client and patch the bid-history save out, so they write
no files (no /tmp or data-dir writes) and run as plain unit tests.
"""

from datetime import datetime, timedelta, timezone

import pytest

import config
import market_finder
import signals

MARKET_TICKER = "TESTRELAX-0001"


class _RelaxedBandClient:
    """One YES favourite with a configurable minutes_left (default 8.6)."""

    def __init__(self, minutes_left=8.6):
        self.minutes_left = minutes_left
        self.orderbook_requests = []

    def get_markets(self, series_ticker=None, status="open", limit=50):
        close = datetime.now(timezone.utc) + timedelta(minutes=self.minutes_left)
        return [{
            "ticker": MARKET_TICKER,
            "series_ticker": "TESTRELAX",
            "status": "active",
            "close_time": close.isoformat(),
            "floor_strike": 0.0,
            "yes_bid_dollars": "0.90",
            "yes_ask_dollars": "0.95",
            "no_bid_dollars": "0.05",
            "no_ask_dollars": "0.10",
        }]

    def get_orderbooks_batch(self, tickers):
        self.orderbook_requests.append(list(tickers))
        return {t: {"yes": [[90, 100]], "no": [[10, 100]]} for t in tickers}

    def get_orderbook(self, ticker, depth=5):
        self.orderbook_requests.append([ticker])
        return {"yes": [[90, 100]], "no": [[10, 100]]}


def _configure(monkeypatch, *, enabled=True, relaxed=5.0, start=12.5, end=14.8):
    monkeypatch.setattr(config, "FLOW_CALIBRATION_ENABLED", enabled)
    monkeypatch.setattr(config, "FLOW_ENTRY_WINDOW_RELAXED_MIN", relaxed)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", start)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", end)
    monkeypatch.setattr(config, "MIN_YES_PRICE_CENTS", 80)
    monkeypatch.setattr(config, "MAX_YES_PRICE_CENTS", 99)
    monkeypatch.setattr(config, "HEDGE_YES_ASK_MAX", 12)
    monkeypatch.setattr(config, "MAX_HEDGE_PER_SERIES", 0)
    # Keep the finder's bid-history save off disk: this test writes no files.
    monkeypatch.setattr(signals, "_maybe_save_bid_hist", lambda now: None)


def test_flag_false_early_skips_relaxed_band(monkeypatch):
    """(a) Flag off: the relaxed band is still skipped, as before."""
    _configure(monkeypatch, enabled=False, relaxed=5.0)
    client = _RelaxedBandClient(minutes_left=8.6)  # minutes_in 6.4, outside 12.5-14.8
    markets = market_finder.find_active_markets(client, target_series=["TESTRELAX"])
    assert len(markets) == 0
    assert markets.tradable_count == 0
    assert client.orderbook_requests == []  # early skip happened before any orderbook fetch


def test_flag_true_fetches_and_returns_relaxed_band(monkeypatch):
    """(b) Flag on: minutes_in 6.4 / minutes_left 8.6 is no longer skipped and is tradeable."""
    _configure(monkeypatch, enabled=True, relaxed=5.0)
    client = _RelaxedBandClient(minutes_left=8.6)
    markets = market_finder.find_active_markets(client, target_series=["TESTRELAX"])
    assert len(markets) == 1
    assert markets.tradable_count == 1
    assert markets[0].ticker == MARKET_TICKER
    assert client.orderbook_requests, "flag on must not early-skip the relaxed band"
    assert MARKET_TICKER in client.orderbook_requests[0]


def test_flag_true_rejects_no_side_in_signals(monkeypatch):
    """(c) The finder may fetch the relaxed band, but signals never relaxes NO."""
    _configure(monkeypatch, enabled=True, relaxed=5.0)
    assert signals._entry_window_ok(6.4, side="yes") is True
    assert signals._entry_window_ok(6.4, side="no") is False
    # flag off denies the relaxed band for both sides (contrast)
    _configure(monkeypatch, enabled=False, relaxed=5.0)
    assert signals._entry_window_ok(6.4, side="yes") is False
    assert signals._entry_window_ok(6.4, side="no") is False


def test_relaxed_min_clamped_to_entry_start(monkeypatch):
    """(d) relaxed_min above ENTRY_WINDOW_START_MIN clamps to it: the normal window is kept."""
    _configure(monkeypatch, enabled=True, relaxed=99.0, start=8.0, end=14.8)
    client = _RelaxedBandClient(minutes_left=6.0)  # minutes_in 9.0, inside the normal window
    markets = market_finder.find_active_markets(client, target_series=["TESTRELAX"])
    assert len(markets) == 1, "clamped relaxed_min must not narrow the finder window"
    assert client.orderbook_requests, "orderbook fetch must happen in the normal window"
    # signals mirrors the clamp: relaxed 99.0 clamps to the 8.0 start, so 9.0
    # minutes_in is inside the normal window for both sides (NO unaffected here)
    assert signals._entry_window_ok(9.0, side="yes") is True
    assert signals._entry_window_ok(9.0, side="no") is True


@pytest.mark.parametrize("relaxed", [None, "not-a-number"])
def test_invalid_relaxed_min_falls_back_to_default(monkeypatch, relaxed):
    """(d) invalid/missing relaxed_min falls back to 5.0 like signals (no crash, no over-skip)."""
    _configure(monkeypatch, enabled=True, relaxed=relaxed, start=8.0, end=14.8)
    client = _RelaxedBandClient(minutes_left=8.6)  # minutes_in 6.4, above the 5.0 fallback
    markets = market_finder.find_active_markets(client, target_series=["TESTRELAX"])
    assert len(markets) == 1
    assert client.orderbook_requests
    # signals falls back to 5.0 too, so finder and signals agree on the same band
    assert signals._entry_window_ok(6.4, side="yes") is True
    assert signals._entry_window_ok(6.4, side="no") is False