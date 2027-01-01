"""Unit tests for scripts/poly_ob_markets.py (DRY, tmp CSVs, mocked I/O).

The script backtests a Polymarket late-window test on the implied_probability
field. Real data lives under ~/.cache/huggingface and ~/tmp/opencode, so every
file/IO boundary is redirected or mocked: w.HF/w.LOCAL to tmp_path, w._file,
w.spot, w.pd.read_parquet, os.path.expanduser. No network, no keys, no real
data paths. Synthetic DataFrames cover run()/main(); one end-to-end build() test
uses a small tmp CSV plus a mocked spot() series.

Pinned behaviors:
  * _file: returns the HF or LOCAL <asset>_<tf>_<kind>.csv only if it exists
    and is > 100_000 bytes, HF first; else None.
  * spot: concatenates both 1m parquet parts, dedups ts_ns (first wins), sorts,
    indexes by unix seconds; SystemExit when neither part exists.
  * build: drops rows without implied_probability/window_start_unix, computes
    minute/up_price, marks decisive (>0.99 vector) only when printed at/after
    window close - 120s, takes the last decisive quote per slug, falls back to
    the Binance spot proxy (close >= open), prints the resolve-check line.
  * run: filters band on up_price*100 and minute window, takes the FIRST row
    per slug after (slug, t) sort, clips p to [0.01, 0.995], compounds with
    frac, breaks when bal <= 1, returns n/win%/net_c/final/dd/liq/depth/vol
    ({"n": 0} when empty).
  * main: prints header/table/best/counts, per-asset SystemExit -> message and
    continue, tf-specific win/full windows, exit 0.
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import poly_ob_markets as w  # noqa: E402

START = 104.48
COLS = ["collection_timestamp_utc", "slug", "window_start_unix",
        "implied_probability", "outcome_prices", "liquidity", "ask_depth_usdc",
        "volume"]


def _mkdf(rows):
    return pd.DataFrame(rows, columns=["up_price", "minute", "up_won",
                                      "liquidity", "ask_depth_usdc", "volume",
                                      "slug", "t"])


def _big(path: Path, nbytes: int = 100_001) -> Path:
    path.write_text("x" * nbytes)
    return path


# ---------------------------------------------------------------------- _file


def test_file_prefers_hf_when_both_large_enough(monkeypatch, tmp_path):
    hf = tmp_path / "hf"
    loc = tmp_path / "local"
    hf.mkdir()
    loc.mkdir()
    _big(hf / "polymarket_btc_15m_snapshots.csv")
    _big(loc / "polymarket_btc_15m_snapshots.csv")
    monkeypatch.setattr(w, "HF", hf)
    monkeypatch.setattr(w, "LOCAL", loc)
    assert w._file("btc", "15m", "snapshots") == hf / "polymarket_btc_15m_snapshots.csv"


def test_file_falls_back_to_local_when_hf_too_small(monkeypatch, tmp_path):
    hf = tmp_path / "hf"
    loc = tmp_path / "local"
    hf.mkdir()
    loc.mkdir()
    (hf / "polymarket_btc_15m_snapshots.csv").write_text("small")
    _big(loc / "polymarket_btc_15m_snapshots.csv")
    monkeypatch.setattr(w, "HF", hf)
    monkeypatch.setattr(w, "LOCAL", loc)
    assert w._file("btc", "15m", "snapshots") == loc / "polymarket_btc_15m_snapshots.csv"


def test_file_returns_none_when_nothing_large_enough(monkeypatch, tmp_path):
    hf = tmp_path / "hf"
    loc = tmp_path / "local"
    hf.mkdir()
    loc.mkdir()
    (hf / "polymarket_btc_15m_snapshots.csv").write_text("small")
    monkeypatch.setattr(w, "HF", hf)
    monkeypatch.setattr(w, "LOCAL", loc)
    assert w._file("btc", "15m", "snapshots") is None


# ----------------------------------------------------------------------- spot


def _fake_expanduser(tmp_path):
    def expanduser(p):
        return str(tmp_path / "binance" / Path(p).name)
    return expanduser


def test_spot_concatenates_dedups_sorts_and_indexes_seconds(monkeypatch, tmp_path):
    (tmp_path / "binance").mkdir()
    for name in ("btcusdt_1m.parquet", "btcusdt_1m_mar.parquet"):
        (tmp_path / "binance" / name).write_text("dummy")
    frames = {
        "btcusdt_1m.parquet": pd.DataFrame({"ts_ns": [3_000_000_001, 1_000_000_001], "value": [10.0, 20.0]}),
        "btcusdt_1m_mar.parquet": pd.DataFrame({"ts_ns": [2_000_000_001, 1_000_000_001], "value": [30.0, 40.0]}),
    }
    monkeypatch.setattr(w.os.path, "expanduser", _fake_expanduser(tmp_path))
    monkeypatch.setattr(w.pd, "read_parquet", lambda p: frames[Path(p).name])
    s = w.spot("btc")
    assert list(s.index) == [1, 2, 3]           # ts_ns // 1e9, sorted
    assert list(s.to_numpy()) == [20.0, 30.0, 10.0]  # 1e9+1 deduped (first wins)


def test_spot_no_parquet_systemexit(monkeypatch, tmp_path):
    monkeypatch.setattr(w.os.path, "expanduser", _fake_expanduser(tmp_path))
    with pytest.raises(SystemExit) as ei:
        w.spot("btc")
    assert "no binance 1m parquet for btcusdt" in str(ei.value.code)


# ---------------------------------------------------------------------- build


def _write_snapshots_csv(path: Path, rows) -> Path:
    df = pd.DataFrame(rows, columns=COLS)
    df.to_csv(path, index=False)
    return path


def test_build_missing_snapshots_systemexit(monkeypatch):
    monkeypatch.setattr(w, "_file", lambda asset, tf, kind: None)
    with pytest.raises(SystemExit) as ei:
        w.build("btc", "15m")
    assert "missing snapshots for btc 15m" in str(ei.value.code)


def test_build_end_to_end_decisive_and_proxy(monkeypatch, capsys, tmp_path):
    # 1700000000 == 2023-11-14T22:13:20Z; 15m window => close W+900, cutoff W+780
    W = 1700000000
    csv = _write_snapshots_csv(
        tmp_path / "snapshots.csv",
        [
            # m1 printed post-close (W+890) with a decisive vector -> settled record
            ("2023-11-14T22:28:30+00:00", "m1", W, 0.70, "[0.999, 0.001]", 1.0, 2.0, 3.0),
            # same slug, decisive but printed pre-cutoff (W+100) -> must NOT settle it
            ("2023-11-14T22:11:40+00:00", "m1", W, 0.60, "[0.999, 0.001]", 1.0, 2.0, 3.0),
            # m2 not decisive at all -> falls back to the spot proxy (105 >= 100)
            ("2023-11-14T22:28:10+00:00", "m2", W, 0.40, "[0.4, 0.6]", 1.0, 2.0, 3.0),
        ],
    )

    px = pd.Series([100.0, 105.0, 110.0],
                   index=pd.Index([W - 100, W + 500, W + 950], dtype="int64"))
    monkeypatch.setattr(w, "_file", lambda asset, tf, kind: csv)
    monkeypatch.setattr(w, "spot", lambda asset="btc": px)

    df = w.build("btc", "15m")
    assert len(df) == 3
    assert set(df["slug"]) == {"m1", "m2"}
    # m1: post-close decisive row is the settled record; the pre-cutoff row is NaN
    m1 = df[df["slug"] == "m1"].sort_values("minute")
    assert bool(m1["decisive_up"].iloc[-1]) is True
    assert pd.isna(m1["decisive_up"].iloc[0])
    # up_won: m1 from the recorded quote, m2 from the spot proxy (105 >= 100)
    assert df["up_won"].tolist() == [True, True, True]
    # resolve check printed: 1/2 markets settled by a post-close quote, proxy agrees
    out = capsys.readouterr().out
    assert "resolve check btc 15m: 1/2 markets" in out
    assert "binance proxy agrees 100.0%" in out


# ----------------------------------------------------------------------- run


def test_run_empty_or_outside_window_returns_n_zero():
    empty = _mkdf([])
    assert w.run(empty, (95, 100), (13, 15), 1.0, 0.30) == {"n": 0}
    outside = _mkdf([(0.96, 5, True, 1.0, 2.0, 3.0, "s0", 1)])  # minute outside win
    assert w.run(outside, (95, 100), (13, 15), 1.0, 0.30) == {"n": 0}


def test_run_basic_aggregates_and_compounding():
    rows = [(0.96, 14, won, 1000 + i, 50 + i, 7 + i, f"s{i}", 1000 + i)
            for i, won in enumerate([True, False, True, False, True, False])]
    df = _mkdf(rows)
    r = w.run(df, (95, 100), (13, 15), 1.0, 0.30)
    assert r["n"] == 6
    assert r["win"] == 50.0
    # independent net check: net_c is the MEAN per trade x100; p=(96+1)/100=0.97,
    # 3 wins (+0.03) and 3 losses (-0.97) -> mean -0.47 -> -47.0c
    p, frac = 0.97, 0.30
    expected_net = ((3 * (1 - p) + 3 * (-p)) / 6) * 100.0
    assert r["net_c"] == pytest.approx(expected_net)
    assert r["net_c"] == pytest.approx(-47.0)
    assert r["liq"] == 1002.5
    assert r["depth"] == 52.5
    assert r["vol"] == 9.5
    # independent compounding check
    bal, peak, dd = START, START, 0.0
    for won in (True, False, True, False, True, False):
        n = (1 - p) if won else -p
        bal += bal * frac * n / p
        peak = max(peak, bal)
        dd = max(dd, 1 - bal / peak)
    assert r["final"] == pytest.approx(bal)
    assert r["dd"] == pytest.approx(dd * 100)


def test_run_clips_price_to_995():
    # up_price 1.00 + 1c slip -> raw p 1.01 clipped to 0.995; 6 wins -> +0.005 each
    rows = [(1.00, 14, True, 1.0, 2.0, 3.0, f"s{i}", 1000 + i) for i in range(6)]
    r = w.run(_mkdf(rows), (95, 100), (13, 15), 1.0, 0.30)
    assert r["n"] == 6
    # net_c is mean per trade x100: 6 x (1 - 0.995) -> 0.005 -> +0.50c
    assert r["net_c"] == pytest.approx(6 * (1 - 0.995) / 6 * 100.0)
    assert r["net_c"] == pytest.approx(0.5)


def test_run_breaks_when_bankroll_hits_one():
    # frac 1.5, p 0.5, first loss makes bal = START*(1-1.5) = -START*0.5 -> break
    rows = [(0.50, 14, False, 1.0, 2.0, 3.0, f"s{i}", 1000 + i) for i in range(3)]
    r = w.run(_mkdf(rows), (45, 55), (13, 15), 0.0, 1.5)
    assert r["n"] == 3  # n counts the full slug set even though the loop broke
    assert r["final"] == pytest.approx(START * -0.5)


def test_run_uses_first_row_per_slug_after_slug_time_sort():
    # s1 has two in-window rows; the (slug, t) sort must pick the EARLIER minute
    rows = [(0.96, 10, True, 1.0, 2.0, 3.0, "s1", 100),
            (0.99, 14, False, 1.0, 2.0, 3.0, "s1", 200)]
    r = w.run(_mkdf(rows), (95, 100), (10, 15), 0.0, 0.30)
    assert r["n"] == 1
    # p from the 0.96 quote with slip 0.0 -> p=0.96, and the trade is a WIN
    p = 0.96
    assert r["final"] == pytest.approx(START * (1 + 0.30 * (1 - p) / p))


# ---------------------------------------------------------------------- main


def _main_df(full_minutes: int, up_price: float = 0.99, win_all: bool = False) -> pd.DataFrame:
    rows = []
    i = 0
    for minute in range(full_minutes + 1):
        for k in range(3):
            rows.append((up_price, float(minute), win_all or bool(i % 2),
                         1000.0 + i, 50.0 + i, 7.0 + i, f"s{minute}_{k}", 1000 + i))
            i += 1
    return _mkdf(rows)


def test_main_header_defaults_and_missing_asset_continue(monkeypatch, capsys):
    monkeypatch.setattr(w, "_file", lambda asset, tf, kind: None)
    assert w.main() == 0  # default --assets btc --tf 15m, no data -> continues
    out = capsys.readouterr().out
    assert "entry at quoted implied_probability + 1.0c" in out
    assert "$104.48 start" in out
    assert "btc: missing snapshots for btc 15m" in out
    assert "best:" not in out


def test_main_prints_table_best_and_counts(monkeypatch, capsys):
    # all wins at p=0.995: every config is positive and the widest window (45
    # trades) has the largest final -> best is deterministically the m0-14 row
    monkeypatch.setattr(w, "build", lambda asset, tf: _main_df(14, win_all=True))
    assert w.main() == 0  # --assets btc --tf 15m defaults
    out = capsys.readouterr().out
    assert "polymarket 15m" in out
    assert "cfg" in out and "net_c" in out and "final$" in out
    assert "98-100 m13-15" in out
    assert "best: btc 98-100 m0-15" in out
    assert "4 asset-config pairs with n>=5; 4 positive" in out


def test_main_no_rows_when_all_small(monkeypatch, capsys):
    # up_price outside every band -> run() returns n=0 for all configs -> no rows
    monkeypatch.setattr(w, "build", lambda asset, tf: _main_df(14, up_price=0.50))
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "best:" not in out
    assert "asset-config pairs" not in out


def test_main_tf_windows_tags(monkeypatch, capsys):
    fulls = {"5m": 5, "15m": 15, "1h": 60, "1d": 240}
    wins = {"5m": (3, 5), "15m": (13, 15), "1h": (55, 60), "1d": (225, 240)}
    for tf in ("5m", "15m", "1h", "1d"):
        full = fulls[tf]
        monkeypatch.setattr(
            w, "build",
            lambda asset, tf=tf, full=full: _main_df(full, win_all=True))
        monkeypatch.setattr(sys, "argv", ["poly_ob_markets.py", "--tf", tf])
        assert w.main() == 0
        out = capsys.readouterr().out
        w0, w1 = wins[tf]
        assert f"m{w0}-{w1}" in out, tf
        assert f"m0-{full}" in out, tf