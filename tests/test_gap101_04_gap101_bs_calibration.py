#!/usr/bin/env python3
"""GAP101-04 extended audit: scripts/bs_calibration.py core metrics.

GAP63-08 already covers the base contracts (formula, None-on-unusable, clamps,
empty -> None, bin partition/sorting/skips). This file extends the six public
symbols with edges GAP63-08 does not carry:

  bs_d2      custom/negative risk_free (exact shift), monotonicity in spot and
             inverse in strike, one-year expiry, no validation of rf.
  bs_prob    exact agreement with clamp(N(d2)) on a grid, monotonicity in spot
             / inverse in strike, bounds hold across extreme inputs.
  cushion_z  symmetry under S/K inversion, exact 1/sqrt(T) and 1/sigma scaling,
             one-year finiteness.
  brier_score all-wrong == 1.0, single element, tuple inputs, and a PINNED
             GAP: a length mismatch silently truncates via zip instead of
             raising or returning None.
  calibration_bins  n_bins=1 single-bin overall mean/rate, exact field values
             for a 6-row/3-bin example, n_bins > n yields one row per element.
  expected_calibration_error  literal 0.2667 on a hand-computed 6-row/3-bin
             case, single-bin == |mean-p - rate|, n_bins > n == mean absolute
             error, and a PINNED GAP: n_bins=0 returns 0.0 (claims perfect
             calibration) instead of None/raising.

DRY-only: pure math, no network/keys/services, no production edits.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from statistics import NormalDist

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import bs_calibration as bs  # noqa: E402


# ---------------------------------------------------------------------------
# bs_d2
# ---------------------------------------------------------------------------


class TestBsD2Extended:
    def test_custom_risk_free_shifts_d2_exactly(self):
        spot, strike, minutes, sigma = 100.0, 110.0, 90.0, 0.6
        T = minutes / bs.MINUTES_PER_YEAR
        base = bs.bs_d2(spot, strike, minutes, sigma, risk_free=0.05)
        hi = bs.bs_d2(spot, strike, minutes, sigma, risk_free=0.10)
        lo = bs.bs_d2(spot, strike, minutes, sigma, risk_free=-0.02)
        assert hi - base == pytest.approx((0.10 - 0.05) * T / (sigma * math.sqrt(T)))
        assert base - lo == pytest.approx((0.05 - (-0.02)) * T / (sigma * math.sqrt(T)))

    def test_rf_zero_matches_formula(self):
        spot, strike, minutes, sigma = 100.0, 90.0, 30.0, 0.8
        T = minutes / bs.MINUTES_PER_YEAR
        expected = (math.log(spot / strike) - 0.5 * sigma * sigma * T) / (
            sigma * math.sqrt(T))
        assert bs.bs_d2(spot, strike, minutes, sigma, risk_free=0.0) == pytest.approx(expected)

    def test_monotonic_in_spot(self):
        d2s = [bs.bs_d2(spot, 100.0, 60.0, 0.5) for spot in (80.0, 100.0, 120.0)]
        assert d2s[0] < d2s[1] < d2s[2]

    def test_monotonic_inverse_in_strike(self):
        d2s = [bs.bs_d2(100.0, strike, 60.0, 0.5) for strike in (80.0, 100.0, 120.0)]
        assert d2s[0] > d2s[1] > d2s[2]

    def test_one_year_expiry_finite_and_formula(self):
        spot, strike, sigma = 100.0, 105.0, 0.4
        minutes = bs.MINUTES_PER_YEAR  # exactly one year
        T = 1.0
        expected = (math.log(spot / strike) + (0.05 - 0.5 * sigma * sigma) * T) / (
            sigma * math.sqrt(T))
        got = bs.bs_d2(spot, strike, minutes, sigma)
        assert got is not None and math.isfinite(got)
        assert got == pytest.approx(expected)

    def test_extremes_do_not_raise(self):
        # very long/very short expiry and very high vol stay finite or None
        for minutes, sigma in ((1e-6, 0.5), (1e7, 3.0), (60.0, 5.0)):
            got = bs.bs_d2(200.0, 100.0, minutes, sigma)
            assert got is None or math.isfinite(got)


# ---------------------------------------------------------------------------
# bs_prob
# ---------------------------------------------------------------------------


class TestBsProbExtended:
    @pytest.mark.parametrize("spot,strike,minutes,sigma", [
        (100.0, 100.0, 30.0, 0.5),
        (120.0, 100.0, 45.0, 0.8),
        (80.0, 110.0, 10.0, 0.3),
        (100.0, 100.0, 525600.0, 1.0),
        (50.0, 200.0, 120.0, 0.2),
    ])
    def test_equals_clamped_normal_cdf_of_d2(self, spot, strike, minutes, sigma):
        d2 = bs.bs_d2(spot, strike, minutes, sigma)
        expected = min(0.999, max(0.001, NormalDist().cdf(d2)))
        assert bs.bs_prob(spot, strike, minutes, sigma) == pytest.approx(expected)

    def test_monotonic_in_spot_and_inverse_in_strike(self):
        assert bs.bs_prob(80.0, 100.0, 60.0, 0.5) < bs.bs_prob(
            100.0, 100.0, 60.0, 0.5) < bs.bs_prob(120.0, 100.0, 60.0, 0.5)
        assert bs.bs_prob(100.0, 120.0, 60.0, 0.5) < bs.bs_prob(
            100.0, 100.0, 60.0, 0.5) < bs.bs_prob(100.0, 80.0, 60.0, 0.5)

    @pytest.mark.parametrize("spot,strike,minutes,sigma", [
        (1e-3, 1e6, 1.0, 1e-3),
        (1e6, 1e-3, 1.0, 1e-3),
        (1e6, 1e6, 525600.0, 2.0),
        (1.0, 1.0, 1.0, 0.001),
    ])
    def test_bounds_hold_across_extremes(self, spot, strike, minutes, sigma):
        p = bs.bs_prob(spot, strike, minutes, sigma)
        assert p is not None
        assert 0.001 <= p <= 0.999

    def test_none_when_sigma_invalid(self):
        assert bs.bs_prob(100.0, 100.0, 30.0, 0.0) is None
        assert bs.bs_prob(100.0, 100.0, 30.0, -0.5) is None


# ---------------------------------------------------------------------------
# cushion_z
# ---------------------------------------------------------------------------


class TestCushionZExtended:
    def test_symmetric_under_spot_strike_inversion(self):
        assert bs.cushion_z(120.0, 100.0, 60.0, 0.5) == pytest.approx(
            bs.cushion_z(100.0, 120.0, 60.0, 0.5))

    def test_scales_inversely_with_sqrt_time(self):
        base = bs.cushion_z(100.0, 120.0, 60.0, 0.5)
        quarter = bs.cushion_z(100.0, 120.0, 240.0, 0.5)
        assert quarter == pytest.approx(base / 2.0)

    def test_scales_inversely_with_sigma(self):
        base = bs.cushion_z(100.0, 120.0, 60.0, 0.4)
        double = bs.cushion_z(100.0, 120.0, 60.0, 0.8)
        assert double == pytest.approx(base / 2.0)

    def test_one_year_expiry_finite(self):
        got = bs.cushion_z(100.0, 110.0, bs.MINUTES_PER_YEAR, 0.5)
        assert got is not None and math.isfinite(got)


# ---------------------------------------------------------------------------
# brier_score
# ---------------------------------------------------------------------------


class TestBrierScoreExtended:
    def test_all_wrong_is_one(self):
        assert bs.brier_score([1.0, 0.0], [0, 1]) == pytest.approx(1.0)

    def test_single_element(self):
        assert bs.brier_score([0.5], [0]) == pytest.approx(0.25)
        assert bs.brier_score([1.0], [1]) == 0.0

    def test_accepts_tuples(self):
        assert bs.brier_score((0.3, 0.8), (0, 1)) == pytest.approx(0.065)

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): brier_score validates no lengths and silently "
        "truncates via zip, so brier_score([0.5, 0.5], [1]) scores one pair "
        "(0.25) instead of raising/returning None. If this XPASSes the gap "
        "is closed and the assertion becomes the contract."))
    def test_length_mismatch_is_not_silently_truncated(self):
        with pytest.raises((ValueError, AssertionError)):
            bs.brier_score([0.5, 0.5], [1])


# ---------------------------------------------------------------------------
# calibration_bins
# ---------------------------------------------------------------------------


class TestCalibrationBinsExtended:
    def test_single_bin_is_overall_mean_and_rate(self):
        bins = bs.calibration_bins([0.2, 0.4, 0.6, 0.8], [0, 0, 1, 1], n_bins=1)
        assert len(bins) == 1
        b = bins[0]
        assert b["bin"] == 1
        assert b["n"] == 4
        assert b["mean_predicted"] == pytest.approx(0.5)
        assert b["observed_frequency"] == pytest.approx(0.5)
        assert b["calibration_error"] == pytest.approx(0.0)

    def test_exact_field_values_six_rows_three_bins(self):
        probs = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55]
        outcomes = [0, 0, 1, 0, 1, 1]
        bins = bs.calibration_bins(probs, outcomes, n_bins=3)
        assert len(bins) == 3
        assert [(b["mean_predicted"], b["observed_frequency"],
                 b["calibration_error"]) for b in bins] == [
            (0.1, 0.0, 0.1),
            (0.3, 0.5, -0.2),
            (0.5, 1.0, -0.5),
        ]

    def test_bins_gt_n_gives_one_row_per_element(self):
        bins = bs.calibration_bins([0.1, 0.4, 0.6, 0.9], [0, 1, 0, 1], n_bins=10)
        assert len(bins) == 4
        assert all(b["n"] == 1 for b in bins)
        assert sum(b["n"] for b in bins) == 4

    def test_mean_predicted_equals_bin_member_mean(self):
        probs = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55]
        outcomes = [0, 0, 1, 0, 1, 1]
        bins = bs.calibration_bins(probs, outcomes, n_bins=3)
        ordered = sorted(probs)
        # each of the three equal bins holds two consecutive sorted probs
        assert bins[0]["mean_predicted"] == pytest.approx(
            (ordered[0] + ordered[1]) / 2)
        assert bins[1]["mean_predicted"] == pytest.approx(
            (ordered[2] + ordered[3]) / 2)
        assert bins[2]["mean_predicted"] == pytest.approx(
            (ordered[4] + ordered[5]) / 2)
        assert all(b["n"] == 2 for b in bins)


# ---------------------------------------------------------------------------
# expected_calibration_error
# ---------------------------------------------------------------------------


class TestExpectedCalibrationErrorExtended:
    def test_literal_hand_computed_value(self):
        # 6 rows, 3 equal bins: |0.10-0|*1/3 + |0.30-0.5|*1/3 + |0.50-1|*1/3
        probs = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55]
        outcomes = [0, 0, 1, 0, 1, 1]
        assert bs.expected_calibration_error(probs, outcomes, n_bins=3) == pytest.approx(
            0.2667, abs=1e-4)

    def test_single_bin_equals_absolute_gap(self):
        probs = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55]
        outcomes = [0, 0, 1, 0, 1, 1]
        ece = bs.expected_calibration_error(probs, outcomes, n_bins=1)
        assert ece == pytest.approx(abs(0.3 - 0.5))

    def test_bins_gt_n_equals_mean_absolute_error(self):
        probs = [0.1, 0.4, 0.6, 0.9]
        outcomes = [0, 1, 0, 1]
        ece = bs.expected_calibration_error(probs, outcomes, n_bins=10)
        assert ece == pytest.approx(sum(abs(p - o) for p, o in zip(probs, outcomes)) / 4)

    @pytest.mark.xfail(strict=False, reason=(
        "GAP (module-side, pinned not fixed; production fix belongs to the "
        "orchestrator): expected_calibration_error does not validate n_bins, "
        "so n_bins=0 returns 0.0 (claims perfect calibration) instead of "
        "None/raising. If this XPASSes the gap is closed and the assertion "
        "becomes the contract."))
    def test_zero_bins_is_rejected_not_zero_ece(self):
        try:
            ece = bs.expected_calibration_error([0.2, 0.8], [0, 1], n_bins=0)
        except ValueError:
            return  # fixed: rejects the degenerate bin count
        pytest.fail(f"n_bins=0 returned ECE {ece!r}; expected None or ValueError")