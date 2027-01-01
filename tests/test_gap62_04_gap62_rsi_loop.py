#!/usr/bin/env python3
"""Unit tests for scripts/rsi_loop.py - DRY-only, pure/mocked fixtures.

NOTE: This module tests the CRSI loop logic with mocked dependencies.
Focus on core logic tests that don't require complex mocking.
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import rsi_loop as mod


class TestConstants:
    """Tests for module constants."""

    def test_max_rounds(self):
        assert mod.MAX_ROUNDS == 2

    def test_max_edits_per_round(self):
        assert mod.MAX_EDITS_PER_ROUND == 3

    def test_skill_dir(self):
        assert mod.SKILL_DIR == Path(".opencode/skills")

    def test_memory_dir(self):
        assert mod.MEMORY_DIR == Path(".mempalace_memory")

    def test_config_notes_dir(self):
        assert mod.CONFIG_NOTES_DIR == Path(".opencode/config-notes")

    def test_money_path_patterns(self):
        expected = [
            "trader.py", "risk.py", "sizing.py", "signals.py", "gates.py",
            "fees.py", "poly_us_trader.py", "kalshi_client.py",
            "tick_bus.py", "brti_tracker.py",
        ]
        assert mod.MONEY_PATH_PATTERNS == expected


class TestSanitizeOutput:
    """Tests for _sanitize_output and _sanitized_print."""

    def test_sanitize_removes_context_markers(self):
        text = "[Assistant] some content"
        result = mod._sanitize_output(text)
        assert "[Assistant]" not in result
        assert "some content" in result

    def test_sanitize_removes_user_markers(self):
        text = "[User] question here"
        result = mod._sanitize_output(text)
        assert "[User]" not in result

    def test_sanitize_removes_synthetic_context(self):
        text = "[Synthetic context] injected"
        result = mod._sanitize_output(text)
        assert "[Synthetic context]" not in result

    def test_sanitize_preserves_normal_text(self):
        text = "normal output line"
        result = mod._sanitize_output(text)
        assert result == "normal output line"

    def test_sanitize_empty_string(self):
        result = mod._sanitize_output("")
        assert result == ""

    def test_sanitize_none_raises(self):
        with pytest.raises(AttributeError):
            mod._sanitize_output(None)


class TestCRSILoopInit:
    """Tests for CRSILoop initialization."""

    def test_init_defaults(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()

            assert loop.max_rounds == mod.MAX_ROUNDS
            assert loop.max_edits_per_round == mod.MAX_EDITS_PER_ROUND
            assert loop.round_num == 0
            assert loop.edits_this_round == 0
            assert loop.kept_patches == []
            assert loop.reverted_patches == []
            assert loop.patch_id_counter == 0
            assert loop.test_paths == []
            assert loop.holdout_paths == []
            assert loop.pytest_cmd == [sys.executable, "-m", "pytest", "-q"]
            assert loop.last_test_result is None
            assert loop.test_timeout_s == 280
            assert loop.allow_money_path is True
            assert loop.dry_run is False
            assert loop.topic == "delta-crsi"
            assert loop.pending_diffs == []
            assert loop.round_progress == []

    def test_init_custom_params(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(
                max_rounds=5,
                max_edits_per_round=10,
                test_paths=["tests/a.py", "tests/b.py"],
                holdout_paths=["tests/holdout.py"],
                pytest_cmd=["pytest", "-x"],
                allow_money_path=False,
                dry_run=True,
                patch_files=[],
                topic="test-topic",
                journal_path=Path("/tmp/journal.jsonl"),
            )

            assert loop.max_rounds == 5
            assert loop.max_edits_per_round == 10
            assert loop.test_paths == ["tests/a.py", "tests/b.py"]
            assert loop.holdout_paths == ["tests/holdout.py"]
            assert loop.pytest_cmd == ["pytest", "-x"]
            assert loop.allow_money_path is False
            assert loop.dry_run is True
            assert loop.topic == "test-topic"
            assert loop.journal_path == Path("/tmp/journal.jsonl")

    def test_init_loads_patch_files(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            with tempfile.NamedTemporaryFile(mode="w", suffix=".diff", delete=False) as f:
                f.write("diff content")
                patch_file = f.name

            try:
                loop = mod.CRSILoop(patch_files=[patch_file])
                assert len(loop.pending_diffs) == 1
                assert loop.pending_diffs[0] == "diff content"
            finally:
                Path(patch_file).unlink()


class TestPathConfinement:
    """Tests for is_path_allowed method."""

    def test_skill_files_allowed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(allow_money_path=True)
            with patch.object(mod.SKILL_DIR, "__contains__", return_value=True):
                assert loop.is_path_allowed(".opencode/skills/test_skill.py") is True

    def test_memory_files_allowed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(allow_money_path=True)
            assert loop.is_path_allowed(".mempalace_memory/fact.json") is True
            assert loop.is_path_allowed("data.jsonl") is True
            assert loop.is_path_allowed("data.json") is True

    def test_config_notes_allowed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(allow_money_path=True)
            assert loop.is_path_allowed(".opencode/config-notes/note.txt") is True
            assert loop.is_path_allowed("notes.md") is True
            assert loop.is_path_allowed("file-notes.txt") is True

    def test_money_path_blocked_when_disallowed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(allow_money_path=False)
            assert loop.is_path_allowed("trader.py") is False
            assert loop.is_path_allowed("risk.py") is False
            assert loop.is_path_allowed("scripts/trader.py") is False

    def test_money_path_allowed_when_allowed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(allow_money_path=True)
            assert loop.is_path_allowed("trader.py") is True
            assert loop.is_path_allowed("risk.py") is True


class TestVerificationTriggers:
    """Tests for verification-failure triggers."""

    def test_trigger_on_verification_status_passed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.trigger_on_verification_status(True) is False

    def test_trigger_on_verification_status_failed(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.trigger_on_verification_status(False) is True

    def test_trigger_on_named_signal_empty(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.trigger_on_named_signal("", True) is False
            assert loop.trigger_on_named_signal(None, True) is False
            assert loop.trigger_on_named_signal("  ", True) is False

    def test_trigger_on_named_signal_passing(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.trigger_on_named_signal("G1", False) is False

    def test_trigger_on_named_signal_failing(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.trigger_on_named_signal("G1", True) is True

    def test_check_verification_failure_with_failures(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.check_verification_failure({"failed": 1}) is True
            assert loop.check_verification_failure({"errors": 1}) is True

    def test_check_verification_failure_with_skips(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.check_verification_failure({"skipped": 5, "total": 10}) is True
            assert loop.check_verification_failure({"skipped": 5}) is False

    def test_check_verification_failure_clean(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.check_verification_failure({"passed": 10, "failed": 0, "errors": 0}) is False
            assert loop.check_verification_failure({}) is False


class TestBoundedRoundsAndEditBudget:
    """Tests for bounded rounds and edit budget."""

    def test_can_proceed_round_initial(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            assert loop.can_proceed_round() is True

    def test_can_proceed_round_at_limit(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            loop.round_num = 2
            assert loop.can_proceed_round() is False

    def test_can_proceed_round_over_limit(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            loop.round_num = 3
            assert loop.can_proceed_round() is False

    def test_can_proceed_edit_initial(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            assert loop.can_proceed_edit() is True

    def test_can_proceed_edit_at_limit(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            loop.edits_this_round = 3
            assert loop.can_proceed_edit() is False

    def test_start_round(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            loop.start_round()
            assert loop.round_num == 1
            assert loop.edits_this_round == 0

    def test_end_round(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(max_rounds=2, max_edits_per_round=3)
            loop.edits_this_round = 2
            loop.end_round()
            assert loop.edits_this_round == 0


class TestPatchPruning:
    """Tests for patch pruning (low-confidence skip)."""

    def test_should_prune_too_many_files(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 4, "total_lines_changed": 10, "objective": "test", "affects_multiple_modules": False}
            assert loop.should_prune(patch) is True

    def test_should_prune_too_many_lines(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 1, "total_lines_changed": 51, "objective": "test", "affects_multiple_modules": False}
            assert loop.should_prune(patch) is True

    def test_should_prune_no_objective(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 1, "total_lines_changed": 10, "objective": "", "affects_multiple_modules": False}
            assert loop.should_prune(patch) is True

    def test_should_prune_multiple_modules(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 2, "total_lines_changed": 10, "objective": "test", "affects_multiple_modules": True}
            assert loop.should_prune(patch) is True

    def test_should_not_prune_clean_patch(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 1, "total_lines_changed": 10, "objective": "fix test", "affects_multiple_modules": False}
            assert loop.should_prune(patch) is False


class TestRunTests:
    """Tests for run_tests method (pytest subprocess)."""

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_tests_success(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop(test_paths=["tests/test_a.py"])
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="5 passed, 0 failed",
            stderr=""
        )
        result = loop.run_tests()
        assert result["rc"] == 0
        assert result["passed"] == 5
        assert result["failed"] == 0
        assert result["ran"] is True

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_tests_failure(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop(test_paths=["tests/test_a.py"])
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="3 passed, 2 failed",
            stderr=""
        )
        result = loop.run_tests()
        assert result["rc"] == 1
        assert result["passed"] == 3
        assert result["failed"] == 2
        assert result["ran"] is True

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_tests_timeout(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop(test_paths=["tests/test_a.py"])
        import subprocess
        mock_run.side_effect = subprocess.TimeoutExpired("pytest", 280)
        result = loop.run_tests()
        assert result["rc"] == -1
        assert result["ran"] is False
        assert "TimeoutExpired" in result["output"]

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    def test_run_tests_no_paths(self, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop(test_paths=[])
        result = loop.run_tests()
        assert result["rc"] == -1
        assert result["ran"] is False
        assert "no test paths configured" in result["output"]


class TestHeldOutValidation:
    """Tests for held-out confirmation."""

    def test_validate_held_out_with_results(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.validate_held_out({}, {"passed": True, "failed": 0}) is True
            assert loop.validate_held_out({}, {"passed": True, "failed": 1}) is False
            assert loop.validate_held_out({}, {"passed": False, "failed": 0}) is False

    @patch("rsi_loop.CRSILoop.run_tests")
    def test_validate_held_out_with_paths(self, mock_run_tests):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.holdout_paths = ["tests/holdout.py"]
            mock_run_tests.return_value = {"ran": True, "rc": 0}
            assert loop.validate_held_out({}) is True
            mock_run_tests.return_value = {"ran": True, "rc": 1}
            assert loop.validate_held_out({}) is False

    def test_validate_held_out_fallback_prune(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            patch = {"num_files": 1, "total_lines_changed": 10}
            assert loop.validate_held_out(patch) is True
            patch = {"num_files": 2, "total_lines_changed": 10}
            assert loop.validate_held_out(patch) is False
            patch = {"num_files": 1, "total_lines_changed": 51}
            assert loop.validate_held_out(patch) is False


class TestReVerifyNoRegression:
    """Tests for re_verify_no_regression method."""

    def test_re_verify_no_changes(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            assert loop.re_verify_no_regression([]) is True

    def test_re_verify_no_test_paths(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(test_paths=[])
            assert loop.re_verify_no_regression([{"file": "test.py"}]) is True

    @patch("rsi_loop.CRSILoop.run_tests")
    def test_re_verify_no_regression_success(self, mock_run_tests):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(test_paths=["tests/"])
            mock_run_tests.return_value = {"ran": True, "rc": 0, "failed": 0}
            before = {"ran": True, "failed": 2}
            assert loop.re_verify_no_regression([{"file": "test.py"}], before) is True
            assert loop.last_test_result["failed"] == 0

    @patch("rsi_loop.CRSILoop.run_tests")
    def test_re_verify_regression(self, mock_run_tests):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(test_paths=["tests/"])
            mock_run_tests.return_value = {"ran": True, "rc": 0, "failed": 3}
            before = {"ran": True, "failed": 2}
            assert loop.re_verify_no_regression([{"file": "test.py"}], before) is False

    @patch("rsi_loop.CRSILoop.run_tests")
    def test_re_verify_timeout_retry(self, mock_run_tests):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(test_paths=["tests/"])
            mock_run_tests.side_effect = [
                {"ran": False, "output": "Timeout"},
                {"ran": True, "rc": 0, "failed": 0}
            ]
            before = {"ran": True, "failed": 1}
            assert loop.re_verify_no_regression([{"file": "test.py"}], before) is True


class TestProgressEvidence:
    """Tests for record_progress method."""

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_record_progress_basic(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout='{"id": "artifact-123"}', stderr="")
        
        before = {"rc": 0, "passed": 10, "failed": 0, "skipped": 0, "ran": True}
        after = {"rc": 0, "passed": 12, "failed": 0, "skipped": 0, "ran": True}
        
        payload = loop.record_progress("patch-1", before, after, True)
        
        assert payload["round"] == 0
        assert payload["patch_id"] == "patch-1"
        assert payload["kept"] is True
        assert payload["before"]["passed"] == 10
        assert payload["after"]["passed"] == 12
        assert "artifact_id" in payload

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_record_progress_updates_round_progress(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout='{"id": "artifact-123"}', stderr="")
        
        loop.record_progress("patch-1", None, None, False)
        loop.record_progress("patch-2", None, None, True)
        
        assert len(loop.round_progress) == 2
        assert loop.round_progress[0]["patch_id"] == "patch-1"
        assert loop.round_progress[1]["patch_id"] == "patch-2"

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_record_progress_filing_failure_non_fatal(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")
        
        payload = loop.record_progress("patch-1", None, None, True)
        assert payload["patch_id"] == "patch-1"
        assert "artifact_id" not in payload or payload.get("artifact_id") is None


class TestMemPalaceEvents:
    """Tests for MemPalace patch.ready events."""

    def test_emit_patch_ready_event(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.round_num = 1
            loop.edits_this_round = 1
            
            patch_data = {
                "patch_id": "patch-123",
                "summary": "Fix test failure",
                "files": ["test.py"],
            }
            
            event = loop.emit_patch_ready_event(patch_data)
            
            assert event["type"] == "patch.ready"
            assert event["patch_id"] == "patch-123"
            assert event["round"] == 1
            assert event["edits_this_round"] == 1
            assert event["patch_summary"] == "Fix test failure"
            assert event["files_affected"] == ["test.py"]
            assert event["status"] == "pending_review"
            assert event["from_agent"] == "ubuntu:opencode:kalshi_deepbot"
            assert event["topic"] == "delta-crsi"
            assert "timestamp" in event

    def test_log_attribution(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            
            loop.log_attribution(kept=["patch-1", "patch-2"], reverted=["patch-3"])
            
            assert "patch-1" in loop.kept_patches
            assert "patch-2" in loop.kept_patches
            assert "patch-3" in loop.reverted_patches


class TestLivenessAndJournal:
    """Tests for liveness classification and journal."""

    def test_liveness_stalled_no_journal(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.journal_path = Path("/nonexistent/journal.jsonl")
            assert loop.liveness() == "STALLED"

    def test_liveness_stalled_empty_journal(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                journal_path = Path(f.name)
            try:
                loop.journal_path = journal_path
                assert loop.liveness() == "STALLED"
            finally:
                journal_path.unlink()

    def test_liveness_advancing_patches(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                f.write(json.dumps({"patches": 1, "verdict": "kept"}) + "\n")
                journal_path = Path(f.name)
            try:
                loop.journal_path = journal_path
                assert loop.liveness() == "ADVANCING"
            finally:
                journal_path.unlink()

    def test_liveness_advancing_non_green_verdict(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                f.write(json.dumps({"patches": 0, "verdict": "reverted"}) + "\n")
                journal_path = Path(f.name)
            try:
                loop.journal_path = journal_path
                assert loop.liveness() == "ADVANCING"
            finally:
                journal_path.unlink()

    def test_liveness_spinning(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                f.write(json.dumps({"patches": 0, "verdict": "green_baseline"}) + "\n")
                f.write(json.dumps({"patches": 0, "verdict": "green_baseline"}) + "\n")
                journal_path = Path(f.name)
            try:
                loop.journal_path = journal_path
                assert loop.liveness() == "SPINNING"
            finally:
                journal_path.unlink()

    def test_record_journal(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                journal_path = Path(f.name)
            try:
                loop.journal_path = journal_path
                entry = loop.record_journal(
                    files=["test.py"],
                    tests=["test_a"],
                    diff_sha256="abc123",
                    verdict="kept",
                    evidence_artifact_id="art-1",
                    reason="test reason"
                )
                
                assert entry["round"] == 0
                assert entry["file"] == ["test.py"]
                assert entry["test"] == ["test_a"]
                assert entry["diff_sha256"] == "abc123"
                assert entry["verdict"] == "kept"
                assert entry["evidence_artifact_id"] == "art-1"
                assert entry["reason"] == "test reason"
                
                lines = journal_path.read_text().strip().splitlines()
                assert len(lines) == 1
                assert json.loads(lines[0])["verdict"] == "kept"
            finally:
                journal_path.unlink()


class TestDiffAndTreeDigest:
    """Tests for diff_digest and tree_digest."""

    def test_diff_digest(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            diff = "diff content"
            digest = loop.diff_digest(diff)
            assert len(digest) == 64  # SHA256 hex
            assert loop.diff_digest(diff) == digest

    def test_tree_digest(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
                f.write("test content")
                file_path = Path(f.name)
            try:
                digest = loop.tree_digest([str(file_path)])
                assert len(digest) == 64
                assert loop.tree_digest([str(file_path)]) == digest
            finally:
                file_path.unlink()

    def test_tree_digest_missing_file(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            digest = loop.tree_digest(["/nonexistent/file.py"])
            assert len(digest) == 64


class TestSkipRound:
    """Tests for skip_round method."""

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.CRSILoop.record_journal")
    def test_skip_round(self, mock_record_journal):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.round_num = 1
            
            result = {"skipped": []}
            loop.skip_round(result, "duplicate_reverted_diff", ["test.py"], ["test_a"], "abc123")
            
            assert len(result["skipped"]) == 1
            assert result["skipped"][0]["round"] == 1
            assert result["skipped"][0]["reason"] == "duplicate_reverted_diff"
            assert result["skipped"][0]["diff_sha256"] == "abc123"
            mock_record_journal.assert_called_once()


class TestPatchGeneration:
    """Tests for patch generation methods."""

    def test_generate_skill_patch_no_skills(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with patch.object(mod.SKILL_DIR, "exists", return_value=False):
                result = loop._generate_skill_patch("import_error", ["test_a"])
                assert result is None

    def test_generate_memory_patch(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            result = loop._generate_memory_patch("import_error", ["test_a", "test_b"])
            
            assert result["kind"] == "memory"
            assert result["path"].endswith("crsi_learning.jsonl")
            content = json.loads(result["content"])
            assert content["error_type"] == "import_error"
            assert content["failing_tests"] == ["test_a", "test_b"]
            assert content["round"] == 0

    def test_generate_config_patch(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            result = loop._generate_config_patch("import_error", ["test_a"])
            
            assert result["kind"] == "config-note"
            assert result["path"].endswith("crsi-notes.txt")
            assert "import_error" in result["content"]
            assert "CRSI Note" in result["content"]

    def test_suggest_fix(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            
            assert "import" in loop._suggest_fix("import_error").lower()
            assert "syntax" in loop._suggest_fix("syntax_error").lower()
            assert "test" in loop._suggest_fix("test_failure").lower()
            assert "assert" in loop._suggest_fix("assertion_error").lower()
            assert "config" in loop._suggest_fix("config_error").lower()
            assert "review" in loop._suggest_fix("unknown_error").lower()


class TestPatchApplication:
    """Tests for patch application and reversion."""

    def test_apply_patch_dry_run(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(dry_run=True)
            patch = {
                "files": [{"path": "test.py", "content": "new content", "kind": "skill"}]
            }
            applied = loop.apply_patch(patch)
            assert applied == []


class TestDiffApplication:
    """Tests for apply_diff and revert_paths."""

    def test_apply_diff_dry_run(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop(dry_run=True)
            result = loop.apply_diff("diff content")
            assert result == []


class TestMainLoopExecution:
    """Tests for run_crsi_loop main execution."""

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_crsi_loop_green_baseline(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        
        result = loop.run_crsi_loop(verification_status=True)
        
        assert result["triggered"] is False
        assert result["trigger_kind"] == "green_baseline"
        assert "liveness" in result
        assert "round_progress" in result

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_crsi_loop_verification_failure_trigger(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        
        test_analysis = {
            "error_type": "test_failure",
            "failing_tests": ["test_a"],
            "summary": "Test failed",
        }
        
        result = loop.run_crsi_loop(verification_status=False, test_analysis=test_analysis)
        
        assert result["triggered"] is True
        assert result["trigger_kind"] == "verification_failure"
        assert result["rounds_run"] >= 0

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_crsi_loop_named_signal_trigger(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        
        result = loop.run_crsi_loop(
            verification_status=True,
            named_signal="G1",
            named_signal_fails=True
        )
        
        assert result["triggered"] is True
        assert result["trigger_kind"] == "named_signal:G1"

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.subprocess.run")
    def test_run_crsi_loop_named_signal_passing_no_trigger(self, mock_run, mock_config, mock_skill, mock_memory):
        loop = mod.CRSILoop()
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        
        result = loop.run_crsi_loop(
            verification_status=True,
            named_signal="G1",
            named_signal_fails=False
        )
        
        assert result["triggered"] is False
        assert result["trigger_kind"] == "green_baseline"


class TestCLIMain:
    """Tests for main CLI entry point."""

    @patch("rsi_loop.MEMORY_DIR")
    @patch("rsi_loop.SKILL_DIR")
    @patch("rsi_loop.CONFIG_NOTES_DIR")
    @patch("rsi_loop.CRSILoop")
    @patch("argparse.ArgumentParser.parse_args")
    def test_main_dry_run_default(self, mock_parse_args, mock_loop_class, mock_config, mock_skill, mock_memory):
        mock_parse_args.return_value = MagicMock(
            dry_run=True, apply=False, trigger=False, max_rounds=2, max_edits=3,
            test_results=None, pytest=None, holdout=None, patch_file=None,
            auto=False, topic="delta-crsi", json=False, block_money_path=False
        )
        
        mock_loop = MagicMock()
        mock_loop.run_tests.return_value = {"ran": True, "rc": 0}
        mock_loop.run_crsi_loop.return_value = {
            "triggered": False, "rounds_run": 0, "patches_generated": 0,
            "kept_patches": [], "reverted_patches": [], "re_verification_passed": False,
            "events_emitted": [], "round_progress": [], "skipped": [],
            "before": None
        }
        mock_loop_class.return_value = mock_loop
        
        with patch("sys.argv", ["rsi_loop.py"]):
            mod.main()
        
        mock_loop_class.assert_called_once()
        mock_loop.run_crsi_loop.assert_called_once_with(verification_status=True)


class TestEdgeCases:
    """Tests for edge cases."""

    def test_is_path_allowed_none_path(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with pytest.raises(AttributeError):
                loop.is_path_allowed(None)

    def test_record_progress_none_before_after(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with patch("rsi_loop.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout='{"id": "art-1"}', stderr="")
                payload = loop.record_progress("patch-1", None, None, True)
                assert payload["before"] is None
                assert payload["after"] is None

    def test_emit_patch_ready_event_no_patch_id(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.round_num = 1
            loop.edits_this_round = 1
            loop.patch_id_counter = 5
            
            event = loop.emit_patch_ready_event({})
            
            assert event["patch_id"] == "patch-5"
            assert event["patch_summary"] == "No summary"
            assert event["files_affected"] == []

    def test_log_attribution_none_args(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            loop.log_attribution(None, None)
            assert loop.kept_patches == []
            assert loop.reverted_patches == []

    def test_apply_diff_empty_diff(self):
        with patch("rsi_loop.MEMORY_DIR"), \
             patch("rsi_loop.SKILL_DIR"), \
             patch("rsi_loop.CONFIG_NOTES_DIR"):
            loop = mod.CRSILoop()
            with patch("rsi_loop.subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
                result = loop.apply_diff("")
                assert "test.py" not in str(result)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])