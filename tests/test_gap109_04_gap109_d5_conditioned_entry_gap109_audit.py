#!/usr/bin/env python3
"""GAP109-04: D5 conditioned-entry third-pass edge audit.

DRY-only, pure/mocked fixtures: every test builds throwaway JSONL in tmp_path
or calls the pure helpers in-process. No live network, keys, services, or
production edits; tools/edge_search/d5_conditioned_entry.py is tracked in HEAD
and is not modified.

EXISTING COVERAGE (not duplicated): tests/test_d5_index_gap5.py and
tests/test_d5_perf_gap7.py pin the constants, price_band(75)/time_bucket(60,
300, 1000) basics, nearest_book empty/at_or_before, binom basic + 10/10 and
6/10, realized_vol/momentum positivity/determinism/timing, and the
load_settlements/collect_books skip cases (non-settlement, invalid result,
ticker filter). The xfails/limits there do not cover the boundaries below.

EDGES THIS FILE FILLS (all measured first against the real module):
  1. price_band band edges are inclusive on BOTH ends (70, 80, 81, 90, 91, 99
     map) while 80.0001/90.0001/99.0001/100/69.999/0/-1/inf/-inf/nan -> None.
  2. time_bucket is half-open: 0/299.999 early, 300/899.999 mid, 900/899999.999
     late, but 900000 and anything above (1e18) or negative -> None. The
     900000 exclusive top is an off-by-one boundary.
  3. binom_pval_gt50: (0,0) -> 1.0; (5,10) -> 1.0; the two-sided abs(z) makes
     (0,10) exactly equal (10,10); an invalid n_mark > n_total (11,10) is not
     rejected and returns a tiny p, and negative counts behave like 0.
  4. realized_vol_cps/momentum_cps: <2 prices -> 0.0; the lookback window is
     inclusive at both ends (a trade at exactly t0/ts counts) and excludes
     t0-1ms / ts+1; lookback_s=0 divides by max(1,0)=1 so a same-timestamp
     move is reported per second (5.0), not ZeroDivisionError.
  5. nearest_book_at_or_before: exact ts included, only-future -> None, and an
     unsorted list returns None (it stops at the first book after ts) because
     the helper trusts sorted input.
  6. collect_books/collect_trades: out-of-window and other-ticker records
     skipped, missing fields skipped, bad JSON skipped, ts bounds inclusive,
     numeric strings coerced, float book prices truncated by int(); a non-dict
     JSON line raises AttributeError and a float-string price raises ValueError
     (both current behavior, pinned as characterization, not contracts).
  7. load_settlements: a duplicate (ticker, close_ts) keeps the LAST record,
     a float close_ts is truncated to int(close_ts*1000), malformed lines and
     rows missing close_ts are skipped.
  8. main() end-to-end with synthetic settlements/books/trades: PASS (10 trades,
     9/10 cross, 90% > 50%, positive edge -> rc 0), FAIL (25 trades, negative
     edge -> rc 1), SUB-N (0 trades -> rc 1). Note the collectors are called
     with the FULL settlement ticker while the files are keyed by series, so the
     fixtures must carry the full ticker in the book/trade records.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tools.edge_search.d5_conditioned_entry as d5
from tools.edge_search.d5_conditioned_entry import (
    binom_pval_gt50,
    collect_books,
    collect_trades,
    load_settlements,
    main,
    momentum_cps,
    nearest_book_at_or_before,
    price_band,
    realized_vol_cps,
    time_bucket,
)

CLOSE_SEC = 1700000000
CLOSE_MS = CLOSE_SEC * 1000
T = CLOSE_MS - 800000
FULL = "KXBTC15M-1"


def _write(path, lines):
    path.write_text("\n".join(lines) + ("\n" if lines else ""))
    return str(path)


def _record(**kwargs):
    return json.dumps(kwargs)


# --- 1/2. band and time-bucket boundaries ----------------------------------


@pytest.mark.parametrize("p,label", [
    (70, "70-80c"), (80, "70-80c"), (81, "81-90c"), (90, "81-90c"),
    (91, "91-99c"), (99, "91-99c"),
])
def test_price_band_boundaries_are_inclusive(p, label):
    assert price_band(p) == label


@pytest.mark.parametrize("p", [
    69.999, 80.0001, 90.0001, 99.0001, 100, 0, -1,
    float("inf"), float("-inf"), float("nan"),
])
def test_price_band_out_of_band_and_non_finite_is_none(p):
    assert price_band(p) is None


@pytest.mark.parametrize("secs,label", [
    (0, "early"), (299.999, "early"), (300, "mid"), (899.999, "mid"),
    (900, "late"), (899999.999, "late"),
])
def test_time_bucket_boundaries_are_half_open(secs, label):
    assert time_bucket(secs) == label


@pytest.mark.parametrize("secs", [-0.1, 900000, 900000.0001, 1e18])
def test_time_bucket_outside_range_is_none(secs):
    assert time_bucket(secs) is None


# --- 3. binomial edge cases ------------------------------------------------


def test_binom_pval_gt50_zero_total_and_no_mark():
    assert binom_pval_gt50(0, 0) == 1.0
    assert binom_pval_gt50(5, 10) == 1.0


def test_binom_pval_gt50_two_sided_abs_makes_zero_and_all_equal():
    assert binom_pval_gt50(0, 10) == pytest.approx(binom_pval_gt50(10, 10))
    assert binom_pval_gt50(0, 10) < 0.05


def test_binom_pval_gt50_invalid_mark_not_rejected():
    # n_mark > n_total is not validated; abs(z) still returns a tiny p.
    p = binom_pval_gt50(11, 10)
    assert isinstance(p, float) and p >= 0.0 and p < 1e-3


@pytest.mark.parametrize("n_mark,n_total", [(1, 0), (5, 0), (-1, 0)])
def test_binom_pval_gt50_zero_total_returns_one(n_mark, n_total):
    # A zero denominator is degenerate; the helper returns 1.0 rather than
    # raising. Clean boundary, not a production contract.
    assert binom_pval_gt50(n_mark, n_total) == 1.0


# --- 4/5. vol/momentum windows and order ------------------------------------


def test_realized_vol_cps_degenerate_and_window_boundaries():
    assert realized_vol_cps([], T) == 0.0
    assert realized_vol_cps([(T, 50, "YES")], T) == 0.0
    # t0 and ts are inclusive: two prices 30s apart give 5/30.
    assert realized_vol_cps([(T - 30000, 50, "YES"), (T, 55, "YES")],
                           T) == pytest.approx(5 / 30)
    # t0-1ms and ts+1ms fall outside the window and leave one price -> 0.0.
    assert realized_vol_cps([(T - 30001, 50, "YES"), (T, 55, "YES")],
                           T) == 0.0
    assert realized_vol_cps([(T - 20000, 50, "YES"), (T + 1, 55, "YES")],
                           T) == 0.0
    # lookback_s=0: t0 == ts, dt = max(1, 0) = 1, so the same-timestamp
    # move is reported per second instead of dividing by zero.
    assert realized_vol_cps([(T, 50, "YES"), (T, 55, "YES")], T,
                            lookback_s=0) == pytest.approx(5.0)


def test_momentum_cps_degenerate_boundary_and_unsorted_order():
    assert momentum_cps([], T) == 0.0
    assert momentum_cps([(T, 50, "YES")], T) == 0.0
    assert momentum_cps([(T - 60000, 50, "YES"), (T, 55, "YES")],
                        T) == pytest.approx(5 / 60)
    assert momentum_cps([(T - 60001, 50, "YES"), (T, 55, "YES")],
                        T) == 0.0
    assert momentum_cps([(T - 60000, 55, "YES"), (T, 50, "YES")],
                        T) == pytest.approx(-5 / 60)
    # No sort: the list order decides first/last, so unsorted input flips sign.
    assert momentum_cps([(T, 55, "YES"), (T - 60000, 50, "YES")],
                        T) == pytest.approx(-5 / 60)
    assert momentum_cps([(T, 50, "YES"), (T, 55, "YES")], T,
                        lookback_s=0) == pytest.approx(5.0)


def test_nearest_book_at_or_before_boundaries_and_unsorted_order():
    assert nearest_book_at_or_before([], T) is None
    assert nearest_book_at_or_before([(T, 95, 94)], T) == (T, 95, 94)
    assert nearest_book_at_or_before([(T - 1000, 95, 94)], T) == (T - 1000, 95, 94)
    assert nearest_book_at_or_before([(T + 1000, 95, 94)], T) is None
    # Stops at the first book after ts, so an unsorted list yields None
    # rather than the maximum timestamp <= ts.
    assert nearest_book_at_or_before(
        [(T + 1000, 99, 98), (T - 1000, 95, 94)], T) is None


# --- 6. collectors ----------------------------------------------------------


def test_collect_books_filters_truncates_and_bounds(tmp_path):
    books = _write(tmp_path / "books.jsonl", [
        _record(ticker="KXBTC15M", ts=T, yes_ask=95.7, yes_bid=94.2),
        _record(ticker="KXBTC15M", ts=T - 1, yes_ask=1, yes_bid=0),
        _record(ticker="KXBTC15M", ts=T + 100, yes_ask=1, yes_bid=0),
        _record(ticker="KXBTC15M", ts=T + 2, yes_ask=2, yes_bid=1),
        _record(ticker="KXBTC15M", ts=T + 3),                       # no bid
        _record(ticker="KXETH15M", ts=T + 4, yes_ask=1, yes_bid=0),  # other ticker
        "not json",
    ])
    assert collect_books(books, "KXBTC15M", T, T + 2) == [(T, 95, 94),
                                                        (T + 2, 2, 1)]


def test_collect_books_non_dict_line_raises_attributeerror(tmp_path):
    # Current behavior: a JSON array line reaches rec.get and raises.
    books = _write(tmp_path / "books.jsonl", ["[]"])
    with pytest.raises(AttributeError):
        collect_books(books, "KXBTC15M", 0, 10**9)


def test_collect_trades_filters_coerces_and_bounds(tmp_path):
    trades = _write(tmp_path / "trades.jsonl", [
        _record(ticker="KXBTC15M", ts=T, price=95, side="YES"),
        _record(ticker="KXBTC15M", ts=T + 2, price="97", side="NO"),
        _record(ticker="KXBTC15M", ts=T + 3, price=97, side="YES"),
        _record(ticker="KXBTC15M", ts=T - 1, price=97, side="YES"),
        _record(ticker="KXETH15M", ts=T + 2, price=1, side="YES"),
        _record(ticker="KXBTC15M", ts=T + 4),                       # no price/side
        _record(ticker="KXBTC15M", ts=T + 5, price=97),             # no side
        _record(ticker="KXBTC15M", price=97, side="YES"),           # no ts
        "not json",
    ])
    assert collect_trades(trades, "KXBTC15M", T, T + 2) == [
        (T, 95, "YES"), (T + 2, 97, "NO")]


def test_collect_trades_non_dict_line_raises_attributeerror(tmp_path):
    trades = _write(tmp_path / "trades.jsonl", ["[]"])
    with pytest.raises(AttributeError):
        collect_trades(trades, "KXBTC15M", 0, 10**9)


def test_collect_books_and_trades_missing_ts_are_skipped(tmp_path):
    # A record with no ts key is skipped rather than raising; the collectors
    # need both a timestamp and the price fields.
    books = _write(tmp_path / "books_nots.jsonl", [
        _record(ticker="KXBTC15M", yes_ask=95, yes_bid=94)])
    trades = _write(tmp_path / "trades_nots.jsonl", [
        _record(ticker="KXBTC15M", price=95, side="YES")])
    assert collect_books(books, "KXBTC15M", 0, 10**18) == []
    assert collect_trades(trades, "KXBTC15M", 0, 10**18) == []


def test_collectors_numeric_string_ts_raises_typeerror_characterization(tmp_path):
    # Characterization only: production feeds carry int milliseconds. A
    # numeric-string ts raises TypeError in the window comparison; pinning it
    # means a future fix changes this test deliberately.
    books = _write(tmp_path / "books_strts.jsonl", [
        _record(ticker="KXBTC15M", ts="1700000000000",
                yes_ask=95, yes_bid=94)])
    trades = _write(tmp_path / "trades_strts.jsonl", [
        _record(ticker="KXBTC15M", ts="1700000000000", price=95, side="YES")])
    with pytest.raises(TypeError):
        collect_books(books, "KXBTC15M",
                      1700000000000 - 1000, 1700000000000 + 1000)
    with pytest.raises(TypeError):
        collect_trades(trades, "KXBTC15M",
                       1700000000000 - 1000, 1700000000000 + 1000)


def test_collect_trades_float_string_price_raises_valueerror(tmp_path):
    trades = _write(tmp_path / "trades.jsonl", [
        _record(ticker="KXBTC15M", ts=T, price="97.7", side="YES")])
    with pytest.raises(ValueError):
        collect_trades(trades, "KXBTC15M", T - 1000, T + 1000)


# --- 7. settlements duplicate/last-wins --------------------------------------


def test_load_settlements_duplicate_close_last_wins_and_malformed_skipped(
        tmp_path):
    path = _write(tmp_path / "sett.jsonl", [
        _record(record_type="settlement", ticker="KXBTC15M-1",
                result="yes", close_ts=1000.5),
        _record(record_type="settlement", ticker="KXBTC15M-1",
                result="no", close_ts=1000.5),      # duplicate: last wins
        "not json",
        _record(record_type="settlement", ticker="KXBTC15M-2",
                result="yes"),                      # missing close_ts
        _record(record_type="settlement", ticker="", result="yes",
                close_ts=3000),                     # empty ticker
    ])
    assert dict(load_settlements([path])) == {"KXBTC15M-1": {1000500: "no"}}


# --- 8. main() end-to-end ----------------------------------------------------


def _build_case(tmp_path, result, price, n):
    """Synthetic 15-min window; book/trade records carry the FULL ticker."""
    settle = tmp_path / "sett.jsonl"
    books = tmp_path / "books.jsonl"
    trades = tmp_path / "trades.jsonl"
    settle.write_text(_record(record_type="settlement", ticker=FULL,
                             result=result, close_ts=CLOSE_SEC) + "\n")
    trade_lines = [_record(ticker=FULL, ts=T + i * 30, price=price,
                          side="YES") for i in range(n)]
    trades.write_text("\n".join(trade_lines) + ("\n" if trade_lines else ""))
    book_lines = [_record(ticker=FULL, ts=T - 100, yes_ask=price,
                         yes_bid=price - 1)]
    for i in range(n):
        book_lines.append(_record(ticker=FULL, ts=T + i * 30,
                                 yes_ask=price - 5, yes_bid=price - 6))
    books.write_text("\n".join(book_lines) + "\n")
    return settle, books, trades


def _run_main(tmp_path, monkeypatch, result, price, n):
    settle, books, trades = _build_case(tmp_path, result, price, n)
    monkeypatch.setattr(d5, "SETTLEMENT_FILES", [str(settle)])
    monkeypatch.setattr(d5, "BOOK_FILES", {"KXBTC15M": str(books)})
    monkeypatch.setattr(d5, "TRADE_FILES", {"KXBTC15M": str(trades)})
    return main()


def test_main_pass_end_to_end(tmp_path, monkeypatch, capsys):
    rc = _run_main(tmp_path, monkeypatch, "yes", 95, 10)
    out = capsys.readouterr().out
    assert rc == 0
    assert "D5 VERDICT: PASS" in out
    assert "total trades: 10" in out
    assert "total markout cross: 9 (90.0%)" in out
    assert "PASS regimes: 1" in out


def test_main_fail_end_to_end(tmp_path, monkeypatch, capsys):
    rc = _run_main(tmp_path, monkeypatch, "no", 75, 25)
    out = capsys.readouterr().out
    assert rc == 1
    assert "D5 VERDICT: FAIL" in out
    assert "total trades: 25" in out
    assert "PASS regimes: 0" in out


def test_main_subn_end_to_end(tmp_path, monkeypatch, capsys):
    rc = _run_main(tmp_path, monkeypatch, "yes", 95, 0)
    out = capsys.readouterr().out
    assert rc == 1
    assert "D5 VERDICT: SUB-N" in out
    assert "total trades: 0" in out