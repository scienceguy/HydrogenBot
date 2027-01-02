#!/usr/bin/env python3
"""GAP112-16 fifth-pass edge audit of tools/honest_fill_simulator.py.

Existing coverage this pass builds on (all green):
  GAP100-17, GAP39-20, GAP52-10, GAP109-01, the calibration file, the
  phi-bracket file, and GAP110-15 fourth pass (168+ earlier tests plus this
  pass), which pinned: ts seconds/millis split and the string/NaN/inf crash
  xfails, non-dict/junk lines, aliases, null bid rows, find_entry band/tte
  EP and depth guards, attribute_book_decrease phi clamp with a nan-phi xfail,
  simulate_entry zero/negative order size, negative ack filling before t0,
  unparseable ticker, post-expiry prints ignored, unknown fill class/horizon
  keys, calibration bucket edges (10/60/600, 10/11/50/51, pnl_n < n, None
  result non-win), fill_asymmetry None/negative, run empty/phi-clamp and
  no-network fixture, and main malformed-band xfail / spaces / missing files.

Gaps this pass FILLS (each pins current behaviour; where the code has no
validation the test records the gap rather than pretending it is safe):

  G1 the 1e11 seconds/millis split is STRICT: ts == 1e11 is read as seconds
     (x1000) while ts == 1e11+1 reads as ms, in both load_book and
     load_trades. GAP110-15 pins the split but not the boundary equality.
  G2 load_book non-numeric bid/ask/size STRINGS raise ValueError from the
     unguarded float() conversion (the ts crashes were the pinned xfail;
     these are the same class on the price/size fields).
  G3 attribute_book_decrease with nan/inf SIZES: nan old/new yields
     (nan, nan, "ahead") and an infinite old size yields advance inf with
     q_after 0.0 - no isfinite guard on the sizes (only nan phi was pinned).
  G4 simulate_entry order_size nan or inf silently NEVER fills (vol >
     q+inf / q+nan is False) with no validation, while order_size 0/negative
     fill (pinned earlier).
  G5 simulate_entry ack_ms nan silently behaves as a ZERO ack (fills, since
     ts < nan is False) and ack inf never fills; non-finite ack is not
     validated. The ack boundary itself is inclusive: a print exactly at
     t0+ack is consumed, one ms before is not.
  G6 load_trades does not validate price to [0, 100]: a "no" print at price
     150 maps to yes-equivalent -50, which consumes the queue and fills the
     order at the limit.
  G7 calibration_table silently drops malformed filled rows: a nan
     queue_ahead removes the row from by_queue_ahead entirely (the bucket
     map can come back empty) and a filled row with fill_ts_ms or
     entry_ts_ms None is absent from by_time_in_book, with no guard or
     warning.
  G8 run(phi=nan) leaves summary["phi"] unclamped at nan (the bracket
     contract is [0,1]); nan only survives because max/min propagate it, and
     a fill still occurs when there are no level decreases.

Pure/mocked fixtures (tmp_path JSONL, fake fetch), no live network/keys/
services, ASCII only, no production edits. Characterization tests for known
gaps: if a future change validates, clamps, or fails closed, update the
affected test to the safe behavior rather than deleting it.
"""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "honest_fill_simulator.py"
_spec = importlib.util.spec_from_file_location("honest_fill_simulator_gap112_16", _TOOL_PATH)
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)

TICKER = "KXBTC15M-26DEC300045-45"  # expiry 1798609500000 (2026-12-30T00:45Z)
BAND = (70.0, 85.0)
TTE_MIN = 120.0


def _write(path, rows):
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return str(path)


def _book_row(ts, bid=70, bsz=5, ask=71, asz=5, ticker=TICKER):
    return {"ticker": ticker, "ts": ts, "yes_bid": bid, "yes_bid_size": bsz,
            "yes_ask": ask, "yes_ask_size": asz}


def _trade_row(ts, price, size, side="yes", ticker=TICKER):
    return {"ticker": ticker, "ts": ts, "price": price, "size": size,
            "side": side}


def _simulate(trades, events=None, **kw):
    events = events if events is not None else [(1000, 70, 5, 71, 5)]
    return H.simulate_entry(TICKER, events, trades, (0, 70, 5, 1000),
                            fetch=lambda t: "yes", **kw)


# --- G1: the 1e11 split is strict at the boundary ---------------------------

@pytest.mark.parametrize("loader", ["book", "trades"])
def test_1e11_split_boundary_is_strict(tmp_path, loader):
    """Gap: ts == 1e11 is treated as SECONDS (x1000) while 1e11+1 is ms, so
    the equality case is off by the whole scale. The 4th pass pinned the
    split, not this boundary."""
    path = tmp_path / ("b.jsonl" if loader == "book" else "t.jsonl")
    if loader == "book":
        _write(path, [_book_row(100000000000), _book_row(100000000001)])
        got = H.load_book(str(path))[TICKER]
        stamps = [e[0] for e in got]
    else:
        _write(path, [_trade_row(100000000000, 70, 5),
                      _trade_row(100000000001, 70, 5)])
        got = H.load_trades(str(path))[TICKER]
        stamps = [e[0] for e in got]
    assert stamps == [100000000001, 100000000000000]


# --- G2: non-numeric bid/ask/size strings crash load_book -------------------

@pytest.mark.parametrize("field", ["yes_bid", "yes_ask", "yes_bid_size"])
def test_load_book_non_numeric_price_or_size_raises_value_error(tmp_path, field):
    """Gap: float() on a non-numeric bid/ask/size string is unguarded, so a
    malformed book line aborts the whole load (the ts crashes were the
    pinned xfail; these are the same class on the price/size fields)."""
    row = _book_row(1000)
    row[field] = "abc"
    path = _write(tmp_path / "b.jsonl", [row])
    with pytest.raises(ValueError):
        H.load_book(path)


# --- G3: nan/inf sizes in attribute_book_decrease ---------------------------

def test_attribute_book_decrease_nan_sizes_produce_nan_queue_and_ahead():
    """Gap: nan old/new sizes are not filtered, so d is nan, the advance is
    nan, and the function returns (nan, nan, "ahead") instead of behind."""
    q_after, advance, note = H.attribute_book_decrease(
        5, float("nan"), 5, 1.0, 1.0)
    assert math.isnan(q_after) and math.isnan(advance) and note == "ahead"


def test_attribute_book_decrease_infinite_old_size_advances_inf():
    """Gap: an infinite old size yields advance inf and q_after floored to
    0.0 with note "ahead"; no isfinite guard on the sizes."""
    q_after, advance, note = H.attribute_book_decrease(
        5, float("inf"), 5, 1.0, 1.0)
    assert q_after == 0.0
    assert advance == float("inf")
    assert note == "ahead"


# --- G4: nan/inf order_size silently never fills ----------------------------

@pytest.mark.parametrize("order_size", [float("nan"), float("inf")])
def test_simulate_entry_non_finite_order_size_never_fills(order_size):
    """Gap: nan/inf order size is not validated; vol > q+inf / q+nan is
    False, so the order never fills even with a 100-lot print, while 0 and
    negative sizes fill (pinned earlier)."""
    r = _simulate([(1500, 70, 100)], order_size=order_size)
    assert r["filled"] is False
    assert r["consumed_at_fill"] == pytest.approx(100.0)


# --- G5: non-finite ack is unvalidated; the ack boundary is inclusive -------

def test_simulate_entry_nan_ack_behaves_as_zero_ack():
    """Gap: ack_ms nan passes straight into t_enter, so no print is gated
    and the order fills as if the ack were 0; inf instead never fills."""
    assert _simulate([(1500, 70, 100)], ack_ms=float("nan"))["filled"] is True
    assert _simulate([(1500, 70, 100)], ack_ms=float("inf"))["filled"] is False


def test_simulate_entry_ack_boundary_is_inclusive_at_t0_plus_ack():
    """Boundary: a print exactly at t0+ack (1020) is consumed and fills, one
    ms before (1019) is not - the gate is strict < on t_enter."""
    assert _simulate([(1020, 70, 100)], ack_ms=20)["filled"] is True
    assert _simulate([(1019, 70, 100)], ack_ms=20)["filled"] is False


# --- G6: out-of-range trade prices are not validated -------------------------

def test_load_trades_negative_yes_equivalent_from_no_print_above_100_fills(tmp_path):
    """Gap: load_trades maps a "no" print at 150 to yes-equivalent -50
    (no [0, 100] validation); that negative price consumes the queue and
    fills the order at the limit."""
    p = _write(tmp_path / "t.jsonl", [_trade_row(1500, 150, 100, side="no")])
    trades = H.load_trades(p)[TICKER]
    assert trades == [(1500000, -50.0, 100.0)]
    r = H.simulate_entry(TICKER, [(1000, 70, 5, 71, 5)], trades,
                         (0, 70, 5, 1000), fetch=lambda t: "yes")
    assert r["filled"] is True
    assert r["fill_price_c"] == 70.0
    assert r["consumed_at_fill"] == pytest.approx(30.0)


# --- G7: calibration_table silently drops malformed filled rows --------------

def test_calibration_table_drops_nan_queue_and_missing_timestamps_silently():
    """Gap: a nan queue_ahead removes its row from by_queue_ahead (the map
    can come back empty) and filled rows with fill_ts_ms/entry_ts_ms None
    are absent from by_time_in_book, with no guard or warning."""
    nan_row = {"queue_ahead": float("nan"), "filled": True,
               "expiry_pnl_c": 1.0, "fill_ts_ms": 2000, "entry_ts_ms": 1000,
               "ack_ms": 0, "result": "yes"}
    no_fill_ts = {"queue_ahead": 5, "filled": True, "expiry_pnl_c": 1.0,
                  "fill_ts_ms": None, "entry_ts_ms": 1000, "ack_ms": 0,
                  "result": "yes"}
    no_entry_ts = {"queue_ahead": 5, "filled": True, "expiry_pnl_c": 2.0,
                   "fill_ts_ms": 2000, "entry_ts_ms": None, "ack_ms": 0,
                   "result": "yes"}
    good = {"queue_ahead": 5, "filled": True, "expiry_pnl_c": 3.0,
            "fill_ts_ms": 2000, "entry_ts_ms": 1000, "ack_ms": 0,
            "result": "no"}

    cal = H.calibration_table([nan_row, no_fill_ts, no_entry_ts, good])
    # The nan row is silently dropped from the queue bucket: only the three
    # queue_ahead==5 rows bucket there.
    assert cal["by_queue_ahead"] == {"1-10": {
        "n": 3, "fills": 3, "fill_rate": 1.0, "mean_pnl_c": 2.0, "pnl_n": 3}}
    # ...but it is NOT dropped from the time bucket (it has valid timestamps),
    # so the two malformed-timestamp rows are the only ones absent: total 2.
    time_buckets = cal["by_time_in_book"]
    assert sum(b["n"] for b in time_buckets.values()) == 2
    assert time_buckets["under10s"]["n"] == 2
    assert time_buckets["under10s"]["mean_pnl_c"] == 2.0


# --- G8: run(phi=nan) is not clamped to the [0,1] bracket --------------------

def test_run_nan_phi_is_reported_unclamped(tmp_path):
    """Gap: run() clamps phi with min(max(phi,0),1), which propagates nan,
    so summary["phi"] stays nan and violates the documented [0,1] bracket;
    a fill still occurs when there are no level decreases."""
    book = tmp_path / "b.jsonl"
    trades = tmp_path / "t.jsonl"
    _write(book, [_book_row(1000)])
    _write(trades, [_trade_row(1500, 70, 100)])

    rows, summary = H.run([str(book)], [str(trades)], fetch_results=False,
                         phi=float("nan"))

    assert math.isnan(summary["phi"])
    assert summary["fills"] == 1
    assert rows[0]["filled"] is True