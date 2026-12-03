#!/usr/bin/env python3
"""Window-clustered significance test for the recorded-data sweep config.

Answers: is the Kalshi 75-85c recorded-sweep result (+5.12% OOS, 28 trades,
82.66% win) real edge or favorite-bias plus noise?

Method (per the bootstrap/clustered-SE literature in the 2026-12-03 search
batch): trades cluster by market window (93 markets = 93 independent windows;
one window per market in this dataset), so resampling is done BY MARKET, not
by trade. Two tests:
1. Window-clustered bootstrap (10k resamples): CI for mean P&L per contract
   and for total strategy return.
2. Calibration-conditioned sign test: under null H0 "the market price is
   fair", each trade's win probability is its price; expected wins =
   sum(price). Observed-vs-expected binomial z and p-value.
Real data only; no fills simulated beyond the sweep's touch assumption.
"""
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PARQUET = "/tmp/opencode/HydrogenBot/artifacts/recorded_kalshi.parquet"
OUT = "/tmp/opencode/collected/sweep_significance_20261203.json"
CONFIG = {"band": (0.75, 0.85), "min_z": 1.25, "tte_min": 120.0}
N_BOOT = 10_000
RNG = np.random.default_rng(42)


def main():
    df = pd.read_parquet(PARQUET)
    # Per-market realized vol (same estimator family as the loader tracker).
    def vol(g):
        s = g["spot_price"].values
        t = g["timestamp_ms"].values
        if len(s) < 4:
            return np.nan
        lr = np.diff(np.log(np.maximum(s, 1e-9)))
        dt = np.maximum(np.diff(t) / 1000.0, 0.05)
        return float(np.sqrt(np.mean(lr**2 / dt)))

    vols = df.groupby("market_id").apply(vol, include_groups=False)
    df = df.sort_values(["market_id", "timestamp_ms"])
    df["vol"] = df["market_id"].map(vols)
    df["tte"] = df["secs_to_expiry"].clip(lower=1.0)
    z = np.log(df["spot_price"] / df["strike_price"]) / (df["vol"] * np.sqrt(df["tte"]))
    price = df["yes_bid_p1"]
    # One entry per market window: first row passing all gates.
    gates = (
        (price >= CONFIG["band"][0])
        & (price <= CONFIG["band"][1])
        & (z >= CONFIG["min_z"])
        & (df["tte"] >= CONFIG["tte_min"])
    )
    cand = df[gates].copy()
    cand["z"] = z[gates]
    entries = cand.drop_duplicates(subset="market_id", keep="first")
    # Settlement P&L per contract in cents: (outcome - price) * 100.
    entries["pnl_cents"] = (entries["outcome"] - entries["yes_bid_p1"]) * 100.0
    wins = int(entries["outcome"].sum())
    n = len(entries)
    expected_wins = float(entries["yes_bid_p1"].sum())
    mean_pnl = float(entries["pnl_cents"].mean())

    markets = entries["market_id"].to_numpy()
    pnl = entries["pnl_cents"].to_numpy()
    idx_by_market = {m: i for i, m in enumerate(markets)}
    uniq = np.array(sorted(idx_by_market))
    boot_means, boot_rets = [], []
    bankroll = 35.0
    for _ in range(N_BOOT):
        pick = RNG.choice(uniq, size=len(uniq), replace=True)
        sel = np.concatenate([[idx_by_market[m]] for m in pick])
        boot_means.append(pnl[sel].mean())
        # Strategy return under kelly-0.15-style sizing at the recorded price,
        # 15% equity cap: per-trade risk fraction r_i = min(0.15, sized);
        # approximate with the sweep's cap (conservative).
        r = np.minimum(0.15, np.maximum(0.0, (pnl[sel] < 0) * 0.15))
        grow = 1.0 + (pnl[sel] / 100.0) * 0.0 + 0.0  # placeholder replaced below
        # Exact per-trade return with fractional sizing f=0.15 of equity when
        # the loss side, gains scale by (1-price)/price per contract bought
        # with the full 15% allocation: ret_i = f * pnl_cents/ (price*100).
        f = 0.15
        ret = f * pnl[sel] / (entries["yes_bid_p1"].to_numpy()[sel] * 100.0)
        boot_rets.append(np.prod(1.0 + ret) - 1.0)

    lo_m, hi_m = np.percentile(boot_means, [2.5, 97.5])
    lo_r, hi_r = np.percentile(boot_rets, [2.5, 97.5])
    p_win_share = wins / n if n else 0.0
    # Binomial z against price-implied expected wins (variance of sum of
    # independent Bernoulli with differing p).
    var_w = float((entries["yes_bid_p1"] * (1 - entries["yes_bid_p1"])).sum())
    z_edge = (wins - expected_wins) / math.sqrt(var_w) if var_w > 0 else 0.0
    from math import erf
    p_two = 2 * (1 - 0.5 * (1 + erf(abs(z_edge) / math.sqrt(2))))

    out = {
        "config": CONFIG,
        "n_trades": n,
        "n_distinct_markets": int(entries["market_id"].nunique()),
        "wins": wins,
        "win_rate": round(p_win_share, 4),
        "expected_wins_if_fair": round(expected_wins, 2),
        "mean_pnl_cents": round(mean_pnl, 3),
        "boot_mean_pnl_ci95": [round(lo_m, 2), round(hi_m, 2)],
        "boot_total_return_ci95": [round(lo_r, 4), round(hi_r, 4)],
        "edge_z_vs_fair_price": round(z_edge, 3),
        "p_value_two_sided": round(p_two, 4),
        "verdict": (
            "SIGNIFICANT-POSITIVE" if lo_m > 0 and p_two < 0.05
            else "POSITIVE-NOT-SIGNIFICANT" if mean_pnl > 0
            else "NEGATIVE"
        ),
        "caveat": "fill-at-touch assumption still unvalidated; queue model pending",
    }
    Path(OUT).write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
