"""v11 walk-forward sweep driver over the recorded dry-run tape.

Run as: .venv/bin/python -m tools.v11_sweep [output_dir]

Honest reconstruction rules:
- Trade rows come from tools.v11_loss_attribution.load_trades(), the same
  reconstruction as the published baseline (141 Kalshi rows: 118 settled +
  23 early exits). Early exits are included with their recorded P&L.
- Rows without recorded realized P&L are UNMEASURED: excluded from every
  metric, counted in diagnostics, never zero-filled.
- Percent metrics use the single recorded day-0 paper bankroll (the
  day0_balance table) as their stated basis; when that row is absent the
  percent is None and FAILS acceptance rather than being fabricated, and it
  is never defaulted to 1.0 to make numbers flow.
- IS/OOS split is chronological on order_ts: first 70% IS, last 30% OOS.
- v10 is the recorded unfiltered tape (no band/edge filter); its parameter
  values are not recoverable from this tree and are reported as missing.
- When a grid parameter cannot act (e.g. model_prob absent), the affected
  rows are counted in per-row diagnostics and an invariance note is emitted
  instead of presenting identical rows as independent evidence.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from tools.v11_loss_attribution import KALSHI_DB, load_trades
from tools.v11_sweep_metrics import (
    V11_ENTRY_BAND_GRID,
    V11_MIN_EDGE_CENTS_GRID,
    V11_SHRINKAGE_GRID,
    band_win_rate,
    meets_v11_acceptance,
    profit_factor,
)

OOS_FRACTION = 0.30
V10_PARAMETERS = "v10_parameters_missing"
BANKROLL_MISSING = "no_recorded_equity_denominator"


def load_day0_balance():
    """Read the recorded Kalshi paper bankroll, read-only.

    Returns (balance_or_None, provenance_dict). None when the row or table
    is absent: a missing bankroll must fail a percent metric as missing,
    never default to 1.0 to make percentages flow.
    """
    if not KALSHI_DB.exists():
        return None, {"source": "db_missing", "recorded_at": None}
    conn = sqlite3.connect(f"file:{KALSHI_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT venue, balance, source, recorded_at FROM day0_balance"
            " WHERE venue = 'kalshi' LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None, {"source": "day0_balance_unreadable", "recorded_at": None}
    finally:
        conn.close()
    if row is None or row["balance"] is None:
        return None, {"source": "day0_balance_empty", "recorded_at": None}
    return float(row["balance"]), {
        "source": row["source"], "recorded_at": row["recorded_at"],
    }


def shrink_edge_cents(model_prob, market_prob, lam) -> float | None:
    """Fee-exclusive model edge in cents after shrinkage toward the market.

    shrunk = (1 - lam) * model + lam * market, so the edge over market is
    (1 - lam) * (model - market) * 100. None when either input is missing.
    """
    if model_prob is None or market_prob is None:
        return None
    return (1.0 - lam) * (float(model_prob) - float(market_prob)) * 100.0


def select_rows(trades, min_edge_cents, lam, band):
    """Filter rows by entry band and shrunk min-edge; return (rows, diagnostics).

    Boundary convention: the entry-band check is inclusive
    (low_cents <= price <= high_cents); the min-edge check is strict
    (edge < min_edge_cents rejects), so edge == min_edge_cents passes.
    Rows lacking model_prob or market_prob cannot be edge-evaluated: they are
    excluded and counted as edge_unmeasurable, never silently admitted.
    Rows without recorded realized P&L are unmeasured: excluded and counted.
    """
    low_cents, high_cents = band[0] * 100.0, band[1] * 100.0
    diag = Counter()
    selected = []
    for trade in trades:
        price = trade.get("entry_price_cents")
        if not isinstance(price, (int, float)) or isinstance(price, bool):
            diag["price_missing"] += 1
            continue
        if not (low_cents <= float(price) <= high_cents):
            diag["outside_band"] += 1
            continue
        edge = shrink_edge_cents(trade.get("model_prob"), trade.get("market_prob"), lam)
        if edge is None:
            diag["edge_unmeasurable"] += 1
            continue
        if edge < min_edge_cents:
            diag["below_min_edge"] += 1
            continue
        if trade.get("realized_pnl_dollars") is None:
            diag["unmeasured_pnl"] += 1
            continue
        selected.append(trade)
    return selected, dict(diag)


def chronological_split(trades, oos_fraction=OOS_FRACTION):
    """Sort by order_ts; first (1 - oos_fraction) is IS, remainder OOS.

    shortcut: string-sorted order_ts is exact only for one uniform ISO-8601
    format (what load_trades emits); upgrade to parsed datetimes if the tape
    ever carries mixed formats.
    """
    ordered = sorted(trades, key=lambda t: t.get("order_ts") or "")
    cut = int(len(ordered) * (1.0 - oos_fraction))
    return ordered[:cut], ordered[cut:]


def metrics_for(rows, bankroll=None):
    """Compute acceptance metrics from recorded values only.

    band_win_rate uses settled rows only (market_won 0/1); early-exit rows
    have no market outcome and are counted as win_rate_unmeasurable while
    still contributing their recorded P&L. Percent metrics use the single
    recorded day-0 paper bankroll as their basis and stay None when it is
    absent; the bankroll is one recorded number, not a time series, so a
    percent here is tape-level, not point-in-time equity.
    """
    pnls = [float(r["realized_pnl_dollars"]) for r in rows]
    cumulative = []
    total = 0.0
    for pnl in pnls:
        total += pnl
        cumulative.append(total)
    win_rows = []
    win_unmeasurable = 0
    for row in rows:
        won = row.get("market_won")
        if won in (0, 1) and isinstance(row.get("entry_price_cents"), (int, float)):
            win_rows.append({
                "entry_price": float(row["entry_price_cents"]) / 100.0,
                "won": bool(won),
            })
        else:
            win_unmeasurable += 1
    rate, band_n = band_win_rate(win_rows)
    dd = 0.0
    peak = cumulative[0] if cumulative else 0.0
    for value in cumulative:
        peak = max(peak, value)
        dd = max(dd, peak - value)
    metrics = {
        "trades": len(rows),
        "total_pnl_dollars": round(total, 6),
        "pnl_pct": None,
        "pnl_pct_missing_reason": BANKROLL_MISSING,
        "profit_factor": profit_factor(pnls),
        "band_win_rate": rate,
        "band_win_rate_n": band_n,
        "win_rate_unmeasurable": win_unmeasurable,
        "max_drawdown_pct": None,
        "max_drawdown_pct_missing_reason": BANKROLL_MISSING,
        "max_drawdown_dollars": round(dd, 6),
    }
    if not cumulative:
        # No trades means the drawdown is undefined, not 0.0; a zero would
        # pass the <2.5% criterion on an empty population.
        metrics["max_drawdown_pct"] = None
        metrics["max_drawdown_pct_missing_reason"] = "no_trades"
    if bankroll is not None and bankroll > 0:
        # Basis is the single recorded day-0 paper bankroll, not a time
        # series; every percent below therefore carries that stated basis.
        metrics["bankroll_dollars"] = bankroll
        metrics["pnl_pct"] = round(total / bankroll * 100.0, 6)
        metrics["pnl_pct_missing_reason"] = None
        if cumulative:
            metrics["max_drawdown_pct"] = round(dd / bankroll * 100.0, 6)
            metrics["max_drawdown_pct_missing_reason"] = None
    accepted, failures = meets_v11_acceptance(metrics)
    metrics["accepted"] = accepted
    metrics["acceptance_failures"] = failures
    return metrics


def walk_grid(oos_rows, bankroll=None):
    """Walk the directive grid over OOS rows; disclose parameter invariance."""
    results = []
    for min_edge in V11_MIN_EDGE_CENTS_GRID:
        for lam in V11_SHRINKAGE_GRID:
            for band in V11_ENTRY_BAND_GRID:
                selected, diag = select_rows(oos_rows, min_edge, lam, band)
                results.append({
                    "model_min_edge_cents": min_edge,
                    "prob_shrinkage_lambda": lam,
                    "entry_band": list(band),
                    "diagnostics": diag,
                    "metrics": metrics_for(selected, bankroll),
                })
    signatures = {
        json.dumps({"diagnostics": r["diagnostics"], "metrics": r["metrics"]},
                    sort_keys=True, default=str)
        for r in results
    }
    if len(signatures) == 1 and results:
        for row in results:
            row["parameter_invariance"] = (
                "all grid rows identical: grid parameters could not act on "
                "this OOS population; see diagnostics for excluded rows"
            )
    return results


def run(trades, out_dir, bankroll=None):
    """Full sweep from reconstructed trades; writes JSON + Markdown."""
    kalshi = [t for t in trades if t.get("venue") == "kalshi"]
    is_rows, oos_rows = chronological_split(kalshi)
    report = {
        "split": {
            "rule": "chronological on order_ts, first 70% IS / last 30% OOS",
            "kalshi_rows": len(kalshi),
            "is_rows": len(is_rows),
            "oos_rows": len(oos_rows),
        },
        "bankroll": {
            "dollars": bankroll,
            "basis": "recorded day0_balance kalshi paper bankroll; one number,"
            " not a time series, so every percent is tape-level",
        },
        "v10": {
            "parameters": V10_PARAMETERS,
            "note": "v10 is the recorded unfiltered tape (all measurable rows)",
            "oos_metrics": metrics_for([
                t for t in oos_rows if t.get("realized_pnl_dollars") is not None
            ], bankroll),
        },
        "v11_grid": walk_grid(oos_rows, bankroll),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "v11_sweep_real.json"
    md_path = out_dir / "v11_sweep_real.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8")
    lines = [
        "# v11 walk-forward sweep (honest reconstruction)",
        "",
        f"Split: {report['split']}",
        "",
        f"v10 OOS (unfiltered tape): {json.dumps(report['v10']['oos_metrics'], default=str)}",
        "",
        "| min_edge_c | lambda | band | trades | pnl$ | PF | band_win | dd% | accepted | failures |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report["v11_grid"]:
        m = row["metrics"]
        lines.append(
            f"| {row['model_min_edge_cents']} | {row['prob_shrinkage_lambda']} "
            f"| {row['entry_band']} | {m['trades']} | {m['total_pnl_dollars']} "
            f"| {m['profit_factor']} | {m['band_win_rate']} (n={m['band_win_rate_n']}) "
            f"| {m['max_drawdown_pct']} | {m['accepted']} "
            f"| {','.join(m['acceptance_failures'])} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report, json_path, md_path


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/opencode")
    trades, stats = load_trades()
    bankroll, provenance = load_day0_balance()
    report, json_path, md_path = run(trades, out_dir, bankroll)
    print(f"load_trades stats: {stats}")
    print(f"day0 balance: {bankroll} {provenance}")
    print(f"split: {report['split']}")
    print(f"v10 OOS metrics: {json.dumps(report['v10']['oos_metrics'], default=str)}")
    for row in report["v11_grid"]:
        m = row["metrics"]
        print(
            f"edge>={row['model_min_edge_cents']} lam={row['prob_shrinkage_lambda']} "
            f"band={row['entry_band']} trades={m['trades']} "
            f"pnl={m['total_pnl_dollars']} accepted={m['accepted']} "
            f"failures={m['acceptance_failures']} diag={row['diagnostics']}"
        )
    print(f"wrote {json_path} and {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
