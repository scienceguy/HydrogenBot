#!/usr/bin/env python3
"""GAP57-10: Unit tests for tools/stage_for_review.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover explicit-path staging guards,
pure tmp fixtures, and the main() flow.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import stage_for_review as sfr  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_repo_defaults_to_cwd(self):
        assert sfr.REPO == Path(os.getcwd())

    def test_gates_tuple(self):
        assert sfr.GATES == (
            "scripts/verify_source.py",
            "scripts/verify_compiles.py",
            "scripts/verify_undefined.py",
        )


# =====================================================================
# _git (supporting)
# =====================================================================

class TestGit:
    def test_runs_git_command(self):
        with patch.object(sfr.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                ["git", "diff"], 0, "output\n", ""
            )
            result = sfr._git("diff", "--cached", "--name-only")
            assert result.returncode == 0
            mock_run.assert_called_once_with(
                ["git", "diff", "--cached", "--name-only"],
                cwd=str(sfr.REPO),
                capture_output=True,
                text=True,
            )

    def test_captures_output(self):
        with patch.object(sfr.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                ["git", "status"], 0, "stdout text\n", "stderr text\n"
            )
            result = sfr._git("status")
            assert result.stdout == "stdout text\n"
            assert result.stderr == "stderr text\n"


# =====================================================================
# _staged_paths (supporting)
# =====================================================================

class TestStagedPaths:
    def test_returns_staged_files(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value.stdout = "file1.py\nfile2.py\n"
            result = sfr._staged_paths()
            assert result == ["file1.py", "file2.py"]

    def test_skips_empty_lines(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value.stdout = "file1.py\n\nfile2.py\n\n"
            result = sfr._staged_paths()
            assert result == ["file1.py", "file2.py"]

    def test_empty(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value.stdout = ""
            result = sfr._staged_paths()
            assert result == []


# =====================================================================
# main() - --reset
# =====================================================================

class TestMainReset:
    def test_reset_unstages_everything(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value = subprocess.CompletedProcess(
                ["git", "reset"], 0, "", ""
            )
            result = sfr.main(["--reset"])
            assert result == 0
            mock_git.assert_called_with("reset", "--", ".")


# =====================================================================
# main() - --list
# =====================================================================

class TestMainList:
    def test_list_shows_modified_and_untracked(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value.stdout = " M file1.py\nM  file2.py\n?? new_file.py\n"
            with patch("builtins.print") as mock_print:
                result = sfr.main(["--list"])
            assert result == 0
            printed = " ".join(str(a) for args, _ in mock_print.call_args_list for a in args)
            assert "modified: 2" in printed
            assert "untracked: 1" in printed

    def test_list_empty(self):
        with patch.object(sfr, "_git") as mock_git:
            mock_git.return_value.stdout = ""
            with patch("builtins.print") as mock_print:
                result = sfr.main(["--list"])
            assert result == 0
            printed = " ".join(str(a) for args, _ in mock_print.call_args_list for a in args)
            assert "modified: 0" in printed
            assert "untracked: 0" in printed


# =====================================================================
# main() - no paths
# =====================================================================

class TestMainNoPaths:
    def test_no_paths_returns_2(self):
        result = sfr.main([])
        assert result == 2


# =====================================================================
# Helper: build a mock_run side_effect list
# =====================================================================

def _mock_run_sequence(*outputs):
    """Build a side_effect list from CompletedProcess outputs."""
    return [subprocess.CompletedProcess(["git", "cmd"], 0, out, "") for out in outputs]


# =====================================================================
# main() - stage named paths
# =====================================================================

class TestMainStagePaths:
    def test_stage_named_path_success(self):
        outputs = [
            "abc123\n",           # rev-parse HEAD
            "",                    # diff --cached --name-only (nothing already staged)
            "tests/foo.py\n",     # ls-files -- tests/foo.py (tracked)
            "",                    # git add (success)
            "tests/foo.py\n",     # diff --cached --name-only (staged paths)
            "diff content\n",     # diff --cached (the actual diff)
            "abc123def\n",        # sha256sum
            "stat line\n",        # diff --cached --stat
            "tests/verify_source.py: clean\n",      # gate 1
            "tests/verify_compiles.py: parses\n",   # gate 2
            "tests/verify_undefined.py: no undefined names\n",  # gate 3
            "",                    # verify_operators.py (clean)
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py"])
        assert result == 0

    def test_nonexistent_path_returns_4(self):
        outputs = [
            "abc123\n",           # rev-parse HEAD
            "",                    # diff --cached --name-only (nothing already staged)
            "",                    # ls-files -- nonexistent.py (not tracked)
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["nonexistent.py"])
        assert result == 4

    def test_already_staged_outside_requested_returns_3(self):
        outputs = [
            "abc123\n",           # rev-parse HEAD
            "other_file.py\n",    # diff --cached --name-only (already staged)
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py"])
        assert result == 3

    def test_nothing_staged_returns_5(self):
        outputs = [
            "abc123\n",           # rev-parse HEAD
            "",                    # diff --cached --name-only (nothing already staged)
            "tests/foo.py\n",     # ls-files -- tests/foo.py (tracked)
            "",                    # git add (success)
            "tests/foo.py\n",     # diff --cached --name-only (staged paths)
            "",                    # diff --cached (empty - no change)
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py"])
        assert result == 5


# =====================================================================
# main() - gates
# =====================================================================

class TestMainGates:
    def test_gates_clean_returns_0(self):
        outputs = [
            "abc123\n",           # rev-parse HEAD
            "",                    # diff --cached --name-only
            "tests/foo.py\n",     # ls-files
            "",                    # git add
            "tests/foo.py\n",     # diff --cached --name-only
            "diff\n",              # diff --cached
            "abc\n",               # sha256sum
            "stat\n",              # diff --cached --stat
            "tests/verify_source.py: clean\n",           # gate 1
            "tests/verify_compiles.py: parses\n",    # gate 2
            "tests/verify_undefined.py: no undefined names\n",  # gate 3
            "",                    # verify_operators.py
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py"])
        assert result == 0

    def test_gates_findings_return_6(self):
        outputs = [
            "abc123\n",
            "",
            "tests/foo.py\n",
            "",
            "tests/foo.py\n",
            "diff\n",
            "abc\n",
            "stat\n",
            "SRC_FILE.py: error: something\n",   # gate 1 has findings (doesn't start with tests/tools/scripts)
            "tests/verify_compiles.py: parses\n",
            "tests/verify_undefined.py: no undefined names\n",
            "",                    # verify_operators.py
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py"])
        assert result == 6

    def test_no_gates_skips(self):
        outputs = [
            "abc123\n",
            "",
            "tests/foo.py\n",
            "",
            "tests/foo.py\n",
            "diff\n",
            "abc\n",
            "stat\n",
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py", "--no-gates"])
        assert result == 0


# =====================================================================
# main() - --allow-other-lanes
# =====================================================================

class TestMainAllowOtherLanes:
    def test_warns_about_outside_dirty_paths(self):
        outputs = [
            "abc123\n",
            "",                    # no already staged
            "tests/foo.py\n",     # ls-files
            " M other.py\n",      # git status --porcelain (other.py dirty)
            "",                    # git add
            "tests/foo.py\n",     # diff --cached --name-only
            "diff\n",              # diff --cached
            "abc\n",               # sha256sum
            "stat\n",              # diff --cached --stat
            "tests/verify_source.py: clean\n",
            "tests/verify_compiles.py: parses\n",
            "tests/verify_undefined.py: no undefined names\n",
            "",                    # verify_operators.py
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py", "--allow-other-lanes"])
        assert result == 0


# =====================================================================
# main() - --sweep-tree
# =====================================================================

class TestMainSweepTree:
    def test_sweep_stages_all_dirty_paths(self):
        outputs = [
            "abc123\n",
            "",                    # no already staged
            "tests/foo.py\n",     # ls-files
            " M other.py\n?? new.py\n",  # git status --porcelain
            "",                    # git add
            "tests/foo.py\nother.py\nnew.py\n",  # diff --cached --name-only
            "diff\n",              # diff --cached
            "abc\n",               # sha256sum
            "stat\n",              # diff --cached --stat
            "tests/verify_source.py: clean\n",
            "tests/verify_compiles.py: parses\n",
            "tests/verify_undefined.py: no undefined names\n",
            "",                    # verify_operators.py
        ]
        side_effects = [
            subprocess.CompletedProcess(["git", "cmd"], 0, out, "")
            for out in outputs
        ]
        with patch.object(sfr.subprocess, "run", side_effect=side_effects):
            with patch("builtins.print"):
                result = sfr.main(["tests/foo.py", "--sweep-tree"])
        assert result == 0

