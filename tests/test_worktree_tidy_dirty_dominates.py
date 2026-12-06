"""A dirty worktree is NEVER a removal candidate - and the tool said otherwise.

MEASURED DEFECT (2026-12-06, Orchestrator): tools/worktree_tidy_report.py
classified worktrees through an if/elif chain whose DIRTY branch was literally
`if False:`, so `dirty` was never consulted. A dirty worktree whose HEAD was
published and older than the stale threshold therefore came back
"STALE_CLEAN ... clean, published base" and was listed in safe_to_remove.
MEASURED BEFORE THE FIX: safe_to_remove=8, never_remove=15. MEASURED AFTER:
safe_to_remove=3, never_remove=49 - five of those eight were dirty, one carrying
12 modified plus 22 untracked files (hydrogenbot-integration) and others holding
money-path risk.py. The beta worktree that proved the defect (three modified
files including money-path risk.py) came back DIRTY.

These tests pin the ordering, not the implementation: DIRTY dominates every
other class, and it is the ONLY class that can never be removed.
"""

import importlib.util
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "worktree_tidy_report.py"

_spec = importlib.util.spec_from_file_location("worktree_tidy_report", TOOL)
_wtr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_wtr)

# The tool's own documented classes, from its module docstring.
REMOVABLE = ("STALE_CLEAN",)


def _cls(dirty, *, published_base=True, head_days=10.0, untracked=0,
         modified=None, stale_after_days=3.0, classify_verdict=("X", "y")):
    return _wtr._resolve_class(
        dirty=dirty, modified=modified if modified is not None else dirty,
        untracked=["u%d" % i for i in range(untracked)],
        published_base=published_base, head_days=head_days,
        stale_after_days=stale_after_days, classify_verdict=classify_verdict)


def test_dirty_and_old_and_published_is_DIRTY_not_stale_clean():
    """The exact measured case: old published head plus uncommitted work."""
    cls, note = _cls([" M risk.py", " M tests/test_risk.py"],
                     head_days=41.0)
    assert cls == "DIRTY", (cls, note)
    assert cls not in REMOVABLE


def test_dirty_with_only_untracked_is_DIRTY():
    """An untracked file may be a lane's ONLY copy - never remove on that."""
    cls, note = _cls(["?? lane_only_script.py"], untracked=1, head_days=99.0)
    assert cls == "DIRTY"
    assert "may be a lane's only copy" in note


def test_clean_old_published_is_stale_clean():
    cls, note = _cls([], head_days=41.0)
    assert cls == "STALE_CLEAN"


def test_clean_young_published_is_unknown():
    cls, note = _cls([], head_days=1.0)
    assert cls == "UNKNOWN"


def test_clean_but_unpublished_is_never_removable():
    cls, note = _cls([], published_base=False, head_days=99.0)
    assert cls == "UNPUBLISHED"
    assert cls not in REMOVABLE


def test_only_stale_clean_is_removable():
    """Exactly one class is removable, and it requires an empty dirty list."""
    removable = [c for c, _ in [
        _cls([" M a"], head_days=99.0),
        _cls([], head_days=99.0),
        _cls([], head_days=1.0),
        _cls([], published_base=False, head_days=99.0),
    ] if c in REMOVABLE]
    assert removable == ["STALE_CLEAN"], removable