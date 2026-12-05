"""Reference-divergence (anti-spoof) guard calibration.

WHY THIS TOOL EXISTS (operator-directed 2026-12-05: "ensure that market
manipulation detection is working and correctly calibrated"):

The guard in coinbase_reference.py blocks a trade when the fast feed (the
Binance.US micro-price) disagrees with the Coinbase reference by more than
DIVERGENCE_MAX_BPS (default 15, read from REFERENCE_DIVERGENCE_MAX_BPS). Its
LOGIC is correct and fails closed: check_divergence blocks on a missing
reference, a stale reference, a missing fast price and a stale fast price, and
the two venues are read under SEPARATE cache keys so a spoofed fast feed cannot
read as zero divergence (landed 2026-12-05 for Beta audit item 3).

What has never been measured is the CALIBRATION: the code comment says "15bps is
the directive's threshold" - it is an authority-set number, not an empirical one.
And the repo holds a measured 13.15bps figure that is about a DIFFERENT pair: the
composite feed against the CF Benchmarks settlement index, on 45 settled windows
across nine crypto series, stderr 1.27, with 17-20bps of venue dispersion
(config.py MODEL_INDEX_BIAS_BPS comment; kalshi_client.get_cfbenchmarks_values).
Those two numbers must never be conflated - 13.15 is feed-vs-index, 15 is
binance-vs-coinbase - and until the right pair is measured, "correctly
calibrated" cannot be asserted.

THE PAIR THIS TOOL MEASURES, stated once and unambiguously (Gamma's independent
review found the surrounding wording easy to misread, and the clarification is
accepted): binance_feed spot_with_age(symbol, venue="binance") against
spot_with_age(symbol, venue="coinbase") - the exact two cache keys
coinbase_reference.read_pair() reads, which is therefore the pair the guard
compares. The 13.15bps figure named above is NOT this pair and is not an input.

This tool measures that pair. It reads both feeds through the repo's own
binance_feed cache (venue="binance" and venue="coinbase", the same two keys
read_pair uses), samples once per second for DURATION seconds, and reports the
divergence distribution in bps: n, min, p50, p95, p99, max, the share over the
current threshold, and the share that would be blocked at a ladder of candidate
thresholds. A threshold at which the guard blocks a large share of NORMAL reads
is not a manipulation detector, it is an outage.

The output is the empirical input for setting REFERENCE_DIVERGENCE_MAX_BPS, and
the funnel (samples taken, samples with both prices present, samples used) is
published with it, because a distribution computed over rows where one feed was
absent would silently understate the tail.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path

DEFAULT_SYMBOL = "BTC"
DEFAULT_SECONDS = 60.0
THRESHOLD_LADDER_BPS = (2.0, 5.0, 8.0, 10.0, 12.0, 15.0, 20.0, 30.0, 50.0)


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return float("nan")
    i = min(len(sorted_vals) - 1, max(0, int(math.ceil(q * len(sorted_vals))) - 1))
    return sorted_vals[i]


def collect(symbol: str, seconds: float, interval_ms: float = 1000.0) -> dict:
    """Sample both venue feeds every interval_ms and measure the divergence.

    interval_ms is the sampling period. 1-second sampling CANNOT resolve a 300ms
    persistence condition - which is why S-3 was blocked - so the sub-second
    probe is the unblocking action, and the flag has to actually drive the loop.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import binance_feed

    try:
        binance_feed.start_ws_streams([symbol])
    except Exception as exc:                      # a feed that cannot start is
        return {"error": "binance_feed.start_ws_streams failed: %r" % (exc,)}  # loud
    import coinbase_feed
    try:
        coinbase_feed.start_ws_streams([symbol])
    except Exception as exc:
        return {"error": "coinbase_feed.start_ws_streams failed: %r" % (exc,)}

    samples: list[dict] = []
    attempted = 0
    deadline = time.time() + seconds
    while time.time() < deadline:
        attempted += 1
        try:
            fast, fast_age = binance_feed.spot_with_age(symbol, venue="binance")
            ref, ref_age = binance_feed.spot_with_age(symbol, venue="coinbase")
        except Exception as exc:
            samples.append({"error": repr(exc)})
            time.sleep(interval_ms / 1000.0)
            continue
        row: dict = {"ts": time.time(), "fast": fast, "fast_age": fast_age,
                     "ref": ref, "ref_age": ref_age}
        if fast and ref and fast > 0 and ref > 0:
            row["bps"] = abs(fast - ref) / ref * 10_000.0
        samples.append(row)
        time.sleep(interval_ms / 1000.0)

    usable = [s["bps"] for s in samples if "bps" in s]
    missing = len(samples) - len(usable)
    ladder = {("%gbps" % t): round(100.0 * sum(1 for b in usable if b > t) / len(usable), 2)
              for t in THRESHOLD_LADDER_BPS} if usable else {}
    sv = sorted(usable)
    return {
        "symbol": symbol,
        "seconds": seconds,
        "samples_attempted": attempted,
        "samples_with_both_prices": len(usable),
        "samples_missing_a_price": missing,
        "bps": {
            "n": len(usable),
            "min": round(sv[0], 3) if sv else None,
            "p50": round(_pct(sv, 0.50), 3) if sv else None,
            "p95": round(_pct(sv, 0.95), 3) if sv else None,
            "p99": round(_pct(sv, 0.99), 3) if sv else None,
            "max": round(sv[-1], 3) if sv else None,
            "mean": round(statistics.fmean(usable), 3) if usable else None,
        },
        "share_over_threshold_pct": ladder,
        "ages_seen_fast_s": sorted({round(s.get("fast_age") or -1, 3) for s in samples})[:5],
        "ages_seen_ref_s": sorted({round(s.get("ref_age") or -1, 3) for s in samples})[:5],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", default=DEFAULT_SYMBOL)
    ap.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    ap.add_argument("--interval-ms", type=float, default=1000.0,
                    help="sampling interval in milliseconds (default 1000 = 1s; "
                         "use <=100 for the sub-second sampling S-3 needs)")
    args = ap.parse_args(argv)
    print(json.dumps(collect(args.symbol, args.seconds,
                             interval_ms=args.interval_ms), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())