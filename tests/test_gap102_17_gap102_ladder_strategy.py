#!/usr/bin/env python3
"""GAP102-17: Unit tests for ladder_strategy.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(taker_fee_cents, vol_multiple, required_edge_cents, dp_ds,
basis_noise_cents, implied_spot) plus supporting symbols (Plan,
plan_orders, layered, summarise) and module constants
(MIN_SAFETY_MULTIPLE, MAX_VOL_MULTIPLE, MIN_MINUTES_TO_HOLD,
MAX_MINUTES_TO_HOLD, TOXICITY_SURCHARGE_C, NO_SIDE_EDGE_DISCOUNT_C,
TAIL_THRESHOLD_C, PRICE_FLOOR_C, PRICE_CEIL_C, TAKER_FEE_RATE).

The module imports crossvenue, binance_feed, and fees at module level;
all three are mocked via sys.modules before import.
"""

import json
import math
import os
import sys
import tempfile
from dataclasses import is_dataclass
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# --- Mock modules imported at module level ---
cv_mock = MagicMock()
sys.modules["crossvenue"] = cv_mock

bf_mock = MagicMock()
sys.modules["binance_feed"] = bf_mock

fees_mock = MagicMock()
fees_mock.FEE_RATE = 0.07
sys.modules["fees"] = fees_mock

sys.path.insert(0, "/opt/HydrogenBot")

import ladder_strategy as ls  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_min_safety_multiple(self):
        assert ls.MIN_SAFETY_MULTIPLE == 1.0

    def test_max_vol_multiple(self):
        assert ls.MAX_VOL_MULTIPLE == 3.0

    def test_min_minutes_to_hold(self):
        assert ls.MIN_MINUTES_TO_HOLD == 1.0

    def test_max_minutes_to_hold(self):
        assert ls.MAX_MINUTES_TO_HOLD == 240.0

    def test_toxicity_surcharge_c(self):
        assert ls.TOXICITY_SURCHARGE_C == 1.4

    def test_no_side_edge_discount_c(self):
        assert ls.NO_SIDE_EDGE_DISCOUNT_C == 0.5

    def test_tail_threshold_c(self):
        assert ls.TAIL_THRESHOLD_C == 20.0

    def test_price_floor_c(self):
        assert ls.PRICE_FLOOR_C == 1.0

    def test_price_ceil_c(self):
        assert ls.PRICE_CEIL_C == 99.0

    def test_taker_fee_rate(self):
        assert ls.TAKER_FEE_RATE == 0.07


# =====================================================================
# taker_fee_cents (named target)
# =====================================================================

class TestTakerFeeCents:
    def test_at_50c_peaks(self):
        # 0.07 * 0.5 * 0.5 * 100 = 1.75
        assert ls.taker_fee_cents(50.0) == pytest.approx(1.75)

    def test_at_25c(self):
        # 0.07 * 0.25 * 0.75 * 100 = 1.3125
        assert ls.taker_fee_cents(25.0) == pytest.approx(1.3125)

    def test_at_75c(self):
        # symmetric with 25c
        assert ls.taker_fee_cents(75.0) == pytest.approx(1.3125)

    def test_at_1c(self):
        # 0.07 * 0.01 * 0.99 * 100 = 0.0693
        assert ls.taker_fee_cents(1.0) == pytest.approx(0.0693)

    def test_at_99c(self):
        # symmetric with 1c
        assert ls.taker_fee_cents(99.0) == pytest.approx(0.0693)

    def test_at_0(self):
        assert ls.taker_fee_cents(0.0) == 0.0

    def test_at_100(self):
        assert ls.taker_fee_cents(100.0) == 0.0

    def test_negative(self):
        assert ls.taker_fee_cents(-10.0) == 0.0

    def test_above_100(self):
        assert ls.taker_fee_cents(150.0) == 0.0


# =====================================================================
# vol_multiple (named target)
# =====================================================================

class TestVolMultiple:
    def test_below_base_clamped_to_1(self):
        assert ls.vol_multiple(0.5, 1.0) == 1.0

    def test_at_base(self):
        assert ls.vol_multiple(1.0, 1.0) == 1.0

    def test_above_base(self):
        assert ls.vol_multiple(2.0, 1.0) == 2.0

    def test_clamped_to_max(self):
        assert ls.vol_multiple(10.0, 1.0) == 3.0

    def test_zero_base_returns_max(self):
        assert ls.vol_multiple(1.0, 0.0) == 3.0

    def test_negative_base_returns_max(self):
        assert ls.vol_multiple(1.0, -1.0) == 3.0

    def test_zero_now_returns_max(self):
        assert ls.vol_multiple(0.0, 1.0) == 3.0

    def test_negative_now_returns_max(self):
        assert ls.vol_multiple(-1.0, 1.0) == 3.0

    def test_float_result(self):
        result = ls.vol_multiple(1.5, 1.0)
        assert isinstance(result, float)
        assert result == 1.5


# =====================================================================
# required_edge_cents (named target)
# =====================================================================

class TestRequiredEdgeCents:
    def test_basic_fee_only(self):
        # price 50c: fee = 1.75c, vol_mult=1, safety=1, basis_noise=0
        # hypot(1.75, 0) = 1.75
        assert ls.required_edge_cents(50.0) == pytest.approx(1.75)

    def test_with_vol_mult(self):
        # vol_mult=2 doubles the fee component
        assert ls.required_edge_cents(50.0, vol_mult=2.0) == pytest.approx(3.5)

    def test_with_safety(self):
        assert ls.required_edge_cents(50.0, safety=2.0) == pytest.approx(3.5)

    def test_with_basis_noise(self):
        # hypot(1.75, 1.0) = sqrt(1.75^2 + 1.0^2) = sqrt(3.0625 + 1) = sqrt(4.0625)
        expected = math.hypot(1.75, 1.0)
        assert ls.required_edge_cents(50.0, basis_noise_c=1.0) == pytest.approx(expected)

    def test_at_25c(self):
        fee = ls.taker_fee_cents(25.0)  # 1.3125
        assert ls.required_edge_cents(25.0) == pytest.approx(fee)

    def test_quadrature_combination(self):
        # hypot(fee, noise) where fee at 50c = 1.75, noise = 2.0
        expected = math.hypot(1.75, 2.0)
        assert ls.required_edge_cents(50.0, basis_noise_c=2.0) == pytest.approx(expected)

    def test_vol_mult_clamps_at_max(self):
        # vol_mult > MAX_VOL_MULTIPLE means fee uses MAX_VOL_MULTIPLE
        # But required_edge_cents takes vol_mult as param directly
        # so we just pass it through
        result = ls.required_edge_cents(50.0, vol_mult=10.0)
        expected = ls.taker_fee_cents(50.0) * 10.0
        assert result == pytest.approx(expected)


# =====================================================================
# dp_ds (named target)
# =====================================================================

class TestDpDs:
    def test_at_the_money(self):
        # spot=strike, sigma=0.5, minutes=60
        result = ls.dp_ds(100.0, 100.0, 0.5, 60.0)
        assert result > 0.0

    def test_deep_itm_low(self):
        # spot >> strike, dP/dSpot should be small
        result_high = ls.dp_ds(100.0, 100.0, 0.5, 60.0)
        result_low = ls.dp_ds(200.0, 100.0, 0.5, 60.0)
        assert result_low < result_high

    def test_zero_spot(self):
        assert ls.dp_ds(0.0, 100.0, 0.5, 60.0) == 0.0

    def test_zero_strike(self):
        assert ls.dp_ds(100.0, 0.0, 0.5, 60.0) == 0.0

    def test_zero_sigma(self):
        assert ls.dp_ds(100.0, 100.0, 0.0, 60.0) == 0.0

    def test_zero_minutes(self):
        assert ls.dp_ds(100.0, 100.0, 0.5, 0.0) == 0.0

    def test_negative_values(self):
        assert ls.dp_ds(-100.0, 100.0, 0.5, 60.0) == 0.0
        assert ls.dp_ds(100.0, -100.0, 0.5, 60.0) == 0.0

    def test_higher_sigma_lower_dpds(self):
        # higher sigma -> wider distribution -> lower dP/dSpot at the money
        low = ls.dp_ds(100.0, 100.0, 0.2, 60.0)
        high = ls.dp_ds(100.0, 100.0, 1.0, 60.0)
        assert high < low

    def test_longer_time_lower_dpds(self):
        # more time -> lower dP/dSpot at the money
        short = ls.dp_ds(100.0, 100.0, 0.5, 10.0)
        long = ls.dp_ds(100.0, 100.0, 0.5, 1000.0)
        assert long < short


# =====================================================================
# basis_noise_cents (named target)
# =====================================================================

class TestBasisNoiseCents:
    def test_basic(self):
        result = ls.basis_noise_cents(100.0, 100.0, 0.5, 60.0, 10.0)
        # 10.0 * dp_ds(100,100,0.5,60) * 100
        expected = 10.0 * ls.dp_ds(100.0, 100.0, 0.5, 60.0) * 100.0
        assert result == pytest.approx(expected)

    def test_zero_stdev(self):
        assert ls.basis_noise_cents(100.0, 100.0, 0.5, 60.0, 0.0) == 0.0

    def test_invalid_inputs(self):
        assert ls.basis_noise_cents(0.0, 100.0, 0.5, 60.0, 10.0) == 0.0
        assert ls.basis_noise_cents(100.0, 0.0, 0.5, 60.0, 10.0) == 0.0
        assert ls.basis_noise_cents(100.0, 100.0, 0.0, 60.0, 10.0) == 0.0
        assert ls.basis_noise_cents(100.0, 100.0, 0.5, 0.0, 10.0) == 0.0


# =====================================================================
# implied_spot (named target)
# =====================================================================

class TestImpliedSpot:
    def test_basic(self):
        rows = [
            {"strike": 90.0, "kalshi": 0.8},
            {"strike": 100.0, "kalshi": 0.5},
            {"strike": 110.0, "kalshi": 0.2},
        ]
        # binance_feed.prob_above is mocked; make it return values near kalshi
        # for spot near 100 so the min error is at spot=100
        def fake_prob_above(s, k, sigma, minutes):
            # prob decreases as strike increases; model around spot=100
            return 1.0 / (1.0 + math.exp((k - s) / 10.0))
        with patch.object(ls, "binance_feed") as mock_bf:
            mock_bf.prob_above.side_effect = fake_prob_above
            result = ls.implied_spot(rows, 0.5, 60.0)
        assert result is not None
        assert 90.0 <= result <= 110.0

    def test_empty_rows(self):
        assert ls.implied_spot([], 0.5, 60.0) is None

    def test_zero_sigma(self):
        rows = [{"strike": 100.0, "kalshi": 0.5}]
        assert ls.implied_spot(rows, 0.0, 60.0) is None

    def test_zero_minutes(self):
        rows = [{"strike": 100.0, "kalshi": 0.5}]
        assert ls.implied_spot(rows, 0.5, 0.0) is None

    def test_all_same_strike(self):
        rows = [
            {"strike": 100.0, "kalshi": 0.5},
            {"strike": 100.0, "kalshi": 0.6},
        ]
        assert ls.implied_spot(rows, 0.5, 60.0) is None

    def test_returns_float(self):
        rows = [
            {"strike": 90.0, "kalshi": 0.9},
            {"strike": 100.0, "kalshi": 0.5},
            {"strike": 110.0, "kalshi": 0.1},
        ]
        def fake_prob_above(s, k, sigma, minutes):
            return 1.0 / (1.0 + math.exp((k - s) / 10.0))
        with patch.object(ls, "binance_feed") as mock_bf:
            mock_bf.prob_above.side_effect = fake_prob_above
            result = ls.implied_spot(rows, 0.5, 60.0)
        assert isinstance(result, float)


# =====================================================================
# Plan dataclass (supporting)
# =====================================================================

class TestPlan:
    def test_is_dataclass(self):
        assert is_dataclass(ls.Plan)

    def test_construction(self):
        p = ls.Plan(
            strike=100.0, side="YES", price_c=50.0, fair_c=55.0,
            gross_edge_c=5.0, required_c=2.0, net_edge_c=3.0,
            tradeable=True, reason="ok", noise_c=0.5,
        )
        assert p.strike == 100.0
        assert p.side == "YES"
        assert p.price_c == 50.0
        assert p.fair_c == 55.0
        assert p.gross_edge_c == 5.0
        assert p.required_c == 2.0
        assert p.net_edge_c == 3.0
        assert p.tradeable is True
        assert p.reason == "ok"
        assert p.noise_c == 0.5

    def test_defaults(self):
        p = ls.Plan(100.0, "NO", 40.0, 35.0, 5.0, 2.0, 3.0, True)
        assert p.reason == ""
        assert p.noise_c == 0.0


# =====================================================================
# plan_orders (supporting)
# =====================================================================

class TestPlanOrders:
    def test_basic_yes_edge(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        assert len(plans) == 1
        p = plans[0]
        assert p.side == "YES"
        assert p.price_c == 50.0
        assert p.fair_c == 60.0
        assert p.gross_edge_c == 10.0
        assert p.tradeable is True

    def test_basic_no_edge(self):
        rows = [
            {"strike": 100.0, "fair": 0.4, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        assert len(plans) == 1
        p = plans[0]
        assert p.side == "NO"
        assert p.price_c == 50.0
        assert p.fair_c == 40.0
        assert p.gross_edge_c == 10.0  # abs(signed)
        assert p.tradeable is True

    def test_price_at_boundary(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.0, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        p = plans[0]
        assert p.tradeable is False
        assert p.reason == "price at boundary"

    def test_price_at_ceil(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 1.0, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        p = plans[0]
        assert p.tradeable is False
        assert p.reason == "price at boundary"

    def test_outside_hold_window_too_short(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.5, "minutes_left": 0.5},
        ]
        plans = ls.plan_orders(rows)
        p = plans[0]
        assert p.tradeable is False
        assert "min outside hold window" in p.reason

    def test_outside_hold_window_too_long(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.5, "minutes_left": 300.0},
        ]
        plans = ls.plan_orders(rows)
        p = plans[0]
        assert p.tradeable is False
        assert "min outside hold window" in p.reason

    def test_below_adverse_selection_bar(self):
        rows = [
            {"strike": 100.0, "fair": 0.51, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        p = plans[0]
        # gross edge = 1c, required edge at 50c = 1.75c -> net < 0
        assert p.tradeable is False
        assert "below adverse-selection bar" in p.reason

    def test_with_basis_noise(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(
            rows, basis_stdev_dollars=10.0, spot=100.0, sigma_min=0.5,
        )
        p = plans[0]
        assert p.noise_c > 0.0

    def test_vol_mult(self):
        rows = [
            {"strike": 100.0, "fair": 0.6, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans_default = ls.plan_orders(rows)
        plans_high_vol = ls.plan_orders(rows, vol_mult=3.0)
        # higher vol -> higher required -> lower net edge
        assert plans_high_vol[0].net_edge_c <= plans_default[0].net_edge_c

    def test_multiple_rows(self):
        rows = [
            {"strike": 90.0, "fair": 0.7, "kalshi": 0.5, "minutes_left": 60.0},
            {"strike": 100.0, "fair": 0.55, "kalshi": 0.5, "minutes_left": 60.0},
            {"strike": 110.0, "fair": 0.3, "kalshi": 0.5, "minutes_left": 60.0},
        ]
        plans = ls.plan_orders(rows)
        assert len(plans) == 3
        assert plans[0].side == "YES"
        assert plans[1].side == "YES"
        assert plans[2].side == "NO"


# =====================================================================
# layered (supporting)
# =====================================================================

class TestLayered:
    def test_basic(self):
        plans = [
            ls.Plan(90.0, "YES", 50.0, 60.0, 10.0, 2.0, 8.0, True),
            ls.Plan(100.0, "YES", 50.0, 55.0, 5.0, 2.0, 3.0, True),
            ls.Plan(110.0, "YES", 50.0, 52.0, 2.0, 2.0, 0.0, True),
            ls.Plan(120.0, "YES", 50.0, 48.0, 2.0, 2.0, 0.0, False),
        ]
        result = ls.layered(plans, layers=2)
        assert len(result) == 2
        assert result[0].net_edge_c == 8.0
        assert result[1].net_edge_c == 3.0

    def test_default_layers(self):
        plans = [
            ls.Plan(90.0, "YES", 50.0, 60.0, 10.0, 2.0, 8.0, True),
            ls.Plan(100.0, "YES", 50.0, 55.0, 5.0, 2.0, 3.0, True),
            ls.Plan(110.0, "YES", 50.0, 52.0, 2.0, 2.0, 1.0, True),
            ls.Plan(120.0, "YES", 50.0, 48.0, 2.0, 2.0, 0.5, True),
        ]
        result = ls.layered(plans)  # default layers=3
        assert len(result) == 3

    def test_empty(self):
        assert ls.layered([]) == []


# =====================================================================
# summarise (supporting)
# =====================================================================

class TestSummarise:
    def test_basic(self):
        plans = [
            ls.Plan(90.0, "YES", 50.0, 60.0, 10.0, 2.0, 8.0, True),
            ls.Plan(100.0, "YES", 50.0, 55.0, 5.0, 2.0, 3.0, True),
            ls.Plan(110.0, "YES", 50.0, 52.0, 2.0, 2.0, 0.0, False),
        ]
        result = ls.summarise(plans)
        assert result["rungs"] == 3
        assert result["tradeable"] == 2
        assert result["best_net_edge_c"] == 8.0
        assert result["median_required_c"] == 2.0

    def test_empty(self):
        result = ls.summarise([])
        assert result["rungs"] == 0
        assert result["tradeable"] == 0
        assert result["best_net_edge_c"] == 0.0
        assert result["median_required_c"] == 0.0

    def test_all_tradeable(self):
        plans = [
            ls.Plan(90.0, "YES", 50.0, 60.0, 10.0, 2.0, 8.0, True, noise_c=1.0),
            ls.Plan(100.0, "YES", 50.0, 55.0, 5.0, 4.0, 1.0, True, noise_c=2.0),
        ]
        result = ls.summarise(plans)
        assert result["median_required_c"] == 3.0  # median of [2.0, 4.0]
