#!/usr/bin/env python3
"""GAP59-04: Unit tests for scripts/discord_opencode_bridge.py.

Tests cover:
  * _read_secret: reads secret from file, returns None on error
  * _tmux_send: sends keystrokes via tmux, returns bool
  * _tmux_capture: captures tmux pane contents
  * _handle_command: help/status/gates/pause/resume/kill/log/unknown commands
  * Module constants: DISCORD_BOT_TOKEN_FILE, DISCORD_GUILD_ID_FILE,
    TRADER_TMUX_SESSION, BRIDGE_LISTEN_PORT, COMMAND_PREFIX
  * main: CLI entry point (mocked)
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import discord_opencode_bridge as dob  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_discord_bot_token_file(self):
        """DISCORD_BOT_TOKEN_FILE points to ~/.secrets/discord_bot_token."""
        assert str(dob.DISCORD_BOT_TOKEN_FILE).endswith(".secrets/discord_bot_token")

    def test_discord_guild_id_file(self):
        """DISCORD_GUILD_ID_FILE points to ~/.secrets/discord_guild_id."""
        assert str(dob.DISCORD_GUILD_ID_FILE).endswith(".secrets/discord_guild_id")

    def test_trader_tmux_session(self):
        """TRADER_TMUX_SESSION defaults to hydrogenbot-trader."""
        assert dob.TRADER_TMUX_SESSION == "hydrogenbot-trader"

    def test_bridge_listen_port(self):
        """BRIDGE_LISTEN_PORT defaults to 8767."""
        assert dob.BRIDGE_LISTEN_PORT == 8767

    def test_command_prefix(self):
        """COMMAND_PREFIX is !hb."""
        assert dob.COMMAND_PREFIX == "!hb"


# --- Test class: _read_secret --------------------------------------------

class TestReadSecret:
    """_read_secret: reads secret from file, returns None on error."""

    def test_read_secret_success(self, tmp_path):
        """Reads secret from existing file."""
        p = tmp_path / "secret.txt"
        p.write_text("mysecretvalue")
        result = dob._read_secret(p)
        assert result == "mysecretvalue"

    def test_read_secret_with_whitespace(self, tmp_path):
        """Strips whitespace from secret."""
        p = tmp_path / "secret.txt"
        p.write_text("  mysecretvalue  \n")
        result = dob._read_secret(p)
        assert result == "mysecretvalue"

    def test_read_secret_missing_file(self, tmp_path):
        """Returns None for missing file."""
        p = tmp_path / "missing.txt"
        assert not p.exists()
        result = dob._read_secret(p)
        assert result is None

    def test_read_secret_empty_file(self, tmp_path):
        """Returns None for empty file."""
        p = tmp_path / "empty.txt"
        p.write_text("")
        result = dob._read_secret(p)
        assert result is None

    def test_read_secret_whitespace_only(self, tmp_path):
        """Returns None for whitespace-only file."""
        p = tmp_path / "ws.txt"
        p.write_text("   \n")
        result = dob._read_secret(p)
        assert result is None

    def test_read_secret_permission_error(self, monkeypatch, tmp_path):
        """Returns None on PermissionError."""
        p = tmp_path / "secret.txt"
        p.write_text("secret")

        def fake_read_text(self, encoding=None):
            raise PermissionError("permission denied")

        monkeypatch.setattr(Path, "read_text", fake_read_text)
        result = dob._read_secret(p)
        assert result is None


# --- Test class: _tmux_send ---------------------------------------------

class TestTmuxSend:
    """_tmux_send: sends keystrokes via tmux."""

    def test_tmux_send_success(self, monkeypatch):
        """Returns True on successful tmux send-keys."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            class Result:
                returncode = 0
                stdout = ""
            return Result()
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_send("ls -la")
        assert result is True

    def test_tmux_send_failure(self, monkeypatch):
        """Returns False on non-zero return code."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise subprocess.CalledProcessError(1, cmd)
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_send("ls -la")
        assert result is False

    def test_tmux_send_file_not_found(self, monkeypatch):
        """Returns False when tmux not found."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise FileNotFoundError("tmux not found")
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_send("ls -la")
        assert result is False

    def test_tmux_send_timeout(self, monkeypatch):
        """Returns False on timeout."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise subprocess.TimeoutExpired(cmd, 5)
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_send("ls -la")
        assert result is False

    def test_tmux_send_command(self, monkeypatch):
        """Verifies correct tmux command is sent."""
        captured = {}
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            captured["args"] = cmd
            class Result:
                returncode = 0
                stdout = ""
            return Result()
        monkeypatch.setattr(subprocess, "run", fake_run)
        dob._tmux_send("hello world")
        assert captured["args"] == ["tmux", "send-keys", "-t", "hydrogenbot-trader", "hello world"]


# --- Test class: _tmux_capture -------------------------------------------

class TestTmuxCapture:
    """_tmux_capture: captures tmux pane contents."""

    def test_tmux_capture_success(self, monkeypatch):
        """Returns captured pane text."""
        fake_result = MagicMock()
        fake_result.returncode = 0
        fake_result.stdout = "line1\nline2\nline3"
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: fake_result)
        result = dob._tmux_capture()
        assert result == "line1\nline2\nline3"

    def test_tmux_capture_failure(self, monkeypatch):
        """Returns None on subprocess error."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise subprocess.CalledProcessError(1, cmd)
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_capture()
        assert result is None

    def test_tmux_capture_file_not_found(self, monkeypatch):
        """Returns None when tmux not found."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise FileNotFoundError("tmux not found")
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_capture()
        assert result is None

    def test_tmux_capture_timeout(self, monkeypatch):
        """Returns None on timeout."""
        def fake_run(cmd, capture_output=True, text=True, timeout=5, check=True):
            raise subprocess.TimeoutExpired(cmd, 5)
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = dob._tmux_capture()
        assert result is None


# --- Test class: _handle_command ------------------------------------------

class TestHandleCommand:
    """_handle_command: handles Discord commands."""

    def test_help(self):
        """Returns help text for help command."""
        result = dob._handle_command("help", "")
        assert "HydrogenBot Control Plane commands" in result
        assert "!hb status" in result
        assert "!hb gates" in result
        assert "!hb pause" in result
        assert "!hb resume" in result
        assert "!hb kill" in result
        assert "!hb log" in result

    def test_help_case_insensitive(self):
        """Help works with uppercase."""
        result = dob._handle_command("HELP", "")
        assert "HydrogenBot Control Plane commands" in result

    def test_status_no_tmux(self, monkeypatch):
        """Returns unable to read message when tmux fails."""
        monkeypatch.setattr(dob, "_tmux_capture", lambda: None)
        result = dob._handle_command("status", "")
        assert "Unable to read trader state" in result

    def test_status_with_tmux(self, monkeypatch):
        """Returns relevant lines from tmux capture."""
        monkeypatch.setattr(dob, "_tmux_capture", lambda: "cycle: running\norders_today: 5\npnl: 10.5\nother: stuff\nsignal: buy\nblock: none")
        result = dob._handle_command("status", "")
        assert "cycle: running" in result
        assert "orders_today: 5" in result
        assert "pnl: 10.5" in result
        assert "signal: buy" in result
        assert "block: none" in result
        assert "other: stuff" not in result

    def test_gates_success(self, monkeypatch, tmp_path):
        """Returns gate decision from gate log."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        gate_log = log_dir / "kalshi-gates.jsonl"
        gate_log.write_text(json.dumps({"decision": "pass", "reasons": ["reason1", "reason2"]}) + "\n")
        monkeypatch.setenv("GATES_LOG_FILE", str(gate_log))
        result = dob._handle_command("gates", "")
        assert "Last gate: pass" in result
        assert "reason1" in result
        assert "reason2" in result

    def test_gates_empty_log(self, monkeypatch, tmp_path):
        """Returns no gate log entries message."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        gate_log = log_dir / "kalshi-gates.jsonl"
        gate_log.write_text("")
        monkeypatch.setenv("GATES_LOG_FILE", str(gate_log))
        result = dob._handle_command("gates", "")
        assert "No gate log entries." in result

    def test_gates_missing_file(self, monkeypatch):
        """Returns unable to read message for missing gate log."""
        monkeypatch.setenv("GATES_LOG_FILE", "/nonexistent/path/gates.jsonl")
        result = dob._handle_command("gates", "")
        assert "Unable to read gate log" in result

    def test_gates_invalid_json(self, monkeypatch, tmp_path):
        """Returns unable to read message for invalid JSON."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        gate_log = log_dir / "kalshi-gates.jsonl"
        gate_log.write_text("not json\n")
        monkeypatch.setenv("GATES_LOG_FILE", str(gate_log))
        result = dob._handle_command("gates", "")
        assert "Unable to read gate log" in result

    def test_pause(self, monkeypatch):
        """Sends pause command via tmux."""
        captured = []
        def fake_send(keys):
            captured.append(keys)
            return True
        monkeypatch.setattr(dob, "_tmux_send", fake_send)
        result = dob._handle_command("pause", "")
        assert "pause_entries sent to trader." in result
        assert len(captured) == 2
        assert captured[0] == "C-c"
        assert "pause_entries" in captured[1]

    def test_resume(self, monkeypatch):
        """Sends resume command via tmux."""
        captured = []
        def fake_send(keys):
            captured.append(keys)
            return True
        monkeypatch.setattr(dob, "_tmux_send", fake_send)
        result = dob._handle_command("resume", "")
        assert "resume_entries sent to trader" in result
        assert len(captured) == 1
        assert "resume_entries" in captured[0]

    def test_kill(self, monkeypatch):
        """Sends halt command via tmux."""
        captured = []
        def fake_send(keys):
            captured.append(keys)
            return True
        monkeypatch.setattr(dob, "_tmux_send", fake_send)
        result = dob._handle_command("kill", "")
        assert "Emergency halt sent to trader." in result
        assert len(captured) == 2
        assert captured[0] == "C-c"
        assert "halt_all" in captured[1]

    def test_log_success(self, monkeypatch, tmp_path):
        """Returns last 5 lines of gate log."""
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        gate_log = log_dir / "kalshi-gates.jsonl"
        lines = [f"line {i}" for i in range(10)]
        gate_log.write_text("\n".join(lines) + "\n")
        monkeypatch.setenv("GATES_LOG_FILE", str(gate_log))
        result = dob._handle_command("log", "")
        assert "line 5" in result
        assert "line 9" in result
        assert "line 0" not in result

    def test_log_missing_file(self, monkeypatch):
        """Returns unable to read message for missing gate log."""
        monkeypatch.setenv("GATES_LOG_FILE", "/nonexistent/path/gates.jsonl")
        result = dob._handle_command("log", "")
        assert "Unable to read gate log" in result

    def test_unknown_command(self):
        """Returns unknown command message."""
        result = dob._handle_command("unknown_cmd", "some args")
        assert "Unknown command: unknown_cmd" in result
        assert "Type !hb help" in result

    def test_empty_command(self):
        """Empty command returns unknown command message."""
        result = dob._handle_command("", "")
        assert "Unknown command: " in result


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI entry point."""

    def test_main_missing_token(self, monkeypatch, caplog):
        """main raises SystemExit(1) when token missing."""
        monkeypatch.setattr(dob, "_read_secret", lambda p: None)
        monkeypatch.setattr(sys, "argv", ["discord_opencode_bridge.py"])
        with pytest.raises(SystemExit) as excinfo:
            dob.main()
        assert excinfo.value.code == 1
        assert "FATAL: Discord bot token not found" in caplog.text

    def test_main_creates_app(self, monkeypatch):
        """main creates app and runs."""
        monkeypatch.setattr(dob, "_read_secret", lambda p: "fake_token")
        app_instance = MagicMock()
        app_instance.router.add_get = MagicMock()
        app_instance.on_startup = []
        mock_app = MagicMock(return_value=app_instance)
        monkeypatch.setattr(dob.web, "Application", mock_app)
        monkeypatch.setattr(dob.web, "run_app", MagicMock())
        try:
            dob.main()
        except SystemExit:
            pass
        assert mock_app.called
        assert dob.web.run_app.called
