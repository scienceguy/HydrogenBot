"""The phi bracket must be measured from the tape, not assumed.

The honest fill model advances a resting order's queue only on prints and
leaves an unexplained level decrease to phi in [0,1]. The recorded L1/L2 tape
says how much of each decrease was printed volume (a real fill) versus a
cancellation, which is exactly the room phi has to move.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import queue_fill_calibration as MOD  # noqa: E402


def test_decrease_explained_by_a_print_is_a_fill():
    snaps = {"T": [(1000.0, 56.0, 100.0), (2000.0, 56.0, 90.0)]}
    trades = {"T": [(1500.0, 56.0, 10.0)]}
    s = MOD.calibrate(snaps, trades)
    assert s["decrease_total"] == 10.0
    assert s["explained_by_prints"] == 10.0
    assert s["fill_explained_share"] == 1.0
    assert s["cancellation_share"] == 0.0


def test_decrease_without_prints_is_a_cancellation():
    snaps = {"T": [(1000.0, 56.0, 100.0), (2000.0, 56.0, 90.0)]}
    trades = {"T": []}
    # no trades at all -> the key is not measurable, not a zero-fill claim
    assert MOD.calibrate(snaps, trades)["intervals"] == 0


def test_print_at_the_ask_does_not_explain_a_bid_decrease():
    snaps = {"T": [(1000.0, 56.0, 100.0), (2000.0, 56.0, 90.0)]}
    trades = {"T": [(1500.0, 57.0, 10.0)]}
    s = MOD.calibrate(snaps, trades)
    assert s["explained_by_prints"] == 0.0
    assert s["fill_explained_share"] == 0.0
    assert s["phi_room"] == 1.0


def test_a_bid_price_move_is_skipped_not_misattributed():
    snaps = {"T": [(1000.0, 56.0, 100.0), (2000.0, 55.0, 90.0),
                   (3000.0, 55.0, 80.0)]}
    trades = {"T": [(2500.0, 55.0, 10.0)]}
    s = MOD.calibrate(snaps, trades)
    assert s["skipped_price_move"] == 1
    assert s["intervals"] == 1
    assert s["explained_by_prints"] == 10.0


def test_refill_and_print_exceeding_decrease_are_counted():
    snaps = {"T": [(1000.0, 56.0, 100.0), (2000.0, 56.0, 80.0),
                   (3000.0, 56.0, 120.0)]}
    trades = {"T": [(1500.0, 56.0, 50.0)]}
    s = MOD.calibrate(snaps, trades)
    assert s["refill_intervals"] == 1
    assert s["print_exceeds_decrease"] == 1
    assert s["explained_by_prints"] == 20.0  # capped at the recorded decrease


def test_poly_snapshot_uses_the_ladder_size_at_the_best_bid():
    row = {"ts": 1.0, "slug": "S", "bestBid": 0.05,
           "ladder": {"yes_bids": [[0.05, 5.5], [0.03, 462.14]]}}
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write(__import__("json").dumps(row) + "\n")
        path = f.name
    try:
        snaps = MOD.load_snapshots(path, MOD.POLY)
        assert snaps["S"] == [(1.0, 0.05, 5.5)]
    finally:
        os.unlink(path)


def test_verdict_collapses_the_bracket_when_fills_dominate():
    assert "nearly exact" in MOD.verdict({"fill_explained_share": 0.97})
    assert "range" in MOD.verdict({"fill_explained_share": 0.40})


def test_a_key_without_trades_is_reported_not_dropped():
    """Measured 2026-12-05: keys=1 while the book file held two windows,
    because one window's trades had rotated away. Coverage must be stated."""
    snaps = {"A": [(0, 50, 100.0), (1000, 50, 40.0)],
             "B": [(0, 50, 100.0), (1000, 50, 40.0)]}
    trades = {"A": [(500, 50, 60.0)]}
    s = MOD.calibrate(snaps, trades)
    assert s["keys_seen"] == 2
    assert s["keys_with_trades"] == 1
    assert s["keys_without_trades"] == 1
    assert s["decrease_uncalibrated"] == 60.0
    assert "partial coverage" in MOD.verdict(s)
