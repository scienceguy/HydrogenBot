"""GAP58-09: cross_market_table.py tests.

Pure/mocked fixtures: no live network, keys, or data files. The script reads
cached parquet tapes and venue modules; here the tape reader and both venue
modules are replaced with pure fixtures.

Covers:
  * constants (START/FRAC/SLIP/WIN) and the documented rule line
  * kalshi_rows(): no files -> [] + "no data yet"; pooled row when n>=10 with
    the "all N series" scope; best-3 per-series rows sorted by final desc
    with "<series> (best)" scopes
  * poly_rows(): one row per asset/tf with fees 0.0 and cap=liq, the n<5 skip
    message, SystemExit from P.build skipped, and the window/band passed through
  * main(): exit 0 + table + summary count and $10,000 YES/no column, exit 1
    when no rows, --platform routing (kalshi/poly only), --assets forwarding,
    invalid platform -> argparse exit 2

REPORTED GAPS (not fixed; lanes must not edit production source):
  1. kalshi_rows() reads df.series.nunique() without checking the tape has a
     'series' column, so a parquet lacking it raises an uncaught AttributeError
     instead of skipping that timeframe. Pinned by
     test_kalshi_parquet_missing_series_column_is_gap.
  2. poly_rows() catches only SystemExit from P.build, so any other exception
     (e.g. RuntimeError from a venue/parse failure) aborts the whole run instead
     of skipping that asset/tf. Pinned by
     test_poly_build_runtime_error_not_caught_is_gap.
DRY-only.
"""

import importlib.util
import os
import sys
from pathlib import Path

import pandas as pd
import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/cross_market_table.py")


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "cross_market_table_gap58_09", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()


def _df(n_series=4, per_series=12):
    rows = []
    for s in range(n_series):
        for i in range(per_series):
            rows.append({"series": f"S{s}", "ts": i, "yes": 0.5, "no": 0.5})
    return pd.DataFrame(rows)


def _fake_read_parquet(df):
    def _read(path, *a, **kw):
        return df
    return _read


def _patch_tapes(monkeypatch, tmp_path, files):
    """Point ~/tmp/opencode/kx/*.parquet at tmp_path and fake the reader.

    Real placeholder files are created so the tool's f.exists() gate passes;
    pd.read_parquet is patched to return the fixture DataFrame.
    """
    kx = tmp_path / "tmp/opencode/kx"
    kx.mkdir(parents=True, exist_ok=True)
    for tf in files:
        (kx / f"all_{tf}.parquet").write_bytes(b"")
    def expanduser(p):
        return str(tmp_path / p.replace("~/", "", 1))
    monkeypatch.setattr(os.path, "expanduser", expanduser)
    monkeypatch.setattr(CM.pd, "read_parquet", lambda path, *a, **kw: _lookup(files, path))
    return kx


def _lookup(files, path):
    name = Path(str(path)).name
    for tf, df in files.items():
        if name == f"all_{tf}.parquet":
            return df
    raise AssertionError(f"unexpected parquet read: {path}")


def _kalshi_eval(df, band, win, slip, frac):
    n = len(df)
    if "series" in df.columns and df["series"].nunique() > 1:
        return {"n": n, "win": 0.5, "net_c": -1.0, "final": 5000.0, "dd": 1.0, "fees": 0.1}
    idx = int(df["series"].iloc[0][1:])
    return {"n": n, "win": 0.6, "net_c": 1.0, "final": 9000.0 + idx * 1000.0,
            "dd": 2.0, "fees": 0.2}


# ---------------------------------------------------------------------------
# constants / rule line
# ---------------------------------------------------------------------------

class TestConstants:
    def test_constants(self):
        assert CM.START == 104.48
        assert CM.FRAC == 0.30
        assert CM.SLIP == 1.0

    def test_win_windows(self):
        assert CM.WIN == {"15m": (13, 14), "1h": (55, 59), "1d": (1425, 1439)}


class TestRuleLine:
    def test_rule_line_documented(self, monkeypatch, capsys):
        monkeypatch.setattr(CM, "kalshi_rows", lambda: [_row(5000.0)])
        monkeypatch.setattr(CM, "poly_rows", lambda assets: [])
        rc = _run_main(["--platform", "kalshi"])
        out = capsys.readouterr().out
        assert "rule: band 98+ in the late window, taker, 1c slip, 30% of balance" in out
        assert "$104.48 start" in out
        assert rc == 0
        assert "1 configurations tested; 0 clear $10,000 after reality tax" in out


# ---------------------------------------------------------------------------
# kalshi_rows
# ---------------------------------------------------------------------------

class TestKalshiRows:
    def test_no_files_returns_empty_and_reports(self, monkeypatch, tmp_path, capsys):
        _patch_tapes(monkeypatch, tmp_path, {})
        rows = CM.kalshi_rows()
        assert rows == []
        out = capsys.readouterr().out
        assert "no data yet" in out
        assert "all_15m.parquet" in out

    def test_pooled_row_and_top3_series(self, monkeypatch, tmp_path, capsys):
        _patch_tapes(monkeypatch, tmp_path, {"15m": _df(4, 12)})
        monkeypatch.setattr(CM.K, "evaluate", _kalshi_eval)
        rows = CM.kalshi_rows()
        assert len(rows) == 4  # 1 pooled + top 3 series
        assert rows[0]["platform"] == "kalshi"
        assert rows[0]["tf"] == "15m"
        assert rows[0]["scope"] == "all 4 series"
        assert rows[0]["n"] == 48
        assert rows[0]["cap"] != rows[0]["cap"]  # NaN cap for kalshi rows
        scopes = [r["scope"] for r in rows[1:]]
        assert scopes == ["S3 (best)", "S2 (best)", "S1 (best)"]
        finals = [r["final"] for r in rows[1:]]
        assert finals == sorted(finals, reverse=True)
        assert all(r["fees"] == 0.2 for r in rows[1:])

    def test_parquet_missing_series_column_is_gap(self, monkeypatch, tmp_path):
        # GAP: no 'series' column -> df.series.nunique() raises AttributeError
        bad = pd.DataFrame({"price": [1.0, 2.0], "ts": [0, 1]})
        _patch_tapes(monkeypatch, tmp_path, {"15m": bad})
        monkeypatch.setattr(CM.K, "evaluate", lambda df, *a, **kw: {"n": 50})
        with pytest.raises(AttributeError):
            CM.kalshi_rows()

    def test_empty_parquet_is_skipped_silently(self, monkeypatch, tmp_path, capsys):
        empty = pd.DataFrame()
        _patch_tapes(monkeypatch, tmp_path, {"15m": empty, "1h": empty, "1d": empty})
        monkeypatch.setattr(CM.K, "evaluate", _kalshi_eval)
        assert CM.kalshi_rows() == []
        assert "no data yet" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# poly_rows
# ---------------------------------------------------------------------------

def _poly_run(df, band, win, slip, frac):
    return {"n": 20, "win": 0.7, "net_c": 2.5, "final": 12345.0, "dd": 3.0, "liq": 50000.0}


class TestPolyRows:
    def test_rows_for_each_asset_tf_with_zero_fees(self, monkeypatch):
        seen_runs = []
        seen_builds = []

        def build(asset, tf):
            seen_builds.append((asset, tf))
            return _df(1, 2)

        def run(df, band, win, slip, frac):
            seen_runs.append((band, win, slip, frac))
            return _poly_run(df, band, win, slip, frac)

        monkeypatch.setattr(CM.P, "build", build)
        monkeypatch.setattr(CM.P, "run", run)
        rows = CM.poly_rows("btc,eth")
        assert len(rows) == 8  # 4 tfs x 2 assets
        assert all(r["platform"] == "poly" for r in rows)
        assert all(r["fees"] == 0.0 for r in rows)
        assert all(r["cap"] == 50000.0 for r in rows)
        assert {r["scope"] for r in rows} == {"btc", "eth"}
        # window mapping and band/slip/frac passthrough
        assert {w for (_, w, _, _) in seen_runs} == {
            (3.0, 5.0), (13.0, 15.0), (55.0, 60.0), (225.0, 240.0)}
        assert all(b == (98, 100) and s == 1.0 and f == 0.30
                   for (b, _, s, f) in seen_runs)
        assert len(seen_builds) == 8
        assert {a for a, _ in seen_builds} == {"btc", "eth"}
        assert {t for _, t in seen_builds} == {"5m", "15m", "1h", "1d"}

    def test_skip_below_five_fills(self, monkeypatch, capsys):
        monkeypatch.setattr(CM.P, "build", lambda asset, tf: _df(1, 2))
        monkeypatch.setattr(CM.P, "run", lambda df, *a, **kw: {"n": 3})
        assert CM.poly_rows("btc") == []
        assert "only 3 fills" in capsys.readouterr().out

    def test_systemexit_from_build_is_skipped(self, monkeypatch, capsys):
        calls = {"n": 0}

        def build(asset, tf):
            calls["n"] += 1
            if calls["n"] == 1:
                raise SystemExit("no data for asset")
            return _df(1, 2)

        monkeypatch.setattr(CM.P, "build", build)
        monkeypatch.setattr(CM.P, "run", _poly_run)
        rows = CM.poly_rows("btc")
        assert len(rows) == 3  # the SystemExit tf was skipped, the rest appended
        assert "no data for asset" in capsys.readouterr().out

    def test_build_runtime_error_not_caught_is_gap(self, monkeypatch):
        # GAP: only SystemExit is caught; a RuntimeError aborts the whole run
        def build(asset, tf):
            raise RuntimeError("venue parse failure")

        monkeypatch.setattr(CM.P, "build", build)
        with pytest.raises(RuntimeError):
            CM.poly_rows("btc")


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def _row(final, platform="kalshi", tf="15m", scope="s", n=10, win=0.5,
         net_c=1.0, dd=1.0, fees=0.1, cap=1000.0):
    return {"platform": platform, "tf": tf, "scope": scope, "n": n, "win": win,
            "net_c": net_c, "final": final, "dd": dd, "fees": fees, "cap": cap}


def _run_main(argv):
    # main() takes NO argv parameter and reads sys.argv itself
    old = sys.argv
    sys.argv = ["cross_market_table.py", *argv]
    try:
        return CM.main()
    finally:
        sys.argv = old


class TestMain:
    def test_exit0_table_and_summary(self, monkeypatch, capsys):
        monkeypatch.setattr(CM, "kalshi_rows", lambda: [_row(12000.0), _row(9000.0)])
        monkeypatch.setattr(CM, "poly_rows", lambda assets: [])
        rc = _run_main(["--platform", "kalshi"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "2 configurations tested; 1 clear $10,000 after reality tax" in out
        assert "12000.00" in out and "9000.00" in out
        assert "YES" in out
        assert "no" in out

    def test_exit1_no_rows(self, monkeypatch, capsys):
        monkeypatch.setattr(CM, "kalshi_rows", lambda: [])
        monkeypatch.setattr(CM, "poly_rows", lambda assets: [])
        rc = _run_main(["--platform", "both"])
        out = capsys.readouterr().out
        assert rc == 1
        assert "no rows: no cached data matched" in out

    def test_platform_kalshi_only(self, monkeypatch):
        calls = {"k": 0, "p": 0}

        def kalshi():
            calls["k"] += 1
            return [_row(5000.0)]

        def poly(assets):
            calls["p"] += 1
            return [_row(5000.0, platform="poly")]

        monkeypatch.setattr(CM, "kalshi_rows", kalshi)
        monkeypatch.setattr(CM, "poly_rows", poly)
        assert _run_main(["--platform", "kalshi"]) == 0
        assert calls == {"k": 1, "p": 0}

    def test_platform_poly_only_forward_assets(self, monkeypatch):
        seen = {"k": False, "p": None}

        def kalshi():
            seen["k"] = True
            return []

        def poly(assets):
            seen["p"] = assets
            return [_row(5000.0, platform="poly")]

        monkeypatch.setattr(CM, "kalshi_rows", kalshi)
        monkeypatch.setattr(CM, "poly_rows", poly)
        assert _run_main(["--platform", "poly", "--assets", "btc,eth"]) == 0
        assert seen == {"k": False, "p": "btc,eth"}

    def test_invalid_platform_exits_2(self):
        with pytest.raises(SystemExit) as ei:
            _run_main(["--platform", "bogus"])
        assert ei.value.code == 2