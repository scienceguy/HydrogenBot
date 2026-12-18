"""Focused tests for the honest v11 walk-forward sweep driver.

All tests use injected trade lists; no database, network, or repo config.
"""

import json

import pytest

from tools.v11_sweep import (
    BANKROLL_MISSING,
    chronological_split,
    metrics_for,
    run,
    select_rows,
    shrink_edge_cents,
    walk_grid,
)
from tools.v11_sweep_metrics import FAIL_DRAWDOWN, FAIL_PNL_PCT


def _trade(price=75, model=0.80, pnl=0.05, won=1, ts="2026-12-01T00:00:00Z",
           venue="kalshi", market="auto"):
    if market == "auto":
        market = price / 100.0 if isinstance(price, (int, float)) else None
    return {
        "venue": venue,
        "entry_price_cents": price,
        "model_prob": model,
        "market_prob": market,
        "realized_pnl_dollars": pnl,
        "market_won": won,
        "order_ts": ts,
    }


def test_shrink_edge_arithmetic():
    # shrunk edge = (1 - lam) * (model - market) * 100
    assert shrink_edge_cents(0.80, 0.75, 0.25) == pytest.approx(3.75)
    assert shrink_edge_cents(0.80, 0.75, 0.20) == pytest.approx(4.0)
    assert shrink_edge_cents(0.80, 0.75, 0.0) == pytest.approx(5.0)
    assert shrink_edge_cents(0.70, 0.75, 0.25) == pytest.approx(-3.75)


def test_shrink_edge_missing_inputs():
    assert shrink_edge_cents(None, 0.75, 0.25) is None
    assert shrink_edge_cents(0.80, None, 0.25) is None


def test_select_band_inclusive_boundaries():
    # min-edge 0 so only band membership decides; each row's model stays
    # above market so it is not knocked out by the edge filter.
    rows = [
        _trade(price=71, model=0.75),
        _trade(price=72, model=0.78),
        _trade(price=83, model=0.88),
        _trade(price=84, model=0.90),
    ]
    selected, diag = select_rows(rows, 0.0, 0.25, (0.72, 0.83))
    assert [t["entry_price_cents"] for t in selected] == [72, 83]
    assert diag["outside_band"] == 2


def test_select_min_edge_uses_shrunk_edge():
    # model .80 vs market .75: shrunk edge 3.75c at lam=0.25
    rows = [_trade(price=75, model=0.80)]
    selected, _ = select_rows(rows, 3.0, 0.25, (0.72, 0.83))
    assert len(selected) == 1
    selected, diag = select_rows(rows, 4.0, 0.25, (0.72, 0.83))
    assert selected == []
    assert diag["below_min_edge"] == 1
    # lower shrinkage keeps more edge: lam=0.20 gives 4.0c, passes min 4.0
    selected, _ = select_rows(rows, 4.0, 0.20, (0.72, 0.83))
    assert len(selected) == 1


def test_select_missing_model_prob_excluded_and_counted():
    selected, diag = select_rows([_trade(model=None)], 0.0, 0.25, (0.72, 0.83))
    assert selected == []
    assert diag["edge_unmeasurable"] == 1


def test_select_unmeasured_pnl_excluded_and_counted():
    selected, diag = select_rows([_trade(pnl=None)], 0.0, 0.25, (0.72, 0.83))
    assert selected == []
    assert diag["unmeasured_pnl"] == 1


def test_chronological_split_orders_by_ts():
    rows = [_trade(ts=f"2026-12-{day:02d}T00:00:00Z") for day in range(10, 0, -1)]
    is_rows, oos_rows = chronological_split(rows)
    assert len(is_rows) == 7
    assert len(oos_rows) == 3
    assert oos_rows[0]["order_ts"] == "2026-12-08T00:00:00Z"
    assert oos_rows[-1]["order_ts"] == "2026-12-10T00:00:00Z"


def test_metrics_profit_factor_and_total_from_recorded_pnl():
    metrics = metrics_for([_trade(pnl=0.10), _trade(pnl=-0.04)])
    assert metrics["total_pnl_dollars"] == pytest.approx(0.06)
    assert metrics["profit_factor"] == pytest.approx(2.5)
    assert metrics["trades"] == 2


def test_metrics_without_bankroll_fail_percent_criteria():
    # 60 in-band winners plus one small loss: with no recorded bankroll the
    # two percent criteria must fail as missing, never as zero.
    rows = [_trade(pnl=0.01, won=1) for _ in range(59)] + [_trade(pnl=-0.005, won=0)]
    metrics = metrics_for(rows)
    assert metrics["trades"] == 60
    assert metrics["pnl_pct"] is None
    assert metrics["pnl_pct_missing_reason"] == BANKROLL_MISSING
    assert metrics["max_drawdown_pct_missing_reason"] == BANKROLL_MISSING
    assert metrics["accepted"] is False
    assert set(metrics["acceptance_failures"]) == {FAIL_PNL_PCT, FAIL_DRAWDOWN}


def test_metrics_with_bankroll_basis_are_exact():
    total = 59 * 0.01 - 0.005
    rows = [_trade(pnl=0.01, won=1) for _ in range(59)] + [_trade(pnl=-0.005, won=0)]
    metrics = metrics_for(rows, bankroll=100.0)
    assert metrics["bankroll_dollars"] == 100.0
    assert metrics["pnl_pct"] == pytest.approx(total / 100.0 * 100.0)
    assert metrics["pnl_pct_missing_reason"] is None
    assert metrics["max_drawdown_pct"] == pytest.approx(0.005 / 100.0 * 100.0)
    assert metrics["max_drawdown_pct_missing_reason"] is None
    # With a stated basis every criterion has a computable value, and all
    # five are met by this synthetic population: the acceptance gate itself
    # is not the blocker on the real tape, the tape is.
    assert metrics["accepted"] is True
    assert metrics["acceptance_failures"] == []


def test_metrics_dollar_drop_without_bankroll_stays_dollars():
    # peak +0.10 then trough -0.01: dollar drawdown 0.11; the percent stays
    # missing because no bankroll was supplied.
    metrics = metrics_for([_trade(pnl=0.10), _trade(pnl=-0.11), _trade(pnl=0.005)])
    assert metrics["max_drawdown_dollars"] == pytest.approx(0.11)
    assert metrics["max_drawdown_pct"] is None
    assert metrics["max_drawdown_pct_missing_reason"] == BANKROLL_MISSING


def test_walk_grid_invariance_note_suppressed_when_diagnostics_differ():
    # price=84 is inside (0.72, 0.84) but outside (0.72, 0.83), so the two
    # bands select different populations; the invariance note must NOT fire.
    rows = [_trade(price=84, model=0.90)] + [_trade(price=71, model=0.80)]
    results = walk_grid(rows)
    with_note = [r for r in results if "parameter_invariance" in r]
    assert not with_note


def test_metrics_early_exit_counts_pnl_but_not_win_rate():
    exit_row = _trade(pnl=-0.07, won=None)
    metrics = metrics_for([_trade(pnl=0.05, won=1), exit_row])
    assert metrics["total_pnl_dollars"] == pytest.approx(-0.02)
    assert metrics["win_rate_unmeasurable"] == 1
    assert metrics["band_win_rate_n"] == 1


def test_metrics_empty_population_fails_everything():
    metrics = metrics_for([])
    assert metrics["trades"] == 0
    assert metrics["profit_factor"] is None
    assert metrics["band_win_rate"] is None
    assert metrics["max_drawdown_pct"] is None
    assert metrics["accepted"] is False
    assert len(metrics["acceptance_failures"]) == 5
    assert metrics["pnl_pct_missing_reason"] == BANKROLL_MISSING


def test_metrics_empty_population_with_bankroll_has_no_drawdown():
    # Empty selection must not compute drawdown 0.0: it is undefined, and a
    # 0.0 would pass the <2.5% criterion on zero trades.
    metrics = metrics_for([], bankroll=100.0)
    assert metrics["max_drawdown_pct"] is None
    assert metrics["max_drawdown_pct_missing_reason"] == "no_trades"
    assert metrics["max_drawdown_dollars"] == pytest.approx(0.0)
    assert metrics["accepted"] is False


def test_metrics_early_exit_dollar_drop_uses_recorded_pnl_only():
    metrics = metrics_for([_trade(pnl=0.05, won=1), _trade(pnl=-0.07, won=None)],
                          bankroll=100.0)
    assert metrics["max_drawdown_dollars"] == pytest.approx(0.07)
    assert metrics["max_drawdown_pct"] == pytest.approx(0.07)


def test_walk_grid_has_18_rows():
    results = walk_grid([_trade()])
    assert len(results) == 18
    keys = {(r["model_min_edge_cents"], r["prob_shrinkage_lambda"],
             tuple(r["entry_band"])) for r in results}
    assert len(keys) == 18


def test_walk_grid_discloses_parameter_invariance():
    # No model_prob anywhere: no grid parameter can act, so all rows are
    # identical and must say so instead of posing as independent evidence.
    results = walk_grid([_trade(model=None), _trade(model=None)])
    assert all("parameter_invariance" in r for r in results)
    assert all(r["metrics"]["trades"] == 0 for r in results)
    assert all(r["diagnostics"]["edge_unmeasurable"] == 2 for r in results)


def test_run_writes_outputs_and_separates_poly_rows(tmp_path):
    trades = [
        _trade(ts=f"2026-12-{day:02d}T00:00:00Z") for day in range(1, 11)
    ] + [_trade(venue="polymarket_us"), _trade(venue="polymarket_us")]
    report, json_path, md_path = run(trades, tmp_path)
    assert json_path.exists() and md_path.exists()
    assert report["split"]["kalshi_rows"] == 10
    assert report["split"]["oos_rows"] == 3
    assert report["v10"]["oos_metrics"]["trades"] == 3
    on_disk = json.loads(json_path.read_text(encoding="utf-8"))
    assert on_disk["split"] == report["split"]
    assert len(on_disk["v11_grid"]) == 18
