#!/usr/bin/env python3
"""GAP105-21 (second pass): scripts/worktree_lifecycle.py edge coverage.

Existing primary-surface coverage is tests/test_gap11_16.py (coarse: a real
ensure_disk_headroom call, one mocked prepare, one mocked cleanup, plus source
scans). This file fills only the edges that suite leaves open:

Filled gaps vs tests/test_gap11_16.py
  * _run_git argv construction and check semantics: check=True raises
    CalledProcessError on nonzero, check=False returns the CompletedProcess;
    the exact argv (git -C REPO_DIR <args>) and capture flags.
  * ensure_disk_headroom boundaries: free == MIN_FREE_BYTES is True, one byte
    below is False, one side low triggers prune+GC, the recheck recovers,
    still-low after prune is False, WT_ROOT is created when missing, and prune
    failures do not abort the recheck.
  * prepare_lane_worktree: agent normalization (whitespace/case), custom
    base_branch, existing worktree cleanup-before-add with delete_branch=False,
    and the symlink skip matrix (real dst dir, broken symlink dst, existing
    symlink dst, missing src) - the old test mocked os.symlink and asserted
    creation only.
  * cleanup_lane_worktree: exact argv (worktree remove --force / prune /
    branch -d), delete_branch True vs False, branch failure with check=False
    not raising, nonexistent worktree still prunes and does not remove, agent
    normalization, and symlink-unlink-before-remove ordering.

Gaps observed (documented, deliberately NOT asserted as correct):
  * agent is only strip().lower(): "" or whitespace-only yields wt_path ==
    WT_ROOT and branch "lane/" with no validation.
  * ensure_disk_headroom does not catch OSError from shutil.disk_usage, so an
    unmount/permission error propagates instead of a clean False/RuntimeError.
Neither is exercised with a real filesystem write here.

DRY-only: pure/mocked fixtures, no real git, no network/keys/services.
"""
from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import worktree_lifecycle as wl  # noqa: E402


class _Usage:
    def __init__(self, free: int):
        self.free = free


def _fake_git(*, remove=True, fail_branch=False):
    calls = []

    def run(*args, check=True):
        calls.append((args, check))
        if args[0:2] == ("worktree", "add"):
            Path(args[4]).mkdir(parents=True, exist_ok=True)
        elif args[0:2] == ("worktree", "remove") and remove:
            shutil.rmtree(Path(args[3]), ignore_errors=True)
        elif args[0:2] == ("branch", "-d") and fail_branch:
            return subprocess.CompletedProcess(args, 1, "", "branch not fully merged")
        return subprocess.CompletedProcess(args, 0, "", "")

    run.calls = calls
    return run


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()
    for folder in wl.SHARED_DIRS:
        (repo / folder).mkdir()
    monkeypatch.setattr(wl, "REPO_DIR", repo)
    monkeypatch.setattr(wl, "WT_ROOT", wt_root)
    monkeypatch.setattr(wl, "ensure_disk_headroom", lambda: True)
    return repo, wt_root


# ---------------------------------------------------------------------------
# config defaults and signatures
# ---------------------------------------------------------------------------

def test_config_defaults_and_signatures():
    assert wl.MIN_FREE_BYTES == 2 * 1024 ** 3
    assert wl.SHARED_DIRS == ("venv", ".venv", "node_modules", "data", "logs")
    assert wl.REPO_DIR == Path("/opt/HydrogenBot")
    assert wl.WT_ROOT == Path("/tmp/hb-worktrees")
    p = inspect.signature(wl.prepare_lane_worktree).parameters
    assert p["base_branch"].default == "main"
    assert p["agent"].default is inspect.Parameter.empty
    c = inspect.signature(wl.cleanup_lane_worktree).parameters
    assert c["delete_branch"].default is False


# ---------------------------------------------------------------------------
# ensure_disk_headroom boundaries
# ---------------------------------------------------------------------------

def test_ensure_disk_headroom_exact_boundary_is_true(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    frees = iter([_Usage(wl.MIN_FREE_BYTES), _Usage(wl.MIN_FREE_BYTES)])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))
    calls = []
    monkeypatch.setattr(wl, "_run_git",
                        lambda *a, check=True: calls.append((a, check)))
    assert wl.ensure_disk_headroom() is True
    assert calls == []


def test_ensure_disk_headroom_one_byte_below_false_and_prunes(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    low = _Usage(wl.MIN_FREE_BYTES - 1)
    frees = iter([low, low, low, low])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))
    calls = []
    monkeypatch.setattr(wl, "_run_git",
                        lambda *a, check=True: calls.append((a, check)))
    assert wl.ensure_disk_headroom() is False
    assert calls == [(("worktree", "prune"), False),
                     (("gc", "--prune=now", "--quiet"), False)]


def test_ensure_disk_headroom_prune_recovers(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    low, high = _Usage(0), _Usage(wl.MIN_FREE_BYTES)
    frees = iter([low, low, high, high])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))
    calls = []
    monkeypatch.setattr(wl, "_run_git",
                        lambda *a, check=True: calls.append((a, check)))
    assert wl.ensure_disk_headroom() is True
    assert ("worktree", "prune") in [c[0] for c in calls]


def test_ensure_disk_headroom_one_side_low_triggers_prune(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    high, low = _Usage(wl.MIN_FREE_BYTES), _Usage(0)
    frees = iter([high, low, high, high])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))
    calls = []
    monkeypatch.setattr(wl, "_run_git",
                        lambda *a, check=True: calls.append((a, check)))
    assert wl.ensure_disk_headroom() is True
    assert ("worktree", "prune") in [c[0] for c in calls]


def test_ensure_disk_headroom_creates_wt_root_when_missing(tmp_path, monkeypatch):
    wt = tmp_path / "new" / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    frees = iter([_Usage(wl.MIN_FREE_BYTES), _Usage(wl.MIN_FREE_BYTES)])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))
    monkeypatch.setattr(wl, "_run_git",
                        lambda *a, check=True: pytest.fail("prune should not run"))
    assert wl.ensure_disk_headroom() is True
    assert wt.is_dir()


def test_ensure_disk_headroom_prune_failure_still_rechecks(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    monkeypatch.setattr(wl, "WT_ROOT", wt)
    low, high = _Usage(0), _Usage(wl.MIN_FREE_BYTES)
    frees = iter([low, low, high, high])
    monkeypatch.setattr(wl.shutil, "disk_usage", lambda p: next(frees))

    def run(*args, check=True):
        return subprocess.CompletedProcess(args, 128, "", "prune failed")

    monkeypatch.setattr(wl, "_run_git", run)
    assert wl.ensure_disk_headroom() is True


# ---------------------------------------------------------------------------
# _run_git argv and check semantics
# ---------------------------------------------------------------------------

def test_run_git_argv_and_check_flags(monkeypatch):
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(wl.subprocess, "run", fake_run)
    wl._run_git("status", "--porcelain")
    assert captured["args"] == ["git", "-C", str(wl.REPO_DIR), "status", "--porcelain"]
    assert captured["kwargs"] == {"capture_output": True, "text": True, "check": True}

    captured.clear()
    wl._run_git("worktree", "prune", check=False)
    assert captured["kwargs"]["check"] is False


def test_run_git_check_true_raises_and_false_returns(monkeypatch):
    def fake_run(args, **kwargs):
        cp = subprocess.CompletedProcess(args, 128, "", "boom")
        if kwargs.get("check") and cp.returncode != 0:
            raise subprocess.CalledProcessError(cp.returncode, args, cp.stdout, cp.stderr)
        return cp

    monkeypatch.setattr(wl.subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        wl._run_git("branch", "-d", "lane/x")
    done = wl._run_git("branch", "-D", "lane/x", check=False)
    assert done.returncode == 128


# ---------------------------------------------------------------------------
# prepare_lane_worktree edges
# ---------------------------------------------------------------------------

def test_prepare_lane_worktree_normalizes_agent_and_default_branch(env, monkeypatch):
    repo, wt_root = env
    run = _fake_git()
    monkeypatch.setattr(wl, "_run_git", run)
    p = wl.prepare_lane_worktree("  ALPHA  ")
    assert p == wt_root / "alpha"
    assert run.calls[0] == (("worktree", "add", "-B", "lane/alpha",
                            str(p), "main"), True)
    for folder in wl.SHARED_DIRS:
        assert (p / folder).is_symlink()
        assert os.path.realpath(p / folder) == os.path.realpath(repo / folder)


def test_prepare_lane_worktree_custom_base_branch(env, monkeypatch):
    _, wt_root = env
    run = _fake_git()
    monkeypatch.setattr(wl, "_run_git", run)
    p = wl.prepare_lane_worktree("beta", base_branch="release/1")
    assert run.calls[0][0][:5] == ("worktree", "add", "-B", "lane/beta", str(p))
    assert run.calls[0][0][5] == "release/1"


def test_prepare_lane_worktree_existing_path_cleans_before_add(env, monkeypatch):
    _, wt_root = env
    wt = wt_root / "alpha"
    wt.mkdir()
    (wt / "junk").write_text("x")
    cleaned = []

    def fake_cleanup(agent, delete_branch=False):
        cleaned.append((agent, delete_branch))

    monkeypatch.setattr(wl, "cleanup_lane_worktree", fake_cleanup)
    run = _fake_git()
    monkeypatch.setattr(wl, "_run_git", run)
    p = wl.prepare_lane_worktree("Alpha")
    assert cleaned == [("alpha", False)]
    assert run.calls[0][0] == ("worktree", "add", "-B", "lane/alpha",
                              str(wt), "main")
    assert (p / "data").is_symlink()


def test_prepare_lane_worktree_symlink_skip_matrix(env, monkeypatch):
    repo, wt_root = env
    wt = wt_root / "alpha"
    wt.mkdir()
    (wt / "venv").mkdir()                            # real dst dir -> skip
    broken_target = wt / "gone"
    os.symlink(broken_target, wt / ".venv")           # broken dst -> skip
    os.symlink(repo / "data", wt / "node_modules")    # symlink dst -> skip
    (repo / ".venv").rmdir()                         # missing src
    (repo / "logs").rmdir()                          # missing src
    monkeypatch.setattr(wl, "cleanup_lane_worktree", lambda *a, **k: None)
    run = _fake_git()
    monkeypatch.setattr(wl, "_run_git", run)
    p = wl.prepare_lane_worktree("alpha")
    assert (wt / "venv").is_dir() and not (wt / "venv").is_symlink()
    assert os.readlink(wt / ".venv") == str(broken_target)
    assert (wt / "node_modules").is_symlink()
    assert os.readlink(wt / "node_modules") == str(repo / "data")
    assert not (wt / "logs").exists() and not (wt / "logs").is_symlink()
    assert (wt / "data").is_symlink()


def test_prepare_lane_worktree_insufficient_disk_raises_before_git(env, monkeypatch):
    monkeypatch.setattr(wl, "ensure_disk_headroom", lambda: False)
    run = _fake_git()
    monkeypatch.setattr(wl, "_run_git", run)
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        wl.prepare_lane_worktree("Alpha")
    assert run.calls == []


# ---------------------------------------------------------------------------
# cleanup_lane_worktree edges
# ---------------------------------------------------------------------------

def test_cleanup_lane_worktree_exact_argv_and_symlink_unlink(env, monkeypatch):
    repo, wt_root = env
    wt = wt_root / "alpha"
    wt.mkdir()
    os.symlink(repo / "venv", wt / "venv")
    (wt / "keep.txt").write_text("x")
    calls = []

    def run(*args, check=True):
        calls.append((args, check))
        if args[:2] == ["worktree", "remove"]:
            assert not os.path.islink(wt / "venv")  # unlinked before removal
            shutil.rmtree(wt, ignore_errors=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(wl, "_run_git", run)
    wl.cleanup_lane_worktree("  ALPHA  ", delete_branch=False)
    assert ("worktree", "remove", "--force", str(wt)) in [c[0] for c in calls]
    assert ("worktree", "prune") in [c[0] for c in calls]
    assert not any(c[0][:2] == ["branch", "-d"] for c in calls)
    assert all(c[1] is False for c in calls)
    assert not wt.exists()


def test_cleanup_lane_worktree_delete_branch_true_calls_branch_d(env, monkeypatch):
    _, wt_root = env
    wt = wt_root / "beta"
    wt.mkdir()
    calls = []

    def run(*args, check=True):
        calls.append((args, check))
        if args[:2] == ["worktree", "remove"]:
            shutil.rmtree(wt, ignore_errors=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(wl, "_run_git", run)
    wl.cleanup_lane_worktree("beta", delete_branch=True)
    assert ("branch", "-d", "lane/beta") in [c[0] for c in calls]
    assert all(c[1] is False for c in calls if c[0][:2] == ["branch", "-d"])


def test_cleanup_lane_worktree_branch_failure_does_not_raise(env, monkeypatch):
    _, wt_root = env
    wt = wt_root / "gamma"
    wt.mkdir()
    run = _fake_git(remove=True, fail_branch=True)
    monkeypatch.setattr(wl, "_run_git", run)
    wl.cleanup_lane_worktree("gamma", delete_branch=True)  # must not raise
    assert any(c[0] == ("branch", "-d", "lane/gamma") for c in run.calls)


def test_cleanup_lane_worktree_nonexistent_still_prunes(env, monkeypatch):
    _, wt_root = env
    calls = []

    def run(*args, check=True):
        calls.append((args, check))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(wl, "_run_git", run)
    wl.cleanup_lane_worktree("delta", delete_branch=False)
    assert ("worktree", "prune") in [c[0] for c in calls]
    assert not any(c[0][:2] == ["worktree", "remove"] for c in calls)
    assert not any(c[0][:2] == ["branch", "-d"] for c in calls)


def test_cleanup_lane_worktree_normalizes_agent(env, monkeypatch):
    _, wt_root = env
    wt = wt_root / "epsilon"
    wt.mkdir()
    calls = []

    def run(*args, check=True):
        calls.append((args, check))
        if args[:2] == ["worktree", "remove"]:
            shutil.rmtree(wt, ignore_errors=True)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(wl, "_run_git", run)
    wl.cleanup_lane_worktree("  EPSILON  ", delete_branch=False)
    assert ("worktree", "remove", "--force", str(wt)) in [c[0] for c in calls]
    assert not any(c[0][:2] == ["branch", "-d"] for c in calls)