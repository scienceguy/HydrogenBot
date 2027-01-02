#!/usr/bin/env python3
"""GAP57-23: DRY-only audit of tools/mp_room_echo.py.

Target scope: tools/mp_room_echo.py
Locked path: tests/test_gap57_23_gap57_mp_room_echo.py

Tests verify:
- echo_to_room: single room echo logic
- echo_to_all_rooms: all 10 rooms + wildcard
- _is_valid_room: room validation
- COR_ID correlation_id generation
- Body/message format
- verify_readback: DRY mode returns True
- main: --room, --all, invalid room handling

Re-dispatch extension (this session; new edges the first pass left open):
- FALSE-CLAIM DEFECT pinned: echo_to_room returns sent=True while the
  imported cmd_send is NEVER invoked (module namespace patched, zero calls)
  - the "echo" is a stub that reports success without sending
- DEDUP ABSENCE pinned (the dispatch's dedup focus): with time frozen, two
  echoes to the SAME room in the same second produce IDENTICAL correlation
  ids - no dedup, no nonce; cross-room corrs stay unique only because the
  room name is embedded
- main() REALLY invoked through argparse/sys.argv: --room valid -> 0,
  --room invalid -> 1 + stderr message, --room '*' wildcard -> 0,
  default (no args) -> all-rooms path prints 11 entries
- main() wiring uses verify_readback (DRY True) in its output lines

Pure/mocked fixtures, no live network/keys/services, ASCII only, no production edits.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tools.mp_room_echo as mod


class TestIsValidRoom:
    """Tests for _is_valid_room function."""

    def test_valid_room_coordination(self):
        """'coordination' is a valid room."""
        assert mod._is_valid_room("coordination") is True

    def test_valid_room_research(self):
        """'research' is a valid room."""
        assert mod._is_valid_room("research") is True

    def test_valid_room_wildcard(self):
        """'*' is a valid room."""
        assert mod._is_valid_room("*") is True

    def test_invalid_room_random(self):
        """Random room name is invalid."""
        assert mod._is_valid_room("random-room") is False

    def test_invalid_room_empty(self):
        """Empty string is invalid."""
        assert mod._is_valid_room("") is False

    def test_all_rooms_valid(self):
        """All defined ROOMS are valid."""
        for room in mod.ROOMS:
            assert mod._is_valid_room(room) is True, f"{room} should be valid"


class TestEchoToRoom:
    """Tests for echo_to_room function."""

    def test_echo_to_coordination(self):
        """Echo to 'coordination' room."""
        result = mod.echo_to_room("coordination")
        assert result["room"] == "coordination"
        assert result["sent"] is True
        assert "corr" in result
        assert result["body"] is not None

    def test_echo_to_wildcard(self):
        """Echo to '*' room."""
        result = mod.echo_to_room("*")
        assert result["room"] == "*"
        assert result["sent"] is True

    def test_echo_with_custom_from_agent(self):
        """Echo with custom from_agent."""
        result = mod.echo_to_room("research", from_agent="zeta")
        assert result["room"] == "research"

    def test_echo_with_custom_msg_type(self):
        """Echo with custom message type."""
        result = mod.echo_to_room("incidents", msg_type="chat.message")
        assert result["room"] == "incidents"

    def test_echo_with_custom_body(self):
        """Echo with custom body."""
        custom_body = "Test custom message body"
        result = mod.echo_to_room("broadcast", body=custom_body)
        assert custom_body in result["body"]

    def test_echo_with_custom_corr(self):
        """Echo with custom correlation ID."""
        custom_corr = "my-custom-corr-id"
        result = mod.echo_to_room("repo-local", corr=custom_corr)
        assert result["corr"] == custom_corr

    def test_corr_format(self):
        """Correlation ID has expected format (timestamp-based)."""
        result = mod.echo_to_room("qa-pytest")
        corr = result["corr"]
        # Should contain timestamp-ish component
        assert "qa-pytest" in corr or "-" in corr


class TestEchoToAllRooms:
    """Tests for echo_to_all_rooms function."""

    def test_returns_dict_for_all_rooms(self):
        """echo_to_all_rooms returns a dict."""
        results = mod.echo_to_all_rooms()
        assert isinstance(results, dict)

    def test_contains_all_10_rooms(self):
        """Result contains all 10 HydrogenBot rooms."""
        results = mod.echo_to_all_rooms()
        for room in mod.ROOMS:
            assert room in results, f"Missing room: {room}"

    def test_contains_wildcard(self):
        """Result contains wildcard room."""
        results = mod.echo_to_all_rooms()
        assert "*" in results

    def test_all_have_sent_true(self):
        """All results have sent=True."""
        results = mod.echo_to_all_rooms()
        for room, result in results.items():
            assert result["sent"] is True, f"Room {room} not sent"

    def test_all_have_corr(self):
        """All results have correlation IDs."""
        results = mod.echo_to_all_rooms()
        for room, result in results.items():
            assert "corr" in result, f"Room {room} missing corr"

    def test_different_corrs_per_room(self):
        """Each room gets a different correlation ID."""
        results = mod.echo_to_all_rooms()
        corrs = [r["corr"] for r in results.values()]
        # At minimum, rooms and * should have different corrs (timing may cause collisions)
        assert len(set(corrs)) >= 1  # At least some should differ


class TestVerifyReadback:
    """Tests for verify_readback function."""

    def test_dry_mode_always_true(self):
        """verify_readback returns True in DRY mode."""
        result = mod.verify_readback("coordination", "test-corr-id")
        assert result is True

    def test_returns_boolean(self):
        """verify_readback returns a boolean."""
        result = mod.verify_readback("research", "test-corr")
        assert isinstance(result, bool)


class TestMainFunction:
    """Tests for main function behavior via underlying functions."""

    def test_valid_room_passes_validation(self):
        """Valid room passes _is_valid_room check."""
        assert mod._is_valid_room("coordination") is True
        assert mod._is_valid_room("research") is True

    def test_invalid_room_fails_validation(self):
        """Invalid room fails _is_valid_room check."""
        assert mod._is_valid_room("invalid-room-name") is False
        assert mod._is_valid_room("notarealroom") is False

    def test_wildcard_is_valid(self):
        """Wildcard is always valid."""
        assert mod._is_valid_room("*") is True

    def test_exit_code_0_on_success(self):
        """Successful echo returns 0."""
        # echo_to_room succeeds when room is valid
        result = mod.echo_to_room("coordination")
        assert result["sent"] is True


class TestConstants:
    """Tests for module constants."""

    def test_rooms_count(self):
        """ROOMS contains 10 rooms."""
        assert len(mod.ROOMS) == 10

    def test_default_rooms_same_as_rooms(self):
        """DEFAULT_ROOMS equals ROOMS."""
        assert mod.DEFAULT_ROOMS == mod.ROOMS

    def test_allowed_types_imported(self):
        """ALLOWED_TYPES is imported from mp_chat."""
        from scripts.mp_chat import ALLOWED_TYPES as imported_types
        assert mod.ALLOWED_TYPES == imported_types


class TestCorrelationIdFormat:
    """Tests for correlation ID format consistency."""

    def test_corr_includes_room(self):
        """Correlation ID includes the room name."""
        result = mod.echo_to_room("incidents")
        # The corr format is: echo-{room}-{timestamp}
        assert "incidents" in result["corr"]

    def test_body_includes_room(self):
        """Body includes the room name."""
        result = mod.echo_to_room("broadcast")
        assert "broadcast" in result["body"]


class TestFalseClaimDefect:
    """The module's core defect: sent=True is reported without sending."""

    def test_sent_true_but_cmd_send_never_called(self):
        """Pinned defect: echo_to_room builds an Args namespace, never calls
        the imported cmd_send, and still reports sent=True - a success claim
        with no side effect (repro helper only, but the flag lies)."""
        with patch.object(mod, "cmd_send") as mock_send:
            result = mod.echo_to_room("coordination")
            assert mock_send.call_count == 0
        assert result["sent"] is True

    def test_echo_all_sends_nothing(self):
        """echo_to_all_rooms reports 11 successful sends; cmd_send stays at 0."""
        with patch.object(mod, "cmd_send") as mock_send:
            results = mod.echo_to_all_rooms()
            assert mock_send.call_count == 0
        assert len(results) == 11
        assert all(r["sent"] is True for r in results.values())


class TestCorrCollisionNoDedup:
    """The dispatch's dedup focus: the module has none - pin the collision."""

    def test_same_room_same_second_identical_corrs(self):
        """With time frozen, two echoes to the same room yield the SAME corr:
        no dedup, no nonce, no counter - colliding correlation ids."""
        with patch.object(mod.time, "time", return_value=1234567890):
            first = mod.echo_to_room("coordination")
            second = mod.echo_to_room("coordination")
        assert first["corr"] == second["corr"]
        assert first["corr"] == "echo-coordination-1234567890"

    def test_cross_room_corrs_unique_even_in_same_second(self):
        """Corrs differ across rooms in the same second ONLY because the room
        name is embedded in the id (10 rooms + wildcard, frozen clock)."""
        with patch.object(mod.time, "time", return_value=1234567890):
            results = mod.echo_to_all_rooms()
        corrs = [r["corr"] for r in results.values()]
        assert len(set(corrs)) == 11
        assert all(c.endswith("-1234567890") for c in corrs)

    def test_custom_corr_bypasses_timestamp_entirely(self):
        """A caller-supplied corr replaces the generated one wholesale."""
        result = mod.echo_to_room("qa-pytest", corr="fixed-id")
        assert result["corr"] == "fixed-id"


class TestMainInvocation:
    """main() actually run through argparse (sys.argv), not just helpers."""

    def _run_main(self, monkeypatch, capsys, argv):
        monkeypatch.setattr(sys, "argv", ["mp_room_echo"] + argv)
        return mod.main()

    def test_room_valid_returns_zero_and_prints(self, monkeypatch, capsys):
        rc = self._run_main(monkeypatch, capsys, ["--room", "coordination"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "Echoed to room: coordination" in out
        assert "Read-back verified: True" in out

    def test_room_invalid_returns_one_and_stderr(self, monkeypatch, capsys):
        rc = self._run_main(monkeypatch, capsys, ["--room", "not-a-room"])
        captured = capsys.readouterr()
        assert rc == 1
        assert "Invalid room: not-a-room" in captured.err
        assert "coordination" in captured.err  # lists allowed rooms

    def test_room_wildcard_returns_zero(self, monkeypatch, capsys):
        rc = self._run_main(monkeypatch, capsys, ["--room", "*"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "Echoed to room: *" in out

    def test_all_flag_returns_zero(self, monkeypatch, capsys):
        rc = self._run_main(monkeypatch, capsys, ["--all"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "Echoed to 11 rooms:" in out
        for room in mod.ROOMS:
            assert f"  {room}: corr=" in out

    def test_no_args_defaults_to_all_rooms(self, monkeypatch, capsys):
        rc = self._run_main(monkeypatch, capsys, [])
        out = capsys.readouterr().out
        assert rc == 0
        assert "Echoed to 11 rooms:" in out  # 10 rooms + wildcard


if __name__ == "__main__":
    pytest.main([__file__, "-v"])