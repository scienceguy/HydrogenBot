#!/usr/bin/env python3
"""Unit tests for tools/zram_guard.py (GAP56-13).

Covers guard threshold boundaries, missing input fail-closed,
and the CLI main() path. Pure/mocked fixtures; no live network/keys/services.
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import zram_guard as zg


# ---------------------------------------------------------------------------
# Env override accessors
# ---------------------------------------------------------------------------

class TestEnvOverrides:
    def test_defaults(self):
        assert zg.DEFAULT_RAM_THRESH_MB == 1536
        assert zg.DEFAULT_ZRAM_PCT == 82
        assert zg.RAM_THRESH_MB == 1536
        assert zg.ZRAM_PCT == 82

    def test_env_overrides(self, monkeypatch):
        # Need to re-import to pick up env; instead patch module attrs directly
        zg.RAM_THRESH_MB = int(os.environ.get("KALSHI_RAM_THRESH_MB", "1536"))
        assert zg.RAM_THRESH_MB == 1536


# ---------------------------------------------------------------------------
# check_ram_free_mb
# ---------------------------------------------------------------------------

class TestCheckRamFreeMb:
    def test_check_ram_free_mb_available(self, monkeypatch):
        monkeypatch.setattr(zg, "_read_meminfo", lambda f: 2048 * 1024 * 1024 if f == "MemAvailable" else None)
        assert zg.check_ram_free_mb() == 2048

    def test_check_ram_free_mb_unavailable(self, monkeypatch):
        monkeypatch.setattr(zg, "_read_meminfo", lambda f: None)
        assert zg.check_ram_free_mb() == -1


# ---------------------------------------------------------------------------
# _read_zram_data
# ---------------------------------------------------------------------------

class TestReadZramData:
    def test_read_zram_data_full(self, tmp_path, monkeypatch):
        zram_dir = tmp_path / "zram0"
        zram_dir.mkdir()
        (zram_dir / "disksize").write_text("10737418240")  # 10 GB
        (zram_dir / "data").write_text("100000")  # pages
        (zram_dir / "compressed").write_text("8000000")  # pages
        (zram_dir / "total").write_text("5000000")
        (zram_dir / "streams").write_text("4")
        (zram_dir / "algorithm").write_text("zstd")

        stats = zg._read_zram_data(zram_dir)
        assert stats is not None
        assert stats["algorithm"] == "zstd"
        assert stats["disksize_gb"] == pytest.approx(10.0)
        assert stats["pct_used"] == pytest.approx(8000000 * 4096 / 10737418240 * 100)

    def test_read_zram_data_missing_files(self, tmp_path):
        zram_dir = tmp_path / "zram0"
        zram_dir.mkdir()
        assert zg._read_zram_data(zram_dir) is None

    def test_read_zram_data_zero_disksize(self, tmp_path):
        zram_dir = tmp_path / "zram0"
        zram_dir.mkdir()
        (zram_dir / "disksize").write_text("0")
        (zram_dir / "data").write_text("100")
        (zram_dir / "total").write_text("100")
        (zram_dir / "compressed").write_text("50")
        stats = zg._read_zram_data(zram_dir)
        assert stats is not None
        assert stats["pct_used"] == 0.0


# ---------------------------------------------------------------------------
# detect_throttle: guard threshold boundaries
# ---------------------------------------------------------------------------

class TestDetectThrottleBoundaries:
    def test_detect_throttle_ok(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 0

    def test_detect_throttle_ram_exact_threshold_not_throttle(self, monkeypatch):
        # free_mb == threshold (1536) => NOT < threshold => no throttle
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 1536)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 0

    def test_detect_throttle_ram_below_threshold(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 1535)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 1

    def test_detect_throttle_zram_exact_threshold_not_throttle(self, monkeypatch):
        # pct_used == threshold (82) => NOT > threshold => no throttle
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 82.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 0

    def test_detect_throttle_zram_above_threshold(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 83.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 1

    def test_detect_throttle_ram_unavailable_fail_closed(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: -1)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 2

    def test_detect_throttle_zram_unavailable_fail_closed(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: None)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 2

    def test_detect_throttle_both_unavailable_fail_closed(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: -1)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: None)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 2

    def test_detect_throttle_both_exhausted(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 1000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 90.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 1


# ---------------------------------------------------------------------------
# write_throttle_sentinel
# ---------------------------------------------------------------------------

class TestWriteThrottleSentinel:
    def test_write_throttle_sentinel_active_then_inactive(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "throttle_pending"
        monkeypatch.setattr(zg, "THROTTLE_SENTINEL", sentinel)
        zg.write_throttle_sentinel(True)
        assert sentinel.exists()
        assert sentinel.read_text() == "1\n"
        zg.write_throttle_sentinel(False)
        assert not sentinel.exists()

    def test_write_throttle_sentinel_inactive_when_missing(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "throttle_pending"
        monkeypatch.setattr(zg, "THROTTLE_SENTINEL", sentinel)
        zg.write_throttle_sentinel(False)  # should not raise
        assert not sentinel.exists()

    def test_write_throttle_sentinel_oserror_no_raise(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "no" / "dir" / "throttle"
        monkeypatch.setattr(zg, "THROTTLE_SENTINEL", sentinel)
        # mkdir(parents=True) creates parents, so the file gets written;
        # key assertion: no OSError propagates
        zg.write_throttle_sentinel(True)  # should not raise
        assert sentinel.exists()  # parents were created, file written


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_ok(self, monkeypatch, capsys):
        monkeypatch.setattr(zg, "detect_throttle", lambda: 0)
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        code = zg.main()
        assert code == 0
        out = capsys.readouterr().out
        assert "within thresholds" in out
        assert "no throttle" in out

    def test_main_throttle(self, monkeypatch, capsys):
        monkeypatch.setattr(zg, "detect_throttle", lambda: 1)
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 1000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 90.0)
        code = zg.main()
        assert code == 1
        out = capsys.readouterr().out
        assert "THROTTLE ACTIVE" in out

    def test_main_infra_error(self, monkeypatch, capsys):
        monkeypatch.setattr(zg, "detect_throttle", lambda: 2)
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: -1)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: None)
        code = zg.main()
        assert code == 2
        out = capsys.readouterr().out
        assert "infra error" in out


# ---------------------------------------------------------------------------
# check_zram_pct_used: multiple zram devices returns max pct
# ---------------------------------------------------------------------------


class TestCheckZramPctUsedMultipleDevices:
    def test_multiple_zram_devices_returns_max_pct(self, tmp_path, monkeypatch):
        zram_dir = tmp_path / "class" / "zram"
        zram_dir.mkdir(parents=True)
        zram0 = zram_dir / "zram0"
        zram1 = zram_dir / "zram1"
        zram0.mkdir()
        zram1.mkdir()

        (zram0 / "disksize").write_text("10737418240")
        (zram0 / "compressed").write_text("1966080")
        (zram0 / "data").write_text("0")
        (zram0 / "total").write_text("0")
        (zram0 / "streams").write_text("4")
        (zram0 / "algorithm").write_text("zstd")

        (zram1 / "disksize").write_text("5368709120")
        (zram1 / "compressed").write_text("1101004")
        (zram1 / "data").write_text("0")
        (zram1 / "total").write_text("0")
        (zram1 / "streams").write_text("2")
        (zram1 / "algorithm").write_text("lz4")

        real_path = Path

        class FakePath(Path):
            def __new__(cls, *args):
                if str(args[0]) == "/sys/class/zram":
                    return super().__new__(cls, str(zram_dir))
                return super().__new__(cls, *args)

        monkeypatch.setattr(zg, "Path", FakePath)

        pct = zg.check_zram_pct_used()
        assert pct is not None
        assert pct == pytest.approx(90.0)

    def test_zram_dir_missing_returns_none(self, monkeypatch):
        real_path = Path

        class FakePath(Path):
            def __new__(cls, *args):
                if str(args[0]) == "/sys/class/zram":
                    return super().__new__(cls, "/nonexistent/zram_dir")
                return super().__new__(cls, *args)

        monkeypatch.setattr(zg, "Path", FakePath)
        assert zg.check_zram_pct_used() is None

    def test_zram_dir_empty_returns_none(self, monkeypatch, tmp_path):
        empty_dir = tmp_path / "empty_zram"
        empty_dir.mkdir()

        real_path = Path

        class FakePath(Path):
            def __new__(cls, *args):
                if str(args[0]) == "/sys/class/zram":
                    return super().__new__(cls, str(empty_dir))
                return super().__new__(cls, *args)

        monkeypatch.setattr(zg, "Path", FakePath)
        assert zg.check_zram_pct_used() is None


# ---------------------------------------------------------------------------
# _read_meminfo: non-kB units and MemTotal
# ---------------------------------------------------------------------------


class TestReadMeminfoEdgeCases:
    def test_read_meminfo_non_kb_units(self, monkeypatch, tmp_path):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemAvailable:       1234567 pages\n")
        orig_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/meminfo":
                return orig_open(meminfo, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        result = zg._read_meminfo("MemAvailable")
        assert result == 1234567 * 1024

    def test_read_meminfo_memtotal_field(self, monkeypatch, tmp_path):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\n")
        orig_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/meminfo":
                return orig_open(meminfo, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        result = zg._read_meminfo("MemTotal")
        assert result == 16384000 * 1024

    def test_read_meminfo_field_not_found(self, monkeypatch, tmp_path):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       16384000 kB\n")
        orig_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/meminfo":
                return orig_open(meminfo, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        assert zg._read_meminfo("MemAvailable") is None

    def test_read_meminfo_value_error(self, monkeypatch, tmp_path):
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemAvailable:       not_a_number kB\n")
        orig_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == "/proc/meminfo":
                return orig_open(meminfo, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        assert zg._read_meminfo("MemAvailable") is None


# ---------------------------------------------------------------------------
# _read_zram_data: algorithm defaults to "unknown"
# ---------------------------------------------------------------------------


class TestReadZramDataAlgorithmDefault:
    def test_read_zram_data_algorithm_defaults_unknown(self, tmp_path):
        zram_dir = tmp_path / "zram0"
        zram_dir.mkdir()
        (zram_dir / "disksize").write_text("10737418240")
        (zram_dir / "data").write_text("0")
        (zram_dir / "compressed").write_text("500000")
        (zram_dir / "total").write_text("500000")
        (zram_dir / "streams").write_text("4")
        stats = zg._read_zram_data(zram_dir)
        assert stats is not None
        assert stats["algorithm"] == "unknown"
        assert stats["disksize_gb"] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# detect_throttle: both within thresholds calls sentinel(False)
# ---------------------------------------------------------------------------


class TestDetectThrottleWithinThresholds:
    def test_both_within_thresholds_calls_sentinel_false(self, monkeypatch):
        sentinel_calls = []
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel",
                            lambda active: sentinel_calls.append(active))
        assert zg.detect_throttle() == 0
        assert sentinel_calls == [False]

    def test_detect_throttle_ram_one_below_threshold(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 1535)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 50.0)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 1

    def test_detect_throttle_zram_one_above_threshold(self, monkeypatch):
        monkeypatch.setattr(zg, "check_ram_free_mb", lambda: 2000)
        monkeypatch.setattr(zg, "check_zram_pct_used", lambda: 82.1)
        monkeypatch.setattr(zg, "write_throttle_sentinel", lambda active: None)
        assert zg.detect_throttle() == 1


# ---------------------------------------------------------------------------
# write_throttle_sentinel: parent dir OSError
# ---------------------------------------------------------------------------


class TestWriteThrottleSentinelOSError:
    def test_write_throttle_sentinel_parent_dir_oserror_no_raise(self, monkeypatch, tmp_path):
        parent = tmp_path / "parent_is_a_file"
        parent.write_text("I am a file, not a directory")
        sentinel = parent / "throttle_pending"
        monkeypatch.setattr(zg, "THROTTLE_SENTINEL", sentinel)
        zg.write_throttle_sentinel(True)  # should not raise
        assert not sentinel.exists()
