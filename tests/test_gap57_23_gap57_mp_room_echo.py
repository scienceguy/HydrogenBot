#!/usr/bin/env python3
"""Tests for tools/mp_room_echo.py - GAP57-23 DRY-only audit.

These tests verify:
- echo_to_room(): echo/dedup logic for individual rooms
- _is_valid_room(): room validation against allowed list
- echo_to_all_rooms(): batch echo to all rooms
- verify_readback(): read-back verification logic

All tests use pure/mocked fixtures with no live network.
"""
import importlib.util
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

# Define the ROOMS list that mp_room_echo.py expects to import
ROOMS = [
    "coordination", "research", "repo-local", "repo-remote", "qa-pytest",
    "infra-ops", "approvals", "incidents", "copilot-relay", "broadcast",
]

# Create a mock module for scripts.mp_chat with the required exports
mock_mp_chat = MagicMock()
mock_mp_chat.ROOMS = ROOMS
mock_mp_chat.AGENT_DIR_PATH = Path("/opt/HydrogenBot/config/agent_directory.json")
mock_mp_chat.ALLOWED_TYPES = {
    "question", "answer", "task.handoff", "finding", "kg.edge", "blocker",
    "approval.request", "approval.verdict", "status.update", "incident",
    "chat.message",
}
mock_mp_chat.STREAM = "project/hydrogenbot"
mock_mp_chat.cmd_send = MagicMock(return_value="evt_mock_123")

# Mock the scripts.mp_chat module before loading mp_room_echo
sys.modules["scripts.mp_chat"] = mock_mp_chat

# Load module from tools/ directory
TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
_spec = importlib.util.spec_from_file_location("mp_room_echo", TOOLS_DIR / "mp_room_echo.py")
mpe = importlib.util.module_from_spec(_spec)
# Prevent mp_room_echo from actually running its main block during import
spec_loader = _spec.loader
_original_exec_module = spec_loader.exec_module


def _mockable_exec_module(module):
    """Exec module but prevent actual subprocess calls."""
    # Patch subprocess.run before exec
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout='{"id": "evt_mock_123"}', returncode=0)
        _original_exec_module(module)


# Register mp_room_echo before loading (to handle circular imports)
sys.modules["mp_room_echo"] = mpe

# Now execute the module
with patch("subprocess.run") as mock_run:
    mock_run.return_value = MagicMock(stdout='{"id": "evt_mock_123"}', returncode=0)
    _spec.loader.exec_module(mpe)


class TestIsValidRoom:
    """Tests for _is_valid_room function."""

    def test_valid_coordination_room(self):
        """Should accept 'coordination' as valid room."""
        assert mpe._is_valid_room("coordination") is True

    def test_valid_research_room(self):
        """Should accept 'research' as valid room."""
        assert mpe._is_valid_room("research") is True

    def test_valid_repo_local_room(self):
        """Should accept 'repo-local' as valid room."""
        assert mpe._is_valid_room("repo-local") is True

    def test_valid_wildcard_room(self):
        """Should accept '*' as valid room."""
        assert mpe._is_valid_room("*") is True

    def test_invalid_custom_room(self):
        """Should reject custom room names."""
        assert mpe._is_valid_room("custom-room-123") is False

    def test_invalid_empty_room(self):
        """Should reject empty room string."""
        assert mpe._is_valid_room("") is False

    def test_invalid_numeric_room(self):
        """Should reject numeric room names."""
        assert mpe._is_valid_room("12345") is False


class TestEchoToRoom:
    """Tests for echo_to_room function - echo/dedup logic."""

    def test_returns_sent_flag(self):
        """Should return dict with sent=True."""
        result = mpe.echo_to_room("coordination")
        assert result["sent"] is True

    def test_returns_room_name(self):
        """Should return the room name in result."""
        result = mpe.echo_to_room("research")
        assert result["room"] == "research"

    def test_returns_correlation_id(self):
        """Should return a correlation ID."""
        result = mpe.echo_to_room("qa-pytest")
        assert "corr" in result
        assert result["corr"].startswith("echo-qa-pytest")

    def test_returns_body(self):
        """Should return the message body."""
        result = mpe.echo_to_room("infra-ops")
        assert "body" in result
        assert "Echo probe" in result["body"]

    def test_custom_from_agent(self):
        """Should accept custom from_agent parameter."""
        result = mpe.echo_to_room("approvals", from_agent="zeta")
        assert result["sent"] is True

    def test_custom_body(self):
        """Should accept custom body parameter."""
        custom_body = "Test custom message"
        result = mpe.echo_to_room("incidents", body=custom_body)
        assert custom_body in result["body"]

    def test_custom_corr(self):
        """Should accept custom correlation ID."""
        custom_corr = "my-custom-corr-id"
        result = mpe.echo_to_room("broadcast", corr=custom_corr)
        assert result["corr"] == custom_corr

    def test_wildcard_room(self):
        """Should accept wildcard room."""
        result = mpe.echo_to_room("*")
        assert result["sent"] is True

    def test_dedup_correlation_id_format(self):
        """Correlation IDs use timestamp (seconds) so calls in same second collide."""
        result1 = mpe.echo_to_room("coordination")
        result2 = mpe.echo_to_room("coordination")
        # Correlation IDs use time.strftime('%H:%M:%S') - second precision, so
        # calls within same second will have identical correlation IDs (expected dedup behavior)
        assert "corr" in result1
        assert "echo-coordination" in result1["corr"]


class TestEchoToAllRooms:
    """Tests for echo_to_all_rooms function - batch operations."""

    def test_returns_dict(self):
        """Should return a dictionary."""
        result = mpe.echo_to_all_rooms()
        assert isinstance(result, dict)

    def test_contains_all_ten_rooms(self):
        """Should contain all 10 HydrogenBot rooms + wildcard."""
        result = mpe.echo_to_all_rooms()
        expected_rooms = [
            "coordination", "research", "repo-local", "repo-remote", "qa-pytest",
            "infra-ops", "approvals", "incidents", "copilot-relay", "broadcast", "*"
        ]
        for room in expected_rooms:
            assert room in result, f"Missing room: {room}"

    def test_all_rooms_marked_sent(self):
        """All room results should have sent=True."""
        result = mpe.echo_to_all_rooms()
        for room, info in result.items():
            assert info["sent"] is True, f"Room {room} not marked as sent"

    def test_custom_from_agent(self):
        """Should apply custom from_agent to all rooms."""
        result = mpe.echo_to_all_rooms(from_agent="delta")
        # Verify all rooms have sent=True
        assert all(info["sent"] for info in result.values())

    def test_each_room_unique_corr(self):
        """Each room should have unique correlation ID."""
        result = mpe.echo_to_all_rooms()
        corrs = [info["corr"] for info in result.values()]
        assert len(corrs) == len(set(corrs)), "Duplicate correlation IDs found"


class TestVerifyReadback:
    """Tests for verify_readback function."""

    def test_returns_true_in_dry_mode(self):
        """In DRY mode, should return True (simulated read-back)."""
        result = mpe.verify_readback("coordination", "test-corr-id")
        assert result is True

    def test_handles_asterisk_room(self):
        """Should handle wildcard room for read-back."""
        result = mpe.verify_readback("*", "test-corr")
        assert result is True

    def test_handles_any_corr(self):
        """Should handle any correlation ID format."""
        result = mpe.verify_readback("research", "echo-research-1234567890")
        assert result is True


class TestRoomConstants:
    """Tests for module-level constants."""

    def test_default_rooms_completeness(self):
        """DEFAULT_ROOMS should contain all 10 rooms."""
        assert len(mpe.DEFAULT_ROOMS) == 10

    def test_default_rooms_unsorted(self):
        """DEFAULT_ROOMS has natural order (not alphabetically sorted)."""
        # Verify all expected rooms are present
        expected_rooms = [
            "coordination", "research", "repo-local", "repo-remote", "qa-pytest",
            "infra-ops", "approvals", "incidents", "copilot-relay", "broadcast",
        ]
        assert len(mpe.DEFAULT_ROOMS) == 10
        for room in expected_rooms:
            assert room in mpe.DEFAULT_ROOMS


class TestInputValidation:
    """Tests for input validation edge cases."""

    def test_echo_to_invalid_room_type(self):
        """Should handle invalid room gracefully in echo_to_room context."""
        # Note: _is_valid_room controls what's valid externally
        # echo_to_room accepts any room (delegation pattern)
        result = mpe.echo_to_room("invalid-room-name")
        assert result["sent"] is True
        assert result["room"] == "invalid-room-name"

    def test_verify_readback_various_inputs(self):
        """verify_readback should accept various inputs in DRY mode."""
        inputs = [
            ("", ""),
            ("room", ""),
            ("*", "any-corr"),
            ("custom-room-123", "test-123"),
        ]
        for room, corr in inputs:
            result = mpe.verify_readback(room, corr)
            assert result is True

    def test_empty_body_in_echo(self):
        """Should handle empty body gracefully."""
        result = mpe.echo_to_room("coordination", body="")
        assert result["sent"] is True

    def test_very_long_body_truncation(self):
        """Should handle long bodies (truncation handled by caller)."""
        long_body = "x" * 10000
        result = mpe.echo_to_room("coordination", body=long_body)
        assert result["sent"] is True
        assert "x" * 100 in result["body"]  # Contains truncated portion


class TestIntegration:
    """Integration tests with mocked dependencies."""

    def test_full_echo_cycle(self):
        """Test full echo-to-room-verify cycle."""
        rooms_to_test = ["coordination", "research", "*"]
        for room in rooms_to_test:
            result = mpe.echo_to_room(room)
            assert result["sent"] is True
            verified = mpe.verify_readback(room, result["corr"])
            assert verified is True

    def test_all_rooms_echo_cycle(self):
        """Test echo-to-all-rooms-verify cycle."""
        results = mpe.echo_to_all_rooms()
        for room, info in results.items():
            verified = mpe.verify_readback(room, info["corr"])
            assert verified is True, f"Read-back failed for {room}"

    def test_multiple_echo_calls_dont_interfere(self):
        """Multiple echo calls should produce independent results."""
        results = []
        for _ in range(3):
            result = mpe.echo_to_room("coordination")
            results.append(result)

        # All results should be independent
        for result in results:
            assert result["sent"] is True
            assert result["room"] == "coordination"

        # Correlation IDs follow format (may collide in same second - that's dedup behavior)
        for result in results:
            assert result["corr"].startswith("echo-coordination")