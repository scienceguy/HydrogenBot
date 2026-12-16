"""Tests for tools/condition2_census.py - the condition-2 count as a DERIVATION.

MEASURED WHY (research round 41): TASK_LEDGER.MD and docs/TASK_LEDGER.md are
absent from origin/main and the two audit reports exist nowhere, so the 89-item
upper bound was a hand-derived QUOTE from three partly-overlapping documents.
These tests pin the property that makes it a count instead: every input carries
the derivation that re-produces it, a missing input is DISTINGUISHABLE, and the
counts reproduce the census that motivated the tool (33 checklist boxes, 27
register rows at HEAD c31dcc8; 48 before e7b3041 re-baselined the checklist).
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "tools" / "condition2_census.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          cwd=REPO, capture_output=True, text=True)


def test_the_count_carries_its_derivations():
    """A number without its derivations is a quote - each input names the
    command that re-derives it."""
    r = run()
    assert r.returncode == 0, r.stderr
    obj = json.loads(r.stdout)
    for i in obj["inputs"]:
        if i.get("available"):
            assert i.get("derivation"), i
            assert "grep -c" in i["derivation"], i
        else:
            assert i.get("why"), i          # never a silent zero
    assert obj["open_total"] == sum(i["open"] for i in obj["inputs"]
                                    if i.get("open") is not None)


def test_the_counts_reproduce_the_census_that_motivated_the_tool():
    """Gamma measured 34 unchecked boxes under the audited headings and 27
    register rows; the derivation then gave 48 and 27. MEASURED RE-BASELINE:
    e7b3041 ("condition 2: re-baseline the readiness checklist against
    measured state", Delta's round) checked 15 boxes off, so the tree now
    holds 33 '- [ ]' boxes (re-derived 2026-12-07 with
    `grep -c '\\[ \\]' docs/LIVE_READINESS_CHECKLIST.md` at c31dcc8 = 33;
    at the test's birth commit c00c5cb the same command gave 48). The
    derivation is the honest one - it counts what the file contains - so the
    expected number tracks the file, and a moved count must be re-measured
    here, never tuned until the numbers agree. CURRENT_STATUS.md still
    reproduces 27 register rows exactly.

    RE-MEASURED 2026-12-12 at ea12b7a with the tool's own derivation
    (`grep -c '-\s*\[\s*\]' docs/LIVE_READINESS_CHECKLIST.md`) -> 26.
    The count moved from 29 for real reasons, not drift: 61ccfe7 this wake
    closed the latency-regression-gate box and split each credential box into
    a resolution leg (now ticked, with its command recorded) and a match leg
    (still open, operator-run), a net -1 from that commit; the earlier
    readiness commits (9507a1c's re-measured credential annotation,
    dac9ffe's MemPalace-bridge tick, caef7ed's rewording) account for the
    rest. The new number is measured, and the next move must be measured the
    same way.

    RE-MEASURED 2026-12-14 at 1286b8de with the tool's own derivation -> 5.
    The five remaining boxes are operator-only: two account-funding actions,
    two CONFIRM_LIVE actions, and DRY_RUN=false. Every other box is closed
    with its recorded command/test/commit; this is a measured re-baseline,
    not an edit to make the counts agree.

    RE-MEASURED 2026-12-16 at 00728f9a with the tool's own derivation
    (`grep -c '-\\s*\\[\\s*\\]' docs/LIVE_READINESS_CHECKLIST.md`) -> 7.
    The two extra boxes are the live-account-funding parents (Kalshi and
    Polymarket US, each "PARTIAL" with its operator-action child box still
    open) that the 2026-12-14 count of 5 did not include; measured, not
    tuned to agree."""
    obj = json.loads(run().stdout)
    got = {i["input"]: i.get("open") for i in obj["inputs"]}
    assert got["docs/LIVE_READINESS_CHECKLIST.md"] == 7, got
    assert got["docs/CURRENT_STATUS.md"] == 27, got
    assert got["docs/CURRENT_STATUS.md"] == 27  # the register reproduces exactly


def test_a_gate_log_count_is_separate_and_funnelled(tmp_path):
    """The gate re-derivation comes from its own summary line, and without a
    log it is 'not measured this run' rather than zero."""
    log = tmp_path / "gate.log"
    log.write_text("44 failed, 2721 passed, 10 skipped, 6 deselected\n")
    obj = json.loads(run("--gate-log", str(log)).stdout)
    gate = obj["inputs"][-1]
    assert gate["available"] is True and gate["open"] == 44, gate
    assert "tail -1" in gate["derivation"], gate


def test_no_gate_log_is_a_distinguishable_not_measured():
    obj = json.loads(run().stdout)
    gate = obj["inputs"][-1]
    assert gate["available"] is False and "no gate log" in gate["why"], gate
    # ...and it does not silently add zero
    assert gate.get("open") is None


def test_the_ratchet_and_rule_are_stated_in_the_output():
    obj = json.loads(run().stdout)
    assert "ratchet" in obj and "quote" in obj["rule"], obj
    assert "cannot be added silently" in obj["ratchet"], obj