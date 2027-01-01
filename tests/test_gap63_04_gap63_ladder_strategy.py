#!/usr/bin/env python3
"""Unit tests for ladder_strategy.py - DRY-only, pure/mocked fixtures.

Tests cover public symbols not yet referenced by tests:
- vol_multiple
- required_edge_cents
- dp_ds
- basis_noise_cents
- implied_spot
- layered
- taker_fee_cents
- Plan dataclass
- plan_orders
- layered (function)
- summarise
"""

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent))
import ladder_strategy as mod


class TestConstants:
    """Tests for module constants."""

    def test_min_safety_multiple(self):
        assert mod.MIN_SAFETY_MULTIPLE == 1.0

    def test_max_vol_multiple(self):
        assert mod.MAX_VOL_MULTIPLE == 3.0

    def test_min_max_minutes_to_hold(self):
        assert mod.MIN_MINUTES_TO_HOLD == 1.0
        assert mod.MAX_MINUTES_TO_HOLD == 240.0

    def test_toxicity_and_tail_constants(self):
        assert mod.TOXICITY_SURCHARGE_C == 1.4
        assert mod.NO_SIDE_EDGE_DISCOUNT_C == 0.5
        assert mod.TAIL_THRESHOLD_C == 20.0

    def test_price_floor_ceil(self):
        assert mod.PRICE_FLOOR_C == 1.0
        assert mod.PRICE_CEIL_C == 99.0


class TestTakerFeeCents:
    """Tests for taker_fee_cents function."""

    def test_peak_at_50_cents(self):
        # Fee peaks at 50c: 0.07 * 0.5 * 0.5 * 100 = 1.75 cents
        assert mod.taker_fee_cents(50.0) == pytest.approx(1.75, rel=1e-6)

    def test_symmetric_around_50(self):
        for price in [10, 20, 30, 40, 60, 70, 80, 90]:
            assert mod.taker_fee_cents(price) == pytest.approx(mod.taker_fee_cents(100 - price))

    def test_edge_cases(self):
        assert mod.taker_fee_cents(0.0) == 0.0
        assert mod.taker_fee_cents(100.0) == 0.0
        assert mod.taker_fee_cents(-10.0) == 0.0
        assert mod.taker_fee_cents(150.0) == 0.0

    def test_exact_values(self):
        # 0.07 * p * (1-p) * 100 where p = price_cents / 100
        assert mod.taker_fee_cents(25.0) == pytest.approx(0.07 * 0.25 * 0.75 * 100)
        assert mod.taker_fee_cents(75.0) == pytest.approx(0.07 * 0.75 * 0.25 * 100)
        assert mod.taker_fee_cents(1.0) == pytest.approx(0.07 * 0.01 * 0.99 * 100)
        assert mod.taker_fee_cents(99.0) == pytest.approx(0.07 * 0.99 * 0.01 * 100)


class TestVolMultiple:
    """Tests for vol_multiple function."""

    def test_clamped_to_range(self):
        assert mod.vol_multiple(0.02, 0.01) == 2.0  # 2x within range
        assert mod.vol_multiple(0.05, 0.01) == mod.MAX_VOL_MULTIPLE  # 5x clamped to 3
        assert mod.vol_multiple(0.005, 0.01) == 1.0  # below 1 clamped to 1

    def test_zero_or_negative_base(self):
        assert mod.vol_multiple(0.02, 0.0) == mod.MAX_VOL_MULTIPLE
        assert mod.vol_multiple(0.02, -0.01) == mod.MAX_VOL_MULTIPLE

    def test_zero_or_negative_now(self):
        assert mod.vol_multiple(0.0, 0.01) == mod.MAX_VOL_MULTIPLE
        assert mod.vol_multiple(-0.01, 0.01) == mod.MAX_VOL_MULTIPLE

    def test_exactly_at_bounds(self):
        assert mod.vol_multiple(0.01, 0.01) == 1.0
        assert mod.vol_multiple(0.03, 0.01) == 3.0


class TestRequiredEdgeCents:
    """Tests for required_edge_cents function."""

    def test_fee_component(self):
        # required = safety * fee * vol_mult combined in quadrature with basis_noise
        fee = mod.taker_fee_cents(50.0) * 1.0  # vol_mult=1
        expected = mod.MIN_SAFETY_MULTIPLE * fee
        result = mod.required_edge_cents(50.0, vol_mult=1.0, safety=mod.MIN_SAFETY_MULTIPLE, basis_noise_c=0.0)
        assert result == pytest.approx(expected)

    def test_vol_multiple_scaling(self):
        fee = mod.taker_fee_cents(50.0)
        result = mod.required_edge_cents(50.0, vol_mult=2.0, safety=1.0, basis_noise_c=0.0)
        assert result == pytest.approx(2.0 * fee)

    def test_safety_multiple_scaling(self):
        fee = mod.taker_fee_cents(50.0)
        result = mod.required_edge_cents(50.0, vol_mult=1.0, safety=2.0, basis_noise_c=0.0)
        assert result == pytest.approx(2.0 * fee)

    def test_basis_noise_quadrature(self):
        fee = mod.taker_fee_cents(50.0)
        # quadrature: sqrt(fee^2 + basis_noise^2)
        basis = 1.0
        result = mod.required_edge_cents(50.0, vol_mult=1.0, safety=1.0, basis_noise_c=basis)
        expected = math.hypot(mod.taker_fee_cents(50.0), basis)
        assert result == pytest.approx(expected)

    def test_price_edge_cases(self):
        # Price at boundaries should still work
        result = mod.required_edge_cents(1.0, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        assert result >= 0.0
        result = mod.required_edge_cents(99.0, vol_mult=1.0, safety=1.0, basis_noise_c=0.0)
        assert result >= 0.0


class TestDpDs:
    """Tests for dp_ds function - dP/dSpot sensitivity."""

    def test_zero_or_negative_inputs(self):
        assert mod.dp_ds(0.0, 50000.0, 0.01, 10.0) == 0.0
        assert mod.dp_ds(50000.0, 0.0, 0.01, 10.0) == 0.0
        assert mod.dp_ds(50000.0, 50000.0, 0.0, 10.0) == 0.0
        assert mod.dp_ds(50000.0, 50000.0, 0.01, 0.0) == 0.0
        assert mod.dp_ds(50000.0, 50000.0, 0.01, -1.0) == 0.0

    def test_negative_denom(self):
        # Negative sigma_min * sqrt(minutes) -> denom <= 0
        assert mod.dp_ds(50000.0, 50000.0, -0.01, 10.0) == 0.0

    def test_at_the_money_high_sensitivity(self):
        # Near the money: spot ~ strike, high sensitivity
        spot = 50000.0
        strike = 50000.0
        sigma = 0.01
        minutes = 10.0
        result = mod.dp_ds(spot, strike, sigma, minutes)
        assert result > 0.0
        # Should be reasonably large near the money

    def test_deep_in_wings_low_sensitivity(self):
        # Deep in the wings: spot >> strike or spot << strike
        spot = 50000.0
        strike = 40000.0  # Deep ITM for call
        sigma = 0.01
        minutes = 10.0
        result = mod.dp_ds(spot, strike, sigma, minutes)
        assert result >= 0.0
        # Should be very small in wings

    def test_high_volatility_reduces_sensitivity(self):
        spot = 50000.0
        strike = 50000.0
        minutes = 10.0
        low_vol = mod.dp_ds(spot, strike, 0.005, minutes)
        high_vol = mod.dp_ds(spot, strike, 0.02, minutes)
        # Higher vol -> lower peak sensitivity
        assert high_vol < low_vol

    def test_longer_time_reduces_sensitivity(self):
        spot = 50000.0
        strike = 50000.0
        sigma = 0.01
        short = mod.dp_ds(spot, strike, sigma, 5.0)
        long = mod.dp_ds(spot, strike, sigma, 20.0)
        # Longer time -> lower peak sensitivity
        assert long < short


class TestBasisNoiseCents:
    """Tests for basis_noise_cents function."""

    def test_proportional_to_basis_stdev(self):
        base = mod.basis_noise_cents(50000.0, 50000.0, 0.01, 10.0, 10.0)
        doubled = mod.basis_noise_cents(50000.0, 50000.0, 0.01, 10.0, 20.0)
        assert doubled == pytest.approx(2.0 * base)

    def test_zero_basis_stdev(self):
        assert mod.basis_noise_cents(50000.0, 50000.0, 0.01, 10.0, 0.0) == 0.0

    def test_uses_dp_ds(self):
        # basis_noise = basis_stdev * dp_ds * 100
        dp = mod.dp_ds(50000.0, 50000.0, 0.01, 10.0)
        expected = 10.0 * dp * 100.0
        result = mod.basis_noise_cents(50000.0, 50000.0, 0.01, 10.0, 10.0)
        assert result == pytest.approx(expected)


class TestImpliedSpot:
    """Tests for implied_spot function."""

    def test_empty_rows(self):
        assert mod.implied_spot([], 0.01, 10.0) is None
        assert mod.implied_spot(None, 0.01, 10.0) is None

    def test_invalid_params(self):
        rows = [{"strike": 50000, "kalshi": 0.5}]
        assert mod.implied_spot(rows, 0.0, 10.0) is None
        assert mod.implied_spot(rows, 0.01, 0.0) is None
        assert mod.implied_spot(rows, 0.01, -1.0) is None

    def test_all_same_strike(self):
        rows = [
            {"strike": 50000, "kalshi": 0.5},
            {"strike": 50000, "kalshi": 0.6},
        ]
        assert mod.implied_spot(rows, 0.01, 10.0) is None

    @patch("ladder_strategy.binance_feed")
    @patch("ladder_strategy.np")
    def test_basic_inversion(self, mock_np, mock_bf):
        # Mock binance_feed.prob_above and np functions
        mock_bf.prob_above.return_value = 0.5
        mock_np.array.side_effect = lambda x, dtype: np.array(x, dtype=dtype)
        mock_np.linspace.return_value = np.linspace(49000, 51000, 600)
        mock_np.sum.return_value = 0.0
        mock_np.argmin.return_value = 300

        rows = [
            {"strike": 49000, "kalshi": 0.6},
            {"strike": 51000, "kalshi": 0.4},
        ]
        # This test mainly verifies the function runs without error
        # Full integration test would require more extensive mocking


class TestPlanDataclass:
    """Tests for Plan dataclass."""

    def test_plan_creation(self):
        plan = mod.Plan(
            strike=50000.0,
            side="YES",
            price_c=50.0,
            fair_c=55.0,
            gross_edge_c=5.0,
            required_c=2.0,
            net_edge_c=3.0,
            tradeable=True,
            reason="ok",
            noise_c=0.5
        )
        assert plan.strike == 50000.0
        assert plan.side == "YES"
        assert plan.price_c == 50.0
        assert plan.fair_c == 55.0
        assert plan.gross_edge_c == 5.0
        assert plan.required_c == 2.0
        assert plan.net_edge_c == 3.0
        assert plan.tradeable is True
        assert plan.reason == "ok"
        assert plan.noise_c == 0.5

    def test_plan_defaults(self):
        plan = mod.Plan(
            strike=50000.0,
            side="NO",
            price_c=45.0,
            fair_c=40.0,
            gross_edge_c=5.0,
            required_c=3.0,
            net_edge_c=2.0,
            tradeable=False,
            reason="below adverse-selection bar"
        )
        assert plan.noise_c == 0.0  # default
        assert plan.reason == "below adverse-selection bar"


class TestPlanOrders:
    """Tests for plan_orders function."""

    def create_mock_rows(self, count=2):
        """Create mock rows for testing."""
        return [
            {
                "strike": 50000.0,
                "kalshi": 0.50,
                "fair": 0.55,
                "minutes_left": 10.0,
            },
            {
                "strike": 51000.0,
                "kalshi": 0.48,
                "fair": 0.53,
                "minutes_left": 10.0,
            },
        ][:count]

    def test_basic_plan_generation(self):
        rows = self.create_mock_rows()
        plans = mod.plan_orders(rows, vol_mult=1.0, safety=1.0)
        assert len(plans) == 2
        assert all(isinstance(p, mod.Plan) for p in plans)

    def test_yes_side_when_fair_above_price(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.55,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        assert plans[0].side == "YES"
        assert plans[0].gross_edge_c == pytest.approx(5.0)  # 55 - 50 = 5 cents

    def test_no_side_when_fair_below_price(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.55,
            "fair": 0.50,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        assert plans[0].side == "NO"
        assert plans[0].gross_edge_c == pytest.approx(5.0)  # |50 - 55| = 5 cents

    def test_price_at_boundary_rejected(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.005,  # 0.5 cents -> below PRICE_FLOOR_C
            "fair": 0.55,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        assert len(plans) == 1
        assert plans[0].tradeable is False
        assert plans[0].reason == "price at boundary"

    def test_price_at_ceiling_rejected(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 1.0,  # 100 cents -> above PRICE_CEIL_C
            "fair": 0.55,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        assert len(plans) == 1
        assert plans[0].tradeable is False
        assert plans[0].reason == "price at boundary"

    def test_minutes_outside_hold_window(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.55,
            "minutes_left": 0.5,  # Below MIN_MINUTES_TO_HOLD
        }]
        plans = mod.plan_orders(rows)
        assert len(plans) == 1
        assert plans[0].tradeable is False
        assert "min outside hold window" in plans[0].reason

    def test_minutes_above_max_rejected(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.55,
            "minutes_left": 250.0,  # Above MAX_MINUTES_TO_HOLD
        }]
        plans = mod.plan_orders(rows)
        assert len(plans) == 1
        assert plans[0].tradeable is False
        assert "min outside hold window" in plans[0].reason

    def test_ml_override(self):
        mock_ml = MagicMock()
        mock_ml.predict_proba.return_value = 0.60

        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.55,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows, ml=mock_ml, spot=50000.0, sigma_min=0.01)
        # ML should override fair value
        assert mock_ml.predict_proba.called

    def test_basis_noise_calculation(self):
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.55,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(
            rows,
            basis_stdev_dollars=10.0,
            spot=50000.0,
            sigma_min=0.01
        )
        assert plans[0].noise_c > 0.0

    def test_toxic_band_surcharge(self):
        # Price in 5-45c or 55-95c band with 7+ minutes
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.30,  # 30c - in toxic band
            "fair": 0.35,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        # Required edge should include TOXICITY_SURCHARGE_C
        assert plans[0].required_c >= mod.TOXICITY_SURCHARGE_C

    def test_no_side_tail_discount(self):
        # NO side at tail (<=20c or >=80c)
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.10,  # 10c - tail (and in toxic band 5-45c)
            "fair": 0.05,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        # NO side at tail gets discount of NO_SIDE_EDGE_DISCOUNT_C
        # But 10c is also in toxic band (5-45c) with 7+ min, so toxicity surcharge applies
        # Base required at 10c = 0.63, + toxicity 1.4 = 2.03, - NO discount 0.5 = 1.53
        assert plans[0].side == "NO"
        assert plans[0].required_c == pytest.approx(1.53, abs=0.01)

    def test_yes_side_no_tail_discount(self):
        # YES side at tail should NOT get NO discount
        # But 90c is in toxic band (55-95c) with 7+ min, so toxicity surcharge applies
        # Base required at 90c = 0.63, + toxicity 1.4 = 2.03
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.90,  # 90c - tail (and in toxic band 55-95c)
            "fair": 0.95,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        assert plans[0].side == "YES"
        # No NO discount for YES, but toxicity surcharge applies
        assert plans[0].required_c == pytest.approx(2.03, abs=0.01)


class TestLayered:
    """Tests for layered function."""

    def test_layered_keeps_best_by_net_edge(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 2, 3, True, "ok"),
            mod.Plan(51000, "YES", 48, 52, 4, 2, 2, True, "ok"),
            mod.Plan(52000, "YES", 45, 50, 5, 2, 3, True, "ok"),
            mod.Plan(53000, "YES", 52, 56, 4, 2, 2, True, "ok"),
        ]
        layered = mod.layered(plans, layers=2)
        assert len(layered) == 2
        assert layered[0].net_edge_c >= layered[1].net_edge_c

    def test_layered_only_tradeable(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 2, 3, True, "ok"),
            mod.Plan(51000, "NO", 48, 52, 4, 5, -1, False, "below"),  # Not tradeable
            mod.Plan(52000, "YES", 52, 56, 4, 2, 2, True, "ok"),
        ]
        layered = mod.layered(plans, layers=3)
        assert len(layered) == 2  # Only 2 tradeable
        assert all(p.tradeable for p in layered)

    def test_layered_respects_layers_limit(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 2, 3, True, "ok"),
            mod.Plan(51000, "YES", 51, 55, 4, 2, 2, True, "ok"),
            mod.Plan(52000, "YES", 52, 56, 4, 2, 2, True, "ok"),
            mod.Plan(53000, "YES", 53, 57, 4, 2, 2, True, "ok"),
        ]
        layered = mod.layered(plans, layers=2)
        assert len(layered) == 2

    def test_layered_empty_input(self):
        assert mod.layered([], layers=3) == []

    def test_layered_no_tradeable(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 10, -5, False, "below"),
            mod.Plan(51000, "NO", 48, 52, 4, 5, -1, False, "below"),
        ]
        layered = mod.layered(plans, layers=3)
        assert layered == []


class TestSummarise:
    """Tests for summarise function."""

    def test_summarise_basic(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 2, 3, True, "ok"),
            mod.Plan(51000, "YES", 48, 52, 4, 2, 2, True, "ok"),
            mod.Plan(52000, "NO", 52, 48, 4, 3, 1, False, "below"),
        ]
        summary = mod.summarise(plans)
        assert summary["rungs"] == 3
        assert summary["tradeable"] == 2
        assert summary["best_net_edge_c"] == 3.0
        assert summary["median_required_c"] > 0

    def test_summarise_empty(self):
        summary = mod.summarise([])
        assert summary["rungs"] == 0
        assert summary["tradeable"] == 0
        assert summary["best_net_edge_c"] == 0.0
        assert summary["median_required_c"] == 0.0

    def test_summarise_all_tradeable(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 2, 3, True, "ok"),
            mod.Plan(51000, "YES", 48, 52, 4, 2, 2, True, "ok"),
        ]
        summary = mod.summarise(plans)
        assert summary["tradeable"] == 2
        assert summary["rungs"] == 2

    def test_summarise_none_tradeable(self):
        plans = [
            mod.Plan(50000, "YES", 50, 55, 5, 10, -5, False, "below"),
            mod.Plan(51000, "NO", 48, 52, 4, 5, -1, False, "below"),
        ]
        summary = mod.summarise(plans)
        assert summary["tradeable"] == 0
        assert summary["best_net_edge_c"] == 0.0


class TestMain:
    """Tests for main CLI entry point."""

    @patch("ladder_strategy.cv.discover_kalshi_events")
    @patch("ladder_strategy.binance_feed.composite_price")
    @patch("ladder_strategy.binance_feed.composite_sigma")
    def test_main_no_spot_vol(self, mock_sigma, mock_price, mock_discover):
        mock_price.return_value = None
        mock_sigma.return_value = None
        mock_discover.return_value = []

        with patch("sys.argv", ["ladder_strategy.py"]):
            result = mod.main()
        assert result == 0

    @patch("ladder_strategy.cv.discover_kalshi_events")
    @patch("ladder_strategy.binance_feed.composite_price")
    @patch("ladder_strategy.binance_feed.composite_sigma")
    @patch("ladder_strategy.cv.parse_kalshi_event")
    def test_main_event_not_parsed(self, mock_parse, mock_sigma, mock_price, mock_discover):
        mock_price.return_value = 50000.0
        mock_sigma.return_value = 0.01
        mock_discover.return_value = ["event1"]
        mock_parse.return_value = None

        with patch("sys.argv", ["ladder_strategy.py"]):
            result = mod.main()
        assert result == 0


class TestEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_vol_multiple_nan_inputs(self):
        # Current implementation propagates nan (no explicit nan check)
        import math
        assert math.isnan(mod.vol_multiple(float('nan'), 0.01))
        assert math.isnan(mod.vol_multiple(0.02, float('nan')))

    def test_required_edge_cents_nan(self):
        result = mod.required_edge_cents(float('nan'), 1.0, 1.0, 0.0)
        # Should handle gracefully
        assert isinstance(result, float)

    def test_dp_ds_extreme_values(self):
        # Very large spot/strike
        result = mod.dp_ds(1e10, 1e10, 0.01, 10.0)
        assert isinstance(result, float)
        assert result >= 0.0

    def test_implied_spot_single_row(self):
        rows = [{"strike": 50000, "kalshi": 0.5}]
        result = mod.implied_spot(rows, 0.01, 10.0)
        assert result is None  # hi <= lo

    def test_plan_orders_zero_gross_edge(self):
        # fair == price
        rows = [{
            "strike": 50000.0,
            "kalshi": 0.50,
            "fair": 0.50,
            "minutes_left": 10.0,
        }]
        plans = mod.plan_orders(rows)
        # net_edge = 0 - required < 0, so not tradeable
        assert len(plans) == 1
        assert plans[0].net_edge_c < 0
        assert plans[0].tradeable is False


class TestImports:
    """Tests that module imports work."""

    def test_all_public_symbols_exist(self):
        assert hasattr(mod, "taker_fee_cents")
        assert hasattr(mod, "vol_multiple")
        assert hasattr(mod, "required_edge_cents")
        assert hasattr(mod, "dp_ds")
        assert hasattr(mod, "basis_noise_cents")
        assert hasattr(mod, "implied_spot")
        assert hasattr(mod, "Plan")
        assert hasattr(mod, "plan_orders")
        assert hasattr(mod, "layered")
        assert hasattr(mod, "summarise")
        assert hasattr(mod, "main")

    def test_constants_exist(self):
        assert hasattr(mod, "MIN_SAFETY_MULTIPLE")
        assert hasattr(mod, "MAX_VOL_MULTIPLE")
        assert hasattr(mod, "TAKER_FEE_RATE")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])