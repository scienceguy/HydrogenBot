#!/usr/bin/env python3
"""GAP65-14: Unit tests for tools/continuity_monitor.py."""

import sys

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import continuity_monitor as cm  # noqa: E402


class TestHeaderValues:
    def test_basic_key_value(self):
        assert cm.header_values(["key1=value1", "key2=value2"]) == {"key1": "value1", "key2": "value2"}

    def test_empty_lines_skipped(self):
        assert cm.header_values(["key1=value1", "", "key2=value2"]) == {"key1": "value1", "key2": "value2"}

    def test_no_equals_skipped(self):
        assert cm.header_values(["key1=value1", "noequals", "key2=value2"]) == {"key1": "value1", "key2": "value2"}

    def test_key_with_space_skipped(self):
        assert cm.header_values(["key 1=value1", "key2=value2"]) == {"key2": "value2"}

    def test_empty_key_skipped(self):
        assert cm.header_values(["=value", "key2=value2"]) == {"key2": "value2"}

    def test_value_stripped(self):
        assert cm.header_values(["key1=  value1  "]) == {"key1": "value1"}

    def test_empty_list(self):
        assert cm.header_values([]) == {}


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


class TestTailLine:
    def test_basic(self):
        assert cm.tail_line(["a", "b", "c"]) == "c"

    def test_trailing_empty(self):
        assert cm.tail_line(["a", "b", ""]) == "b"

    def test_all_empty(self):
        assert cm.tail_line(["", ""]) is None

    def test_empty_list(self):
        assert cm.tail_line([]) is None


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


class TestSignalOpenInQueue:
    def test_signal_open(self):
        assert cm.signal_open_in_queue(["## S-123 some text"], "S-123") is True

    def test_signal_closed(self):
        assert cm.signal_open_in_queue(["## S-123 CLOSED"], "S-123") is False

    def test_signal_not_found(self):
        assert cm.signal_open_in_queue(["## S-456 some text"], "S-123") is None

    def test_empty_signal(self):
        assert cm.signal_open_in_queue([], None) is None

    def test_invalid_signal(self):
        assert cm.signal_open_in_queue([], "not-a-signal") is None


class TestRunHeaderCheck:
    def test_success(self, monkeypatch, tmp_path):
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        monkeypatch.setattr("subprocess.run", lambda *a, **k: R())
        ok, notes = cm.run_header_check(tmp_path, tmp_path / "q", tmp_path / "l")
        assert ok is True
        assert notes == []

    def test_failure_with_notes(self, monkeypatch, tmp_path):
        class R:
            returncode = 1
            stdout = "note1\nnote2"
            stderr = ""
        monkeypatch.setattr("subprocess.run", lambda *a, **k: R())
        ok, notes = cm.run_header_check(tmp_path, tmp_path / "q", tmp_path / "l")
        assert ok is False
        assert notes == ["note1", "note2"]

    def test_os_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr("subprocess.run", lambda *a, **k: (_ for _ in ()).throw(OSError("no such file")))
        ok, notes = cm.run_header_check(tmp_path, tmp_path / "q", tmp_path / "l")
        assert ok is False
        assert len(notes) == 1
        assert "OSError" in notes[0]


class TestCollectDrift:
    def test_all_clean(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cm, "git_head", lambda repo: "abc1234")
        q = tmp_path / "queue.md"
        q.write_text("<!-- CONTINUITY-HEADER:START\nhead=abc1234\nledger_tail_line=line1\nledger_tail_sig=S-123\n<!-- CONTINUITY-HEADER:END -->\n")
        l = tmp_path / "ledger.md"
        l.write_text("### S-123 some text\nline1\n")
        o = tmp_path / "obj.txt"
        o.write_text("objective text\n")
        s = tmp_path / "snapshot.txt"
        s.write_text("line1")
        monkeypatch.setattr(cm, "SNAPSHOT", s)
        monkeypatch.setattr(cm, "run_header_check", lambda *a, **k: (True, []))
        head, ledger_tail, header, ok, obj_tail, drift = cm.collect_drift(repo=tmp_path, queue=q, ledger=l, objective=o)
        assert head == "abc1234"
        assert ledger_tail == "line1"
        assert ok is True
        assert drift == []

    def test_missing_head(self, monkeypatch, tmp_path):
        monkeypatch.setattr("subprocess.run", lambda *a, **k: type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})())
        q = tmp_path / "queue.md"
        q.write_text("<!-- CONTINUITY-HEADER:START\nhead=abc1234\n<!-- CONTINUITY-HEADER:END -->\n")
        l = tmp_path / "ledger.md"
        l.write_text("### S-123 some text\nline1\n")
        s = tmp_path / "snapshot.txt"
        s.write_text("line1")
        monkeypatch.setattr(cm, "SNAPSHOT", s)
        monkeypatch.setattr(cm, "run_header_check", lambda *a, **k: (True, []))
        head, _, header, ok, _, drift = cm.collect_drift(repo=tmp_path, queue=q, ledger=l, objective=tmp_path / "obj.txt")
        assert head is None
        assert ok is True


class TestMain:
    def test_no_args(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["continuity_monitor.py"])
        monkeypatch.setattr(cm, "collect_drift", lambda *a, **k: (None, None, {}, True, None, []))
        rc = cm.main([])
        assert rc == 0
