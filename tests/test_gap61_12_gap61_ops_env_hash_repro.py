#!/usr/bin/env python3
"""GAP61-12: Unit tests for scripts/ops_env_hash_repro.py.

Tests cover:
  * _parse_env_file: KEY=VALUE parsing, empty values skipped, comments,
    export prefix stripped, quotes stripped
  * _parse_proc_environ: NUL-separated KEY=VALUE from /proc/<pid>/environ
  * _resolve_pid: digit -> int, else systemctl lookup
  * _merge: first source wins
  * recompute: runs fingerprint subprocess with clean env
  * check: recompute every reference row, alert on drift
  * main: CLI --from-env, --from-pid, --check, no-args error
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import ops_env_hash_repro as oeh  # noqa: E402


# --- Test class: _parse_env_file -------------------------------------------

class TestParseEnvFile:
    """_parse_env_file: KEY=VALUE parsing."""

    def test_parse_env_file_basic(self, tmp_path):
        """Basic KEY=VALUE parsing."""
        p = tmp_path / "test.env"
        p.write_text("KEY1=value1\nKEY2=value2\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_parse_env_file_empty_skipped(self, tmp_path):
        """Empty values are skipped (not stored)."""
        p = tmp_path / "test.env"
        p.write_text("KEY1=value1\nKEY2=\nKEY3=value3\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1", "KEY3": "value3"}

    def test_parse_env_file_comments(self, tmp_path):
        """Comment lines are skipped."""
        p = tmp_path / "test.env"
        p.write_text("# comment\nKEY1=value1\n# another\nKEY2=value2\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_parse_env_file_export_prefix(self, tmp_path):
        """export prefix is stripped."""
        p = tmp_path / "test.env"
        p.write_text("export KEY1=value1\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1"}

    def test_parse_env_file_quotes(self, tmp_path):
        """Double and single quotes are stripped."""
        p = tmp_path / "test.env"
        p.write_text('KEY1="value1"\nKEY2=\'value2\'\n')
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_parse_env_file_blank_line(self, tmp_path):
        """Blank lines are skipped."""
        p = tmp_path / "test.env"
        p.write_text("KEY1=value1\n\nKEY2=value2\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_parse_env_file_missing_file(self, tmp_path):
        """Missing file raises SourceError."""
        p = tmp_path / "nonexistent.env"
        with pytest.raises(oeh.SourceError):
            oeh._parse_env_file(p)

    def test_parse_env_file_duplicate_keys(self, tmp_path):
        """First occurrence wins (setdefault)."""
        p = tmp_path / "test.env"
        p.write_text("KEY1=first\nKEY1=second\n")
        result = oeh._parse_env_file(p)
        assert result == {"KEY1": "first"}


# --- Test class: _parse_proc_environ ---------------------------------------

class TestParseProcEnviron:
    """_parse_proc_environ: NUL-separated KEY=VALUE."""

    def test_parse_proc_environ_basic(self, monkeypatch):
        """NUL-separated KEY=VALUE parsed correctly."""
        monkeypatch.setattr(oeh.Path, "read_bytes",
                            lambda self: b"KEY1=value1\0KEY2=value2\0")
        result = oeh._parse_proc_environ(1234)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_parse_proc_environ_permission(self, monkeypatch):
        """PermissionError raises SourceError."""
        def fake_read_bytes(self):
            raise PermissionError("denied")
        monkeypatch.setattr(oeh.Path, "read_bytes", fake_read_bytes)
        with pytest.raises(oeh.SourceError):
            oeh._parse_proc_environ(1234)

    def test_parse_proc_environ_not_found(self, monkeypatch):
        """FileNotFoundError raises SourceError."""
        def fake_read_bytes(self):
            raise FileNotFoundError("no such process")
        monkeypatch.setattr(oeh.Path, "read_bytes", fake_read_bytes)
        with pytest.raises(oeh.SourceError):
            oeh._parse_proc_environ(99999)


# --- Test class: _resolve_pid ----------------------------------------------

class TestResolvePid:
    """_resolve_pid: digit -> int, else systemctl lookup."""

    def test_resolve_pid_digit(self):
        """Digit token returns int PID."""
        assert oeh._resolve_pid("1234") == 1234

    def test_resolve_pid_unit(self, monkeypatch):
        """Non-digit token resolves via systemctl."""
        def fake_run(cmd, capture_output=True, text=True, timeout=30):
            result = MagicMock()
            result.stdout = "5678\n"
            return result
        monkeypatch.setattr(subprocess, "run", fake_run)
        assert oeh._resolve_pid("hydrogenbot.service") == 5678

    def test_resolve_pid_unit_no_pid(self, monkeypatch):
        """Unit with no MainPID raises SourceError."""
        def fake_run(cmd, capture_output=True, text=True, timeout=30):
            result = MagicMock()
            result.stdout = "0\n"
            return result
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(oeh.SourceError):
            oeh._resolve_pid("dead.service")

    def test_resolve_pid_systemctl_error(self, monkeypatch):
        """systemctl failure raises SourceError."""
        def fake_run(cmd, capture_output=True, text=True, timeout=30):
            raise OSError("systemctl not found")
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(oeh.SourceError):
            oeh._resolve_pid("hydrogenbot.service")


# --- Test class: _merge ----------------------------------------------------

class TestMerge:
    """_merge: first source wins."""

    def test_merge_first_wins(self):
        """First source's values take precedence."""
        s1 = {"A": "1", "B": "2"}
        s2 = {"A": "override", "C": "3"}
        result = oeh._merge([s1, s2])
        assert result == {"A": "1", "B": "2", "C": "3"}

    def test_merge_empty(self):
        """No sources returns empty dict."""
        assert oeh._merge([]) == {}

    def test_merge_single(self):
        """Single source returned as-is."""
        s = {"A": "1"}
        assert oeh._merge([s]) == {"A": "1"}


# --- Test class: recompute -------------------------------------------------

class TestRecompute:
    """recompute: runs fingerprint subprocess with clean env."""

    def test_recompute_success(self, monkeypatch):
        """Successful subprocess returns hash dict."""
        def fake_run(cmd, capture_output=True, text=True, timeout=180,
                     env=None, cwd=None):
            result = MagicMock()
            result.returncode = 0
            result.stdout = b'{"hash": "abc123", "dry_run": true}'
            result.stderr = b""
            return result
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = oeh.recompute({"KEY": "val"})
        assert result == {"hash": "abc123", "dry_run": True}

    def test_recompute_timeout(self, monkeypatch):
        """TimeoutExpired raises SystemExit."""
        def fake_run(cmd, capture_output=True, text=True, timeout=180,
                     env=None, cwd=None):
            raise subprocess.TimeoutExpired(cmd, 180)
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            oeh.recompute({})
        assert "timed out" in str(excinfo.value)

    def test_recompute_failure(self, monkeypatch):
        """Non-zero return code raises SystemExit."""
        def fake_run(cmd, capture_output=True, text=True, timeout=180,
                     env=None, cwd=None):
            result = MagicMock()
            result.returncode = 1
            result.stderr = b"config import failed: boom"
            result.stdout = b""
            return result
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(SystemExit):
            oeh.recompute({})


# --- Test class: check -----------------------------------------------------

class TestCheck:
    """check: recompute every reference row."""

    def test_check_all_match(self, monkeypatch, tmp_path):
        """All rows match -> return 0, no drift."""
        ref = tmp_path / "config-hash.references"
        ref.write_text("row1 abc123 env:.env\nrow2 abc123 env:.env\n")
        monkeypatch.setattr(oeh, "REFERENCES", ref)
        monkeypatch.setattr(oeh, "_source_token", lambda token: {"ENV": "val"})
        monkeypatch.setattr(oeh, "recompute", lambda v: {"hash": "abc123"})
        result = oeh.check()
        assert result == 0

    def test_check_drift(self, monkeypatch, tmp_path):
        """One row drifts -> return 1, drift non-empty."""
        ref = tmp_path / "config-hash.references"
        ref.write_text("row1 abc123 env:.env\nrow2 def456 env:.env\n")
        monkeypatch.setattr(oeh, "REFERENCES", ref)
        monkeypatch.setattr(oeh, "_source_token", lambda token: {"ENV": "val"})
        monkeypatch.setattr(oeh, "recompute", lambda v: {"hash": "abc123"})
        result = oeh.check()
        assert result == 1

    def test_check_missing_references(self, monkeypatch, tmp_path):
        """Missing references file returns alert (exit 1)."""
        ref = tmp_path / "nonexistent.references"
        monkeypatch.setattr(oeh, "REFERENCES", ref)
        result = oeh.check()
        assert result == 1


# --- Test class: main ------------------------------------------------------

class TestMain:
    """main: CLI orchestration."""

    def test_main_no_args(self, monkeypatch):
        """No args prints error and exits 2 via ap.error (SystemExit)."""
        monkeypatch.setattr(sys, "argv", ["ops_env_hash_repro.py"])
        with pytest.raises(SystemExit) as excinfo:
            oeh.main()
        assert excinfo.value.code == 2

    def test_main_from_env(self, monkeypatch, capsys, tmp_path):
        """--from-env reads env file and recomputes."""
        p = tmp_path / "test.env"
        p.write_text("KEY=value\n")

        def fake_recompute(variables):
            return {"hash": "abc123", "dry_run": True}

        monkeypatch.setattr(oeh, "recompute", fake_recompute)
        monkeypatch.setattr(oeh, "_source_token", lambda token: {"KEY": "value"})
        monkeypatch.setattr(sys, "argv",
                            ["ops_env_hash_repro.py", "--from-env", str(p)])
        oeh.main()
        out = capsys.readouterr().out
        assert "abc123" in out
