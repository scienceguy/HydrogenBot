"""The staging tool must never stage a path the caller did not name.

MEASURED DEFECT (2026-12-06, Orchestrator): tools/stage_for_review.py with
`--allow-other-lanes` and a FIVE-path list staged the whole 144-file backlog -
37,238 insertions - into the index. The cause was `swept = lane_dirty - wanted`
followed by `to_stage = args.paths + sorted(swept)`, so the flag ADDED EVERY
DIRTY PATH IN THE TREE. It was caught by reading the staged stat line before
committing, unstaged with a plain `git reset` (index only, working tree
untouched, never --hard), and re-staged path-scoped. The same flag also disabled
the tool's own "REFUSING: the index already holds paths outside the requested
set" check, so a dirty index's foreign paths could be committed silently.

The tool's own docstring says "It stages ONLY the paths named on the command
line", so the flag contradicted its contract. These tests pin the contract:
  * no flag            -> exactly the named paths are staged
  * --allow-other-lanes -> STILL exactly the named paths (it permits a mixed
                           NAMED set; it adds nothing unnamed) and it says so
  * --sweep-tree       -> the explicit rule-4a sweep, enumerated
  * a dirty index + no --sweep-tree -> refusal, whatever the other flags say
Every case runs against a THROWAWAY git repo built in tmp_path, so the real
repository's index is never touched by this test.
"""

import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "stage_for_review.py"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True)


def _build_repo(tmp_path, dirty_tracked=2, untracked=3):
    """A throwaway repo: committed seed, then dirty tracked and untracked files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    for i in range(dirty_tracked + untracked):
        (repo / ("f%d.py" % i)).write_text("x = %d\n" % i)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    for i in range(dirty_tracked + untracked):
        (repo / ("f%d.py" % i)).write_text("x = %d  # dirty\n" % i)
    for i in range(untracked):
        (repo / ("u%d.py" % i)).write_text("u = %d\n" % i)
    return repo


def _staged(repo):
    return {p for p in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if p}


def _run_tool(repo, *args):
    return subprocess.run([sys.executable, str(TOOL), *args], cwd=str(repo),
                          capture_output=True, text=True)


def test_named_paths_only_without_any_flag(tmp_path):
    repo = _build_repo(tmp_path)
    r = _run_tool(repo, "f0.py", "f1.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py", "f1.py"}, _staged(repo)


def test_allow_other_lanes_adds_nothing_unnamed(tmp_path):
    """The defect: this flag used to stage every dirty path in the tree."""
    repo = _build_repo(tmp_path)
    r = _run_tool(repo, "f0.py", "f1.py", "--allow-other-lanes", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py", "f1.py"}, (
        "REGRESSION: --allow-other-lanes staged paths beyond the named set: %s"
        % sorted(_staged(repo)))
    assert "OUTSIDE the named set and are NOT staged" in r.stdout


def test_sweep_tree_is_explicit_and_enumerated(tmp_path):
    repo = _build_repo(tmp_path)
    r = _run_tool(repo, "f0.py", "--sweep-tree", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(_staged(repo)) > 3, _staged(repo)
    assert "SWEEP AUTHORISED (rule 4a)" in r.stdout
    assert "swept:" in r.stdout


def test_dirty_index_is_refused_even_with_allow_other_lanes(tmp_path):
    """A dirty index is the state that produces a swept commit."""
    repo = _build_repo(tmp_path)
    _git(repo, "add", "f0.py")
    r = _run_tool(repo, "f1.py", "--allow-other-lanes", "--no-gates")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "REFUSING" in (r.stdout + r.stderr)


def test_reset_clears_so_the_named_set_can_be_staged(tmp_path):
    repo = _build_repo(tmp_path)
    _git(repo, "add", "f0.py", "f4.py")
    assert len(_staged(repo)) == 2
    r = _run_tool(repo, "--reset")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == set()
    r = _run_tool(repo, "f1.py", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == {"f1.py"}