#!/usr/bin/env python3
"""Tests for CFTC PMX-2026-70 Market Liquidity Incentive Program terms.

Covers each term in poly_us_incentives.py:
  (1) Target Size - accumulate down book until total >= target, stop
  (2) Max Spread - optional half-width between size-adjusted price and midpoint
  (3) Reward Cap - cap% x ExecutedNotionalVolume, pct in (0,100]
  (4) Time Period Reward - proportional allocation subject to QF and cap
  (5) Minimum Volume - ExecutedNotionalVolume >= 0.01% of market total
  (6) Qualification Factor - qualifying/total snapshots (else 1.0)
  (7) Discount Factor - via lip_score existing tests
  (8) Program expiration - 2027-11-18

DRY-only, pure/fixtured fixtures, ASCII only.
"""

import math
import pytest

from poly_us_incentives import (
    qualification_factor,
    max_spread_ok,
    minimum_volume_met,
    program_expired,
    qualifying_size_from_book,
    reward_cap_usd,
    size_adjusted_price,
    time_period_reward,
)


# ---------------------------------------------------------------------------
# (1) Target Size - qualifying_size_from_book
# ---------------------------------------------------------------------------


class TestQualifyingSizeFromBook:
    """Target Size: accumulate down book from best price until total >= target."""

    def test_empty_book(self):
        assert qualifying_size_from_book([], 100.0) == ([], 0.0)

    def test_single_order_meets_target(self):
        orders, total = qualifying_size_from_book([(100.0, 50.0)], 10.0)
        assert orders == [(100.0, 50.0)]
        assert total == 50.0

    def test_exact_target_met(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 30.0), (101.0, 40.0), (102.0, 30.0)], 100.0
        )
        assert orders == [(100.0, 30.0), (101.0, 40.0), (102.0, 30.0)]
        assert total == 100.0

    def test_overshoot_stop_at_target(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 30.0), (101.0, 40.0), (102.0, 50.0)], 100.0
        )
        assert orders == [(100.0, 30.0), (101.0, 40.0), (102.0, 50.0)]
        assert total == 120.0  # overshoot included (last order fully counted)

    def test_target_zero_includes_first_order(self):
        orders, total = qualifying_size_from_book([(100.0, 50.0)], 0.0)
        assert orders == [(100.0, 50.0)]
        assert total == 50.0

    def test_negative_target_includes_first_order(self):
        orders, total = qualifying_size_from_book([(100.0, 50.0)], -10.0)
        assert orders == [(100.0, 50.0)]
        assert total == 50.0

    def test_huge_target_includes_all(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 10.0), (101.0, 20.0)], 1e12
        )
        assert orders == [(100.0, 10.0), (101.0, 20.0)]
        assert total == 30.0

    def test_non_numeric_price_raises(self):
        with pytest.raises((TypeError, ValueError)):
            qualifying_size_from_book([("bad", 10.0)], 5.0)

    def test_non_numeric_size_raises(self):
        with pytest.raises((TypeError, ValueError)):
            qualifying_size_from_book([(100.0, "bad")], 5.0)

    def test_zero_size_orders(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 0.0), (101.0, 50.0)], 10.0
        )
        assert total == 50.0

    def test_ordering_preserved(self):
        orders, _ = qualifying_size_from_book(
            [(90.0, 10.0), (95.0, 10.0), (100.0, 10.0)], 25.0
        )
        assert [p for p, _ in orders] == [90.0, 95.0, 100.0]


# ---------------------------------------------------------------------------
# size_adjusted_price (helper for Max Spread)
# ---------------------------------------------------------------------------


class TestSizeAdjustedPrice:
    def test_empty_qualifying_returns_none(self):
        assert size_adjusted_price([]) is None

    def test_single_order(self):
        assert size_adjusted_price([(100.0, 50.0)]) == 100.0

    def test_volume_weighted_average(self):
        # (100*10 + 110*30) / 40 = 107.5
        assert size_adjusted_price([(100.0, 10.0), (110.0, 30.0)]) == 107.5

    def test_zero_total_size(self):
        assert size_adjusted_price([(100.0, 0.0), (101.0, 0.0)]) is None

    def test_negative_sizes(self):
        # (100*-10 + 110*30) / (-10+30) = 2300/20 = 115.0
        assert size_adjusted_price([(100.0, -10.0), (110.0, 30.0)]) == 115.0

    def test_huge_values(self):
        assert size_adjusted_price([(1e12, 1.0), (1e12, 1.0)]) == 1e12

    def test_nan_price(self):
        result = size_adjusted_price([(float("nan"), 10.0)])
        assert math.isnan(result)


# ---------------------------------------------------------------------------
# (2) Max Spread
# ---------------------------------------------------------------------------


class TestMaxSpreadOk:
    def test_no_spread_constraint_returns_true(self):
        assert max_spread_ok([(100.0, 10.0)], [(101.0, 10.0)], None) is True

    def test_spread_within_threshold(self):
        # yes=100, no=102, midpoint=101, half_width=1.0, max=1.0 -> True
        assert max_spread_ok([(100.0, 10.0)], [(102.0, 10.0)], 1.0) is True

    def test_spread_exceeds_threshold(self):
        # yes=100, no=103, midpoint=101.5, half_width=1.5, max=1.0 -> False
        assert max_spread_ok([(100.0, 10.0)], [(103.0, 10.0)], 1.0) is False

    def test_zero_spread(self):
        assert max_spread_ok([(100.0, 10.0)], [(100.0, 10.0)], 0.0) is True

    def test_negative_max_spread_always_fails(self):
        # half_width=0.0 <= -0.01 is False, so even zero width fails
        assert max_spread_ok([(100.0, 10.0)], [(100.0, 10.0)], -0.01) is False
        assert max_spread_ok([(100.0, 10.0)], [(101.0, 10.0)], -0.01) is False

    def test_empty_yes_qualifying_returns_false(self):
        assert max_spread_ok([], [(100.0, 10.0)], 1.0) is False

    def test_empty_no_qualifying_returns_false(self):
        assert max_spread_ok([(100.0, 10.0)], [], 1.0) is False

    def test_both_empty_returns_false(self):
        assert max_spread_ok([], [], 1.0) is False

    def test_nan_price(self):
        assert max_spread_ok([(float("nan"), 10.0)], [(100.0, 10.0)], 1.0) is False


# ---------------------------------------------------------------------------
# (3) Reward Cap
# ---------------------------------------------------------------------------


class TestRewardCapUsd:
    def test_none_pct_returns_none(self):
        assert reward_cap_usd(None, 1000.0) is None

    def test_pct_100_returns_full_notional(self):
        assert reward_cap_usd(100.0, 1000.0) == 1000.0

    def test_pct_50_returns_half_notional(self):
        assert reward_cap_usd(50.0, 1000.0) == 500.0

    def test_pct_25_returns_quarter_notional(self):
        assert reward_cap_usd(25.0, 1000.0) == 250.0

    def test_pct_zero_raises(self):
        with pytest.raises(ValueError):
            reward_cap_usd(0.0, 1000.0)

    def test_pct_negative_raises(self):
        with pytest.raises(ValueError):
            reward_cap_usd(-1.0, 1000.0)

    def test_pct_over_100_raises(self):
        with pytest.raises(ValueError):
            reward_cap_usd(101.0, 1000.0)

    def test_pct_tiny(self):
        assert reward_cap_usd(0.001, 1000000.0) == 10.0

    def test_zero_notional(self):
        assert reward_cap_usd(50.0, 0.0) == 0.0

    def test_huge_notional(self):
        assert reward_cap_usd(50.0, 1e12) == 5e11

    def test_error_message(self):
        with pytest.raises(ValueError, match="must be in \\(0, 100\\]"):
            reward_cap_usd(150.0, 1000.0)


# ---------------------------------------------------------------------------
# (5) Minimum Volume Requirement
# ---------------------------------------------------------------------------


class TestMinimumVolumeMet:
    def test_zero_market_total_returns_true(self):
        assert minimum_volume_met(100.0, 0.0) is True
        assert minimum_volume_met(0.0, 0.0) is True

    def test_negative_market_total_returns_true(self):
        assert minimum_volume_met(100.0, -1000.0) is True

    def test_meets_threshold(self):
        # 0.01% of 1000000 = 100.0; executed=150 >= 100 -> True
        assert minimum_volume_met(150.0, 1000000.0) is True

    def test_below_threshold(self):
        # 0.01% of 1000000 = 100.0; executed=50 < 100 -> False
        assert minimum_volume_met(50.0, 1000000.0) is False

    def test_exact_boundary(self):
        # 0.01% of 1000000 = 100.0; executed=100 == 100 -> True
        assert minimum_volume_met(100.0, 1000000.0) is True

    def test_huge_market_total(self):
        assert minimum_volume_met(1.0, 1e15) is False  # 0.01% of 1e15 = 1e11


# ---------------------------------------------------------------------------
# (6) Qualification Factor
# ---------------------------------------------------------------------------


class TestQualificationFactor:
    def test_zero_total_returns_one(self):
        assert qualification_factor(0, 0) == 1.0
        assert qualification_factor(5, 0) == 1.0

    def test_all_qualifying_returns_one(self):
        assert qualification_factor(100, 100) == 1.0

    def test_none_qualifying_returns_zero(self):
        assert qualification_factor(0, 100) == 0.0

    def test_half_qualifying(self):
        assert qualification_factor(50, 100) == 0.5

    def test_negative_total(self):
        # total_snapshots <= 0 returns 1.0
        assert qualification_factor(10, -5) == 1.0

    def test_qualifying_greater_than_total(self):
        assert qualification_factor(150, 100) == 1.5

    def test_non_finite(self):
        assert math.isnan(qualification_factor(float("nan"), 100))


# ---------------------------------------------------------------------------
# (8) Program Expiration
# ---------------------------------------------------------------------------


class TestProgramExpired:
    def test_default_expiry_2027_11_18(self):
        # As of the current date (2027-01-02), program is NOT expired
        assert program_expired("2027-11-18") is False

    def test_future_expiry_not_expired(self):
        assert program_expired("2030-01-01") is False

    def test_past_expiry_expired(self):
        assert program_expired("2020-01-01") is True

    def test_exact_expiry_date_not_expired(self):
        # date.today() > expiry is False when equal
        from datetime import date
        assert program_expired(date.today().isoformat()) is False

    def test_invalid_date_raises(self):
        with pytest.raises(ValueError):
            program_expired("not-a-date")


# ---------------------------------------------------------------------------
# (4) Time Period Reward
# ---------------------------------------------------------------------------


class TestTimePeriodReward:
    def test_zero_max_reward(self):
        assert time_period_reward(0.0, 100.0, 1000.0, 1.0) == 0.0

    def test_negative_max_reward(self):
        assert time_period_reward(-10.0, 100.0, 1000.0, 1.0) == 0.0

    def test_zero_total_score(self):
        assert time_period_reward(1000.0, 100.0, 0.0, 1.0) == 0.0

    def test_zero_our_score(self):
        assert time_period_reward(1000.0, 0.0, 1000.0, 1.0) == 0.0

    def test_negative_total_score(self):
        assert time_period_reward(1000.0, 100.0, -100.0, 1.0) == 0.0

    def test_negative_our_score(self):
        assert time_period_reward(1000.0, -50.0, 1000.0, 1.0) == 0.0

    def test_normal_proportional_allocation(self):
        # 1000 * (100/1000) * 1.0 = 100.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0) == 100.0

    def test_qualification_factor_reduces_reward(self):
        # 1000 * (100/1000) * 0.5 = 50.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 0.5) == 50.0

    def test_reward_cap_applies(self):
        # 1000 * (100/1000) * 1.0 = 100.0, capped at 50.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, 50.0) == 50.0

    def test_reward_cap_above_calculated(self):
        # 1000 * (100/1000) * 1.0 = 100.0, cap 200 -> 100.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, 200.0) == 100.0

    def test_qf_and_cap_both_apply(self):
        # 1000 * (100/1000) * 0.5 = 50.0, cap 30.0 -> 30.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 0.5, 30.0) == 30.0

    def test_none_cap_no_limit(self):
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, None) == 100.0

    def test_huge_values(self):
        result = time_period_reward(1e12, 1e6, 1e6, 1.0)
        assert result == 1e12

    def test_non_finite_qf(self):
        result = time_period_reward(1000.0, 100.0, 1000.0, float("nan"))
        # max(0.0, nan) returns 0.0 in Python (NaN comparisons always False)
        assert result == 0.0
