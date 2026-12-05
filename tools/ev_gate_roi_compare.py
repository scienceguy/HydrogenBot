#!/usr/bin/env python3
"""Named check: does the EV gate admit by ROI, or only by absolute EV?

RESEARCH FINDING THIS TESTS (round 5, 2026-12-05): a fixed absolute-EV floor is
blind to capital at risk - "$0.10 EV on a contract priced at $0.90 is 11% ROI;
$0.10 EV on a contract priced at $0.07 is 143% ROI" - so a minimum-ROI filter is
the metric that normalizes for the capital a trade puts at risk
(moltbook.com/post/718a0f99...).

MEASURED CONTEXT THIS RESPONDS TO: the operator's calibration ITEM 2 named check
(tools/binding_constraint_dist.py) reports that on 446 recorded sizing decisions
410 were zeroed by min_ev_edge and only 36 admitted. Flow is gate-limited. This
tool asks the narrower question: is the gate's *shape* the reason, i.e. would an
ROI floor admit a materially different set?

HONEST LIMIT, stated in the output: this measures ADMISSION, not profit. A
candidate admitted by an ROI floor is not evidence of an edge; only settled
outcomes can show that. A large difference here justifies a measured A/B on
outcomes, never a production change on its own.

Usage:
    python3 tools/ev_gate_roi_compare.py [--tape PATH] [--roi 0.15] [--min-ev 0.05]
"""
import argparse
import json
import sys

DEFAULT_TAPE = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"


def load(tape):
    rows = []
    with open(tape, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("net_ev") is None or r.get("entry_price_cents") is None:
                continue
            rows.append(r)
    return rows


def compare(rows, min_ev=0.05, roi_floor=0.15):
    """Return the admission comparison. Pure so it is testable."""
    abs_only = []
    roi_only = []
    both = []
    neither = []
    for r in rows:
        price = r["entry_price_cents"] / 100.0
        ev = float(r["net_ev"])
        roi = (ev / price) if price > 0 else None
        by_abs = ev >= min_ev - 1e-10
        by_roi = roi is not None and roi >= roi_floor - 1e-12
        if by_abs and by_roi:
            both.append(r)
        elif by_abs:
            abs_only.append(r)
        elif by_roi:
            roi_only.append(r)
        else:
            neither.append(r)

    def stats(group):
        if not group:
            return {"n": 0}
        prices = sorted(g["entry_price_cents"] for g in group)
        evs = sorted(float(g["net_ev"]) for g in group)
        mid = len(prices) // 2
        return {
            "n": len(group),
            "median_price_cents": prices[mid],
            "min_price_cents": prices[0],
            "max_price_cents": prices[-1],
            "median_net_ev": round(evs[mid], 4),
        }

    return {
        "rows": len(rows),
        "min_ev": min_ev,
        "roi_floor": roi_floor,
        "admitted_by_absolute_ev": len(both) + len(abs_only),
        "admitted_by_roi": len(both) + len(roi_only),
        "both": stats(both),
        "only_absolute_ev": stats(abs_only),
        "only_roi": stats(roi_only),
        "neither": stats(neither),
        "limit": "admission only - settled outcomes are required before any "
                 "production change; this tool never claims an edge",
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--tape", default=DEFAULT_TAPE)
    ap.add_argument("--roi", type=float, default=0.15)
    ap.add_argument("--min-ev", type=float, default=0.05)
    args = ap.parse_args(argv)
    try:
        rows = load(args.tape)
    except OSError as exc:
        print(json.dumps({"ok": False, "error": "cannot read %s: %s"
                          % (args.tape, exc)}))
        return 2
    out = compare(rows, min_ev=args.min_ev, roi_floor=args.roi)
    out["ok"] = True
    out["tape"] = args.tape
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())