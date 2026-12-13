"""Unit tests for signals._apply_momentum_boost."""

import pytest
from signals import _apply_momentum_boost


class TestApplyMomentumBoost:
    """Test the momentum EV boost helper function."""

    def test_disabled_when_unaligned(self):
        """When momentum direction doesn't match trade direction, no boost."""
        mom = {"change_5m": 0.10, "velocity_1m": 0.05, "aligned": True, "direction": "UP"}
        result = _apply_momentum_boost(0.50, mom, bullish=False)
        assert result == 0.50, f"Expected 0.50 (unaligned), got {result}"

    def test_disabled_when_not_aligned(self):
        """When aligned=False, no boost regardless of direction."""
        mom = {"change_5m": 0.10, "velocity_1m": 0.05, "aligned": False, "direction": "UP"}
        result = _apply_momentum_boost(0.50, mom, bullish=True)
        assert result == 0.50, f"Expected 0.50 (not aligned), got {result}"

    def test_boost_applies_when_aligned_and_thresholds_met(self):
        """When aligned, thresholds met, and side matches, boost is applied."""
        mom = {
            "change_5m": 0.15,
            "velocity_1m": 0.08,
            "aligned": True,
            "direction": "UP",
        }
        result = _apply_momentum_boost(0.50, mom, bullish=True)
        assert result == 0.50 + config.GATES_MOMENTUM_BOOST_Q
        assert result > 0.50

    def test_boost_capped_at_0_999(self):
        """Boosted probability is capped at 0.999."""
        mom = {
            "change_5m": 0.50,
            "velocity_1m": 0.50,
            "aligned": True,
            "direction": "UP",
        }
        result = _apply_momentum_boost(0.995, mom, bullish=True)
        assert result == 0.999

    def test_thresholds_not_met_no_boost(self):
        """When change_5m below threshold, no boost applied."""
        mom = {
            "change_5m": 0.0001,  # below config.GATES_MOMENTUM_MIN_CHANGE_5M (0.0005)
            "velocity_1m": 0.05,
            "aligned": True,
            "direction": "UP",
        }
        result = _apply_momentum_boost(0.50, mom, bullish=True)
        assert result == 0.50

    def test_velocity_below_threshold_no_boost(self):
        """When velocity_1m below threshold, no boost applied."""
        mom = {
            "change_5m": 0.10,
            "velocity_1m": 0.0001,  # below config.GATES_MOMENTUM_MIN_VELOCITY_1M (0.0002)
            "aligned": True,
            "direction": "UP",
        }
        result = _apply_momentum_boost(0.50, mom, bullish=True)
        assert result == 0.50


import config
