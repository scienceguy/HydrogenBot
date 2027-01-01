#!/usr/bin/env python3
"""Tests for scripts/hf_sweep.py - HF sweep core logic, boundaries, empty input.

Pure/mocked fixtures: constructed polars frames and mocked load()/parquet/open.
No real parquet, no writes to /opt/superbot (main()'s JSON path is redirected to
tmp_path), no live services.

Covers:
- entries(): band/window/price filtering, per-ticker first-row dedup (earliest
  minute), side-specific column (yes_ask vs no_ask), side returns only its legs,
  empty result is a height-0 frame (not None)
- metrics(): taker_fee quadratic-cent fee, taker_nofee, maker_ask1 (px-1 floored
  at 1, no fee); n/ev_c/total_c/win_rate; None for None/empty
- load(): dollars->cents conversion, no_ask = 100 - yes_bid, reads only the
  needed columns
- main(): mocked load + redirected JSON write -> configs sorted desc by ev_c,
  n>0, full key set, valid side/mode, prints rows/configs
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import polars as pl
import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/hf_sweep.py")
_spec = importlib.util.spec_from_file_location("hf_sweep", TOOL_PATH)
hf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hf)


@pytest.fixture
def df():
    """Cents-priced frame (post-load convention): yes_ask/no_ask in 0-100."""
    return pl.DataFrame({
        "ticker": ["A", "A", "B", "C", "D", "E"],
        "minute": [5, 8, 7, 3, 20, 4],
        "yes_bid": [50, 50, 90, 20, 10, 5],
        "yes_ask": [55, 60, 95, 25, 15, 500],
        "no_ask": [45, 40, 10, 80, 85, 995],
        "result": ["yes", "no", "yes", "no", "yes", "yes"],
    })


def _metrics_frame(px, win):
    return pl.DataFrame({
        "ticker": ["x"] * len(px),
        "result": ["yes" if w else "no" for w in win],
        "px": px,
        "win": win,
    })


# ---------------------------------------------------------------------------
# entries()
# ---------------------------------------------------------------------------

def test_entries_yes_band_window_dedupes_per_ticker(df):
    e = hf.entries(df, 50, 99, 1, 15, "yes")["yes"]
    assert e.height == 2
    assert sorted(e["ticker"].to_list()) == ["A", "B"]
    # A keeps its EARLIEST minute (5, px 55), not minute 8 (px 60)
    a_px = e.filter(pl.col("ticker") == "A")["px"].to_list()
    assert a_px == [55]
    assert e["win"].to_list() == [True, True]


def test_entries_no_uses_no_ask_column(df):
    # C's no_ask=80 is in band 70-99; its result "no" wins
    e = hf.entries(df, 70, 99, 1, 15, "no")["no"]
    assert e.height == 1
    assert e["ticker"].to_list() == ["C"]
    assert e["px"].to_list() == [80]
    assert e["win"].to_list() == [True]


def test_entries_either_returns_both_legs(df):
    ee = hf.entries(df, 50, 99, 1, 15, "either")
    assert set(ee) == {"yes", "no"}
    assert ee["yes"].height == 2  # A, B
    assert ee["no"].height == 1   # C


def test_entries_side_returns_only_requested_legs(df):
    assert set(hf.entries(df, 50, 99, 1, 15, "yes")) == {"yes"}
    assert set(hf.entries(df, 50, 99, 1, 15, "no")) == {"no"}


def test_entries_window_excludes_outside_minutes(df):
    # D is at minute 20, outside window 1-15 -> not in the yes result
    e = hf.entries(df, 50, 99, 1, 15, "yes")["yes"]
    assert "D" not in set(e["ticker"].to_list())


def test_entries_band_excludes_high_price(df):
    # E has yes_ask 500, outside band 50-99 -> excluded; only A, B remain
    e = hf.entries(df, 50, 99, 1, 15, "yes")["yes"]
    assert "E" not in set(e["ticker"].to_list())
    assert sorted(e["ticker"].to_list()) == ["A", "B"]


def test_entries_band_exact_boundary(df):
    # band 55-55: A px 55 included, B 95 / E 500 excluded
    e = hf.entries(df, 55, 55, 1, 15, "yes")["yes"]
    assert e.height == 1
    assert e["ticker"].to_list() == ["A"]


def test_entries_no_match_returns_empty_frame_not_none(df):
    # band 96-99 excludes B (95) and everything else -> height 0, not None
    e = hf.entries(df, 96, 99, 1, 15, "yes")["yes"]
    assert e is not None
    assert e.height == 0
    assert hf.metrics(e, "taker_fee") is None


# ---------------------------------------------------------------------------
# metrics()
# ---------------------------------------------------------------------------

def test_metrics_taker_fee_math():
    # px 60/40, one win one loss; fee = ceil(0.07*px*(100-px)/100)=2 each
    e = _metrics_frame([60.0, 40.0], [True, False])
    m = hf.metrics(e, "taker_fee")
    assert m["n"] == 2
    assert m["ev_c"] == pytest.approx(-2.0)
    assert m["total_c"] == pytest.approx(-4.0)
    assert m["win_rate"] == pytest.approx(0.5)


def test_metrics_taker_nofee_zero_ev_on_breakeven_set():
    e = _metrics_frame([60.0, 40.0], [True, False])
    m = hf.metrics(e, "taker_nofee")
    assert m["ev_c"] == pytest.approx(0.0)
    assert m["total_c"] == pytest.approx(0.0)


def test_metrics_maker_ask1_better_than_taker():
    e = _metrics_frame([60.0, 40.0], [True, False])
    maker = hf.metrics(e, "maker_ask1")
    nofee = hf.metrics(e, "taker_nofee")
    assert maker["ev_c"] == pytest.approx(1.0)   # px-1 on both legs
    assert maker["total_c"] == pytest.approx(2.0)
    assert maker["ev_c"] > nofee["ev_c"]


def test_metrics_none_and_empty_return_none():
    assert hf.metrics(None, "taker_fee") is None
    assert hf.metrics(_metrics_frame([], []), "taker_fee") is None


def test_metrics_win_rate_all_win():
    e = _metrics_frame([50.0, 60.0], [True, True])
    assert hf.metrics(e, "taker_nofee")["win_rate"] == pytest.approx(1.0)


def test_metrics_maker_px_floored_at_one():
    # px 0.5 -> maker px max(0.5-1, 1) = 1 -> net 99; no-fee would be 99.5
    e = _metrics_frame([0.5], [True])
    assert hf.metrics(e, "maker_ask1")["ev_c"] == pytest.approx(99.0)
    assert hf.metrics(e, "taker_nofee")["ev_c"] == pytest.approx(99.5)


# ---------------------------------------------------------------------------
# load()
# ---------------------------------------------------------------------------

def test_load_converts_dollars_to_cents_and_no_ask(monkeypatch):
    dollars = pl.DataFrame({
        "ticker": ["A", "B"],
        "minute": [1, 2],
        "yes_bid": [0.50, 0.90],
        "yes_ask": [0.55, 0.95],
        "result": ["yes", "no"],
    })
    monkeypatch.setattr(hf.glob, "glob", lambda pat: ["/fake/x.parquet"])
    monkeypatch.setattr(hf.pl, "read_parquet", lambda paths, columns: dollars)
    out = hf.load()
    assert out["yes_bid"].to_list() == [50.0, 90.0]
    assert all(abs(a - b) < 1e-9 for a, b in zip(out["yes_ask"].to_list(), [55.0, 95.0]))
    assert out["no_ask"].to_list() == [50.0, 10.0]  # 100 - yes_bid
    assert set(out.columns) == {"ticker", "minute", "yes_bid", "yes_ask", "result", "no_ask"}


def test_load_reads_only_needed_columns(monkeypatch):
    captured = {}

    def fake_read(paths, columns):
        captured["columns"] = columns
        return pl.DataFrame({
            "ticker": ["A"], "minute": [1],
            "yes_bid": [0.5], "yes_ask": [0.6], "result": ["yes"],
        })

    monkeypatch.setattr(hf.glob, "glob", lambda pat: ["/fake/x.parquet"])
    monkeypatch.setattr(hf.pl, "read_parquet", fake_read)
    hf.load()
    assert captured["columns"] == ["ticker", "minute", "yes_bid", "yes_ask", "result"]


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def test_main_writes_sorted_json_with_full_keys(tmp_path, monkeypatch, capsys):
    small = pl.DataFrame({
        "ticker": ["A", "A", "B", "C"],
        "minute": [5, 8, 7, 3],
        "yes_bid": [50, 50, 90, 20],
        "yes_ask": [55, 60, 95, 25],
        "no_ask": [45, 40, 10, 80],
        "result": ["yes", "no", "yes", "no"],
    })
    monkeypatch.setattr(hf, "load", lambda: small)
    out_json = tmp_path / "results.json"
    real_open = open

    def fake_open(file, mode="r", *a, **k):
        if str(file).endswith("hf_sweep_results.json"):
            return real_open(out_json, mode, *a, **k)
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)
    hf.main()
    capsys.readouterr()

    rows = json.loads(out_json.read_text())
    assert rows, "expected at least one config"
    evs = [r["ev_c"] for r in rows]
    assert evs == sorted(evs, reverse=True), "rows not sorted desc by ev_c"
    assert all(r["n"] > 0 for r in rows)
    required = {"band", "window", "side", "leg", "mode", "n", "ev_c", "total_c", "win_rate"}
    assert all(required <= set(r) for r in rows)
    assert all(r["mode"] in hf.MODES and r["side"] in hf.SIDES for r in rows)
    assert all(isinstance(r["band"], list) and isinstance(r["window"], list) for r in rows)


def test_main_prints_rows_and_configs(tmp_path, monkeypatch, capsys):
    small = pl.DataFrame({
        "ticker": ["A", "B"],
        "minute": [5, 7],
        "yes_bid": [50, 90],
        "yes_ask": [55, 95],
        "no_ask": [45, 10],
        "result": ["yes", "yes"],
    })
    monkeypatch.setattr(hf, "load", lambda: small)
    out_json = tmp_path / "results.json"
    real_open = open

    def fake_open(file, mode="r", *a, **k):
        if str(file).endswith("hf_sweep_results.json"):
            return real_open(out_json, mode, *a, **k)
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)
    hf.main()
    out = capsys.readouterr().out
    assert "rows:" in out and "tickers:" in out
    assert "configs:" in out
    assert "%9s" not in out  # header formatted, not a literal