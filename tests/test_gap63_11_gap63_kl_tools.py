#!/usr/bin/env python3
"""GAP63-11: kl_tools.py - ladder KL, ladder consistency, PSI, ensemble weights.

Pure functions; no fixtures beyond math. Covers the four public symbols not
exercised elsewhere: tests/test_gates.py only covers kl_divergence and
symmetric_kl_divergence (via gates and a kl_tools import), not these four.

DRY-only: no production edits, no network/keys/services.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import kl_tools as K  # noqa: E402

EPS = 1e-12


def _clip(x: float) -> float:
    return max(EPS, min(1.0 - EPS, x))


def _kl(p: float, q: float) -> float:
    """KL(P||Q) for binary distributions, interior values only."""
    return p * math.log(p / q) + (1.0 - p) * math.log((1.0 - p) / (1.0 - q))


def _sym(p: float, q: float) -> float:
    return (_kl(p, q) + _kl(q, p)) / 2.0


def _psi_manual(expected, observed) -> float:
    return sum((o - e) * math.log(o / e)
               for e, o in zip((_clip(x) for x in expected),
                              (_clip(x) for x in observed)))


def _softmax_logloss(loglosses) -> list:
    scores = [-ll for ll in loglosses]
    m = max(scores)
    exps = [math.exp(s - m) for s in scores]
    total = sum(exps)
    return [e / total for e in exps]


# ---------------------------------------------------------------------------
# ladder_kl_divergence
# ---------------------------------------------------------------------------


class TestLadderKlDivergence:
    def test_averages_symmetric_kl_over_ladder(self):
        kalshi = [0.9, 0.7, 0.3, 0.1]
        poly = [0.85, 0.65, 0.35, 0.15]
        expected = sum(_sym(p, q) for p, q in zip(kalshi, poly)) / len(kalshi)
        assert K.ladder_kl_divergence(kalshi, poly) == pytest.approx(expected)
        assert K.ladder_kl_divergence(kalshi, poly) == pytest.approx(
            0.008636027174113686)

    def test_identical_ladders_zero(self):
        assert K.ladder_kl_divergence([0.5, 0.5], [0.5, 0.5]) == 0.0

    @pytest.mark.parametrize(
        "kalshi,poly",
        [([0.9, 0.7], [0.85]), ([0.9], [0.85, 0.8]), ([], [])],
        ids=["short-kalshi", "short-poly", "both-empty"],
    )
    def test_mismatched_or_empty_returns_inf(self, kalshi, poly):
        assert K.ladder_kl_divergence(kalshi, poly) == float("inf")

    @pytest.mark.parametrize(
        "kalshi,poly",
        [([0.0, 0.5], [0.5, 0.5]), ([0.5, 1.0], [0.5, 0.5]),
         ([0.5, 0.5], [0.0, 0.5]), ([0.5, 0.5], [0.5, 1.0])],
        ids=["kalshi-zero", "kalshi-one", "poly-zero", "poly-one"],
    )
    def test_boundary_returns_inf(self, kalshi, poly):
        assert K.ladder_kl_divergence(kalshi, poly) == float("inf")

    def test_single_rung_equals_pair_symmetric_kl(self):
        assert K.ladder_kl_divergence([0.9], [0.8]) == pytest.approx(_sym(0.9, 0.8))

    def test_venue_order_does_not_matter(self):
        kalshi = [0.9, 0.7, 0.3, 0.1]
        poly = [0.85, 0.65, 0.35, 0.15]
        assert K.ladder_kl_divergence(kalshi, poly) == pytest.approx(
            K.ladder_kl_divergence(poly, kalshi))


# ---------------------------------------------------------------------------
# ladder_consistency_kl
# ---------------------------------------------------------------------------


class TestLadderConsistencyKl:
    def test_monotonic_decreasing_is_mean_of_one_way_kl(self):
        ladder = [0.9, 0.7, 0.5, 0.3, 0.1]
        expected = sum(_kl(ladder[i], ladder[i + 1])
                       for i in range(len(ladder) - 1)) / (len(ladder) - 1)
        assert K.ladder_consistency_kl(ladder) == pytest.approx(expected)
        assert K.ladder_consistency_kl(ladder) == pytest.approx(
            0.10986122886681096)

    def test_violation_uses_symmetric_kl(self):
        ladder = [0.5, 0.7, 0.3, 0.1]
        expected = sum(
            _sym(ladder[i], ladder[i + 1]) if ladder[i] < ladder[i + 1]
            else _kl(ladder[i], ladder[i + 1])
            for i in range(len(ladder) - 1)
        ) / (len(ladder) - 1)
        assert K.ladder_consistency_kl(ladder) == pytest.approx(expected)
        assert K.ladder_consistency_kl(ladder) == pytest.approx(
            0.1924375056658001)
        # a violation must score higher than the same ladder without it
        assert K.ladder_consistency_kl(ladder) > K.ladder_consistency_kl(
            [0.7, 0.5, 0.3, 0.1])

    @pytest.mark.parametrize("ladder", [[], [0.5]], ids=["empty", "single"])
    def test_less_than_two_rungs_returns_inf(self, ladder):
        assert K.ladder_consistency_kl(ladder) == float("inf")

    def test_equal_adjacent_rungs_zero(self):
        assert K.ladder_consistency_kl([0.5, 0.5, 0.5]) == 0.0

    def test_single_violation_pair_equals_symmetric_kl(self):
        assert K.ladder_consistency_kl([0.9, 0.95]) == pytest.approx(
            _sym(0.9, 0.95))

    def test_valid_direction_uses_one_way_not_symmetric(self):
        assert K.ladder_consistency_kl([0.9, 0.7]) == pytest.approx(_kl(0.9, 0.7))
        assert K.ladder_consistency_kl([0.9, 0.7]) < _sym(0.9, 0.7)


# ---------------------------------------------------------------------------
# psi_divergence
# ---------------------------------------------------------------------------


class TestPsiDivergence:
    def test_identical_distributions_zero(self):
        assert K.psi_divergence([0.2, 0.3, 0.5], [0.2, 0.3, 0.5]) == 0.0

    def test_shifted_positive_known_value(self):
        expected = [0.2, 0.3, 0.5]
        observed = [0.25, 0.25, 0.5]
        assert K.psi_divergence(expected, observed) == pytest.approx(
            _psi_manual(expected, observed))
        assert K.psi_divergence(expected, observed) == pytest.approx(
            0.020273255405408214)
        assert K.psi_divergence(expected, observed) > 0.0

    @pytest.mark.parametrize(
        "expected,observed",
        [([0.2, 0.3], [0.2, 0.3, 0.5]), ([0.2, 0.3, 0.5], [0.2, 0.3]),
         ([], [])],
        ids=["short-expected", "short-observed", "both-empty"],
    )
    def test_mismatched_or_empty_returns_inf(self, expected, observed):
        assert K.psi_divergence(expected, observed) == float("inf")

    def test_zero_and_one_are_clipped_and_finite(self):
        expected, observed = [0.0, 1.0], [1.0, 0.0]
        value = K.psi_divergence(expected, observed)
        assert math.isfinite(value)
        assert value == pytest.approx(_psi_manual(expected, observed))
        assert value > 0.0

    def test_bins_argument_does_not_change_the_result(self):
        # The docstring mentions binning for raw values, but the function
        # treats its inputs as distributions and never bins; pins that the
        # bins argument is currently inert (doc/impl note, not a code change).
        expected, observed = [0.2, 0.3, 0.5], [0.25, 0.25, 0.5]
        assert K.psi_divergence(expected, observed, bins=3) == pytest.approx(
            K.psi_divergence(expected, observed, bins=100))
        assert K.psi_divergence(expected, observed, bins=3) == pytest.approx(
            0.020273255405408214)


# ---------------------------------------------------------------------------
# ensemble_weight_from_logloss
# ---------------------------------------------------------------------------


class TestEnsembleWeightFromLogloss:
    def test_empty_returns_empty_list(self):
        assert K.ensemble_weight_from_logloss([]) == []

    def test_single_model_weight_one(self):
        assert K.ensemble_weight_from_logloss([0.5]) == [1.0]

    def test_equal_loglosses_equal_weights(self):
        weights = K.ensemble_weight_from_logloss([0.5, 0.5, 0.5])
        assert weights == pytest.approx([1 / 3, 1 / 3, 1 / 3])
        assert sum(weights) == pytest.approx(1.0)

    def test_lower_logloss_gets_higher_weight(self):
        loglosses = [0.45, 0.52, 0.38, 0.61]
        weights = K.ensemble_weight_from_logloss(loglosses)
        assert weights == pytest.approx(
            [0.259265783818251, 0.24173781454520882,
             0.2780646742643612, 0.22093172737217903])
        assert weights == pytest.approx(_softmax_logloss(loglosses))
        assert sum(weights) == pytest.approx(1.0)
        assert weights.index(max(weights)) == loglosses.index(min(loglosses))
        assert weights.index(min(weights)) == loglosses.index(max(loglosses))

    @pytest.mark.parametrize(
        "loglosses",
        [[0.1], [0.1, 0.2], [0.45, 0.52, 0.38, 0.61], [1.0, 1.0, 2.0, 3.0]],
        ids=["one", "two", "four", "mixed"],
    )
    def test_weights_sum_to_one(self, loglosses):
        assert sum(K.ensemble_weight_from_logloss(loglosses)) == pytest.approx(
            1.0)

    def test_large_loglosses_are_stable(self):
        loglosses = [1000.0, 1001.0]
        weights = K.ensemble_weight_from_logloss(loglosses)
        assert weights == pytest.approx(
            [0.7310585786300049, 0.2689414213699951])
        assert weights == pytest.approx(_softmax_logloss(loglosses))
        assert all(math.isfinite(w) for w in weights)

    def test_matches_softmax_formula(self):
        loglosses = [0.2, 0.7, 1.5]
        assert K.ensemble_weight_from_logloss(loglosses) == pytest.approx(
            _softmax_logloss(loglosses))