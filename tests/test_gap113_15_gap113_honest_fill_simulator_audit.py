#!/usr/bin/env python3
"""GAP113-15 deep (sixth-pass) edge audit of tools/honest_fill_simulator.py.

Prior passes GAP100-17, GAP52-10, GAP39-20, GAP110-15 (fourth) and
GAP112-16 (fifth) cover the happy paths, the ts seconds/millis split, string/
NaN/inf ts crashes, non-finite order_size/ack/phi, nan/inf attribute sizes,
the 1e11 boundary, negative/zero order size and ack, post-expiry prints past
the expiry timestamp, malformed --band variants ("abc", "70", "70-85-90"),
calibration bucket edges and fill_asymmetry basics. This pass does NOT restate
those. It pins only NEW edges the prior passes leave open, all reachable
through the public API with pure/mocked fixtures (tmp_path JSONL, fake fetch,
no network/keys/services, no production edits, ASCII only).

New gaps pinned here (each test names the gap in its docstring):

  A1 ack_latency_ms: the env override is not clamped to finite values.
     "inf" returns inf (negative/unparseable/nan fall back to 20), "-0.0"
     keeps its sign, and whitespace-padded numbers are accepted.
  A2 expiry_ms_from_ticker: invalid month/day/hour/minute/second components
     (Feb 30, hour 24, minute 60, second 60, malformed extra digit) return
     None, while year "00" is accepted as 2000 and lowercase/3-digit-suffix
     tickers are rejected by the uppercase-only regex.
  B1 find_entry: the band test is "< lo or > hi", so a NaN bid passes and
     becomes the entry limit; a NaN tte_min and a NaN bid size also qualify
     (NaN comparisons are False). A string bid raises TypeError.
  B2 find_entry/simulate_entry have no crossed-book or one-sided guard: a row
     with ask None qualifies as a one-sided book, and a crossed row
     (bid > ask) qualifies and fills at the bid (80 with ask 70).
  C1 simulate_entry: a NaN print size BEFORE the fill makes cumulative vol
     NaN, so the order never fills and consumed_at_fill is NaN; the same NaN
     print AFTER the fill does not change a completed fill.
  C2 simulate_entry: a negative print size BEFORE the fill drives vol negative
     and a later equal positive print only restores it to 0, so the order
     never fills (load_trades passes negative sizes through unvalidated).
  C3 simulate_entry: a print exactly at the limit fills; one cent above does
     not. A print exactly at expiry does not fill (ts >= exp breaks); one ms
     before does.
  D1 _level_decrease_reductions: a print exactly at the previous book ts is
     excluded from P (strict > prev_ts), while one ms after is included; with
     no print the full decrease advances. A print exactly at the current
     decrease ts is charged to that decrease (over-credits P and consumes the
     trade pointer), so the NEXT decrease sees P=0 and is fully attributed to
     cancellations - an ordering/attribution quirk.
  E1 calibration_table: a row with a missing queue_ahead key or a negative
     queue_ahead is silently dropped from by_queue_ahead; string queue_ahead
     or ack_ms raise TypeError instead of dropping. A filled row with
     fill_ts_ms before entry_ts (negative time-in-book) is dropped from the
     time buckets, and uppercase "YES" is not a win (only exact "yes" counts).
  E2 fill_asymmetry: uppercase "YES" is not a win, so one YES plus a NO gives
     None (no lowercase yes side).
  E3 attribute_book_decrease: a NaN q_ahead propagates to (nan, advance,
     "ahead") even with finite sizes (G112-16 pinned nan sizes, not nan q).
  F1 simulate_entry: micro and mid markouts can have opposite signs (mid
     -0.5, micro +0.9412) while fill_class uses the MID, so the row is
     "noise" even though the micromarkout is positive. Micro/mid refs are
     reported separately and are not reconciled.
  F2 simulate_entry: a fill whose book ends before the fill is filled=True
     with fill_ts/consumed set, but every horizon markout/ref is None and the
     class is "unknown" (no post-fill book row at all).
  F3 simulate_entry: a string order_size raises TypeError from the
     q_eff + order_size comparison (no type validation; G112-16 pinned
     nan/inf order_size, not str).
  G1 load_book/load_trades: bool ts is silently reinterpreted (False -> 0 ms,
     True -> 1000 ms), negative sizes and crossed books are kept, and a "yes"
     side of boolean True is treated as NO (100 - price).
  G2 load_trades: NaN and infinite print prices are kept (an inf "no" print
     becomes -inf); a NaN PRICE still passes the `price > limit` filter (NaN
     comparisons are False) so it qualifies as a print and fills the order at
     the limit, while a NaN SIZE is the one that poisons the cumulative volume
     (C1).
  G3 load_book/load_trades: the ".zst" extension match is case-sensitive, so
     an uppercase ".ZST" file is read as plain text and yields {} silently;
     a truncated or corrupt .zst also yields {} with no exception.
  G4 fetch_market_result: a JSON body with "market": null, or a non-empty
     JSON list body, raises AttributeError (unguarded .get); "null"/"{}" and
     a missing market key return None. Lowercase "no" is accepted, while
     uppercase "YES" and "unknown" return None.
  G5 run/main: a directory path raises IsADirectoryError (a missing file is
     gracefully an empty summary); main --band "70-" raises ValueError; main
     --ack-ms inf propagates Infinity into summary["acked_latency_ms"] with
     exit 0 (no CLI finite validation).

Characterization tests for known gaps: if a future change validates, clamps,
or fails closed, update the affected test to the safe behavior rather than
deleting it.

"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import pytest
import zstandard as zstd

_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "honest_fill_simulator.py"
_spec = importlib.util.spec_from_file_location(
    "honest_fill_simulator_gap113_15", _TOOL_PATH)
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)

TICKER = "KXBTC15M-26DEC300045-45"
EXPIRY_MS = 1798609500000  # 2026-12-30T00:45:00Z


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


def _sim(trades, events=None, order_size=25.0, q0=5, limit=70, t0=1000,
         ack_ms=None):
    events = events if events is not None else [(1000, 70, 5, 71, 5)]
    return H.simulate_entry(
        TICKER, events, trades, (0, limit, q0, t0),
        order_size=order_size, ack_ms=ack_ms, fetch=None,
    )


def _calib(queue, fill_ts, result, pnl, entry_ts=0, ack_ms=0):
    return {"queue_ahead": queue, "filled": True, "expiry_pnl_c": pnl,
            "result": result, "entry_ts_ms": entry_ts, "ack_ms": ack_ms,
            "fill_ts_ms": fill_ts}


class _Resp:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, raw):
    monkeypatch.setattr(
        H.urllib.request, "urlopen", lambda *a, **k: _Resp(raw))


# --- A1: ack_latency_ms finite/non-finite and formatting -------------------

def test_ack_latency_ms_infinite_env_passes_through_and_zero_keeps_sign():
    """A1: the env override is not clamped to finite values; 'inf' returns
    inf, '-0.0' keeps its sign, whitespace is accepted, and nan/negative
    fall back to the default."""
    assert H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "inf"}) == float("inf")
    assert H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "-0.0"}) == 0.0
    assert math.copysign(
        1.0, H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "-0.0"})) == -1.0
    assert H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": " 50 "}) == 50.0
    assert H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "nan"}) == H.DEFAULT_ACK_MS
    assert H.ack_latency_ms({"HONEST_FILL_ACK_LATENCY_MS": "-1"}) == H.DEFAULT_ACK_MS


# --- A2/A3: expiry component and ticker-format edges ------------------------

@pytest.mark.parametrize("ticker", [
    "KXBTC15M-26FEB300000-00",      # Feb 30
    "KXBTC15M-26DEC302400-00",      # hour 24
    "KXBTC15M-26DEC30006000-00",    # minute 60
    "KXBTC15M-26DEC30000060-00",    # extra digit before the dash
])
def test_expiry_invalid_time_components_return_none(ticker):
    """A2: invalid month/day/hour/minute/second components or a malformed
    date return None."""
    assert H.expiry_ms_from_ticker(ticker) is None


def test_expiry_year_00_is_2000_and_lowercase_or_three_digit_suffix_is_rejected():
    """A2: year '00' is accepted as 2000, while lowercase tickers and a
    3-digit suffix are rejected by the uppercase-only regex."""
    assert H.expiry_ms_from_ticker("KXBTC15M-00DEC300000-00") == 978152400000
    assert H.expiry_ms_from_ticker("kxbtc15m-26DEC300000-00") is None
    assert H.expiry_ms_from_ticker("KXBTC15M-26DEC300000-000") is None


# --- B1/B2: find_entry non-finite/type and one-sided/crossed books ----------

def test_find_entry_non_finite_bid_tte_or_depth_qualifies():
    """B1: the band test is '< lo or > hi', so a NaN bid passes and becomes
    the entry limit; a NaN tte_min and a NaN bid size also qualify."""
    idx, limit, q0, t0 = H.find_entry(
        [(1000, float("nan"), 5, 71, 5)], TICKER, tte_min=0)
    assert (idx, q0, t0) == (0, 5, 1000)
    assert math.isnan(limit)

    idx2, limit2, q2, t2 = H.find_entry(
        [(1000, 70, 5, 71, 5)], TICKER, tte_min=float("nan"))
    assert (idx2, limit2, q2, t2) == (0, 70, 5, 1000)

    idx3, limit3, q3, t3 = H.find_entry(
        [(1000, 70, float("nan"), 71, 5)], TICKER, tte_min=0)
    assert (idx3, limit3, t3) == (0, 70, 1000)
    assert math.isnan(q3)


def test_find_entry_string_bid_raises_type_error():
    """B1: a string bid is not validated and crashes the comparison."""
    with pytest.raises(TypeError):
        H.find_entry([(1000, "70", 5, 71, 5)], TICKER, tte_min=0)


def test_find_entry_one_sided_and_crossed_books_qualify_and_fill_at_the_bid():
    """B2: there is no ask-None or bid>ask guard; a one-sided book qualifies
    and a crossed book fills at its bid."""
    assert H.find_entry(
        [(1000, 70, 5, None, None)], TICKER, tte_min=0) == (0, 70, 5, 1000)
    assert H.find_entry(
        [(1000, 80, 5, 70, 5)], TICKER, tte_min=0) == (0, 80, 5, 1000)

    one = H.simulate_entry(
        TICKER, [(1000, 70, 5, None, None)], [(1500, 70, 100)],
        (0, 70, 5, 1000), fetch=None)
    assert one["filled"] is True and one["fill_price_c"] == 70.0

    crossed = H.simulate_entry(
        TICKER, [(1000, 80, 5, 70, 5)], [(1500, 80, 100)],
        (0, 80, 5, 1000), fetch=None)
    assert crossed["filled"] is True and crossed["fill_price_c"] == 80.0


# --- C1/C2/C3: print size and price/expiry boundaries -----------------------

def test_simulate_entry_nan_print_size_before_fill_never_fills_and_consumed_is_nan():
    """C1: a NaN print BEFORE the fill poisons cumulative vol, so the order
    never fills and consumed_at_fill is NaN; the same NaN print AFTER the
    fill does not change a completed fill."""
    before = _sim([(1500, 70, float("nan")), (1600, 70, 1000)])
    assert before["filled"] is False
    assert math.isnan(before["consumed_at_fill"])

    after = _sim([(1500, 70, 100), (1600, 70, float("nan"))])
    assert after["filled"] is True
    assert after["consumed_at_fill"] == 30.0


def test_simulate_entry_negative_print_size_can_suppress_a_fill(tmp_path):
    """C2: negative sizes are passed through unvalidated and can drive vol
    negative; a later equal positive print only restores it to 0, so the
    order never fills."""
    path = _write(tmp_path / "t.jsonl", [
        _trade_row(1500, 70, -1000),
        _trade_row(1600, 70, 1000),
    ])
    trades = H.load_trades(str(path))[TICKER]
    assert trades == [
        (1500000, 70.0, -1000.0),
        (1600000, 70.0, 1000.0),
    ]
    r = H.simulate_entry(
        TICKER, [(1000, 70, 5, 71, 5)], trades, (0, 70, 5, 1000),
        fetch=None,
    )
    assert r["filled"] is False
    assert r["consumed_at_fill"] == 0.0


def test_simulate_entry_print_at_limit_fills_one_cent_above_does_not():
    """C3: a print exactly at the limit fills; one cent above does not
    consume."""
    assert _sim([(1500, 70, 100)])["filled"] is True
    above = _sim([(1500, 71, 100)])
    assert above["filled"] is False
    assert above["consumed_at_fill"] == 0.0


def test_simulate_entry_print_at_expiry_is_excluded_one_ms_before_fills():
    """C3: the expiry break is strict ts >= exp; a print one ms before
    expiry fills."""
    events = [(EXPIRY_MS - 5000, 70, 5, 71, 5)]
    at = H.simulate_entry(
        TICKER, events, [(EXPIRY_MS, 70, 100)],
        (0, 70, 5, EXPIRY_MS - 5000), fetch=None,
    )
    assert at["filled"] is False
    assert at["consumed_at_fill"] == 0.0

    before = H.simulate_entry(
        TICKER, events, [(EXPIRY_MS - 1, 70, 100)],
        (0, 70, 5, EXPIRY_MS - 5000), fetch=None,
    )
    assert before["filled"] is True
    assert before["fill_ts_ms"] == EXPIRY_MS - 1


# --- D1: _level_decrease_reductions prev_ts/current-ts boundaries ------------

def test_level_decrease_reductions_print_exactly_at_prev_ts_is_excluded():
    """D1: P uses trades strictly after prev_ts; a print at prev_ts does not
    count, one ms after does, and no print gives the full decrease."""
    events = [(1000, 70, 10, 71, 5), (1500, 70, 4, 71, 5)]
    assert H._level_decrease_reductions(
        events, 0, 70, 1000, [(1000, 70, 6)], 1.0) == [(1500, 6.0)]
    assert H._level_decrease_reductions(
        events, 0, 70, 1000, [(1001, 70, 6)], 1.0) == []
    assert H._level_decrease_reductions(
        events, 0, 70, 1000, [], 1.0) == [(1500, 6.0)]


def test_level_decrease_reductions_print_at_current_ts_is_charged_to_that_decrease():
    """D1: a print at the current decrease ts is consumed by that decrease
    (over-credits P), so the NEXT decrease sees P=0 and is fully attributed
    to cancellations - an attribution/ordering quirk."""
    events = [(1000, 70, 10, 71, 5), (1500, 70, 4, 71, 5), (2000, 70, 1, 71, 5)]
    trades = [(1000, 70, 6), (1500, 70, 100)]
    assert H._level_decrease_reductions(
        events, 0, 70, 1000, trades, 1.0) == [(2000, 3.0)]


# --- E1/E2/E3: calibration_table, fill_asymmetry, attribute_book_decrease ---

def test_calibration_table_drops_missing_or_negative_queue_and_string_types_raise():
    """E1: a row with a missing queue_ahead key or a negative queue_ahead is
    silently dropped from by_queue_ahead; string queue_ahead/ack_ms raise
    TypeError instead of dropping."""
    rows = [
        _calib(5, 1000, "yes", 1.0),
        {"filled": True, "expiry_pnl_c": 2.0, "fill_ts_ms": 1000,
         "entry_ts_ms": 0, "ack_ms": 0, "result": "yes"},
        _calib(-1, 1000, "yes", 3.0),
    ]
    assert H.calibration_table(rows)["by_queue_ahead"] == {"1-10": {
        "n": 1, "fills": 1, "fill_rate": 1.0,
        "mean_pnl_c": 1.0, "pnl_n": 1,
    }}
    with pytest.raises(TypeError):
        H.calibration_table([{
            "queue_ahead": "5", "filled": True, "expiry_pnl_c": 1.0,
            "fill_ts_ms": 1000, "entry_ts_ms": 0, "ack_ms": 0,
            "result": "yes",
        }])
    with pytest.raises(TypeError):
        H.calibration_table([{
            "queue_ahead": 5, "filled": True, "expiry_pnl_c": 1.0,
            "fill_ts_ms": 1000, "entry_ts_ms": 0, "ack_ms": "0",
            "result": "yes",
        }])


def test_calibration_table_uppercase_result_not_a_win_and_negative_time_dropped():
    """E1: only exact 'yes' counts as a win, and a filled row with
    fill_ts_ms before entry_ts (negative time-in-book) is dropped from the
    time buckets."""
    rows = [
        _calib(5, 1000, "yes", 1.0),
        _calib(5, 1000, "YES", 2.0),
        _calib(5, 1000, "yes", 3.0),
        _calib(5, -5000, "yes", 4.0),
    ]
    t = H.calibration_table(rows)["by_time_in_book"]["under10s"]
    assert t["n"] == 3
    # win_rate is rounded to 4 dp by the tool
    assert t["win_rate"] == 0.6667
    assert t["pnl_n"] == 3
    assert t["mean_pnl_c"] == pytest.approx(2.0)


def test_fill_asymmetry_uppercase_yes_is_not_a_win():
    """E2: uppercase YES is not a win, so one YES plus a NO has no yes side
    and returns None."""
    assert H.fill_asymmetry([
        {"result": "YES", "filled": True},
        {"result": "no", "filled": True},
    ]) is None
    ok = H.fill_asymmetry([
        {"result": "yes", "filled": True},
        {"result": "no", "filled": True},
    ])
    assert ok["fill_rate_winner"] == 1.0


def test_attribute_book_decrease_nan_q_ahead_propagates():
    """E3: a NaN q_ahead propagates to (nan, advance, 'ahead') even with
    finite sizes (G112-16 pinned nan sizes, not nan q_ahead)."""
    q_after, advance, note = H.attribute_book_decrease(
        float("nan"), 10, 4, 0, 1.0)
    assert math.isnan(q_after)
    assert advance == 6.0
    assert note == "ahead"


# --- F1/F2/F3: markouts/class, no post-fill book, order_size type ----------

def test_simulate_entry_micro_and_mid_markouts_can_have_opposite_signs_and_class_uses_mid():
    """F1: the micro markout is +0.9412 while the mid markout is -0.5, and
    fill_class uses the mid, so the row is 'noise' despite a positive
    micromarkout. Micro/mid refs are reported separately, not reconciled."""
    events = [
        (1000, 70, 50, 71, 1),
        (1500, 70, 50, 71, 1),
        (2500, 68, 50, 72, 1),
    ]
    r = H.simulate_entry(
        TICKER, events, [(1500, 70, 100)], (0, 70, 50, 1000), fetch=None,
    )
    assert r["filled"] is True
    assert r["mid_markout_1s_c"] == pytest.approx(-0.5)
    assert r["micro_markout_1s_c"] == pytest.approx(0.9412)
    assert r["fill_class"] == "noise"


def test_simulate_entry_fill_with_book_ending_before_fill_has_no_markouts_and_unknown_class():
    """F2: a fill with no post-fill book row is filled=True with
    fill_ts/consumed set, but every horizon markout/ref is None and the
    class is 'unknown'."""
    r = H.simulate_entry(
        TICKER, [(1000, 70, 5, 71, 5)], [(1500, 70, 100)],
        (0, 70, 5, 1000), fetch=None,
    )
    assert r["filled"] is True
    assert r["fill_ts_ms"] == 1500
    assert r["consumed_at_fill"] == 30.0
    assert r["fill_class"] == "unknown"
    for h in ("1s", "5s", "30s", "60s"):
        assert r["mid_markout_%s_c" % h] is None
        assert r["micro_ref_%s_c" % h] is None


def test_simulate_entry_order_size_string_raises_type_error():
    """F3: a string order_size crashes the q_eff + order_size comparison
    (G112-16 pinned nan/inf, not str)."""
    with pytest.raises(TypeError):
        H.simulate_entry(
            TICKER, [(1000, 70, 5, 71, 5)], [(1500, 70, 100)],
            (0, 70, 5, 1000), order_size="25", fetch=None,
        )


# --- G1/G2: loaders, bool types, negative/crossed rows, non-finite prices ---

def test_load_book_bool_timestamps_are_reinterpreted_and_negative_or_crossed_rows_kept(tmp_path):
    """G1: bool ts is silently reinterpreted (False->0 ms, True->1000 ms);
    negative sizes and crossed books are kept in the loaded series."""
    path = _write(tmp_path / "b.jsonl", [
        _book_row(1700000001, 60, -2, 71, 5),
        _book_row(1700000002, 80, 5, 70, 5),  # crossed
        {"ticker": TICKER, "ts": True, "yes_bid": 70, "yes_bid_size": 5,
         "yes_ask": 71, "yes_ask_size": 5},
        {"ticker": TICKER, "ts": False, "yes_bid": 72, "yes_bid_size": 5,
         "yes_ask": 73, "yes_ask_size": 5},
    ])
    assert H.load_book(str(path))[TICKER] == [
        (0, 72.0, 5.0, 73.0, 5.0),
        (1000, 70.0, 5.0, 71.0, 5.0),
        (1700000001000, 60.0, -2.0, 71.0, 5.0),
        (1700000002000, 80.0, 5.0, 70.0, 5.0),
    ]


def test_load_trades_bool_side_is_no_and_bool_ts_is_reinterpreted(tmp_path):
    """G1: a boolean side is not 'yes' so it is a NO print (100 - price);
    bool ts is reinterpreted like load_book."""
    path = _write(tmp_path / "t.jsonl", [
        _trade_row(1700000000, 70, 10, side=True),
        _trade_row(1700000001, 70, 10, side="YES"),
        {"ticker": TICKER, "ts": False, "price": 70, "size": 10, "side": "yes"},
    ])
    assert H.load_trades(str(path))[TICKER] == [
        (0, 70.0, 10.0),
        (1700000000000, 30.0, 10.0),
        (1700000001000, 70.0, 10.0),
    ]


def test_load_trades_nan_or_inf_prices_are_kept_and_inf_no_print_becomes_negative_infty(tmp_path):
    """G2: NaN/inf print prices pass through, an inf NO print becomes -inf,
    and a NaN PRICE print still qualifies as a print and fills the order
    at the limit (NaN comparisons are False); a NaN SIZE is the poison
    (C1)."""
    path = _write(tmp_path / "t.jsonl", [
        _trade_row(1500, float("nan"), 100),
        _trade_row(1600, float("inf"), 100, side="no"),
        _trade_row(1700, 70, 100),
    ])
    trades = H.load_trades(str(path))[TICKER]
    assert trades[0][1] != trades[0][1]  # NaN
    assert trades[1] == (1600000, float("-inf"), 100.0)
    assert trades[2] == (1700000, 70.0, 100.0)
    r = H.simulate_entry(
        TICKER, [(1000, 70, 5, 71, 5)], trades, (0, 70, 5, 1000),
        fetch=None,
    )
    # A NaN PRICE is not rejected: `nan > limit` is False, so it qualifies
    # as a print and fills the order at the limit (new edge; G112-16 pinned
    # NaN/inf sizes, not NaN prices).
    assert r["filled"] is True
    assert r["fill_ts_ms"] == 1500000
    assert r["consumed_at_fill"] == 30.0


# --- G3: .zst extension case sensitivity and silent corruption --------------

def test_load_book_uppercase_zst_extension_and_truncated_archive_are_silently_empty(tmp_path):
    """G3: the .zst extension match is case-sensitive and there is no
    corruption check, so uppercase .ZST, truncated and corrupt zst all yield
    {} silently (a lowercase .zst still loads)."""
    raw = (json.dumps(_book_row(1700000000)) + "\n").encode()
    compressed = zstd.ZstdCompressor().compress(raw)
    (tmp_path / "upper.ZST").write_bytes(compressed)
    (tmp_path / "trunc.zst").write_bytes(compressed[:-5])
    (tmp_path / "bad.zst").write_bytes(b"not zstd")
    assert H.load_book(str(tmp_path / "upper.ZST")) == {}
    assert H.load_book(str(tmp_path / "trunc.zst")) == {}
    assert H.load_book(str(tmp_path / "bad.zst")) == {}
    (tmp_path / "ok.zst").write_bytes(compressed)
    assert len(H.load_book(str(tmp_path / "ok.zst"))[TICKER]) == 1


def test_load_trades_uppercase_zst_extension_is_silently_ignored(tmp_path):
    """G3: the same case-sensitive extension check applies to the trade
    loader; a lowercase .zst still loads."""
    raw = (json.dumps(_trade_row(1700000000, 70, 5)) + "\n").encode()
    compressed = zstd.ZstdCompressor().compress(raw)
    (tmp_path / "t.ZST").write_bytes(compressed)
    assert H.load_trades(str(tmp_path / "t.ZST")) == {}
    (tmp_path / "t.zst").write_bytes(compressed)
    assert H.load_trades(str(tmp_path / "t.zst"))[TICKER] == [
        (1700000000000, 70.0, 5.0),
    ]


# --- G4: fetch_market_result response shapes --------------------------------

def test_fetch_market_result_market_null_or_non_object_body_raises_attribute_error(monkeypatch):
    """G4: a JSON body with 'market': null, or a non-empty JSON list body,
    raises AttributeError on the unguarded .get; 'null'/'{}' return None."""
    _patch_urlopen(monkeypatch, b'{"market":null}')
    with pytest.raises(AttributeError):
        H.fetch_market_result(TICKER)
    _patch_urlopen(monkeypatch, b'[1]')
    with pytest.raises(AttributeError):
        H.fetch_market_result(TICKER)


def test_fetch_market_result_accepts_lowercase_no_rejects_uppercase_and_non_object(monkeypatch):
    """G4: lowercase 'no' is accepted, while uppercase 'YES'/'unknown', a
    missing market key, 'null' and '{}' return None."""
    cases = [
        (b'{"market":{"result":"no"}}', "no"),
        (b'{"market":{"result":"YES"}}', None),
        (b'{"market":{"result":"unknown"}}', None),
        (b'{}', None),
        (b'null', None),
    ]
    for raw, expected in cases:
        _patch_urlopen(monkeypatch, raw)
        assert H.fetch_market_result(TICKER) == expected, raw


# --- G5: run/main directory paths, malformed band, CLI ack validation ------

def test_run_and_main_with_directory_path_raise_isadirectoryerror(tmp_path):
    """G5: a directory path raises IsADirectoryError (a missing file is
    gracefully an empty summary), on both run and main --json."""
    d = tmp_path / "d"
    d.mkdir()
    with pytest.raises(IsADirectoryError):
        H.run([str(d)], [str(d)], fetch_results=False)
    (tmp_path / "outdir").mkdir()
    with pytest.raises(IsADirectoryError):
        H.main([
            "--book", "/nonexistent.jsonl",
            "--trades", "/nonexistent.jsonl",
            "--no-network",
            "--json", str(tmp_path / "outdir"),
        ])


def test_main_trailing_hyphen_band_raises_value_error():
    """G5: '70-' is a malformed band but raises ValueError, not argparse's
    SystemExit(2) (G110-15 pinned abc/70/70-85-90, not the trailing hyphen)."""
    with pytest.raises(ValueError):
        H.main([
            "--band", "70-",
            "--book", "/nonexistent.jsonl",
            "--trades", "/nonexistent.jsonl",
            "--no-network",
        ])


def test_main_ack_inf_propagates_infinity_into_summary(capsys):
    """G5: --ack-ms inf is not validated and reaches the summary as Infinity
    with exit 0."""
    rc = H.main([
        "--ack-ms", "inf",
        "--book", "/nonexistent.jsonl",
        "--trades", "/nonexistent.jsonl",
        "--no-network",
    ])
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["acked_latency_ms"] == float("inf")