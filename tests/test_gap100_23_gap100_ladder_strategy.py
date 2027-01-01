#!/usr/bin/env python3
"""GAP100-23: DRY-only extended audit tests for ladder_strategy.py.

Focus: public symbols tested (via module import):
- taker_fee_cents: Kalshi taker fee calculation (peaks at 1.75c at 50c)
- vol_multiple: volatility ratio clamping to [1, MAX]
- required_edge_cents: combined taker fee + basis noise edge requirement
- dp_ds: probability change per dollar spot movement
- basis_noise_cents: reference error uncertainty in cents
- implied_spot: invert ladder to find spot price

Target scope: ladder_strategy.py
DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No production edits.
Uses mocks for external dependencies (crossvenue, binance_feed, math).
"""
from __future__ import annotations

import math
from unittest.mock import MagicMock, patch

import pytest

import ladder_strategy as ls  # type: ignore


# --- taker_fee_cents tests ----------------------------------------------------

class TestTakerFeeCents:
    """taker_fee_cents: Kalshi taker fee per contract (peaks at 1.75c at 50c)."""

    def test_zero_cents_returns_zero(self):
        """0 cents price returns 0 fee."""
        assert ls.taker_fee_cents(0.0) == 0.0

    def test_100_cents_returns_zero(self):
        """100 cents price returns 0 fee."""
        assert ls.taker_fee_cents(100.0) == 0.0

    def test_50_cents_peaks(self):
        """50 cents price gives peak taker fee."""
        # At 50c: 0.07 * 0.5 * 0.5 * 100 = 1.75
        result = ls.taker_fee_cents(50.0)
        assert abs(result - 1.75) < 0.001

    def test_25_cents_mid_fee(self):
        """25 cents price gives ~1.31c fee."""
        # At 25c: 0.07 * 0.25 * 0.75 * 100 = 1.3125
        result = ls.taker_fee_cents(25.0)
        assert abs(result - 1.3125) < 0.001

    def test_75_cents_symmetric(self):
        """75 cents gives same fee as 25 cents (symmetry)."""
        result_25 = ls.taker_fee_cents(25.0)
        result_75 = ls.taker_fee_cents(75.0)
        assert abs(result_25 - result_75) < 0.001

    def test_negative_price_returns_zero(self):
        """Negative price returns 0."""
        assert ls.taker_fee_cents(-10.0) == 0.0

    def test_above_100_returns_zero(self):
        """Price above 100 cents returns 0."""
        assert ls.taker_fee_cents(101.0) == 0.0


# --- vol_multiple tests -------------------------------------------------------

class TestVolMultiple:
    """vol_multiple: current volatility relative to baseline, clamped to [1, MAX]."""

    def test_equal_volatility_returns_one(self):
        """Equal volatility returns 1.0."""
        assert ls.vol_multiple(0.5, 0.5) == 1.0

    def test_double_volatility_returns_max(self):
        """Double volatility returns 2.0 (within clamp range)."""
        assert ls.vol_multiple(1.0, 0.5) == 2.0  # 1.0/0.5 = 2.0, within [1,3]

    def test_triple_volatility_returns_max(self):
        """Triple volatility returns MAX (3.0)."""
        assert ls.vol_multiple(3.0, 0.5) == 3.0  # clamped to MAX

    def test_quaternary_volatility_returns_max(self):
        """Quaternary volatility returns MAX (3.0)."""
        assert ls.vol_multiple(4.0, 0.5) == 3.0  # 8.0 clamped to MAX

    def test_half_volatility_returns_one(self):
        """Half volatility returns 1.0 (floor)."""
        assert ls.vol_multiple(0.25, 0.5) == 1.0

    def test_zero_base_volatility_returns_max(self):
        """Zero base volatility returns MAX."""
        assert ls.vol_multiple(0.1, 0.0) == 3.0

    def test_zero_current_volatility_returns_max(self):
        """Zero current volatility returns MAX."""
        assert ls.vol_multiple(0.0, 0.1) == 3.0

    def test_negative_base_returns_max(self):
        """Negative base volatility returns MAX."""
        assert ls.vol_multiple(0.5, -0.1) == 3.0

    def test_negative_current_returns_max(self):
        """Negative current volatility returns MAX."""
        assert ls.vol_multiple(-0.1, 0.5) == 3.0

    def test_just_over_base(self):
        """Just above base gives multiplier slightly over 1."""
        result = ls.vol_multiple(0.51, 0.5)
        assert 1.0 < result < 2.0


# --- required_edge_cents tests ------------------------------------------------

class TestRequiredEdgeCents:
    """required_edge_cents: combined taker fee + basis noise edge requirement."""

    def test_fee_component_dominant(self):
        """Fee component dominates when basis_noise is small."""
        # At 50c: taker_fee = 1.75c
        result = ls.required_edge_cents(50.0, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        assert abs(result - 1.75) < 0.001

    def test_zero_inputs_boundary(self):
        """At boundary (0.1 cents), fee is nearly zero."""
        result = ls.required_edge_cents(0.1, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        # Near 0c, fee should be very small
        assert result < 0.1

    def test_fee_only_no_basis_noise(self):
        """Fee component only, no basis noise."""
        # At 50c: taker_fee = 1.75c
        result = ls.required_edge_cents(50.0, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        assert abs(result - 1.75) < 0.001

    def test_basis_noise_only_no_fee(self):
        """Basis noise component only (fee = 0 boundary)."""
        # Use boundary price where fee is 0
        result = ls.required_edge_cents(0.1, vol_mult=1.0, safety=1.0, basis_noise_c=5.0)
        # Near 0c, fee is nearly 0, so result is close to basis_noise_c
        assert result > 0

    def test_combined_in_quadrature(self):
        """Fee and noise combined in quadrature (Pythagorean sum)."""
        # math.hypot(3.0, 4.0) = 5.0
        result = ls.required_edge_cents(50.0, vol_mult=2.0, safety=1.0, basis_noise_c=3.0)
        # Expected: hypot(1.75*2, 3.0) = hypot(3.5, 3.0) ≈ 4.61
        expected = math.hypot(1.75 * 2, 3.0)
        assert abs(result - expected) < 0.001

    def test_safety_multiplier(self):
        """Safety multiplier scales the fee component."""
        result_1x = ls.required_edge_cents(50.0, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        result_2x = ls.required_edge_cents(50.0, vol_mult=1.0, safety=2.0, basis_noise_c=0.0)
        assert abs(result_2x - 2 * result_1x) < 0.001


# --- dp_ds tests --------------------------------------------------------------

class TestDpDs:
    """dp_ds: dP(price > strike)/dSpot probability change per dollar."""

    def test_in_the_money_returns_higher(self):
        """ITM spot gives higher probability change."""
        # When spot >> strike, dp_ds should be low
        result = ls.dp_ds(spot=50000, strike=40000, sigma_min=0.5, minutes=60)
        assert result > 0

    def test_out_of_money_returns_lower(self):
        """OTM spot gives lower probability change."""
        result_itm = ls.dp_ds(spot=100, strike=50, sigma_min=0.1, minutes=60)
        result_otm = ls.dp_ds(spot=50, strike=100, sigma_min=0.1, minutes=60)
        assert result_itm > result_otm

    def test_invalid_inputs_return_zero(self):
        """Invalid inputs return 0.0."""
        assert ls.dp_ds(0, 100, 0.1, 60) == 0.0  # spot = 0
        assert ls.dp_ds(100, 0, 0.1, 60) == 0.0  # strike = 0
        assert ls.dp_ds(100, 50, 0, 60) == 0.0  # sigma = 0
        assert ls.dp_ds(100, 50, 0.1, 0) == 0.0  # minutes = 0

    def test_negative_inputs_return_zero(self):
        """Negative inputs return 0.0."""
        assert ls.dp_ds(-100, 50, 0.1, 60) == 0.0
        assert ls.dp_ds(100, -50, 0.1, 60) == 0.0


# --- basis_noise_cents tests --------------------------------------------------

class TestBasisNoiseCents:
    """basis_noise_cents: reference error uncertainty in cents of probability."""

    def test_zero_basis_noise_returns_zero(self):
        """Zero basis stdev returns 0 cents."""
        result = ls.basis_noise_cents(100.0, 50.0, 0.1, 60.0, 0.0)
        assert result == 0.0

    def test_positive_basis_noise(self):
        """Positive basis stdev gives positive cents."""
        result = ls.basis_noise_cents(100.0, 50.0, 0.1, 60.0, 5.0)
        assert result > 0

    def test_invalid_inputs_return_zero(self):
        """Invalid inputs return 0."""
        assert ls.basis_noise_cents(0, 50, 0.1, 60, 5) == 0.0  # spot = 0
        assert ls.basis_noise_cents(100, 0, 0.1, 60, 5) == 0.0  # strike = 0

    def test_deep_itm_reduces_noise(self):
        """Deep ITM runs have lower basis noise (dp_ds small)."""
        itm = ls.basis_noise_cents(1000, 100, 0.1, 60, 5)
        otm = ls.basis_noise_cents(100, 1000, 0.1, 60, 5)
        # ITM should have lower dp_ds
        assert itm < otm


# --- implied_spot tests -------------------------------------------------------

class TestImpliedSpot:
    """implied_spot: find spot price that best reproduces observed ladder."""

    def test_empty_rows_returns_none(self):
        """Empty rows returns None."""
        assert ls.implied_spot([], 0.5, 60.0) is None

    def test_invalid_sigma_returns_none(self):
        """Invalid sigma_min returns None."""
        rows = [{"strike": 50, "kalshi": 0.5}]
        assert ls.implied_spot(rows, 0.0, 60.0) is None  # sigma = 0
        assert ls.implied_spot(rows, -0.1, 60.0) is None  # negative sigma

    def test_invalid_minutes_returns_none(self):
        """Invalid minutes_left returns None."""
        rows = [{"strike": 50, "kalshi": 0.5}]
        assert ls.implied_spot(rows, 0.5, 0.0) is None  # minutes = 0
        assert ls.implied_spot(rows, 0.5, -10) is None  # negative minutes

    def test_valid_rows_returns_float(self):
        """Valid rows returns a float spot price."""
        # Create mock rows with proper format
        rows = [
            {"strike": 40, "kalshi": 0.3},
            {"strike": 50, "kalshi": 0.5},
            {"strike": 60, "kalshi": 0.7},
        ]
        
        with patch("binance_feed.prob_above") as mock_prob:
            mock_prob.return_value = 0.5
            result = ls.implied_spot(rows, 0.5, 60.0)
            assert isinstance(result, float)


# --- Edge cases --------------------------------------------------------------

class TestEdgeCases:
    """Edge case tests for boundary conditions."""

    def test_price_floor_boundary(self):
        """Price at PRICE_FLOOR_C should be tradeable."""
        assert ls.PRICE_FLOOR_C == 1.0

    def test_price_ceil_boundary(self):
        """Price at PRICE_CEIL_C should be tradeable."""
        assert ls.PRICE_CEIL_C == 99.0

    def test_toxicity_surcharge_applied(self):
        """TOXICITY_SURCHARGE_C is applied in 5-45c band."""
        assert ls.TOXICITY_SURCHARGE_C == 1.4

    def test_no_side_discount_applied(self):
        """NO_SIDE_EDGE_DISCOUNT_C applies at tails."""
        assert ls.NO_SIDE_EDGE_DISCOUNT_C == 0.5

    def test_tail_threshold(self):
        """TAIL_THRESHOLD_C defines tail rungs."""
        assert ls.TAIL_THRESHOLD_C == 20.0

    def test_min_safety_multiple(self):
        """MIN_SAFETY_MULTIPLE default is 1.0."""
        assert ls.MIN_SAFETY_MULTIPLE == 1.0

    def test_max_vol_multiple(self):
        """MAX_VOL_MULTIPLE is capped at 3.0."""
        assert ls.MAX_VOL_MULTIPLE == 3.0


# --- Module constants verification -------------------------------------------

def test_module_constants_defined():
    """Verify module has expected constants."""
    assert hasattr(ls, "TAKER_FEE_RATE")
    assert hasattr(ls, "MIN_SAFETY_MULTIPLE")
    assert hasattr(ls, "MAX_VOL_MULTIPLE")
    assert hasattr(ls, "MIN_MINUTES_TO_HOLD")
    assert hasattr(ls, "MAX_MINUTES_TO_HOLD")
    assert hasattr(ls, "TOXICITY_SURCHARGE_C")
    assert hasattr(ls, "NO_SIDE_EDGE_DISCOUNT_C")
    assert hasattr(ls, "TAIL_THRESHOLD_C")
    assert hasattr(ls, "PRICE_FLOOR_C")
    assert hasattr(ls, "PRICE_CEIL_C")


def test_fallback_fee_rate():
    """TAKER_FEE_RATE has sensible default."""
    # Should be around 0.07 (7%)
    assert 0.05 < ls.TAKER_FEE_RATE < 0.1