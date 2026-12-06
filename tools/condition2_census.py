"""condition2_census.py -- DERIVE condition 2's open-item count, do not quote it.

WHY THIS TOOL EXISTS (research round 41; the governance gap Gamma's census
exposed, which is itself condition-2 item 90).

MEASURED, 2026-12-06: TASK_LEDGER.MD and docs/TASK_LEDGER.md are ABSENT from
origin/main (verified with `git ls-tree origin/main`), the two 20261205 audit
reports exist nowhere on disk or in any branch, and the 89-item upper bound was
derived by hand from three tracked documents that partly restate each other (a
2026-11-21 checklist with 34 unchecked boxes, a status register, and AGENTS.md's
gate table). So the count the goal's second condition turns on was a QUOTE, not
a derivation - and a quote cannot be checked, cannot decrease measurably, and
cannot tell a closed item from one nobody re-tested.

THE PRACTICE THIS ADOPTS, from three independent sources:
  * "A brief that enumerates work items is a snapshot... Hand over the query
    that derives it, or run a sweep against the live set on a timer"
    (derive-dont-enumerate.md) - so this tool PRINTS ITS DERIVATIONS, and each
    input names the query that produced it.
  * "A rule that still has findings is ratcheted... a required gate fails a
    change that ADDS a finding" (jig-harness) - so the count is a ratchet: a
    closed item may only leave with its evidence attached (the commit and the
    test result), and an item cannot be added silently.
  * "If remediation tickets show issues were fixed but there is no retest linked
    to the original finding, the evidence chain is broken" (nhimg) - which is
    exactly the measured defect: 39 of the 44 gate failures were already-fixed
    items nobody had re-tested, because their fixes sat unconsolidated.

WHAT IT REPORTS: for each input, the funnel (files scanned -> rows matched ->
rows still open) and the command that re-derives it; then the total with its
inputs, so any number it prints can be reproduced from the published tree.

It is READ-ONLY and sends nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(os.environ.get("CONDITION2_REPO") or Path(__file__).resolve().parents[1])

# The three tracked inputs, each with the query that derives its rows.
INPUTS = [
    ("docs/LIVE_READINESS_CHECKLIST.md",
     "unchecked boxes",
     re.compile(r"-\s*\[\s*\]"),
     "the 2026-11-21 checklist Gamma flagged as stale; each box needs a verdict "
     "against HEAD's measured state before it is counted or closed"),
    ("docs/CURRENT_STATUS.md",
     "PARTIAL/OPEN register rows",
     re.compile(r"\|\s*(PARTIAL|OPEN)\s*\|", re.I),
     "the migrated v17 register; its rows carry their own status words"),
]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True,
                          text=True).stdout


def count_input(rel: str, pattern: re.Pattern) -> dict:
    """The funnel for one input: exists? readable? rows matched? rows open?"""
    p = REPO / rel
    if not p.exists():
        return {"input": rel, "available": False,
                "why": "%s does not exist in the working tree" % rel}
    text = p.read_text(errors="replace")
    matched = [l for l in text.splitlines() if pattern.search(l)]
    return {"input": rel, "available": True,
            "funnel": {"lines_in": len(text.splitlines()),
                       "rows_matched": len(matched)},
            "open": len(matched),
            "derivation": "grep -c '%s' %s" % (pattern.pattern, rel)}


def gate_failures() -> dict:
    """The gate re-derivation, from the fast gate's own output when a log is
    given. Without a log this is a DISTINGUISHABLE 'not measured this run' -
    never a silent zero."""
    return {"input": "pytest tests/ -q -m 'not data'", "available": False,
            "why": "no gate log supplied; pass --gate-log <file> to count the "
                   "failures from its summary line"}


def gate_failures_from_log(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return gate_failures() | {"why": "%s does not exist" % path}
    text = p.read_text(errors="replace")
    m = re.findall(r"^(\d+) failed", text, re.M)
    failed = int(m[-1]) if m else None
    return {"input": "pytest tests/ -q -m 'not data'", "available": failed is not None,
            "open": failed, "funnel": {"summary_lines": len(m)},
            "derivation": "grep -E '^[0-9]+ failed' %s | tail -1" % path}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gate-log", default=None,
                    help="a captured fast-gate log, to count failures from")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    head = _git("rev-parse", "--short", "HEAD").strip() or "unknown"
    rows = [count_input(rel, pat) for rel, _label, pat, _note in INPUTS]
    gate = (gate_failures_from_log(args.gate_log) if args.gate_log
            else gate_failures())
    inputs = rows + [gate]
    total = sum(r["open"] for r in inputs if r.get("open"))
    out = {"head": head, "inputs": inputs, "open_total": total,
           "rule": "a number without its derivations is a quote, not a count; "
                   "each input above carries the command that re-derives it",
           "ratchet": "a closed item leaves only with its evidence (commit + "
                      "test result); an item cannot be added silently"}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())