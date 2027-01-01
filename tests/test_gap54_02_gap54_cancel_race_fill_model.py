"""GAP54-02: tools/cancel_race_fill_model.py helper tests.

Covers the pure logic (no live tape):
- _bucketize: half-open bins [lo, hi), None -> "unknown", above the last
  bin -> the last label; both QUEUE_AHEAD_BINS and TIME_IN_BOOK_BINS.
- _count_prints_between: window is (ts_early, ts_late] in ts_sec, counts size
  of prints with price <= bid; None/empty -> 0.0; boundary ts equality.
- _compute_markout: next strictly-later trade price - fill price; None/empty/
  no later trade -> None.
- _cancellation_events: best-bid price change + unexplained size decrease is a
  cancellation; fully-print-explained decrease, unchanged bid, and size
  increase are not; per-ticker.
- _identify_cancel_race_fills: fills after the late snapshot within $0.05 of
  the bid are cancel-race (with time_in_book, queue_ahead from a snapshot
  within 1s else the last size, side); farther prices / earlier fills excluded.
- _load_trades: JSONL -> {ticker: DataFrame}, skips rows missing price/size or
  ticker, converts ts ms -> ts_sec.
- main(): missing required --book/--trades -> SystemExit 2; non-kalshi venue
  -> _run_model None -> prints "Unsupported venue or error." and returns 1.

DRY only - synthetic frames/tmp files, no live tape/keys/network.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pandas as pd
import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/cancel_race_fill_model.py")
_spec = importlib.util.spec_from_file_location("cancel_race_fill_model", TOOL_PATH)
crm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crm)


def _trades(*rows):
    """rows: (ts_sec, price, size, side) -> trades DataFrame."""
    return pd.DataFrame(
        [(r[0], r[1], r[2], r[3]) for r in rows],
        columns=["ts_sec", "price", "size", "side"],
    )


# ---------------------------------------------------------------------------
# _bucketize
# ---------------------------------------------------------------------------

def test_bucketize_queue_ahead_boundaries():
    b = crm._bucketize
    assert b(0, crm.QUEUE_AHEAD_BINS) == "0-10"
    assert b(10, crm.QUEUE_AHEAD_BINS) == "10-25"
    assert b(25, crm.QUEUE_AHEAD_BINS) == "25-50"
    assert b(50, crm.QUEUE_AHEAD_BINS) == "50-100"
    assert b(100, crm.QUEUE_AHEAD_BINS) == "100+"
    assert b(1000, crm.QUEUE_AHEAD_BINS) == "100+"


def test_bucketize_time_in_book_boundaries():
    b = crm._bucketize
    assert b(0, crm.TIME_IN_BOOK_BINS) == "0-1s"
    assert b(1, crm.TIME_IN_BOOK_BINS) == "1-5s"
    assert b(5, crm.TIME_IN_BOOK_BINS) == "5-15s"
    assert b(15, crm.TIME_IN_BOOK_BINS) == "15-60s"
    assert b(60, crm.TIME_IN_BOOK_BINS) == "60s+"


def test_bucketize_none_is_unknown():
    assert crm._bucketize(None, crm.QUEUE_AHEAD_BINS) == "unknown"
    assert crm._bucketize(None, crm.TIME_IN_BOOK_BINS) == "unknown"


# ---------------------------------------------------------------------------
# _count_prints_between
# ---------------------------------------------------------------------------

def test_count_prints_between_window_and_price_filter():
    trades = _trades(
        (1.0, 0.50, 100, "yes"),   # == early: excluded (strict >)
        (1.5, 0.50, 40, "yes"),    # included, price == bid
        (2.0, 0.49, 30, "yes"),    # == late: included (<=)
        (2.5, 0.40, 999, "yes"),   # after late: excluded
        (1.5, 0.60, 777, "yes"),   # price > bid: excluded
    )
    # bid 0.50: counts 40 (1.5) + 30 (2.0) = 70
    assert crm._count_prints_between(trades, 0.50, 1.0, 2.0) == 70.0


def test_count_prints_between_empty_and_none():
    assert crm._count_prints_between(_trades(), 0.50, 1.0, 2.0) == 0.0
    assert crm._count_prints_between(None, 0.50, 1.0, 2.0) == 0.0


# ---------------------------------------------------------------------------
# _compute_markout
# ---------------------------------------------------------------------------

def test_compute_markout_next_later_price():
    trades_after = _trades(
        (2.0, 0.99, 1, "yes"),   # not after fill
        (2.5, 0.52, 1, "yes"),   # next later
        (3.0, 0.90, 1, "yes"),
    )
    assert crm._compute_markout(0.50, 2.0, trades_after) == pytest.approx(0.02)


def test_compute_markout_no_later_trade_is_none():
    trades_after = _trades((1.0, 0.50, 1, "yes"), (2.0, 0.60, 1, "yes"))
    assert crm._compute_markout(0.50, 2.0, trades_after) is None
    assert crm._compute_markout(0.50, 2.0, None) is None
    assert crm._compute_markout(0.50, 2.0, _trades()) is None


# ---------------------------------------------------------------------------
# _cancellation_events
# ---------------------------------------------------------------------------

def test_cancellation_events_unexplained_decrease_is_event():
    snapshots = {"A": [(1000, 0.50, 100), (2000, 0.49, 60)]}
    # a print ABOVE the bid does not explain a best-bid decrease
    trades = {"A": _trades((1.5, 0.60, 5, "yes"))}
    events = crm._cancellation_events(snapshots, trades)
    assert len(events) == 1
    e = events[0]
    assert e["ticker"] == "A"
    assert e["bid_price"] == 0.50
    assert e["prev_size"] == 100 and e["new_size"] == 60
    assert e["decrease"] == 40
    assert e["explained_by_prints"] == 0
    assert e["unexplained_remainder"] == 40


def test_cancellation_events_print_explained_decrease_skipped():
    snapshots = {"A": [(1000, 0.50, 100), (2000, 0.49, 60)]}
    # 40 printed at/below the bid fully explains the 40 decrease
    trades = {"A": _trades((1.5, 0.50, 40, "yes"))}
    assert crm._cancellation_events(snapshots, trades) == []


def test_cancellation_events_unchanged_bid_skipped():
    snapshots = {"A": [(1000, 0.50, 100), (2000, 0.50, 60)]}
    assert crm._cancellation_events(snapshots, {}) == []


def test_cancellation_events_size_increase_skipped():
    snapshots = {"A": [(1000, 0.50, 60), (2000, 0.49, 100)]}
    assert crm._cancellation_events(snapshots, {}) == []


def test_cancellation_events_multiple_tickers_and_pairs():
    snapshots = {
        "A": [(1000, 0.50, 100), (2000, 0.49, 60)],       # event
        "B": [(1000, 0.60, 10), (2000, 0.61, 10)],        # bid up, no decrease
    }
    trades = {"A": _trades(), "B": _trades()}
    events = crm._cancellation_events(snapshots, trades)
    assert [e["ticker"] for e in events] == ["A"]


# ---------------------------------------------------------------------------
# _identify_cancel_race_fills
# ---------------------------------------------------------------------------

def test_identify_cancel_race_fills_filters_by_price_and_time():
    event = {"ticker": "A", "late_ts_ms": 2000, "bid_price": 0.49}
    snapshots = {"A": [(1000, 0.50, 100), (2000, 0.49, 60)]}
    trades = _trades(
        (1.5, 0.49, 1, "yes"),   # before late snapshot: excluded
        (2.5, 0.50, 1, "yes"),   # after, |0.50-0.49|=0.01: included
        (3.0, 0.60, 1, "yes"),   # after, |0.60-0.49|=0.11: excluded
    )
    fills = crm._identify_cancel_race_fills({"A": trades}, [event],
                                            snapshots)
    assert len(fills) == 1
    f = fills[0]
    assert f["fill_ts_sec"] == 2.5
    assert f["bid_price"] == 0.49
    assert f["time_in_book_sec"] == 0.5
    assert f["queue_ahead"] == 60          # snapshot within 1s of late_ts
    assert f["side"] == "yes"
    assert f["is_cancel_race"] is True


def test_identify_cancel_race_fills_no_snapshots_queue_unknown():
    event = {"ticker": "A", "late_ts_ms": 2000, "bid_price": 0.49}
    trades = _trades((2.5, 0.50, 1, "no"))
    fills = crm._identify_cancel_race_fills({"A": trades}, [event], {})
    assert len(fills) == 1
    assert fills[0]["queue_ahead"] == "unknown"
    assert fills[0]["side"] == "no"


def test_identify_cancel_race_fills_no_ticker_is_empty():
    event = {"ticker": "MISSING", "late_ts_ms": 2000, "bid_price": 0.49}
    assert crm._identify_cancel_race_fills({}, [event], {}) == []


# ---------------------------------------------------------------------------
# _load_trades
# ---------------------------------------------------------------------------

def test_load_trades_skips_invalid_and_converts_ts(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(
        json.dumps({"ts": 1500, "price": 0.5, "size": 3,
                    "side": "no", "ticker": "A"}) + "\n"
        + json.dumps({"ts": 2500, "price": None, "size": 1,
                      "ticker": "A"}) + "\n"           # missing price -> skip
        + json.dumps({"ts": 3500, "price": 0.4, "size": 2}) + "\n"   # no ticker
    )
    loaded = crm._load_trades([str(p)])
    assert list(loaded) == ["A"]
    df = loaded["A"]
    assert len(df) == 1
    assert df.iloc[0]["ts_sec"] == 1.5
    assert df.iloc[0]["price"] == 0.5
    assert df.iloc[0]["size"] == 3


# ---------------------------------------------------------------------------
# main(): CLI exit paths (no tape reads needed)
# ---------------------------------------------------------------------------

def test_main_missing_required_args_exits_two():
    with pytest.raises(SystemExit) as exc:
        crm.main(["--trades", "/tmp/t.jsonl"])  # missing --book
    assert exc.value.code == 2


def test_main_unsupported_venue_returns_one(capsys):
    rc = crm.main(["--book", "/tmp/b.jsonl", "--trades", "/tmp/t.jsonl",
                   "--venue", "polymarket_us"])
    assert rc == 1
    assert "Unsupported venue" in capsys.readouterr().out


def test_run_model_unsupported_venue_returns_none():
    assert crm._run_model("/tmp/b.jsonl", "/tmp/t.jsonl",
                         venue="polymarket_us") is None


# Run via: flock -w 600 /tmp/opencode/hydrogenbot-pytest.lock \
#          .venv/bin/python -m pytest \
#          tests/test_gap54_02_gap54_cancel_race_fill_model.py -q