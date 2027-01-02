#!/usr/bin/env python3
"""GAP113-10 deep edge audit of poly_us_incentives.py.

DRY-only, pure/mocked fixtures: no live network, keys, services or production
edits. ASCII only.

IMPORTANT SCOPE NOTE: the audited working tree contains the uncommitted
GAP112-INCENT CFTC PMX-2026-70 block (128 insertions, psi, awaiting
Orchestrator review). This file pins the current working-tree behavior of that
block. If the block is reverted, these CFTC tests must be re-scoped/re-run.

Existing coverage (NOT duplicated):
  * tests/test_poly_us_incentives.py (12): core lip_score/lip_reward math,
    gates, empty lists, settings defaults/config reads, fetched pool.
  * tests/test_gap108_12_..._third_pass.py (GAP108-12): lip_score non-finite
    (NaN/inf propagation, inf size, huge ticks, df=1 huge ticks, huge/tiny
    size, df just above 1), lip_reward no score validation (negative our
    score -> negative payout, our > total over-allocation, zero our score),
    NaN pool/our score, negative pool, unvalidated lip_settings config and
    non-empty fetched pools.
  * tests/test_gap112_incent_pmx_incentive_terms.py: the CFTC block basics -
    target accumulate/exact/overshoot/zero/negative/huge target, numeric-string
    and non-numeric coercion, zero-size orders, ordering, VWAP/single/zero
    total/negative sizes/huge/nan price, max spread None/within/exceeds/
    zero/negative/empty sides/nan price, reward cap None/100/50/25/0/negative/
    over-100/tiny/zero/huge notional/error message, min volume zero/negative
    market total/meet/below/exact boundary/huge, QF zero total/all/zero/half/
    negative total/>total/nan, program expiry default/future/past/equal today/
    invalid string, tpr zero/negative max/total/our/negative total/our/QF/cap/
    cap above/QF+cap/None cap/huge/NaN QF.

New gaps filled here:
  1. qualifying_size_from_book: NaN target never satisfies >= so the WHOLE
     book is included; NaN size makes total NaN so the whole book is included;
     inf size stops at the first order with an inf total; inf target includes
     a finite book; a zero-size first order is still returned for target 0
     (off-by-one: target 0 is not empty); numeric strings are coerced; a None
     book raises TypeError.
  2. size_adjusted_price: all-negative sizes give total <= 0 -> None; a NaN
     size propagates NaN; an inf size yields NaN (inf/inf), not inf; a
     one-shot generator is silently double-consumed (first pass consumes it,
     second pass sees nothing) and returns 0.0 instead of the 107.5 VWAP -
     pinned as a real gap, not fixed (DRY).
  3. max_spread_ok: max_spread_cents None returns True even when BOTH sides
     are empty (the None guard precedes the empty-side False); NaN threshold
     is False; inf threshold is True; -0.0 behaves as 0.0 (zero-width True,
     nonzero False).
  4. reward_cap_usd: bool True is accepted as 1 (not 100) and yields 1% of
     notional; a numeric-string pct raises TypeError (not ValueError);
     (None, None) returns None before touching the volume; a negative
     notional returns a negative cap (no validation); NaN/inf notional pass
     through.
  5. minimum_volume_met: NaN market total or NaN executed is False; inf
     market total needs inf executed (finite False, inf True); float boundary:
     total=3.0, executed=total/10000.0 is the mathematical 0.01% but the
     implementation's 0.0001*total is a different float, so it returns False
     while 0.0001*total returns True (multiply-vs-divide mismatch, pinned).
  6. qualification_factor: negative qualifying returns a negative factor (no
     clamp); total inf -> 0.0; total NaN -> NaN; string input raises
     TypeError.
  7. program_expired: None or a datetime object raises TypeError; an empty
     string raises ValueError (invalid format).
  8. time_period_reward: our_score > total_score over-allocates beyond
     max_total (1500 > 1000, no share<=1 clamp); QF > 1 is not clamped
     (1.5 -> 150); cap 0/negative -> 0.0; a NaN cap is ignored (min returns
     the reward); negative QF clamps to 0.0 (contrast lip_reward's negative
     payout); NaN our score -> 0.0 via max(0.0, nan); infinite max_total ->
     inf.
  9. lip_settings: the pool fetch is re-run on every call (no caching), so a
     second call sees an updated mapping.

Characterization tests pin current unguarded float/type behavior; they are
findings, not fixes.
"""

from __future__ import annotations

import math
from datetime import datetime

import pytest

import poly_us_incentives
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

NAN = float("nan")
INF = float("inf")


# ---------------------------------------------------------------------------
# 1. qualifying_size_from_book: non-finite targets/sizes and coercion
# ---------------------------------------------------------------------------


class TestQualifyingSizeNonFinite:
    def test_nan_target_never_met_includes_whole_book(self):
        # NaN >= anything is False, so the loop never breaks.
        orders, total = qualifying_size_from_book(
            [(100.0, 10.0), (101.0, 20.0)], NAN
        )
        assert orders == [(100.0, 10.0), (101.0, 20.0)]
        assert total == 30.0

    def test_nan_size_makes_total_nan_includes_whole_book(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 10.0), (101.0, NAN)], 100.0
        )
        assert len(orders) == 2
        assert math.isnan(total)

    def test_inf_size_stops_at_first_with_inf_total(self):
        orders, total = qualifying_size_from_book(
            [(100.0, INF), (101.0, 1.0)], 5.0
        )
        assert orders == [(100.0, INF)]
        assert total == INF

    def test_inf_target_includes_finite_book(self):
        orders, total = qualifying_size_from_book(
            [(100.0, 10.0), (101.0, 20.0)], INF
        )
        assert orders == [(100.0, 10.0), (101.0, 20.0)]
        assert total == 30.0

    def test_zero_size_first_with_zero_target_is_returned(self):
        # Off-by-one: target 0 is not empty; the zero-size first order is
        # returned and total stays 0.0.
        orders, total = qualifying_size_from_book(
            [(100.0, 0.0), (101.0, 10.0)], 0.0
        )
        assert orders == [(100.0, 0.0)]
        assert total == 0.0

    def test_numeric_string_price_and_size_coerced(self):
        orders, total = qualifying_size_from_book([("100", "50")], 10.0)
        assert orders == [(100.0, 50.0)]
        assert total == 50.0

    def test_none_book_raises_type_error(self):
        with pytest.raises(TypeError):
            qualifying_size_from_book(None, 5.0)


# ---------------------------------------------------------------------------
# 2. size_adjusted_price: negative total, NaN/inf sizes, iterable input
# ---------------------------------------------------------------------------


class TestSizeAdjustedPriceNonFinite:
    def test_all_negative_sizes_returns_none(self):
        assert size_adjusted_price([(100.0, -5.0), (101.0, -3.0)]) is None

    def test_nan_size_propagates_nan(self):
        assert math.isnan(size_adjusted_price([(100.0, NAN)]))

    def test_inf_size_yields_nan_not_inf(self):
        # total inf, weighted sum inf -> inf/inf is NaN, not inf.
        assert math.isnan(size_adjusted_price([(100.0, INF), (101.0, 1.0)]))

    def test_generator_is_silently_double_consumed_returns_zero(self):
        # The function iterates the input twice (total_size, then the weighted
        # sum). A one-shot iterator is consumed by the first pass, so the
        # second pass yields nothing and the function returns 0.0 instead of
        # the 107.5 VWAP. This is a real gap in the audited function, pinned
        # as a finding, not fixed (DRY audit).
        gen = iter([(100.0, 10.0), (110.0, 30.0)])
        assert size_adjusted_price(gen) == 0.0
        assert list(gen) == []


# ---------------------------------------------------------------------------
# 3. max_spread_ok: None guard bypasses empty sides, non-finite thresholds
# ---------------------------------------------------------------------------


class TestMaxSpreadNonFinite:
    def test_none_threshold_true_even_with_empty_sides(self):
        # None guard precedes the empty-side False.
        assert max_spread_ok([], [], None) is True

    def test_nan_threshold_is_false(self):
        assert max_spread_ok([(100.0, 10.0)], [(102.0, 10.0)], NAN) is False

    def test_infinite_threshold_is_true(self):
        assert max_spread_ok([(100.0, 10.0)], [(102.0, 10.0)], INF) is True

    def test_negative_zero_threshold_equals_zero(self):
        assert max_spread_ok([(100.0, 10.0)], [(100.0, 10.0)], -0.0) is True
        assert max_spread_ok([(100.0, 10.0)], [(101.0, 10.0)], -0.0) is False


# ---------------------------------------------------------------------------
# 4. reward_cap_usd: bool coercion, string pct crash, negative/NaN notional
# ---------------------------------------------------------------------------


class TestRewardCapEdges:
    def test_bool_true_accepted_as_one_percent_not_hundred(self):
        # True is an int equal to 1, so the cap is 1% of notional.
        assert reward_cap_usd(True, 1000.0) == pytest.approx(10.0)

    def test_numeric_string_pct_raises_type_error(self):
        with pytest.raises(TypeError):
            reward_cap_usd("50", 1000.0)

    def test_none_pct_with_none_volume_returns_none(self):
        assert reward_cap_usd(None, None) is None

    def test_negative_notional_returns_negative_cap(self):
        # No validation on the volume: the cap can be negative.
        assert reward_cap_usd(50.0, -1000.0) == -500.0

    def test_nan_and_inf_notional_pass_through(self):
        assert math.isnan(reward_cap_usd(50.0, NAN))
        assert reward_cap_usd(50.0, INF) == INF


# ---------------------------------------------------------------------------
# 5. minimum_volume_met: NaN inputs, inf total, multiply/divide float boundary
# ---------------------------------------------------------------------------


class TestMinimumVolumeMetEdges:
    def test_nan_market_total_is_false(self):
        assert minimum_volume_met(100.0, NAN) is False

    def test_nan_executed_is_false(self):
        assert minimum_volume_met(NAN, 1000.0) is False

    def test_inf_market_total_needs_inf_executed(self):
        assert minimum_volume_met(1e308, INF) is False
        assert minimum_volume_met(INF, INF) is True

    def test_division_boundary_fails_while_multiplication_passes(self):
        # total/10000.0 and 0.0001*total are different floats for 3.0, so a
        # caller using division is wrongly below the inclusive threshold.
        total = 3.0
        assert minimum_volume_met(total / 10000.0, total) is False
        assert minimum_volume_met(0.0001 * total, total) is True


# ---------------------------------------------------------------------------
# 6. qualification_factor: negative qualifying, inf/NaN total, string crash
# ---------------------------------------------------------------------------


class TestQualificationFactorEdges:
    def test_negative_qualifying_returns_negative_factor(self):
        # No clamp on the numerator.
        assert qualification_factor(-5.0, 100.0) == pytest.approx(-0.05)

    def test_inf_total_returns_zero(self):
        assert qualification_factor(100.0, INF) == 0.0

    def test_nan_total_returns_nan(self):
        assert math.isnan(qualification_factor(100.0, NAN))

    def test_string_input_raises_type_error(self):
        with pytest.raises(TypeError):
            qualification_factor("10", 100)


# ---------------------------------------------------------------------------
# 7. program_expired: malformed argument types
# ---------------------------------------------------------------------------


class TestProgramExpiredMalformed:
    def test_none_raises_type_error(self):
        with pytest.raises(TypeError):
            program_expired(None)

    def test_empty_string_raises_value_error(self):
        with pytest.raises(ValueError):
            program_expired("")

    def test_datetime_object_raises_type_error(self):
        with pytest.raises(TypeError):
            program_expired(datetime(2030, 1, 1))


# ---------------------------------------------------------------------------
# 8. time_period_reward: over-allocation, QF > 1, cap/QF non-finite, NaN
# ---------------------------------------------------------------------------


class TestTimePeriodRewardEdges:
    def test_our_score_exceeding_total_overallocates_beyond_max(self):
        # share 1.5 is never clamped: reward exceeds max_total_reward_usd.
        assert time_period_reward(1000.0, 150.0, 100.0, 1.0) == pytest.approx(1500.0)
        assert time_period_reward(1000.0, 150.0, 100.0, 1.0) > 1000.0

    def test_qualification_factor_above_one_not_clamped(self):
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.5) == pytest.approx(150.0)

    def test_zero_and_negative_cap_return_zero(self):
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, 0.0) == 0.0
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, -5.0) == 0.0

    def test_nan_cap_is_ignored(self):
        # min(reward, nan) returns the reward because nan < reward is False.
        assert time_period_reward(1000.0, 100.0, 1000.0, 1.0, NAN) == pytest.approx(100.0)

    def test_negative_qualification_factor_clamps_to_zero(self):
        # Contrast lip_reward, which returns a negative payout for negative
        # our_score: tpr clamps the final result at 0.0.
        assert time_period_reward(1000.0, 100.0, 1000.0, -0.5) == 0.0

    def test_nan_our_score_returns_zero(self):
        # nan <= 0 is False so it proceeds; max(0.0, nan) is 0.0.
        assert time_period_reward(1000.0, NAN, 1000.0, 1.0) == 0.0

    def test_infinite_max_total_propagates_inf(self):
        assert time_period_reward(INF, 100.0, 1000.0, 1.0) == INF


# ---------------------------------------------------------------------------
# 9. lip_settings: the pool fetch is re-run on every call (no caching)
# ---------------------------------------------------------------------------


class TestLipSettingsFetchRefresh:
    def test_pool_fetch_rerun_each_call(self, monkeypatch):
        calls = []
        mapping = {"m": 1.0}

        def fetch():
            calls.append(1)
            return mapping

        monkeypatch.setattr(
            poly_us_incentives, "_fetch_active_liquidity_pools", fetch
        )
        first = poly_us_incentives.lip_settings()
        mapping = {"m": 2.0}
        second = poly_us_incentives.lip_settings()
        assert len(calls) == 2
        assert first["real_pools"] == {"m": 1.0}
        assert second["real_pools"] == {"m": 2.0}