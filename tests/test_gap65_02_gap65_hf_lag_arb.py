#!/usr/bin/env python3
"""GAP65-02: Unit tests for scripts/hf_lag_arb.py (focus: load_spot_btc).

load_spot_btc() reads <ROOT>/spot_history/*.parquet (columns coin, ts, close),
keeps BTC rows, sorts by ts, and returns one row per timestamp with the
1-minute log return dS_btc = log(close_t) - log(close_{t-1}) (null for the
first row).

Covered: column selection + extra-column drop, BTC filter, global sort across
multiple parquet files, null first row, exact log-return math, empty inputs
(non-BTC-only, header-only parquet), malformed input (missing "close" column
-> ColumnNotFoundError, empty directory -> ComputeError), and the non-positive
close quirk (log(0) = -inf, log(negative) = NaN) which production does not
harden.

Pure/local fixtures: real tiny parquet files under tmp_path, no network/keys/
services. DRY-only, ASCII, compile-clean.
"""

import math
import sys
from pathlib import Path

import polars as pl
import pytest
from polars.exceptions import ColumnNotFoundError, ComputeError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import hf_lag_arb as h  # noqa: E402


def _write(root: Path, name: str, df: pl.DataFrame) -> None:
    d = root / "spot_history"
    d.mkdir(parents=True, exist_ok=True)
    df.write_parquet(d / name)


@pytest.fixture
def spot_root(tmp_path, monkeypatch):
    monkeypatch.setattr(h, "ROOT", str(tmp_path))
    return tmp_path


def _expected(close):
    out = [None]
    for i in range(1, len(close)):
        out.append(math.log(close[i]) - math.log(close[i - 1]))
    return out


def _assert_returns(got, close):
    vals = got["dS_btc"].to_list()
    exp = _expected(close)
    assert len(vals) == len(exp)
    for i, (g, e) in enumerate(zip(vals, exp)):
        if e is None:
            assert g is None, "row %d expected null, got %r" % (i, g)
        else:
            assert g == pytest.approx(e, rel=1e-12, abs=1e-15), \
                "row %d: %r != %r" % (i, g, e)


# --- output shape -----------------------------------------------------------


def test_returns_only_ts_and_ds_btc(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC", "BTC"],
        "ts": [10, 20],
        "close": [100.0, 200.0],
        "volume": [1, 2],  # extra column must be dropped
    }))
    r = h.load_spot_btc()
    assert r.columns == ["ts", "dS_btc"]
    assert r.schema["ts"] == pl.Int64
    assert r.schema["dS_btc"] == pl.Float64


def test_extra_columns_dropped_values_correct(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC", "BTC"],
        "ts": [1, 2],
        "close": [100.0, 200.0],
        "volume": [7, 9],
        "note": ["x", "y"],
    }))
    r = h.load_spot_btc()
    assert r.columns == ["ts", "dS_btc"]
    _assert_returns(r, [100.0, 200.0])


# --- filtering and ordering -------------------------------------------------


def test_filters_non_btc_coins(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["ETH", "BTC", "SOL", "BTC"],
        "ts": [1, 2, 3, 4],
        "close": [50.0, 100.0, 75.0, 300.0],
    }))
    r = h.load_spot_btc()
    assert r["ts"].to_list() == [2, 4]
    _assert_returns(r, [100.0, 300.0])


def test_sorts_across_files_not_per_file(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC", "ETH"],
        "ts": [10, 11],
        "close": [100.0, 50.0],
    }))
    _write(spot_root, "b.parquet", pl.DataFrame({
        "coin": ["BTC", "BTC"],
        "ts": [5, 15],
        "close": [50.0, 300.0],
    }))
    r = h.load_spot_btc()
    assert r["ts"].to_list() == [5, 10, 15]
    assert r["ts"].is_sorted()
    _assert_returns(r, [50.0, 100.0, 300.0])


def test_empty_when_no_btc_rows(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["ETH", "SOL"],
        "ts": [1, 2],
        "close": [10.0, 20.0],
    }))
    r = h.load_spot_btc()
    assert r.height == 0
    assert r.columns == ["ts", "dS_btc"]
    assert r.schema["ts"] == pl.Int64
    assert r.schema["dS_btc"] == pl.Float64


def test_header_only_parquet_is_empty_but_typed(spot_root):
    _write(spot_root, "e.parquet", pl.DataFrame({
        "coin": pl.Series([], dtype=pl.String),
        "ts": pl.Series([], dtype=pl.Int64),
        "close": pl.Series([], dtype=pl.Float64),
    }))
    r = h.load_spot_btc()
    assert r.height == 0
    assert r.columns == ["ts", "dS_btc"]


# --- math -------------------------------------------------------------------


def test_first_row_is_null(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC"],
        "ts": [7],
        "close": [123.0],
    }))
    r = h.load_spot_btc()
    assert r.height == 1
    assert r["dS_btc"].to_list() == [None]


def test_log_returns_match_math(spot_root):
    close = [100.0 * (1.0005 ** i) for i in range(100)]
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC"] * len(close),
        "ts": list(range(len(close))),
        "close": close,
    }))
    r = h.load_spot_btc()
    assert r.height == len(close)
    _assert_returns(r, close)


def test_repeated_calls_are_identical(spot_root):
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC", "BTC", "BTC"],
        "ts": [1, 2, 3],
        "close": [10.0, 20.0, 40.0],
    }))
    assert h.load_spot_btc().equals(h.load_spot_btc())


# --- malformed input --------------------------------------------------------


def test_missing_close_column_raises(spot_root):
    _write(spot_root, "x.parquet", pl.DataFrame({"coin": ["BTC"], "ts": [1]}))
    with pytest.raises(ColumnNotFoundError, match="close"):
        h.load_spot_btc()


def test_empty_directory_raises(spot_root):
    (spot_root / "spot_history").mkdir()
    with pytest.raises(ComputeError, match="empty input"):
        h.load_spot_btc()


# --- pinned quirk (not hardened in production) -------------------------------


def test_nonpositive_close_is_not_hardened(spot_root):
    # pinned observed: polars log(0) = -inf and log(negative) = NaN; the
    # production function does not guard this, so malformed spot data would
    # silently poison dS_btc (real feeds are expected positive).
    _write(spot_root, "a.parquet", pl.DataFrame({
        "coin": ["BTC", "BTC", "BTC"],
        "ts": [1, 2, 3],
        "close": [100.0, 0.0, -5.0],
    }))
    r = h.load_spot_btc()
    vals = r["dS_btc"].to_list()
    assert vals[0] is None
    assert math.isinf(vals[1]) and vals[1] < 0
    assert math.isnan(vals[2])
