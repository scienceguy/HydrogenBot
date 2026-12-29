"""Focused tests for the half-refresh market discovery cache (P0 budget fix).

The full 53-series discovery refresh issued 53 get_markets requests in one
cycle, over KALSHI_REQUEST_BUDGET_PER_CYCLE=40. These tests pin the new
behaviour: at most one half (<=27 series) is refreshed per call, both halves
merge to the full 53-series set over two cycles, exceptions preserve the
cached half, and a single discovery cycle never exceeds 40 requests.
"""

from datetime import datetime, timedelta, timezone

import market_finder
import trader
from market_finder import MarketInfo, _MarketResult

SERIES_53 = [f"S{i:02d}" for i in range(53)]


def _market(ticker, series):
    return MarketInfo(
        ticker=ticker,
        series=series,
        close_time=datetime.now(timezone.utc) + timedelta(minutes=5),
        strike=0,
        strike_type="",
        yes_bid=50,
        yes_ask=60,
        no_bid=40,
        no_ask=50,
        yes_liquidity=100,
        no_liquidity=100,
        minutes_left=5.0,
        bracket_role="MAIN",
    )


def _result(series):
    return _MarketResult(
        [_market(f"{s}-M", s) for s in series],
        total_available=len(series),
        tradable_count=len(series),
    )


def _recording_finder(ledger, fail_lengths=()):
    def fake_finder(client, target_series=None):
        ledger.append(list(target_series))
        if len(target_series) in fail_lengths:
            raise RuntimeError("finder boom")
        return _result(target_series)
    return fake_finder


def _flaky_finder(ledger, fail_once_length=None):
    """Fail the first call for a given half length, then succeed (retry test)."""
    state = {"failed": False}

    def fake_finder(client, target_series=None):
        ledger.append(list(target_series))
        if (not state["failed"] and len(target_series) == fail_once_length):
            state["failed"] = True
            raise RuntimeError("finder boom")
        return _result(target_series)
    return fake_finder


def test_discovery_halves_split_53_into_27_26():
    halves = trader._discovery_halves(tuple(SERIES_53))
    assert [len(h) for h in halves] == [27, 26]
    assert sorted(halves[0] + halves[1]) == sorted(SERIES_53)


def test_halves_stay_within_27_for_keys_up_to_54():
    for n in range(28, 55):
        halves = trader._discovery_halves(tuple(f"S{i}" for i in range(n)))
        assert len(halves) == 2
        assert max(len(h) for h in halves) <= 27


def test_small_list_stays_single_half(monkeypatch):
    """A <=27 series key still refreshes everything in one call (no deferral)."""
    trader._MARKET_DISCOVERY_CACHE.clear()
    ledger = []
    monkeypatch.setattr(trader, "find_active_markets",
                        _recording_finder(ledger))
    series = ["S1", "S2", "S3"]
    first = trader._find_active_markets_with_fallback(object(), series)
    assert len(ledger) == 1 and ledger[0] == series
    assert len(first) == 3

    second = trader._find_active_markets_with_fallback(object(), series)
    assert len(ledger) == 1  # still fresh, no second refresh
    assert len(second) == 3


def test_one_half_refreshed_per_call_and_merges_over_two_cycles(monkeypatch):
    """Each call refreshes at most one half (<=27 series); two cycles merge
    all 53 series with no duplicate tickers."""
    trader._MARKET_DISCOVERY_CACHE.clear()
    ledger = []
    monkeypatch.setattr(trader, "find_active_markets",
                        _recording_finder(ledger))

    first = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(ledger) == 1
    assert len(ledger[0]) == 27  # cold start refreshes only the first half
    assert len(first) == 27

    second = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(ledger) == 2
    assert len(ledger[1]) == 26  # the deferred half, not the fresh one
    assert len(second) == 53
    assert len({m.ticker for m in second}) == 53
    assert {m.series for m in second} == set(SERIES_53)

    # Both halves are now fresh: a third call issues no discovery request.
    third = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(ledger) == 2
    assert len(third) == 53


def test_exception_preserves_cached_half_and_retries_next_cycle(monkeypatch):
    """A failed half refresh keeps the other half, never crashes, and is
    retried on the next cycle."""
    trader._MARKET_DISCOVERY_CACHE.clear()
    ledger = []
    monkeypatch.setattr(trader, "find_active_markets",
                        _flaky_finder(ledger, fail_once_length=26))

    first = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(first) == 27

    # Second half (26) now fails: the fresh 27-series half is preserved.
    second = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(second) == 27
    assert second.total_available == 27
    assert second.tradable_count == 27

    # Retry succeeds on the next cycle and merges to all 53.
    third = trader._find_active_markets_with_fallback(object(), SERIES_53)
    assert len(third) == 53
    assert len(ledger) == 3  # 27, failed 26, retried 26


def test_total_failure_returns_empty_without_crash(monkeypatch):
    trader._MARKET_DISCOVERY_CACHE.clear()

    def boom(client, target_series=None):
        raise RuntimeError("finder down")

    monkeypatch.setattr(trader, "find_active_markets", boom)
    result = trader._find_active_markets_with_fallback(object(), ["S1", "S2", "S3"])
    assert len(result) == 0
    assert result.total_available == 0
    assert result.tradable_count == 0


class _CountingClient:
    """Counting stand-in for KalshiClient that returns two valid markets per
    series so the real finder runs its orderbook batch path."""

    def __init__(self):
        self.get_markets_calls = 0
        self.orderbook_batch_calls = 0

    def get_markets(self, series_ticker=None, status="open", limit=50):
        self.get_markets_calls += 1
        close_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        return [
            {
                "ticker": f"{series_ticker}-26NOV090415-15",
                "series_ticker": series_ticker,
                "status": "active",
                "close_time": close_time,
                "floor_strike": 95000.0 if "BTC" in series_ticker else 1.0,
                "yes_bid_dollars": "0.85",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.15",
                "yes_bid_size_fp": "100",
                "no_bid_size_fp": "100",
            },
            {
                "ticker": f"{series_ticker}-26NOV090430-30",
                "series_ticker": series_ticker,
                "status": "active",
                "close_time": close_time,
                "floor_strike": 95000.0 if "BTC" in series_ticker else 1.0,
                "yes_bid_dollars": "0.85",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.15",
                "yes_bid_size_fp": "100",
                "no_bid_size_fp": "100",
            },
        ]

    def get_orderbooks_batch(self, tickers):
        self.orderbook_batch_calls += 1
        return {t: {"yes": [[75, 50], [78, 30]], "no": [[23, 50], [22, 30]]}
                for t in tickers}


def test_real_finder_no_cycle_over_budget(monkeypatch):
    """End-to-end: with the real finder, one half refresh costs 27 get_markets
    plus one orderbook batch (28), never more than the 40 request budget."""
    trader._MARKET_DISCOVERY_CACHE.clear()
    monkeypatch.setattr(trader, "find_active_markets",
                        market_finder.find_active_markets)
    client = _CountingClient()

    per_call = []
    for _ in range(2):
        before = (client.get_markets_calls, client.orderbook_batch_calls)
        trader._find_active_markets_with_fallback(client, SERIES_53)
        after = (client.get_markets_calls, client.orderbook_batch_calls)
        per_call.append((after[0] - before[0]) + (after[1] - before[1]))

    assert max(per_call) <= 40
    assert per_call[0] == 27 + 1
    assert per_call[1] == 26 + 1


def test_empty_early_skip_result_refreshes_after_short_ttl(monkeypatch):
    """An empty early-skip result retries on the next cycle instead of waiting
    the full 120s discovery TTL; a non-empty result keeps the normal TTL."""
    trader._MARKET_DISCOVERY_CACHE.clear()
    clock = {"now": 1000.0}
    monkeypatch.setattr(trader.time, "time", lambda: clock["now"])
    calls = {"n": 0}

    def fake_finder(client, target_series=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _MarketResult([], total_available=12, tradable_count=0)
        return _result(target_series)

    monkeypatch.setattr(trader, "find_active_markets", fake_finder)
    series = ["S1", "S2", "S3"]

    first = trader._find_active_markets_with_fallback(object(), series)
    assert len(first) == 0 and calls["n"] == 1

    clock["now"] += trader._MARKET_DISCOVERY_EMPTY_TTL_S + 1.0
    second = trader._find_active_markets_with_fallback(object(), series)
    assert len(second) == 3 and calls["n"] == 2

    clock["now"] += trader._MARKET_DISCOVERY_EMPTY_TTL_S + 1.0
    third = trader._find_active_markets_with_fallback(object(), series)
    assert len(third) == 3 and calls["n"] == 2  # non-empty result still cached