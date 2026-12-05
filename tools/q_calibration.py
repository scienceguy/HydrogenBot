#!/usr/bin/env python3
"""Named check: is the model's q calibrated against realized outcomes?

WHY (research round 5, 2026-12-05): calibration ITEM 2's distribution showed
410 of 446 recorded candidates were zeroed by min_ev_edge and only 36 admitted,
and those 36 carried a MEDIAN net EV of 0.2361 at a median price of 15c - an EV
that large on a cheap contract is a calibration smell, not a gift. The gate's
shape was separately tested and cleared (tools/ev_gate_roi_compare.py admits the
identical 36 under a 15% ROI floor). What is left is whether q itself is right.

METHOD (academicquant, ECE from scratch; and Platt/Brier practice): bin the
predicted probability with b = min(floor(p*m), m-1), weight each bin's
|mean outcome - mean prediction| by its share of predictions, and report Brier
and log-loss alongside, because ECE alone can be gamed by binning. Predictions
are the side actually taken: p = q for side=yes, p = 1-q for side=no.

HONESTY GUARD: this refuses to emit a calibration verdict below a minimum n
(30). A tape whose settlement retention is shorter than the gate log's window
will not have enough joined outcomes, and inventing one from a handful of rows
is exactly the false claim this repo's rules forbid.

Usage:
    python3 tools/q_calibration.py [--gates PATH] [--settlements DIR] [--bins 10]
"""
import argparse
import glob
import json
import math
import os
import subprocess
import sys

DEFAULT_GATES = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"
DEFAULT_SETTLEMENTS = "/tmp/opencode/collected/settlement"
MIN_N = 30


def load_gates(path):
    """(ticker, q, side) for every gate row that names a probability."""
    out = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t, q, side = r.get("ticker"), r.get("q"), r.get("side")
            if t and isinstance(q, (int, float)) and side in ("yes", "no"):
                # the first decision recorded for a ticker is the one it acted on
                out.setdefault(t, (float(q), side))
    return out


def _rows(path):
    if path.endswith(".zst"):
        proc = subprocess.run(["zstd", "-q", "-d", "-c", path],
                              capture_output=True)
        text = proc.stdout.decode("utf-8", "replace")
    else:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    for line in text.splitlines():
        try:
            yield json.loads(line)
        except ValueError:
            continue


def load_outcomes(directory):
    """ticker -> 'yes'|'no' for every settlement row that carries a result."""
    out = {}
    for path in sorted(glob.glob(os.path.join(directory, "*.jsonl"))) + \
            sorted(glob.glob(os.path.join(directory, "*.zst"))):
        for r in _rows(path):
            if r.get("record_type") != "settlement":
                continue
            res, t = r.get("result"), r.get("ticker")
            if t and res in ("yes", "no"):
                out[t] = res
    return out


def pairs(gates, outcomes):
    """[(p, y)] where y is 1 when the side taken won."""
    out = []
    for ticker, (q, side) in gates.items():
        res = outcomes.get(ticker)
        if res is None:
            continue
        # gates.py records q as P(the side taken wins): net_ev = q*(1-price)
        # - (1-q)*price - fee, which reproduces the logged net_ev exactly
        # (row 1: side=no price=0.94 q=0.6749 -> -0.265). So p is q for BOTH
        # sides; inverting q on NO rows was a defect measured by Alpha on
        # 2026-12-05 (Brier 0.2996 wrong vs 0.1538 correct, and the
        # calibration direction flipped from over- to under-confident).
        p = q
        y = 1 if res == side else 0
        out.append((p, y))
    return out


def metrics(sample, bins=10):
    """Brier, log-loss and ECE over [(p, y)]. Pure."""
    n = len(sample)
    if n == 0:
        return {"n": 0}
    brier = sum((p - y) ** 2 for p, y in sample) / n
    eps = 1e-12
    logloss = -sum(y * math.log(max(p, eps)) + (1 - y) * math.log(max(1 - p, eps))
                   for p, y in sample) / n
    buckets = {}
    for p, y in sample:
        b = min(int(p * bins), bins - 1)
        cnt, lab, pred = buckets.get(b, (0, 0, 0.0))
        buckets[b] = (cnt + 1, lab + y, pred + p)
    ece = 0.0
    table = []
    for b in sorted(buckets):
        cnt, lab, pred = buckets[b]
        mean_p, mean_y = pred / cnt, lab / cnt
        ece += (cnt / n) * abs(mean_y - mean_p)
        table.append({"bin": b, "n": cnt, "mean_p": round(mean_p, 4),
                      "mean_outcome": round(mean_y, 4),
                      "gap": round(mean_y - mean_p, 4)})
    return {"n": n, "brier": round(brier, 5), "log_loss": round(logloss, 5),
            "ece": round(ece, 5), "reliability": table}


def verdict(m):
    """A calibration verdict only when the sample can support one."""
    if m.get("n", 0) < MIN_N:
        return ("INSUFFICIENT: n=%d joined outcomes is below the %d needed for a "
                "calibration verdict; keep the settlement tape longer or persist "
                "outcomes with the gate rows" % (m.get("n", 0), MIN_N))
    gap = [r["gap"] for r in m["reliability"] if r["n"] >= 10]
    if not gap:
        return "INSUFFICIENT: no decile has >= 10 rows"
    worst = max(gap, key=abs)
    if abs(worst) >= 0.10:
        return ("MISCALIBRATED: worst decile gap %+.3f (ECE %.3f) - q needs "
                "Platt/isotonic before the gate trusts it" % (worst, m["ece"]))
    return "CALIBRATED within 10 points per decile (ECE %.3f)" % m["ece"]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--gates", default=DEFAULT_GATES)
    ap.add_argument("--settlements", default=DEFAULT_SETTLEMENTS)
    ap.add_argument("--bins", type=int, default=10)
    args = ap.parse_args(argv)
    try:
        gates = load_gates(args.gates)
        outcomes = load_outcomes(args.settlements)
    except OSError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    m = metrics(pairs(gates, outcomes), bins=args.bins)
    m.update({"ok": True, "gates": len(gates), "outcomes": len(outcomes),
              "min_n": MIN_N, "verdict": verdict(m)})
    print(json.dumps(m, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())