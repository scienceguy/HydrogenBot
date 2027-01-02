#!/usr/bin/env python3
"""GAP105-23: tools/stage_for_review.py second-pass edge audit.

DRY-only, pure/mocked fixtures: each test builds a throwaway git repo in
tmp_path and runs the tool as a subprocess with --no-gates (so the repo's
.venv is never needed). No live network, keys, services, or production source
edits. The tool is tracked in HEAD; this file does not modify it.

EXISTING COVERAGE (not duplicated): tests/test_gap57_10_gap57_stage_for_review.py
pins the main() flow with mocked _git/subprocess (reset, list, stage, gates 0/6,
allow-other-lanes, sweep-tree) and tests/test_stage_for_review_no_silent_sweep.py
pins the real-repo defect contract (named-only staging, --allow-other-lanes adds
nothing unnamed, --sweep-tree enumerates, dirty index refused, --reset clears).

EDGES THIS FILE FILLS (all measured first against throwaway repos; failures here
characterize the tool's real behavior, they are not automatically defects):
  1. Directory argument: only changed files inside it are staged, keep.py is
     not, the "paths staged beyond the request (git resolved a directory)"
     warning goes to stderr and lists exactly the expanded paths; a clean
     directory returns 5 NOTHING STAGED with an empty index; the working tree
     is still dirty after staging (the tool never touches it).
  2. Leading-dash path: without "--" argparse exits 2
     "unrecognized arguments: -dash.py"; with "--" it stages the file and
     prints no warning; but the separator also swallows a later flag into a
     path, which then refuses with rc 4.
  3. Flag precedence: --reset beats both --list and explicit paths (index
     cleared, no "staged (" output); --list beats --sweep-tree (lists, stages
     nothing, no sweep header). --list also ignores named paths and stages
     nothing, and a lone --no-gates with no paths exits 2 with the "no paths
     given" message.
  4. Sweep boundaries: --sweep-tree with nothing extra prints no
     "SWEEP AUTHORISED"/"SWEPT SET" header; it enumerates the EXTRA paths, not
     the named one; it bypasses the dirty-index refusal even when it sweeps
     nothing new (leaving the pre-staged path staged and warning about it);
     and its enumeration is capped at 50 with "   ... and N more" (52 extras
     -> 50 lines, staged 53).
  5. --allow-other-lanes with nothing outside prints no NOTE and adds nothing.
  6. --list classification: the header counts only lines whose status code is
     " M"/"M " (worktree or index modification) and "??" (untracked). Staged
     new ("A "), staged and unstaged deletions ("D "/" D "), renames ("R ") and
     a both-columns modification ("MM") are PRINTED but NOT COUNTED - measured:
     7 porcelain lines, header "modified: 2   untracked: 1"; an MM-only repo
     prints "modified: 0   untracked: 0". A clean repo prints 0/0 on one line
     after the base HEAD line. --list in a NON-repo reports 0/0 and exits 0
     (misleading; pinned as characterization), while --reset there exits 128.
  7. Malformed inputs: an empty string passes the existence guard (REPO/"" is
     the repo directory) and then fails at `git add` with rc 128 "empty string
     is not a valid pathspec"; a nonexistent path refuses rc 4; an absolute
     path outside the repo fails at `git add` rc 128 "is outside repository";
     an absolute path inside the repo is NOT normalized - it stages the
     relative path but emits the bogus directory warning on a clean index and
     refuses rc 3 listing the relative pre-staged path on a dirty index.
  8. Repo without commits: staging succeeds and prints an empty "base HEAD: ".
  9. Reset semantics: --reset unstages a staged deletion (index restored to
     HEAD) but does not restore the deleted file - worktree still missing,
     status " D d.py"; and a successful run never commits (HEAD unchanged,
     rev-list count unchanged) and leaves the working tree dirty.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "stage_for_review.py"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, timeout=60)


def _build_repo(tmp_path, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    for name, content in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _run(repo, *args):
    # Never inherit HYDROGENBOT_REPO: the tool resolves REPO from it, and the
    # tests must exercise the cwd contract instead.
    env = {k: v for k, v in os.environ.items() if k != "HYDROGENBOT_REPO"}
    return subprocess.run([sys.executable, str(TOOL), *args], cwd=str(repo),
                          capture_output=True, text=True, env=env, timeout=60)


def _staged(repo):
    return {l for l in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if l}


def _status_lines(stdout):
    """Lines the tool prints from `git status --porcelain` ("  XY path")."""
    codes = {"M ", " M", "D ", " D", "A ", "??", "R ", "MM", "RM", "AM"}
    return [l for l in stdout.splitlines() if len(l) > 4 and l[2:4] in codes]


# --- directory expansion ----------------------------------------------------


def test_directory_argument_expands_changed_files_and_warns_on_stderr(tmp_path):
    repo = _build_repo(tmp_path, {"dir/a.py": "1\n", "dir/b.py": "2\n", "keep.py": "3\n"})
    (repo / "dir/a.py").write_text("1 dirty\n")
    (repo / "dir/b.py").write_text("2 dirty\n")
    (repo / "keep.py").write_text("3 dirty\n")
    r = _run(repo, "dir", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"dir/a.py", "dir/b.py"}, _staged(repo)
    assert "staged (2)" in r.stdout
    assert "dir/a.py" in r.stdout and "dir/b.py" in r.stdout
    assert "WARNING: paths staged beyond the request (git resolved a directory):" in r.stderr
    assert "dir/a.py" in r.stderr and "dir/b.py" in r.stderr
    assert "keep.py" not in r.stderr
    # The tool never rewrites the working tree: the content is untouched and
    # the change is staged (in the index), not lost.
    assert (repo / "dir/a.py").read_text() == "1 dirty\n"
    assert "dir/a.py" in _git(repo, "diff", "--cached", "--name-only").stdout


def test_clean_directory_returns_5_and_stages_nothing(tmp_path):
    repo = _build_repo(tmp_path, {"dir/a.py": "1\n", "keep.py": "2\n"})
    r = _run(repo, "dir", "--no-gates")
    assert r.returncode == 5, r.stdout + r.stderr
    assert _staged(repo) == set()
    assert "staged (0)" in r.stdout
    assert "NOTHING STAGED: the requested paths have no staged change" in r.stderr


# --- leading dash / separator ----------------------------------------------


def test_leading_dash_path_without_separator_is_argparse_error(tmp_path):
    repo = _build_repo(tmp_path, {"-dash.py": "1\n"})
    (repo / "-dash.py").write_text("1 dirty\n")
    r = _run(repo, "-dash.py", "--no-gates")
    assert r.returncode == 2
    assert "unrecognized arguments: -dash.py" in r.stderr
    assert _staged(repo) == set()


def test_leading_dash_path_after_separator_is_staged(tmp_path):
    repo = _build_repo(tmp_path, {"-dash.py": "1\n"})
    (repo / "-dash.py").write_text("1 dirty\n")
    r = _run(repo, "--no-gates", "--", "-dash.py")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"-dash.py"}
    assert "staged (1)" in r.stdout
    assert r.stderr == ""  # exact set: no directory-expansion warning


def test_separator_makes_following_flags_into_paths(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    r = _run(repo, "--", "--no-gates")
    assert r.returncode == 4
    assert "REFUSING: --no-gates is neither a working-tree file nor tracked" in r.stderr
    assert _staged(repo) == set()


# --- flag precedence -------------------------------------------------------


def test_reset_beats_paths(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    (repo / "f1.py").write_text("2 dirty\n")
    _git(repo, "add", "f0.py")
    r = _run(repo, "--reset", "f0.py", "f1.py", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == set()
    assert "unstaged everything (rc=0)" in r.stdout
    assert "staged (" not in r.stdout


def test_reset_beats_list(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    (repo / "f1.py").write_text("2 dirty\n")
    _git(repo, "add", "f0.py")
    r = _run(repo, "--reset", "--list", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == set()
    assert "unstaged everything (rc=0)" in r.stdout
    assert "modified:" not in r.stdout


def test_list_beats_sweep_tree_and_stages_nothing(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    (repo / "f1.py").write_text("2 dirty\n")
    r = _run(repo, "--list", "--sweep-tree", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == set()
    assert "modified: 2   untracked: 0" in r.stdout
    assert "SWEEP AUTHORISED" not in r.stdout


def test_lone_no_gates_flag_without_paths_exits_2(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    r = _run(repo, "--no-gates")
    assert r.returncode == 2
    assert "no paths given; use -- to separate them from this tool's flags" in r.stderr
    assert _staged(repo) == set()


# --- sweep boundaries -------------------------------------------------------


def test_sweep_tree_with_nothing_extra_prints_no_sweep_header(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, "--sweep-tree", "f0.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py"}
    assert "SWEEP AUTHORISED" not in r.stdout
    assert "SWEPT SET" not in r.stdout


def test_sweep_tree_enumerates_extra_paths_not_the_named_one(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n", "f2.py": "3\n"})
    (repo / "f0.py").write_text("1 staged\n")
    _git(repo, "add", "f0.py")
    (repo / "f1.py").write_text("2 dirty\n")
    (repo / "f2.py").write_text("3 dirty\n")
    r = _run(repo, "--sweep-tree", "f1.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py", "f1.py", "f2.py"}
    assert "SWEEP AUTHORISED (rule 4a): 1 additional lane-owned paths would be included" in r.stdout
    assert "swept: f2.py" in r.stdout
    assert "swept: f1.py" not in r.stdout


def test_sweep_tree_bypasses_dirty_index_even_when_it_nothing_extra(tmp_path):
    # The sweep flag bypasses the dirty-index refusal (line 129's
    # `not args.sweep_tree`) even when it sweeps nothing new: the pre-staged
    # f0.py stays staged and is only reported by the beyond-request warning.
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 staged\n")
    _git(repo, "add", "f0.py")
    (repo / "f1.py").write_text("2 dirty\n")
    r = _run(repo, "--sweep-tree", "f1.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py", "f1.py"}
    assert "SWEPT SET" not in r.stdout
    assert "WARNING: paths staged beyond the request" in r.stderr


def test_sweep_tree_caps_enumeration_at_fifty(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    for i in range(52):
        (repo / ("u%02d.py" % i)).write_text("u%d\n" % i)
    r = _run(repo, "--sweep-tree", "f0.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SWEEP AUTHORISED (rule 4a): 52 additional lane-owned paths would be included" in r.stdout
    swept_lines = [l for l in r.stdout.splitlines() if l.strip().startswith("swept:")]
    assert len(swept_lines) == 50
    assert "   ... and 2 more" in r.stdout
    assert len(_staged(repo)) == 53  # named f0 + 52 swept


# --- allow-other-lanes with nothing outside ---------------------------------


def test_allow_other_lanes_with_nothing_extra_prints_no_note(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, "--allow-other-lanes", "f0.py", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == {"f0.py"}
    assert "OUTSIDE the named set" not in r.stdout


# --- --list classification ---------------------------------------------------


def test_list_counts_only_modified_and_untracked_not_deletions_renames_or_new(tmp_path):
    repo = _build_repo(tmp_path, {
        "mod1.py": "1\n", "mod2.py": "2\n", "del1.py": "3\n",
        "del2.py": "4\n", "old.py": "5\n",
    })
    (repo / "mod1.py").write_text("1 staged mod\n")
    _git(repo, "add", "mod1.py")
    (repo / "mod2.py").write_text("2 unstaged mod\n")
    os.unlink(repo / "del1.py")
    _git(repo, "add", "-A")
    os.unlink(repo / "del2.py")
    _git(repo, "mv", "old.py", "renamed.py")
    (repo / "new1.py").write_text("4 staged new\n")
    _git(repo, "add", "new1.py")
    (repo / "untracked.py").write_text("u\n")
    r = _run(repo, "--list")
    assert r.returncode == 0
    # 7 porcelain lines are printed, but the header counts only the two M lines
    # and the untracked one: A/D/R are printed and not counted.
    assert "modified: 2   untracked: 1" in r.stdout
    assert len(_status_lines(r.stdout)) == 7
    for name in ("del1.py", "del2.py", "mod1.py", "mod2.py",
                 "new1.py", "renamed.py", "untracked.py"):
        assert name in r.stdout


def test_list_does_not_count_a_both_columns_modified_file(tmp_path):
    repo = _build_repo(tmp_path, {"both.py": "1\n"})
    (repo / "both.py").write_text("1 staged\n")
    _git(repo, "add", "both.py")
    (repo / "both.py").write_text("1 staged + worktree\n")
    r = _run(repo, "--list")
    assert r.returncode == 0
    assert "modified: 0   untracked: 0" in r.stdout
    assert "MM both.py" in r.stdout


def test_list_clean_repo_prints_zero_zero(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    r = _run(repo, "--list")
    assert r.returncode == 0
    assert "modified: 0   untracked: 0" in r.stdout
    assert len(r.stdout.splitlines()) == 2  # base HEAD line + header only


def test_list_ignores_named_paths_and_stages_nothing(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, "--list", "f0.py", "--no-gates")
    assert r.returncode == 0
    assert _staged(repo) == set()
    assert "modified: 1   untracked: 0" in r.stdout
    assert "f0.py" in r.stdout


def test_non_repo_list_reports_clean_and_reset_fails(tmp_path):
    # Characterization: --list has no repo check and prints 0/0 in a non-repo;
    # --reset propagates git's rc 128.
    r = _run(tmp_path, "--list")
    assert r.returncode == 0
    assert "modified: 0   untracked: 0" in r.stdout
    r = _run(tmp_path, "--reset")
    assert r.returncode == 128
    assert "unstaged everything (rc=128)" in r.stdout


# --- malformed inputs --------------------------------------------------------


def test_empty_string_path_passes_guard_and_fails_at_git_add_128(tmp_path):
    # The guard treats REPO/"" (the repo directory) as existing, so the empty
    # string reaches `git add -- ""`, which fails with git's rc 128.
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    r = _run(repo, "", "--no-gates")
    assert r.returncode == 128
    assert "git add failed: fatal: empty string is not a valid pathspec" in r.stderr
    assert _staged(repo) == set()


def test_nonexistent_path_refuses_4(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    r = _run(repo, "nosuchdir", "--no-gates")
    assert r.returncode == 4
    assert "REFUSING: nosuchdir is neither a working-tree file nor tracked" in r.stderr
    assert _staged(repo) == set()


def test_absolute_path_outside_repo_fails_at_git_add_128(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    outside = tmp_path / "outside.py"
    outside.write_text("x\n")
    r = _run(repo, str(outside), "--no-gates")
    assert r.returncode == 128
    assert "is outside repository" in r.stderr
    assert _staged(repo) == set()


def test_absolute_path_inside_repo_is_not_normalized_and_warns(tmp_path):
    # No path normalization: the relative staged path is not in `wanted`, so
    # the beyond-request warning fires even for a single absolute file.
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, str(repo / "f0.py"), "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py"}  # git reports the relative path
    assert "WARNING: paths staged beyond the request (git resolved a directory):" in r.stderr
    assert "f0.py" in r.stderr


def test_absolute_path_inside_repo_with_dirty_index_refuses_3(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n", "f1.py": "2\n"})
    (repo / "f0.py").write_text("1 dirty\n")
    (repo / "f1.py").write_text("2 dirty\n")
    _git(repo, "add", "f1.py")
    r = _run(repo, str(repo / "f0.py"), "--no-gates")
    assert r.returncode == 3
    assert "REFUSING: the index already holds paths outside the requested set:" in r.stderr
    assert "staged-but-not-requested: f1.py" in r.stderr
    assert _staged(repo) == {"f1.py"}


# --- unborn HEAD and reset semantics -----------------------------------------


def test_repo_without_commits_stages_and_prints_empty_base(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, "f0.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _staged(repo) == {"f0.py"}
    assert r.stdout.splitlines()[0] == "base HEAD: "


def test_reset_unsages_deletion_but_leaves_the_file_deleted(tmp_path):
    repo = _build_repo(tmp_path, {"d.py": "1\n"})
    os.unlink(repo / "d.py")
    _git(repo, "add", "-A")
    assert _git(repo, "status", "--porcelain", "--", "d.py").stdout == "D  d.py\n"
    r = _run(repo, "--reset")
    assert r.returncode == 0, r.stdout + r.stderr
    # The index is restored to HEAD, but the working tree still lacks the file.
    assert _git(repo, "ls-files", "--", "d.py").stdout.split() == ["d.py"]
    assert not (repo / "d.py").exists()
    assert _git(repo, "status", "--porcelain", "--", "d.py").stdout == " D d.py\n"


def test_successful_run_never_commits_and_leaves_worktree_content_intact(tmp_path):
    repo = _build_repo(tmp_path, {"f0.py": "1\n"})
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "f0.py").write_text("1 dirty\n")
    r = _run(repo, "f0.py", "--no-gates")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    # The tool never rewrites the working tree: the content is untouched and
    # the change is staged in the index, not lost.
    assert (repo / "f0.py").read_text() == "1 dirty\n"
    assert _git(repo, "diff", "--cached", "--name-only").stdout.split() == ["f0.py"]