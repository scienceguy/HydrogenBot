"""Tests for tools/condition2_census.py - the condition-2 count as a DERIVATION.

MEASURED WHY (research round 41): TASK_LEDGER.MD and docs/TASK_LEDGER.md are
absent from origin/main and the two audit reports exist nowhere, so the 89-item
upper bound was a hand-derived QUOTE from three partly-overlapping documents.
These tests pin the property that makes it a count instead: every input carries
the derivation that re-produces it, a missing input is DISTINGUISHABLE, and the
counts reproduce the census that motivated the tool (48 checklist boxes, 27
register rows).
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
    register rows; the derivation gives 48 and 27. The 14 difference is itself
    recorded: the file holds 48 '- [ ]' boxes in total, so Gamma's 34 was the
    audited subset. The derivation is the honest one - it counts what the file
    contains - and the gap is a re-baseline task, not a pattern to tune until
    the numbers agree."""
    obj = json.loads(run().stdout)
    got = {i["input"]: i.get("open") for i in obj["inputs"]}
    assert got["docs/LIVE_READINESS_CHECKLIST.md"] == 48, got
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