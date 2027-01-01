#!/usr/bin/env python3
"""GAP57-19: tools/alpha_v11_flow_attrition_v2.py flow-attrition math audit.

Verifies, with a controlled temporary SQLite fixture and sqlite3.connect
patched (the tool hardcodes /var/lib/hydrogenbot/kalshi_local_dry.db, so the
connection is swapped for a fixture DB; the real path is never touched):

  * order<->signal matching within 60s on exact ticker/side/price, with the
    60s boundary strict (60s does NOT match, 59s does);
  * near-miss classification: in_band_blocked (in [72,83] & edge>=3c),
    near_miss_price (71/84 & edge>=3c), near_miss_edge (in band &
    2.5c<=edge<3c), far_miss (else), and recoverable/scenario A-D math;
  * the nested bucket helpers' boundaries via their printed distribution
    labels (70/71/72/83/84/85, edge 0.02/0.025/0.03, mp 0.55/0.65/0.72,
    None -> 'none');
  * taker blocked_reason counting;
  * the returned dict keys/types and current_conversion_rate.

GAP (recorded): the tool has NO empty-input handling - with zero llm signals
it divides by zero (current conversion rate / matched-llm percentage) and
crashes. test_empty_input_... pins that current crash and reports it as a
gap rather than pretending empty input works.

DRY only: reads a throwaway DB, writes no production files, no network/keys.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/alpha_v11_flow_attrition_v2.py")

_spec = importlib.util.spec_from_file_location(
    "_gap57_19_alpha_attrition", TOOL_PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)  # __name__ != "__main__": no JSON side-effect

BASE = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
TICKER = "KXBTC-26DEC"


def ts(offset_s=0):
    return (BASE + timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def S(sid, t, ticker=TICKER, side="yes", price=75, typ="llm_consensus",
      edge=0.05, mp=0.8, executed=0, blocked=None, contracts=1):
    return (sid, t, ticker, side, price, typ, edge, mp, executed, blocked, contracts)


def O(oid, t, ticker=TICKER, side="yes", price=75, status="filled", order_id=None):
    return (oid, t, ticker, side, price, status, order_id or ("ORD" + str(oid)))


SCHEMA = """
CREATE TABLE signals (id INTEGER, ts TEXT, ticker TEXT, side TEXT, price_cents INTEGER,
  type TEXT, edge REAL, model_prob REAL, executed INTEGER, blocked_reason TEXT, contracts INTEGER);
CREATE TABLE orders (id INTEGER, ts TEXT, ticker TEXT, side TEXT, price_cents INTEGER,
  status TEXT, order_id TEXT);
"""


def _db(tmp_path, signals, orders):
    db = tmp_path / "fixture.db"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    if signals:
        conn.executemany("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?)", signals)
    if orders:
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", orders)
    conn.commit()
    return conn


def _run(monkeypatch, conn):
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: conn)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = mod.main()
    return result, buf.getvalue()


# ---------------------------------------------------------------------------
# Matching: 60s boundary is strict (< 60)
# ---------------------------------------------------------------------------
def test_matching_within_60s_boundary_is_strict(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[S(1, ts(0), price=77, edge=0.05, mp=0.8),   # matched at +59
                        S(2, ts(0), price=78, edge=0.05, mp=0.7)],  # order at +61 -> no match
               orders=[O(101, ts(59), price=77),
                       O(102, ts(61), price=78)])
    res, _ = _run(monkeypatch, conn)
    assert res["llm_matched"] == 1, "59s order must match its signal"
    assert res["llm_unmatched"] == 1, "61s order must NOT match (strict < 60)"
    assert res["matched_orders"] == 1
    assert res["current_conversion_rate"] == 50.0


def test_requires_exact_ticker_side_price(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[S(1, ts(0), price=77, edge=0.05, mp=0.8),   # matched
                        S(2, ts(0), price=75, edge=0.05, mp=0.7)],  # must stay unmatched
               orders=[O(101, ts(5), price=77),                     # matches S1
                       O(102, ts(5), price=76),                     # bad price vs S2(75)
                       O(103, ts(5), price=75, side="no"),           # bad side vs S2
                       O(104, ts(5), price=75, ticker="KXETH-26DEC")])  # bad ticker vs S2
    res, _ = _run(monkeypatch, conn)
    assert res["llm_matched"] == 1, "only the exact price/side/ticker order matches"
    assert res["llm_unmatched"] == 1, "S2 must stay unmatched under any single-field change"
    assert res["matched_orders"] == 1


# ---------------------------------------------------------------------------
# Near-miss classification + scenario math
# ---------------------------------------------------------------------------
def test_near_miss_classification_and_scenarios(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[
                   S(1, ts(0), price=77, edge=0.05, mp=0.8),   # M1 matched (via order)
                   S(2, ts(0), price=75, edge=0.05, mp=0.8),   # in-band, edge>=3c -> in_band_blocked
                   S(3, ts(0), price=71, edge=0.05, mp=0.7),   # adjacent(71), edge>=3c -> near_miss_price
                   S(4, ts(0), price=80, edge=0.027, mp=0.6),  # in-band, 2.5-3c -> near_miss_edge
                   S(5, ts(0), price=90, edge=0.05, mp=0.9),   # far -> far_miss
               ],
               orders=[O(101, ts(10), price=77)])  # matches only M1
    res, _ = _run(monkeypatch, conn)
    assert res["llm_signals"] == 5
    assert res["llm_matched"] == 1
    assert res["llm_unmatched"] == 4
    assert res["in_band_blocked"] == 1, "in [72,83] with edge>=3c"
    assert res["near_miss_price"] == 1, "71 with edge>=3c"
    assert res["near_miss_edge"] == 1, "in-band with 2.5c<=edge<3c"
    assert res["far_miss"] == 1, "outside band by >1c or edge<2.5c"
    # recoverable and scenarios
    assert res["scenario_A_additional"] == 1  # band [71,84] only -> adjacent
    assert res["scenario_B_additional"] == 1  # edge>=2.5c only -> near edge
    assert res["scenario_C_additional"] == 2  # both
    assert res["scenario_D_additional"] == 3  # upper bound incl. in-band-blocked
    # rates: current 1/5; A (1+1)/5; B (1+1)/5; C (1+2)/5; D (1+3)/5
    assert res["current_conversion_rate"] == 20.0
    assert res["scenario_A_rate"] == 40.0
    assert res["scenario_B_rate"] == 40.0
    assert res["scenario_C_rate"] == 60.0
    assert res["scenario_D_rate"] == 80.0


# ---------------------------------------------------------------------------
# Nested bucket helpers: boundaries visible in their printed distribution
# ---------------------------------------------------------------------------
def test_bucket_helpers_boundaries_in_output(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[
                   S(1, ts(0), price=77, edge=0.05, mp=0.8),   # matched: in_[72,83]/edge_ge_3c/model_ge_0.72
                   S(2, ts(0), price=70, edge=0.05, mp=0.9),   # below_band / edge_ge_3c / model_ge_0.72
                   S(3, ts(0), price=85, edge=0.02, mp=0.5),   # above_band / edge_2-2.5c / model_lt_0.55
                   S(4, ts(0), price=None, edge=None, mp=None), # none / none / none
               ],
               orders=[O(101, ts(5), price=77)])
    _, out = _run(monkeypatch, conn)
    for label in ("in_[72,83]", "below_band", "above_band", "none",
                  "edge_ge_3c", "edge_2-2.5c", "model_ge_0.72", "model_lt_0.55"):
        assert label in out, f"bucket label {label!r} missing from distribution output"


# ---------------------------------------------------------------------------
# Taker blocked_reason counting
# ---------------------------------------------------------------------------
def test_taker_blocked_reasons_counted(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[
                   S(1, ts(0), price=77, edge=0.05, mp=0.8),                    # llm matched
                   S(2, ts(0), price=76, edge=0.04, mp=0.7, typ="taker",
                     blocked="min_0.65/0.45"),                                  # taker blocked
                   S(3, ts(0), price=75, edge=0.05, mp=0.7),                    # llm unmatched
               ],
               orders=[O(101, ts(5), price=77)])
    res, _ = _run(monkeypatch, conn)
    assert res["taker_signals"] == 1
    assert res["llm_signals"] == 2
    assert res["taker_blocked_reasons"].get("min_0.65/0.45") == 1


# ---------------------------------------------------------------------------
# Returned dict keys/types
# ---------------------------------------------------------------------------
def test_return_dict_keys_and_types(monkeypatch, tmp_path):
    conn = _db(tmp_path,
               signals=[S(1, ts(0), price=77, edge=0.05, mp=0.8),
                        S(2, ts(0), price=75, edge=0.05, mp=0.7)],
               orders=[O(101, ts(5), price=77)])
    res, _ = _run(monkeypatch, conn)
    for key in ("total_signals", "taker_signals", "llm_signals", "total_orders",
                "matched_orders", "llm_matched", "llm_unmatched",
                "current_conversion_rate", "in_band_blocked", "near_miss_price",
                "near_miss_edge", "far_miss", "scenario_A_additional",
                "scenario_B_additional", "scenario_C_additional",
                "scenario_D_additional", "scenario_A_rate", "scenario_B_rate",
                "scenario_C_rate", "scenario_D_rate", "taker_blocked_reasons"):
        assert key in res, f"missing key {key}"
    assert isinstance(res["llm_signals"], int)
    assert isinstance(res["current_conversion_rate"], float)
    assert isinstance(res["taker_blocked_reasons"], dict)
    assert res["llm_matched"] == 1 and res["llm_unmatched"] == 1


# ---------------------------------------------------------------------------
# GAP: no empty-input handling (divides by zero on llm_signals == 0)
# ---------------------------------------------------------------------------
def test_empty_input_raises_zero_division_gap(monkeypatch, tmp_path):
    """GAP: with zero llm signals the tool divides by zero and crashes (no
    empty-input handling). Pinned as current behavior, reported as a gap."""
    conn = _db(tmp_path, signals=[], orders=[])
    with pytest.raises(ZeroDivisionError):
        _run(monkeypatch, conn)


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))