#!/usr/bin/env python3
"""Third-pass edge audit for tools/edge_search/d3_markout_sim.py (GAP109-02).

DRY only. Pure/mocked fixtures; no live keys, network or services. ASCII only.

Existing coverage (NOT duplicated): NONE - no test in tests/ references
d3_markout_sim (grep for markout_sim returns zero files), so the whole
module is open.

Gaps filled here (new):
  1. price_band BVA and holes: 70/80 -> "70-80c", 81/90 -> "81-90c",
     91/99 -> "91-99c"; but 80.5/90.5/99.5/69.99/100/0/-1/1e9 -> None.
     The integer bands leave 0.5c holes and 100 is unbanded.
  2. time_bucket BVA: 0/299/299.9 -> early, 300/899 -> mid, 900/899999 ->
     late; 900000/1e9/-1 -> None (the 900000 upper bound is exclusive).
  3. nearest_book_at_or_before: empty/all-after -> None; exact ts included;
     latest <= wins; UNSORTED input returns the last-in-order <= (50) not
     the max ts (100), pinning the sorted precondition that main() satisfies.
  4. realized_vol_cps: <2 prices -> 0.0, lookback_s=0 -> 0.0; the divisor
     is the LOOKBACK window (30s), not the trade span (5c across 1s but
     5/30), and t0/ts are inclusive while later trades are excluded.
  5. binom_pval_gt50: n_total=0 -> 1.0 even with n_mark=5; 1/1 0.3173,
     2/2 0.1573, 20/15 0.02535 (<0.05) vs 14/20 >0.05 (the p<0.05
     boundary); p uses abs(z) so n_mark=-1 equals n_mark=11 for n=10 and
     n_mark>n_total is accepted (11/10 tiny p); n_total=-1 raises ValueError
     (math domain) - no count validation.
  6. load_settlements: skips malformed/non-settlement/empty-ticker/invalid
     result/None close_ts; converts seconds->ms with int(close*1000) (float
     1000.9 -> 1000900); duplicate (ticker, close) last wins; missing file
     raises FileNotFoundError (not swallowed); empty file -> {}; the .zst
     branch via zstdcat works and a mixed jsonl+zst list merges; a STRING
     close_ts is not type-validated - "3000"*1000 repetition yields a
     3000-digit key instead of an error.
  7. stream_events/collect_books/collect_trades: window bounds inclusive
     (t0 and t1), wrong ticker skipped, malformed/blank lines skipped,
     missing fields skipped, float truncation via int() (100.9 -> 100); a
     STRING ts raises TypeError in the window comparison instead of being
     skipped, and a string price raises ValueError from int() - no type
     validation, so one bad record aborts the whole scan.
  8. main() integration: PASS at 20/20 cross and FAIL at 0/20 (rc 0/1);
     the p<0.05 boundary is 14/20 FAIL (70%, p>0.05) vs 15/20 PASS (75%,
     p<0.05); a trade before the first book is skipped (21 -> 20); the
     print's side field is IGNORED - side is price-vs-mid (a BUY print below
     mid lands in SELL, a SELL print above mid lands in BUY); conditioning
     uses spread at entry (a 10c book excludes that trade: 19 cond, the
     first trade in a 1-trade SELL cell with 0 cross); and the SUB-N rule is
     contradicted by the code - 10 trades with a significant regime returns
     PASS, while 10 trades with no regime passes returns SUB-N
     (MIN_SAMPLE_TOTAL only gates the FAIL branch).
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tools" / "edge_search"))

import d3_markout_sim as d

SERIES = "KXBTC15M-1000000"
SERIES_ID = "KXBTC15M"
CLOSE_S = 1800.0           # settlement close_ts is in SECONDS
CLOSE_MS = 1800000         # main multiplies by 1000
T0_MS = CLOSE_MS - 15 * 60 * 1000  # 900000


def _write_jsonl(path: Path, rows) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _trade(ts: int, price: float = 95, side: str = "BUY") -> dict:
    return {"ticker": SERIES, "ts": ts, "price": price, "side": side}


def _book(ts: int, ask: int, bid: int) -> dict:
    return {"ticker": SERIES, "ts": ts, "yes_ask": ask, "yes_bid": bid}


def _trades(n: int, start: int = 1000000, price: float = 95, side: str = "BUY"):
    return [_trade(start + i * 1000, price, side) for i in range(n)]


def _books(n: int, start: int = 1000000, cross: bool = True, base=(96, 94)):
    """Base book before the window plus one post-trade book per trade."""
    books = [_book(950000, *base)]
    for i in range(n):
        if cross:
            books.append(_book(start + i * 1000 + 1000, 94, 92))
        else:
            books.append(_book(start + i * 1000 + 1000, 96, 94))
    return books


def _settlement(ticker: str = SERIES, close_s: float = CLOSE_S,
                result: str = "yes") -> dict:
    return {"record_type": "settlement", "ticker": ticker,
            "result": result, "close_ts": close_s}


@pytest.fixture
def window(tmp_path, monkeypatch):
    """Write a 3-file dataset and point the module globals at it."""

    def _make(trades, books, settlements):
        s = _write_jsonl(tmp_path / "settlements.jsonl", settlements)
        b = _write_jsonl(tmp_path / "books.jsonl", books)
        t = _write_jsonl(tmp_path / "trades.jsonl", trades)
        monkeypatch.setattr(d, "SETTLEMENT_FILES", [str(s)])
        monkeypatch.setattr(d, "BOOK_FILES", {SERIES_ID: str(b),
                                             "KXETH15M": str(b)})
        monkeypatch.setattr(d, "TRADE_FILES", {SERIES_ID: str(t),
                                              "KXETH15M": str(t)})
        return s, b, t

    return _make


def _run_main() -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = d.main()
    return rc, buf.getvalue()


def _row(out: str, side: str = "BUY") -> list[str]:
    for line in out.splitlines():
        if line.startswith("KXBTC15M") and line.split()[3] == side:
            return line.split()
    return []


class TestPriceBand:
    @pytest.mark.parametrize(
        "price,expected",
        [
            (70, "70-80c"), (80, "70-80c"),
            (81, "81-90c"), (90, "81-90c"),
            (91, "91-99c"), (99, "91-99c"),
            (80.5, None), (90.5, None), (99.5, None),
            (69.99, None), (100, None), (0, None), (-1, None),
            (1e9, None),
        ],
    )
    def test_band_boundaries_and_holes(self, price, expected):
        assert d.price_band(price) == expected


class TestTimeBucket:
    @pytest.mark.parametrize(
        "secs,expected",
        [
            (0, "early"), (0.5, "early"), (299, "early"), (299.9, "early"),
            (300, "mid"), (899, "mid"),
            (900, "late"), (899999, "late"),
            (900000, None), (1e9, None), (-1, None),
        ],
    )
    def test_bucket_boundaries_and_open_upper(self, secs, expected):
        assert d.time_bucket(secs) == expected


class TestNearestBook:
    def test_empty_and_all_after_are_none(self):
        assert d.nearest_book_at_or_before([], 100) is None
        assert d.nearest_book_at_or_before([(200, 1, 2)], 100) is None

    def test_exact_timestamp_is_included(self):
        assert d.nearest_book_at_or_before([(100, 1, 2)], 100) == (100, 1, 2)

    def test_latest_at_or_before_wins(self):
        assert d.nearest_book_at_or_before(
            [(100, 1, 2), (150, 3, 4)], 200) == (150, 3, 4)

    def test_unsorted_input_returns_last_in_order_not_max_ts(self):
        # main() sorts before calling; the helper itself does not.
        assert d.nearest_book_at_or_before(
            [(100, 1, 2), (50, 3, 4)], 200) == (50, 3, 4)


class TestRealizedVol:
    def test_fewer_than_two_prices_is_zero(self):
        assert d.realized_vol_cps([(1000, 100, "BUY")], 2000) == 0.0

    def test_lookback_zero_is_zero(self):
        assert d.realized_vol_cps(
            [(1000, 100, "BUY"), (2000, 105, "BUY")], 2000, lookback_s=0) == 0.0

    def test_divisor_is_lookback_window_not_trade_span(self):
        # 5c move over 500ms of data, but the 30s window is the divisor
        assert d.realized_vol_cps(
            [(1000, 100, "BUY"), (1500, 105, "BUY")], 2000) == pytest.approx(5 / 30)

    def test_window_uses_full_lookback_not_last_trade(self):
        assert d.realized_vol_cps(
            [(1000, 100, "BUY"), (2000, 105, "BUY")], 2000) == pytest.approx(5 / 30)

    def test_lookback_custom(self):
        assert d.realized_vol_cps(
            [(1000, 100, "BUY"), (2000, 105, "BUY")], 2000, lookback_s=60
        ) == pytest.approx(5 / 60)

    def test_t0_and_ts_inclusive_later_excluded(self):
        trades = [(1000, 100, "BUY"), (2000, 105, "BUY"), (2100, 999, "BUY")]
        assert d.realized_vol_cps(trades, 2000) == pytest.approx(5 / 30)

    def test_before_window_included(self):
        trades = [(0, 100, "BUY"), (1900, 105, "BUY")]
        assert d.realized_vol_cps(trades, 2000) == pytest.approx(5 / 30)


class TestBinomPval:
    def test_zero_total_is_one_even_with_marks(self):
        assert d.binom_pval_gt50(5, 0) == 1.0
        assert d.binom_pval_gt50(0, 0) == 1.0

    def test_known_values(self):
        assert d.binom_pval_gt50(1, 1) == pytest.approx(0.31731050786291415)
        assert d.binom_pval_gt50(2, 2) == pytest.approx(0.15729920705028522)
        assert d.binom_pval_gt50(15, 20) == pytest.approx(0.025347318677468422)
        assert d.binom_pval_gt50(0, 10) == pytest.approx(0.0015654022580025018)

    def test_p_below_threshold_at_15_of_20_above_at_14_of_20(self):
        assert d.binom_pval_gt50(15, 20) < 0.05
        assert d.binom_pval_gt50(14, 20) > 0.05

    def test_negative_count_mirrors_positive_via_abs_z(self):
        # abs(z) means -1 counts like 11 for n=10 - no sign validation
        assert d.binom_pval_gt50(-1, 10) == pytest.approx(
            d.binom_pval_gt50(11, 10)
        )

    def test_marks_above_total_is_accepted(self):
        assert d.binom_pval_gt50(11, 10) < 0.05

    def test_negative_total_raises_value_error(self):
        with pytest.raises(ValueError):
            d.binom_pval_gt50(0, -1)


class TestLoadSettlements:
    def test_valid_rows_and_malformed_skipped(self, tmp_path):
        p = tmp_path / "s.jsonl"
        p.write_text("\n".join([
            '{"record_type":"settlement","ticker":"X-1","result":"yes","close_ts":1000.9}',
            '{"record_type":"settlement","ticker":"X-2","result":"no","close_ts":2000}',
            '{"record_type":"settlement","ticker":"","result":"yes","close_ts":3000}',
            '{"record_type":"settlement","ticker":"X-3","result":"YES","close_ts":4000}',
            '{"record_type":"settlement","ticker":"X-4","result":"yes"}',
            '{"record_type":"trade","ticker":"X-5","result":"yes","close_ts":5000}',
            'garbage',
            '',
        ]) + "\n", encoding="utf-8")
        loaded = d.load_settlements([str(p)])
        assert dict(loaded) == {
            "X-1": {1000900: "yes"},
            "X-2": {2000000: "no"},
        }

    def test_duplicate_close_last_wins(self, tmp_path):
        p = tmp_path / "s.jsonl"
        p.write_text(
            '{"record_type":"settlement","ticker":"X","result":"yes","close_ts":1000}\n'
            '{"record_type":"settlement","ticker":"X","result":"no","close_ts":1000}\n',
            encoding="utf-8",
        )
        assert dict(d.load_settlements([str(p)])) == {"X": {1000000: "no"}}

    def test_empty_file_is_empty_dict(self, tmp_path):
        p = tmp_path / "s.jsonl"
        p.write_text("", encoding="utf-8")
        assert dict(d.load_settlements([str(p)])) == {}

    def test_missing_file_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            d.load_settlements([str(tmp_path / "nope.jsonl")])

    def test_string_close_ts_not_validated_and_repeats(self, tmp_path):
        # close_ts * 1000 on a str repeats it 1000x -> 3000-digit key, no error
        p = tmp_path / "s.jsonl"
        p.write_text(
            '{"record_type":"settlement","ticker":"Z","result":"yes","close_ts":"3000"}\n',
            encoding="utf-8",
        )
        loaded = d.load_settlements([str(p)])
        keys = list(loaded["Z"])
        assert len(keys) == 1
        assert keys[0] == int("3000" * 1000)
        assert len(str(keys[0])) == 4000

    @pytest.mark.skipif(shutil.which("zstdcat") is None or shutil.which("zstd") is None,
                        reason="zstd tools not available")
    def test_zst_branch_and_mixed_list(self, tmp_path):
        raw = tmp_path / "s.jsonl"
        _write_jsonl(raw, [_settlement("Y", 2000.0)])
        zst = tmp_path / "s.jsonl.zst"
        subprocess.run(["zstd", "-q", "-f", str(raw), "-o", str(zst)], check=True)
        assert dict(d.load_settlements([str(zst)])) == {"Y": {2000000: "yes"}}
        mixed = tmp_path / "m.jsonl"
        _write_jsonl(mixed, [_settlement("Z", 3000.0)])
        merged = d.load_settlements([str(mixed), str(zst)])
        assert dict(merged) == {"Z": {3000000: "yes"}, "Y": {2000000: "yes"}}


class TestStreamEventsAndCollect:
    @pytest.fixture
    def events_file(self, tmp_path):
        p = tmp_path / "events.jsonl"
        p.write_text("\n".join([
            '{"ticker":"X","ts":0}',
            '{"ticker":"X","ts":1000}',
            '{"ticker":"X","ts":2000}',
            '{"ticker":"Y","ts":1500}',
            'not json',
            '',
            '{"ticker":"X"}',
        ]) + "\n", encoding="utf-8")
        return p

    def test_window_bounds_are_inclusive(self, events_file):
        got = [(r["ts"], r["ticker"]) for r in d.stream_events(str(events_file), "X", 1000, 2000)]
        assert got == [(1000, "X"), (2000, "X")]

    def test_interior_window_drops_boundaries(self, events_file):
        assert [r["ts"] for r in d.stream_events(str(events_file), "X", 1001, 1999)] == []

    def test_ticker_filter_malformed_and_blank_skipped(self, events_file):
        got = [r["ts"] for r in d.stream_events(str(events_file), "X", 0, 3000)]
        assert got == [0, 1000, 2000]

    def test_string_ts_raises_type_error_not_skipped(self, tmp_path):
        p = tmp_path / "e.jsonl"
        p.write_text('{"ticker":"X","ts":"1000"}\n', encoding="utf-8")
        with pytest.raises(TypeError):
            list(d.stream_events(str(p), "X", 0, 2000))

    def test_collect_books_truncates_floats_and_skips_missing(self, tmp_path):
        p = tmp_path / "b.jsonl"
        p.write_text(
            '{"ticker":"X","ts":1000,"yes_ask":100.9,"yes_bid":99.2}\n'
            '{"ticker":"X","ts":1001}\n'
            '{"ticker":"X","ts":1002,"yes_ask":null}\n'
            '{"ticker":"Y","ts":1003,"yes_ask":1,"yes_bid":0}\n'
            'not json\n',
            encoding="utf-8",
        )
        assert d.collect_books(str(p), "X", 0, 2000) == [(1000, 100, 99)]

    def test_collect_trades_truncates_and_skips(self, tmp_path):
        p = tmp_path / "t.jsonl"
        p.write_text(
            '{"ticker":"X","ts":1000,"price":100.9,"side":"BUY"}\n'
            '{"ticker":"X","ts":1001,"price":50}\n'
            '{"ticker":"X","ts":1002}\n'
            '{"ticker":"Y","ts":1003,"price":1,"side":"BUY"}\n'
            'not json\n',
            encoding="utf-8",
        )
        assert d.collect_trades(str(p), "X", 0, 2000) == [(1000, 100, "BUY")]

    def test_collect_trades_string_price_raises_value_error(self, tmp_path):
        p = tmp_path / "t.jsonl"
        p.write_text('{"ticker":"X","ts":1000,"price":"abc","side":"BUY"}\n',
                     encoding="utf-8")
        with pytest.raises(ValueError):
            d.collect_trades(str(p), "X", 0, 2000)


class TestMainIntegration:
    def test_pass_20of20(self, window):
        window(_trades(20), _books(20), [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        assert "VERDICT: PASS" in out
        assert "total trades: 20" in out
        assert "total markout cross: 20 (100.0%)" in out
        assert "PASS regimes: 1" in out

    def test_fail_0of20(self, window):
        window(_trades(20), _books(20, cross=False), [_settlement()])
        rc, out = _run_main()
        assert rc == 1
        assert "VERDICT: FAIL" in out
        assert "total markout cross: 0 (0.0%)" in out
        assert "FAIL regimes: 1" in out

    def test_p_threshold_14of20_fails(self, window):
        books = [_book(950000, 96, 94)]
        for i in range(20):
            books.append(_book(1000000 + i * 1000 + 1000,
                              94 if i < 14 else 96,
                              92 if i < 14 else 94))
        window(_trades(20), books, [_settlement()])
        rc, out = _run_main()
        assert rc == 1
        assert "VERDICT: FAIL" in out
        assert "70.0" in out  # 14/20 markout, p > 0.05

    def test_p_threshold_15of20_passes(self, window):
        books = [_book(950000, 96, 94)]
        for i in range(20):
            books.append(_book(1000000 + i * 1000 + 1000,
                              94 if i < 15 else 96,
                              92 if i < 15 else 94))
        window(_trades(20), books, [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        assert "VERDICT: PASS" in out
        assert "75.0" in out  # 15/20 markout, p < 0.05

    def test_subn_when_no_regime_passes_and_total_under_20(self, window):
        window(_trades(10), _books(10, cross=False), [_settlement()])
        rc, out = _run_main()
        assert rc == 1
        assert "VERDICT: SUB-N" in out
        assert "total trades: 10" in out

    def test_small_n_with_significant_regime_passes_not_subn(self, window):
        # 10 trades all cross: the code returns PASS, contradicting the
        # docstring's "SUB-N if total n_trades < 20"
        window(_trades(10), _books(10), [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        assert "VERDICT: PASS" in out
        assert "total trades: 10" in out

    def test_trade_before_first_book_is_skipped(self, window):
        trades = [_trade(900000)] + _trades(20)  # ts == t0, no book before
        window(trades, _books(20), [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        assert "total trades: 20" in out  # 21 seen, 1 skipped

    def test_conditioning_uses_spread_at_entry(self, window):
        # wide 10c book before the first trade: that entry is not conditioned
        books = [_book(950000, 105, 95)]
        for i in range(20):
            books.append(_book(1000000 + i * 1000 + 1000, 94, 92))
        window(_trades(20), books, [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        assert "conditioned trades: 19" in out
        assert "total trades: 20" in out
        buy = _row(out, "BUY")
        sell = _row(out, "SELL")
        assert buy[4] == "19" and buy[8] == "19"   # n_trades, cond_n
        assert sell[4] == "1"                      # the wide-spread entry

    def test_side_field_ignored_price_vs_mid(self, window):
        # every print says SELL but price 97 is above the 93 mid -> BUY cell
        trades = [_trade(1000000 + i * 1000, 97, "SELL") for i in range(20)]
        books = [_book(950000, 96, 94)]
        for i in range(20):
            books.append(_book(1000000 + i * 1000 + 1000, 94, 92))
        window(trades, books, [_settlement()])
        rc, out = _run_main()
        assert rc == 0
        buy = _row(out, "BUY")
        assert buy[4] == "20"
        assert _row(out, "SELL") == []

    def test_unknown_series_skipped_and_empty_settlements_subn(self, window):
        window([], [], [_settlement("FOO-1")])
        rc, out = _run_main()
        assert rc == 1
        assert "VERDICT: SUB-N" in out
        assert "windows simulated: 0" in out
        assert "total trades: 0" in out
