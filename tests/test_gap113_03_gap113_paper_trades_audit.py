#!/usr/bin/env python3
"""GAP113-03 DRY-only DEEP edge audit: scripts/paper_trades.py (310 lines).

Locked path: tests/test_gap113_03_gap113_paper_trades_audit.py

This is a third-pass audit. It must find NEW edges, not restate the second
pass. What the earlier suites already pin and this file does NOT restate:
- test_paper_trades.py / test_gap61_13: minutes_elapsed basic/full/half,
  load_index_ticks basic/empty/no-asset, index_spot_at basic/tolerance/empty,
  maker_fill basic equality/no-fill, simulate maker mode, taker win/loss,
  unsettled unrealized, unaffordable/halted drops, daily-ladder exclusion,
  fractional sizing, index-priced entry, rows without index coverage.
- test_gap102_20: minutes_elapsed zero/full/7.5/5.5/-1, load_index_ticks
  groups/missing asset/empty/sorts, index_spot_at exact/before/after/
  outside-tol/missing asset/default/empty dict/empty array, row_fair
  feed/no-index-price, row_ts parse/unix/microseconds, quote missing
  bid/ask/mid/venue/None/zero-mid, MAX_SPREAD constant, main validation.
- test_gap105_13 (second pass, the thorough one): MAX_SPREAD 0.08/0.0801
  equality, minute banker's .5 boundaries (9.5/10.5/11.5/12.5), maker_fill
  1e-7 tolerance / no-quote skip / equal-timestamp, row_ts/entry_row malformed
  ts ValueError, minutes_elapsed non-numeric ValueError + numeric-string
  coercion, load_index_ticks JSONDecodeError/KeyError/ValueError, quote numeric
  strings, settle_api (4 tests), main defaults/CLI/settle-none/ledger/malformed
  input/missing index file, single-trade days 0/daily 0.0, index_spot_at tie
  picks earlier tick, and THREE module gaps pinned as xfail(strict=False) and
  NOT fixed: last row without a venue quote crashes simulate with TypeError,
  a NaN fair passes the entry gate and books a trade, and a NaN bid with a
  finite ask is accepted as a book.

NEW EDGES ADDED HERE ONLY (all verified against the real module):
1. minutes_elapsed half-even at 13.5 -> 2 (round(1.5)) and 14.5 -> 0
   (round(0.5)); the second pass pinned 9.5/10.5/11.5/12.5 but not these two.
2. index_spot_at: an EMPTY list for the requested asset is falsy, so the
   `ticks.get(asset) or ticks.get("default")` fall-through silently returns
   the DEFAULT bucket price (misattribution) -- an asset key present but empty
   is indistinguishable from missing. The earlier suites cover an empty dict
   and a missing asset, not the empty-list-with-default-present aliasing.
3. row_fair in INDEX mode raises KeyError when the row lacks "strike",
   "sigma_min" or "minutes_left" (direct indexing); in feed mode (index=None)
   it returns early and does not raise. The crash is index-mode-only; no
   earlier suite passes a partial row with an index.
4. entry_row accepts a CROSSED book (ask < bid): the spread filter is
   `ask - bid > MAX_SPREAD`, so a negative spread passes and the crossed book
   can be selected as the entry. The earlier suites pin a WIDE spread reject
   and the constant, never a crossed book (no abs(), no crossed guard).
5. simulate with empty rows: trades [], entries 0, dropped 0, settled 0,
   wins 0, win_rate None (not 0.0), days_observed 0.0, daily_rate 0.0,
   balance unchanged, max_drawdown 0.0, halted False -- a new aggregation/
   reporting edge (win_rate null on zero settled trades).
6. entry_row band equality: a row whose ask*100 equals band_lo or band_hi is
   ACCEPTED (inclusive <=); one cent outside each side is rejected. The second
   pass pinned MAX_SPREAD/minute equality but not band equality.
7. entry_row gate equality: (fair - ask) * 100 == gate is ACCEPTED (the skip
   is a strict <), one cent below is rejected. New EP boundary.

DRY-only, ASCII, compile-clean. Pure/mocked fixtures (local cfg()/row()
helpers mirroring the module schema), no live network/keys/services, no
production edits, no real secrets read.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import datetime, timedelta, timezone

import pytest

import scripts.paper_trades as pt

T0 = datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
EV = "KXBTC15M-26NOV220000"


def cfg(**over):
    base = dict(mode="taker", venue="kalshi", balance=100.0, pct=0.08,
                band_lo=85.0, band_hi=99.0, min_m=3, max_m=5, gate=3.0,
                maker_offset=0.01, dd_halt=0.25)
    base.update(over)
    return argparse.Namespace(**base)


def row(off=0, bid=0.89, ask=0.90, fair=0.94, ml=11.0, event=EV, **extra):
    r = {"ts": (T0 + timedelta(seconds=off)).isoformat(),
         "asset": "BTC", "event": event, "slug": "",
         "minutes_left": ml, "strike": 60000.0, "fair": fair,
         "sigma_min": 0.0004, "spot": 60000.0}
    mid = ((bid + ask) / 2.0
           if math.isfinite(bid) and math.isfinite(ask) else 0.895)
    r.update({"kalshi_bid": bid, "kalshi_ask": ask, "kalshi": mid})
    r.update(extra)
    return r


# ---------------------------------------------------------------------------
# 1. minutes_elapsed half-even at 13.5 / 14.5 (new rounding cases)
# ---------------------------------------------------------------------------

def test_minutes_elapsed_half_even_13_5_and_14_5():
    """15-13.5=1.5 rounds to 2 and 15-14.5=0.5 rounds to 0 under Python's
    half-even rule; the second pass pinned 9.5/10.5/11.5/12.5 but not these."""
    assert pt.minutes_elapsed(13.5) == 2   # round(1.5) == 2 (even)
    assert pt.minutes_elapsed(14.5) == 0   # round(0.5) == 0 (even)
    assert pt.minutes_elapsed(15.0) == 0   # exact zero (context)
    assert pt.minutes_elapsed(0.0) == 15   # exact full (context)


# ---------------------------------------------------------------------------
# 2. index_spot_at empty asset list falls through to the default bucket
# ---------------------------------------------------------------------------

def test_index_spot_at_empty_asset_falls_through_to_default():
    """An empty list for the requested asset is falsy, so the `or` fall-through
    returns the DEFAULT bucket price (misattribution); an empty dict or a
    missing asset returns None (pinned elsewhere). The aliasing itself is new."""
    ticks = {"BTC": [], "default": [(0.0, 999.0)]}
    assert pt.index_spot_at(ticks, "BTC", 0.0) == 999.0
    # a non-empty asset list still wins over the default bucket
    ticks2 = {"BTC": [(0.0, 100.0)], "default": [(0.0, 999.0)]}
    assert pt.index_spot_at(ticks2, "BTC", 0.0) == 100.0
    # missing asset (no key at all) falls back to default too, same rule
    assert pt.index_spot_at({"default": [(0.0, 999.0)]}, "ETH", 0.0) == 999.0


# ---------------------------------------------------------------------------
# 3. row_fair index-mode KeyError on partial rows (feed mode is safe)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("missing", ["strike", "sigma_min", "minutes_left"])
def test_row_fair_index_mode_missing_key_raises(missing):
    """row_fair indexes strike/sigma_min/minutes_left directly, so with an
    index loaded a partial row raises KeyError; with index=None it returns
    early and does not. The crash is index-mode-only (new)."""
    r = row(0, fair=0.94)
    r.pop(missing)
    ticks = {"BTC": [(pt.row_ts(r), 60000.0)]}
    assert pt.row_fair(r, None) == (0.94, "feed")  # feed mode returns early
    with pytest.raises(KeyError):
        pt.row_fair(r, ticks)


# ---------------------------------------------------------------------------
# 4. entry_row accepts a crossed book (ask < bid) - negative spread passes
# ---------------------------------------------------------------------------

def test_entry_row_crossed_book_accepted():
    """ask 0.88 < bid 0.95 is a crossed book; the spread filter only rejects
    ask-bid > MAX_SPREAD, so the negative spread passes and the row is
    selected as the entry. The suites pin a WIDE-spread reject, never a
    crossed book (no abs(), no crossed guard) - new characterization."""
    crossed = row(0, bid=0.95, ask=0.88, fair=0.95, ml=11.0)
    assert crossed["kalshi_ask"] - crossed["kalshi_bid"] < 0
    assert pt.entry_row([crossed], cfg()) is crossed


# ---------------------------------------------------------------------------
# 5. simulate empty rows: win_rate None (not 0.0) and zeroed aggregates
# ---------------------------------------------------------------------------

def test_simulate_empty_rows_summary():
    """No rows -> empty trades, entries 0, win_rate None (JSON null, not
    0.0), days_observed/daily_rate 0.0, balance unchanged, max_drawdown 0.0,
    halted False. New aggregation edge; the suites never call simulate with
    an empty row list."""
    out = pt.simulate([], cfg(balance=100.0), lambda ev: {"result": "yes"})
    s = out["summary"]
    assert out["trades"] == []
    assert s["entries"] == 0 and s["trades"] == 0
    assert s["dropped_unaffordable_or_halted"] == 0
    assert s["settled"] == 0 and s["wins"] == 0
    assert s["win_rate"] is None
    assert s["realized_pnl"] == 0.0 and s["unrealized_pnl"] == 0.0
    assert s["balance"] == 100.0
    assert s["max_drawdown"] == 0.0 and s["halted"] is False
    assert s["days_observed"] == 0.0 and s["daily_rate"] == 0.0


# ---------------------------------------------------------------------------
# 6. entry_row band equality (inclusive) and one-cent-outside rejection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ask,lo,hi,expected", [
    (0.87, 0.87 * 100.0, 99.0, True),    # at band_lo exactly
    (0.97, 85.0, 0.97 * 100.0, True),    # at band_hi exactly
    (0.8699, 0.87 * 100.0, 99.0, False), # one cent below band_lo
    (0.9701, 85.0, 0.97 * 100.0, False), # one cent above band_hi
])
def test_entry_row_band_inclusive_boundaries(ask, lo, hi, expected):
    """ask*100 == band_lo/band_hi is accepted (inclusive <=); one cent outside
    is rejected. The second pass pinned MAX_SPREAD/minute equality but not
    band equality (new EP boundary). Gate is kept satisfied so the band is
    the binding filter."""
    r = row(0, bid=ask - 0.01, ask=ask, fair=ask + 0.02, ml=11.0)
    got = pt.entry_row([r], cfg(band_lo=lo, band_hi=hi, gate=0.0))
    assert (got is r) is expected


# ---------------------------------------------------------------------------
# 7. entry_row gate equality (strict < skip) and one-cent-below rejection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ask,fair,gate,expected", [
    (0.50, 0.75, 25.0, True),    # (0.75-0.50)*100 == 25.0 exactly
    (0.50, 0.74, 25.0, False),   # one cent below gate
])
def test_entry_row_gate_inclusive_boundary(ask, fair, gate, expected):
    """(fair - ask) * 100 < gate skips, so an edge exactly at the gate passes
    and one cent below is rejected. New EP boundary (the second pass did not
    pin the gate edge). Band is wide so the gate is the binding filter."""
    r = row(0, bid=ask - 0.01, ask=ask, fair=fair, ml=11.0)
    got = pt.entry_row([r], cfg(band_lo=0.0, band_hi=100.0, gate=gate))
    assert (got is r) is expected