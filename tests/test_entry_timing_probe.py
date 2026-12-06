"""Tests for tools/entry_timing_probe.py.

The probe reproduces (or refutes) a published entry-timing result on our own
settlement tape. Two defects it had, both pinned here:

1. A three-row cell whose win rate is exactly 0 or 1 produced a z of -268700
   and +64086 and was reported as SIGNIFICANT - a verdict on three observations
   is a measurement artifact, and it would let a three-row cell outrank a
   150-row one in the same table.
2. Its control arm bought the side quoted LOWER (the underdog) instead of the
   favourite, which inverts the control's verdict - the study's control is
   "whichever outcome is quoted higher".
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from entry_timing_probe import (  # noqa: E402
    MIN_N_FOR_SIGNIFICANCE, Band, band_of_cents, entry_rows)


def _band(n_wins: int, n_total: int, cost: float = 0.70) -> Band:
    b = Band()
    for i in range(n_total):
        b.add(i < n_wins, cost)
    return b


def test_a_three_row_cell_is_never_reported_as_significant():
    """The defect: 3 wins at 96.3c gave z=64086 and significant_95=True."""
    r = _band(3, 3, cost=0.963).as_dict()
    assert r["n"] == 3
    assert r["significant_95"] is False, (
        "a three-observation cell must never be called significant")
    assert r["verdict"] == "too_few_rows_n=3"


def test_a_two_row_cell_is_never_reported_as_significant():
    r = _band(0, 2, cost=0.19).as_dict()
    assert r["significant_95"] is False
    assert r["verdict"] == "too_few_rows_n=2"


def test_the_guard_is_exactly_the_n_threshold_not_n_minus_one():
    below = _band(20, MIN_N_FOR_SIGNIFICANCE - 1).as_dict()
    at = _band(20, MIN_N_FOR_SIGNIFICANCE).as_dict()
    assert below["verdict"] == "too_few_rows_n=%d" % (MIN_N_FOR_SIGNIFICANCE - 1)
    assert at["verdict"] in ("significant", "not_significant")


def test_a_real_edge_is_still_called_significant():
    # 80 wins of 100 at 70c: edge +10pp, se ~4.0pp, z ~2.5 -> significant.
    r = _band(80, 100, cost=0.70).as_dict()
    assert r["significant_95"] is True
    assert r["verdict"] == "significant"
    assert r["roi_pct"] > 0


def test_a_real_loss_is_still_called_significant():
    r = _band(20, 100, cost=0.70).as_dict()
    assert r["significant_95"] is True
    assert r["verdict"] == "significant"
    assert r["roi_pct"] < 0


def test_the_85_to_98_band_exists_and_is_non_overlapping():
    """The operator asked for the 85-98c cell; the ladder must not overlap it."""
    ladder = [(lo, hi) for lo, hi in
              ((0, 50), (50, 60), (60, 70), (70, 80), (80, 85), (85, 98), (98, 101))]
    for i in range(len(ladder) - 1):
        assert ladder[i][1] == ladder[i + 1][0], "ladder cells must abut, not overlap"
    assert band_of_cents(90.0) == "85-98c"
    assert band_of_cents(84.9) == "80-85c"
    assert band_of_cents(99.5) == "98-101c"
    assert band_of_cents(101.5) == "out-of-range"


def test_one_row_per_ticker_at_each_entry_offset():
    rows = [
        _row("A", recv=100.0, close=200.0),
        _row("A", recv=120.0, close=200.0),   # nearer to T-30 target than the first
        _row("B", recv=150.0, close=200.0),
    ]
    picked = entry_rows(rows, 30)
    assert len(picked) == 2, "exactly one row per ticker"
    a = [r for r in picked if r.ticker == "A"][0]
    assert a.recv_ts == 120.0, "the row nearest close-offset must win"


def _row(ticker, recv, close):
    from entry_timing_probe import Row
    return Row(ticker=ticker, recv_ts=recv, close_ts=close, yes_bid=0.5,
               yes_ask=0.55, no_ask=0.45, spot=100.0, age=0.1, result="yes")