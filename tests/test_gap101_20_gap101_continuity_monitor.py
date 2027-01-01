#!/usr/bin/env python3
"""GAP101-20: Unit tests for tools/continuity_monitor.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits.
"""

import sys
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import continuity_monitor as cm  # noqa: E402


# ---------------------------------------------------------------- git_head

class TestGitHead:
    def test_success(self, monkeypatch, tmp_path):
        class R:
            returncode = 0
            stdout = "abc1234\n"
            stderr = ""
        monkeypatch.setattr("subprocess.run", lambda *a, **k: R())
        assert cm.git_head(tmp_path) == "abc1234"

    def test_failure(self, monkeypatch, tmp_path):
        class R:
            returncode = 1
            stdout = ""
            stderr = "not a git repo"
        monkeypatch.setattr("subprocess.run", lambda *a, **k: R())
        assert cm.git_head(tmp_path) is None

    def test_empty_stdout(self, monkeypatch, tmp_path):
        class R:
            returncode = 0
            stdout = "\n"
            stderr = ""
        monkeypatch.setattr("subprocess.run", lambda *a, **k: R())
        assert cm.git_head(tmp_path) is None

    def test_timeout_propagates(self, monkeypatch, tmp_path):
        # Source does NOT catch TimeoutExpired - it propagates.
        import subprocess as sp
        def fake_run(*args, **kwargs):
            raise sp.TimeoutExpired(cmd="git rev-parse", timeout=20)
        monkeypatch.setattr("subprocess.run", fake_run)
        with pytest.raises(sp.TimeoutExpired):
            cm.git_head(tmp_path)


# ---------------------------------------------------------------- read_lines

class TestReadLines:
    def test_read_file(self, tmp_path):
        p = tmp_path / "f.txt"
        p.write_text("a\nb\nc\n")
        assert cm.read_lines(p) == ["a", "b", "c"]

    def test_missing_file(self, tmp_path):
        assert cm.read_lines(tmp_path / "nope.txt") is None

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.txt"
        p.write_text("")
        assert cm.read_lines(p) == []


# ---------------------------------------------------------------- tail_line

class TestTailLine:
    def test_basic(self):
        assert cm.tail_line(["a", "b", "c"]) == "c"

    def test_trailing_empty(self):
        assert cm.tail_line(["a", "b", ""]) == "b"

    def test_all_empty(self):
        assert cm.tail_line(["", ""]) is None

    def test_empty_list(self):
        assert cm.tail_line([]) is None


# ---------------------------------------------------------------- last_heading

class TestLastHeading:
    def test_basic(self):
        sig, lineno = cm.last_heading(["# h1", "### S-123 some text", "# h2", "### S-456 other"])
        assert sig == "S-456"
        assert lineno == 4

    def test_no_heading(self):
        sig, lineno = cm.last_heading(["# h1", "just text"])
        assert sig is None
        assert lineno is None

    def test_no_signal_in_heading(self):
        sig, lineno = cm.last_heading(["### no signal here"])
        assert sig is None
        assert lineno == 1

    def test_s_mf_pattern(self):
        sig, lineno = cm.last_heading(["### S-MF123 some text"])
        assert sig == "S-MF123"

    def test_only_first_matched(self):
        # Signal regex needs word boundary; trailing digits only match S-NNN.
        sig, lineno = cm.last_heading(["### S-123x nope", "### S-456 ok"])
        assert sig == "S-456"
        assert lineno == 2


# ---------------------------------------------------------------- parse_header

class TestParseHeader:
    def test_basic_block(self):
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "head=abc1234\n"
                "sig=S-123\n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"head": "abc1234", "sig": "S-123"}

    def test_no_block(self):
        assert cm.parse_header("just some text") == {}

    def test_empty_block(self):
        text = "<!-- CONTINUITY-HEADER:START\n<!-- CONTINUITY-HEADER:END -->"
        assert cm.parse_header(text) == {}

    def test_lines_without_equals_skipped(self):
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "just text\n"
                "head=abc1234\n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"head": "abc1234"}

    def test_key_with_space_skipped(self):
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "head abc=abc1234\n"
                "sig=S-123\n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"sig": "S-123"}

    def test_empty_key_skipped(self):
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "=value\n"
                "sig=S-123\n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"sig": "S-123"}

    def test_value_stripped(self):
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "head=  abc1234  \n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"head": "abc1234"}

    def test_digit_key_skipped(self):
        # Source regex [a-z_]+ rejects keys with digits (key1, head2, etc.)
        text = ("<!-- CONTINUITY-HEADER:START\n"
                "key1=value1\n"
                "head=abc1234\n"
                "<!-- CONTINUITY-HEADER:END -->")
        assert cm.parse_header(text) == {"head": "abc1234"}


# ---------------------------------------------------------------- signal_open_in_queue

class TestSignalOpenInQueue:
    def test_signal_open(self):
        assert cm.signal_open_in_queue(["## S-123 some text"], "S-123") is True

    def test_signal_closed(self):
        assert cm.signal_open_in_queue(["## S-123 CLOSED"], "S-123") is False

    def test_signal_closed_case_insensitive(self):
        assert cm.signal_open_in_queue(["## S-123 closed"], "S-123") is False

    def test_signal_not_found(self):
        assert cm.signal_open_in_queue(["## S-456 some text"], "S-123") is None

    def test_empty_signal(self):
        assert cm.signal_open_in_queue([], None) is None

    def test_invalid_signal(self):
        assert cm.signal_open_in_queue([], "not-a-signal") is None

    def test_signal_s_mf_pattern(self):
        assert cm.signal_open_in_queue(["## S-MF123 open"], "S-MF123") is True

