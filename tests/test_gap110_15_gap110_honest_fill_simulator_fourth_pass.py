#!/usr/bin/env python3
"""GAP110-15 fourth-pass edge audit of tools/honest_fill_simulator.py.

The simulator already had ~168 tests across seven files (GAP39-20, GAP52-10,
GAP100-17, GAP109-01, the calibration file and the phi-bracket file), which
pinned the happy paths and the main bracket edges. This pass targets only what
those suites leave open: off-by-one boundaries, non-finite/negative/huge input,
empty/null/zero cases, unguarded conversions, and CLI error handling.

Probe-confirmed defects are pinned with strict xfail so a fix turns into an
xpass alarm: the loaders crash on string/NaN/inf ts, find_entry raises on a
None depth, attribute_book_decrease lets nan phi through unclamped, and main
crashes with ValueError on a malformed --band instead of exiting 2.

Everything here is DRY/mocked: tmp_path JSONL fixtures, fake fetch callables,
no network, no keys, no live services. ASCII only. No production edits.

Filled gaps (not covered by the earlier passes):
  * load_book/load_trades ts normalization: seconds->ms and millis passthrough,
    the 1e11 split, string/NaN/inf ts crashes (xfail), non-dict/junk lines,
    missing files, null bid/ask rows, the bid_l1/ask_l1/bid_s1/ask_s1 aliases,
    and the docstring/behavior mismatch (null-bid rows are skipped, though the
    module docstring says they stay in the series).
  * load_trades side mapping (yes/no/uppercase, no = 100 - price in cents),
    zero/negative sizes passed through unvalidated, missing size/side dropped.
  * find_entry EP: band lo/hi inclusive and just-outside excluded, tte_min
    exactly-equal included vs 1ms below excluded, negative tte_min, reversed
    band -> None, zero/negative/None depth, invalid ticker, empty events.
  * attribute_book_decrease: phi inf clamp, nan phi (xfail), q_ahead 0 with a
    positive advance (queue floored, advance still reported), D==P and D<P
    behind, size increase behind, phi=0 bit-identical.
  * simulate_entry: order_size 0 and negative quirks (both fill), negative
    ack (fills before t0), unparseable ticker (tte None but still fills and
    pays), post-expiry prints ignored, fill_class unknown with no post-fill
    book, the exact %gs horizon keys (1s/5s/30s/60s), no-fetch leaves result
    and expiry_pnl None while markouts populate.
  * calibration_table bucket edges: 10s/60s/600s land in the lower bucket
    (inclusive upper bounds, first match wins) while 11/61/601 move up;
    queue 10/11/50/51 split exactly; pnl_n < n when a fill has no payout;
    win_rate counts a None result as a non-win.
  * fill_asymmetry: None results excluded from both sides, negative asymmetry
    allowed, None when either side lacks a known outcome.
  * run: empty inputs summary (fill_rate None, phi clamped to 1.0), a fixture
    with fetch_results=False fills but leaves result/expiry_pnl None (proves
    no network), order_size 0 pass-through, markets_scanned/entries/fills.
  * main: missing book/trade files exit 0 with an empty summary and write the
    --json file; malformed --band raises ValueError (xfail) instead of exit 2;
    "70 - 85" spaces are accepted.
  * _iter_rows: multiple paths, a missing path skipped, and a glob string
    read in sorted order.
"""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "honest_fill_simulator.py"
_spec = __import__("importlib.util").util.spec_from_file_location(
    "honest_fill_simulator", _TOOL_PATH)
H = __import__("importlib.util").util.module_from_spec(_spec)
_spec.loader.exec_module(H)

TICKER = "KXBTC15M-26DEC300045-45"
EXPIRY_MS = 1798609500000  # 2026-12-30T00:45:00Z for TICKER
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


def _entry(idx=0, limit=70, q0=5, t0=1000):
    return (idx, limit, q0, t0)


# --- loaders: ts normalization, aliases, junk, crashes ----------------------


def test_load_book_normalizes_seconds_and_millis_and_keeps_null_ask(tmp_path):
    """Seconds are converted to ms, millis pass through, the 1e11 split holds,
    and a row with a null ask is kept with ask=None (it can still be a bid)."""
    p = _write(tmp_path / "b.jsonl", [
        _book_row(1700000000, 50, 5, 51, 4),               # seconds
        _book_row(1700000000000, 52, 6, None, None),        # millis, null ask
        _book_row(1700000001, 49, 3, 50, 2),                # seconds
    ])
    book = H.load_book(p)
    assert book[TICKER] == [
        (1700000000000, 50.0, 5.0, 51.0, 4.0),
        (1700000000000, 52.0, 6.0, None, None),
        (1700000001000, 49.0, 3.0, 50.0, 2.0),
    ]
    # the two rows that normalize to the same ms keep file order, then sort by ts
    assert [e[0] for e in book[TICKER]] == sorted(e[0] for e in book[TICKER])


def test_load_book_uses_aliases_and_skips_null_bid_junk_and_missing(tmp_path):
    """bid_l1/ask_l1/bid_s1/ask_s1 are the fallback names; null bid/bsz rows
    are skipped (GAP: the module docstring says they stay in the series); junk
    lines and non-dict rows are skipped; a missing file yields {}."""
    p = _write(tmp_path / "b.jsonl", [
        {"ticker": TICKER, "ts": 1700000000, "bid_l1": 45, "bid_s1": 7,
         "ask_l1": 46, "ask_s1": 8},
        {"ticker": TICKER, "ts": 1700000001, "yes_bid": None,
         "yes_bid_size": None},
        "not json",
        [1, 2, 3],
        {"ticker": None, "ts": 1700000002, "yes_bid": 1, "yes_bid_size": 1},
    ])
    assert H.load_book(p) == {TICKER: [(1700000000000, 45.0, 7.0, 46.0, 8.0)]}
    assert H.load_book(str(tmp_path / "nope.jsonl")) == {}


@pytest.mark.xfail(strict=True, reason=(
    "GAP: load_book raises TypeError/ValueError/OverflowError on a string/NaN/"
    "inf ts instead of skipping the row. Desired: skip the bad row and keep "
    "the valid rows. Probe-confirmed: TypeError '>' not supported between "
    "str and float; ValueError cannot convert float NaN to integer."))
def test_load_book_crashing_ts_types_are_unguarded(tmp_path):
    """GAP (probe-confirmed, strict xfail): a string/NaN/inf ts raises instead
    of skipping the row. Desired contract: the row is skipped and the valid
    rows of the file still load."""
    p = _write(tmp_path / "b.jsonl", [
        _book_row(1700000000, 50, 5, 51, 4),
        {"ticker": TICKER, "ts": "not-a-time", "yes_bid": 55,
         "yes_bid_size": 5},
    ])
    book = H.load_book(p)  # currently TypeError
    assert book[TICKER][0][1] == 50.0  # the valid row survives


def test_load_trades_maps_sides_in_cents_and_passes_sizes_through(tmp_path):
    """yes price is used as-is and no becomes 100-price (both cents); uppercase
    side works; zero and negative sizes are passed through unvalidated (GAP:
    no size validation); missing side/size/price are dropped; missing file {}."""
    p = _write(tmp_path / "t.jsonl", [
        _trade_row(1700000000, 62, 3, "yes"),
        _trade_row(1700000001, 38, 2, "no"),
        _trade_row(1700000002, 70, 1, "YES"),
        _trade_row(1700000003, 50, 0, "yes"),
        _trade_row(1700000004, 50, -1, "yes"),
        {"ticker": TICKER, "ts": 1700000005, "price": 50, "side": "yes"},
        {"ticker": TICKER, "ts": 1700000006, "size": 1, "side": "yes"},
    ])
    assert H.load_trades(p)[TICKER] == [
        (1700000000000, 62.0, 3.0),
        (1700000001000, 62.0, 2.0),   # no 38 -> 100-38
        (1700000002000, 70.0, 1.0),
        (1700000003000, 50.0, 0.0),
        (1700000004000, 50.0, -1.0),
    ]
    assert H.load_trades(str(tmp_path / "nope.jsonl")) == {}


@pytest.mark.xfail(strict=True, reason=(
    "GAP: load_trades raises ValueError on a NaN ts instead of skipping the "
    "row. Desired: skip the bad row and keep the valid rows. "
    "Probe-confirmed: ValueError cannot convert float NaN to integer."))
def test_load_trades_crashing_ts_types_are_unguarded(tmp_path):
    """GAP (probe-confirmed, strict xfail): string/NaN/inf ts raise in
    load_trades too. Desired: skip the row and keep the valid ones."""
    p = _write(tmp_path / "t.jsonl", [
        _trade_row(1700000000, 62, 3),
        {"ticker": TICKER, "ts": float("nan"), "price": 62, "size": 1,
         "side": "yes"},
    ])
    trades = H.load_trades(p)  # currently ValueError
    assert trades[TICKER][0][1] == 62.0


def test_iter_rows_multiple_paths_missing_and_glob(tmp_path):
    """_iter_rows concatenates paths in sorted order, skips a missing path,
    and expands a glob string; it yields raw lines (newline-terminated)."""
    a = _write(tmp_path / "b.jsonl", [_book_row(1), _book_row(2)])
    c = _write(tmp_path / "a.jsonl", [_book_row(3)])
    missing = str(tmp_path / "nope.jsonl")
    lines = [ln for ln in H._iter_rows([c, a, missing])]
    assert len(lines) == 3
    assert [json.loads(ln)["ts"] for ln in lines] == [3, 1, 2]  # sorted paths
    globbed = [json.loads(ln)["ts"] for ln in H._iter_rows(str(tmp_path / "*.jsonl"))]
    assert globbed == [3, 1, 2]  # sorted by path: a.jsonl (ts 3) before b.jsonl


# --- find_entry boundaries -------------------------------------------------


def test_find_entry_band_bounds_are_inclusive_and_outside_excluded():
    """lo/hi are inclusive; 85.0001 and 69.999 are out of band; the first
    qualifying row wins."""
    ev = [(1000, 69.999, 5, 70, 5), (2000, 70, 5, 71, 5),
          (3000, 85, 5, 86, 5), (4000, 85.0001, 5, 86, 5)]
    assert H.find_entry(ev, TICKER, band=BAND, tte_min=0) == (1, 70, 5, 2000)


def test_find_entry_tte_min_boundary_is_exclusive_at_one_ms():
    """tte >= tte_min qualifies: exactly 120s qualifies, 119.999s does not."""
    exact = EXPIRY_MS - 120000
    just_under = EXPIRY_MS - 119999  # 119.999s, one ms below the boundary
    assert H.find_entry([(exact, 70, 5, 71, 5)], TICKER,
                        band=BAND, tte_min=TTE_MIN) == (0, 70, 5, exact)
    assert H.find_entry([(just_under, 70, 5, 71, 5)], TICKER,
                        band=BAND, tte_min=TTE_MIN) is None


def test_find_entry_negative_tte_reversed_band_and_bad_ticker():
    """A negative tte_min accepts anything in band; a reversed band (lo>hi)
    matches nothing; an unparseable ticker or empty events give None."""
    ev = [(1000, 75, 5, 76, 5)]
    assert H.find_entry(ev, TICKER, band=BAND, tte_min=-5) == (0, 75, 5, 1000)
    assert H.find_entry(ev, TICKER, band=(85, 70), tte_min=0) is None
    assert H.find_entry(ev, "BADTICKER", band=BAND, tte_min=0) is None
    assert H.find_entry([], TICKER, band=BAND, tte_min=0) is None


def test_find_entry_zero_or_negative_depth_no_fill():
    """bsz <= 0 means no recorded queue depth -> no entry."""
    assert H.find_entry([(1000, 70, 0, 71, 5)], TICKER, tte_min=0) is None
    assert H.find_entry([(1000, 70, -1, 71, 5)], TICKER, tte_min=0) is None


@pytest.mark.xfail(strict=True, reason=(
    "GAP: find_entry raises TypeError when the recorded bid size is None "
    "instead of treating it as no data. Desired: skip that row. "
    "Probe-confirmed: TypeError '<=' not supported between NoneType and int."))
def test_find_entry_none_depth_treated_as_no_data():
    assert H.find_entry([(1000, 70, None, 71, 5)], TICKER, tte_min=0) is None


# --- attribute_book_decrease bracket --------------------------------------


def test_attribute_book_decrease_phi_clamp_and_zero_identity():
    """phi is clamped to [0,1] (inf -> 1, -1/0 -> 0); phi=0 is bit-identical
    to no bracket; D==P and D<P never advance; an increase never advances."""
    assert H.attribute_book_decrease(10, 10, 4, 0, phi=float("inf"))[1] == 6.0
    assert H.attribute_book_decrease(10, 10, 4, 0, phi=-1) == (10, 0.0, "behind")
    assert H.attribute_book_decrease(7, 10, 4, 0, phi=0.0) == (7, 0.0, "behind")
    assert H.attribute_book_decrease(10, 10, 4, 6, phi=1) == (10, 0.0, "behind")
    assert H.attribute_book_decrease(10, 10, 4, 100, phi=1) == (10, 0.0, "behind")
    assert H.attribute_book_decrease(10, 4, 10, 0, phi=1) == (10, 0.0, "behind")


@pytest.mark.xfail(strict=True, reason=(
    "GAP: attribute_book_decrease does not clamp nan phi (min(max(nan,0),1) "
    "is nan because nan is first), so it returns nan instead of the "
    "conservative phi=0. Desired: treat nan as 0. "
    "Probe-confirmed: (nan, nan, 'ahead')."))
def test_attribute_book_decrease_q0_advance_and_nan_phi_gap():
    """q_ahead 0 with a positive advance floors the queue at 0 but still reports
    the advance (documented quirk). GAP (probe-confirmed, strict xfail): nan phi
    is not clamped and propagates nan; desired is the conservative phi=0."""
    assert H.attribute_book_decrease(0, 10, 4, 0, phi=1) == (0.0, 6.0, "ahead")
    bad = H.attribute_book_decrease(10, 10, 4, 0, phi=float("nan"))
    assert bad[0] == 10 and bad[1] == 0.0 and bad[2] == "behind"


# --- simulate_entry edge cases --------------------------------------------


def test_simulate_entry_zero_and_negative_order_size_quirks():
    """Both order_size 0 and -5 still fill: the volume test is
    vol > q_eff + order_size and consumed is min(vol, q0+size). Quirks pinned
    as-is (no validation of a non-positive order size)."""
    ev = [(1000, 70, 5, 71, 5), (2000, 70, 5, 71, 5)]
    zero = H.simulate_entry(TICKER, ev, [(1500, 70, 100)], _entry(),
                           order_size=0, fetch=None)
    neg = H.simulate_entry(TICKER, ev, [(1500, 70, 100)], _entry(),
                           order_size=-5, fetch=None)
    assert (zero["filled"], zero["consumed_at_fill"]) == (True, 5.0)
    assert (neg["filled"], neg["consumed_at_fill"]) == (True, 0.0)


def test_simulate_entry_negative_ack_fills_before_t0():
    """ack_ms=-1000 moves t_enter before t0; the row still records the negative
    ack and fills at the first print after it. Quirk pinned as-is."""
    ev = [(1000, 70, 5, 71, 5), (2000, 70, 5, 71, 5)]
    r = H.simulate_entry(TICKER, ev, [(1500, 70, 100)], _entry(t0=1000),
                         ack_ms=-1000, fetch=None)
    assert r["ack_ms"] == -1000.0
    assert r["filled"] is True and r["fill_ts_ms"] == 1500


def test_simulate_entry_unparseable_ticker_fills_and_pays_without_expiry():
    """GAP: simulate_entry does not validate the ticker the way find_entry does;
    an unparseable ticker yields tte_at_entry_s None but still fills and applies
    the fetched payout. Pinned as-is."""
    r = H.simulate_entry("BADTICKER", [(1000, 70, 5, 71, 5), (2000, 70, 5, 71, 5)],
                         [(1500, 70, 100)], _entry(), fetch=lambda t: "yes")
    assert r["tte_at_entry_s"] is None
    assert r["filled"] is True and r["result"] == "yes"
    assert r["expiry_pnl_c"] == 30.0  # 100 - 70


def test_simulate_entry_post_expiry_prints_are_ignored():
    """A print at/after expiry never fills; a print before expiry does. The
    default is hold-to-expiry: later prints are not our order."""
    pre = EXPIRY_MS - 60000
    ev = [(pre, 70, 5, 71, 5), (EXPIRY_MS - 1000, 70, 5, 71, 5)]
    only_late = H.simulate_entry(
        TICKER, ev, [(EXPIRY_MS + 5000, 70, 1000)], _entry(t0=pre), fetch=None)
    assert only_late["filled"] is False
    assert only_late["consumed_at_fill"] == 0.0
    early = H.simulate_entry(
        TICKER, ev, [(pre + 1000, 70, 100)], _entry(t0=pre), fetch=None)
    assert early["filled"] is True and early["fill_ts_ms"] == pre + 1000


def test_simulate_entry_unknown_fill_class_and_horizon_keys():
    """With no book row at/after fill+1s the class is unknown and every
    markout/ref is None; horizon keys use the %gs form (1s/5s/30s/60s)."""
    r = H.simulate_entry(TICKER, [(1000, 70, 5, 71, 5)],
                        [(1500, 70, 100)], _entry(), fetch=None)
    assert r["fill_class"] == "unknown"
    for h in ("1s", "5s", "30s", "60s"):
        assert r["mid_markout_%s_c" % h] is None
        assert r["micro_ref_%s_c" % h] is None
    assert r["result"] is None and r["expiry_pnl_c"] is None  # no fetch
    # with a post-fill book the 1s markout populates and the class is noise
    r2 = H.simulate_entry(
        TICKER, [(1000, 70, 5, 71, 5), (3000, 70, 5, 71, 5)],
        [(1500, 70, 100)], _entry(), fetch=None)
    assert r2["fill_class"] == "noise"
    assert r2["mid_markout_1s_c"] == 0.0  # mid 70.5 - fill 70
    assert r2["mid_ref_1s_c"] == 70.5


def test_run_empty_summary_phi_clamp_and_fixture_without_network(tmp_path):
    """Empty inputs give a zeroed summary with fill_rate None; phi is clamped
    in run(); with fetch_results=False a real fixture still fills but leaves
    result/expiry_pnl None (no network call)."""
    _, summ = H.run([], [], fetch_results=False, phi=5)
    assert summ["markets_scanned"] == 0
    assert summ["entries_simulated"] == 0
    assert summ["fills"] == 0
    assert summ["fill_rate"] is None
    assert summ["phi"] == 1.0

    bp = _write(tmp_path / "b.jsonl", [_book_row(1700000000, 75, 5, 76, 5)])
    tp = _write(tmp_path / "t.jsonl", [_trade_row(1700000001, 75, 100)])
    rows, summ2 = H.run([bp], [tp], fetch_results=False)
    assert summ2["entries_simulated"] == 1
    assert summ2["fills"] == 1
    assert summ2["fill_rate"] == 1.0
    assert rows[0]["filled"] is True
    assert rows[0]["result"] is None and rows[0]["expiry_pnl_c"] is None


def test_main_missing_files_exit0_and_json_output(tmp_path):
    """Missing book/trade files are not an error: exit 0 with an empty summary,
    and --json writes {summary, rows} with zero entries."""
    outj = tmp_path / "out.json"
    rc = H.main(["--book", str(tmp_path / "nope.jsonl"),
                 "--trades", str(tmp_path / "nope2.jsonl"),
                 "--no-network", "--json", str(outj)])
    assert rc == 0
    assert outj.exists()
    payload = json.loads(outj.read_text())
    assert sorted(payload) == ["rows", "summary"]
    assert payload["summary"]["entries_simulated"] == 0
    assert payload["summary"]["fill_rate"] is None
    assert payload["rows"] == []


@pytest.mark.xfail(strict=True, reason=(
    "GAP: malformed --band raises ValueError instead of exiting 2; desired is "
    "an argparse-style error (SystemExit 2) for non-numeric/one/three-part "
    "bands. Probe-confirmed: 'abc' -> ValueError, '70' -> unpack ValueError, "
    "'70-85-90' -> too-many-values ValueError."))
@pytest.mark.parametrize("band", ["abc", "70", "70-85-90"])
def test_main_malformed_band_exits_2(band):
    rc = H.main(["--band", band, "--book", "/nonexistent.jsonl",
                 "--trades", "/nonexistent.jsonl", "--no-network"])
    assert rc == 2


def test_main_band_spaces_accepted():
    """'70 - 85' is stripped and accepted (exit 0 on empty inputs)."""
    assert H.main(["--band", "70 - 85", "--book", "/nonexistent.jsonl",
                   "--trades", "/nonexistent.jsonl",
                   "--no-network"]) == 0


def _calib_row(queue, fill_ts, result, pnl, entry_ts=0, ack_ms=0):
    return {"queue_ahead": queue, "filled": True, "expiry_pnl_c": pnl,
            "result": result, "entry_ts_ms": entry_ts, "ack_ms": ack_ms,
            "fill_ts_ms": fill_ts}


def test_calibration_table_queue_bucket_edges_and_pnl_n():
    """Queue buckets are contiguous and non-overlapping: 10 -> 1-10, 11/50 ->
    11-50, 51 -> over50; a filled row with no payout still counts in n but not
    pnl_n (and drops the bucket mean to None when it is the only one)."""
    rows = [
        _calib_row(0, 0, "yes", 1.0),
        _calib_row(1, 0, "yes", 2.0),
        _calib_row(10, 0, "yes", 3.0),
        _calib_row(11, 0, None, None),      # filled, no payout/result
        _calib_row(50, 0, "yes", 4.0),
        _calib_row(51, 0, "yes", 5.0),
    ]
    rows[-1] = dict(rows[-1], filled=False)  # 51 not filled
    q = H.calibration_table(rows)["by_queue_ahead"]
    assert q["empty"] == {"n": 1, "fills": 1, "fill_rate": 1.0,
                         "mean_pnl_c": 1.0, "pnl_n": 1}
    assert q["1-10"] == {"n": 2, "fills": 2, "fill_rate": 1.0,
                         "mean_pnl_c": 2.5, "pnl_n": 2}
    assert q["11-50"]["n"] == 2 and q["11-50"]["fills"] == 2
    assert q["11-50"]["pnl_n"] == 1 and q["11-50"]["mean_pnl_c"] == 4.0
    assert q["over50"] == {"n": 1, "fills": 0, "fill_rate": 0.0,
                          "mean_pnl_c": None, "pnl_n": 0}


def test_calibration_table_time_bucket_boundaries_and_none_in_win_rate():
    """Time buckets have inclusive upper bounds and first-match-wins, so 10s
    lands in under10s, 60s in 10-60s and 600s in 1-10min; 11/61/601s move up.
    A row with result None counts in n but not as a win (win_rate 0.5)."""
    rows = [
        _calib_row(1, 0, "yes", 1.0),              # 0s -> under10s
        _calib_row(1, 10000, None, None),          # 10s -> under10s (overlap)
        _calib_row(1, 11000, "no", 2.0),            # 11s -> 10-60s
        _calib_row(1, 60000, "yes", 3.0),           # 60s -> 10-60s (overlap)
        _calib_row(1, 61000, "no", 4.0),            # 61s -> 1-10min
        _calib_row(1, 600000, "yes", 5.0),          # 600s -> 1-10min (overlap)
        _calib_row(1, 601000, "no", 6.0),           # 601s -> over10min
    ]
    t = H.calibration_table(rows)["by_time_in_book"]
    assert t["under10s"]["n"] == 2
    assert t["under10s"]["win_rate"] == 0.5   # the None result is not a win
    assert t["under10s"]["pnl_n"] == 1
    assert t["10-60s"]["n"] == 2 and t["10-60s"]["win_rate"] == 0.5
    assert t["1-10min"]["n"] == 2 and t["1-10min"]["win_rate"] == 0.5
    assert t["over10min"] == {"n": 1, "win_rate": 0.0, "mean_pnl_c": 6.0,
                             "pnl_n": 1}


def test_fill_asymmetry_excludes_unknown_results_and_allows_negative():
    """None results are excluded from both sides; a negative asymmetry is
    returned as-is; None when either side lacks a known outcome or the input
    is empty."""
    rows = [
        {"result": "yes", "filled": True},
        {"result": "no", "filled": False},
        {"result": None, "filled": True},   # unknown outcome: ignored
    ]
    assert H.fill_asymmetry(rows) == {"n_win": 1, "n_lose": 1,
                                     "fill_rate_winner": 1.0,
                                     "fill_rate_loser": 0.0,
                                     "asymmetry": -1.0}
    assert H.fill_asymmetry([{"result": "yes", "filled": True}]) is None
    assert H.fill_asymmetry([{"result": "no", "filled": False}]) is None
    assert H.fill_asymmetry([]) is None