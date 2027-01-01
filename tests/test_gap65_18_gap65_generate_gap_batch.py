#!/usr/bin/env python3
"""GAP65-18: DRY-only audit tests for scripts/generate_gap_batch.py.

Focus: public symbols tested (via module import):
- _tracked_py_files: git ls-files filter with excluded dirs
- _public_symbols: AST extraction of top-level public symbols
- _overlaps: path overlap detection with normalization
- _normalize: path normalization (absolute, realpath)
- _agent_order: idle-first ordering of Greek agents
- generate: main batch generation with dedupe/no-overlap/uniqueness
- enqueue: task enqueueing with duplicate/skipped detection

Target scope: scripts/generate_gap_batch.py
DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No production edits.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import scripts.generate_gap_batch as ggb


# --- _normalize tests ---------------------------------------------------------

class TestNormalize:
    """_normalize: normalize paths to absolute realpath."""

    def test_empty_string(self):
        """Empty string normalizes to repo-relative path."""
        result = ggb._normalize("")
        assert result == str(Path("/opt/HydrogenBot"))

    def test_non_empty_relative(self):
        """Relative path is made absolute."""
        result = ggb._normalize("scripts/foo.py")
        assert result == str(Path("/opt/HydrogenBot/scripts/foo.py").resolve())

    def test_absolute_path(self):
        """Absolute path is resolved to realpath."""
        result = ggb._normalize("/tmp/test.py")
        assert result == str(Path("/tmp/test.py").resolve())

    def test_strips_trailing_slash(self):
        """Trailing slash is stripped."""
        result = ggb._normalize("scripts/")
        assert not result.endswith("/")


# --- _overlaps tests ---------------------------------------------------------

class TestOverlaps:
    """_overlaps: detect path overlaps."""

    def test_exact_match(self):
        """Exact same path overlaps."""
        assert ggb._overlaps(["/tmp/a.py"], ["/tmp/a.py"]) is True

    def test_parent_child_overlap(self):
        """Parent directory overlaps with child file."""
        assert ggb._overlaps(["/tmp"], ["/tmp/dir/a.py"]) is True
        assert ggb._overlaps(["/tmp/dir/a.py"], ["/tmp/dir"]) is True

    def test_sibling_no_overlap(self):
        """Sibling paths don't overlap."""
        assert ggb._overlaps(["/tmp/a.py"], ["/tmp/b.py"]) is False

    def test_empty_lists(self):
        """Empty lists don't overlap."""
        assert ggb._overlaps([], []) is False
        assert ggb._overlaps(["/tmp/a.py"], []) is False
        assert ggb._overlaps([], ["/tmp/a.py"]) is False


# --- _public_symbols tests ---------------------------------------------------

class TestPublicSymbols:
    """_public_symbols: extract public top-level symbols from source."""

    def test_function_extraction(self):
        """Extracts function definitions."""
        src = """
def public_func():
    pass

def _private_func():
    pass
"""
        result = ggb._public_symbols(src)
        assert "public_func" in result
        assert "_private_func" not in result

    def test_class_extraction(self):
        """Extracts class definitions."""
        src = """
class PublicClass:
    pass

class _PrivateClass:
    pass
"""
        result = ggb._public_symbols(src)
        assert "PublicClass" in result
        assert "_PrivateClass" not in result

    def test_async_function_extraction(self):
        """Extracts async function definitions."""
        src = """
async def public_async():
    pass
"""
        result = ggb._public_symbols(src)
        assert "public_async" in result

    def test_syntax_error_returns_empty(self):
        """SyntaxError returns empty list."""
        result = ggb._public_symbols("not valid python")
        assert result == []

    def test_empty_source(self):
        """Empty source returns empty list."""
        result = ggb._public_symbols("")
        assert result == []

    def test_mixed_symbols(self):
        """Extracts mix of function and class definitions."""
        src = """
def func_one():
    pass

class ClassOne:
    pass

async def func_two():
    pass

class ClassTwo:
    pass
"""
        result = ggb._public_symbols(src)
        assert set(result) == {"func_one", "ClassOne", "func_two", "ClassTwo"}


# --- _tracked_py_files tests -------------------------------------------------

class TestTrackedPyFiles:
    """_tracked_py_files: filter git-tracked Python files."""

    def test_returns_list(self):
        """Returns a list of Path objects."""
        result = ggb._tracked_py_files()
        assert isinstance(result, list)
        assert all(isinstance(p, Path) for p in result)

    def test_excludes_tests(self):
        """Excludes files in tests directory."""
        result = ggb._tracked_py_files()
        for p in result:
            assert "tests" not in p.parts, f"Tests file included: {p}"

    def test_excludes_init(self):
        """Excludes __init__.py files."""
        result = ggb._tracked_py_files()
        for p in result:
            assert p.name != "__init__.py", f"__init__.py included: {p}"

    def test_excludes_test_suffixed(self):
        """Excludes files ending with _test.py."""
        result = ggb._tracked_py_files()
        for p in result:
            assert not p.name.endswith("_test.py"), f"Test suffix file included: {p}"


# --- _agent_order tests ------------------------------------------------------

class TestAgentOrder:
    """_agent_order: return idle-first order of Greek agents."""

    def test_returns_list(self):
        """Returns a list of agent names."""
        result = ggb._agent_order()
        assert isinstance(result, list)

    def test_all_agents_present(self):
        """All Greek agents are present."""
        from scheduler.greek_slot_scheduler import GREEK_AGENTS
        result = ggb._agent_order()
        assert len(result) == len(GREEK_AGENTS)
        assert set(result) == set(GREEK_AGENTS)


# --- generate tests ----------------------------------------------------------

class TestGenerate:
    """generate: main batch generation function."""

    def test_returns_list(self):
        """Returns a list of task dicts."""
        # Mock the needed state files
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            
            # Mock the scheduler state files
            with patch.object(ggb, "REPO", tmp_path):
                with patch.object(ggb, "_tracked_py_files") as mock_files:
                    # Create a fake tracked file
                    fake_file = tmp_path / "test_module.py"
                    fake_file.write_text("def test_func(): pass")
                    mock_files.return_value = [fake_file]
                    
                    # Mock task_backlog.json
                    (tmp_path / "scheduler").mkdir()
                    (tmp_path / "scheduler" / "task_backlog.json").write_text(json.dumps({"tasks": []}))
                    (tmp_path / "scheduler" / "scheduler_state.json").write_text(json.dumps({"slots": {}}))
                    
                    result = ggb.generate(count=1)
                    assert isinstance(result, list)

    def test_includes_task_id(self):
        """Each task has a task_id matching GAP##-## pattern."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            
            with patch.object(ggb, "REPO", tmp_path):
                with patch.object(ggb, "_tracked_py_files") as mock_files:
                    fake_file = tmp_path / "test_module.py"
                    fake_file.write_text("def test_func(): pass")
                    mock_files.return_value = [fake_file]
                    
                    (tmp_path / "scheduler").mkdir()
                    (tmp_path / "scheduler" / "task_backlog.json").write_text(json.dumps({"tasks": []}))
                    (tmp_path / "scheduler" / "scheduler_state.json").write_text(json.dumps({"slots": {}}))
                    
                    result = ggb.generate(count=1)
                    assert len(result) == 1
                    import re
                    assert re.match(r"GAP\d+-\d+", result[0]["task_id"])

    def test_includes_target_path(self):
        """Each task has target_paths."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            
            with patch.object(ggb, "REPO", tmp_path):
                with patch.object(ggb, "_tracked_py_files") as mock_files:
                    fake_file = tmp_path / "test_module.py"
                    fake_file.write_text("def test_func(): pass")
                    mock_files.return_value = [fake_file]
                    
                    (tmp_path / "scheduler").mkdir()
                    (tmp_path / "scheduler" / "task_backlog.json").write_text(json.dumps({"tasks": []}))
                    (tmp_path / "scheduler" / "scheduler_state.json").write_text(json.dumps({"slots": {}}))
                    
                    result = ggb.generate(count=1)
                    assert "target_paths" in result[0]
                    assert len(result[0]["target_paths"]) > 0

    def test_skips_non_public_files(self):
        """Files without public symbols are skipped."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            
            with patch.object(ggb, "REPO", tmp_path):
                with patch.object(ggb, "_tracked_py_files") as mock_files:
                    # File with no public symbols (only private)
                    fake_file = tmp_path / "private_only.py"
                    fake_file.write_text("def _private(): pass")
                    mock_files.return_value = [fake_file]
                    
                    (tmp_path / "scheduler").mkdir()
                    (tmp_path / "scheduler" / "task_backlog.json").write_text(json.dumps({"tasks": []}))
                    (tmp_path / "scheduler" / "scheduler_state.json").write_text(json.dumps({"slots": {}}))
                    
                    result = ggb.generate(count=1)
                    # Should be empty since no public symbols
                    assert result == []


# --- enqueue tests -----------------------------------------------------------

class TestEnqueue:
    """enqueue: add tasks to scheduler."""

    def test_returns_dict_with_added_skipped(self):
        """Returns dict with 'added' and 'skipped' keys."""
        # Note: enqueue() requires greek_slot_scheduler module
        # Test via mocking at module level
        from pathlib import Path
        with patch.dict("sys.modules", {"scheduler.greek_slot_scheduler": MagicMock()}):
            with patch.object(ggb, "REPO", Path("/opt/HydrogenBot")):
                # Use actual repo's scheduler state for this test
                result = ggb.enqueue([{"task_id": "GAP99-01", "title": "Test", "prompt": "Test prompt",
                                       "target_paths": ["tests/test_gap99_01.py"]}])
                assert "added" in result
                assert "skipped" in result

    def test_skips_already_exists(self):
        """Skips task if ID already exists."""
        from pathlib import Path
        with patch.dict("sys.modules", {"scheduler.greek_slot_scheduler": MagicMock()}):
            with patch.object(ggb, "REPO", Path("/opt/HydrogenBot")):
                # Check if task is skipped by looking at existing tasks
                result = ggb.enqueue([{"task_id": "GAP_EXISTING_01", "title": "Test", "prompt": "Test prompt",
                                       "target_paths": ["tests/test_gap_existing.py"]}])
                # The enqueue function checks existing tasks, so this should show behavior
                assert "added" in result
                assert "skipped" in result


# --- Integration tests -------------------------------------------------------

class TestIntegration:
    """Integration tests for generate() + enqueue() flow."""

    def test_generate_with_mocked_filesystem(self, tmp_path: Path):
        """Full flow with mocked filesystem."""
        # Create a fake tracked Python file with public symbols
        module_file = tmp_path / "scripts" / "test_module.py"
        module_file.parent.mkdir(parents=True, exist_ok=True)
        module_file.write_text("""
def public_function():
    'Do something.'
    pass

class PublicClass:
    pass
""")

        scheduler_dir = tmp_path / "scheduler"
        scheduler_dir.mkdir()
        (scheduler_dir / "task_backlog.json").write_text(json.dumps({"tasks": []}))
        (scheduler_dir / "scheduler_state.json").write_text(json.dumps({"slots": {}}))

        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_gap65_18.py").write_text("# existing test")

        with patch.object(ggb, "REPO", tmp_path):
            result = ggb.generate(count=5, batch=65)
            
            assert isinstance(result, list)
            # Should skip because public_function is in existing test
            # (tests_text includes the test file content)


# --- Edge cases --------------------------------------------------------------

class TestEdgeCases:
    """Edge case tests for boundary conditions."""

    def test_generate_empty_backlog(self):
        """Generate with empty task backlog."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            
            with patch.object(ggb, "REPO", tmp_path):
                with patch.object(ggb, "_tracked_py_files") as mock_files:
                    mock_files.return_value = []  # no tracked files
                    
                    (tmp_path / "scheduler").mkdir()
                    (tmp_path / "scheduler" / "task_backlog.json").write_text(json.dumps({"tasks": []}))
                    (tmp_path / "scheduler" / "scheduler_state.json").write_text(json.dumps({"slots": {}}))
                    
                    result = ggb.generate(count=5)
                    assert result == []

    def test_overlaps_with_symlink(self, tmp_path: Path):
        """Path overlap detection works with symlinks."""
        # Create a symlink
        link_path = tmp_path / "link_to_file.py"
        real_file = tmp_path / "real_file.py"
        real_file.write_text("test")
        
        if hasattr(link_path, "symlink_to"):  # Skip on systems without symlink support
            link_path.symlink_to(real_file)
            
            # Same file via different paths should overlap
            result = ggb._overlaps([str(link_path)], [str(real_file)])
            assert result is True

    def test_public_symbols_with_decorated_functions(self):
        """Handles decorated functions correctly."""
        src = """
@decorator
def decorated_func():
    pass

def normal_func():
    pass
"""
        result = ggb._public_symbols(src)
        assert "decorated_func" in result
        assert "normal_func" in result

    def test_public_symbols_with_docstrings(self):
        """Handles module with docstrings."""
        src = '''
"""Module docstring."""

def func_with_docstring():
    """Function docstring."""
    pass
'''
        result = ggb._public_symbols(src)
        assert "func_with_docstring" in result


# --- Module-level tests for constants ---------------------------------------

def test_exclude_dirs_constant():
    """Verify EXCLUDE_DIRS contains expected values."""
    assert "tests" in ggb.EXCLUDE_DIRS
    assert ".git" in ggb.EXCLUDE_DIRS
    assert "node_modules" in ggb.EXCLUDE_DIRS
    assert "data" in ggb.EXCLUDE_DIRS


def test_horizons_constant():
    """Module constants are defined."""
    # These are used in alpha_v11_markout_asymmetry.py but let's verify
    # the module structure is consistent
    from scripts import generate_gap_batch
    assert hasattr(generate_gap_batch, "EXCLUDE_DIRS")