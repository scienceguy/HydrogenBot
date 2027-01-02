"""GAP107-STALL2: regression tests for the _fetch_klines_paginated reverse
pagination stall-guard fix.

THE BUG (Nu finding, evt_20270102T015353_621f590b6b1f; related fix 16d49397):
the shared helper's stall guard was `if cursor <= previous: break`. In a
REVERSE walk the cursor is supposed to DECREASE, so `cursor <= previous` was
true after the very first page and reverse pagination was capped at one page.
The guard is now direction-aware: reverse progresses on a decreasing cursor
(break when cursor >= previous), forward on an increasing one (break when
cursor <= previous).

These tests drive the SHARED helper _fetch_klines_paginated directly with a
mocked transport (no live network/keys/services). They fail on the old guard
(the reverse multi-page test saw 1 call instead of 3+) and pass with the fix.

Covers:
  R1 reverse multi-page walk: 3+ pages, strictly decreasing cursors,
     oldest-first output, NOT capped at one page (the regression).
  R2 reverse true-stall: a page that does not advance stops (no infinite loop).
  R3 forward-pagination regression: forward multi-page still walks fully.
  R4 empty page terminates (no infinite loop), reverse and forward.
  R5 reverse single short page terminates and returns what it has.

Pure/mocked fixtures. Production source is the only file edited (the guard);
no other source changes. ASCII only.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import binance_feed as bf  # noqa: E402


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


def _row(ts, c=100.0):
    # [ts, open, high, low, close, volume] - the helper only indexes row[0]
    return [ts, c - 1.0, c + 1.0, c - 2.0, c, 1.0]


def _rev_page(series, cursor, limit):
    """Newest-first page of rows with ts < cursor (OKX 'before' semantics)."""
    rows = [r for r in series if int(r[0]) < cursor]
    rows = sorted(rows, key=lambda r: -int(r[0]))
    return rows[:limit]


def _fwd_page(series, cursor, limit, end_ms):
    """Ascending page of rows with cursor <= ts <= end_ms (Binance 'startTime'
    is inclusive; the helper advances to last+1, so no overlap)."""
    rows = [r for r in series if int(r[0]) >= cursor and int(r[0]) <= end_ms]
    rows = sorted(rows, key=lambda r: int(r[0]))
    return rows[:limit]


def _install_reverse_fake(monkeypatch, series, limit, stuck=False):
    calls = []

    def get(url, params=None, timeout=None, **kw):
        cursor = int((params or {}).get("before", 0))
        calls.append(cursor)
        if stuck:
            # always the same newest page: the cursor cannot advance backward
            return _FakeResp(_rev_page(series, 10 ** 9, limit))
        return _FakeResp(_rev_page(series, cursor, limit))

    monkeypatch.setattr(bf._session, "get", get)
    return calls


def _install_forward_fake(monkeypatch, series, limit, end_ms, empty_after=None):
    calls = []

    def get(url, params=None, timeout=None, **kw):
        cursor = int((params or {}).get("startTime", 0))
        calls.append(cursor)
        if empty_after is not None and len(calls) > empty_after:
            return _FakeResp([])
        return _FakeResp(_fwd_page(series, cursor, limit, end_ms))

    monkeypatch.setattr(bf._session, "get", get)
    return calls


SERIES10 = [_row(ts) for ts in range(1000, 1010)]  # ts 1000..1009, ascending


# --- R1: reverse multi-page walk (THE REGRESSION) -----------------------------

def test_reverse_multi_page_walks_past_one_page(monkeypatch):
    """Old guard capped reverse at 1 page; the fix walks 3+ pages."""
    limit = 3
    calls = _install_reverse_fake(monkeypatch, SERIES10, limit)

    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"before": c, "limit": limit},
        0, 2000, 5, limit, reverse_results=True,
    )

    assert out is not None
    # THE REGRESSION: old code returned after 1 page (len(calls) == 1).
    assert len(calls) > 2, f"reverse walk capped early at {len(calls)} page(s)"
    # strictly decreasing cursors (walking backward)
    assert all(a > b for a, b in zip(calls, calls[1:])), calls
    # oldest-first output, ascending, and more than one page worth of rows
    ts = [int(k[0]) for k in out]
    assert ts == sorted(ts)
    assert len(out) > limit


def test_reverse_multi_page_oldest_is_series_minimum(monkeypatch):
    """The walk reaches the oldest candles (not just the newest page)."""
    limit = 3
    _install_reverse_fake(monkeypatch, SERIES10, limit)
    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"before": c, "limit": limit},
        0, 2000, 5, limit, reverse_results=True,
    )
    assert out is not None
    # the inclusive-of-earliest behavior: the walk must reach near ts 1000
    assert min(int(k[0]) for k in out) <= 1001


# --- R2: reverse true-stall terminates (no infinite loop) ----------------------

def test_reverse_true_stall_stops_early(monkeypatch):
    """A page that does not advance backward must stop, not spin."""
    limit = 3
    calls = _install_reverse_fake(monkeypatch, SERIES10, limit, stuck=True)

    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"before": c, "limit": limit},
        0, 2000, 5, limit, reverse_results=True,
    )

    assert out is not None
    # stops within a couple of requests instead of looping forever
    assert len(calls) <= 3, f"true stall did not stop: {len(calls)} calls"


# --- R3: forward-pagination regression ----------------------------------------

def test_forward_multi_page_still_walks_fully(monkeypatch):
    """Forward pagination is unchanged: multi-page, ascending, full coverage."""
    limit = 3
    calls = _install_forward_fake(monkeypatch, SERIES10, limit, end_ms=2000)

    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"startTime": c, "endTime": e, "limit": limit},
        999, 2000, 5, limit, False, forward=True,
    )

    assert out is not None
    assert len(calls) > 1, f"forward walk did not paginate: {len(calls)} call(s)"
    ts = [int(k[0]) for k in out]
    assert ts == sorted(ts)
    assert ts[0] == 1000          # first candle included
    assert ts[-1] == 1009         # last candle included (full coverage)
    assert ts == list(range(1000, 1010))


# --- R4: empty page terminates (no infinite loop), both directions -------------

def test_reverse_empty_first_page_terminates(monkeypatch):
    calls = []

    def get(url, params=None, timeout=None, **kw):
        calls.append(1)
        return _FakeResp([])       # empty page -> break immediately

    monkeypatch.setattr(bf._session, "get", get)
    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"before": c, "limit": 3},
        0, 2000, 5, 3, reverse_results=True,
    )
    assert out == [] or out is None
    assert len(calls) == 1        # stopped on the empty page, no loop


def test_forward_empty_page_terminates(monkeypatch):
    calls = _install_forward_fake(monkeypatch, SERIES10, 3, 2000, empty_after=0)

    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"startTime": c, "endTime": e, "limit": 3},
        999, 2000, 5, 3, False, forward=True,
    )
    assert out == [] or out is None
    assert len(calls) == 1


# --- R5: reverse single short page terminates ----------------------------------

def test_reverse_single_short_page_terminates(monkeypatch):
    """A reverse first page shorter than the limit stops with its rows."""
    limit = 100
    short = [_row(ts) for ts in range(1000, 1003)]   # 3 rows < limit

    def get(url, params=None, timeout=None, **kw):
        # newest-first per page (the helper reverses each page)
        return _FakeResp(list(reversed(short)))

    monkeypatch.setattr(bf._session, "get", get)
    out = bf._fetch_klines_paginated(
        "u", lambda c, s, e: {"before": c, "limit": limit},
        0, 2000, 5, limit, reverse_results=True,
    )
    assert out is not None
    assert len(out) == 3
    assert [int(k[0]) for k in out] == [1000, 1001, 1002]