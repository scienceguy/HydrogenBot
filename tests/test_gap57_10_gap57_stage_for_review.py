"""Tests for tools/stage_for_review.py (GAP57-10).

Verifies stage_for_review: explicit-path staging guards, pure tmp fixtures.
Target scope: tools/stage_for_review.py.

Pure fixtures, no live network/keys/services.
"""
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import stage_for_review as sfr


# ---------------------------------------------------------------------------
# Fixtures: fake git subprocess results
# ---------------------------------------------------------------------------

class FakeResult:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _fake_git(*args):
    """Return a FakeResult based on the git subcommand."""
    cmd = args[0] if args else ""
    if cmd == "rev-parse":
        return FakeResult("abc123\n", "", 0)
    if cmd == "diff":
        if "--cached" in args and "--name-only" in args:
            return FakeResult("", "", 0)
        return FakeResult("diff content here\n", "", 0)
    if cmd == "status":
        return FakeResult("", "", 0)
    if cmd == "reset":
        return FakeResult("", "", 0)
    if cmd == "add":
        return FakeResult("", "", 0)
    if cmd == "ls-files":
        return FakeResult("", "", 0)
    return FakeResult("", "", 0)


# ---------------------------------------------------------------------------
# _staged_paths tests
# ---------------------------------------------------------------------------

class TestStagedPaths:
    def test_staged_paths_empty(self):
        with patch.object(sfr, "_git", return_value=FakeResult("", "", 0)):
            result = sfr._staged_paths()
            assert result == []

    def test_staged_paths_with_files(self):
        with patch.object(sfr, "_git", return_value=FakeResult("a.py\nb.py\n", "", 0)):
            result = sfr._staged_paths()
            assert result == ["a.py", "b.py"]

    def test_staged_paths_skips_blank_lines(self):
        with patch.object(sfr, "_git", return_value=FakeResult("a.py\n\nb.py\n\n", "", 0)):
            result = sfr._staged_paths()
            assert result == ["a.py", "b.py"]


# ---------------------------------------------------------------------------
# main --list tests
# ---------------------------------------------------------------------------

class TestMainList:
    def test_list_prints_counts(self, capsys):
        status_out = " M modified.py\n?? untracked.py\n M another.py\n"
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult(status_out, "", 0),  # status
        ]):
            rc = sfr.main(["--list"])
        assert rc == 0
        captured = capsys.readouterr()
        assert "modified: 2   untracked: 1" in captured.out


# ---------------------------------------------------------------------------
# main --reset tests
# ---------------------------------------------------------------------------

class TestMainReset:
    def test_reset_unstages(self, capsys):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("", "", 0),           # reset
        ]):
            rc = sfr.main(["--reset"])
        assert rc == 0


# ---------------------------------------------------------------------------
# main no paths error tests
# ---------------------------------------------------------------------------

class TestMainNoPaths:
    def test_no_paths_returns_2(self):
        with patch.object(sfr, "_git", return_value=FakeResult("abc123\n", "", 0)):
            rc = sfr.main([])
        assert rc == 2

    def test_no_paths_prints_stderr(self, capsys):
        with patch.object(sfr, "_git", return_value=FakeResult("abc123\n", "", 0)):
            rc = sfr.main([])
        captured = capsys.readouterr()
        assert "no paths given" in captured.err


# ---------------------------------------------------------------------------
# main dirty-index refusal tests
# ---------------------------------------------------------------------------

class TestMainDirtyIndex:
    def test_dirty_index_refused_rc_3(self):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("other.py\n", "", 0), # staged paths (dirty index)
        ]):
            rc = sfr.main(["my_path.py"])
        assert rc == 3

    def test_dirty_index_subset_of_wanted_ok(self):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("my_path.py\n", "", 0), # staged paths (clean, = wanted)
            FakeResult("", "", 0),           # ls-files -> tracked
            FakeResult("", "", 0),           # add
            FakeResult("my_path.py\n", "", 0), # staged after add
            FakeResult("diff content\n", "", 0), # diff --cached
        ]), patch("pathlib.Path.exists", return_value=True):
            rc = sfr.main(["my_path.py", "--no-gates"])
        assert rc == 0

    def test_dirty_index_refusal_message(self, capsys):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("other.py\n", "", 0), # staged paths (dirty index)
        ]):
            rc = sfr.main(["my_path.py"])
        captured = capsys.readouterr()
        assert "REFUSING" in captured.err
        assert "staged-but-not-requested" in captured.err


# ---------------------------------------------------------------------------
# main path-not-found refusal tests
# ---------------------------------------------------------------------------

class TestMainPathNotFound:
    def test_untracked_path_refused_rc_4(self):
        # ls-files returns empty -> path not tracked and not on disk
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("", "", 0),           # staged paths (clean index)
            FakeResult("", "", 0),           # ls-files -> not tracked
        ]), patch("pathlib.Path.exists", return_value=False):
            rc = sfr.main(["nonexistent.py"])
        assert rc == 4

    def test_nonexistent_path_prints_refusal(self, capsys):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("", "", 0),           # staged paths
            FakeResult("", "", 0),           # ls-files
        ]), patch("pathlib.Path.exists", return_value=False):
            rc = sfr.main(["nonexistent.py"])
        captured = capsys.readouterr()
        assert "REFUSING" in captured.err
        assert "neither a working-tree file nor tracked" in captured.err


# ---------------------------------------------------------------------------
# main nothing-staged refusal tests
# ---------------------------------------------------------------------------

class TestMainNothingStaged:
    def test_nothing_staged_rc_5(self):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("", "", 0),           # staged paths (clean index)
            FakeResult("", "", 0),           # ls-files
            FakeResult("", "", 0),           # add
            FakeResult("", "", 0),           # staged after add -> empty diff
            FakeResult("diff content\n", "", 0), # diff --cached (unreachable)
        ]), patch("pathlib.Path.exists", return_value=True):
            rc = sfr.main(["my_path.py"])
        assert rc == 5


# ---------------------------------------------------------------------------
# main no-gates path tests
# ---------------------------------------------------------------------------

class TestMainNoGates:
    def test_no_gates_returns_0(self, tmp_path, monkeypatch):
        with patch.object(sfr, "_git", side_effect=[
            FakeResult("abc123\n", "", 0),   # rev-parse
            FakeResult("", "", 0),           # staged paths (clean index)
            FakeResult("", "", 0),           # ls-files
            FakeResult("", "", 0),           # add
            FakeResult("my_path.py\n", "", 0), # staged after add
            FakeResult("diff content\n", "", 0), # diff --cached
        ]), patch("pathlib.Path.exists", return_value=True):
            rc = sfr.main(["my_path.py", "--no-gates"])
        assert rc == 0


# ---------------------------------------------------------------------------
# REPO constant test
# ---------------------------------------------------------------------------

class TestRepoConstant:
    def test_repo_is_path(self):
        assert isinstance(sfr.REPO, Path)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
