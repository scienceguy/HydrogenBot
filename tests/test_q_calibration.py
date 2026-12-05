"""The q-calibration check must measure, and must refuse to over-claim.

Research round 5 (2026-12-05): the 36 admitted candidates carried a median net
EV of 23.6c at a 15c price - a calibration smell. This test pins the metrics
and the insufficiency guard so a small join can never be reported as a verdict.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import q_calibration as Q  # noqa: E402


def test_q_is_already_the_probability_of_the_taken_side_winning():
    """gates.py records q as P(side wins): net_ev = q*(1-price) - (1-q)*price
    - fee reproduces the logged net_ev exactly. Inverting q on NO rows was a
    real defect (Brier 0.2996 wrong vs 0.1538 correct, direction flipped), so
    both sides must predict q unchanged."""
    gates = {"A": (0.70, "yes"), "B": (0.70, "no")}
    outcomes = {"A": "yes", "B": "no"}
    got = sorted((round(p, 2), y) for p, y in Q.pairs(gates, outcomes))
    assert got == [(0.7, 1), (0.7, 1)]


def test_a_perfect_forecast_scores_zero_brier():
    m = Q.metrics([(1.0, 1), (0.0, 0)])
    assert m["brier"] == 0.0
    assert m["ece"] == 0.0


def test_overconfidence_shows_up_as_a_positive_bin_gap():
    # predicted 0.9 five times, won twice: mean_p 0.9, mean_outcome 0.4
    m = Q.metrics([(0.9, 1)] * 2 + [(0.9, 0)] * 3)
    row = [r for r in m["reliability"] if r["n"] == 5][0]
    assert row["mean_p"] == 0.9 and row["mean_outcome"] == 0.4
    assert row["gap"] < 0


def test_an_insufficient_join_never_returns_a_verdict():
    m = Q.metrics([(0.6, 1)] * 29)
    assert "INSUFFICIENT" in Q.verdict(m)
    assert "below the 30" in Q.verdict(m)


def test_a_miscalibrated_sample_is_called_miscalibrated():
    sample = [(0.9, 1)] * 10 + [(0.9, 0)] * 20   # predicted 0.9, won 1/3
    m = Q.metrics(sample)
    assert "MISCALIBRATED" in Q.verdict(m)


def test_a_calibrated_sample_is_not_called_miscalibrated():
    sample = [(0.5, 1)] * 15 + [(0.5, 0)] * 15
    m = Q.metrics(sample)
    assert "CALIBRATED" in Q.verdict(m)
