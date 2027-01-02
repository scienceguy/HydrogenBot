#!/usr/bin/env python3
"""GAP113-07: DRY-only DEEP edge audit of scripts/orch_session_registry.py.

No production edits. Pure/mocked fixtures: tmp_path, monkeypatch, patch;
no live network, keys, services or /run writes.

COVERAGE MAP (not duplicated):
- GAP109-21 (172 lines): resolve_session_id precedence (CLI stripped, empty
  CLI to env, env set, empty/whitespace env to default, neither to default);
  write happy path/idempotent/create parent; the empty-session ValueError
  only behind a mocked resolver; atomic tmp+os.replace (fake mkstemp);
  fsync called; replace-failure unlink via mocked replace; main exit 0/1 and
  messages (write mocked to raise).

FILLED BY THIS FILE (every case probed first, /tmp/opencode/gap113-07-probe/
probe.out). These are NEW edges, not restatements:
1. Real empty/whitespace-only session_id resolves to DEFAULT_ORCH_SID and
   writes it (returns True); the ValueError only exists behind a mocked
   resolver. Silent default clamp on "", "   ", "\\n\\t ".
2. Symlink aliasing: os.replace replaces a non-idempotent symlink itself, so
   the link becomes a regular file with the new SID while the symlink's real
   target keeps the old content (verified: link no longer a symlink, real
   file untouched); an idempotent symlink is preserved (returns False, still
   a symlink, target unchanged). The official SDK/Python docs confirm
   os.replace renames the link, not its target.
3. Target is a directory: real IsADirectoryError from os.replace, tmp file
   unlinked, directory untouched and empty.
4. Parent path is a file: real FileExistsError from mkdir(parents=True,
   exist_ok=True) before mkstemp, original file untouched.
5. fsync failure: tmp unlinked, target absent, OSError re-raised (the
   existing test mocks os.replace, not fsync).
6. No type coercion: a str target raises AttributeError on .parent; a
   non-str cli_sid (Path/int/bool) raises AttributeError on .strip().
7. Idempotence is by .strip() content: existing surrounding whitespace is
   left untouched (returns False, file unchanged); a whitespace-only existing
   file is rewritten (returns True, content becomes SID + "\\n").
8. Exact written format is SID.strip() + "\\n" (single trailing newline) and
   no .tmp files remain in the parent after a success.
9. Relative target (parent ".") writes into the cwd.
10. An env value padded with surrounding whitespace is stripped.
11. main with a real --target that is a directory or has a file parent prints
    "ERROR: ..." to stderr and returns 1 (the existing test mocks the write
    to raise OSError; these use real filesystem errors).
"""

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import orch_session_registry as osr  # noqa: E402


def _target(tmp_path, name="session_id"):
    return tmp_path / name


def _temps(tmp_path, name="session_id"):
    return sorted(p.name for p in tmp_path.glob(f".{name}.*"))


# --- 1. real empty/whitespace session_id clamps to the default --------------


class TestRealEmptySessionIdFallsBackToDefault:
    @pytest.mark.parametrize("sid", ["", "   ", "\n\t "])
    def test_empty_or_whitespace_session_id_writes_default(self, tmp_path, sid):
        target = _target(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            written = osr.write_orchestrator_session_id(target, sid)
        assert written is True
        assert target.read_text(encoding="utf-8") == osr.DEFAULT_ORCH_SID + "\n"


# --- 2. symlink aliasing (os.replace replaces the link, not its target) -----


class TestSymlinkAliasing:
    def test_non_idempotent_symlink_is_replaced_link_lost_real_target_untouched(
        self, tmp_path
    ):
        real = tmp_path / "real.txt"
        real.write_text("old\n", encoding="utf-8")
        link = tmp_path / "link.txt"
        os.symlink(real, link)

        written = osr.write_orchestrator_session_id(link, "ses_new")

        assert written is True
        assert link.is_symlink() is False
        assert link.read_text(encoding="utf-8") == "ses_new\n"
        assert real.read_text(encoding="utf-8") == "old\n"

    def test_idempotent_symlink_is_preserved(self, tmp_path):
        real = tmp_path / "real2.txt"
        real.write_text("ses_same\n", encoding="utf-8")
        link = tmp_path / "link2.txt"
        os.symlink(real, link)

        written = osr.write_orchestrator_session_id(link, "ses_same")

        assert written is False
        assert link.is_symlink() is True
        assert real.read_text(encoding="utf-8") == "ses_same\n"


# --- 3/4/5. real filesystem errors with tmp cleanup --------------------------


class TestRealFilesystemErrors:
    def test_target_directory_raises_is_a_directory_and_cleans_tmp(self, tmp_path):
        target = tmp_path / "dirtarget"
        target.mkdir()

        with pytest.raises(IsADirectoryError):
            osr.write_orchestrator_session_id(target, "ses_x")

        assert target.is_dir()
        assert _temps(tmp_path, "dirtarget") == []

    def test_parent_is_a_file_raises_file_exists(self, tmp_path):
        parent = tmp_path / "parentfile"
        parent.write_text("keep\n", encoding="utf-8")

        with pytest.raises(FileExistsError):
            osr.write_orchestrator_session_id(parent / "sid", "ses_x")

        assert parent.read_text(encoding="utf-8") == "keep\n"

    def test_fsync_failure_cleans_tmp_and_leaves_target_absent(self, tmp_path):
        target = _target(tmp_path)

        with patch.object(osr.os, "fsync", side_effect=OSError("fsync boom")):
            with pytest.raises(OSError, match="fsync boom"):
                osr.write_orchestrator_session_id(target, "ses_f")

        assert not target.exists()
        assert _temps(tmp_path, "session_id") == []


# --- 6. no type coercion ----------------------------------------------------


class TestNoTypeCoercion:
    def test_str_target_is_not_coerced_to_path(self, tmp_path):
        with pytest.raises(AttributeError, match="parent"):
            osr.write_orchestrator_session_id(
                str(tmp_path / "session_id"), "ses_x"
            )

    @pytest.mark.parametrize("sid", [Path("ses_p"), 123, True])
    def test_non_string_cli_sid_raises_attribute_error(self, sid):
        with pytest.raises(AttributeError, match="strip"):
            osr.resolve_session_id(sid)


# --- 7. idempotence by stripped content, no normalization --------------------


class TestIdempotenceTolerance:
    def test_surrounding_whitespace_in_existing_file_is_left_untouched(
        self, tmp_path
    ):
        target = _target(tmp_path)
        target.write_text("\n  ses_i  \n\n", encoding="utf-8")

        assert osr.write_orchestrator_session_id(target, "ses_i") is False
        assert target.read_text(encoding="utf-8") == "\n  ses_i  \n\n"

    def test_whitespace_only_existing_file_is_rewritten(self, tmp_path):
        target = _target(tmp_path)
        target.write_text("   \n", encoding="utf-8")

        assert osr.write_orchestrator_session_id(target, "ses_l") is True
        assert target.read_text(encoding="utf-8") == "ses_l\n"


# --- 8/9/10. format, cleanup, relative path, env padding ---------------------


class TestFormatCleanupRelativeEnv:
    def test_exact_format_and_no_tmp_leftovers_after_success(self, tmp_path):
        target = _target(tmp_path)

        assert osr.write_orchestrator_session_id(target, "ses_j") is True

        assert target.read_text(encoding="utf-8") == "ses_j\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["session_id"]

    def test_relative_target_uses_current_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        assert osr.write_orchestrator_session_id(Path("rel_sid"), "ses_rel") is True
        assert (tmp_path / "rel_sid").read_text(encoding="utf-8") == "ses_rel\n"

    def test_env_value_padded_with_whitespace_is_stripped(self):
        with patch.dict(
            os.environ, {"HBOT_ORCHESTRATOR_SID": "  ses_env  "}, clear=True
        ):
            assert osr.resolve_session_id() == "ses_env"


# --- 11. main with real filesystem errors -----------------------------------


class TestMainRealFilesystemErrors:
    def test_main_target_directory_returns_one_and_prints_error(
        self, tmp_path, capsys
    ):
        target = tmp_path / "dirtarget"
        target.mkdir()

        with patch.object(
            sys,
            "argv",
            ["prog", "--session-id", "ses_x", "--target", str(target)],
        ):
            rc = osr.main()

        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ""
        assert "ERROR:" in captured.err
        assert "Is a directory" in captured.err

    def test_main_parent_file_returns_one_and_prints_error(self, tmp_path, capsys):
        parent = tmp_path / "parentfile"
        parent.write_text("keep\n", encoding="utf-8")

        with patch.object(
            sys,
            "argv",
            ["prog", "--session-id", "ses_x", "--target", str(parent / "sid")],
        ):
            rc = osr.main()

        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ""
        assert "ERROR:" in captured.err
        assert "File exists" in captured.err