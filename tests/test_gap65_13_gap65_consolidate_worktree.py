#!/usr/bin/env python3
"""Tests for tools/consolidate_worktree.py (GAP65-13).

Focus: worktree_state() - not yet directly unit-tested by any existing test.
Also covers _sha256_file(), _sha256_text(), package() with explicit paths,
and main() CLI behavior. DRY only: pure/mocked fixtures, no live
network/keys/services, no destructive git commands.
"""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import consolidate_worktree as cw  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _git(*args, cwd=None):
    return subprocess.run(["git"] + list(args), cwd=cwd,
                          capture_output=True, text=True, check=True)


def _make_repo(tmp_path):
    """Create a repo with one committed file."""
    repo = tmp_path / "repo"
    _git("init", "-q", str(repo), cwd=str(tmp_path))
    _git("-C", str(repo), "config", "user.email", "t@t", cwd=str(tmp_path))
    _git("-C", str(repo), "config", "user.name", "t", cwd=str(tmp_path))
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git("-C", str(repo), "add", "-A", cwd=str(tmp_path))
    _git("-C", str(repo), "commit", "-q", "-m", "base", cwd=str(tmp_path))
    return repo


def _dirty_count(repo: Path) -> int:
    out = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo),
                         capture_output=True, text=True, check=True)
    return len([l for l in out.stdout.splitlines() if l.strip()])


# ---------------------------------------------------------------------------
# worktree_state (the public symbol not yet referenced by tests)
# ---------------------------------------------------------------------------


class TestWorktreeState:
    def test_head_and_remote_and_equality(self, tmp_path):
        repo = _make_repo(tmp_path)
        st = cw.worktree_state(repo)
        assert st["head"] != ""
        assert st["remote"] == ""
        assert st["equals_origin_main"] is False
        assert st["modified"] == []
        assert st["untracked"] == []
        assert st["dirty"] == 0

    def test_modified_file_is_reported(self, tmp_path):
        repo = _make_repo(tmp_path)
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        st = cw.worktree_state(repo)
        assert "a.py" in st["modified"]
        assert st["dirty"] == 1

    def test_untracked_file_is_reported(self, tmp_path):
        repo = _make_repo(tmp_path)
        (repo / "b.py").write_text("y = 9\n", encoding="utf-8")
        st = cw.worktree_state(repo)
        assert "b.py" in st["untracked"]
        assert st["dirty"] == 1

    def test_both_modified_and_untracked(self, tmp_path):
        repo = _make_repo(tmp_path)
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "c.py").write_text("z = 3\n", encoding="utf-8")
        st = cw.worktree_state(repo)
        assert set(st["modified"]) == {"a.py"}
        assert set(st["untracked"]) == {"c.py"}
        assert st["dirty"] == 2

    def test_equals_origin_main_false_without_remote(self, tmp_path):
        repo = _make_repo(tmp_path)
        st = cw.worktree_state(repo)
        assert st["remote"] == ""
        assert st["equals_origin_main"] is False


# ---------------------------------------------------------------------------
# _sha256_file / _sha256_text
# ---------------------------------------------------------------------------


class TestHashHelpers:
    def test_sha256_file_matches_known(self, tmp_path):
        p = tmp_path / "f.txt"
        p.write_text("hello\n", encoding="utf-8")
        expected = hashlib.sha256(b"hello\n").hexdigest()
        assert cw._sha256_file(p) == expected

    def test_sha256_file_empty(self, tmp_path):
        p = tmp_path / "empty.txt"
        p.write_text("", encoding="utf-8")
        expected = hashlib.sha256(b"").hexdigest()
        assert cw._sha256_file(p) == expected

    def test_sha256_text(self):
        assert cw._sha256_text("abc") == hashlib.sha256(b"abc").hexdigest()
        assert cw._sha256_text("") == hashlib.sha256(b"").hexdigest()


# ---------------------------------------------------------------------------
# package with explicit paths
# ---------------------------------------------------------------------------


class TestPackageExplicitPaths:
    def test_explicit_paths_only_those_paths(self, tmp_path):
        repo = _make_repo(tmp_path)
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        # untracked files are always included regardless of paths filter
        r = cw.package(repo, tmp_path / "pkg", ["a.py"])
        states = {rel: st for rel, st, _ in r["rows"]}
        assert states["a.py"] == "MODIFIED", states

    def test_missing_path_named_not_skipped(self, tmp_path):
        repo = _make_repo(tmp_path)
        r = cw.package(repo, tmp_path / "pkg", ["a.py", "gone.py"])
        states = {rel: st for rel, st, _ in r["rows"]}
        assert states["gone.py"] == "MISSING_OR_NOT_A_FILE", states
        assert states["a.py"] == "UNCHANGED_IN_WORKTREE", states


# ---------------------------------------------------------------------------
# main CLI
# ---------------------------------------------------------------------------


class TestMainCLI:
    def test_main_returns_zero_and_prints_summary(self, tmp_path, capsys):
        repo = _make_repo(tmp_path)
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        out = cw.main([str(repo), "a.py", "--dest", str(tmp_path / "out")])
        assert out == 0
        captured = capsys.readouterr()
        assert "Worktree:" in captured.out
        assert "aggregate sha256:" in captured.out


# ---------------------------------------------------------------------------
# Read-only: package does not mutate either tree
# ---------------------------------------------------------------------------


class TestReadOnly:
    def test_package_does_not_mutate_worktree(self, tmp_path):
        repo = _make_repo(tmp_path)
        # Make dirty so package() creates the dest directory
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        before = _dirty_count(repo)
        r = cw.package(repo, tmp_path / "pkg", None)
        after = _dirty_count(repo)
        assert after == before
        assert r["aggregate_sha256"] != ""


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
