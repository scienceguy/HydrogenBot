#!/usr/bin/env python3
"""GAP59-01: Unit tests for scripts/bw_pull_secure_notes.py.

Tests cover:
  * _bw: runs bw CLI command, returns stdout, raises on error
  * get_session: returns BW_SESSION env or unlocks via bw unlock
  * slug: slugifies a string (non-alphanumeric to _, lowercase, strip _)
  * main: CLI entry point (mocked bw calls)
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bw_pull_secure_notes as bw  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_store_path(self):
        """STORE points to ~/.secrets/bw by default."""
        assert str(bw.STORE).endswith(".secrets/bw")

    def test_supabase_key_file(self):
        """SUPABASE_KEY_FILE points to ~/.secrets/supabase_service_key by default."""
        assert str(bw.SUPABASE_KEY_FILE).endswith(".secrets/supabase_service_key")

    def test_name_aliases(self):
        """NAME_ALIASES maps Supabase Service Key to Supabase API Key."""
        assert bw.NAME_ALIASES == {"Supabase Service Key": "Supabase API Key"}


# --- Test class: _bw ------------------------------------------------------

class TestBw:
    """_bw: runs bw CLI command, returns stdout, raises on error."""

    def test_bw_success(self, monkeypatch):
        """_bw runs bw command and returns stdout."""
        def fake_run(args, capture_output=True, text=True, env=None):
            class Result:
                returncode = 0
                stdout = '{"data": "value"}'
                stderr = ""
            return Result()
        monkeypatch.setattr(bw.subprocess, "run", fake_run)
        result = bw._bw("list", "items", "--session", "abc123")
        assert result == '{"data": "value"}'

    def test_bw_failure(self, monkeypatch):
        """_bw raises RuntimeError on non-zero return code."""
        def fake_run(args, capture_output=True, text=True, env=None):
            class Result:
                returncode = 1
                stdout = ""
                stderr = "not logged in"
            return Result()
        monkeypatch.setattr(bw.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="bw list items failed"):
            bw._bw("list", "items", "--session", "abc123")

    def test_bw_includes_session(self, monkeypatch):
        """_bw sets BW_SESSION env when session provided."""
        captured_env = {}
        def fake_run(args, capture_output=True, text=True, env=None):
            captured_env.update(env or {})
            class Result:
                returncode = 0
                stdout = "{}"
                stderr = ""
            return Result()
        monkeypatch.setattr(bw.subprocess, "run", fake_run)
        bw._bw("list", "items", "--session", "mysession")
        assert captured_env.get("BW_SESSION") == "mysession"


# --- Test class: get_session ----------------------------------------------

class TestGetSession:
    """get_session: returns BW_SESSION env or unlocks via bw unlock."""

    def test_get_session_from_env(self, monkeypatch):
        """get_session returns BW_SESSION env var when set."""
        monkeypatch.setenv("BW_SESSION", "mysession123")
        result = bw.get_session()
        assert result == "mysession123"

    def test_get_session_from_password(self, monkeypatch):
        """get_session unlocks via bw unlock when BW_PASSWORD set."""
        monkeypatch.delenv("BW_SESSION", raising=False)
        monkeypatch.setenv("BW_PASSWORD", "mypassword")
        fake_result = MagicMock()
        fake_result.returncode = 0
        fake_result.stdout = "unlocked_session_123"
        fake_result.stderr = ""
        monkeypatch.setattr(bw.subprocess, "run", lambda *args, **kwargs: fake_result)
        result = bw.get_session()
        assert result == "unlocked_session_123"

    def test_get_session_no_credentials(self, monkeypatch):
        """get_session exits when no credentials available."""
        monkeypatch.delenv("BW_SESSION", raising=False)
        monkeypatch.delenv("BW_PASSWORD", raising=False)
        with pytest.raises(SystemExit) as exc:
            bw.get_session()
        assert exc.value.code == 1
        assert "HBOT_ORCHESTRATOR_SID" not in str(exc.value)
        assert "HBOT_ORCHESTRATOR_SID" not in str(exc.value)


# --- Test class: slug -----------------------------------------------------

class TestSlug:
    """slug: slugifies a string (non-alphanumeric to _, lowercase, strip _)."""

    def test_slug_simple(self):
        """Simple string stays the same (lowercased)."""
        assert bw.slug("Hello") == "hello"

    def test_slug_with_spaces(self):
        """Spaces replaced with underscores."""
        assert bw.slug("Hello World") == "hello_world"

    def test_slug_with_special_chars(self):
        """Special characters replaced with underscores."""
        assert bw.slug("Hello@World!Test") == "hello_world_test"

    def test_slug_multiple_special(self):
        """Multiple special chars collapsed to single underscore."""
        assert bw.slug("Hello!!!World") == "hello_world"

    def test_slug_leading_trailing(self):
        """Leading/trailing underscores stripped."""
        assert bw.slug("  Hello World  ") == "hello_world"

    def test_slug_empty(self):
        """Empty string returns 'item'."""
        assert bw.slug("") == "item"

    def test_slug_only_special(self):
        """String with only special chars returns 'item'."""
        assert bw.slug("!!!") == "item"

    def test_slug_mixed(self):
        """Mixed case and special chars."""
        assert bw.slug("My Secure Note!") == "my_secure_note"


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI entry point (mocked bw calls)."""

    def test_main_success(self, monkeypatch, tmp_path, capsys):
        """main runs sync, get_session, list items, writes store files."""
        store_dir = tmp_path / "secrets" / "bw"
        monkeypatch.setattr(bw, "STORE", store_dir)
        monkeypatch.setenv("BW_SESSION", "mysession")

        # Mock bw calls
        def fake_bw(*args, session=None):
            if args[0] == "sync":
                return ""
            elif args[0] == "unlock":
                return "session123"
            elif args[0] == "list":
                return json.dumps([
                    {"type": 2, "name": "My Secret", "id": "id1", "notes": "secret_value"},
                ])
            return ""

        monkeypatch.setattr(bw.subprocess, "run", lambda *args, **kwargs: type("R", (), {"returncode": 0, "stdout": fake_bw(*args), "stderr": ""})())

        try:
            result = bw.main()
        except SystemExit as e:
            assert e.code == 0
        else:
            assert result == 0

        # Check that store dir was created
        assert store_dir.exists()
        # Check that index.json was created
        index_file = store_dir / "index.json"
        assert index_file.exists()
        index_data = json.loads(index_file.read_text())
        assert len(index_data) == 1
        assert index_data[0]["name"] == "My Secret"

    def test_main_bw_not_found(self, monkeypatch, capsys):
        """main exits with error when bw CLI not found."""
        def fake_run(args, capture_output=True, text=True, env=None):
            raise FileNotFoundError("bw not found")
        monkeypatch.setattr(bw.subprocess, "run", fake_run)
        monkeypatch.setenv("BW_SESSION", "mysession")
        with pytest.raises(SystemExit) as exc:
            bw.main()
        assert exc.value.code == 1
        assert "bw CLI not found" in str(exc.value)

