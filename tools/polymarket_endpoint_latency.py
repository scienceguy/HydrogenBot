"""polymarket_endpoint_latency.py -- report per-endpoint latency for the Polymarket US ledger.

Reads the JSONL written by _PolymarketUSLatencyWrapper and answers, per endpoint
label (method path):

  * n attempts
  * errors
  * 429s
  * count >500ms
  * count >1s
  * nearest-rank p95 and p99 in ms

Rows with latency_ms missing or 0.0 (cache hit/untimed) are counted in n but
excluded from latency percentile calculations (reported as `untimed`); no
percentile is produced for a row that has no measured latency, and percentiles
use nearest-rank (no interpolation).

Usage:
    .venv/bin/python tools/polymarket_endpoint_latency.py LEDGER.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict


def _percentile_nearest_rank(values: list, q: float):
    """Nearest-rank percentile; None when there is nothing to rank."""
    if not values:
        return None
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = max(0, math.ceil(q * len(vals)) - 1)
    return vals[k]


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


def _latency_by_path(rows: list) -> dict:
    """Response latency per endpoint label.

    Counts the served-response rows (a cache hit made no HTTP and has
    latency 0.0 by construction, so it is not evidence of a fast venue),
    and reports 429s plus our own p95/p99 thresholds as counts. Percentiles
    use nearest-rank, not interpolation, so a small sample is described
    honestly as an observation, not a distribution.

    Rows with latency_ms == 0.0 are treated as cache hits / untimed and
    excluded from the percentile pool, but they are still counted in n.
    """
    out = defaultdict(lambda: {
        "n": 0, "errors": 0, "n429": 0,
        "untimed": 0,
        "slow_500": 0, "slow_1000": 0,
        "latencies": [],
    })
    for r in rows:
        key = "%s %s" % (r.get("method", "?"), r.get("path", "?"))
        st = out[key]
        st["n"] += 1

        # Outcome classification
        outcome = r.get("outcome", "success")
        if outcome == "error":
            st["errors"] += 1

        status_code = r.get("status_code")
        if status_code == 429:
            st["n429"] += 1

        lat = r.get("latency_ms")
        if isinstance(lat, (int, float)) and lat > 0.0:
            st["latencies"].append(float(lat))
            if float(lat) > 500.0:
                st["slow_500"] += 1
            if float(lat) > 1000.0:
                st["slow_1000"] += 1
        else:
            # Missing latency_ms or latency_ms == 0.0 (cache hit/untimed):
            # counted in n but excluded from percentile pool; never fabricate
            # a percentile for a row that has no measured latency.
            st["untimed"] += 1

    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ledger")
    args = ap.parse_args()

    rows = _load(args.ledger)
    if not rows:
        print("NO ROWS: %s is empty" % args.ledger)
        return 1

    lat = _latency_by_path(rows)

    print("  n | errors | 429s | >500ms | >1s | p95ms | p99ms")
    for key in sorted(lat.keys(), key=lambda k: (-lat[k]["n"], k)):
        st = lat[key]
        p95 = _percentile_nearest_rank(st["latencies"], 0.95)
        p99 = _percentile_nearest_rank(st["latencies"], 0.99)
        print("    %-42s %4d | %5d | %3d | %5d | %4d | %6s | %6s"
              % (key, st["n"], st["errors"], st["n429"], st["slow_500"],
                 st["slow_1000"],
                 "-" if p95 is None else "%d" % p95,
                 "-" if p99 is None else "%d" % p99))

    # Also print per-endpoint summary with errors/429s
    print()
    print("Summary per endpoint:")
    for key in sorted(lat.keys()):
        st = lat[key]
        print("  %s: n=%d errors=%d 429s=%d slow_500=%d slow_1000=%d untimed=%d" % (
            key, st["n"], st["errors"], st["n429"], st["slow_500"],
            st["slow_1000"], st["untimed"]))

    return 0


if __name__ == "__main__":
    sys.exit(main())