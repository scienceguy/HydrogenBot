#!/usr/bin/env python3
"""GAP60-02: scripts/hf_gate_index.py - index-priced replay of the gate sweep.

The script is a monolithic analysis driver (no functions; runs at import). It
reuses scripts/hf_gate_sweep.py's load()/eval_cfg() and swaps ONE input: the
spot price. Its testable inline logic is exercised here by executing the real
script with:
  * the external `sweep` module mocked (spec injection for the hardcoded
    /opt/superbot path) so load()/eval_cfg()/BANDS/WINDOWS/MARGINS are synthetic,
  * a synthetic BRTI settlement-index jsonl (--brti),
  * sys.argv patched,
and asserting on the printed report: day parsing/filter, per-coin last-tick-at-
or-before lookup (np.searchsorted side="right" - 1), ts seconds-vs-ms
normalization, the basis-bps formula, the index-priced fair value (corr 1 when
the log matches the formula), the per-coin missing-tick warning, the
"no rows carry an index" SystemExit, malformed BRTI skipping, and the grid loop.

DRY only, no live network/keys/services. Production read-only (runpy, never edited).
"""
from __future__ import annotations

import contextlib
import importlib.abc
import importlib.util
import io
import json
import re
import runpy
import sys
import tempfile
import types
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from scipy.special import ndtr

HF_GATE = Path(__file__).resolve().parents[1] / "scripts" / "hf_gate_index.py"
SWEEP_PATH = "/opt/superbot/scripts/hf_gate_sweep.py"


# --- fake sweep module -----------------------------------------------------


class _FakeLoader(importlib.abc.Loader):
    def __init__(self, attrs):
        self.attrs = attrs

    def create_module(self, spec):
        return types.ModuleType(spec.name)

    def exec_module(self, mod):
        for k, v in self.attrs.items():
            setattr(mod, k, v)


def _fake_spec(attrs):
    return importlib.util.spec_from_loader("hf_gate_sweep", _FakeLoader(attrs))


def _z(spot, strike, vol, mins):
    d = vol * 1.0 * np.sqrt(mins)
    return (np.log(spot / strike) - 0.5 * d * d) / d


def _row(ticker, coin, ts, spot, strike=100.0, vol=0.05, mins=10.0, fv=None):
    if fv is None:
        fv = float(ndtr(_z(spot, strike, vol, mins)))
    return {"ticker": ticker, "coin": coin, "ts": ts, "current_price": spot,
            "strike_price": strike, "volatility_per_min": vol,
            "minutes_remaining": mins, "fair_value_prob_up": fv}


def run_hf_gate(monkeypatch, brti_lines, fv_rows, days="2025-11-26",
                eval_cfg=None, bands=(((85, 99), (0, 5)),),
                windows=((0, 5),), margins=(0.05,)):
    """Execute the real script with mocked sweep + synthetic BRTI; return stdout."""
    tmp = Path(tempfile.mkdtemp(prefix="hf_gap60_02_"))
    brti = tmp / "brti.jsonl"
    # empty-string entries mean a blank line in the file (the script skips them)
    lines = ["" if (l is None or l == "") else json.dumps(l) for l in brti_lines]
    brti.write_text("\n".join(lines) + "\n", encoding="ascii")

    def load():
        return pl.DataFrame(fv_rows)

    if eval_cfg is None:
        def eval_cfg(j, b0, b1, w0, w1, margin, mode):
            return {"n": 25, "ev_c": 1.0, "win_rate": 0.6, "total_c": 100.0}

    fake = {"load": load, "eval_cfg": eval_cfg, "BANDS": list(bands),
            "WINDOWS": list(windows), "MARGINS": list(margins)}
    real_sfl = importlib.util.spec_from_file_location

    def fake_sfl(name, location, *a, **k):
        if location == SWEEP_PATH:
            return _fake_spec(fake)
        return real_sfl(name, location, *a, **k)

    monkeypatch.setattr(importlib.util, "spec_from_file_location", fake_sfl)
    monkeypatch.setattr(sys, "argv",
                        ["hf_gate_index.py", "--days", days,
                         "--brti", str(brti), "--label", "TEST"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        runpy.run_path(str(HF_GATE), run_name="__main__")
    return buf.getvalue()


BASIS_RE = re.compile(
    r"composite-minus-index basis \(bps\): median=([+-][\d.]+) mean=([+-][\d.]+) "
    r"p10=([+-][\d.]+) p90=([+-][\d.]+) share>0=([\d.]+)%")
COIN_RE = re.compile(
    r"  (\w+)\s+n=\s*(\d+)\s+median=\s*([+-][\d.]+)bps\s+mean=\s*([+-][\d.]+)bps"
    r"\s+p10=\s*([+-][\d.]+)\s+p90=\s*([+-][\d.]+)\s+share>0=\s*([\d.]+)%")
ROWS_RE = re.compile(r"TEST rows: (\d+)  tickers: (\d+)")
INDEXED_RE = re.compile(r"rows with index: (\d+)/(\d+)")
WARN_RE = re.compile(r"WARNING: no index ticks for coin (\w+)")
POS_RE = re.compile(r"index-priced taker configs positive \(n>=20, test days\): (\d+) / (\d+)")


def _basis(out):
    m = BASIS_RE.search(out)
    assert m, f"basis line not found in:\n{out}"
    return {k: float(v) for k, v in zip(
        ("median", "mean", "p10", "p90", "share"), m.groups())}


def _coins(out):
    return {c: dict(n=int(n), median=float(med), mean=float(mean),
                   p10=float(p10), p90=float(p90), share=float(sh))
            for c, n, med, mean, p10, p90, sh in COIN_RE.findall(out)}


# --- BTC-only basis formula + day filter ------------------------------------

BTC_TICKS = [
    {"asset": "BTC", "time": 1700000000000, "value": 100.0},
    {"asset": "BTC", "time": 1700000100000, "value": 101.0},
    {"asset": "BTC", "time": 1700000200000, "value": 102.0},
]


def test_basis_bps_formula_and_day_filter(monkeypatch):
    # 6 input rows; 2 must be filtered (non-test day + malformed ticker).
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),
        _row("KXBTC15M-25NOV260001", "BTC", 1700000150000, 101.20),
        _row("KXBTC15M-25NOV260002", "BTC", 1700000250000, 102.90),
        _row("KXBTC15M-25NOV260003", "BTC", 1700000050, 100.70),        # seconds
        _row("KXBTC15M-25NOV2700000000", "BTC", 1700000300000, 999.0),  # non-test day
        _row("KXBTC15M-BAD000000", "BTC", 1700000400000, 888.0),         # malformed
    ]
    out = run_hf_gate(monkeypatch, BTC_TICKS, rows)
    assert ROWS_RE.search(out).groups() == ("4", "4")  # 2 filtered
    assert _coins(out)["BTC"]["n"] == 4
    # independent basis over the 4 kept gaps: 50, 19.802, 88.235, 70
    gaps = np.array([50.0, 10000 * (101.20 - 101.0) / 101.0,
                     10000 * (102.90 - 102.0) / 102.0, 70.0])
    b = _basis(out)
    assert b["median"] == pytest.approx(np.median(gaps), abs=0.05)
    assert b["mean"] == pytest.approx(np.mean(gaps), abs=0.05)
    assert b["p10"] == pytest.approx(np.percentile(gaps, 10), abs=0.05)
    assert b["p90"] == pytest.approx(np.percentile(gaps, 90), abs=0.05)
    assert b["share"] == 100.0
    assert b["median"] < 200.0  # filtered 999/888 did not leak in


def test_ts_seconds_and_ms_are_equivalent(monkeypatch):
    # same instant, one ts in seconds (<1e12) one in ms (>1e12), same spot
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),  # ms
        _row("KXBTC15M-25NOV260001", "BTC", 1700000050, 100.50),     # seconds -> *1000
    ]
    out = run_hf_gate(monkeypatch, BTC_TICKS, rows)
    b = _basis(out)
    assert b["median"] == pytest.approx(50.0, abs=0.05)  # both idx 100 -> gap 50
    assert _coins(out)["BTC"]["n"] == 2


# --- per-coin index lookup (the BRTI-mixup the docstring warns about) ------


def test_per_coin_lookup_uses_each_coins_own_ticks(monkeypatch):
    brti = BTC_TICKS + [
        {"asset": "ETH", "time": 1700000050000, "value": 2000.0},
        {"asset": "ETH", "time": 1700000150000, "value": 2100.0},
    ]
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000150000, 101.50),   # idx 101
        _row("KXETH15M-25NOV260000", "ETH", 1700000150000, 2105.0),   # idx 2100
    ]
    out = run_hf_gate(monkeypatch, brti, rows)
    coins = _coins(out)
    assert coins["BTC"]["n"] == 1 and coins["ETH"]["n"] == 1
    assert coins["BTC"]["median"] == pytest.approx(10000 * (101.50 - 101.0) / 101.0, abs=0.05)
    assert coins["ETH"]["median"] == pytest.approx(10000 * (2105.0 - 2100.0) / 2100.0, abs=0.05)
    assert coins["ETH"]["median"] < 100.0  # not the BRTI-mixup ~-9990 bps


# --- NaN / missing-tick / SystemExit paths ----------------------------------


def test_row_before_first_tick_is_nan_not_a_gap(monkeypatch):
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),
        _row("KXBTC15M-25NOV260001", "BTC", 1700000150000, 101.20),
        _row("KXBTC15M-25NOV260002", "BTC", 1699999900000, 100.00),  # before first tick
    ]
    out = run_hf_gate(monkeypatch, BTC_TICKS, rows)
    assert INDEXED_RE.findall(out) == [("2", "3"), ("2", "3")]
    expected = np.median([50.0, 10000 * (101.20 - 101.0) / 101.0])
    assert _basis(out)["median"] == pytest.approx(expected, abs=0.05)


def test_missing_coin_warns_and_stays_nan(monkeypatch):
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),
        _row("KXETH15M-25NOV260000", "DOGE", 1700000050000, 0.08),  # no DOGE ticks
    ]
    out = run_hf_gate(monkeypatch, BTC_TICKS, rows)
    assert WARN_RE.search(out).group(1) == "DOGE"
    assert _coins(out)["BTC"]["n"] == 1
    assert "DOGE" not in _coins(out)


def test_no_index_any_rows_raises_systemexit(monkeypatch):
    rows = [
        _row("KXDOGE15M-25NOV260000", "DOGE", 1700000050000, 0.08),
        _row("KXLTC15M-25NOV260000", "LTC", 1700000050000, 80.0),
    ]
    with pytest.raises(SystemExit) as ei:
        run_hf_gate(monkeypatch, BTC_TICKS, rows)  # no DOGE/LTC ticks at all
    assert "no rows carry an index price" in str(ei.value.code)


# --- malformed BRTI lines skipped (blank + null value; NOT missing keys) ----


def test_malformed_brti_lines_skipped(monkeypatch):
    # blank line and null-value line are skipped by the script; a missing-key
    # line would KeyError and is NOT part of this contract (documented gap).
    brti = [
        {"asset": "BTC", "time": 1700000000000, "value": 100.0},
        "",
        {"asset": "BTC", "time": 1700000100000, "value": None},
        {"asset": "BTC", "time": 1700000200000, "value": 102.0},
    ]
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),
        _row("KXBTC15M-25NOV260001", "BTC", 1700000150000, 101.20),
        _row("KXBTC15M-25NOV260002", "BTC", 1700000250000, 102.90),
    ]
    out = run_hf_gate(monkeypatch, brti, rows)
    assert "  BTC                 2 ticks" in out  # null tick skipped -> 2 valid
    # ticks kept are 100.0 and 102.0 (the 101.0 tick was null-skipped)
    gaps = np.array([50.0, 10000 * (101.20 - 100.0) / 100.0,
                     10000 * (102.90 - 102.0) / 102.0])
    assert _basis(out)["median"] == pytest.approx(np.median(gaps), abs=0.05)


# --- index-priced fair value: index == spot -> zero basis -------------------


def test_index_equals_spot_gives_zero_basis(monkeypatch):
    brti = [
        {"asset": "BTC", "time": 1700000000000, "value": 100.50},
        {"asset": "BTC", "time": 1700000100000, "value": 101.20},
    ]
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50),
        _row("KXBTC15M-25NOV260001", "BTC", 1700000150000, 101.20),
    ]
    out = run_hf_gate(monkeypatch, brti, rows)
    b = _basis(out)
    assert b["median"] == pytest.approx(0.0, abs=0.05)  # index_px == spot
    assert b["share"] == 0.0


# --- grid loop: None cells and positive-count logic -------------------------


def test_grid_none_cells_render(monkeypatch):
    def eval_cfg(j, b0, b1, w0, w1, margin, mode):
        if abs(margin - 0.03) < 1e-12:
            return None  # empty cell -> "n=  0"
        return {"n": 25, "ev_c": 1.0, "win_rate": 0.6, "total_c": 100.0}

    out = run_hf_gate(monkeypatch, BTC_TICKS,
                      [_row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50)],
                      eval_cfg=eval_cfg)
    assert "n=  0" in out  # a None cell rendered as n=0 in the FULL_TOP table


def test_grid_positive_count(monkeypatch):
    def eval_cfg(j, b0, b1, w0, w1, margin, mode):
        if abs(margin - 0.05) < 1e-12:
            return {"n": 25, "ev_c": 1.0, "win_rate": 0.6, "total_c": 100.0}
        return {"n": 25, "ev_c": -1.0, "win_rate": 0.4, "total_c": -100.0}

    out = run_hf_gate(
        monkeypatch, BTC_TICKS,
        [_row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50)],
        eval_cfg=eval_cfg,
        bands=(((85, 99), (0, 5)),),
        windows=((0, 5),),
        margins=(0.05, 0.03),
    )
    m = POS_RE.search(out)
    assert m and m.group(1) == "1" and m.group(2) == "2"  # 1 of 2 margins positive


def test_fair_value_formula_matches_log_corr_one(monkeypatch):
    # fair_value_prob_up = ndtr(z) -> the script's recomputation must correlate
    # 1.0 with max-diff 0 (confirms the formula at scale 1.0)
    rows = [
        _row("KXBTC15M-25NOV260000", "BTC", 1700000050000, 100.50, strike=100.0, vol=0.05, mins=10.0),
        _row("KXBTC15M-25NOV260001", "BTC", 1700000150000, 101.20, strike=101.0, vol=0.06, mins=8.0),
    ]
    out = run_hf_gate(monkeypatch, BTC_TICKS, rows)
    assert "corr=1.000000, max|diff|=0.00e+00" in out