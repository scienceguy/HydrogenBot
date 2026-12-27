"""Tests for gates.py spot-audit fixes (gate5 fail-closed + spot_with_age age attribution).

Covers:
- Fix A: missing spot fails closed with no market-mid proxy and no fabricated
  spot_state spot/timestamp.
- Fix B: spot_with_age returns the age from the cache entry that actually
  supplied the price (binance first, coinbase fallback).
"""

import time
import pytest
from dataclasses import dataclass
from unittest.mock import patch

import config
import gates


@dataclass
class MockMarket:
    """Minimal market whose asset_for() resolves to BTC."""
    ticker: str = "KXBTC15M-26DEC090415-95000"
    series: str = "KXBTC15M"
    strike: float = 95000.0
    strike_type: str = "floor"
    minutes_left: float = 8.0
    raw: dict = None

    def __post_init__(self):
        if self.raw is None:
            self.raw = {"ticker": self.ticker, "event_ticker": self.ticker.split("-")[0]}


@pytest.fixture(autouse=True)
def _clear_gates_caches_and_no_feeds(monkeypatch):
    """Isolate gate5/spot_with_age tests from real feeds and leaked cache."""
    import gates as _g
    _g._spot_cache.clear()
    _g._spot_cache_cb.clear()
    monkeypatch.setattr(_g, "SHM_SPOT_AVAILABLE", False)
    monkeypatch.setattr(_g, "TICK_BUS_AVAILABLE", False)
    yield
    _g._spot_cache.clear()
    _g._spot_cache_cb.clear()


def _evaluate(market, spot_state, orderbook=None, spot_with_age_return=None):
    """Run evaluate_entry with non-gate5 gates disabled."""
    with patch.object(config, "GATES_ENABLED", True), \
         patch.object(config, "GATES_ATR_ENABLED", False), \
         patch.object(config, "GATES_TIME_DECAY_ENABLED", False), \
         patch.object(config, "GATES_SHADOW_MODE", False):
        if spot_with_age_return is not None:
            with patch.object(gates, "spot_with_age",
                              lambda asset: spot_with_age_return):
                return gates.evaluate_entry(
                    market=market,
                    spot_state=spot_state,
                    orderbook=orderbook,
                    side="yes",
                    entry_price_cents=95,
                )
        return gates.evaluate_entry(
            market=market,
            spot_state=spot_state,
            orderbook=orderbook,
            side="yes",
            entry_price_cents=95,
        )


class TestGate5FailClosedSpot:
    """Fix A: missing spot must fail closed, no fabricated timestamp/proxy."""

    def test_gate5_blocks_missing_spot_no_fake_timestamp(self):
        """spot_state={} and no external spot -> blocked with gate5 reason.

        No market-mid proxy is fabricated and no spot_state spot/timestamp is
        invented; gate5 owns the staleness decision and denies.
        """
        market = MockMarket(strike=95000.0, minutes_left=8.0)
        res = _evaluate(market, spot_state={}, spot_with_age_return=(None, None))
        assert res.allowed is False
        assert any("gate5" in r for r in res.reasons), res.reasons
        # No proxy source recorded: the market-mid spot proxy is removed entirely.
        assert res.metrics.get("spot_source") != "market_mid_yes_proxy"
        assert res.metrics.get("spot_proxy") is not True


class TestSpotWithAgeAttribution:
    """Fix B: the returned age belongs to the cache entry that supplied the price."""

    def test_coinbase_fallback_fresh_price_returns_its_age(self):
        """Binance cache empty, Coinbase cache fresh -> age from Coinbase entry."""
        asset = "BTC"
        now = time.time()
        gates._spot_cache_cb[asset] = (now, now, 100000.0)
        with patch.object(gates, "spot_for", lambda a: 100000.0):
            price, age = gates.spot_with_age(asset)
        assert price == 100000.0
        assert age is not None
        assert 0.0 <= age < 1.0, age

    def test_binance_first_behavior_unchanged(self):
        """Binance cache fresh + Coinbase cache stale -> age from Binance entry."""
        asset = "BTC"
        now = time.time()
        gates._spot_cache[asset] = (now, now, 99000.0)
        gates._spot_cache_cb[asset] = (now - 100.0, now - 100.0, 100000.0)
        with patch.object(gates, "spot_for", lambda a: 99000.0):
            price, age = gates.spot_with_age(asset)
        assert price == 99000.0
        assert age is not None
        assert 0.0 <= age < 1.0, age
        # Age must reflect the fresh Binance entry, not the ~100s-old Coinbase one.
        assert age < 10.0
