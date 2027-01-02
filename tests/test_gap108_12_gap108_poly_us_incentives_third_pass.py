#!/usr/bin/env python3
"""Third-pass edge audit for poly_us_incentives.py (GAP108-12).

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated): tests/test_poly_us_incentives.py (12)
covers the core score math, df=1, invalid score inputs (df<=0, df>1,
negative ticks, size<=0), reward share/target/spread/zero-pool gates, empty
lists, settings defaults/config reads, a fetched pool reaching lip_reward,
and the empty-pool zero fallback.

Gaps filled here (new):
  1. lip_score non-finite inputs are NOT fail-closed: NaN df/ticks/size
     propagate NaN instead of 0.0; inf df/ticks return 0.0 (guarded by the
     >1 / <0 checks) while inf size returns inf (no upper bound).
  2. Huge ticks underflow to 0.0 for df<1 but df=1 with huge ticks still
     returns the full size (1 ** huge == 1, no decay); huge size 1e308
     passes through finite; tiny size 1e-300 passes through unchanged.
  3. df boundary just above 1.0 (1.0 + 1e-12) is rejected as 0.0, pinning
     the off-by-one against the accepted df=1.0.
  4. lip_reward has no score validation: a negative our_score yields a
     NEGATIVE payout (-1000.0), and our_scores exceeding total_scores
     over-allocates the pool (1500.0 > 1000.0); a zero our_score is 0.0
     (the contrast that pins only negatives, not non-positives, slipping).
  5. lip_reward negative pool is 0.0 (guarded), but NaN pool and NaN our
     score propagate NaN (non-finite not fail-closed).
  6. lip_settings passes negative and non-finite config values through
     unvalidated (target_size -1, pool -5.0, discount NaN), and passes a
     NON-EMPTY fetched pool mapping through (existing only covers the empty
     dict fallback).
"""

from __future__ import annotations

import math

import pytest

import config
import poly_us_incentives
from poly_us_incentives import lip_reward, lip_score, lip_settings

NAN = float("nan")
INF = float("inf")


class TestLipScoreNonFinite:
    @pytest.mark.parametrize(
        "df,ticks,size",
        [
            (NAN, 2, 1000.0),
            (0.30, NAN, 1000.0),
            (0.30, 2, NAN),
        ],
    )
    def test_nan_inputs_propagate_nan_not_zero(self, df, ticks, size):
        # no NaN guard: all three checks use <= / > and let NaN through
        assert math.isnan(lip_score(df, ticks, size))

    @pytest.mark.parametrize(
        "df,ticks,size",
        [
            (INF, 2, 1000.0),
            (0.30, INF, 1000.0),
        ],
    )
    def test_infinite_df_or_ticks_is_zero_not_nan(self, df, ticks, size):
        # inf df > 1.0 and inf ticks < 0 is False but df**inf underflows to 0.0
        assert lip_score(df, ticks, size) == 0.0

    def test_infinite_size_is_infinite(self):
        # no upper bound on size: positive df**ticks * inf == inf
        assert lip_score(0.30, 2, INF) == INF


class TestLipScoreHugeTinyBoundary:
    def test_huge_ticks_underflow_to_zero(self):
        assert lip_score(0.30, 10**6, 1000.0) == 0.0

    def test_df_one_huge_ticks_no_decay(self):
        # 1.0 ** huge == 1.0, so the full size survives
        assert lip_score(1.0, 10**6, 1000.0) == 1000.0

    def test_huge_size_finite_passthrough(self):
        assert lip_score(0.30, 0, 1e308) == 1e308

    def test_tiny_size_passthrough(self):
        assert lip_score(0.30, 0, 1e-300) == 1e-300

    def test_df_boundary_just_above_one_rejected(self):
        # off-by-one: 1.0 accepted (existing test), 1.0+1e-12 rejected as 0.0
        assert lip_score(1.0 + 1e-12, 2, 1000.0) == 0.0


class TestLipRewardNoScoreValidation:
    def test_negative_our_score_yields_negative_payout(self):
        # no guard on the sign of our_scores: share is negative, payout negative
        assert lip_reward([-100.0], [100.0], 1000.0, True) == pytest.approx(-1000.0)

    def test_our_scores_exceeding_total_overallocates_payout(self):
        # no consistency check: our share > 1.0 pays out more than the pool
        assert lip_reward([150.0], [100.0], 1000.0, True) == pytest.approx(1500.0)
        assert lip_reward([150.0], [100.0], 1000.0, True) > 1000.0

    def test_zero_our_score_is_zero_not_negative(self):
        # contrast: exactly zero is 0.0, so only negative scores slip through
        assert lip_reward([0.0], [100.0], 1000.0, True) == 0.0


class TestLipRewardNonFinitePoolAndScores:
    def test_negative_pool_is_zero(self):
        # pool <= 0 guarded (existing pins 0.0; negative is the boundary)
        assert lip_reward([90.0], [90.0, 810.0], -5.0, True) == 0.0

    def test_nan_pool_propagates_nan(self):
        assert math.isnan(lip_reward([90.0], [90.0, 810.0], NAN, True))

    def test_nan_our_score_propagates_nan(self):
        assert math.isnan(lip_reward([NAN], [100.0], 1000.0, True))


class TestLipSettingsUnvalidated:
    def test_negative_and_nonfinite_config_pass_through(self, monkeypatch):
        monkeypatch.setattr(config, "POLY_US_LIP_TARGET_SIZE", -1, raising=False)
        monkeypatch.setattr(
            config, "POLY_US_LIP_POOL_PER_HOUR_USD", -5.0, raising=False
        )
        monkeypatch.setattr(
            config, "POLY_US_LIP_DISCOUNT_FACTOR", NAN, raising=False
        )
        s = lip_settings()
        assert s["target_size"] == -1
        assert s["pool_per_hour_usd"] == -5.0
        assert math.isnan(s["discount_factor"])

    def test_non_empty_fetched_pools_pass_through(self, monkeypatch):
        monkeypatch.setattr(
            poly_us_incentives,
            "_fetch_active_liquidity_pools",
            lambda: {("m", "p"): 5.0},
        )
        assert lip_settings()["real_pools"] == {("m", "p"): 5.0}
