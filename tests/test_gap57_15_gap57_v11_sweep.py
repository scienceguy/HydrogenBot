"""GAP57-15: contract tests for tools/v11_sweep.py.

DRY-only: every fixture is a pure in-memory trade list or a tmp_path SQLite
file / tmp output dir; the real tape DB is never read (KALSHI_DB and
load_trades are monkeypatched). No network, no keys.

Contract under test:
  * shrink_edge_cents: (1-lam)*(model-market)*100, lam=0 full edge, lam=1 zero,
    None when either probability missing.
  * chronological_split: sorts by order_ts, first 70% IS / last 30% OOS by
    default, empty input -> ([], []), oos_fraction 0/1 edges.
  * select_rows: inclusive band, strict min-edge (edge == min passes),
    missing/bool price counted price_missing, outside band counted, missing
    probabilities counted edge_unmeasurable (never admitted), unmeasured P&L
    (None) excluded and counted, returns (rows, diagnostics dict).
  * metrics_for: empty input -> 0 trades, total 0.0, PF from empty, drawdown
    None with reason no_trades, pnl_pct None with BANKROLL_MISSING; with a
    positive bankroll pnl_pct and max_drawdown_pct computed from the single
    recorded bankroll; band_win_rate uses settled rows only (market_won 0/1),
    early exits counted win_rate_unmeasurable yet contributing P&L; max
    drawdown dollars from the cumulative path; accepted/acceptance_failures
    present.
  * walk_grid: one result per grid combination; parameter_invariance emitted
    when every row is identical (e.g. empty OOS population) and absent when
    rows differ.
  * run: writes v11_sweep_real.json + .md to out_dir, report structure
    (split/bankroll/v10/v11_grid), grid length == product of grid sizes,
    v10 OOS excludes unmeasured P&L rows, JSON parses back equal to the
    returned report, MD exists and is non-empty.
  * load_day0_balance: real DB file with a kalshi row -> (value, provenance);
    missing DB -> (None, db_missing); missing/unreadable table ->
    (None, day0_balance_unreadable); row with NULL balance ->
    (None, day0_balance_empty).
  * main: monkeypatched load_trades/load_day0_balance, argv out dir, prints and
    returns 0.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "tools" / "v11_sweep.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO))

import tools.v11_sweep as v  # noqa: E402
from tools.v11_sweep_metrics import (  # noqa: E402
    V11_ENTRY_BAND_GRID,
    V11_MIN_EDGE_CENTS_GRID,
    V11_SHRINKAGE_GRID,
)


def _trade(ts, price_cents, model, market, pnl=1.0, won=1):
    return {
        "venue": "kalshi",
        "order_ts": ts,
        "entry_price_cents": price_cents,
        "model_prob": model,
        "market_prob": market,
        "realized_pnl_dollars": pnl,
        "market_won": won,
    }


# --- shrink_edge_cents --------------------------------------------------------


def test_shrink_edge_full_and_zero_and_half():
    assert v.shrink_edge_cents(0.7, 0.5, 0.0) == pytest.approx(20.0)
    assert v.shrink_edge_cents(0.7, 0.5, 1.0) == 0.0
    assert v.shrink_edge_cents(0.7, 0.5, 0.5) == pytest.approx(10.0)


def test_shrink_edge_none_when_probability_missing():
    assert v.shrink_edge_cents(None, 0.5, 0.3) is None
    assert v.shrink_edge_cents(0.7, None, 0.3) is None
    assert v.shrink_edge_cents(None, None, 0.3) is None


# --- chronological_split ------------------------------------------------------


def test_chronological_split_70_30_default():
    trades = [_trade(f"2026-01-0{i+1}T00:00:00Z", 50, 0.6, 0.5) for i in range(10)]
    is_rows, oos_rows = v.chronological_split(trades)
    assert len(is_rows) == 7
    assert len(oos_rows) == 3
    # sorted chronologically, IS is the earliest 7
    assert is_rows == sorted(trades, key=lambda t: t["order_ts"])[:7]
    assert oos_rows == sorted(trades, key=lambda t: t["order_ts"])[7:]


def test_chronological_split_unsorted_input_is_sorted():
    trades = [
        _trade("2026-01-05T00:00:00Z", 50, 0.6, 0.5),
        _trade("2026-01-01T00:00:00Z", 50, 0.6, 0.5),
        _trade("2026-01-03T00:00:00Z", 50, 0.6, 0.5),
        _trade("2026-01-02T00:00:00Z", 50, 0.6, 0.5),
        _trade("2026-01-04T00:00:00Z", 50, 0.6, 0.5),
    ]
    is_rows, oos_rows = v.chronological_split(trades)
    assert [t["order_ts"] for t in is_rows] == [
        "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]
    assert [t["order_ts"] for t in oos_rows] == [
        "2026-01-04T00:00:00Z", "2026-01-05T00:00:00Z"]


def test_chronological_split_empty_and_fraction_edges():
    assert v.chronological_split([]) == ([], [])
    trades = [_trade(f"2026-01-0{i+1}T00:00:00Z", 50, 0.6, 0.5) for i in range(4)]
    is_rows, oos_rows = v.chronological_split(trades, oos_fraction=0.0)
    assert len(is_rows) == 4 and oos_rows == []
    is_rows, oos_rows = v.chronological_split(trades, oos_fraction=1.0)
    assert is_rows == [] and len(oos_rows) == 4


# --- select_rows --------------------------------------------------------------


def test_select_rows_inclusive_band_and_strict_min_edge():
    trades = [
        _trade("t0", 55, 0.60, 0.50),   # edge 10c, in band
        _trade("t1", 55, 0.55, 0.50),   # edge 5c == min
        _trade("t2", 55, 0.55, 0.50),   # duplicate edge, in
        _trade("t3", 60, 0.60, 0.50),   # edge 10c at high boundary (inclusive)
        _trade("t4", 61, 0.60, 0.50),   # outside band high
        _trade("t5", 49, 0.60, 0.50),   # outside band low
    ]
    # min_edge 5c: t0/t3 edge 10 in, t1/t2 edge 5 == min passes, t4/t5 outside
    selected, diag = v.select_rows(trades, 5.0, 0.0, (0.50, 0.60))
    assert {t["order_ts"] for t in selected} == {"t0", "t1", "t2", "t3"}
    assert diag["outside_band"] == 2
    assert diag.get("below_min_edge", 0) == 0


def test_select_rows_edge_equal_to_min_passes_strict_boundary():
    # edge == min_edge must PASS (the docstring says strict rejects edge < min)
    trades = [_trade("t0", 50, 0.55, 0.50)]  # edge 5c
    selected, diag = v.select_rows(trades, 5.0, 0.0, (0.40, 0.70))
    assert len(selected) == 1
    assert diag.get("below_min_edge", 0) == 0


def test_select_rows_edge_below_min_rejected():
    trades = [_trade("t0", 50, 0.52, 0.50)]  # edge 2c
    selected, diag = v.select_rows(trades, 5.0, 0.0, (0.40, 0.70))
    assert selected == []
    assert diag["below_min_edge"] == 1


def test_select_rows_missing_probabilities_not_admitted():
    trades = [
        _trade("t0", 50, None, 0.50),
        _trade("t1", 50, 0.60, None),
        _trade("t2", 50, None, None),
        _trade("t3", 50, 0.60, 0.50),
    ]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (0.40, 0.70))
    assert [t["order_ts"] for t in selected] == ["t3"]
    assert diag["edge_unmeasurable"] == 3


def test_select_rows_unmeasured_pnl_excluded_and_counted():
    trades = [
        _trade("t0", 50, 0.60, 0.50, pnl=None),
        _trade("t1", 50, 0.60, 0.50, pnl=2.0),
    ]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (0.40, 0.70))
    assert [t["order_ts"] for t in selected] == ["t1"]
    assert diag["unmeasured_pnl"] == 1


def test_select_rows_missing_or_bool_price_counted():
    trades = [
        _trade("t0", 50, 0.60, 0.50),
        {"venue": "kalshi", "order_ts": "t1", "entry_price_cents": None,
         "model_prob": 0.6, "market_prob": 0.5, "realized_pnl_dollars": 1.0,
         "market_won": 1},
        {"venue": "kalshi", "order_ts": "t2", "entry_price_cents": True,
         "model_prob": 0.6, "market_prob": 0.5, "realized_pnl_dollars": 1.0,
         "market_won": 1},
        {"venue": "kalshi", "order_ts": "t3",
         "model_prob": 0.6, "market_prob": 0.5, "realized_pnl_dollars": 1.0,
         "market_won": 1},
    ]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (0.40, 0.70))
    assert [t["order_ts"] for t in selected] == ["t0"]
    assert diag["price_missing"] == 3


def test_select_rows_empty_input():
    selected, diag = v.select_rows([], 0.0, 0.0, (0.40, 0.70))
    assert selected == []
    assert diag == {}


# --- metrics_for --------------------------------------------------------------


def test_metrics_for_empty_input_missing_metrics_not_zeroed():
    m = v.metrics_for([])
    assert m["trades"] == 0
    assert m["total_pnl_dollars"] == 0.0
    assert m["max_drawdown_dollars"] == 0.0
    assert m["max_drawdown_pct"] is None
    assert m["max_drawdown_pct_missing_reason"] == "no_trades"
    assert m["pnl_pct"] is None
    assert m["pnl_pct_missing_reason"] == v.BANKROLL_MISSING
    assert m["band_win_rate"] is None or isinstance(m["band_win_rate"], float)
    assert "accepted" in m and "acceptance_failures" in m


def test_metrics_for_pnl_and_drawdown_with_bankroll():
    # prices in the default band_win_rate window (0.72-0.83) so the win-rate
    # population is non-empty; pnl/drawdown are price-independent
    trades = [
        _trade("t0", 75, 0.6, 0.5, pnl=10.0),
        _trade("t1", 78, 0.6, 0.5, pnl=-5.0),
        _trade("t2", 80, 0.6, 0.5, pnl=-3.0),
    ]
    m = v.metrics_for(trades, bankroll=100.0)
    assert m["trades"] == 3
    assert m["total_pnl_dollars"] == pytest.approx(2.0)
    assert m["pnl_pct"] == pytest.approx(2.0, abs=1e-6)
    # cumulative: 10, 5, 2 -> peak 10, max dd 8
    assert m["max_drawdown_dollars"] == pytest.approx(8.0)
    assert m["max_drawdown_pct"] == pytest.approx(8.0, abs=1e-6)
    assert m["max_drawdown_pct_missing_reason"] is None
    assert m["bankroll_dollars"] == 100.0
    assert m["win_rate_unmeasurable"] == 0
    assert m["band_win_rate_n"] == 3
    assert m["band_win_rate"] == 1.0


def test_metrics_for_early_exit_counted_unmeasurable_but_pnl_counts():
    trades = [
        _trade("t0", 75, 0.6, 0.5, pnl=4.0, won=1),
        _trade("t1", 80, 0.6, 0.5, pnl=-2.0, won=None),  # early exit
    ]
    m = v.metrics_for(trades, bankroll=100.0)
    assert m["trades"] == 2
    assert m["total_pnl_dollars"] == pytest.approx(2.0)
    assert m["win_rate_unmeasurable"] == 1
    assert m["band_win_rate_n"] == 1
    assert m["band_win_rate"] == 1.0


def test_metrics_for_no_bankroll_leaves_pct_missing():
    m = v.metrics_for([_trade("t0", 50, 0.6, 0.5, pnl=3.0)], bankroll=None)
    assert m["pnl_pct"] is None
    assert m["pnl_pct_missing_reason"] == v.BANKROLL_MISSING
    assert m["max_drawdown_pct"] is None
    assert m["max_drawdown_pct_missing_reason"] == v.BANKROLL_MISSING
    assert m["total_pnl_dollars"] == pytest.approx(3.0)
    assert m["max_drawdown_dollars"] == 0.0


def test_metrics_for_zero_bankroll_treated_as_missing():
    m = v.metrics_for([_trade("t0", 50, 0.6, 0.5, pnl=3.0)], bankroll=0.0)
    assert m["pnl_pct"] is None
    assert m["pnl_pct_missing_reason"] == v.BANKROLL_MISSING


# --- walk_grid ----------------------------------------------------------------


def _varied_trades():
    # 10 trades with edges 1..10c at in-band prices so the min-edge grid
    # (2.5/3.0/3.5) and the shrinkage grid change the selected subset
    return [
        _trade(f"t{i}", 75, 0.50 + (i + 1) / 100.0, 0.50, pnl=1.0)
        for i in range(10)
    ]


def test_walk_grid_grid_size_and_no_invariance_when_varying():
    trades = _varied_trades()
    results = v.walk_grid(trades, bankroll=1000.0)
    expected = (len(V11_MIN_EDGE_CENTS_GRID)
               * len(V11_SHRINKAGE_GRID)
               * len(V11_ENTRY_BAND_GRID))
    assert len(results) == expected
    assert all("parameter_invariance" not in r for r in results)


def test_walk_grid_empty_oos_emits_invariance():
    results = v.walk_grid([], bankroll=1000.0)
    assert len(results) == (len(V11_MIN_EDGE_CENTS_GRID)
                           * len(V11_SHRINKAGE_GRID)
                           * len(V11_ENTRY_BAND_GRID))
    assert all(r.get("parameter_invariance") for r in results)
    assert all(r["metrics"]["trades"] == 0 for r in results)


def test_walk_grid_entries_have_keys():
    results = v.walk_grid(_varied_trades(), bankroll=100.0)
    required = {"model_min_edge_cents", "prob_shrinkage_lambda",
                "entry_band", "diagnostics", "metrics"}
    for r in results:
        assert required <= set(r)
        assert r["entry_band"] in [list(b) for b in V11_ENTRY_BAND_GRID]


# --- run ----------------------------------------------------------------------


def test_run_writes_json_and_md_and_structure(tmp_path):
    trades = [_trade(f"t{i}", 50, 0.60, 0.50, pnl=1.0) for i in range(10)]
    report, json_path, md_path = v.run(trades, tmp_path, bankroll=1000.0)
    assert json_path == tmp_path / "v11_sweep_real.json"
    assert md_path == tmp_path / "v11_sweep_real.md"
    assert json_path.exists() and md_path.exists()
    assert md_path.read_text().startswith("# v11 walk-forward sweep")
    on_disk = json.loads(json_path.read_text())
    assert on_disk == report
    assert report["split"]["kalshi_rows"] == 10
    assert report["split"]["is_rows"] == 7
    assert report["split"]["oos_rows"] == 3
    assert report["bankroll"]["dollars"] == 1000.0
    assert report["v10"]["parameters"] == v.V10_PARAMETERS
    assert len(report["v11_grid"]) == (len(V11_MIN_EDGE_CENTS_GRID)
                                      * len(V11_SHRINKAGE_GRID)
                                      * len(V11_ENTRY_BAND_GRID))
    # every grid row is present and metrics have the documented keys
    for row in report["v11_grid"]:
        assert "metrics" in row and "diagnostics" in row


def test_run_v10_excludes_unmeasured_pnl(tmp_path):
    trades = [_trade(f"t{i}", 50, 0.60, 0.50, pnl=1.0) for i in range(6)]
    trades.append(_trade("t6", 50, 0.60, 0.50, pnl=None))  # last -> OOS
    report, _, _ = v.run(trades, tmp_path, bankroll=1000.0)
    # v10 OOS metrics only include rows with realized P&L; the unmeasured
    # last row must not be zero-filled or counted
    oos = report["v10"]["oos_metrics"]
    assert oos["trades"] == 2  # t4,t5 measurable; t6 excluded
    assert oos["total_pnl_dollars"] == pytest.approx(2.0)


def test_run_empty_trades_still_writes_and_does_not_crash(tmp_path):
    report, json_path, md_path = v.run([], tmp_path, bankroll=1000.0)
    assert report["split"]["kalshi_rows"] == 0
    assert report["split"]["is_rows"] == 0 and report["split"]["oos_rows"] == 0
    assert json_path.exists() and md_path.exists()
    on_disk = json.loads(json_path.read_text())
    assert on_disk == report
    # all grid rows identical (empty population) -> invariance flagged
    assert all(r.get("parameter_invariance") for r in report["v11_grid"])


def test_run_non_kalshi_rows_excluded_from_split(tmp_path):
    trades = [_trade(f"t{i}", 50, 0.60, 0.50, pnl=1.0) for i in range(6)]
    trades.append({"venue": "polymarket_us", "order_ts": "zzz", "entry_price_cents": 50,
                   "model_prob": 0.6, "market_prob": 0.5,
                   "realized_pnl_dollars": 1.0, "market_won": 1})
    report, _, _ = v.run(trades, tmp_path, bankroll=1000.0)
    assert report["split"]["kalshi_rows"] == 6
    assert report["split"]["is_rows"] + report["split"]["oos_rows"] == 6


# --- load_day0_balance --------------------------------------------------------


def _make_db(path: Path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE day0_balance (venue TEXT, balance REAL, source TEXT,"
                 " recorded_at TEXT)")
    conn.executemany("INSERT INTO day0_balance VALUES (?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_load_day0_balance_reads_row(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("kalshi", 1234.5, "paper", "2026-01-01T00:00:00Z")])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, prov = v.load_day0_balance()
    assert balance == 1234.5
    assert prov["source"] == "paper"
    assert prov["recorded_at"] == "2026-01-01T00:00:00Z"


def test_load_day0_balance_missing_db(tmp_path, monkeypatch):
    monkeypatch.setattr(v, "KALSHI_DB", tmp_path / "nope.db")
    balance, prov = v.load_day0_balance()
    assert balance is None
    assert prov["source"] == "db_missing"


def test_load_day0_balance_missing_table(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE other (x INTEGER)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, prov = v.load_day0_balance()
    assert balance is None
    assert prov["source"] == "day0_balance_unreadable"


def test_load_day0_balance_null_balance(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("kalshi", None, "paper", None)])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, prov = v.load_day0_balance()
    assert balance is None
    assert prov["source"] == "day0_balance_empty"


def test_load_day0_balance_non_kalshi_row_not_used(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("polymarket_us", 999.0, "paper", None),
                 ("kalshi", 42.0, "paper", None)])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, _ = v.load_day0_balance()
    assert balance == 42.0


# --- main ---------------------------------------------------------------------


def test_main_prints_and_writes_with_monkeypatched_inputs(tmp_path, monkeypatch, capsys):
    trades = [_trade(f"t{i}", 50, 0.60, 0.50, pnl=1.0) for i in range(8)]
    monkeypatch.setattr(v, "load_trades", lambda: (trades, {"n": len(trades)}))
    monkeypatch.setattr(v, "load_day0_balance",
                        lambda: (500.0, {"source": "test"}))
    monkeypatch.setattr(sys, "argv", ["v11_sweep", str(tmp_path)])
    assert v.main() == 0
    out = capsys.readouterr().out
    assert "load_trades stats" in out
    assert "day0 balance: 500.0" in out
    assert "wrote" in out
    assert (tmp_path / "v11_sweep_real.json").exists()
    assert (tmp_path / "v11_sweep_real.md").exists()