#!/usr/bin/env python3
"""Alpha single-process parameter sweep over spot-enriched dry-run sim.

Loads enriched parquet once, then mutates config per combo and calls
simulate() directly (fast, no subprocess per combo). Grid matches the task.
Reports best combo by net PnL per trade (avg pnl/trade).
"""
import json
import math
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
os.environ.setdefault("TMPDIR", "/tmp/opencode")

import config
import dryrun_growth_sim as sim
import signals as sig

DAYS = ["2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02", "2026-10-03"]
ENTRY_BANDS = [70, 75, 80, 85]
MODEL_PROBS = [0, 0.6, 0.75]
EV_EDGES = [0.01, 0.02, 0.05]
KELLYS = [0.25, 0.5, 1.0]
WINDOWS = [(2, 11), (2, 15)]


def load_tickers():
    df = sim.load_days(DAYS)
    return sim.build_tickers(df)


def reset_bid_hist():
    sig._default_bid_hist = sig.BidHistory()


def run_combo(params, tickers):
    # Set config knobs the sim path honors.
    config.ENTRY_BAND_MIN = params["entry_band_min"]
    config.ENTRY_BAND_MAX = 99
    config.ENTRY_WINDOW_START_MIN = float(params["entry_window_start"])
    config.ENTRY_WINDOW_END_MIN = float(params["entry_window_end"])
    config.MODEL_PROB_MIN = params["model_prob_min"]
    config.MIN_EV_EDGE_PCT = params["min_ev_edge_pct"]
    config.KELLY_FRACTION = params["kelly_fraction"]
    config.NO_ONLY = True
    config.ALLOW_NO_BUYS = True
    config.ALLOW_YES_BUYS = False
    config.AGGRESSIVE_FILL = True   # taker strategy (AGENTS.md: taker + calibrated-vol gate)
    config.MODEL_TYPE = "gbm"

    reset_bid_hist()
    s = sim.simulate(tickers, len(DAYS), 35.0)

    n = len(s.trades)
    wins = sum(1 for x in s.trades if x["won"])
    pnl = sum(x["pnl"] for x in s.trades)
    avg = pnl / n if n else 0.0
    gross_win = sum(x["pnl"] for x in s.trades if x["pnl"] > 0)
    gross_loss = -sum(x["pnl"] for x in s.trades if x["pnl"] < 0)
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    return {
        "trades": n,
        "win_rate": (wins / n * 100) if n else 0.0,
        "total_pnl": pnl,
        "avg_pnl_per_trade": avg,
        "max_drawdown": s.max_dd * 100,
        "profit_factor": pf,
        "halted": s.rm.state.halted,
    }


def main():
    tickers = load_tickers()
    grid = []
    for band in ENTRY_BANDS:
        for prob in MODEL_PROBS:
            for edge in EV_EDGES:
                for kf in KELLYS:
                    for lo, hi in WINDOWS:
                        grid.append({
                            "entry_band_min": band,
                            "model_prob_min": prob,
                            "min_ev_edge_pct": edge,
                            "kelly_fraction": kf,
                            "entry_window_start": lo,
                            "entry_window_end": hi,
                        })
    print(f"Parameter grid: {len(grid)} combos  days={DAYS}")
    results = []
    for i, params in enumerate(grid, 1):
        m = run_combo(params, tickers)
        entry = {"params": params, "metrics": m}
        results.append(entry)
        print(f"{i:3d}/{len(grid)} band={params['entry_band_min']} prob={params['model_prob_min']} "
              f"edge={params['min_ev_edge_pct']} kelly={params['kelly_fraction']} "
              f"win={params['entry_window_start']}-{params['entry_window_end']} | "
              f"trades={m['trades']} pnl=${m['total_pnl']:.2f} avg=${m['avg_pnl_per_trade']:+.4f} "
              f"wr={m['win_rate']:.1f}% dd={m['max_drawdown']:.2f}% pf={m['profit_factor']:.2f} halted={m['halted']}",
              flush=True)

    results.sort(key=lambda e: e["metrics"]["avg_pnl_per_trade"], reverse=True)
    out = REPO / "sweep_alpha_results.json"
    out.write_text(json.dumps(results, indent=2))
    b = results[0]
    print("\n=== BEST BY AVG PnL/TRADE ===")
    print(json.dumps(b, indent=2))
    pos = [e for e in results if e["metrics"]["avg_pnl_per_trade"] > 0]
    print(f"\nCombos with positive EV/trade: {len(pos)}/{len(results)}")
    if pos:
        print("Positive-EV combos:")
        for e in pos[:10]:
            print(" ", e["params"], "avg=$%.4f" % e["metrics"]["avg_pnl_per_trade"],
                  "pnl=%.2f" % e["metrics"]["total_pnl"], "wr=%.1f%%" % e["metrics"]["win_rate"],
                  "dd=%.2f%%" % e["metrics"]["max_drawdown"], "pf=%.2f" % e["metrics"]["profit_factor"])


if __name__ == "__main__":
    main()
