"""ratelimit_tokens.py -- token-bucket report for Kalshi's X-RateLimit-* headers.

Reads the JSONL written by kalshi_client._TokenLedger (enable with
KALSHI_TOKEN_LEDGER_PATH=<file>) and answers, per process:

  * PEAK tokens/s consumed, measured as the busiest sliding 1s window
    (the tier's sustained refill is the bar, not an average);
  * whether the process ever spent burst (drew the bucket below full) and
    what it spent it on (top paths by token cost);
  * whether the bucket would ever have gone negative under the MEASURED
    BASIC-tier refill/capacity (read 200 tokens/s with a 600-token bucket,
    write 100 tokens/s with a 100-token bucket -- S-35, 2026-12-07).

Counts only: the ledger never contains an Authorization or KALSHI-ACCESS-*
header value, and this tool never reads one.

    .venv/bin/python scripts/ratelimit_tokens.py LEDGER.jsonl [--window 1.0]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict

# MEASURED BASIC-tier values, GET /account/limits (S-35, 2026-12-07).
# Env-overridable in kalshi_client.py; these are the report's defaults.
READ_REFILL = 200.0
READ_BURST = 600.0
WRITE_REFILL = 100.0
WRITE_BURST = 100.0


def _load(path: str) -> list:
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows.sort(key=lambda r: r.get("ts", 0.0))
    return rows


def _peak_tokens_per_s(rows: list, window: float) -> float:
    """Busiest sliding `window` seconds, summed over cost. O(n) two-pointer."""
    best = 0.0
    lo = 0
    total = 0.0
    for hi, row in enumerate(rows):
        total += float(row.get("cost") or 0.0)
        while lo < hi and (float(rows[hi].get("ts", 0.0))
                           - float(rows[lo].get("ts", 0.0))) > window:
            total -= float(rows[lo].get("cost") or 0.0)
            lo += 1
        best = max(best, total)
    return best


def _bucket_levels(rows: list, refill: float, burst: float):
    """Replay the token bucket. Returns (min_level, first_negative_ts, n_neg)."""
    level = burst
    last_ts = float(rows[0].get("ts", 0.0)) if rows else 0.0
    min_level = burst
    first_neg = None
    n_neg = 0
    for row in rows:
        ts = float(row.get("ts", 0.0))
        level = min(burst, level + max(0.0, ts - last_ts) * refill)
        level -= float(row.get("cost") or 0.0)
        last_ts = ts
        if level < min_level:
            min_level = level
        if level < 0:
            n_neg += 1
            if first_neg is None:
                first_neg = ts
    return min_level, first_neg, n_neg


def _percentile_nearest_rank(values: list, q: float):
    """Nearest-rank percentile; None when there is nothing to rank."""
    if not values:
        return None
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = max(0, math.ceil(q * len(vals)) - 1)
    return vals[k]


def _latency_by_path(rows: list) -> dict:
    """Response latency per endpoint label.

    Counts the served-response rows (a cache hit made no HTTP and has
    latency 0.0 by construction, so it is not evidence of a fast venue),
    and reports 429s plus our own p95/p99 thresholds as counts. Percentiles
    use nearest-rank, not interpolation, so a small sample is described
    honestly as an observation, not a distribution.
    """
    out = defaultdict(lambda: {"n": 0, "n429": 0, "slow": 0, "very_slow": 0,
                               "lat": []})
    for r in rows:
        if r.get("cache_hit"):
            continue
        key = "%s %s" % (r.get("method", "?"), r.get("path", "?"))
        st = out[key]
        st["n"] += 1
        status = r.get("status")
        if status == 429:
            st["n429"] += 1
        lat = r.get("latency_ms")
        if isinstance(lat, (int, float)):
            st["lat"].append(float(lat))
            if float(lat) > 500.0:
                st["slow"] += 1
            if float(lat) > 1000.0:
                st["very_slow"] += 1
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger")
    ap.add_argument("--window", type=float, default=1.0)
    args = ap.parse_args()

    rows = _load(args.ledger)
    if not rows:
        print("NO ROWS: %s is empty" % args.ledger)
        return 1

    by_pid = defaultdict(list)
    for r in rows:
        by_pid[int(r.get("pid", 0))].append(r)

    for pid in sorted(by_pid):
        prows = by_pid[pid]
        span = float(prows[-1]["ts"]) - float(prows[0]["ts"])
        path_cost = defaultdict(float)
        path_n = defaultdict(int)
        header_costs = 0
        default_costs = 0
        print("=" * 68)
        print("pid=%d  rows=%d  span=%.1fs (%.2f h)" % (pid, len(prows), span, span / 3600.0))
        for r in prows:
            if r.get("cache_hit"):
                continue
            c = float(r.get("cost") or 0.0)
            key = "%s %s" % (r.get("method", "?"), r.get("path", "?"))
            path_cost[key] += c
            path_n[key] += 1
            if r.get("cost_src") == "header":
                header_costs += 1
            else:
                default_costs += 1
        print("  cost from X-RateLimit-Cost header: %d rows; documented default: %d rows"
              % (header_costs, default_costs))
        lat = _latency_by_path(prows)
        if lat:
            print("  [latency by endpoint]  n | 429 | >500ms | >1s | p95ms | p99ms")
            for key, st in sorted(lat.items(), key=lambda kv: (-kv[1]["n"], kv[0])):
                p95 = _percentile_nearest_rank(st["lat"], 0.95)
                p99 = _percentile_nearest_rank(st["lat"], 0.99)
                print("    %-42s %4d | %3d | %5d | %4d | %7s | %7s"
                      % (key, st["n"], st["n429"], st["slow"], st["very_slow"],
                         "-" if p95 is None else "%d" % p95,
                         "-" if p99 is None else "%d" % p99))
        cache_hits = sum(1 for r in prows if r.get("cache_hit"))
        if cache_hits:
            print("  client-cache hits (request avoided, cost 0): %d" % cache_hits)
        for bucket, refill, burst in (("read", READ_REFILL, READ_BURST),
                                      ("write", WRITE_REFILL, WRITE_BURST)):
            brows = [r for r in prows if r.get("bucket") == bucket]
            if not brows:
                print("  [%s] no rows" % bucket)
                continue
            peak = _peak_tokens_per_s(brows, args.window)
            tokens = sum(float(r.get("cost") or 0.0) for r in brows)
            print("  [%s] rows=%d tokens=%.0f  PEAK %.1f tokens/s vs %g tokens/s refill -> %s"
                  % (bucket, len(brows), tokens, peak, refill,
                     "OVER SUSTAINED" if peak > refill else "under sustained"))
            min_level, first_neg, n_neg = _bucket_levels(brows, refill, burst)
            spent = min_level < burst
            print("      bucket replay: min_level=%.0f of %g, negative_events=%d -> %s"
                  % (min_level, burst, n_neg,
                     "WOULD HAVE 429'd" if n_neg else "never exhausted"))
            if spent:
                print("      burst WAS spent (bucket drew below full). Top paths by tokens:")
                bcost = defaultdict(float)
                bcount = defaultdict(int)
                for r in brows:
                    key = "%s %s" % (r.get("method", "?"), r.get("path", "?"))
                    bcost[key] += float(r.get("cost") or 0.0)
                    bcount[key] += 1
                for k, v in sorted(bcost.items(), key=lambda kv: -kv[1])[:5]:
                    print("        %8.0f tok  %3d reqs  %s" % (v, bcount[k], k))
            else:
                print("      burst NEVER spent: bucket stayed full (idle-mostly traffic).")
        overall_peak = _peak_tokens_per_s(prows, args.window)
        print("  OVERALL peak %.1f tokens/s in any %.1fs window" % (overall_peak, args.window))
        rem = [int(r["remaining"]) for r in prows
               if isinstance(r.get("remaining"), int)]
        if rem:
            print("  header X-RateLimit-Remaining: min=%d max=%d (n=%d)"
                  % (min(rem), max(rem), len(rem)))
    return 0


if __name__ == "__main__":
    sys.exit(main())