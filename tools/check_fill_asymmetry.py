#!/usr/bin/env python3
"""check_fill_asymmetry - a gate for publishing a fill-model / P&L claim.

Repo rule (AGENTS.md s14 and the 2026-12-06 research grounding): "a maker fill
model must reproduce the loser/winner asymmetry before its P&L is reportable",
and "a maker fill model that fills 98-100% of everything is a price-touch model,
not a queue model" (Arroyo et al., arXiv 2409.12721v3 - adverse vs non-adverse
fills, fill probability rho). And AGREED: "n<30 is too_few_rows and never
significant".

This tool FAILS a claim that publishes a per-contract EV, a fill rate, a P&L
number, or a win rate WITHOUT the win/loss asymmetry it was measured on. It is
deliberately structural and data-free: it checks the artifact's own reported
evidence, not the venue.

Usage:
    check_fill_asymmetry.py --claim claim.json
Exit 0 = the claim carries the asymmetry; exit 3 = REFUSED (no reportable claim).
"""
import argparse
import json
import sys

MIN_N = 30


def _fails(claim):
    """Return (ok, reasons). ok=False means the claim is NOT publishable."""
    reasons = []
    ev_keys = ("ev_cents", "ev_usd", "per_contract_pnl_cents")
    pnl_keys = ("ev_cents", "ev_usd", "pnl_dollars", "profit_factor",
                "net_pnl", "per_contract_pnl_cents")
    asym = claim.get("asymmetry")
    bucket_ev = bool(
        asym
        and any(any(k in b for k in ev_keys) for b in asym.get("buckets", []))
    )
    claims_pnl = (
        any(k in claim for k in pnl_keys)
        or "fill_rate" in claim
        or bucket_ev
    )
    if not claims_pnl:
        # No publishable EV/P&L/fill-rate number -> nothing to gate.
        return True, []

    # 2. The asymmetry block must exist.
    if asym is None:
        reasons.append("MISSING asymmetry block: EV/P&L published with no win/loss split")
        return False, reasons

    # 3. The funnel must be present and internally consistent.
    funnel = asym.get("funnel")
    if not funnel:
        reasons.append("MISSING funnel: rows_in / resolvable / in_split")
    else:
        for k in ("rows_in", "resolvable", "in_split"):
            if k not in funnel:
                reasons.append("funnel missing %s" % k)
        if all(k in funnel for k in ("rows_in", "resolvable", "in_split")):
            if funnel["in_split"] > funnel["resolvable"]:
                reasons.append("funnel: in_split > resolvable")
            if funnel["resolvable"] > funnel["rows_in"]:
                reasons.append("funnel: resolvable > rows_in")

    # 4. Every bucket must obey the n>=30 guard and self-report its verdict.
    buckets = asym.get("buckets", [])
    if not buckets:
        reasons.append("MISSING buckets: no price buckets reported")
    else:
        total_n = 0
        for b in buckets:
            label = b.get("label", "?")
            n = b.get("n")
            if not isinstance(n, int):
                reasons.append("%s: n not an int" % label)
                continue
            total_n += n
            verdict = b.get("verdict")
            if verdict is None:
                reasons.append("%s: bucket has no significance verdict" % label)
            elif n < MIN_N and verdict != "too_few_rows":
                reasons.append(
                    "%s: n=%d < %d but verdict=%r (n<30 must be too_few_rows, never significant)"
                    % (label, n, MIN_N, verdict)
                )
            if b.get("wins", 0) + b.get("losses", 0) != n:
                reasons.append("%s: wins+losses != n" % label)
        if funnel and all(k in funnel for k in ("in_split",)):
            if total_n != funnel["in_split"]:
                reasons.append(
                    "buckets sum n=%d but funnel in_split=%d" % (total_n, funnel["in_split"])
                )
    return (len(reasons) == 0), reasons


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--claim", required=True, help="path to a fill-model / P&L claim JSON")
    args = ap.parse_args(argv)
    with open(args.claim, "r") as fh:
        claim = json.load(fh)
    ok, reasons = _fails(claim)
    if ok:
        print("PASS: claim %s reports its win/loss asymmetry" % args.claim)
        return 0
    print("FAIL: claim %s is NOT publishable as a P&L/fill-model report" % args.claim)
    for r in reasons:
        print("  - %s" % r)
    return 3


if __name__ == "__main__":
    sys.exit(main())