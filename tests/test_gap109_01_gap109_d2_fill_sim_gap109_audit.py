#!/usr/bin/env python3
"""Gap109-01 third-pass edge audit: tools/edge_search/d2_fill_sim.py.

No existing suite imports this module: a repo-wide grep for "d2_fill_sim" in
tests/ and tools/ only hits the honest_fill_simulator and stat_significance_gate
files, which are different modules. This file therefore pins the edges those
leave open (EP/BVA/error-guessing; empty/null, huge/tiny/negative, off-by-one,
non-finite) and lists what is deliberately out of scope.

G1 load_settlements
  - junk filtering: blank lines, malformed JSON, non-"settlement" records,
    missing/empty ticker, missing/None close_ts, results outside ("yes","no")
  - close_ts seconds -> int(close_ts*1000) ms truncation (off-by-one/rounding)
  - .zst segment streamed through a mocked zstdcat subprocess and merged with
    the .jsonl path
  - empty path list -> {}
G2 stream_events / collect_trades / collect_books
  - ticker filter and [t0_ms, t1_ms] inclusive bounds; malformed lines and
    records missing ts are skipped
  - int() truncation of float ts/price (50.9 -> 50); records missing price/ts
    skipped; empty file -> []
  - negative and huge values pass through (ts -899000, price 10**6, ts 10**15)
  - non-finite price: current behavior is ValueError (nan) / OverflowError (inf)
    from int(); no guard exists (documented, not fixed)
G3 first_fill
  - t0/t1 inclusive, empty list False, payload tuple indexed by predicate
G4 simulate_compounding_curve
  - empty trades+books: 15*2*30 = 900 rows, all n_print/n_cross 0, dd 0, with
    edge_c still computed for BUY/SELL and yes/no results
  - print-line boundaries: a trade at p fills BUY (<=) and SELL (>=); p-1 fills
    BUY only, p+1 fills SELL only
  - cross-line boundaries: book ask <= p for BUY, bid >= p for SELL; the wrong
    side does not cross
  - dd_c is 0 for print-only fills and max(0,-edge_c) for cross fills
  - series is ticker.split("-",1)[0]; a negative window start is still inclusive
G5 aggregate
  - empty rows -> {}
  - per-cell sums; dd_max is a max not a sum; print-only rows are counted in
    n_print but excluded from edge_sum/edge_filled_sum
G6 verdict (BVA)
  - n_cross 19 vs 20 (SUB-N boundary); n_cross 0 with a large edge_sum is still
    SUB-N
  - net 0 / negative FAIL; dd_max 500 PASS vs 501 FAIL; net must be strictly
    positive
G7 main
  - no settlement files -> 0 windows/cells, FAIL exit 1
  - below MIN_SAMPLE_CROSS -> SUB-N exit 1; windows with no trades and no books
    are skipped and not counted
  - 25 windows with a book at ask 80/bid 79 -> PASS exit 0 with 300 PASS /
    150 FAIL / 450 SUB-N cells

Deliberately out of scope: real zstdcat execution (subprocess is mocked), live
file paths/keys, print formatting beyond substrings, and performance.

Pure/mocked fixtures; no live network, keys, or services. DRY-only. ASCII only.
"""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.edge_search import d2_fill_sim as d2


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _write_records(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="ascii")
    return path


def _settle(ticker, close_ts, result):
    return {"record_type": "settlement", "ticker": ticker,
            "result": result, "close_ts": close_ts}


def _book(ticker, ts, ask, bid):
    return {"ticker": ticker, "ts": ts, "yes_ask": ask, "yes_bid": bid}


def _trade(ticker, ts, price):
    return {"ticker": ticker, "ts": ts, "price": price}


def _window(close_ms, result, trades, books, ticker="KXBTC15M-1"):
    rows = []
    d2.simulate(rows, ticker, close_ms, result, trades, books)
    return rows


def _row(rows, side, level, minutes):
    hits = [r for r in rows if r["side"] == side and r["level_c"] == level
            and r["minutes"] == minutes]
    assert len(hits) == 1, (side, level, minutes, len(hits))
    return hits[0]


# ---------------------------------------------------------------------------
# G1 - load_settlements
# ---------------------------------------------------------------------------

def test_load_settlements_skips_junk_and_keeps_valid(tmp_path):
    p = tmp_path / "settlements.jsonl"
    p.write_text(
        "\n".join([
            json.dumps(_settle("KXBTC15M-1", 1700000000.5, "yes")),
            "",
            "not json",
            json.dumps({"record_type": "trade", "ticker": "KXBTC15M-2",
                        "result": "yes", "close_ts": 1700000001}),
            json.dumps(_settle("KXBTC15M-3", 1700000002, "maybe")),
            json.dumps({"record_type": "settlement", "ticker": "",
                        "result": "yes", "close_ts": 1700000003}),
            json.dumps({"record_type": "settlement", "ticker": "KXBTC15M-4",
                        "result": "yes"}),
            json.dumps({"record_type": "settlement", "ticker": "KXBTC15M-5",
                        "result": "yes", "close_ts": None}),
            json.dumps(_settle("KXBTC15M-6", 1700000004, "no")),
        ]) + "\n",
        encoding="ascii",
    )
    assert d2.load_settlements([str(p)]) == {
        "KXBTC15M-1": {1700000000500: "yes"},
        "KXBTC15M-6": {1700000004000: "no"},
    }


def test_load_settlements_close_ts_to_ms_truncates_fraction(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps(_settle("KXBTC15M-1", 1700000000.9876543, "yes")) + "\n",
                 encoding="ascii")
    assert d2.load_settlements([str(p)]) == {"KXBTC15M-1": {1700000000987: "yes"}}


def test_load_settlements_merges_zst_segment_via_mocked_zstdcat(
        tmp_path, monkeypatch):
    jsonl = tmp_path / "a.jsonl"
    jsonl.write_text(json.dumps(_settle("KXBTC15M-1", 1700000000.0, "yes")) + "\n",
                     encoding="ascii")
    zst = tmp_path / "a.jsonl.1.zst"
    calls = []

    class _FakeProc:
        def __init__(self, argv, **kwargs):
            calls.append(argv)
            self.stdout = io.BytesIO(
                (json.dumps(_settle("KXBTC15M-2", 1700000001.0, "no")) + "\n").encode()
            )

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", _FakeProc)
    assert d2.load_settlements([str(jsonl), str(zst)]) == {
        "KXBTC15M-1": {1700000000000: "yes"},
        "KXBTC15M-2": {1700000001000: "no"},
    }
    assert calls == [["zstdcat", str(zst)]]


def test_load_settlements_empty_paths_returns_empty():
    assert dict(d2.load_settlements([])) == {}


# ---------------------------------------------------------------------------
# G2 - stream_events / collect_trades / collect_books
# ---------------------------------------------------------------------------

def test_stream_events_ticker_and_time_bounds_inclusive(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text("\n".join([
        json.dumps(_trade("KXBTC15M-1", 500, 80)),
        json.dumps(_trade("KXBTC15M-1", 400, 80)),
        json.dumps(_trade("KXBTC15M-1", 600, 80)),
        json.dumps(_trade("KXBTC15M-1", 601, 80)),
        json.dumps(_trade("KXBTC15M-2", 550, 80)),
        "not json",
        json.dumps({"ticker": "KXBTC15M-1", "price": 80}),
    ]) + "\n", encoding="ascii")
    got = list(d2.stream_events(str(p), "KXBTC15M-1", 500, 600))
    assert [r["ts"] for r in got] == [500, 600]


def test_collect_trades_truncates_floats_and_skips_missing_fields(tmp_path):
    p = tmp_path / "trades.jsonl"
    p.write_text("\n".join([
        json.dumps(_trade("KXBTC15M-1", 1000.9, 50.9)),
        json.dumps({"ticker": "KXBTC15M-1", "ts": 1100}),
        json.dumps({"ticker": "KXBTC15M-1", "price": 50}),
    ]) + "\n", encoding="ascii")
    assert d2.collect_trades(str(p), "KXBTC15M-1", 0, 2000) == [(1000, 50)]


def test_collect_books_requires_ask_bid_ts(tmp_path):
    p = tmp_path / "books.jsonl"
    p.write_text("\n".join([
        json.dumps(_book("KXBTC15M-1", 1000, 50, 49)),
        json.dumps({"ticker": "KXBTC15M-1", "ts": 1001, "yes_ask": 50}),
        json.dumps({"ticker": "KXBTC15M-1", "yes_bid": 49}),
        json.dumps({"ticker": "KXBTC15M-1", "ts": 1002, "yes_ask": 50}),
    ]) + "\n", encoding="ascii")
    assert d2.collect_books(str(p), "KXBTC15M-1", 0, 2000) == [(1000, 50, 49)]


def test_collect_trades_negative_and_huge_values(tmp_path):
    p = tmp_path / "trades.jsonl"
    p.write_text("\n".join([
        json.dumps(_trade("KXBTC15M-1", -899000, 80)),
        json.dumps(_trade("KXBTC15M-1", 10 ** 15, 10 ** 6)),
    ]) + "\n", encoding="ascii")
    assert d2.collect_trades(
        str(p), "KXBTC15M-1", -10 ** 6, 10 ** 15 + 1
    ) == [(-899000, 80), (10 ** 15, 10 ** 6)]


@pytest.mark.parametrize("price,exc", [
    (float("nan"), ValueError),
    (float("inf"), OverflowError),
])
def test_collect_trades_non_finite_price_current_behavior(tmp_path, price, exc):
    """No guard exists: int() on nan/inf raises (documented, not fixed)."""
    p = tmp_path / "trades.jsonl"
    p.write_text(json.dumps(_trade("KXBTC15M-1", 1000, price)) + "\n",
                 encoding="ascii")
    with pytest.raises(exc):
        d2.collect_trades(str(p), "KXBTC15M-1", 0, 2000)


def test_collect_trades_empty_file_returns_empty(tmp_path):
    p = tmp_path / "trades.jsonl"
    p.write_text("\n", encoding="ascii")
    assert d2.collect_trades(str(p), "KXBTC15M-1", 0, 2000) == []


# ---------------------------------------------------------------------------
# G3 - first_fill
# ---------------------------------------------------------------------------

def test_first_fill_bounds_inclusive_empty_and_payload_index():
    evs = [(0, 50), (100, 60)]
    always = lambda ts, r: True
    assert d2.first_fill(evs, always, 0, 100) is True       # t1 inclusive
    assert d2.first_fill(evs, always, 50, 99) is False      # t1 exclusive (100)
    assert d2.first_fill(evs, always, 101, 200) is False    # t0 skips 0/100
    assert d2.first_fill([], always, 0, 1000) is False
    assert d2.first_fill(evs, lambda ts, r: r[0] <= 55, 0, 100) is True
    assert d2.first_fill(evs, lambda ts, r: r[0] <= 49, 0, 100) is False
    books = [(1000, 50, 49)]  # ts, yes_ask, yes_bid
    assert d2.first_fill(books, lambda ts, r: r[1] >= 49, 0, 2000) is True
    assert d2.first_fill(books, lambda ts, r: r[1] >= 50, 0, 2000) is False


# ---------------------------------------------------------------------------
# G4 - simulate_compounding_curve
# ---------------------------------------------------------------------------

def test_simulate_empty_trades_books_900_rows_zero_fills():
    rows = _window(1700000000000, "no", [], [])
    assert len(rows) == 15 * 2 * 30
    assert len({(r["side"], r["level_c"], r["minutes"]) for r in rows}) == 900
    assert all(r["n_print"] == 0 and r["n_cross"] == 0 and r["dd_c"] == 0
               for r in rows)
    assert _row(rows, "BUY", 70, 15)["edge_c"] == -70   # 0 - 70
    assert _row(rows, "SELL", 99, 15)["edge_c"] == 99    # 99 - 0
    assert _row(rows, "BUY", 99, 15)["edge_c"] == -99


def test_simulate_print_line_fill_boundaries():
    close = 1700000000000
    trades = [(close - 15 * 60000 + 500, 80)]
    rows = _window(close, "yes", trades, [])
    assert _row(rows, "BUY", 80, 15)["n_print"] == 1
    assert _row(rows, "BUY", 79, 15)["n_print"] == 0   # 80 <= 79 false
    assert _row(rows, "SELL", 80, 15)["n_print"] == 1   # 80 >= 80
    assert _row(rows, "SELL", 81, 15)["n_print"] == 0   # 80 >= 81 false
    assert _row(rows, "BUY", 80, 15)["edge_c"] == 20
    assert _row(rows, "SELL", 80, 15)["edge_c"] == -20
    assert _row(rows, "SELL", 80, 15)["dd_c"] == 0      # print-only: no dd


def test_simulate_cross_line_boundaries_use_matching_book_side():
    close = 1700000000000
    books = [(close - 15 * 60000 + 700, 75, 74)]  # ts, yes_ask, yes_bid
    rows = _window(close, "yes", [], books)
    assert _row(rows, "BUY", 75, 15)["n_cross"] == 1    # ask 75 <= 75
    assert _row(rows, "BUY", 74, 15)["n_cross"] == 0    # 75 <= 74 false
    assert _row(rows, "SELL", 74, 15)["n_cross"] == 1   # bid 74 >= 74
    assert _row(rows, "SELL", 75, 15)["n_cross"] == 0   # 74 >= 75 false
    assert _row(rows, "BUY", 75, 15)["n_print"] == 0    # no trades


def test_simulate_dd_zero_for_print_fill_positive_for_cross_fill():
    close = 1700000000000
    print_only = _window(close, "yes", [(close - 15 * 60000 + 100, 95)], [])
    sell = _row(print_only, "SELL", 95, 15)
    assert sell["n_print"] == 1
    assert sell["edge_c"] == -5
    assert sell["dd_c"] == 0
    cross = _window(close, "no", [], [(close - 15 * 60000 + 200, 95, 94)])
    buy = _row(cross, "BUY", 95, 15)
    assert buy["n_cross"] == 1
    assert buy["edge_c"] == -95
    assert buy["dd_c"] == 95


def test_simulate_series_prefix_and_negative_window_start():
    ticker = "KXBTC15M-261230-123456789"
    close = 1000
    rows = _window(close, "yes", [(close - 15 * 60000, 80)], [], ticker=ticker)
    row = _row(rows, "BUY", 80, 15)
    assert row["series"] == "KXBTC15M"
    assert row["n_print"] == 1      # ts == rest_start, inclusive


# ---------------------------------------------------------------------------
# G5 - aggregate
# ---------------------------------------------------------------------------

def test_aggregate_empty_rows_returns_empty():
    assert d2.aggregate([]) == {}


def test_aggregate_sums_cells_dd_max_and_excludes_print_only_from_edge_sum():
    rows = [
        {"series": "KXBTC15M", "side": "BUY", "level_c": 80, "minutes": 15,
         "result": "yes", "n_print": 1, "n_cross": 1, "edge_c": 20, "dd_c": 0},
        {"series": "KXBTC15M", "side": "BUY", "level_c": 80, "minutes": 15,
         "result": "yes", "n_print": 0, "n_cross": 1, "edge_c": -5, "dd_c": 5},
        {"series": "KXBTC15M", "side": "BUY", "level_c": 80, "minutes": 15,
         "result": "yes", "n_print": 1, "n_cross": 0, "edge_c": 999, "dd_c": 0},
    ]
    cell = d2.aggregate(rows)[("KXBTC15M", "BUY", 80, 15)]
    assert cell["n_print"] == 2
    assert cell["n_cross"] == 2
    assert cell["edge_sum"] == 15          # print-only 999 excluded
    assert cell["dd_max"] == 5             # max, not 0+5+0
    assert cell["n_filled_cross"] == 2
    assert cell["edge_filled_sum"] == 15


# ---------------------------------------------------------------------------
# G6 - verdict (BVA)
# ---------------------------------------------------------------------------

def _cell(n_cross, edge_sum, dd_max, n_print=0, n_filled_cross=None,
          edge_filled_sum=None):
    return {"n_print": n_print, "n_cross": n_cross, "edge_sum": edge_sum,
            "dd_max": dd_max,
            "n_filled_cross": n_filled_cross if n_filled_cross is not None else n_cross,
            "edge_filled_sum": edge_filled_sum if edge_filled_sum is not None else edge_sum}


def test_verdict_subn_below_20_cross_fills():
    assert d2.verdict(_cell(19, 10 ** 6, 0)) == "SUB-N"
    assert d2.verdict(_cell(0, 10 ** 6, 0)) == "SUB-N"


def test_verdict_pass_at_20_net_positive_dd_500():
    assert d2.verdict(_cell(20, 1, 500)) == "PASS"


@pytest.mark.parametrize("n_cross,edge_sum,dd_max", [
    (20, 0, 0),
    (20, -1, 0),
    (20, 1, 501),
    (20, 10 ** 9, 10 ** 9),
])
def test_verdict_fail_net_zero_negative_or_dd_over_500(n_cross, edge_sum, dd_max):
    assert d2.verdict(_cell(n_cross, edge_sum, dd_max)) == "FAIL"


# ---------------------------------------------------------------------------
# G7 - main end-to-end (monkeypatched file paths, synthetic fixtures)
# ---------------------------------------------------------------------------

def test_main_no_settlement_files_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(d2, "SETTLEMENT_FILES", [])
    assert d2.main() == 1
    out = capsys.readouterr().out
    assert "windows simulated: 0" in out
    assert "cells total: 0" in out
    assert "D2 VERDICT: FAIL" in out


def test_main_subn_and_skips_windows_without_data(tmp_path, monkeypatch, capsys):
    exp = tmp_path / "exp"
    exp.mkdir()
    settle = _write_records(exp / "settlements.jsonl", [
        _settle("KXBTC15M-1", 1700000000.0, "yes"),
        _settle("KXBTC15M-2", 1700000600.0, "yes"),
        _settle("KXBTC15M-3", 1700001200.0, "yes"),  # no trades/books -> skipped
    ])
    books = _write_records(exp / "books.jsonl", [
        # timestamps are milliseconds: load_settlements converts close_ts seconds
        # to ms, and stream_events filters the book tape in ms
        _book("KXBTC15M-1", 1700000000000 - 300000, 80, 79),
        _book("KXBTC15M-2", 1700000600000 - 300000, 80, 79),
    ])
    trades = exp / "trades.jsonl"
    trades.write_text("", encoding="ascii")
    monkeypatch.setattr(d2, "SETTLEMENT_FILES", [str(settle)])
    monkeypatch.setattr(d2, "BOOK_FILES", {"KXBTC15M": str(books)})
    monkeypatch.setattr(d2, "TRADE_FILES", {"KXBTC15M": str(trades)})
    assert d2.main() == 1
    out = capsys.readouterr().out
    assert "windows simulated: 2" in out   # ticker -3 skipped
    assert "D2 VERDICT: SUB-N" in out
    assert "SUB-N: 900" in out            # every cell < 20 cross fills


def test_main_pass_with_25_windows(tmp_path, monkeypatch, capsys):
    exp = tmp_path / "exp"
    exp.mkdir()
    closes = [1700000000 + i * 600 for i in range(25)]
    settlements = [_settle(f"KXBTC15M-{i}", closes[i], "yes") for i in range(25)]
    # book inside every minute window (m=1 starts 60s before close)
    books = [_book(f"KXBTC15M-{i}", closes[i] * 1000 - 59000, 80, 79)
             for i in range(25)]
    settle = _write_records(exp / "settlements.jsonl", settlements)
    book_path = _write_records(exp / "books.jsonl", books)
    trades = exp / "trades.jsonl"
    trades.write_text("", encoding="ascii")
    monkeypatch.setattr(d2, "SETTLEMENT_FILES", [str(settle)])
    monkeypatch.setattr(d2, "BOOK_FILES", {"KXBTC15M": str(book_path)})
    monkeypatch.setattr(d2, "TRADE_FILES", {"KXBTC15M": str(trades)})
    assert d2.main() == 0
    out = capsys.readouterr().out
    assert "windows simulated: 25" in out
    assert "D2 VERDICT: PASS" in out
    assert "PASS: 300" in out      # BUY 80..99 x 15 minutes
    assert "FAIL: 150" in out      # SELL 70..79 x 15 minutes
    assert "SUB-N: 450" in out     # BUY 70..79 + SELL 80..99 x 15 minutes
