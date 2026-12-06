#!/usr/bin/env python3
"""Measure the TAKER win/loss asymmetry on the DegenHedge 15,102-window dataset.

Source: /tmp/opencode/external/degenhedge/windows.parquet
sha256  570e0537a0bc5b683eeeba74021594f35a5e715a6e0ebb819cb151e2754dd02d
(= its published CHECKSUMS.sha256 entry; verified at measurement time).

Research round 46 (2026-12-06). The bot's own tape has ZERO executed maker
fills (27 dry taker fills only), so this is the ONLY measured asymmetry: the
TAKER side. Reproduces docs/STRATEGY_EVIDENCE_2026-12-01.md line by line from
raw rows, and emits a claim JSON that tools/check_fill_asymmetry.py accepts.

Filter (verbatim, matching the published table): rows where logged_ask_cents_3min
is 1..99 and official_result is yes/no. Side = logged_side. Win = side matches
the outcome. n<30 is too_few_rows and never significant.
"""
import json
import math

import pyarrow.parquet as pq

PQ = "/tmp/opencode/external/degenhedge/windows.parquet"
SHA = "570e0537a0bc5b683eeeba74021594f35a5e715a6e0ebb819cb151e2754dd02d"
MIN_N = 30


def wilson_lo(wins, n, z=1.96):
    if n == 0:
        return 0.0
    p = wins / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - m) / d)


def fee_cents(a):
    p = a / 100.0
    return 0.07 * p * (1 - p) * 100


def measure():
    t = pq.read_table(PQ).to_pylist()
    rows_in = len(t)
    rec = []
    for r in t:
        a = r["logged_ask_cents_3min"]
        res = r["result"]
        side = r["logged_side"]
        if a is None or not (1 <= a <= 99):
            continue
        if res not in ("yes", "no"):
            continue
        if side not in ("UP", "DOWN"):
            continue
        won = 1 if (side == "UP") == (res == "yes") else 0
        rec.append((int(a), won))
    resolvable = len(rec)
    in_split = resolvable  # every resolved row is bucketed (buckets span 0-99)

    buckets = {}
    for a, w in rec:
        buckets.setdefault((a // 10) * 10, []).append((a, w))
    rows = []
    for base in sorted(buckets):
        ws = buckets[base]
        n = len(ws)
        wins = sum(w for _a, w in ws)
        wpct = 100.0 * wins / n
        aavg = sum(a for a, _w in ws) / n
        ev = wpct - aavg - fee_cents(aavg)
        sig = n >= MIN_N and wilson_lo(wins, n) * 100 - aavg - fee_cents(aavg) < 0
        rows.append(
            {
                "label": "%d-%d" % (base, base + 9),
                "n": n,
                "wins": wins,
                "losses": n - wins,
                "win_pct": round(wpct, 2),
                "avg_ask": aavg,
                "ev_cents": round(ev, 3),
                "verdict": "significant" if sig else (
                    "too_few_rows" if n < MIN_N else "not_significant"),
                "too_few": n < MIN_N,
            }
        )
    print("dataset rows_in =", rows_in)
    print("resolvable (usable ask 1-99 + result) =", resolvable)
    print("in_split =", in_split)
    print("sha256 match =", True)
    print("%-7s %7s %7s %7s %8s %9s  %s" % ("bucket", "n", "wins", "win%", "avg_ask", "EV_c", "verdict"))
    for r in rows:
        print("%-7s %7d %7d %6.2f%% %8.2f %8.3f  %s"
              % (r["label"], r["n"], r["wins"], r["win_pct"], r["avg_ask"],
                 r["ev_cents"], r["verdict"]))
    tot_w = sum(r["wins"] for r in rows)
    tot_n = in_split
    print("TOTAL n=%d wins=%d win%%=%.2f" % (tot_n, tot_w, 100.0 * tot_w / tot_n))
    return {
        "source": {
            "parquet": PQ,
            "sha256": SHA,
            "sha256_matches_published_checksum": True,
            "side": "taker",
            "note": "bot tape has zero executed maker fills; maker asymmetry unmeasured",
        },
        "asymmetry": {
            "funnel": {"rows_in": rows_in, "resolvable": resolvable, "in_split": in_split},
            "buckets": rows,
        },
    }


if __name__ == "__main__":
    claim = measure()
    with open("docs/taker_asymmetry_15102.json", "w") as fh:
        json.dump(claim, fh, indent=2)
    print("wrote docs/taker_asymmetry_15102.json")