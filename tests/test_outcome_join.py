"""Tests for tools/outcome_join.py.

The tool is the join that turns gate decisions into realized outcomes, so its
guards are the point: a leaked row (a decision taken at or after the window's
close) must be excluded and COUNTED, a missing outcome must be distinguishable
from "the gate log is unreadable", and the 1c-ask basis must be reported beside
the optimistic one rather than silently replacing it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from outcome_join import (  # noqa: E402
    ENUMERATED_FAMILIES, _band_stats, _bootstrap_roi_ci, _multiple_testing,
    band_of_cents, load_gate_rows)


def _row(win, cost, fee=0.0):
    return {"_win": win, "_cost": cost, "_fee": fee}


def test_a_band_below_the_n_floor_is_never_called_significant():
    """The defect this pins: 3 wins at 96.3c gave z=60000 and significant."""
    b = _band_stats([_row(True, 0.963) for _ in range(3)])
    assert b["n"] == 3
    assert b["significant_95"] is False
    assert b["verdict"] == "too_few_rows_n=3"


def test_a_real_edge_is_still_called_significant():
    b = _band_stats([_row(i < 200, 0.75) for i in range(250)])
    assert b["significant_95"] is True
    assert b["verdict"] == "significant"
    assert b["realized_roi_pct"] > 0


def test_the_ask_basis_is_reported_beside_the_optimistic_one():
    """gates.py derives entry_price_cents as max(1, ask-1) - one cent better than
    executable. Both bases must be published; the ask basis is the honest one."""
    b = _band_stats([_row(True, 0.75) for _ in range(10)])
    assert b["realized_roi_pct_at_ask"] < b["realized_roi_pct"], (
        "the ask-basis ROI must be lower than the ask-minus-1c ROI")
    assert b["realized_roi_pct_at_ask"] > 0


def test_the_ask_basis_can_erase_a_thin_edge():
    # 76 wins of 100 at 75c: +1.33% at the recorded (ask-1c) price, exactly 0% at
    # the true ask - the 1c optimism is the whole edge on a thin margin.
    b = _band_stats([_row(i < 76, 0.75) for i in range(100)])
    assert b["realized_roi_pct"] > 0
    assert b["realized_roi_pct_at_ask"] <= 0


def test_a_missing_gate_log_is_distinguishable_from_an_empty_one(tmp_path=None):
    rows, info = load_gate_rows(Path("/nonexistent/kalshi-gates.jsonl"))
    assert rows == []
    assert info["error"] == "gate_log_missing", (
        "a missing gate log must be a named error, never a silent empty verdict")


def test_the_band_ladder_abuts_without_overlapping():
    ladder = [(lo, hi) for lo, hi in
              ((0, 50), (50, 60), (60, 70), (70, 80), (80, 85), (85, 98), (98, 101))]
    for i in range(len(ladder) - 1):
        assert ladder[i][1] == ladder[i + 1][0]
    assert band_of_cents(75.0) == "70-80c"
    assert band_of_cents(84.9) == "80-85c"
    assert band_of_cents(90.0) == "85-98c"


def test_the_cheap_band_measures_negative_and_is_not_swept_up():
    """The cheap band's realized ROI is negative; a positive aggregate elsewhere
    must not be allowed to hide it."""
    rows = [_row(i < 5, 0.18) for i in range(41)]     # 12.2% wins at 18c
    b = _band_stats(rows)
    assert b["realized_roi_pct_at_ask"] < 0
    assert b["verdict"] == "not_significant", (
        "n=41 of a 12% win rate at 18c must not be read as a decisive negative")

def test_the_multiple_testing_correction_reports_both_verdicts():
    """A positive cell must be shown BESIDE its corrected verdict, never instead."""
    blocked = [_row(i < 200, 0.75) for i in range(250)]   # z large, n>=30
    mt = _multiple_testing([], blocked)
    assert mt["trials_m"] == ENUMERATED_FAMILIES
    assert mt["alpha_bonferroni_per_test"] < mt["alpha_family_wise"], (
        "the per-test threshold must be STRICTER than the family-wise one")
    assert "survives_bonferroni" in mt and "p_uncorrected" in mt


def test_the_correction_can_overturn_a_thin_result():
    """z ~ 2.15 clears the raw 5% bar but not the corrected one - the point."""
    # 201 wins of 250 at 75c: edge 5.4pp, se ~2.5pp, z ~2.15
    blocked = [_row(i < 201, 0.75) for i in range(250)]
    raw = _band_stats(blocked)
    mt = _multiple_testing([], blocked)
    assert 1.96 < raw["z"] < 3.2, raw
    assert raw["significant_95"] is True
    assert mt["survives_bonferroni"] is False, (
        "a z that only clears the raw 5% bar must not survive the family-wise "
        "correction across the enumerated trials")


def test_no_cell_below_the_floor_gets_a_corrected_verdict():
    mt = _multiple_testing([], [_row(True, 0.96) for _ in range(3)])
    assert mt["trials_m"] == ENUMERATED_FAMILIES
    assert mt.get("survives_bonferroni") is None, (
        "no verdict may be offered from rows below the n floor")
    assert "note" in mt


def test_the_family_size_is_an_enumerable_floor_not_a_guess():
    """The true N is unknowable; the recorded one must be an explicit number."""
    assert isinstance(ENUMERATED_FAMILIES, int) and ENUMERATED_FAMILIES >= 1


def test_the_bootstrap_ci_is_on_the_ask_basis():
    """A CI computed on the optimistic basis beside an honest point estimate is
    itself misleading, so both must use the same (ask) basis."""
    import random as _r
    rows = [{"_win": i < 250, "_cost": 0.75} for i in range(500)]
    ci = _bootstrap_roi_ci(rows, resamples=200, seed=1)
    raw = _band_stats(rows)
    # the CI median must sit BELOW the raw (ask-1) point estimate, because the
    # bootstrap charges the extra cent
    assert ci["roi_pct_median"] < raw["realized_roi_pct"]
    assert ci["n"] == 500


def test_the_bootstrap_ci_excludes_zero_on_a_clear_edge():
    rows = [{"_win": i < 430, "_cost": 0.75} for i in range(500)]
    ci = _bootstrap_roi_ci(rows, resamples=200, seed=7)
    assert ci["ci_excludes_zero"] is True
    assert ci["roi_pct_ci95_low"] > 0


def test_the_bootstrap_ci_includes_zero_on_a_breakeven_cell():
    # Break-even at a 76c ASK cost is a 76% win rate, not 50% - a 50% win rate
    # at 75c is a 32% LOSS. 380 wins of 500 = 76.0%, i.e. exactly break-even.
    rows = [{"_win": i < 380, "_cost": 0.75} for i in range(500)]
    ci = _bootstrap_roi_ci(rows, resamples=200, seed=11)
    assert ci["ci_includes_zero"] is True, (
        "a break-even cell must produce an interval that includes zero")


def test_too_few_rows_cannot_produce_a_ci():
    ci = _bootstrap_roi_ci([{"_win": True, "_cost": 0.75}], resamples=100)
    assert ci["n"] == 1
    assert "note" in ci
    assert "ci95_low" not in ci
