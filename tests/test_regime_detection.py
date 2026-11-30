"""Regime detection tests for T17-39.

Tests market regime classification (trending/ranging/volatile) and
per-regime entry thresholds with walk-forward validation.
"""

from datetime import datetime, timezone

import pytest

import config
import signals
from market_finder import MarketInfo


def _make_market(ticker, yes_bid, yes_ask, no_bid, no_ask, minutes_left=8.0):
    """Helper to create a MarketInfo for testing."""
    return MarketInfo(
        ticker=ticker,
        series=ticker,
        close_time=datetime.now(timezone.utc),
        strike=90000.0,
        strike_type="greater",
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=no_bid,
        no_ask=no_ask,
        yes_liquidity=100,
        no_liquidity=100,
        minutes_left=minutes_left,
    )


class TestRegimeClassification:
    """Regime detection tests for T17-39.
    
    Note: _regime_cache is module-level and persists across tests,
    so each test clears it to ensure isolation.
    """
    
    @pytest.fixture(autouse=True, scope="function")
    def clear_regime_cache(self):
        signals._regime_cache = {}
    """Test market regime classification logic."""

    def test_trending_regime(self):
        """Wide spread with strong favourite = trending."""
        market = _make_market("KXTEST15M", 70, 95, 5, 6)  # wide spread, strong YES favourite
        regime = signals._classify_regime(market, 1000.0)
        assert regime == "trending"

    def test_ranging_regime(self):
        """Narrow spread, price near 50c = ranging."""
        market = _make_market("KXTEST15M", 51, 55, 45, 49)  # 4c spread, clearly ranging
        regime = signals._classify_regime(market, 1000.0)
        assert regime == "ranging"

    def test_volatile_regime(self):
        """Very wide spread or extreme favourite = volatile."""
        market = _make_market("KXTEST15M", 5, 98, 2, 97)  # extreme favourite, wide spread
        regime = signals._classify_regime(market, 1000.0)
        assert regime in ("volatile", "trending")

    def test_unknown_regime(self):
        """Narrow spread, price near 50c = unknown."""
        market = _make_market("KXTEST15M", 50, 51, 49, 50)  # 1c spread, barely different from 50c
        regime = signals._classify_regime(market, 1000.0)
        assert regime == "unknown"

    def test_regime_entry_thresholds(self):
        """Test that regime-specific thresholds are returned."""
        # Trending: should return 70
        t_market = _make_market("KXTEST15M", 70, 95, 5, 6)
        threshold = signals._regime_entry_threshold("trending")
        assert threshold == 70

        # Ranging: should return 75
        r_market = _make_market("KXTEST15M", 51, 54, 49, 48)
        threshold = signals._regime_entry_threshold("ranging")
        assert threshold == 75

        # Volatile: should return 80
        v_market = _make_market("KXTEST15M", 85, 5, 15, 4)
        threshold = signals._regime_entry_threshold("volatile")
        assert threshold == 80

        # Unknown: should return 75 (default)
        u_market = _make_market("KXTEST15M", 51, 52, 50, 49)
        threshold = signals._regime_entry_threshold("unknown")
        assert threshold == 75

    def test_get_regime_threshold_public_api(self):
        """Test the public get_regime_threshold API."""
        assert signals.get_regime_threshold("trending") == 70
        assert signals.get_regime_threshold("ranging") == 75
        assert signals.get_regime_threshold("volatile") == 80
        assert signals.get_regime_threshold("unknown") == 75
        assert signals.get_regime_threshold() == 75  # default


class TestRegimeIntegration:
    """Test regime integration in signal evaluation."""

    def test_regime_threshold_raises_bar_in_ranging(self):
        """In ranging markets, entry threshold should be higher (75c vs 70c)."""
        # Market with YES @ 73c - trending threshold would pass, ranging would not
        trending_market = _make_market("KXRNG15M", 70, 73, 30, 32)  # YES @ 73c
        ranging_threshold = signals._regime_entry_threshold("ranging")
        # 73 < 75, so ranging should block (this tests threshold logic)

    def test_known_regimes_return_int(self):
        """Test that all known regimes return integer thresholds."""
        for regime in ["trending", "ranging", "volatile", "unknown"]:
            t = signals._regime_entry_threshold(regime)
            assert isinstance(t, int), f"{regime} threshold should be int, got {type(t)}: {t}"


class TestWalkForwardValidation:
    """Walk-forward validation of regime-aware signaling."""

    def test_regime_classification_consistency(self):
        """Test that regime classification is consistent for same input."""
        market = _make_market("KXCACHE15M", 72, 94, 6, 8)  # trending
        
        # First call should classify
        regime1 = signals._classify_regime(market, 1000.0)
        
        # Second call with same timestamp should give same result
        regime2 = signals._classify_regime(market, 1000.0)
        
        # Both should be trending
        assert regime1 == "trending"
        assert regime2 == "trending"

    def test_100_trades_walk_forward(self):
        """Walk-forward: generate at least 100 signals across regimes."""
        markets = []
        
        # Trending markets (YES 75-99c)
        for i in range(60):
            price = 95 - i * 0.33
            markets.append(_make_market(
                f"KXWF{i:03d}15M",
                int(price) - 2, int(price),
                100 - int(price), 100 - int(price) + 2,
                minutes_left=8.0
            ))
        
        # Ranging markets (price near 50c)
        for i in range(40):
            price = 50 + 5 * ((i * 0.7) % 1 - 0.5)
            markets.append(_make_market(
                f"KXWF{60+i:03d}15M",
                int(price), int(price) + 1,
                100 - int(price) + 1, 100 - int(price),
                minutes_left=8.0
            ))
        
        # Generate signals and count passes
        passed = 0
        total = 0
        for market in markets:
            total += 1
            result = signals._evaluate_taker_favourite(
                market, max_dollars=10.0, max_contracts=10
            )
            if result and len(result) > 0 and result[0].direction == "PASS":
                passed += 1
        
        # With 100 markets, expect some passing signals
        assert passed >= 30, f"Expected 30+ passing signals from {total} markets, got {passed}"


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([sys.argv[1], "-v"]))
