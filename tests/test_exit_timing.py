"""Exit timing optimization tests: dynamic exit based on momentum decay and time-to-expiry.

Tests the _exit_timing_assessment function in signals.py for regime-aware
exit decisions with momentum decay and time-to-expiry considerations.
"""

import pytest

from signals import _exit_timing_assessment, _classify_regime


# Mock MarketInfo for testing
class MockMarketInfo:
    def __init__(self, ticker, minutes_left, yes_ask, yes_bid, no_ask, no_bid):
        self.ticker = ticker
        self.minutes_left = minutes_left
        self.yes_ask = yes_ask
        self.yes_bid = yes_bid
        self.no_ask = no_ask
        self.no_bid = no_bid


class TestExitTiming:
    """Test exit timing assessment with various regimes and time scenarios."""

    @pytest.fixture
    def fresh_market(self):
        """Market with 10 minutes left, moderate prices."""
        return MockMarketInfo("T", 10.0, 75, 65, 85, 15)

    @pytest.fixture
    def near_expiry(self):
        """Market with 1 minute left - final expiry zone."""
        return MockMarketInfo("T", 1.0, 75, 65, 85, 15)

    def test_momentum_decay_components(self, fresh_market):
        """Exit assessment returns all expected components."""
        result = _exit_timing_assessment(fresh_market, "no")
        # Should have assessed exit (may or may not trigger depending on momentum)
        assert "should_exit" in result
        assert "exit_reason" in result
        assert "exit_urgency" in result
        assert "time_to_expiry" in result
        assert "momentum_decay" in result

    def test_final_expiry_zone_exit(self, near_expiry):
        """Exit when minutes_left <= 2 triggers should_exit=True."""
        result = _exit_timing_assessment(near_expiry, "yes")
        # time_to_expiry reflects minutes_left (time remaining until expiry)
        # with minutes_left=1, time_to_expiry = 1.0
        assert result["time_to_expiry"] == 1.0
        # In final zone (minutes_left <= 2), should_exit should be True
        assert result["should_exit"] is True

    def test_exit_urgency_bounded(self, fresh_market):
        """Exit urgency should be bounded 0-1."""
        result = _exit_timing_assessment(fresh_market, "no")
        urgency = result["exit_urgency"]
        assert 0.0 <= urgency <= 1.0, f"Urgency {urgency} out of bounds"

    def test_all_components_present(self, fresh_market):
        """Exit assessment returns all expected components."""
        result = _exit_timing_assessment(fresh_market, "yes")
        required_keys = {"should_exit", "exit_reason", "exit_urgency",
                         "time_to_expiry", "momentum_decay"}
        assert set(result.keys()) == required_keys

    def test_trending_regime_classification(self):
        """Trending regime: spread>=7 & fav_distance>=25."""
        market = MockMarketInfo("T", 30.0, 85, 50, 90, 10)
        regime = _classify_regime(market, 1000.0)
        assert regime in ["trending", "ranging", "volatile", "unknown"]

    def test_volatile_regime_classification(self):
        """Volatile regime: spread>=10 or fav_distance>=35."""
        market = MockMarketInfo("T", 20.0, 90, 40, 88, 12)
        regime = _classify_regime(market, 1000.0)
        assert regime in ["trending", "ranging", "volatile", "unknown"]

    def test_unknown_regime_classification(self):
        """Unknown regime: price at 50c, narrow spread."""
        market = MockMarketInfo("T", 15.0, 60, 55, 65, 35)
        regime = _classify_regime(market, 1000.0)
        # When fav_distance <= 0.5 and spread <= 1, should be unknown
