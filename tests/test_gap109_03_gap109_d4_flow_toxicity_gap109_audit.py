#!/usr/bin/env python3
"""GAP109-03 third-pass edge audit: tools/edge_search/d4_flow_toxicity.py.

Coverage map BEFORE writing (no duplicates):
- tests/test_d4_cli_gap7.py covers: constants/fees/thresholds, PRICE_BANDS
  and TIME_BUCKETS structure, price_band happy + far-outside (75/85/95/50/100),
  time_bucket (100/500/1000/-1), signatures of vpin_at/depth_ratio_at/
  realized_vol_cps/microprice_skew/nearest_book_at_or_before, binom_pval_gt50
  (10/10, 5/10, 0/10), load_settlements (empty paths, empty file), main()
  guarded under __main__, and no top-level pytest/network.

OPEN EDGES ADDED HERE ONLY (all new assertions):
1. vpin_at: empty buckets -> 0.0; before the first bucket -> 0.0; ts exactly
   equal to a bucket ts is INCLUSIVE and the latest bucket <= ts wins
   (off-by-one at the bucket boundary).
2. depth_ratio_at: empty books -> 0.5 fallback; before the first book -> 0.5;
   zero/None sizes (total 0) -> 0.5; normal book bid/(bid+ask) with the
   boundary ts inclusive.
3. realized_vol_cps: fewer than two in-window prices -> 0.0; window bounds
   t0 <= ts <= ts_ms inclusive (a trade exactly at t0 and at ts_ms counts,
   just outside does not); lookback 0 or negative -> 0.0; a NaN price
   propagates NaN (recorded GAP, no validation).
4. microprice_skew: fewer than two prices -> 0.0 (a single NaN price still
   0.0 because the guard runs first); known value (last-mean)/n with bounds
   inclusive; constant prices -> 0.0.
5. binom_pval_gt50: n_total == 0 -> 1.0; single trial 0/1 and 1/1 symmetric
   (~0.3173).
6. price_band: integer band edges inclusive (70/80/81/90/91/99), 69/100 None.
7. time_bucket: bucket edges 0/299 early, 300/899 mid, 900/899999 late,
   900000 and 10**9 None (the last bucket's upper bound is exclusive).
8. nearest_book_at_or_before: empty -> None; before the first -> None; exact
   ts inclusive; between -> the earlier book; after the last -> the last.
9. load_settlements: malformed JSON, wrong record_type, missing result,
   result outside yes/no (incl. uppercase), close_ts null, missing ticker are
   skipped; a valid float close_ts is int(close_ts*1000); duplicate
   ticker/close_ts keeps the LAST record. Contract note (GAP, recorded no
   fix): it calls path.endswith(".zst") per argument, so str paths are
   required and a pathlib.Path raises AttributeError - pinned separately.

DRY-only, ASCII, compile-clean. Pure fixtures (SimpleNamespace rows, tmp jsonl),
no live network/keys/services, no production edits.
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

TARGET = Path("/opt/HydrogenBot/tools/edge_search/d4_flow_toxicity.py")


def _load():
    spec = importlib.util.spec_from_file_location("d4_ft_gap109_03", TARGET)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


d4 = _load()


def _bucket(ts, vpin):
    return SimpleNamespace(ts=ts, vpin=vpin)


def _book(ts, bid_size, ask_size, bid=50, ask=55):
    return SimpleNamespace(ts=ts, yes_bid_size=bid_size,
                          yes_ask_size=ask_size, yes_bid=bid, yes_ask=ask)


def _trade(ts, price):
    return SimpleNamespace(ts=ts, price_cents=price)


# ---------------------------------------------------------------------------
# 1. vpin_at: empty / before-first / inclusive boundary
# ---------------------------------------------------------------------------

def test_vpin_at_empty_buckets_returns_zero():
    """No buckets -> the sentinel 0.0, never an IndexError."""
    assert d4.vpin_at([], 1000) == 0.0


def test_vpin_at_before_first_bucket_returns_zero():
    """A ts before every bucket returns 0.0 (best stays at its sentinel)."""
    buckets = [_bucket(1000, 0.10), _bucket(2000, 0.20)]
    assert d4.vpin_at(buckets, 999) == 0.0


def test_vpin_at_boundary_inclusive_and_latest_before():
    """ts equal to a bucket ts is inclusive; between buckets the latest
    bucket <= ts wins; after the last it returns the last value."""
    buckets = [_bucket(1000, 0.10), _bucket(2000, 0.20), _bucket(3000, 0.30)]
    assert d4.vpin_at(buckets, 1500) == 0.10   # between 1000 and 2000
    assert d4.vpin_at(buckets, 2000) == 0.20   # exact boundary inclusive
    assert d4.vpin_at(buckets, 2500) == 0.20
    assert d4.vpin_at(buckets, 3000) == 0.30   # exact last boundary
    assert d4.vpin_at(buckets, 999999) == 0.30  # after last -> last bucket


# ---------------------------------------------------------------------------
# 2. depth_ratio_at: empty / before-first / zero sizes / normal ratio
# ---------------------------------------------------------------------------

def test_depth_ratio_at_empty_books_returns_half():
    """No book -> the 0.5 fallback (not a ZeroDivisionError)."""
    assert d4.depth_ratio_at([], 1000) == 0.5


def test_depth_ratio_at_before_first_book_returns_half():
    """ts before every book -> 0.5 fallback."""
    books = [_book(1000, 30, 70), _book(2000, 40, 60)]
    assert d4.depth_ratio_at(books, 999) == 0.5


def test_depth_ratio_at_zero_or_none_size_returns_half():
    """A book with total size 0 (explicit zeros or None sizes) -> 0.5."""
    assert d4.depth_ratio_at([_book(1000, 0, 0)], 1000) == 0.5
    assert d4.depth_ratio_at([_book(1000, None, None)], 1000) == 0.5


def test_depth_ratio_at_normal_ratio_and_boundary():
    """bid/(bid+ask) for a normal book; ts exactly at the book ts is
    inclusive; before it the fallback 0.5 applies."""
    books = [_book(1000, 30, 70), _book(2000, 10, 90)]
    assert d4.depth_ratio_at(books, 1000) == pytest.approx(0.3)  # boundary inclusive
    assert d4.depth_ratio_at(books, 1500) == pytest.approx(0.3)  # latest <= ts
    assert d4.depth_ratio_at(books, 2000) == pytest.approx(0.1)  # second book
    assert d4.depth_ratio_at(books, 5000) == pytest.approx(0.1)  # after last


# ---------------------------------------------------------------------------
# 3. realized_vol_cps: <2 prices, window bounds, lookback 0/negative, NaN
# ---------------------------------------------------------------------------

def test_realized_vol_cps_fewer_than_two_returns_zero():
    """Zero or one in-window price -> 0.0 (no divide-by-short-series)."""
    assert d4.realized_vol_cps([], 1000000) == 0.0
    assert d4.realized_vol_cps([_trade(1000000, 100)], 1000000) == 0.0


def test_realized_vol_cps_window_bounds_inclusive():
    """Trades exactly at t0 and exactly at ts_ms count; just outside either
    side is excluded. Sum(|moves|)/dt_s with dt_s = lookback."""
    ts_ms = 1000000
    lookback = 30
    t0 = ts_ms - lookback * 1000  # 999970
    trades = [
        _trade(t0 - 1000, 999),      # before window -> excluded
        _trade(t0, 100),             # at t0 -> included
        _trade(t0 + 15000, 101),     # middle -> included
        _trade(ts_ms, 103),          # at ts_ms -> included
        _trade(ts_ms + 1000, 999),   # after window -> excluded
    ]
    # moves 1 + 2 = 3 over dt_s = 30 -> 0.1
    assert d4.realized_vol_cps(trades, ts_ms, lookback_s=lookback) == \
        pytest.approx(0.1)


def test_realized_vol_cps_zero_or_negative_lookback_returns_zero():
    """lookback 0 (window is the single instant) or negative yields <2
    prices -> 0.0."""
    ts_ms = 1000000
    assert d4.realized_vol_cps([_trade(ts_ms, 100)], ts_ms, lookback_s=0) == 0.0
    assert d4.realized_vol_cps(
        [_trade(ts_ms - 5000, 100), _trade(ts_ms, 101)],
        ts_ms, lookback_s=-30) == 0.0


def test_realized_vol_cps_nan_price_propagates_gap():
    """GAP (recorded, no fix): a NaN price is not filtered, so the realized
    vol is NaN instead of a number. A validation guard would be the fix."""
    ts_ms = 1000000
    trades = [_trade(ts_ms - 1000, 100), _trade(ts_ms, float("nan"))]
    result = d4.realized_vol_cps(trades, ts_ms, lookback_s=30)
    assert math.isnan(result)


# ---------------------------------------------------------------------------
# 4. microprice_skew: <2 prices (incl. single NaN), known value, constant
# ---------------------------------------------------------------------------

def test_microprice_skew_fewer_than_two_returns_zero():
    """0 or 1 price -> 0.0; a single NaN price is still 0.0 because the
    length guard runs before the mean (unlike realized_vol_cps)."""
    assert d4.microprice_skew([], 1000000) == 0.0
    assert d4.microprice_skew([_trade(1000000, 100)], 1000000) == 0.0
    assert d4.microprice_skew([_trade(1000000, float("nan"))],
                             1000000) == 0.0


def test_microprice_skew_known_value_and_bounds():
    """(last - mean)/n with the window bounds inclusive."""
    ts_ms = 1000000
    t0 = ts_ms - 30 * 1000
    trades = [
        _trade(t0 - 1000, 50),      # excluded
        _trade(t0, 100),
        _trade(t0 + 15000, 102),
        _trade(ts_ms, 104),         # last
        _trade(ts_ms + 1000, 999),  # excluded
    ]
    # mean of 100,102,104 = 102; (104-102)/3
    assert d4.microprice_skew(trades, ts_ms) == pytest.approx(2 / 3)


def test_microprice_skew_constant_prices_zero():
    """Constant in-window prices -> 0.0."""
    ts_ms = 1000000
    trades = [_trade(ts_ms - 20000, 100), _trade(ts_ms - 10000, 100),
              _trade(ts_ms, 100)]
    assert d4.microprice_skew(trades, ts_ms) == 0.0


# ---------------------------------------------------------------------------
# 5. binom_pval_gt50: zero total and single-trial symmetry
# ---------------------------------------------------------------------------

def test_binom_pval_gt50_zero_total_returns_one():
    """n_total == 0 -> 1.0 (no evidence, p is not 0)."""
    assert d4.binom_pval_gt50(0, 0) == 1.0


def test_binom_pval_gt50_single_trial_symmetric():
    """0/1 and 1/1 are equally extreme and give the same two-sided p."""
    p0 = d4.binom_pval_gt50(0, 1)
    p1 = d4.binom_pval_gt50(1, 1)
    assert p0 == pytest.approx(p1)
    assert 0.30 < p0 < 0.34  # 2*(1-Phi(1)) ~= 0.3173


# ---------------------------------------------------------------------------
# 6. price_band: integer band edges inclusive
# ---------------------------------------------------------------------------

def test_price_band_integer_boundaries_inclusive():
    """Band edges are inclusive on both ends; 69 and 100 fall outside."""
    assert d4.price_band(70) == "70-80c"
    assert d4.price_band(80) == "70-80c"
    assert d4.price_band(81) == "81-90c"
    assert d4.price_band(90) == "81-90c"
    assert d4.price_band(91) == "91-99c"
    assert d4.price_band(99) == "91-99c"
    assert d4.price_band(69) is None
    assert d4.price_band(100) is None


# ---------------------------------------------------------------------------
# 7. time_bucket: bucket edges (last upper bound exclusive)
# ---------------------------------------------------------------------------

def test_time_bucket_boundary_edges():
    """0/299 early, 300/899 mid, 900/899999 late; 900000 and beyond None
    because the last bucket's hi is exclusive."""
    assert d4.time_bucket(0) == "early"
    assert d4.time_bucket(299) == "early"
    assert d4.time_bucket(300) == "mid"
    assert d4.time_bucket(899) == "mid"
    assert d4.time_bucket(900) == "late"
    assert d4.time_bucket(899999) == "late"
    assert d4.time_bucket(900000) is None
    assert d4.time_bucket(10 ** 9) is None


# ---------------------------------------------------------------------------
# 8. nearest_book_at_or_before: empty / before-first / inclusive / between /
# after-last
# ---------------------------------------------------------------------------

def test_nearest_book_empty_returns_none():
    assert d4.nearest_book_at_or_before([], 1000) is None


def test_nearest_book_before_first_none_and_exact_boundary_inclusive():
    books = [_book(1000, 10, 90), _book(2000, 20, 80)]
    assert d4.nearest_book_at_or_before(books, 999) is None
    assert d4.nearest_book_at_or_before(books, 1000) is books[0]  # inclusive


def test_nearest_book_between_and_after_last():
    books = [_book(1000, 10, 90), _book(2000, 20, 80)]
    assert d4.nearest_book_at_or_before(books, 1500) is books[0]
    assert d4.nearest_book_at_or_before(books, 2000) is books[1]
    assert d4.nearest_book_at_or_before(books, 5000) is books[1]


# ---------------------------------------------------------------------------
# 9. load_settlements: filtering / float close_ts / duplicate last-wins
# ---------------------------------------------------------------------------

def _write_jsonl(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_load_settlements_filters_bad_lines_and_parses_close_ts(tmp_path):
    """Malformed JSON, wrong record_type, missing result, result outside
    yes/no (incl. uppercase), null close_ts and missing ticker are skipped;
    a valid float close_ts becomes int(close_ts*1000)."""
    p = tmp_path / "sett.jsonl"
    _write_jsonl(p, [
        '{"record_type":"settlement","ticker":"T1","result":"yes","close_ts":1700000000.5}',
        '{not json',
        '{"record_type":"trade","ticker":"TX","result":"yes","close_ts":1}',
        '{"record_type":"settlement","ticker":"T2","close_ts":2}',
        '{"record_type":"settlement","ticker":"T3","result":"maybe","close_ts":3}',
        '{"record_type":"settlement","ticker":"T4","result":"yes","close_ts":null}',
        '{"record_type":"settlement","result":"yes","close_ts":4}',
        '{"record_type":"settlement","ticker":"T5","result":"YES","close_ts":5}',
        '{"record_type":"settlement","ticker":"T6","result":"no","close_ts":6}',
        '',
    ])
    out = d4.load_settlements([str(p)])
    assert dict(out) == {
        "T1": {1700000000500: "yes"},
        "T6": {6000: "no"},
    }


def test_load_settlements_duplicate_last_wins(tmp_path):
    """A repeated ticker/close_ts keeps the LAST record (dict overwrite)."""
    p = tmp_path / "dup.jsonl"
    _write_jsonl(p, [
        '{"record_type":"settlement","ticker":"D1","result":"yes","close_ts":100}',
        '{"record_type":"settlement","ticker":"D1","result":"no","close_ts":100}',
    ])
    out = d4.load_settlements([str(p)])
    assert out["D1"][100000] == "no"


def test_load_settlements_pathlib_path_raises_recorded_gap(tmp_path):
    """GAP (recorded, no production fix): load_settlements calls
    path.endswith('.zst') on each argument, so a pathlib.Path raises
    AttributeError instead of being accepted. The tool only ever passes
    strings (SETTLEMENT_FILES); the contract is str paths."""
    p = tmp_path / "x.jsonl"
    p.write_text('{"record_type":"settlement","ticker":"X","result":"yes","close_ts":1}\n',
                 encoding="utf-8")
    with pytest.raises(AttributeError):
        d4.load_settlements([p])