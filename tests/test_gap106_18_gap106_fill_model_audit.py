#!/usr/bin/env python3
"""GAP106-18: tools/fill_model.py second-pass edge audit.

Existing suites (test_gap53_05, test_fill_model, test_gap54_02) pin the
primary surface: load_trades null-price/size dropping, sorting, glob/list
inputs and empty results; simulate_fills one-row-per-market-per-constant,
first-in-band entry, queue0 from yes_bid_s1/zero/NaN, fill-at-exactly-zero,
partial consumption, strict entry_ts, print price boundaries, missing/empty
trades, empty bbo_df with columns, outcome/tte echo; touch_fill_baseline
first-print fill and queue_constant=-1; summarize p_fill won/lost,
asymmetry_ok, settlement PnL, markout None/existing, empty-group None p_fill;
verdict REJECTED/PASS positive/negative/counts-only/None-Pnl-as-zero;
scan_real_depth_books inclusive band edges, coverage counting, directory
expansion, single file, the spaced-JSON known gap, and .zst streaming.

This file fills only the gaps grep across tests/test_gap53_05_gap53_fill_model.py,
tests/test_fill_model.py and tests/test_gap54_02_gap54_cancel_race_fill_model.py
leave open:

  * load_trades: a malformed JSON line raises JSONDecodeError and a row with
    no "ticker" key raises KeyError (neither is skipped or guarded)
  * simulate_fills: custom band argument selects the entry (default band
    would pick a different row), custom queue_constants tuple appears in the
    output, a negative yes_bid_s1 falls back to the sweep constant (only 0
    and NaN are pinned today), and a market whose yes_bid_p1 is NaN is
    dropped entirely by the in-band filter
  * touch_fill_baseline: a print at exactly the entry timestamp is excluded
    (strict ts; the baseline path is not pinned for this)
  * summarize: an empty results frame yields [] (no group); the mirror of
    the existing no-won case - no lost windows - yields p_fill_lost None
    and asymmetry_ok False
  * verdict: an empty summary list yields []
  * scan_real_depth_books: an empty directory yields empty frames with the
    documented columns; a row with no "ts" key is dropped before coverage
    (absent from both frames); a row whose yes_bid is a JSON string is
    skipped from inband by the digit prefilter but still counted in coverage
    (parser quirk, pinned as current behavior)
  * contract: RESULT_COLUMNS is exactly the output of both builders
  * CLI: the module has no main()/argparse entry point - the __main__ block
    is a hardcoded pipeline over fixed absolute paths, so there is no
    exit-code contract to pin (documented, not asserted as a bug)

Pure/mocked fixtures: tmp JSONL files and in-memory pandas; no live network,
keys, or services; production read-only (imported, never edited).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "fill_model.py"
_spec = importlib.util.spec_from_file_location("fill_model_gap106_18", _SCRIPT)
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)


def _compact(o):
    return json.dumps(o, separators=(",", ":"))


def _bbo(mid, ts_ms, bid, s1=float("nan"), outcome=1, tte=600.0):
    return pd.DataFrame({
        "market_id": [mid], "timestamp_ms": [ts_ms], "yes_bid_p1": [bid],
        "yes_bid_s1": [s1], "secs_to_expiry": [tte], "outcome": [outcome],
    })


def _trades(rows):
    return pd.DataFrame(rows, columns=["ts", "price", "size"]).sort_values("ts")


def _res(rows):
    return pd.DataFrame(rows, columns=fm.RESULT_COLUMNS)


def _book_row(ts, ticker, yes_bid, size=5, ask=81):
    return _compact({
        "ts": ts, "ticker": ticker, "yes_bid": yes_bid,
        "yes_bid_size": size, "yes_ask": ask, "yes_ask_size": 1,
        "bid_l1": yes_bid, "bid_s1": 3, "ask_l1": ask, "ask_s1": 1,
    })


# --- load_trades malformed input -------------------------------------------


class TestLoadTradesMalformed:
    def test_malformed_json_line_raises_json_decode_error(self, tmp_path):
        """A non-JSON line is not skipped: json.loads raises and the whole
        load fails (only null price/size rows are dropped)."""
        f = tmp_path / "bad.jsonl"
        f.write_text('{"record_type":"trade","ticker":"BTC","ts":1,'
                     '"price":100,"size":5}\nnot json\n', encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            fm.load_trades(str(f))

    def test_row_missing_ticker_key_raises_keyerror(self, tmp_path):
        """A trade row without a ticker key raises KeyError; there is no
        default ticker and no skip."""
        f = tmp_path / "noticker.jsonl"
        f.write_text('{"record_type":"trade","ts":1,"price":100,"size":5}\n',
                     encoding="utf-8")
        with pytest.raises(KeyError):
            fm.load_trades(str(f))


# --- simulate_fills argument edges ------------------------------------------


class TestSimulateFillsArgumentEdges:
    def test_custom_band_selects_a_different_entry(self):
        """The band argument is honored: 0.55 is in (0.5, 0.6) but out of
        the default (0.75, 0.85), so the custom band enters at 0.55."""
        bbo = pd.concat([
            _bbo("M1", 1000, 0.55),
            _bbo("M1", 2000, 0.80),
        ], ignore_index=True)
        trades = {"M1": _trades([(1500, 0.50, 1)])}
        default = fm.simulate_fills(bbo, trades)
        custom = fm.simulate_fills(bbo, trades, band=(0.5, 0.6))
        assert float(default.iloc[0].entry_price) == 0.80
        assert float(custom.iloc[0].entry_price) == 0.55

    def test_custom_queue_constants_appear_in_output(self):
        """A custom queue_constants tuple is swept and labeled, not just
        the three defaults."""
        bbo = pd.concat([
            _bbo("M1", 1000, 0.80, s1=0.0),
            _bbo("M2", 1000, 0.80, s1=0.0),
        ], ignore_index=True)
        trades = {"M1": _trades([(1500, 0.50, 1)]),
                  "M2": _trades([(1500, 0.50, 1)])}
        res = fm.simulate_fills(bbo, trades, queue_constants=(7,))
        assert sorted(res.queue_constant.unique()) == [7]
        assert len(res) == 2  # one row per market per constant

    def test_negative_yes_bid_s1_falls_back_to_constant(self):
        """yes_bid_s1 negative is not > 0, so the sweep constant is used;
        only 0 and NaN are pinned today."""
        bbo = _bbo("M1", 1000, 0.80, s1=-5.0)
        trades = {"M1": _trades([(1500, 0.50, 30)])}
        res = fm.simulate_fills(bbo, trades, queue_constants=(25,))
        row = res.iloc[0]
        assert float(row.queue_ahead_initial) == 25.0
        assert bool(row.filled) is True  # 3-print queue drains the 25 ahead

    def test_nan_yes_bid_p1_market_dropped(self):
        """A market with NaN yes_bid_p1 fails the in-band filter and yields
        no row, while an in-band market still does."""
        bbo = pd.concat([
            _bbo("M-NAN", 1000, float("nan")),
            _bbo("M-OK", 1000, 0.80),
        ], ignore_index=True)
        trades = {"M-NAN": _trades([(1500, 0.50, 1)]),
                  "M-OK": _trades([(1500, 0.50, 1)])}
        res = fm.simulate_fills(bbo, trades)
        assert set(res.market_id) == {"M-OK"}
        assert len(res) == 3  # one row per queue constant for the one live market


# --- touch_fill_baseline strict entry ts -------------------------------------


class TestTouchFillBaselineStrictEntryTs:
    def test_print_at_exact_entry_ts_is_excluded(self):
        """touch_fill_baseline uses strict ts > entry_ts, so a print at the
        exact entry second is not a fill (the baseline path has no separate
        strict-ts test)."""
        bbo = _bbo("M1", 1000, 0.80)
        trades = {"M1": _trades([(1.0, 0.50, 1)])}  # ts == entry_ts (1.0 s)
        res = fm.touch_fill_baseline(bbo, trades)
        assert bool(res.iloc[0].filled) is False
        assert pd.isna(res.iloc[0].fill_ts)


# --- summarize / verdict empty and single-class edges -------------------------


class TestSummarizeAndVerdictEmptyEdges:
    def test_summarize_empty_results_returns_empty_list(self):
        """An empty results frame has no queue groups, so summarize returns
        [] rather than fabricating a row."""
        empty = pd.DataFrame(columns=fm.RESULT_COLUMNS)
        assert fm.summarize(empty, {}) == []

    def test_summarize_no_lost_windows_p_fill_lost_none(self):
        """Mirror of the existing no-won case: with only won windows,
        p_fill_lost is None and asymmetry_ok is False."""
        res = _res([
            {"market_id": "M0", "entry_price": 0.80, "filled": True,
             "fill_ts": 1.5, "outcome": 1, "queue_constant": 10,
             "entry_ts": 1.0, "tte_at_entry": 600.0,
             "queue_ahead_initial": 10.0},
            {"market_id": "M1", "entry_price": 0.80, "filled": False,
             "fill_ts": float("nan"), "outcome": 1, "queue_constant": 10,
             "entry_ts": 1.0, "tte_at_entry": 600.0,
             "queue_ahead_initial": 10.0},
        ])
        s = fm.summarize(res, {"M0": _trades([(1500, 0.50, 1)])})[0]
        assert s["n_lost_windows"] == 0
        assert s["p_fill_lost"] is None
        assert s["asymmetry_ok"] is False

    def test_verdict_empty_summary_returns_empty_lines(self):
        """verdict([]) has nothing to say and returns []."""
        assert fm.verdict([]) == []


# --- scan_real_depth_books shape edges ----------------------------------------


class TestScanRealDepthBooksShapeEdges:
    def test_empty_directory_returns_empty_frames_with_columns(self, tmp_path):
        """A directory with no .jsonl/.jsonl.zst yields empty frames that
        still carry the documented column names."""
        d = tmp_path / "empty"
        d.mkdir()
        inband, cov = fm.scan_real_depth_books(str(d))
        assert len(inband) == 0 and len(cov) == 0
        assert list(inband.columns) == ["market_id", "timestamp_ms",
                                       "yes_bid_p1", "yes_bid_s1"]
        assert list(cov.columns) == ["market_id", "first_ts_ms",
                                    "last_ts_ms", "n_rows"]

    def test_row_missing_ts_dropped_before_coverage(self, tmp_path):
        """A book row with no 'ts' key is skipped before the coverage
        update, so it appears in neither frame (silently)."""
        f = tmp_path / "nots.jsonl"
        f.write_text(_compact({"ticker": "BTC", "yes_bid": 80,
                              "yes_bid_size": 5}) + "\n", encoding="utf-8")
        inband, cov = fm.scan_real_depth_books(str(f))
        assert len(inband) == 0 and len(cov) == 0

    def test_string_yes_bid_skipped_from_inband_but_counted_in_coverage(self, tmp_path):
        """PARSER QUIRK: the digit prefilter sees '"80"' and skips the row
        from inband, but coverage was already incremented, so it is counted
        there. Pinned as current behavior (a fix must change this test)."""
        f = tmp_path / "stringbid.jsonl"
        f.write_text(_compact({"ts": 1000, "ticker": "BTC", "yes_bid": "80",
                              "yes_bid_size": 5}) + "\n", encoding="utf-8")
        inband, cov = fm.scan_real_depth_books(str(f))
        assert len(inband) == 0
        assert len(cov) == 1
        assert cov.iloc[0].n_rows == 1


# --- contract and CLI shape --------------------------------------------------


class TestContractAndCliShape:
    def test_result_columns_constant_matches_both_builders(self):
        """RESULT_COLUMNS is exactly the frame columns of simulate_fills and
        touch_fill_baseline (and the touch-fill row uses -1/0.0 sentinels)."""
        bbo = _bbo("M1", 1000, 0.80)
        trades = {"M1": _trades([(1500, 0.50, 1)])}
        sim_cols = list(fm.simulate_fills(bbo, trades).columns)
        base_cols = list(fm.touch_fill_baseline(bbo, trades).columns)
        assert sim_cols == fm.RESULT_COLUMNS
        assert base_cols == fm.RESULT_COLUMNS
        assert fm.RESULT_COLUMNS == [
            "market_id", "entry_price", "filled", "fill_ts", "outcome",
            "tte_at_entry", "queue_constant", "entry_ts",
            "queue_ahead_initial",
        ]

    def test_module_has_no_cli_entry_point(self):
        """DOCUMENTED GAP: there is no main()/argparse CLI - the __main__
        block runs a hardcoded pipeline over fixed absolute paths, so the
        module exposes no exit-code contract to pin. Asserted as absent so
        a future CLI must add this test knowingly."""
        assert not hasattr(fm, "main")
        assert not hasattr(fm, "argparse")