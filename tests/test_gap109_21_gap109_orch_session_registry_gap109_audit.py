#!/usr/bin/env python3
"""
GAP109-21: DRY-only edge audit of scripts/orch_session_registry.py.

No existing test file covers this module. New coverage (gaps):
  * resolve_session_id: CLI arg (with whitespace stripped), empty CLI falls to
    env, env set, env empty/whitespace falls to default, neither -> default
  * write_orchestrator_session_id: writes and returns True,
    idempotent same-value returns False (no write), creates parent dir,
    empty session_id raises ValueError, atomic tmp+os.replace, fsync called,
    write failure unlinks tmp and re-raises
  * main: exit 0 on success, exit 1 on error, prints already-correct message

Pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import orch_session_registry as osr  # noqa: E402


class TestResolveSessionIdEdgeCases:
    def test_cli_arg_with_whitespace_stripped(self):
        assert osr.resolve_session_id("  ses_abc  ") == "ses_abc"

    def test_cli_arg_empty_falls_to_env(self):
        with patch.dict(os.environ, {"HBOT_ORCHESTRATOR_SID": "ses_env"}, clear=True):
            assert osr.resolve_session_id("") == "ses_env"

    def test_cli_arg_none_uses_env(self):
        with patch.dict(os.environ, {"HBOT_ORCHESTRATOR_SID": "ses_env"}, clear=True):
            assert osr.resolve_session_id(None) == "ses_env"

    def test_env_set_returns_env(self):
        with patch.dict(os.environ, {"HBOT_ORCHESTRATOR_SID": "ses_env"}, clear=True):
            assert osr.resolve_session_id() == "ses_env"

    def test_env_empty_falls_to_default(self):
        with patch.dict(os.environ, {"HBOT_ORCHESTRATOR_SID": ""}, clear=True):
            assert osr.resolve_session_id() == osr.DEFAULT_ORCH_SID

    def test_env_whitespace_falls_to_default(self):
        with patch.dict(os.environ, {"HBOT_ORCHESTRATOR_SID": "   "}, clear=True):
            assert osr.resolve_session_id() == osr.DEFAULT_ORCH_SID

    def test_neither_returns_default(self):
        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("HBOT_ORCHESTRATOR_SID", None)
            assert osr.resolve_session_id() == osr.DEFAULT_ORCH_SID


class TestWriteOrchestratorSessionIdEdgeCases:
    def test_writes_and_returns_true(self, tmp_path):
        target = tmp_path / "session_id"
        written = osr.write_orchestrator_session_id(target, "ses_xyz")
        assert written is True
        assert target.read_text(encoding="utf-8").strip() == "ses_xyz"

    def test_idempotent_same_returns_false(self, tmp_path):
        target = tmp_path / "session_id"
        target.write_text("ses_same\n", encoding="utf-8")
        written = osr.write_orchestrator_session_id(target, "ses_same")
        assert written is False
        assert target.read_text(encoding="utf-8").strip() == "ses_same"

    def test_creates_parent_dir(self, tmp_path):
        target = tmp_path / "nested" / "session_id"
        osr.write_orchestrator_session_id(target, "ses_nested")
        assert target.read_text(encoding="utf-8").strip() == "ses_nested"

    def test_empty_session_id_raises(self, tmp_path):
        target = tmp_path / "session_id"
        with patch.object(osr, "resolve_session_id", return_value=""):
            with pytest.raises(ValueError):
                osr.write_orchestrator_session_id(target, "")

    def test_empty_none_resolved_raises(self, tmp_path):
        target = tmp_path / "session_id"
        with patch.object(osr, "resolve_session_id", return_value=""):
            with pytest.raises(ValueError):
                osr.write_orchestrator_session_id(target, None)

    def test_atomic_tmp_then_replace(self, tmp_path):
        target = tmp_path / "session_id"
        created = []

        real_mkstemp = tempfile.mkstemp

        def fake_mkstemp(prefix, dir):
            fd, path = real_mkstemp(prefix=prefix, dir=dir)
            created.append(path)
            return fd, path

        with patch("orch_session_registry.tempfile.mkstemp", side_effect=fake_mkstemp), \
             patch("orch_session_registry.os.replace") as mock_replace:
            osr.write_orchestrator_session_id(target, "ses_atomic")
            mock_replace.assert_called_once()
            # tmp file in same dir as target
            assert created[0].startswith(str(target.parent))

    def test_fsync_called(self, tmp_path):
        target = tmp_path / "session_id"
        with patch("orch_session_registry.os.fsync") as mock_fsync:
            osr.write_orchestrator_session_id(target, "ses_fsync")
            mock_fsync.assert_called()

    def test_write_failure_unlinks_tmp_and_reraises(self, tmp_path):
        target = tmp_path / "session_id"
        tmp_name = str(target.parent / ".session_id.tmp123")

        real_mkstemp = tempfile.mkstemp
        fd, real_tmp = real_mkstemp(dir=str(target.parent))
        os.close(fd)

        def fake_mkstemp(prefix, dir):
            return os.open(real_tmp, os.O_RDWR), real_tmp

        def fake_replace(src, dst):
            raise OSError("disk full")

        try:
            with patch("orch_session_registry.tempfile.mkstemp", side_effect=fake_mkstemp), \
                 patch("orch_session_registry.os.replace", side_effect=fake_replace), \
                 patch("orch_session_registry.os.unlink") as mock_unlink:
                with pytest.raises(OSError):
                    osr.write_orchestrator_session_id(target, "ses_fail")
                mock_unlink.assert_called_with(real_tmp)
        finally:
            try:
                os.unlink(real_tmp)
            except OSError:
                pass


class TestMainEdgeCases:
    def test_main_writes_and_returns_zero(self, tmp_path):
        target = tmp_path / "session_id"
        with patch.object(osr, "DEFAULT_TARGET", target), \
             patch.object(sys, "argv", ["prog", "--session-id", "ses_cli"]):
            rc = osr.main()
        assert rc == 0
        assert target.read_text(encoding="utf-8").strip() == "ses_cli"

    def test_main_already_correct_returns_zero(self, tmp_path):
        target = tmp_path / "session_id"
        target.write_text("ses_same\n", encoding="utf-8")
        with patch.object(osr, "DEFAULT_TARGET", target), \
             patch.object(sys, "argv", ["prog", "--session-id", "ses_same"]), \
             patch("builtins.print") as mock_print:
            rc = osr.main()
        assert rc == 0
        mock_print.assert_any_call("Already correct: ses_same (idempotent, no write)")

    def test_main_error_returns_one(self, tmp_path):
        target = tmp_path / "session_id"
        # Force an error: make parent unwritable by using a path in a
        # non-existent root we cannot create... instead mock write to raise.
        with patch.object(osr, "DEFAULT_TARGET", target), \
             patch.object(sys, "argv", ["prog", "--session-id", "ses_err"]), \
             patch.object(osr, "write_orchestrator_session_id",
                          side_effect=OSError("boom")), \
             patch("builtins.print") as mock_print:
            rc = osr.main()
        assert rc == 1
        mock_print.assert_any_call("ERROR: boom", file=sys.stderr)
