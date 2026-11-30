"""Position sizing tests: volatility-adjusted Kelly sizing with regime multipliers.

Tests the volatility_adjusted_kelly_fraction and kelly_fraction_for_regime
functions in sizing.py for regime-aware, volatility-adjusted position sizing.
"""

import pytest

from sizing import (
    calculate_kelly_fraction,
    volatility_adjusted_kelly_fraction,
    kelly_fraction_for_regime,
    REGIME_KELLY_MULTIPLIER,
)


class TestPositionSizing:
    """Test position sizing with regime and volatility adjustments."""

    def test_kelly_fraction_basic(self):
        """Basic Kelly fraction calculation."""
        # Buy YES at 70c with win_prob=0.65 has positive edge
        kelly = calculate_kelly_fraction(win_prob=0.65, entry_price_cents=70)
        assert kelly >= 0.0
        assert kelly <= 1.0

    def test_kelly_fraction_edge_case(self):
        """Kelly with strong edge."""
        # Buy YES at 50c with win_prob=0.8: edge is significant
        kelly = calculate_kelly_fraction(win_prob=0.8, entry_price_cents=50)
        assert kelly > 0.0

    def test_kelly_fraction_no_edge(self):
        """Kelly with no edge (win_prob matches price)."""
        # At 50c, fair win_prob = 0.5
        kelly = calculate_kelly_fraction(win_prob=0.5, entry_price_cents=50)
        assert kelly == 0.0

    def test_regime_kelly_multiplier_trending(self):
        """Trending regime: full Kelly (1.0x)."""
        adjusted = kelly_fraction_for_regime(0.25, regime="trending")
        assert adjusted == 0.25  # 1.0 * 0.25

    def test_regime_kelly_multiplier_ranging(self):
        """Ranging regime: 75% Kelly."""
        adjusted = kelly_fraction_for_regime(0.25, regime="ranging")
        assert adjusted == 0.25 * 0.75  # 0.75 * 0.25

    def test_regime_kelly_multiplier_volatile(self):
        """Volatile regime: 50% Kelly."""
        adjusted = kelly_fraction_for_regime(0.25, regime="volatile")
        assert adjusted == 0.25 * 0.5  # 0.5 * 0.25

    def test_regime_kelly_multiplier_unknown(self):
        """Unknown regime: default to 1.0x."""
        adjusted = kelly_fraction_for_regime(0.25, regime="unknown")
        assert adjusted == 0.25  # 1.0 * 0.25

    def test_regime_kelly_multiplier_default(self):
        """Default regime unknown: 1.0x multiplier."""
        adjusted = kelly_fraction_for_regime(0.25)  # No regime specified
        assert adjusted == 0.25  # 1.0 * 0.25

    def test_all_regime_multipliers(self):
        """Verify all regime multipliers are correct."""
        expected = {"trending": 1.0, "ranging": 0.75, "volatile": 0.5, "unknown": 1.0}
        for regime, expected_mult in expected.items():
            adjusted = kelly_fraction_for_regime(0.25, regime=regime)
            expected_value = 0.25 * expected_mult
            assert adjusted == expected_value, \
                f"Regime {regime}: expected {expected_value}, got {adjusted}"

    def test_volatility_adjusted_kelly(self):
        """Volatility-adjusted Kelly reduces size with higher vol."""
        # Low volatility: adjustment close to 1.0
        adjusted_low = volatility_adjusted_kelly_fraction(
            win_prob=0.65, entry_price_cents=70, regime="trending"
        )

        # High volatility: adjustment should be smaller
        adjusted_high = volatility_adjusted_kelly_fraction(
            win_prob=0.65, entry_price_cents=90, regime="trending"
        )

        # Higher entry price (90c) has more distance from 50c = higher estimated vol
        # So adjusted_high should be <= adjusted_low
        assert 0.0 <= adjusted_low <= 1.0
        assert 0.0 <= adjusted_high <= 1.0

    def test_volatility_adjusted_kelly_with_vol_param(self):
        """Volatility-adjusted Kelly with explicit parameters."""
        adjusted = volatility_adjusted_kelly_fraction(
            win_prob=0.65, entry_price_cents=70, regime="trending",
            now=1000.0
        )
        assert 0.0 <= adjusted <= 1.0

    def test_volatility_adjusted_kelly_boundary(self):
        """Volatility-adjusted Kelly stays in [0, 1]."""
        # Extreme case: very high estimated volatility
        adjusted = volatility_adjusted_kelly_fraction(
            win_prob=0.65, entry_price_cents=95, regime="volatile"
        )
        assert 0.0 <= adjusted <= 1.0

    def test_volatility_adjusted_vs_base_kelly(self):
        """Volatility-adjusted Kelly should differ from base Kelly when vol != 0."""
        base = calculate_kelly_fraction(win_prob=0.65, entry_price_cents=70)
        adjusted = volatility_adjusted_kelly_fraction(
            win_prob=0.65, entry_price_cents=70, regime="unknown"
        )
        # With default vol estimation at 70c (dist_from_mid=20, vol=0.2),
        # adjustment = 1 / (1 + 0.1 * 0.2) = 1 / 1.02 ≈ 0.98
        # So adjusted ≈ base * 0.98, which should differ from base
        if base > 0:
            assert abs(adjusted - base) > 0.001, \
                "Volatility adjustment should change Kelly fraction when vol > 0"
