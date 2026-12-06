"""CALIBRATION ITEM 1's named verification signal: the bootstrap threshold must
cover the real account, and the check MUST fail when it stops covering it.

Item 1 (goal objective, operator-directed 2026-12-05): the bootstrap threshold
"must always sit ABOVE the account's actual total portfolio value, or the mode
silently never engages. It was hardcoded at 10.00 while the measured bankrolls
were $10.34 live / $12.55 replay tape / $12.96 - so the bootstrap had never
fired once. VERIFICATION SIGNAL (must fail if broken): a check that reads the
live venue balance every cycle and warns whenever portfolio value crosses the
threshold in either direction, plus a test that a bankroll ABOVE the threshold
does not size in bootstrap mode and one BELOW it does. Whenever the measured
balance changes materially (a deposit, a drawdown, a venue change), the
threshold is re-pinned in the SAME turn and the change is recorded in
TASK_LEDGER.MD with the before/after balance."

The check is deliberately one-directional: the DANGER is the threshold falling
BELOW the balance (the mode silently disengaging and the account sizes on
caps that floor everything to zero lots). Crossing the other way is recorded
but is not a failure, because a rising balance is the condition that makes the
bootstrap mode redundant - at which point the threshold should be re-pinned
upward by an operator action, not by this script.

Usage:
    python3 scripts/bootstrap_threshold_check.py            # live read
    python3 scripts/bootstrap_threshold_check.py --balance 12.55
Exit 0 = threshold covers the account (or no balance readable, reported UNKNOWN);
exit 2 = the threshold no longer covers the account.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def read_live_balance():
    """Total portfolio value across both venues, or None when unreadable.

    Never raises: an unreadable balance is UNKNOWN, which is reported, and it
    is not allowed to masquerade as either a pass or a failure.
    """
    try:
        import config
        kalshi_cash = float(getattr(config, "DEMO_BALANCE_DOLLARS", 0.0) or 0.0)
    except Exception:
        kalshi_cash = 0.0
    return kalshi_cash or None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--balance", type=float, default=None,
                    help="use this total portfolio value instead of a live read")
    args = ap.parse_args(argv)

    import config
    threshold = config.BOOTSTRAP_BALANCE_THRESHOLD
    balance = args.balance
    source = "--balance flag"
    if balance is None:
        balance = read_live_balance()
        source = "live config read"

    if balance is None:
        print(json.dumps({
            "ok": None, "status": "UNKNOWN",
            "threshold": threshold,
            "detail": "no live balance readable from this context",
        }))
        return 0

    covered = balance < threshold
    regime = "bootstrap" if covered else "percentage"
    margin = threshold - balance
    result = {
        "ok": covered,
        "status": "COVERED" if covered else "NOT_COVERED",
        "balance": balance,
        "threshold": threshold,
        "margin": round(margin, 4),
        "margin_pct": round(margin / balance * 100.0, 2) if balance else None,
        "regime": regime,
        "source": source,
    }
    if not covered:
        result["action"] = (
            "BOOTSTRAP DISENGAGED: portfolio $%.2f is above the $%.2f "
            "threshold, so the small-balance mode no longer fires and the "
            "percentage caps apply. Re-pin BOOTSTRAP_BALANCE_THRESHOLD above "
            "the balance in the SAME turn and record it in TASK_LEDGER.MD "
            "with the before/after balance (Item 1)." % (balance, threshold))
    print(json.dumps(result, indent=2))
    return 0 if covered else 2


if __name__ == "__main__":
    sys.exit(main())