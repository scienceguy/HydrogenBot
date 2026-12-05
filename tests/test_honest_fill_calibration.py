"""The fill model must be reported per bucket, not in aggregate.

Source: 21coreai's Polymarket fill model, calibrated on live fills
(https://www.21coreai.com/fill-model, read 2026-12-05) - it reports fit by
queue-ahead-at-join and time-in-book, holds 8/8 groups within 20% of the venue,
and states plainly that an aggregate total can match while the groups
underneath are wrong. Our simulator had only an aggregate fill rate, so the
operator's loser/winner asymmetry bar could not be checked per bucket.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import honest_fill_simulator as MOD  # noqa: E402


def row(queue_ahead, filled, result=None, pnl=None, fill_ts=None,
        entry_ts=1_000_000, ack_ms=20.0):
    return {
        "queue_ahead": queue_ahead, "filled": filled, "result": result,
        "expiry_pnl_c": pnl, "fill_ts_ms": fill_ts, "entry_ts_ms": entry_ts,
        "ack_ms": ack_ms, "fill_class": "noise",
    }


def test_queue_ahead_buckets_group_the_recorded_depth():
    rows = [row(0, True), row(0, False), row(5, True), row(25, False),
            row(500, True)]
    t = MOD.calibration_table(rows)["by_queue_ahead"]
    assert t["empty"] == {"n": 2, "fills": 1, "fill_rate": 0.5,
                          "mean_pnl_c": None, "pnl_n": 0}
    assert t["1-10"]["fill_rate"] == 1.0
    assert t["11-50"]["fills"] == 0
    assert t["over50"]["n"] == 1


def test_time_in_book_uses_the_ack_adjusted_join_time():
    # joined at entry+20ms; fills at 5s, 30s and 11min after joining
    rows = [row(1, True, fill_ts=1_000_000 + 20 + 5_000),
            row(1, True, fill_ts=1_000_000 + 20 + 30_000),
            row(1, True, fill_ts=1_000_000 + 20 + 660_000)]
    t = MOD.calibration_table(rows)["by_time_in_book"]
    assert t["under10s"]["n"] == 1
    assert t["10-60s"]["n"] == 1
    assert t["over10min"]["n"] == 1
    # an unfilled order never lands in a time-in-book bucket
    assert sum(v["n"] for v in t.values()) == 3


def test_asymmetry_needs_both_outcomes():
    assert MOD.fill_asymmetry([row(5, True, "yes", 30.0)]) is None


def test_losers_must_fill_more_readily_than_winners():
    rows = [row(5, True, "no", -70.0), row(5, True, "no", -70.0),
            row(5, True, "yes", 30.0), row(5, False, "yes", None)]
    a = MOD.fill_asymmetry(rows)
    assert a["fill_rate_loser"] == 1.0
    assert a["fill_rate_winner"] == 0.5
    assert a["asymmetry"] == 0.5
