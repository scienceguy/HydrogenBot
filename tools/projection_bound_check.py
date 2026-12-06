#!/usr/bin/env python3
"""projection_bound_check - refuses a projection whose per-trade bound is not the
effective one (S-13).

WHY THIS EXISTS. scripts/dryrun_growth_sim.py:514 is
`trade_d = min(b * config.PER_TRADE_PCT, config.MAX_TRADE_DOLLARS)`, so the
simulated trade size IS config.PER_TRADE_PCT - and its tests deliberately pin it
to 0.05 so the fill/fee/settlement contracts can be exercised on a $35 synthetic
bankroll (at the production 0.0018 the cap is $0.063 and risk.py:488 rejects the
$0.079 the signal asks for, so no fill assertion can fire). That is legitimate for
what those tests assert, and it is recorded in their diff. It is NOT legitimate
for the PROJECTION: 0.05 / 0.0018 = 27.8x the production bound, and
AGENTS.md is explicit that "the $3,250,000 figure is a forecast OUTPUT only. Never
use it for sizing, tuning, martingale/doubling, wider bands, or looser limits" -
this is the tool that PRODUCES that figure.

WHAT IT DOES. It reads the per-trade bound a projection was run under and refuses
to let that projection be published unless the bound and its ratio to the
EFFECTIVE config value are printed beside it. "Published" means stdout, a
task-report file, a MemPalace artifact or the goal objective - so the check is run
against the OUTPUT, not against the sim's internals.

Read-only. This tool inspects an output and reports; it never re-runs the sim and
never edits config.

Usage:
  python3 tools/projection_bound_check.py --claim <file-or-json>
  echo '<json>' | python3 tools/projection_bound_check.py --claim -
Exit 0 = publishable (the bound matches the effective config, or the ratio is
published beside it), 3 = REFUSED.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

TOL = 1e-12


def _effective_per_trade_pct() -> float:
    """The repo's OWN resolved value, never a re-derivation."""
    import config
    return float(config.PER_TRADE_PCT)


def _published_bound(claim: dict):
    """The per-trade bound the claim says it ran under, and the ratio it states.

    Accepted shapes, because a projection's output has no fixed schema yet:
      {"per_trade_pct": x}                       the bound, ratio computed here
      {"per_trade_pct": x, "bound_ratio": r}     the bound AND its stated ratio
    """
    bound = claim.get("per_trade_pct", claim.get("per_trade_bound"))
    if bound is None:
        return None, None
    try:
        bound = float(bound)
    except (TypeError, ValueError):
        return None, None
    stated = claim.get("bound_ratio", claim.get("ratio_to_effective"))
    if stated is not None:
        try:
            stated = float(stated)
        except (TypeError, ValueError):
            stated = None
    return bound, stated


def fails(claim: dict):
    """(ok, reasons). ok=False means NOT publishable."""
    reasons = []
    effective = _effective_per_trade_pct()
    bound, stated = _published_bound(claim)

    if bound is None:
        # No bound stated at all. A projection with no stated per-trade bound is
        # unpublishable for the same reason a P&L with no asymmetry block is: the
        # number cannot be checked, and an unchecked number is a claim.
        return False, ["MISSING per_trade_pct: a projection must state the "
                       "per-trade bound it ran under"]

    if abs(bound - effective) <= TOL:
        return True, []  # the production bound; nothing further to publish

    if stated is None:
        return False, [
            "MISSING bound_ratio: this projection ran at per_trade_pct=%r while "
            "the EFFECTIVE config value is %r - that is %.2fx - and the ratio is "
            "not published beside it. AGENTS.md: the forecast figure is an OUTPUT "
            "only and must never be used for sizing, tuning, martingale, wider "
            "bands or looser limits." % (bound, effective, bound / effective)]

    want = bound / effective
    if abs(stated - want) > 1e-6:
        return False, [
            "WRONG bound_ratio: stated %r but %r / %r = %.6f. A ratio that does "
            "not recompute is worse than a missing one - it looks checked."
            % (stated, bound, effective, want)]

    # The ratio is present AND it recomputes. It must also be called out as
    # NON-PRODUCTION, or a reader cannot tell a relaxed run from the real one.
    if not claim.get("non_production_bound"):
        return False, [
            "MISSING non_production_bound flag: the ratio is published and "
            "recomputes, but nothing says this run is NOT at the production "
            "bound - which is how a relaxed projection gets read as the real one."]

    return True, []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--claim", required=True,
                    help="path to the projection's claim JSON, or - for stdin")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.claim == "-":
        claim = json.loads(sys.stdin.read() or "{}")
    else:
        with open(args.claim, "r") as fh:
            claim = json.load(fh)

    ok, reasons = fails(claim)
    if args.json:
        print(json.dumps({"ok": ok, "reasons": reasons,
                          "effective_per_trade_pct": _effective_per_trade_pct()}))
        return 0 if ok else 3
    if ok:
        print("PASS: this projection's per-trade bound is publishable")
        return 0
    print("FAIL: this projection is NOT publishable as a $3.25M forecast")
    for r in reasons:
        print("  - %s" % r)
    return 3


if __name__ == "__main__":
    sys.exit(main())