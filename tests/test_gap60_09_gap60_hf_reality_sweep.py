#!/usr/bin/env python3
"""GAP60-09: unit tests for scripts/hf_reality_sweep.py.

Covers:
  * load(): price scaling to 0-100, no_ask derivation, per-ticker forward
    columns (n1/n2 next-minute and next-two-min min), sorted output, merging
    multiple parquet files.
  * first_entry(): inclusive band/window bounds, first qualifying minute per
    ticker, yes/no leg selection, no-match -> empty frame.
  * taker_metrics(): fee ceil, net, EV/total/win-rate, None on empty.
  * maker_metrics(): fill horizon 1 vs 2, null forward columns, leg column
    selection, zero-fill dict, unknown-horizon fallback.
  * main(): 224-row JSON (14 bands x 8 windows x 2 legs), stdout sections and
    the positive-EV summary, and the hardcoded output path (intercepted).

DRY-only: HF is monkeypatched to tmp_path with parquet files written there;
the hardcoded output path is intercepted with builtins.open into tmp_path.
No live network/keys/services and no writes outside tmp_path.

REPORTED GAPS (not fixed; production edits are out of scope, pinned not
worked around):
  G1: main() crashes with TypeError when ANY (band, window, leg) has zero
      entries, because top() dereferences r["taker"]["n"] on a None entry.
      The JSON is written before the crash but the process dies before any
      result is printed.
  G2: main()/load() on an empty tape directory raises an uncaught polars
      ComputeError ("empty input: paths: []") instead of an empty result.
  G3: maker_metrics(horizon=3) silently falls back to the horizon-2 columns
      (only horizon 1 and 2 are special-cased).
"""

from __future__ import annotations

import builtins
import importlib.util
import json
import pathlib

import pytest

TOOL_PATH = pathlib.Path("/opt/HydrogenBot/scripts/hf_reality_sweep.py")
TARGET = "/opt/superbot/hf_reality_results.json"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "hf_reality_sweep_gap60_09", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()
pl = CM.pl

_SCHEMA = {
    "ticker": pl.Utf8,
    "minute": pl.Int64,
    "yes_bid": pl.Float64,
    "yes_ask": pl.Float64,
    "result": pl.Utf8,
}


def _write_tape(path, rows, name="all.parquet"):
    path = pathlib.Path(path)
    path.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, orient="row", schema=_SCHEMA).write_parquet(path / name)
    return path


def _tape(monkeypatch, tmp_path, rows, name="all.parquet"):
    root = _write_tape(tmp_path, rows, name)
    monkeypatch.setattr(CM, "HF", str(root))
    return root


def _f(x):
    return None if x is None else float(x)


def _e(rows, leg="yes"):
    """Build a first_entry-shaped frame; win = (result == leg)."""
    data = [
        (t, r, _f(a), _f(n1y), _f(n2y), _f(n1n), _f(n2n), r == leg)
        for (t, r, a, n1y, n2y, n1n, n2n) in rows
    ]
    return pl.DataFrame(data, orient="row", schema={
        "ticker": pl.Utf8, "result": pl.Utf8, "ask": pl.Float64,
        "n1y": pl.Float64, "n2y": pl.Float64, "n1n": pl.Float64,
        "n2n": pl.Float64, "win": pl.Boolean,
    })


def _fake_open_capture(tmp_path, sink):
    real = builtins.open

    def fake(p, *a, **k):
        sink.append(str(p))
        if str(p) == TARGET:
            return real(str(pathlib.Path(tmp_path) / "captured_results.json"), "w")
        return real(p, *a, **k)

    return fake


def _row(df, ticker, minute):
    return df.filter(
        (pl.col("ticker") == ticker) & (pl.col("minute") == minute)
    ).row(0, named=True)


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_constants_pinned(self):
        assert CM.FEE_RATE == 0.07
        assert CM.BANDS == [
            (98, 99), (97, 99), (96, 99), (95, 99), (93, 99), (90, 99),
            (85, 99), (80, 99), (75, 99), (70, 99), (70, 95), (60, 95),
            (50, 95), (15, 55),
        ]
        assert CM.WINDOWS == [
            (3, 9), (6, 11), (1, 15), (4, 12), (10, 15), (11, 14),
            (13, 15), (1, 14),
        ]
        assert CM.HF == "/opt/superbot/hf_data/quote_history"


# ---------------------------------------------------------------------------
# load()
# ---------------------------------------------------------------------------

class TestLoad:
    def test_load_scales_and_builds_forward_columns(self, monkeypatch, tmp_path):
        rows = [
            ("ABC", 0, 0.95, 0.96, "yes"),
            ("ABC", 1, 0.95, 0.97, "no"),
            ("ABC", 2, 0.94, 0.98, "yes"),
            ("ABC", 3, 0.95, 0.99, "yes"),
            ("ABC", 4, 0.96, 1.00, "no"),
            ("XYZ", 0, 0.50, 0.51, "yes"),
            ("XYZ", 1, 0.51, 0.52, "no"),
        ]
        _tape(monkeypatch, tmp_path, rows)
        d = CM.load()
        assert d.height == 7
        assert d["ticker"].to_list() == [
            "ABC", "ABC", "ABC", "ABC", "ABC", "XYZ", "XYZ"
        ]

        r0 = _row(d, "ABC", 0)
        assert r0["yes_bid"] == 95.0 and r0["yes_ask"] == 96.0
        assert r0["no_ask"] == 5.0  # 100 - yes_bid
        assert r0["n1_yes"] == 97.0
        assert r0["n2_yes"] is None  # rolling window not full at index 0
        assert r0["n1_no"] == 5.0
        assert r0["n2_no"] is None

        r1 = _row(d, "ABC", 1)
        assert r1["n1_yes"] == 98.0
        assert r1["n2_yes"] == 97.0  # min(98, 99)
        assert r1["n1_no"] == 6.0   # no_ask at minute 2
        assert r1["n2_no"] == 5.0   # min(6, 5)

        r4 = _row(d, "ABC", 4)  # last minute: no future
        assert r4["n1_yes"] is None and r4["n2_yes"] is None
        assert r4["n1_no"] is None and r4["n2_no"] is None

        xyz0 = _row(d, "XYZ", 0)
        assert xyz0["n1_yes"] == 52.0
        assert xyz0["n2_yes"] is None

    def test_load_merges_multiple_files(self, monkeypatch, tmp_path):
        a = [("ABC", 0, 0.95, 0.96, "yes"), ("ABC", 1, 0.95, 0.97, "no")]
        b = [("XYZ", 0, 0.50, 0.51, "yes"), ("XYZ", 1, 0.51, 0.52, "no")]
        _write_tape(tmp_path, a, "all_15m.parquet")
        _write_tape(tmp_path, b, "all_1h.parquet")
        monkeypatch.setattr(CM, "HF", str(tmp_path))
        d = CM.load()
        assert d.height == 4
        assert set(d["ticker"].to_list()) == {"ABC", "XYZ"}

    def test_load_empty_directory_is_gap(self, monkeypatch, tmp_path):
        # GAP (reported, not fixed): an empty tape directory makes
        # pl.read_parquet([]) raise an uncaught polars ComputeError instead
        # of returning an empty frame. Pinned, not worked around.
        monkeypatch.setattr(CM, "HF", str(tmp_path))
        with pytest.raises(pl.exceptions.ComputeError, match="empty input"):
            CM.load()


# ---------------------------------------------------------------------------
# first_entry()
# ---------------------------------------------------------------------------

class TestFirstEntry:
    def test_first_entry_takes_first_qualifying_minute_per_ticker(
        self, monkeypatch, tmp_path
    ):
        rows = [
            ("ABC", 0, 0.95, 0.96, "yes"),
            ("ABC", 1, 0.95, 0.97, "no"),
            ("ABC", 2, 0.94, 0.98, "yes"),
            ("XYZ", 0, 0.95, 0.99, "yes"),
            ("XYZ", 1, 0.95, 0.97, "no"),
        ]
        _tape(monkeypatch, tmp_path, rows)
        d = CM.load()
        e = CM.first_entry(d, 95, 99, 0, 5, "yes")
        assert e.height == 2  # one row per ticker, not one per minute
        assert set(e["ticker"].to_list()) == {"ABC", "XYZ"}
        asks = dict(zip(e["ticker"].to_list(), e["ask"].to_list()))
        assert asks == {"ABC": 96.0, "XYZ": 99.0}  # earliest qualifying
        abc = e.filter(pl.col("ticker") == "ABC").row(0, named=True)
        assert abc["win"] is True  # result "yes" for the yes leg
        assert abc["n1y"] == 97.0
        assert abc["n2y"] is None  # rolling boundary at index 0

    def test_first_entry_band_and_window_bounds_are_inclusive(
        self, monkeypatch, tmp_path
    ):
        rows = [
            ("T1", 0, 0.95, 0.95, "yes"),
            ("T1", 1, 0.95, 0.99, "yes"),
            ("T1", 2, 0.95, 0.94, "yes"),
            ("T1", 3, 0.95, 1.00, "yes"),
            ("T2", 0, 0.95, 1.00, "yes"),
        ]
        _tape(monkeypatch, tmp_path, rows)
        d = CM.load()
        # b0/b1 and w0/w1 inclusive: T1 minute 0 (ask 95) and minute 1 (99)
        e1 = CM.first_entry(d, 95, 99, 0, 2, "yes")
        assert e1.height == 1 and e1["ticker"].to_list() == ["T1"]
        assert e1["ask"].to_list() == [95.0]  # T2 ask 100 excluded
        # single-minute window w0 == w1 == 1 and b1 == 99
        e2 = CM.first_entry(d, 95, 99, 1, 1, "yes")
        assert e2.height == 1
        assert e2["ask"].to_list() == [99.0]

    def test_first_entry_no_leg_uses_no_ask_and_no_result(
        self, monkeypatch, tmp_path
    ):
        rows = [
            ("T1", 0, 0.60, 0.95, "no"),
            ("T1", 1, 0.60, 0.96, "yes"),
        ]
        _tape(monkeypatch, tmp_path, rows)
        d = CM.load()
        e = CM.first_entry(d, 35, 45, 0, 1, "no")
        assert e.height == 1
        r = e.row(0, named=True)
        assert r["ask"] == 40.0  # no_ask = 100 - yes_bid
        assert r["win"] is True  # result "no" for the no leg
        # the yes leg sees no entry in 35-45 (yes_ask is 95/96)
        assert CM.first_entry(d, 35, 45, 0, 1, "yes").height == 0

    def test_first_entry_no_match_is_empty_and_metrics_return_none(
        self, monkeypatch, tmp_path
    ):
        rows = [("T1", 0, 0.95, 0.96, "yes")]
        _tape(monkeypatch, tmp_path, rows)
        d = CM.load()
        e = CM.first_entry(d, 0, 1, 0, 0, "yes")
        assert e.height == 0
        assert CM.taker_metrics(e) is None
        assert CM.maker_metrics(e, 1, "yes") is None


# ---------------------------------------------------------------------------
# taker_metrics()
# ---------------------------------------------------------------------------

class TestTakerMetrics:
    def test_taker_metrics_none_on_empty(self):
        e = _e([])
        assert e.height == 0
        assert CM.taker_metrics(e) is None

    def test_taker_metrics_fee_ceil_and_net(self):
        # ask 50: fee = ceil(0.07*50*50/100) = ceil(1.75) = 2
        e = _e([("T", "yes", 50.0, None, None, None, None)])
        m = CM.taker_metrics(e)
        assert m == {"n": 1, "ev_c": 48.0, "total_c": 48.0, "win_rate": 1.0}

    def test_taker_metrics_mixed_win_loss(self):
        # ask 50 win -> 48; ask 10 loss -> fee ceil(0.63)=1 -> -11
        e = _e([
            ("T1", "yes", 50.0, None, None, None, None),
            ("T2", "no", 10.0, None, None, None, None),
        ])
        m = CM.taker_metrics(e)
        assert m["n"] == 2
        assert m["ev_c"] == 18.5
        assert m["total_c"] == 37.0
        assert m["win_rate"] == 0.5

    def test_taker_metrics_ask_100_has_zero_fee(self):
        # ask 100: fee ceil(0) = 0, net 0 on a win
        e = _e([("T", "yes", 100.0, None, None, None, None)])
        m = CM.taker_metrics(e)
        assert m["ev_c"] == 0.0
        assert m["total_c"] == 0.0
        assert m["win_rate"] == 1.0


# ---------------------------------------------------------------------------
# maker_metrics()
# ---------------------------------------------------------------------------

class TestMakerMetrics:
    def test_maker_metrics_no_fills_returns_zero_dict(self):
        # ask 98 -> rest price 97; next ask 100 never reaches 97
        e = _e([("T", "yes", 98.0, 100.0, None, None, None)])
        assert CM.maker_metrics(e, 1, "yes") == {
            "n_fill": 0, "fill_rate": 0.0, "ev_c": 0.0,
            "win_rate_fill": 0.0, "total_c": 0.0,
        }

    def test_maker_metrics_horizon1_vs_horizon2(self):
        # T1: n1y 100 (no fill), n2y 97 (fills at horizon 2)
        # T2: n1y 97 and n2y 97 (fills at both)
        e = _e([
            ("T1", "yes", 98.0, 100.0, 97.0, None, None),
            ("T2", "yes", 98.0, 97.0, 97.0, None, None),
        ])
        h1 = CM.maker_metrics(e, 1, "yes")
        h2 = CM.maker_metrics(e, 2, "yes")
        assert h1["n_fill"] == 1 and h1["fill_rate"] == 0.5
        assert h1["ev_c"] == 3.0 and h1["total_c"] == 3.0
        assert h2["n_fill"] == 2 and h2["fill_rate"] == 1.0
        assert h2["ev_c"] == 3.0 and h2["total_c"] == 6.0

    def test_maker_metrics_null_forward_counts_in_denominator(self):
        # T1 has no next minute (never fills but counts in n_all)
        # T2 fills at ask-1
        e = _e([
            ("T1", "yes", 98.0, None, None, None, None),
            ("T2", "yes", 98.0, 96.0, None, None, None),
        ])
        m = CM.maker_metrics(e, 1, "yes")
        assert m["n_fill"] == 1
        assert m["fill_rate"] == 0.5  # 1 of 2 entries, null included
        assert m["ev_c"] == 3.0 and m["total_c"] == 3.0

    def test_maker_metrics_leg_no_uses_no_columns(self):
        # T1: yes column 100 (no fill), no column 90 (fills at 97)
        # T2: yes column 96 (fills), no column None (no fill)
        rows = [
            ("T1", 98.0, 100.0, None, 90.0, None),
            ("T2", 98.0, 96.0, None, None, None),
        ]
        e_no = _e([(t, "no", a, n1y, n2y, n1n, n2n)
                   for (t, a, n1y, n2y, n1n, n2n) in rows], leg="no")
        e_yes = _e([(t, "yes", a, n1y, n2y, n1n, n2n)
                    for (t, a, n1y, n2y, n1n, n2n) in rows], leg="yes")
        no = CM.maker_metrics(e_no, 1, "no")
        yes = CM.maker_metrics(e_yes, 1, "yes")
        assert no["n_fill"] == 1 and no["fill_rate"] == 0.5
        assert no["ev_c"] == 3.0 and no["total_c"] == 3.0
        assert yes["n_fill"] == 1 and yes["fill_rate"] == 0.5
        assert yes["ev_c"] == 3.0 and yes["total_c"] == 3.0

    def test_maker_metrics_unknown_horizon_falls_back_to_two(self):
        # GAP (reported, not fixed): horizon 3 is not special-cased, so it
        # silently uses the horizon-2 columns. Pinned, not worked around.
        e = _e([
            ("T1", "yes", 98.0, 100.0, 97.0, None, None),
            ("T2", "yes", 98.0, 97.0, 97.0, None, None),
        ])
        assert CM.maker_metrics(e, 3, "yes") == CM.maker_metrics(e, 2, "yes")
        assert CM.maker_metrics(e, 3, "yes") != CM.maker_metrics(e, 1, "yes")


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def _full_rows():
    """28 tickers x 16 minutes covering every band on both legs.

    Y tickers carry the yes_ask levels; N tickers carry the no_ask levels
    (no_ask = 100 - yes_bid). Every (band, window, leg) then has >=1 entry,
    so main() takes its happy path.
    """
    levels = [99, 98, 97, 96, 95, 94, 92, 88, 82, 78, 72, 65, 55, 20]
    rows = []
    for i, lvl in enumerate(levels):
        t = "Y%02d" % i
        for minute in range(16):
            rows.append((t, minute, (lvl - 1) / 100.0, lvl / 100.0,
                         "yes" if (minute + i) % 2 == 0 else "no"))
    for i, lvl in enumerate(levels):
        t = "N%02d" % i
        bid = (100 - lvl) / 100.0
        for minute in range(16):
            rows.append((t, minute, bid, 0.99,
                         "no" if (minute + i) % 2 == 0 else "yes"))
    return rows


class TestMain:
    def test_main_writes_json_and_prints_sections(
        self, monkeypatch, tmp_path, capsys
    ):
        _tape(monkeypatch, tmp_path, _full_rows())
        sink = []
        monkeypatch.setattr(builtins, "open", _fake_open_capture(tmp_path, sink))
        CM.main()
        out = capsys.readouterr().out

        assert sink == [TARGET]  # the only write is the intercepted JSON
        captured = json.loads(
            (pathlib.Path(tmp_path) / "captured_results.json").read_text()
        )
        assert len(captured) == 224  # 14 bands x 8 windows x 2 legs
        for r in captured:
            assert set(r) == {"band", "window", "leg", "taker", "maker", "maker2"}
            assert isinstance(r["band"], list) and len(r["band"]) == 2
            assert isinstance(r["window"], list) and len(r["window"]) == 2
            assert r["leg"] in ("yes", "no")
            assert r["taker"] is not None  # happy path: no zero-entry config
            assert set(r["taker"]) == {"n", "ev_c", "total_c", "win_rate"}

        lines = out.splitlines()
        assert lines[0] == "rows: 448 tickers: 28"
        assert any("=== TAKER (fee paid)" in ln for ln in lines)
        assert any("MAKER fill within 1 min (strict, informed flow)" in ln
                   for ln in lines)
        assert any("MAKER fill within 2 min" in ln for ln in lines)
        assert any("positive-EV (n>200): taker 0/224 | maker1min 0/224 | "
                   "maker2min 0/224" in ln for ln in lines)

    def test_main_crashes_when_a_config_has_zero_entries(
        self, monkeypatch, tmp_path, capsys
    ):
        # GAP (reported, not fixed): with one config empty, top() dereferences
        # r["taker"]["n"] on None -> TypeError and the process dies before
        # printing any result (the JSON is already written). Pinned.
        rows = [("T0", m, 0.95, 0.95, "yes") for m in range(16)]
        _tape(monkeypatch, tmp_path, rows)
        sink = []
        monkeypatch.setattr(builtins, "open", _fake_open_capture(tmp_path, sink))
        with pytest.raises(TypeError, match="NoneType"):
            CM.main()
        out = capsys.readouterr().out
        assert "rows: 16 tickers: 1" in out
        assert any("=== TAKER (fee paid)" in ln for ln in out.splitlines())
        captured = json.loads(
            (pathlib.Path(tmp_path) / "captured_results.json").read_text()
        )
        assert len(captured) == 224
        assert any(r["taker"] is None for r in captured)

    def test_main_empty_directory_raises(self, monkeypatch, tmp_path, capsys):
        # GAP (reported, not fixed): empty tape -> uncaught polars ComputeError
        # from load() before any output. Pinned.
        monkeypatch.setattr(CM, "HF", str(tmp_path))
        sink = []
        monkeypatch.setattr(builtins, "open", _fake_open_capture(tmp_path, sink))
        with pytest.raises(pl.exceptions.ComputeError, match="empty input"):
            CM.main()
        assert sink == []  # nothing written before the load failure