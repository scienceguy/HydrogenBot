"""Queue-aware maker fill simulation for recorded Kalshi 15m BTC markets.

Simulates a maker buy resting at the first recorded in-band yes_bid per market.
Queue-ahead is initialized from the recorded yes_bid_s1 when > 0, else the
sweep constant. Documented bias: print sizes may sweep several levels, so
charging full print size to our level OVERSTATES consumption; ignoring
cancellations understates it. Sweep-size overstatement dominates.

Prints at price <= our bid AFTER placement consume min(size, queue). Fill when
queue-ahead reaches 0. No repricing, no cancels; unfilled orders are cancelled
at window end (never filled = one fill observation per market/constant).
"""
import json
import glob

import numpy as np
import pandas as pd

RESULT_COLUMNS = [
    "market_id", "entry_price", "filled", "fill_ts", "outcome",
    "tte_at_entry", "queue_constant", "entry_ts", "queue_ahead_initial",
]


def load_trades(paths):
    """Load record_type=trade rows into {ticker: DataFrame(ts, price, size)}.

    Rows with null price or size are dropped: missing data means no fill.
    """
    by_ticker = {}
    for path in sorted(glob.glob(paths) if isinstance(paths, str) else paths):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("record_type") != "trade":
                    continue
                if r.get("price") is None or r.get("size") is None:
                    continue
                by_ticker.setdefault(r["ticker"], []).append(
                    (r["ts"], r["price"], r["size"]))
    return {
        t: pd.DataFrame(rows, columns=["ts", "price", "size"]).sort_values("ts")
        for t, rows in by_ticker.items()
    }


def simulate_fills(bbo_df, trades_by_ticker, band=(0.75, 0.85),
                   queue_constants=(10, 25, 50)):
    """One row per (market, queue_constant, hypothetical entry).

    bbo_df needs: market_id, timestamp_ms, yes_bid_p1, yes_bid_s1,
    secs_to_expiry, outcome. trades_by_ticker: {ticker: DataFrame(ts_sec,
    price, size)} sorted by ts.
    """
    rows = []
    for mid, g in bbo_df.groupby("market_id", sort=True):
        g = g.sort_values("timestamp_ms")
        inband = g[(g.yes_bid_p1 >= band[0]) & (g.yes_bid_p1 <= band[1])]
        if inband.empty:
            continue
        e = inband.iloc[0]
        entry_ts = float(e.timestamp_ms) / 1000.0
        prints = trades_by_ticker.get(mid)
        qualifying = None
        if prints is not None and len(prints):
            qualifying = prints[(prints.ts > entry_ts)
                                & (prints.price <= e.yes_bid_p1)]
        for qc in queue_constants:
            if pd.notna(e.yes_bid_s1) and e.yes_bid_s1 > 0:
                queue0 = float(e.yes_bid_s1)
            else:
                queue0 = float(qc)
            queue = queue0
            filled = False
            fill_ts = None
            if qualifying is not None:
                for ts, _price, size in qualifying.itertuples(index=False):
                    queue -= min(size, queue)
                    if queue <= 0:
                        filled = True
                        fill_ts = float(ts)
                        break
            rows.append({
                "market_id": mid,
                "entry_price": float(e.yes_bid_p1),
                "filled": filled,
                "fill_ts": fill_ts,
                "outcome": int(e.outcome),
                "tte_at_entry": float(e.secs_to_expiry),
                "queue_constant": int(qc),
                "entry_ts": entry_ts,
                "queue_ahead_initial": queue0,
            })
    return pd.DataFrame(rows, columns=RESULT_COLUMNS)


def touch_fill_baseline(bbo_df, trades_by_ticker, band=(0.75, 0.85)):
    """Touch-fill assumption: fill on the first print at price <= bid.

    This is the fantasy benchmark the queue-aware model is compared against.
    """
    rows = []
    for mid, g in bbo_df.groupby("market_id", sort=True):
        g = g.sort_values("timestamp_ms")
        inband = g[(g.yes_bid_p1 >= band[0]) & (g.yes_bid_p1 <= band[1])]
        if inband.empty:
            continue
        e = inband.iloc[0]
        entry_ts = float(e.timestamp_ms) / 1000.0
        prints = trades_by_ticker.get(mid)
        filled = False
        fill_ts = None
        if prints is not None and len(prints):
            q = prints[(prints.ts > entry_ts) & (prints.price <= e.yes_bid_p1)]
            if len(q):
                filled = True
                fill_ts = float(q.iloc[0].ts)
        rows.append({
            "market_id": mid,
            "entry_price": float(e.yes_bid_p1),
            "filled": filled,
            "fill_ts": fill_ts,
            "outcome": int(e.outcome),
            "tte_at_entry": float(e.secs_to_expiry),
            "queue_constant": -1,
            "entry_ts": entry_ts,
            "queue_ahead_initial": 0.0,
        })
    return pd.DataFrame(rows, columns=RESULT_COLUMNS)


def scan_real_depth_books(paths, band=(0.75, 0.85)):
    """Stream recorded real-depth book logs into coverage + in-band rows.

    Accepts a directory, .jsonl, or .jsonl.zst files (.zst is streamed via
    the zstd CLI; never decompressed to disk). Recorder row shape:
    {"ts","ticker","yes_bid","yes_bid_size","yes_ask","yes_ask_size",
     "bid_l1","bid_s1","ask_l1","ask_s1"} with ts in ms and prices in cents.

    Returns (inband_df, coverage_df). inband_df has one row per book
    observation with yes_bid inside band: market_id, timestamp_ms,
    yes_bid_p1 (cents), yes_bid_s1 (contracts or NaN). coverage_df has
    per-ticker first/last book ts (market_id, first_ts_ms, last_ts_ms,
    n_rows); first/last are NaN when the ticker is absent from the logs.
    """
    import os
    import subprocess

    if isinstance(paths, str) and os.path.isdir(paths):
        found = []
        for name in sorted(os.listdir(paths)):
            if name.endswith(".jsonl") or name.endswith(".jsonl.zst"):
                found.append(os.path.join(paths, name))
        paths = found
    elif isinstance(paths, str):
        paths = [paths]

    # cent prices inside band for the fast prefilter
    lo, hi = int(round(band[0] * 100)), int(round(band[1] * 100))

    coverage = {}
    inband = []
    for path in paths:
        if str(path).endswith(".zst"):
            proc = subprocess.Popen(["zstd", "-dc", str(path)],
                                    stdout=subprocess.PIPE)
            fh = proc.stdout
        else:
            fh = open(path, "rb")
        try:
            for raw in fh:
                i = raw.find(b'"ticker":"')
                if i < 0:
                    continue
                i += 10
                j = raw.find(b'"', i)
                ticker = raw[i:j].decode()
                k = raw.find(b'"ts":')
                if k < 0:
                    continue
                k += 5
                m = raw.find(b",", k)
                ts = int(raw[k:m])
                cov = coverage.get(ticker)
                if cov is None:
                    coverage[ticker] = [ts, ts, 1]
                else:
                    if ts < cov[0]:
                        cov[0] = ts
                    if ts > cov[1]:
                        cov[1] = ts
                    cov[2] += 1
                yb = raw.find(b'"yes_bid":')
                if yb >= 0:
                    yb += 10
                    yb_end = yb
                    while yb_end < len(raw) and 48 <= raw[yb_end] <= 57:
                        yb_end += 1
                    if yb_end == yb or not (lo <= int(raw[yb:yb_end]) <= hi):
                        continue
                r = json.loads(raw)
                bid = r.get("yes_bid")
                if bid is None:
                    continue
                bid = float(bid)
                if bid < lo or bid > hi:
                    continue
                size = r.get("yes_bid_size")
                inband.append((ticker, int(r["ts"]), bid,
                               float(size) if size is not None else np.nan))
        finally:
            if str(path).endswith(".zst"):
                proc.wait()
            fh.close()

    inband_df = pd.DataFrame(
        inband, columns=["market_id", "timestamp_ms", "yes_bid_p1",
                         "yes_bid_s1"])
    coverage_df = pd.DataFrame(
        [(t, c[0], c[1], c[2]) for t, c in sorted(coverage.items())],
        columns=["market_id", "first_ts_ms", "last_ts_ms", "n_rows"])
    return inband_df, coverage_df


def _markout(results, trades_by_ticker, seconds):
    """Mean (mark_price - entry_price) using the first print at or after
    fill_ts + seconds. Print-based diagnostic only, never the primary metric.
    """
    marks = []
    for r in results[results.filled].itertuples(index=False):
        prints = trades_by_ticker.get(r.market_id)
        if prints is None or len(prints) == 0:
            continue
        later = prints[prints.ts >= r.fill_ts + seconds]
        if not len(later):
            continue
        marks.append(float(later.iloc[0].price) - r.entry_price)
    return float(np.mean(marks)) if marks else None


def summarize(results, trades_by_ticker):
    """Validation gates per queue constant (queue_constant=-1 = touch fill).

    Gate 1 (arXiv 2407.16527): require P(fill|LOST) > P(fill|WON), else the
    model is REJECTED as unrealistic. Primary PnL is settlement PnL
    (outcome - entry_price, maker fee 0 on KXBTC15M); markout is diagnostic.
    Gate 5: below 30 distinct windows, counts only (no CI claims).
    """
    out = []
    for qc, g in results.groupby("queue_constant"):
        won = g[g.outcome == 1]
        lost = g[g.outcome == 0]
        p_won = float(won.filled.mean()) if len(won) else None
        p_lost = float(lost.filled.mean()) if len(lost) else None
        filled = g[g.filled]
        settle = (filled.outcome - filled.entry_price)
        asym_ok = (p_lost is not None and p_won is not None and p_lost > p_won)
        out.append({
            "queue_constant": int(qc),
            "n_windows": int(len(g)),
            "n_won_windows": int(len(won)),
            "n_lost_windows": int(len(lost)),
            "n_filled": int(len(filled)),
            "fill_rate": float(g.filled.mean()),
            "p_fill_won": p_won,
            "p_fill_lost": p_lost,
            "asymmetry_ok": bool(asym_ok),
            "settlement_pnl_per_contract": (float(settle.mean())
                                            if len(filled) else None),
            "settlement_pnl_total": float(settle.sum()) if len(filled) else 0.0,
            "n_filled_won": int((filled.outcome == 1).sum()),
            "n_filled_lost": int((filled.outcome == 0).sum()),
            "markout_30s_per_contract": _markout(g, trades_by_ticker, 30),
            "markout_60s_per_contract": _markout(g, trades_by_ticker, 60),
        })
    return out


def verdict(summary, min_windows=30):
    """Gate-style verdict per design doc section 4."""
    lines = []
    for s in summary:
        if s["n_windows"] < min_windows:
            note = "counts only (n<%d windows, no CI claim)" % min_windows
        else:
            note = "n>=%d windows" % min_windows
        if not s["asymmetry_ok"]:
            lines.append("qc=%s: REJECTED (fill|LOST <= fill|WON); %s"
                         % (s["queue_constant"], note))
        elif (s["settlement_pnl_per_contract"] or 0.0) > 0:
            lines.append("qc=%s: PASS asymmetry, positive settlement PnL; %s"
                         % (s["queue_constant"], note))
        else:
            lines.append("qc=%s: PASS asymmetry, NEGATIVE settlement PnL; %s"
                         % (s["queue_constant"], note))
    return lines


if __name__ == "__main__":
    BBO = "/tmp/opencode/HydrogenBot/artifacts/recorded_kalshi.parquet"
    TRADES = "/tmp/opencode/collected/settlement/2026-12-0*.jsonl"
    OUT_JSON = "/tmp/opencode/collected/fill_model_results_20261203.json"
    OUT_MD = "/tmp/opencode/collected/fill_model_results_20261203.md"

    bbo_df = pd.read_parquet(BBO)
    trades = load_trades(TRADES)
    results = simulate_fills(bbo_df, trades, queue_constants=(10, 25, 50))
    baseline = touch_fill_baseline(bbo_df, trades)

    # Gate 4 sensitivity: recorded yes_bid_s1 is a constant 50 on this
    # dataset, so the per-spec constants are degenerate. Force the constant
    # by zeroing s1 to make the sweep meaningful.
    sens = simulate_fills(bbo_df.assign(yes_bid_s1=0.0), trades,
                          queue_constants=(10, 25, 50))

    summary = summarize(results, trades)
    sens_summary = summarize(sens, trades)
    base_summary = summarize(baseline, trades)

    s1_constant = bool((bbo_df.yes_bid_s1 == 50.0).all())
    out = {
        "date": "2026-12-03",
        "band": [0.75, 0.85],
        "queue_constants": [10, 25, 50],
        "recorded_s1_constant_50": s1_constant,
        "bias_notes": [
            "queue_ahead from recorded yes_bid_s1 when >0, else sweep constant",
            "full print size charged to our level (sweep overstatement)",
            "no cancellation simulation (understates consumption); "
            "sweep-size overstatement dominates per design doc",
        ],
        "queue_aware": summary,
        "sensitivity_s1_forced_zero": sens_summary,
        "touch_fill_baseline": base_summary,
        "verdicts": verdict(summary) + verdict(sens_summary),
    }
    with open(OUT_JSON, "w") as f:
        json.dump(out, f, indent=2)
    print(json.dumps(out["queue_aware"], indent=2))
    print(json.dumps(out["sensitivity_s1_forced_zero"], indent=2))
    print(json.dumps(out["touch_fill_baseline"], indent=2))
    print("\n".join(out["verdicts"]))
