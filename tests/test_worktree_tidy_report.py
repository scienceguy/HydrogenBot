"""Tests for tools/worktree_tidy_report.py.

The tool exists so worktree tidy-up is a measurement, not an impression: 43
worktrees on this host, and its FIRST run classified a LIVE LANE's worktree as
STALE_CLEAN because a clean tree 101 commits behind origin/main looks exactly
like a clean tree at the head. These tests pin the ordering that prevents that:
the BEHIND check runs BEFORE the cleanliness test, so "behind" can never be
laundered into "safe to remove" by a clean working tree.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from worktree_tidy_report import classify  # noqa: E402


def _kw(**over):
    kw = dict(behind=None, age_min=None, dirty=[], published_base=True,
              head_days=4.0, where="x", active_window_min=45.0, behind_max=5,
              stale_after_days=3.0)
    kw.update(over)
    return kw


def test_clean_old_tree_at_the_head_is_the_only_removal_class():
    cls, note = classify(**_kw())
    assert cls == "STALE_CLEAN", cls
    assert "clean" in note


def test_behind_origin_main_is_never_a_removal_candidate():
    cls, note = classify(**_kw(behind=101))
    assert cls == "STALE_BRANCH"
    assert "obsolete" in note


def test_the_behind_check_runs_before_the_cleanliness_check():
    """A clean tree far behind the head must NOT read as safe to remove."""
    cls, _ = classify(**_kw(behind=101, dirty=[], head_days=9.0))
    assert cls == "STALE_BRANCH", (
        "a clean tree 101 commits behind was reported as STALE_CLEAN on the "
        "first run and would have recommended removing a live lane's worktree")


def test_behind_and_dirty_also_reports_stale_branch_not_dirty():
    cls, _ = classify(**_kw(behind=101, dirty=[" M a.py", "?? b.py"]))
    assert cls == "STALE_BRANCH"


def test_recently_written_files_make_a_worktree_active():
    cls, _ = classify(**_kw(age_min=5.0, head_days=0.1))
    assert cls == "ACTIVE"


def test_dirty_is_dirty_even_when_it_is_published_and_old():
    cls, note = classify(**_kw(dirty=[" M a.py", "?? b.py"]))
    assert cls == "DIRTY"
    assert "1 modified, 1 untracked" in note


def test_an_unreachable_head_is_never_removable():
    cls, _ = classify(**_kw(published_base=False))
    assert cls == "UNPUBLISHED"


def test_clean_published_but_young_is_not_guessed_into_a_class():
    cls, _ = classify(**_kw(head_days=0.5))
    assert cls == "UNKNOWN"


def test_untracked_files_are_reported_not_swallowed():
    """An untracked file may be another lane's only copy, so the count is shown."""
    cls, note = classify(**_kw(dirty=["?? the_only_copy.py"]))
    assert cls == "DIRTY"
    assert "0 modified, 1 untracked" in note