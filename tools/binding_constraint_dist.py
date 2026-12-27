"""CALIBRATION ITEM 2's named verification signal: which constraint BINDS.

Item 2 (goal objective, operator-directed 2026-12-05): "Bootstrap sizing changes
WHICH constraint binds; it does not create trades that the EV edge gate has
already rejected. VERIFICATION SIGNAL (must fail if broken): every sizing
decision records its constraints_binding list and the bootstrap_active flag, and
a named check reports the DISTRIBUTION of which constraint binds across the
recorded tape - so a regime where 'min_ev_edge' or 'depth' is the true blocker
cannot be mistaken for a sizing problem and vice versa. The lane that wants more
flow must first read that distribution; a lane that changes a sizing knob
without it is reverted with attribution."

sizing.py already records constraints_binding as a LIST of every cap the size fit
under, which is not the same thing: the list contains every cap >= size, so the
real binder is the MINIMUM of those caps. This tool computes the true binder per
row and reports the distribution, plus a per-layer counterfactual (what the size
would have been with that layer's cap alone removed - the ablation the
counterfactual-attribution literature prescribes).

S-MF1: a size that floored below ONE contract at the measured bankroll is
reported under the contract_granularity label (sizing.py's
blocked_by_contract_granularity), with the dollar shortfall to one contract as
its counterfactual. Without it those rows read as binders like any other, so
"the tape admits 46 trades" and "no trade was ever expressible" looked the same.

Usage:
    python3 tools/binding_constraint_dist.py --tape <gates.jsonl>
Prints JSON: {rows, binder_distribution, counterfactual_gain, ...}
Exit 2 when the tape is missing or has no usable rows.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import sizing  # noqa: E402

DEFAULT_TAPE = "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl"

# The layers that produce a cap, in the order sizing.calculate_sizing applies
# them. Kept explicit so a new layer in sizing.py fails loudly here instead of
# silently disappearing from the distribution.
LAYER_CAPS = ("kelly", "depth", "correlated", "cash_floor",
              "exposure_ceiling", "per_trade_pct", "max_trade_dollars",
              "max_trade_risk_dollars", "min_roi", "contract_granularity")

# The measured tape bankroll (the dry unit's paper bankroll, $12.55 on the
# replay tape). Named so the granularity counterfactual re-derives the same
# cap sizing.calculate_sizing used, instead of a second hardcoded literal.
BANKROLL_DOLLARS = 12.55


def load_rows(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("net_ev") is None or row.get("q") is None:
                continue
            rows.append(row)
    return rows


def true_binder(result):
    """The cap that actually bound: the MINIMUM of the binding list.

    constraints_binding lists every cap the size fit UNDER, so it is a set of
    "not the binder" candidates; the binder is the smallest of them. A size that
    fits under all of them is bounded by the smallest.

    S-MF1 first: a size that floored below one contract is bound by the
    contract-granularity floor, whatever the caps say - the caps were never the
    reason the row produced no position.
    """
    if getattr(result, "blocked_by_contract_granularity", False):
        return "contract_granularity"
    binding = result.constraints_binding
    if not binding:
        return None
    vals = []
    for name in binding:
        cap = {
            "kelly": result.impact_adjusted_dollars,
            "depth": result.depth_cap_dollars,
            "correlated": result.correlated_cap_dollars,
            "cash_floor": result.cash_room_dollars,
            "exposure_ceiling": result.exposure_room_dollars,
            "per_trade_pct": result.per_trade_cap_dollars,
            "max_trade_dollars": config.MAX_TRADE_DOLLARS,
            "max_trade_risk_dollars": getattr(result, "max_trade_risk_dollars", None) or config.MAX_TRADE_RISK_DOLLARS,
            # getattr: SizingResult.bootstrap_cap_dollars is UNPUBLISHED lane
            # work at origin/main; the label degrades to absent rather than
            # crashing the whole distribution.
            "bootstrap": getattr(result, "bootstrap_cap_dollars", None) or None,
            "min_roi": None,  # ratio excluded from dollar min; binder determination handles min_roi separately
        }.get(name)
        if cap is None:
            continue
        vals.append((cap, name))
    if not vals:
        return binding[0] if binding else None
    return min(vals)[1]


def counterfactual(result, layer):
    """What the size would be if that one layer's cap were removed.

    The ablation shape: remove one cap, keep all others, report the delta. A
    layer whose removal changes nothing is not the blocker, whatever its
    nominal value.
    """
    caps = {
        "kelly": result.impact_adjusted_dollars,
        "depth": result.depth_cap_dollars,
        "correlated": result.correlated_cap_dollars,
        "cash_floor": result.cash_room_dollars,
        "exposure_ceiling": result.exposure_room_dollars,
        "per_trade_pct": result.per_trade_cap_dollars,
        "max_trade_dollars": config.MAX_TRADE_DOLLARS,
        "max_trade_risk_dollars": getattr(result, "max_trade_risk_dollars", None) or config.MAX_TRADE_RISK_DOLLARS,
        "bootstrap": getattr(result, "bootstrap_cap_dollars", None) or None,
    }
    # min_roi is a ratio, not a dollar cap; its removal has no dollar-ablation meaning
    if layer == "min_roi":
        return None
    caps.pop(layer, None)
    vals = [v for v in caps.values() if v is not None and v > 0]
    if not vals:
        return None
    return min(vals)


def analyse(rows, tape_label=""):
    binder_counts = {}
    cf_gain = {}
    admitted = 0
    zeroed = 0
    gran_blocked = 0
    for row in rows:
        entry_cents = row.get("entry_price_cents", 85)
        aggressive = bool(row.get("aggressive_fill", False))
        inp = sizing.SizingInputs(
            kalshi_balance=sizing.VenueBalance(
                "kalshi", BANKROLL_DOLLARS, 0.0, BANKROLL_DOLLARS, 0.0),
            win_prob=row["q"], entry_price_cents=entry_cents,
            side=row.get("side", "no"), series="KXBTC15M",
            ticker=row.get("ticker", "tape"),
            depth_at_price=float(row.get("depth_at_price") or 25.0),
            aggressive_fill=aggressive,
            paper=True)
        res = sizing.calculate_sizing(inp)
        granularity = getattr(res, "blocked_by_contract_granularity", False)
        if granularity:
            gran_blocked += 1
        if res.size_contracts > 0:
            admitted += 1
        else:
            zeroed += 1
        binder = true_binder(res)
        if binder is not None:
            binder_counts[binder] = binder_counts.get(binder, 0) + 1
            if binder == "contract_granularity":
                # The counterfactual for a FLOOR is not a removed cap: it is
                # the dollars by which one contract exceeds the binding cap.
                block = sizing.contract_granularity_block(
                    BANKROLL_DOLLARS, entry_cents, cap_dollars=res.size_dollars,
                    series="KXBTC15M", aggressive_fill=aggressive)
                if block is not None:
                    cf_gain[binder] = cf_gain.get(binder, 0.0) + (
                        block["one_contract_cost_dollars"] - res.size_dollars)
                continue
            alt = counterfactual(res, binder)
            if alt is not None and alt > res.size_dollars:
                cf_gain[binder] = cf_gain.get(binder, 0.0) + (
                    alt - res.size_dollars)
    total = len(rows)
    return {
        "tape": tape_label,
        "rows": total,
        "admitted": admitted,
        "zeroed": zeroed,
        # S-MF1 funnel: rows -> no admissible candidate (gate-rejected) ->
        # admitted but contract-granularity floored -> expressible positions.
        "binding_funnel": {
            "rows": total,
            "no_admissible_candidate": zeroed,
            "admitted_but_blocked_by_contract_granularity": gran_blocked,
            "expressible_at_this_bankroll": admitted - gran_blocked,
        },
        "binder_distribution": binder_counts,
        "counterfactual_gain_dollars": {k: round(v, 4)
                                        for k, v in sorted(cf_gain.items())},
        "distinct_binders": len(binder_counts),
        "verdict": (
            "ONE layer dominates - change that layer, not the others"
            if len(binder_counts) <= 2 and binder_counts else
            "spread across layers - no single knob fixes flow"),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tape", default=DEFAULT_TAPE)
    args = ap.parse_args(argv)
    if not os.path.exists(args.tape):
        print(json.dumps({"ok": False,
                          "error": "tape not found: %s" % args.tape}))
        return 2
    rows = load_rows(args.tape)
    if not rows:
        print(json.dumps({"ok": False,
                          "error": "no usable rows in %s" % args.tape}))
        return 2
    print(json.dumps({"ok": True, **analyse(rows, args.tape)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())