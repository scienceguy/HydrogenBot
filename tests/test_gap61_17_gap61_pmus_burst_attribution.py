#!/usr/bin/env python3
"""GAP61-17: Unit tests for scripts/pmus_burst_attribution.py.

Tests cover:
  * parse_tcp_sockets: IPv4 /proc/net/tcp parsing, port filter (hex),
    inode/state/uid extraction, missing file, malformed lines
  * parse_tcp6_sockets: IPv6 /proc/net/tcp6 parsing with bracket format
  * find_pid_by_inode: /proc/*/fd/ symlink scan, socket:[inode] match,
    permission/file-not-found skipped, not found returns None
  * attribute_one_shot: orchestrates socket parse, inode->PID map,
    per-second counting, empty sockets early return
  * main: CLI --one-shot/--service/--port/--duration, no-args prints help
  * Pure/mocked fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import os
import sys
import time
from collections import defaultdict, Counter
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import pmus_burst_attribution as pba  # noqa: E402


# --- Test class: parse_tcp_sockets -----------------------------------------

class TestParseTcpSockets:
    """parse_tcp_sockets: IPv4 /proc/net/tcp parsing."""

    def test_parse_tcp_sockets_basic(self, tmp_path):
        """Basic parsing with one matching socket (41790 = 0xA33E)."""
        content = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "   0: 01020304:A33E 00000000:0000 0A 0 0 0 0 0 0 0 12345\n"
        )
        p = tmp_path / "tcp"
        p.write_text(content)
        result = pba.parse_tcp_sockets(str(p), 41790)  # 41790 = 0xA33E
        assert len(result) == 1
        assert result[0]["inode"] == "12345"
        assert result[0]["family"] == "inet"
        assert result[0]["state"] == 10

    def test_parse_tcp_sockets_different_port(self, tmp_path):
        """Socket with different port is not returned."""
        content = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "   0: 01020304:1F90 00000000:0000 0A 0 0 0 0 0 0 0 12345\n"
        )
        p = tmp_path / "tcp"
        p.write_text(content)
        result = pba.parse_tcp_sockets(str(p), 41790)
        assert result == []

    def test_parse_tcp_sockets_missing_file(self):
        """Missing file returns empty list."""
        result = pba.parse_tcp_sockets("/nonexistent/proc/net/tcp", 41790)
        assert result == []

    def test_parse_tcp_sockets_header_only(self, tmp_path):
        """Header-only file returns empty list."""
        p = tmp_path / "tcp"
        p.write_text("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n")
        result = pba.parse_tcp_sockets(str(p), 41790)
        assert result == []

    def test_parse_tcp_sockets_malformed_line(self, tmp_path):
        """Malformed lines are skipped."""
        content = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "garbage line without enough fields\n"
            "   0: 01020304:A33E 00000000:0000 0A 0 0 0 0 0 0 0 12345\n"
        )
        p = tmp_path / "tcp"
        p.write_text(content)
        result = pba.parse_tcp_sockets(str(p), 41790)
        assert len(result) == 1

    def test_parse_tcp_sockets_bad_port_hex(self, tmp_path):
        """Line with unparseable port hex is skipped."""
        content = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "   0: 01020304:ZZZZ 00000000:0000 0A 0 0 0 0 0 0 0 12345\n"
        )
        p = tmp_path / "tcp"
        p.write_text(content)
        result = pba.parse_tcp_sockets(str(p), 41790)
        assert result == []

    def test_parse_tcp_sockets_uid_extraction(self, tmp_path):
        """UID is extracted correctly."""
        content = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            "   0: 01020304:A33E 00000000:0000 0A 0 0 3 0 0 0 0 12345\n"
        )
        p = tmp_path / "tcp"
        p.write_text(content)
        result = pba.parse_tcp_sockets(str(p), 41790)
        assert result[0]["uid"] == 3


# --- Test class: parse_tcp6_sockets ----------------------------------------

class TestParseTcp6Sockets:
    """parse_tcp6_sockets: IPv6 /proc/net/tcp6 parsing."""

    def test_parse_tcp6_sockets_basic(self, tmp_path):
        """Basic parsing with IPv6 bracket address format."""
        ipv6_addr = "0000:0000:0000:0000:0000:0000:0000:0001"
        content = (
            "  sl  local_address                         rem_address                         st   tx_queue   rx_queue   tr   tm->when   retrnsmt   uid  timeout   inode\n"
            f"   0: [{ipv6_addr}]:A33E 0000:0000:0000:0000:0000:0000:0000:0000:0000  0A 0 0 0 0 0 0 0 12346\n"
        )
        p = tmp_path / "tcp6"
        p.write_text(content)
        result = pba.parse_tcp6_sockets(str(p), 41790)
        assert len(result) == 1
        assert result[0]["inode"] == "12346"
        assert result[0]["family"] == "inet6"

    def test_parse_tcp6_sockets_missing_file(self):
        """Missing file returns empty list."""
        result = pba.parse_tcp6_sockets("/nonexistent/proc/net/tcp6", 41790)
        assert result == []

    def test_parse_tcp6_sockets_no_port_match(self, tmp_path):
        """Non-matching port returns empty list."""
        ipv6_addr = "0000:0000:0000:0000:0000:0000:0000:0001"
        content = (
            "  sl  local_address                         rem_address                         st   tx_queue   rx_queue   tr   tm->when   retrnsmt   uid  timeout   inode\n"
            f"   0: [{ipv6_addr}]:1F90 0000:0000:0000:0000:0000:0000:0000:0000:0000  0A 0 0 0 0 0 0 0 12346\n"
        )
        p = tmp_path / "tcp6"
        p.write_text(content)
        result = pba.parse_tcp6_sockets(str(p), 41790)
        assert result == []


# --- Test class: find_pid_by_inode -----------------------------------------

class TestFindPidByInode:
    """find_pid_by_inode: /proc/*/fd/ symlink scan."""

    def test_find_pid_by_inode_found(self, monkeypatch):
        """Matching socket:[inode] symlink returns the PID."""
        monkeypatch.setattr(os, "listdir", lambda path: ["1234", "5678"] if path == "/proc" else ["0", "1"])

        def fake_readlink(path):
            if path == "/proc/1234/fd/0":
                return "socket:[12345]"
            if path == "/proc/5678/fd/0":
                return "socket:[99999]"
            raise OSError("no such link")

        monkeypatch.setattr(os, "readlink", fake_readlink)
        assert pba.find_pid_by_inode("12345") == 1234

    def test_find_pid_by_inode_not_found(self, monkeypatch):
        """No matching socket symlink returns None."""
        monkeypatch.setattr(os, "listdir", lambda path: ["1234"] if path == "/proc" else ["0"])

        def fake_readlink(path):
            if path == "/proc/1234/fd/0":
                return "socket:[99999]"
            raise OSError("no such link")

        monkeypatch.setattr(os, "readlink", fake_readlink)
        assert pba.find_pid_by_inode("12345") is None

    def test_find_pid_by_inode_permission_skipped(self, monkeypatch):
        """PermissionError on fd dir is skipped."""
        monkeypatch.setattr(os, "listdir", lambda path: ["1234"] if path == "/proc" else (_ for _ in ()).throw(PermissionError("denied")))

        def fake_readlink(path):
            raise OSError("no such link")

        monkeypatch.setattr(os, "readlink", fake_readlink)
        assert pba.find_pid_by_inode("12345") is None

    def test_find_pid_by_inode_non_numeric_entries_skipped(self, monkeypatch):
        """Non-numeric /proc entries are skipped."""
        monkeypatch.setattr(os, "listdir", lambda path: ["1234", "self", "thread-self"] if path == "/proc" else ["0"])

        def fake_readlink(path):
            if path == "/proc/1234/fd/0":
                return "socket:[12345]"
            raise OSError("no such link")

        monkeypatch.setattr(os, "readlink", fake_readlink)
        assert pba.find_pid_by_inode("12345") == 1234


# --- Test class: attribute_one_shot ----------------------------------------

class TestAttributeOneShot:
    """attribute_one_shot: orchestrates attribution loop."""

    def test_attribute_one_shot_empty_sockets(self, monkeypatch):
        """No sockets returns empty dicts immediately."""
        monkeypatch.setattr(pba, "parse_tcp_sockets", lambda *a, **k: [])
        monkeypatch.setattr(pba, "parse_tcp6_sockets", lambda *a, **k: [])
        monkeypatch.setattr(time, "time", lambda: 0)
        monkeypatch.setattr(time, "sleep", lambda *a, **k: None)
        per_sec, process_attr = pba.attribute_one_shot(41790, duration=1)
        assert per_sec == {}
        assert process_attr == {}

    def test_attribute_one_shot_with_sockets(self, monkeypatch):
        """Sockets are counted per second and attributed to PIDs."""
        monkeypatch.setattr(pba, "parse_tcp_sockets", lambda *a, **k: [
            {"inode": "12345", "family": "inet"}
        ])
        monkeypatch.setattr(pba, "parse_tcp6_sockets", lambda *a, **k: [])
        monkeypatch.setattr(pba, "find_pid_by_inode", lambda inode: 1234 if inode == "12345" else None)
        times = [0.0]
        def fake_time():
            times[0] += 1
            return times[0]
        monkeypatch.setattr(time, "time", fake_time)
        sleeps = []
        monkeypatch.setattr(time, "sleep", lambda *a: sleeps.append(a[0]))
        per_sec, process_attr = pba.attribute_one_shot(41790, duration=2)
        assert process_attr.get(1234, 0) == 2  # counted in both seconds


# --- Test class: main ------------------------------------------------------

class TestMain:
    """main: CLI orchestration."""

    def test_main_no_args_prints_help(self, monkeypatch, capsys):
        """No flags prints help and returns."""
        monkeypatch.setattr(sys, "argv", ["pmus_burst_attribution.py"])
        pba.main()  # main() prints help and returns (doesn't exit)
        out = capsys.readouterr().out
        assert "usage:" in out.lower() or "pmus_burst" in out.lower()

    def test_main_one_shots(self, monkeypatch, capsys):
        """--one-shot runs attribution."""
        monkeypatch.setattr(pba, "attribute_one_shot", lambda port, duration: ({}, {}))
        monkeypatch.setattr(sys, "argv", ["pmus_burst_attribution.py", "--one-shot", "--duration", "1"])
        pba.main()
        out = capsys.readouterr().out
        assert "One-shot Attribution Results" in out

    def test_main_service_mode(self, monkeypatch, capsys):
        """--service prints service mode message."""
        monkeypatch.setattr(sys, "argv", ["pmus_burst_attribution.py", "--service", "--duration", "1"])
        pba.main()
        out = capsys.readouterr().out
        assert "Service mode" in out

    def test_main_service_and_one_shot(self, monkeypatch, capsys):
        """--service --one-shot runs attribution."""
        monkeypatch.setattr(pba, "attribute_one_shot", lambda port, duration: ({}, {}))
        monkeypatch.setattr(sys, "argv", ["pmus_burst_attribution.py", "--service", "--one-shot", "--duration", "1"])
        pba.main()
        out = capsys.readouterr().out
        assert "Service mode" in out
        assert "One-shot Attribution Results" in out

    def test_main_custom_port(self, monkeypatch, capsys):
        """--port passes the custom port to attribute_one_shot."""
        captured = {}
        def fake_attr(port, duration):
            captured["port"] = port
            return {}, {}
        monkeypatch.setattr(pba, "attribute_one_shot", fake_attr)
        monkeypatch.setattr(sys, "argv", ["pmus_burst_attribution.py", "--one-shot", "--port", "9999", "--duration", "1"])
        pba.main()
        assert captured["port"] == 9999
