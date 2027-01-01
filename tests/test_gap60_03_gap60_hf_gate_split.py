"""Unit tests for scripts/hf_gate_split.py (DRY, mocked sweep, tmp files).

The script is a one-shot analysis with no __main__ guard: importing it loads
the sweep from a HARDCODED path (/opt/superbot/scripts/hf_gate_sweep.py),
parses the day out of each ticker, splits at SPLIT_DAY (2026-10-09), runs the
config grid on train and test, prints the positive-EV counts and top 8 per
mode, and re-scores 7 hardcoded full-sample cells per split.

Test seam: redirect importlib.util.spec_from_file_location for the hardcoded
sweep path to a tmp fake module (BANDS/WINDOWS/MARGINS/load/eval_cfg with a
plan keyed by (side, mode, margin)), then exercise the REAL day parsing, the
SPLIT_DAY boundary, grid()'s filtering/sorting/truncation, and the import-time
crash when either split side is empty.

Pinned gaps (current behavior, not waivered):
  * an empty train or test side raises IndexError (days_tr[0] / days_te[0]).
  * the sweep path is hardcoded, so the module is not injectable without a
    redirect; it executes fully at import with no main guard.
"""

import contextlib
import importlib.util
import io
from pathlib import Path

import polars as pl
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hf_gate_split.py"

DEFAULT_BANDS = [(85, 99), (93, 99)]
DEFAULT_WINDOWS = [(0, 5), (6, 11)]
DEFAULT_MARGINS = [0.05, 0.02, 0.0]

DEFAULT_TICKERS = [
    "KXBTC-26SEP26120000",  # 2026-09-26 (train)
    "KXBTC-26OCT26120000",  # 2026-10-26 (test)
    "KXBTC-26OCT27120000",  # 2026-10-27 (test)
    "KXBTC-26NOV26120000",  # 2026-11-26 (test)
]
DEFAULT_SIDES = ["train", "test", "test", "test"]

# (side, mode, margin) -> eval_cfg result. train maker/0.0 is n=0 to pin the
# n>0 filter; train taker/0.05 is n=15 (<20) to pin the printed n>=20 filter.
DEFAULT_PLAN = {
    ("train", "taker", 0.05): {"n": 15, "ev_c": 2.0, "win_rate": 0.6, "total_c": 100.0},
    ("train", "maker", 0.05): {"n": 25, "ev_c": -1.0, "win_rate": 0.4, "total_c": 50.0},
    ("train", "taker", 0.02): {"n": 25, "ev_c": 4.0, "win_rate": 0.7, "total_c": 200.0},
    ("train", "maker", 0.02): {"n": 25, "ev_c": 1.0, "win_rate": 0.55, "total_c": 120.0},
    ("train", "taker", 0.0): {"n": 25, "ev_c": -2.0, "win_rate": 0.3, "total_c": 10.0},
    ("train", "maker", 0.0): {"n": 0, "ev_c": 0.0, "win_rate": 0.0, "total_c": 0.0},
    ("test", "taker", 0.05): {"n": 25, "ev_c": 3.0, "win_rate": 0.65, "total_c": 150.0},
    ("test", "maker", 0.05): {"n": 15, "ev_c": 0.0, "win_rate": 0.5, "total_c": 0.0},
    ("test", "taker", 0.02): {"n": 25, "ev_c": -4.0, "win_rate": 0.2, "total_c": -20.0},
    ("test", "maker", 0.02): {"n": 25, "ev_c": 2.0, "win_rate": 0.6, "total_c": 100.0},
    ("test", "taker", 0.0): {"n": 25, "ev_c": 5.0, "win_rate": 0.8, "total_c": 250.0},
    ("test", "maker", 0.0): {"n": 25, "ev_c": -1.0, "win_rate": 0.45, "total_c": -10.0},
}

_FAKE_TEMPLATE = """\
import polars as pl
BANDS = __BANDS__
WINDOWS = __WINDOWS__
MARGINS = __MARGINS__
CALLS = []
PLAN = __PLAN__
def load():
    return pl.DataFrame({"ticker": __TICKERS__, "side": __SIDES__})
def eval_cfg(frame, b0, b1, w0, w1, margin, mode):
    CALLS.append((frame["side"][0], mode, margin))
    return PLAN.get((frame["side"][0], mode, margin),
                    {"n": 0, "ev_c": 0.0, "win_rate": 0.0, "total_c": 0.0})
"""


def _fake_source(tickers, sides, plan, bands, windows, margins):
    return (_FAKE_TEMPLATE
            .replace("__BANDS__", repr(bands))
            .replace("__WINDOWS__", repr(windows))
            .replace("__MARGINS__", repr(margins))
            .replace("__PLAN__", repr(plan))
            .replace("__TICKERS__", repr(tickers))
            .replace("__SIDES__", repr(sides)))


def _load(tmp_path, monkeypatch, tickers, sides, plan,
         bands=DEFAULT_BANDS, windows=DEFAULT_WINDOWS,
         margins=DEFAULT_MARGINS):
    """Import hf_gate_split with the hardcoded sweep redirected to a tmp fake."""
    fake = tmp_path / "hf_gate_sweep.py"
    fake.write_text(_fake_source(tickers, sides, plan, bands, windows, margins))
    real = importlib.util.spec_from_file_location

    def fake_sfl(name, path=None, *a, **k):
        if path and str(path).endswith("hf_gate_sweep.py"):
            return real("hf_gate_sweep", str(fake))
        return real(name, path, *a, **k)

    monkeypatch.setattr(importlib.util, "spec_from_file_location", fake_sfl)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        spec = real("hf_gate_split_under_test", str(SCRIPT))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod, buf.getvalue()


def _data_lines(chunk):
    return [ln for ln in chunk.splitlines() if ln.startswith(" [")]


# ---------------------------------------------------------------- constants


def test_split_day_and_parsing_via_load(tmp_path, monkeypatch):
    mod, out = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                     DEFAULT_PLAN)
    assert mod.SPLIT_DAY == "2026-10-09"
    assert "joined rows: 4  tickers: 4" in out
    assert "train days: 2026-09-26..2026-09-26 (1d, 1 rows)" in out
    assert "test  days: 2026-10-26..2026-11-26 (3d, 3 rows)" in out


# ---------------------------------------------------------------- grid


def test_grid_returns_cartesian_with_all_keys(tmp_path, monkeypatch):
    mod, _ = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    rows = mod.grid(mod.test, "X")
    assert len(rows) == 24  # 2 bands x 2 windows x 3 margins x 2 modes
    assert set(rows[0]) == {"band", "window", "margin", "mode", "n",
                           "ev_c", "win_rate", "total_c"}
    modes = [r["mode"] for r in rows]
    assert modes.count("taker") == 12 and modes.count("maker") == 12
    assert all(isinstance(r["band"], tuple) and len(r["band"]) == 2
               for r in rows)
    # negative EV rows ARE returned, just not counted as positive
    assert any(r["ev_c"] < 0 for r in rows)


def test_grid_excludes_n_zero_rows_but_keeps_n_positive(tmp_path, monkeypatch):
    mod, _ = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    rows = mod.grid(mod.train, "TRAIN")
    # 4 train maker/0.0 cells have n=0 -> excluded from the returned rows
    assert len(rows) == 20
    assert all(r["n"] > 0 for r in rows)
    assert not any(r["mode"] == "maker" and r["margin"] == 0.0
                   for r in rows)


def test_grid_printed_counts_use_n_ge_20_and_ev_gt_0(tmp_path, monkeypatch):
    mod, out = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                     DEFAULT_PLAN)
    train_counts = "taker: 4 / 8   maker: 4 / 8"
    test_counts = "taker: 8 / 12   maker: 4 / 8"
    assert train_counts in out
    assert test_counts in out
    # TRAIN grid runs before TEST grid
    assert out.index(train_counts) < out.index(test_counts)


def test_grid_top8_truncates_and_sorts_desc(tmp_path, monkeypatch):
    ev_taker = {0.05: 3.0, 0.02: 2.0, 0.0: 1.0}
    ev_maker = {0.05: 5.0, 0.02: 4.0, 0.0: 3.0}
    plan = {}
    for side in ("train", "test"):
        for margin in DEFAULT_MARGINS:
            plan[(side, "taker", margin)] = {
                "n": 25, "ev_c": ev_taker[margin], "win_rate": 0.6,
                "total_c": 100.0}
            plan[(side, "maker", margin)] = {
                "n": 25, "ev_c": ev_maker[margin], "win_rate": 0.5,
                "total_c": 50.0}
    _, out = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES, plan)

    taker_chunk = out.split("--- TEST taker top 8 ---")[1] \
        .split("--- TEST maker top 8 ---")[0]
    maker_chunk = out.split("--- TEST maker top 8 ---")[1] \
        .split("=== full-sample")[0]
    taker_lines = _data_lines(taker_chunk)
    maker_lines = _data_lines(maker_chunk)
    # 12 positive cells per mode -> only the top 8 are printed
    assert len(taker_lines) == 8
    assert len(maker_lines) == 8
    # ev desc: 3.0 x4 then 2.0 x4 for taker; 5.0 x4 then 4.0 x4 for maker
    assert sum("3.000" in ln for ln in taker_lines) == 4
    assert sum("2.000" in ln for ln in taker_lines) == 4
    assert sum("1.000" in ln for ln in taker_lines) == 0
    assert sum("5.000" in ln for ln in maker_lines) == 4
    assert sum("4.000" in ln for ln in maker_lines) == 4
    assert sum("3.000" in ln for ln in maker_lines) == 0


def test_grid_calls_every_cell_then_filters(tmp_path, monkeypatch):
    mod, _ = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    mod.sweep.CALLS.clear()
    rows = mod.grid(mod.test, "X")
    # all 24 cells are evaluated even though none is n=0 here
    assert len(mod.sweep.CALLS) == 24
    assert len(rows) == 24

    mod.sweep.CALLS.clear()
    rows_tr = mod.grid(mod.train, "Y")
    # all 24 cells are CALLED; the 4 n=0 cells are dropped from the rows
    assert len(mod.sweep.CALLS) == 24
    assert len(rows_tr) == 20


def test_grid_empty_result_when_no_plan_entries(tmp_path, monkeypatch, capsys):
    mod, _ = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    frame = pl.DataFrame({"ticker": ["x"], "side": ["other"]})
    rows = mod.grid(frame, "X")
    assert rows == []
    out = capsys.readouterr().out
    assert "taker: 0 / 0   maker: 0 / 0" in out


# ---------------------------------------------------------------- import gaps


def test_import_raises_when_train_side_empty(tmp_path, monkeypatch):
    test_only = [t for t, s in zip(DEFAULT_TICKERS, DEFAULT_SIDES) if s == "test"]
    with pytest.raises(IndexError):
        _load(tmp_path, monkeypatch, test_only, ["test"] * len(test_only),
              DEFAULT_PLAN)


def test_import_raises_when_test_side_empty(tmp_path, monkeypatch):
    train_only = [t for t, s in zip(DEFAULT_TICKERS, DEFAULT_SIDES)
                  if s == "train"]
    with pytest.raises(IndexError):
        _load(tmp_path, monkeypatch, train_only, ["train"] * len(train_only),
              DEFAULT_PLAN)


# ---------------------------------------------------------------- cross-check


def test_full_sample_crosscheck_scores_seven_cells_per_side(tmp_path, monkeypatch):
    _, out = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    header = "=== full-sample top cells by split ==="
    assert header in out
    tail = out.split(header)[1]
    cell_lines = [ln for ln in tail.splitlines() if ln.startswith(" [")]
    assert len(cell_lines) == 7  # hardcoded FULL_TOP cells
    # the 0.050 cell re-scores per side from the plan (train n=15, test n=25)
    cell05 = next(ln for ln in cell_lines if "0.050" in ln)
    assert "n=  15 ev=  2.000" in cell05  # train
    assert "n=  25 ev=  3.000" in cell05  # test


# ---------------------------------------------------------------- structure


def test_import_time_execution_and_no_main_guard(tmp_path, monkeypatch):
    _, out = _load(tmp_path, monkeypatch, DEFAULT_TICKERS, DEFAULT_SIDES,
                   DEFAULT_PLAN)
    # the module runs the whole analysis at import (no __main__ guard)
    assert "=== TRAIN: positive-EV configs" in out
    assert "=== TEST: positive-EV configs" in out
    assert "__main__" not in SCRIPT.read_text()