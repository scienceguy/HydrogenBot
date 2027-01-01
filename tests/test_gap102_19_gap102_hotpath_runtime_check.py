#!/usr/bin/env python3
"""GAP102-19 DRY-only extended audit: tests/test_gap102_19_gap102_hotpath_runtime_check.py

Tests for scripts/hotpath_runtime_check.py: verify public symbols and edge behavior.

Target scope: scripts/hotpath_runtime_check.py
Locked path: tests/test_gap102_19_gap102_hotpath_runtime_check.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import scripts.hotpath_runtime_check as hrc


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def mock_proc_path(tmp_path):
    """Create a mock /proc/sys directory structure."""
    proc_sys = tmp_path / "proc" / "sys"
    proc_sys.mkdir(parents=True)
    (proc_sys / "net").mkdir()
    (proc_sys / "net" / "ipv4").mkdir()
    (proc_sys / "net" / "core").mkdir()
    return tmp_path


# ============================================================================
# read_sysctl tests
# ============================================================================

class TestReadSysctl:
    """Tests for read_sysctl()."""

    def test_reads_valid_key(self, mock_proc_path):
        """Reads a valid sysctl value."""
        # Create mock sysctl file
        sysctl_path = mock_proc_path / "proc" / "sys" / "net" / "core" / "rmem_max"
        sysctl_path.write_text("4194304\n")
        
        with patch.object(Path, "read_text", return_value="4194304\n"):
            result = hrc.read_sysctl("net.core.rmem_max")
            assert result == 4194304

    def test_returns_none_for_missing_key(self, mock_proc_path):
        """Returns None when key does not exist."""
        with patch.object(Path, "read_text", side_effect=OSError("not found")):
            result = hrc.read_sysctl("net.core.nonexistent")
            assert result is None

    def test_parses_different_values(self, mock_proc_path):
        """Parses different integer values correctly."""
        test_cases = [
            ("0", 0),
            ("1", 1),
            ("4194304", 4194304),
            ("1000000", 1000000),
        ]
        for value, expected in test_cases:
            with patch.object(Path, "read_text", return_value=value + "\n"):
                assert hrc.read_sysctl("net.core.test_value") == expected

    def test_handles_whitespace(self, mock_proc_path):
        """Handles leading/trailing whitespace."""
        with patch.object(Path, "read_text", return_value="  4194304  \n"):
            result = hrc.read_sysctl("net.core.test_value")
            assert result == 4194304

    def test_returns_none_for_non_integer(self, mock_proc_path):
        """Returns None for non-integer content."""
        with patch.object(Path, "read_text", return_value="invalid\n"):
            result = hrc.read_sysctl("net.core.test_value")
            assert result is None


# ============================================================================
# check_import tests
# ============================================================================

class TestCheckImport:
    """Tests for check_import()."""

    def test_checks_import_module(self):
        """check_import works for existing module."""
        verdict, detail = hrc.check_import("json")
        assert verdict == "PASS"
        # json module has __version__ attribute
        assert isinstance(detail, str)

    def test_returns_missing_for_nonexistent_module(self):
        """Returns MISSING for nonexistent module."""
        verdict, detail = hrc.check_import("nonexistent_module_xyz_12345")
        assert verdict == "MISSING"
        assert "ModuleNotFoundError" in detail or "ImportError" in detail

    def test_uses_custom_importer(self):
        """Uses custom importer when provided."""
        mock_module = MagicMock()
        mock_module.__version__ = "1.2.3"
        
        verdict, detail = hrc.check_import("fake.module", importer=lambda x: mock_module)
        assert verdict == "PASS"
        assert "1.2.3" in detail

    def test_handles_import_exception(self):
        """Handles ImportError gracefully."""
        verdict, detail = hrc.check_import("builtins.nonexistent_thing_xyz")
        assert verdict == "MISSING"


# ============================================================================
# parse_offset tests
# ============================================================================

class TestParseOffset:
    """Tests for parse_offset()."""

    def test_parses_microseconds(self):
        """Parses microseconds offset."""
        assert hrc.parse_offset("Offset: -22us") == -22e-6
        assert hrc.parse_offset("Offset: 0us") == 0.0

    def test_parses_milliseconds(self):
        """Parses milliseconds offset."""
        assert hrc.parse_offset("Offset: +1.5ms") == 1.5e-3
        assert hrc.parse_offset("Offset: -50ms") == -50e-3
        assert hrc.parse_offset("Offset: 0ms") == 0.0

    def test_parses_seconds(self):
        """Parses seconds offset."""
        assert hrc.parse_offset("Offset: +2s") == 2.0
        assert hrc.parse_offset("Offset: -1s") == -1.0
        assert hrc.parse_offset("Offset: 0s") == 0.0

    def test_returns_none_for_no_match(self):
        """Returns None when no offset pattern found."""
        assert hrc.parse_offset("") is None
        assert hrc.parse_offset("no offset here") is None
        assert hrc.parse_offset("Offset: abc") is None

    def test_parses_simple_offset(self):
        """Parses simple offset without spaces."""
        result = hrc.parse_offset("Offset: +100ms")
        assert abs(result - 0.1) < 1e-10  # floating point comparison

    def test_parses_negative_offset(self):
        """Parses negative offset."""
        result = hrc.parse_offset("Offset: -1.5ms")
        assert abs(result - (-1.5e-3)) < 1e-10

    def test_parses_decimal_seconds(self):
        """Parses decimal seconds."""
        assert hrc.parse_offset("Offset: +0.001s") == 0.001
        assert hrc.parse_offset("Offset: -0.5s") == -0.5


# ============================================================================
# check_ntp tests
# ============================================================================

class TestCheckNtp:
    """Tests for check_ntp()."""

    def test_returns_pass_for_good_offset(self):
        """Returns PASS when offset is within limit."""
        mock_run = MagicMock()
        mock_run.return_value = MagicMock(
            stdout="Offset: +0.5ms\n",
            stderr="",
            returncode=0
        )
        
        verdict, detail = hrc.check_ntp(mock_run)
        assert verdict == "PASS"
        assert hrc.NTP_SERVER in detail

    def test_returns_fail_for_bad_offset(self):
        """Returns FAIL when offset exceeds limit."""
        mock_run = MagicMock()
        mock_run.return_value = MagicMock(
            stdout="Offset: +5ms\n",  # 5000us > 1000us limit
            stderr="",
            returncode=0
        )
        
        verdict, detail = hrc.check_ntp(mock_run)
        assert verdict == "FAIL"

    def test_handles_chronyc_timeout(self):
        """Handles chronyc timeout gracefully."""
        mock_run = MagicMock()
        mock_run.side_effect = subprocess.TimeoutExpired("chronyc", 10)
        
        verdict, detail = hrc.check_ntp(mock_run)
        # Should try timedatectl or return MISSING
        assert verdict in ("PASS", "FAIL", "MISSING", "NA")

    def test_handles_oserror(self):
        """Handles OSError when command not found."""
        mock_run = MagicMock()
        mock_run.side_effect = OSError("command not found")
        
        verdict, detail = hrc.check_ntp(mock_run)
        assert verdict in ("PASS", "FAIL", "MISSING", "NA")

    def test_detects_pinned_server(self):
        """Detects when NTP server is pinned."""
        mock_run = MagicMock()
        mock_run.return_value = MagicMock(
            stdout=f"Reference ID: {hrc.NTP_SERVER} (some text)\nOffset: +0.1ms\n",
            stderr="",
            returncode=0
        )
        
        verdict, detail = hrc.check_ntp(mock_run)
        assert "pinned" in detail


# ============================================================================
# probe_endpoint tests
# ============================================================================

class TestProbeEndpoint:
    """Tests for probe_endpoint()."""

    def test_returns_dict_with_host_port_options(self):
        """Returns dict with host, port, nodelay, quickack."""
        import socket
        
        # Create a local server for testing
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            
            result = hrc.probe_endpoint("127.0.0.1", port, timeout=1.0)
            
            assert "host" in result
            assert "port" in result
            assert "nodelay" in result
            assert "quickack" in result
            assert result["host"] == "127.0.0.1"
            assert result["port"] == port
            assert isinstance(result["nodelay"], bool)
        finally:
            srv.close()

    def test_raises_on_connection_refused(self):
        """Raises OSError when connection refused."""
        # Use a port that's not listening
        with pytest.raises(OSError):
            hrc.probe_endpoint("127.0.0.1", 59999, timeout=0.1)

    def test_uses_default_timeout(self):
        """Uses default 2.0s timeout when not specified."""
        import inspect
        sig = inspect.signature(hrc.probe_endpoint)
        timeout_param = sig.parameters["timeout"]
        assert timeout_param.default == 2.0


# ============================================================================
# build_rows tests
# ============================================================================

class TestBuildRows:
    """Tests for build_rows()."""

    def test_includes_import_checks(self):
        """Includes checks for uvloop and orjson imports."""
        rows = hrc.build_rows(probe=False)
        import_names = [r[0] for r in rows]
        assert "import uvloop" in import_names
        assert "import orjson" in import_names

    def test_includes_ntp_check(self):
        """Includes NTP offset check."""
        rows = hrc.build_rows(probe=False)
        ntp_found = any("ntp" in r[0].lower() for r in rows)
        assert ntp_found

    def test_includes_sysctl_checks(self):
        """Includes sysctl checks from SYSCTL_TARGETS."""
        rows = hrc.build_rows(probe=False)
        sysctl_found = any("sysctl" in r[0] for r in rows)
        assert sysctl_found

    def test_probe_false_skips_live_sockets(self):
        """With probe=False, skips live socket probes."""
        rows = hrc.build_rows(probe=False)
        import_names = [r[0] for r in rows]
        assert not any("live socket" in name for name in import_names)

    def test_returns_list_of_tuples(self):
        """Returns list of (item, verdict, detail) tuples."""
        rows = hrc.build_rows(probe=False)
        for row in rows:
            assert isinstance(row, tuple)
            assert len(row) == 3
            assert isinstance(row[0], str)  # item
            assert isinstance(row[1], str)  # verdict
            assert isinstance(row[2], str)  # detail


# ============================================================================
# print_rows tests
# ============================================================================

class TestPrintRows:
    """Tests for print_rows()."""

    def test_counts_fails(self, capsys):
        """Counts FAIL verdicts correctly."""
        rows = [
            ("item1", "PASS", "detail1"),
            ("item2", "FAIL", "detail2"),
            ("item3", "FAIL", "detail3"),
            ("item4", "PASS", "detail4"),
        ]
        count = hrc.print_rows(rows)
        assert count == 2

    def test_counts_missing(self, capsys):
        """Counts MISSING verdicts correctly."""
        rows = [
            ("item1", "MISSING", "detail1"),
            ("item2", "PASS", "detail2"),
        ]
        count = hrc.print_rows(rows)
        assert count == 1

    def test_zero_for_all_pass(self, capsys):
        """Returns 0 when all verdicts are PASS."""
        rows = [
            ("item1", "PASS", "detail1"),
            ("item2", "PASS", "detail2"),
        ]
        count = hrc.print_rows(rows)
        assert count == 0

    def test_ignores_na_verdict(self, capsys):
        """NA verdict doesn't count as bad."""
        rows = [
            ("item1", "NA", "detail1"),
            ("item2", "PASS", "detail2"),
        ]
        count = hrc.print_rows(rows)
        assert count == 0


# ============================================================================
# module constants tests
# ============================================================================

class TestModuleConstants:
    """Tests for module-level constants."""

    def test_sysctl_targets_format(self):
        """SYSCTL_TARGETS has correct format."""
        assert isinstance(hrc.SYSCTL_TARGETS, list)
        for item in hrc.SYSCTL_TARGETS:
            assert isinstance(item, tuple)
            assert len(item) == 4  # key, want, directive, note
            assert isinstance(item[0], str)  # key
            assert isinstance(item[1], (str, type(None)))  # want

    def test_client_sources_format(self):
        """CLIENT_SOURCES has correct format."""
        assert isinstance(hrc.CLIENT_SOURCES, list)
        for item in hrc.CLIENT_SOURCES:
            assert isinstance(item, tuple)
            assert len(item) == 2  # name, how
            assert isinstance(item[0], str)
            assert isinstance(item[1], str)

    def test_probe_endpoints_format(self):
        """PROBE_ENDPOINTS has correct format."""
        assert isinstance(hrc.PROBE_ENDPOINTS, list)
        for item in hrc.PROBE_ENDPOINTS:
            assert isinstance(item, tuple)
            assert len(item) == 3  # label, host, port
            assert isinstance(item[0], str)
            assert isinstance(item[1], str)
            assert isinstance(item[2], int)

    def test_ntp_server_defined(self):
        """NTP_SERVER is defined."""
        assert hasattr(hrc, "NTP_SERVER")
        assert hrc.NTP_SERVER == "169.254.169.254"

    def test_offset_limit_defined(self):
        """OFFSET_LIMIT_S is defined."""
        assert hasattr(hrc, "OFFSET_LIMIT_S")
        assert hrc.OFFSET_LIMIT_S == 0.001

    def test_offset_limit_reasonable(self):
        """OFFSET_LIMIT_S is less than 1 second."""
        assert hrc.OFFSET_LIMIT_S < 1.0


# ============================================================================
# Edge case tests
# ============================================================================

class TestEdgeCases:
    """Edge case tests."""

    def test_build_rows_returns_non_empty(self):
        """build_rows returns non-empty list."""
        rows = hrc.build_rows(probe=False)
        assert len(rows) > 0

    def test_print_rows_non_empty(self):
        """print_rows works with non-empty list."""
        rows = [
            ("item1", "PASS", "detail1"),
        ]
        count = hrc.print_rows(rows)
        assert count == 0

    def test_main_with_no_failures(self):
        """main() returns 0 when no failures."""
        # Create mock rows with all PASS
        with patch.object(hrc, 'build_rows', return_value=[
            ("item1", "PASS", "detail1"),
            ("item2", "PASS", "detail2"),
        ]):
            result = hrc.main([])
            assert result == 0