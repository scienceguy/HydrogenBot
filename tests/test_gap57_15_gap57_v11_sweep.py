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

New gaps filled by this re-audit (NOT restating the first GAP57-15 pass):
  1. chronological_split off-by-one/truncation: for n<10 the int() cut means
     a single trade is ALL OOS (IS 0 / OOS 1), n=3 is 2/1, and the 70/30 is
     approximate; oos_fraction > 1 makes the cut negative so a 4-row tape
     splits 2/2 instead of 0/4; oos_fraction < 0 over-splits (4/0); a
     missing/None order_ts sorts as "" first but the row keeps its raw value;
     mixed str/int order_ts raises TypeError on the sort.
  2. select_rows: NaN/inf price is counted outside_band (not price_missing),
     a string price is price_missing, a REVERSED band (low > high) selects
     nothing and counts outside_band, lam None raises TypeError from
     shrink_edge_cents instead of being treated as unmeasurable, and lam>1 /
     lam<0 flip the edge sign (lam=2 makes a 10c edge -10c; lam=-1 doubles it).
  3. shrink_edge_cents: lam None raises TypeError (no guard on lam), string
     probabilities are coerced by float (0.6-0.5 -> ~10c), bool probabilities
     coerce to 1.0/0.0 (True/False -> 100c).
  4. metrics_for does NOT filter: a row missing the realized_pnl_dollars key
     raises KeyError and a None realized_pnl raises TypeError (callers must
     pre-filter, which run()/select_rows() do); market_won 0.0/1.0 count as
     settled (float equality with the 0/1 tuple) while 2 is unmeasurable; a
     bool entry_price_cents=True is accepted as a win row (0.01) with
     win_rate_unmeasurable 0, inconsistent with select_rows which rejects
     bool prices.
  5. metrics_for max_drawdown DOWNSIDE BUG: the running peak starts at the
     FIRST cumulative value, so an initial losing streak understates drawdown
     from the day-0 bankroll - a single -100 trade reports 0.0 (true 100) and
     [-100,-50] reports 50.0 (true 150). Pinned as a characterization finding.
  6. metrics_for bankroll edges: NaN and negative bankroll leave pnl_pct None
     (BANKROLL_MISSING), but inf bankroll yields non-None 0.0 pnl_pct and
     max_drawdown_pct (total/inf) which could pass a <2.5% criterion.
  7. load_day0_balance: a zero balance returns (0.0, provenance) not None,
     a negative balance is returned as-is, multiple kalshi rows take the
     first (LIMIT 1, no ORDER BY), and a non-numeric balance string raises
     ValueError outside the try block instead of returning a missing marker.
  8. walk_grid: a single-row OOS population makes every grid signature
     identical and emits parameter_invariance on every row.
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

# --- chronological_split: truncation, fraction edges, missing order_ts ---------


@pytest.mark.parametrize("n,expected_is,expected_oos", [
    (1, 0, 1),   # int(1*0.7) == 0: a single trade is ALL OOS
    (2, 1, 1),
    (3, 2, 1),
    (7, 4, 3),
    (10, 7, 3),
])
def test_chronological_split_int_truncation(n, expected_is, expected_oos):
    trades = [_trade(f"t{i}", 50, 0.6, 0.5) for i in range(n)]
    is_rows, oos_rows = v.chronological_split(trades)
    assert len(is_rows) == expected_is
    assert len(oos_rows) == expected_oos


def test_chronological_split_fraction_above_one_negative_cut():
    # oos_fraction=1.5 -> cut=int(4*(1-1.5))=-2: IS=ordered[:-2] (2 rows),
    # OOS=ordered[-2:] (2 rows): silently 50/50, not 0/4.
    trades = [_trade(f"t{i}", 50, 0.6, 0.5) for i in range(4)]
    is_rows, oos_rows = v.chronological_split(trades, oos_fraction=1.5)
    assert len(is_rows) == 2 and len(oos_rows) == 2


def test_chronological_split_negative_fraction_oversplits():
    # oos_fraction=-0.5 -> cut=int(4*1.5)=6 > len: all 4 in IS, OOS empty.
    trades = [_trade(f"t{i}", 50, 0.6, 0.5) for i in range(4)]
    is_rows, oos_rows = v.chronological_split(trades, oos_fraction=-0.5)
    assert len(is_rows) == 4 and oos_rows == []


def test_chronological_split_missing_order_ts_sorts_first_keeps_raw_value():
    empty = {"venue": "kalshi", "order_ts": "",
             "entry_price_cents": 50, "model_prob": 0.6, "market_prob": 0.5,
             "realized_pnl_dollars": 1.0, "market_won": 1}
    none_ts = {"venue": "kalshi", "order_ts": None,
               "entry_price_cents": 50, "model_prob": 0.6, "market_prob": 0.5,
               "realized_pnl_dollars": 1.0, "market_won": 1}
    later = _trade("2026-01-02T00:00:00Z", 50, 0.6, 0.5)
    is_rows, oos_rows = v.chronological_split([later, empty, none_ts])
    # "" and None both sort as "" and are stable-first; the row keeps its raw value
    assert is_rows[0] is empty
    assert is_rows[1] is none_ts
    assert is_rows[0]["order_ts"] == ""
    assert is_rows[1]["order_ts"] is None
    assert oos_rows == [later]


def test_chronological_split_mixed_str_int_order_ts_raises():
    trades = [_trade("t1", 50, 0.6, 0.5), _trade(5, 50, 0.6, 0.5)]
    with pytest.raises(TypeError):
        v.chronological_split(trades)


# --- select_rows: NaN/inf/string prices, reversed band, lam edges --------------


def test_select_rows_nan_and_inf_price_counted_outside_band():
    trades = [
        _trade("t0", float("nan"), 0.6, 0.5),
        _trade("t1", float("inf"), 0.6, 0.5),
        _trade("t2", float("-inf"), 0.6, 0.5),
        _trade("t3", 50, 0.6, 0.5),
    ]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (0.0, 100.0))
    assert [t["order_ts"] for t in selected] == ["t3"]
    # NaN never satisfies the band comparison, so it is outside_band, not
    # price_missing; inf likewise.
    assert diag["outside_band"] == 3
    # diag is dict(Counter): an unobserved category key is ABSENT, not 0.
    assert diag.get("price_missing", 0) == 0


def test_select_rows_string_price_counted_price_missing():
    trades = [_trade("t0", "50", 0.6, 0.5)]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (0.0, 100.0))
    assert selected == []
    assert diag["price_missing"] == 1


def test_select_rows_reversed_band_selects_nothing():
    trades = [_trade("t0", 50, 0.6, 0.5)]
    selected, diag = v.select_rows(trades, 0.0, 0.0, (60.0, 40.0))
    assert selected == []
    assert diag["outside_band"] == 1


def test_select_rows_lam_none_raises_type_error():
    # shrink_edge_cents guards model/market None but not lam itself.
    with pytest.raises(TypeError):
        v.select_rows([_trade("t0", 50, 0.6, 0.5)], 0.0, None, (0.0, 100.0))


def test_select_rows_lam_greater_than_one_flips_edge_sign():
    # lam=2 -> edge = (1-2)*(model-market)*100 = -10 for a 10c edge, so a
    # >=0 min_edge rejects it: the shrinkage grid never has lam>1, but the
    # function does not reject it.
    trades = [_trade("t0", 50, 0.6, 0.5)]
    selected, diag = v.select_rows(trades, 0.0, 2.0, (0.0, 100.0))
    assert selected == []
    assert diag["below_min_edge"] == 1


def test_select_rows_lam_negative_doubles_edge():
    trades = [_trade("t0", 50, 0.6, 0.5)]  # edge 10c; lam=-1 -> 20c
    selected, diag = v.select_rows(trades, 15.0, -1.0, (0.0, 100.0))
    assert [t["order_ts"] for t in selected] == ["t0"]
    assert diag.get("below_min_edge", 0) == 0


# --- shrink_edge_cents: lam/prob type edges ------------------------------------


def test_shrink_edge_cents_lam_none_raises_type_error():
    with pytest.raises(TypeError):
        v.shrink_edge_cents(0.6, 0.5, None)


def test_shrink_edge_cents_string_probabilities_coerced():
    # float() coercion, not validation: numeric strings work.
    assert v.shrink_edge_cents("0.6", "0.5", 0.0) == pytest.approx(10.0)


def test_shrink_edge_cents_bool_probabilities_coerce_to_one_zero():
    # True is 1.0, False is 0.0 -> a 100c edge, the same as the boundary.
    assert v.shrink_edge_cents(True, False, 0.0) == pytest.approx(100.0)


# --- metrics_for: missing pnl key / None pnl are caller-filtered ----------------


def test_metrics_for_missing_pnl_key_raises_keyerror():
    # metrics_for itself does not filter; a row without the key raises KeyError.
    row = {"venue": "kalshi", "order_ts": "t0", "entry_price_cents": 50,
           "model_prob": 0.6, "market_prob": 0.5, "market_won": 1}
    with pytest.raises(KeyError):
        v.metrics_for([row])


def test_metrics_for_none_pnl_raises_type_error():
    # None is not float-able; callers (run v10 / select_rows) must exclude it.
    with pytest.raises(TypeError):
        v.metrics_for([_trade("t0", 50, 0.6, 0.5, pnl=None)])


def test_metrics_for_market_won_zero_and_one_float_counted():
    # 0.0 == 0 and 1.0 == 1, so float outcomes count as settled.
    m = v.metrics_for([
        _trade("t0", 75, 0.6, 0.5, pnl=1.0, won=0.0),
        _trade("t1", 75, 0.6, 0.5, pnl=1.0, won=1.0),
    ], bankroll=1000.0)
    assert m["win_rate_unmeasurable"] == 0
    assert m["band_win_rate_n"] == 2
    assert m["band_win_rate"] == 0.5


def test_metrics_for_market_won_two_unmeasurable():
    m = v.metrics_for([_trade("t0", 75, 0.6, 0.5, pnl=1.0, won=2)],
                      bankroll=1000.0)
    assert m["win_rate_unmeasurable"] == 1
    assert m["band_win_rate_n"] == 0
    assert m["band_win_rate"] is None


def test_metrics_for_bool_entry_price_accepted_as_win_row():
    # Unlike select_rows (which rejects bool prices), metrics_for's isinstance
    # check accepts True as 1 -> 0.01 price, a win row, not unmeasurable.
    m = v.metrics_for([_trade("t0", True, 0.6, 0.5, pnl=1.0, won=1)],
                      bankroll=1000.0)
    assert m["trades"] == 1
    assert m["win_rate_unmeasurable"] == 0
    assert m["band_win_rate_n"] == 0  # 0.01 is outside the default win band
    assert m["band_win_rate"] is None


# --- metrics_for: drawdown starts at the first cumulative (understatement) -----


def test_metrics_for_single_losing_trade_drawdown_zero_finding():
    # The peak starts at cumulative[0] = -100, so the drop from the day-0
    # bankroll (0 P&L) to -100 is not counted: 0.0 instead of the true 100.
    m = v.metrics_for([_trade("t0", 75, 0.6, 0.5, pnl=-100.0, won=0)],
                      bankroll=1000.0)
    assert m["max_drawdown_dollars"] == 0.0
    assert m["max_drawdown_dollars"] != 100.0


def test_metrics_for_initial_losing_streak_understates_drawdown_finding():
    # cumulative [-100, -150]; code peak starts at -100 -> dd 50; true from 0
    # is 150. Pinned as a finding, not fixed.
    m = v.metrics_for([
        _trade("t0", 75, 0.6, 0.5, pnl=-100.0, won=0),
        _trade("t1", 75, 0.6, 0.5, pnl=-50.0, won=0),
    ], bankroll=1000.0)
    assert m["max_drawdown_dollars"] == pytest.approx(50.0)
    assert m["max_drawdown_dollars"] != pytest.approx(150.0)


# --- metrics_for: bankroll NaN/negative/inf ------------------------------------


def test_metrics_for_nan_bankroll_missing():
    m = v.metrics_for([_trade("t0", 75, 0.6, 0.5, pnl=100.0, won=1)],
                      bankroll=float("nan"))
    assert m["pnl_pct"] is None
    assert m["pnl_pct_missing_reason"] == v.BANKROLL_MISSING


def test_metrics_for_negative_bankroll_missing():
    m = v.metrics_for([_trade("t0", 75, 0.6, 0.5, pnl=100.0, won=1)],
                      bankroll=-1000.0)
    assert m["pnl_pct"] is None
    assert m["pnl_pct_missing_reason"] == v.BANKROLL_MISSING


def test_metrics_for_infinite_bankroll_yields_zero_percent_not_none():
    # inf > 0 is True, so pnl_pct = total/inf = 0.0 and max_drawdown_pct =
    # dd/inf = 0.0: non-None zeros that could pass a <2.5% criterion.
    m = v.metrics_for([_trade("t0", 75, 0.6, 0.5, pnl=100.0, won=1)],
                      bankroll=float("inf"))
    assert m["pnl_pct"] == 0.0
    assert m["max_drawdown_pct"] == 0.0


# --- load_day0_balance: zero/negative/multiple/non-numeric ---------------------


def test_load_day0_balance_zero_balance_returned_not_missing(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("kalshi", 0.0, "paper", None)])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, prov = v.load_day0_balance()
    assert balance == 0.0  # not None: the loader does not treat 0 as missing
    assert prov["source"] == "paper"


def test_load_day0_balance_negative_and_multiple_kalshi_rows(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("kalshi", -50.0, "paper", None),
                 ("kalshi", 999.0, "paper", None)])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    balance, _ = v.load_day0_balance()
    # LIMIT 1 with no ORDER BY: the first inserted kalshi row wins.
    assert balance == -50.0


def test_load_day0_balance_non_numeric_balance_raises_value_error(tmp_path, monkeypatch):
    db = tmp_path / "kalshi.db"
    _make_db(db, [("kalshi", "notanumber", "paper", None)])
    monkeypatch.setattr(v, "KALSHI_DB", db)
    # float() is outside the try block, so ValueError propagates instead of a
    # (None, day0_balance_empty) marker.
    with pytest.raises(ValueError):
        v.load_day0_balance()


# --- walk_grid: single-row population is fully invariant -----------------------


def test_walk_grid_single_row_population_emits_invariance():
    results = v.walk_grid([_trade("t0", 50, 0.6, 0.5, pnl=1.0)],
                         bankroll=1000.0)
    assert len(results) == (len(V11_MIN_EDGE_CENTS_GRID)
                           * len(V11_SHRINKAGE_GRID)
                           * len(V11_ENTRY_BAND_GRID))
    assert all(r.get("parameter_invariance") for r in results)
