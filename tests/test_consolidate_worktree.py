"""The rule-4c package tool is read-only and enumerates what it says it enumerates.

Three properties, in the order they matter:
  1. READ-ONLY on both trees: producing a package must not change either tree's
     dirty state, and must not create a git lock or a stash. A consolidation audit
     that mutates the worktree it is auditing is worse than no audit.
  2. The swept set is COMPLETE and per-path sha256'd: every modified path appears
     with a digest, so the commit message's enumeration and the approval record's
     binding are both reproducible from the package alone.
  3. The equality check is HONEST: a worktree whose HEAD differs from origin/main
     is reported as differs, because consolidating a stale base is the defect the
     check exists to catch. (A test that only ever saw 'equal' could not fail.)
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import consolidate_worktree as cw  # noqa: E402


@pytest.fixture
def dirty_worktree(tmp_path):
    """A throwaway worktree with one modified and one untracked file."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")   # modified
    (repo / "b.py").write_text("y = 9\n", encoding="utf-8")   # untracked
    return repo


def _dirty_count(repo: Path) -> int:
    out = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo),
                         capture_output=True, text=True, check=True)
    return len([l for l in out.stdout.splitlines() if l.strip()])


def test_package_is_read_only_and_enumerates(dirty_worktree, tmp_path):
    before = _dirty_count(dirty_worktree)
    r = cw.package(dirty_worktree, tmp_path / "pkg", None)

    # (1) read-only: the audit changed nothing about the tree it audited.
    assert _dirty_count(dirty_worktree) == before, "the package mutated its worktree"
    assert not (dirty_worktree / ".git" / "stash.log").exists()
    # (2) the swept set is complete and per-path sha256'd.
    states = {rel: st for rel, st, _ in r["rows"]}
    assert set(states) == {"a.py", "b.py"}, states
    for rel, st, digest in r["rows"]:
        assert st in ("MODIFIED", "UNTRACKED"), (rel, st)
        assert len(digest) == 64, (rel, digest)  # a sha256, not a stub
    swept = (Path(r["dest"]) / "SWEPT_SET.txt").read_text(encoding="utf-8")
    for rel in states:
        assert rel in swept, rel
    # the aggregate binds the enumeration the commit message quotes
    assert r["aggregate_sha256"] == cw._sha256_text(
        "".join("%s  %s  %s\n" % row for row in r["rows"])), "aggregate does not bind the swept set"


def test_equality_is_reported_honestly(dirty_worktree, tmp_path):
    """A worktree that differs from origin/main must be reported as differing."""
    r = cw.package(dirty_worktree, tmp_path / "pkg2", ["a.py"])
    # this throwaway repo has no origin at all, so 'equal' cannot be true
    assert r["state"]["equals_origin_main"] is False, r["state"]
    assert r["state"]["head"] != "" , "no HEAD resolved"


def test_missing_paths_are_named_not_skipped(dirty_worktree, tmp_path):
    r = cw.package(dirty_worktree, tmp_path / "pkg3", ["a.py", "gone.py"])
    states = {rel: st for rel, st, _ in r["rows"]}
    assert states["gone.py"] == "MISSING_OR_NOT_A_FILE", states
    assert states["a.py"] == "MODIFIED", states