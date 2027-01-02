#!/usr/bin/env python3
"""GAP106-20: tools/ledger_append.py - EDGE audit beyond the existing suites.

Existing coverage (NOT duplicated here):
  tests/test_ledger_append.py (3): append lands + returns count, two concurrent
      processes both land, append waits for a held lock.
  tests/test_gap49_09_gap49_ledger_append_locking.py (22): trailing-newline
      add/no-double, empty entry creates file + returns 0, multiline counts,
      existing bytes preserved, utf8 roundtrip, blank lines not stripped,
      missing trailing newline glues (GAP pinned), return value vs splitlines,
      exclusive lock then release, release when write raises, lock exclusion
      probe, concurrent threads no lost/partial lines, CLI text/file/neither
      (rc 2, nothing written)/precedence/missing file in existing dir, missing
      parent dir (GAP pinned), directory target (GAP pinned).

This file fills ONLY the edges those leave open:

  CLI            missing --path is an argparse SystemExit(2) with usage (a
                 DIFFERENT rc-2 path than "give --text or --file", which prints
                 no usage and returns 2); --text "" is not "no entry": it
                 creates the target, appends nothing and reports 0 lines; a
                 --file source missing or a directory raises an UNGUARDED
                 traceback (exit 1) - gap recorded, not asserted as contract;
                 a --file source with a trailing newline does NOT get a second
                 newline appended (no double) and yields the same line count
  append (fn)    appending to a DIRECTORY raises IsADirectoryError unguarded;
                 appending with a missing parent raises FileNotFoundError
                 unguarded; appending to an EXISTING empty file with a
                 non-empty entry creates "entry\n" and returns 1; the lock is
                 the target file itself - NO sidecar .lock file is created

DRY-only: pure fixtures, tmp_path, temp dirs, no live network/keys/services,
no production source edits. ASCII-only source.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/ledger_append.py")
_spec = importlib.util.spec_from_file_location("gap106_ledger_append", TOOL_PATH)
la = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(la)


def _run_main(argv):
    """Run main(argv) capturing stdout/stderr; returns (rc, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = la.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# CLI: argparse exit path vs the hand-rolled rc-2 path; empty text quirk
# ---------------------------------------------------------------------------

class TestCliArgparseEdges:
    def test_missing_path_is_argparse_exit_2_with_usage(self, tmp_path, capsys):
        # Distinct from the "give --text or --file" rc 2: argparse prints a
        # usage line and raises SystemExit(2) instead of returning 2.
        with pytest.raises(SystemExit) as ei:
            la.main(["--text", "x"])

        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "usage:" in err
        assert "--path" in err

    def test_empty_text_appends_nothing_but_creates_the_target(self, tmp_path, capsys):
        # GAP/current behavior: --text "" is a real (empty) entry, not "no
        # entry": the target is created, zero bytes are written and the count
        # is 0. Pinned so a future "treat empty as absent" change is visible.
        target = tmp_path / "a.md"

        rc, out, err = _run_main(["--path", str(target), "--text", ""])

        assert rc == 0
        assert err == ""
        assert target.exists()
        assert target.read_text() == ""
        assert "0 lines after append" in out

    def test_file_source_with_trailing_newline_does_not_double_it(self, tmp_path, capsys):
        # The entry rule adds "\n" only when missing, so a source already
        # ending in "\n" is appended byte-for-byte and the count matches the
        # source's own line count (no blank line gained).
        src = tmp_path / "src.txt"
        src.write_text("line1\nline2\n")
        target = tmp_path / "dst.md"

        rc, out, _ = _run_main(["--path", str(target), "--file", str(src)])

        assert rc == 0
        assert target.read_text() == "line1\nline2\n"
        assert "2 lines after append" in out

    def test_file_source_without_trailing_newline_gets_one_appended(self, tmp_path, capsys):
        # The destination gets the newline the entry rule adds, so the source
        # and destination differ by exactly that one trailing newline.
        src = tmp_path / "src.txt"
        src.write_text("line1\nline2")  # no trailing newline
        target = tmp_path / "dst.md"

        rc, out, _ = _run_main(["--path", str(target), "--file", str(src)])

        assert rc == 0
        assert target.read_text() == "line1\nline2\n"
        assert "2 lines after append" in out


# ---------------------------------------------------------------------------
# CLI: unguarded source errors (recorded gaps, not asserted as contracts)
# ---------------------------------------------------------------------------

class TestCliUnguardedSourceErrors:
    def test_cli_missing_source_file_raises_unguarded(self, tmp_path, capsys):
        # GAP/current behavior: a --file that does not exist propagates
        # FileNotFoundError out of main (traceback, exit 1) with no friendly
        # message or exit code. Pinned as observed; a fix would turn this into
        # a clean rc 2/1 and update this test.
        missing = tmp_path / "nope.txt"

        with pytest.raises(FileNotFoundError):
            la.main(["--path", str(tmp_path / "dst.md"), "--file", str(missing)])

    def test_cli_source_is_directory_raises_unguarded(self, tmp_path, capsys):
        # GAP/current behavior: a directory as --file source raises
        # IsADirectoryError unguarded (the source read is not guarded, only
        # the target-directory CLI path was documented in gap49_09).
        with pytest.raises(IsADirectoryError):
            la.main(["--path", str(tmp_path / "dst.md"), "--file", str(tmp_path)])


# ---------------------------------------------------------------------------
# append (function) edges: directory target, missing parent, empty source file
# ---------------------------------------------------------------------------

class TestAppendEdges:
    def test_append_to_directory_raises_unguarded(self, tmp_path):
        # GAP/current behavior: os.open(O_RDWR) on a directory raises
        # IsADirectoryError before any lock; the CLI documents this crash but
        # the function itself has no guard. Pinned as observed.
        with pytest.raises(IsADirectoryError):
            la.append(str(tmp_path), "x\n")

    def test_append_missing_parent_raises_unguarded(self, tmp_path):
        # GAP/current behavior: a missing parent directory raises
        # FileNotFoundError from os.open; the CLI documents the crash but the
        # function has no guard and creates no directories. Pinned as observed.
        with pytest.raises(FileNotFoundError):
            la.append(str(tmp_path / "nodir" / "x.md"), "x\n")

    def test_append_to_existing_empty_file_with_entry(self, tmp_path):
        # An existing 0-byte target is not "no file": the entry is written with
        # its newline and the count starts from 1.
        target = tmp_path / "empty.md"
        target.write_text("")

        count = la.append(str(target), "x")

        assert count == 1
        assert target.read_text() == "x\n"

    def test_append_creates_no_sidecar_lock_file(self, tmp_path):
        # The lock is taken on the TARGET file itself (fcntl.flock on the same
        # fd), so no .lock sidecar appears next to it - the documented design.
        target = tmp_path / "lock.md"
        target.write_text("old\n")

        la.append(str(target), "new\n")

        assert sorted(p.name for p in tmp_path.iterdir()) == ["lock.md"]
        assert target.read_text() == "old\nnew\n"