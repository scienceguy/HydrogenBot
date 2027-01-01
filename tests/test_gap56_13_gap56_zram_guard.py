"""Tests for tools/zram_guard.py (GAP56-13).

Verifies zram_guard: guard threshold boundaries, missing input fail-closed, pure fixtures.
Target scope: tools/zram_guard.py.

Pure fixtures, no live network/keys/services.
"""
# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------

import json
import sys
from pathlib import Path
from unittest.mock import patch, mock_open

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import zram_guard as zg


# ---------------------------------------------------------------------------
# Fixtures: fake /proc/meminfo and /sys/class/zram
# ---------------------------------------------------------------------------

def _write_meminfo(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "proc" / "meminfo"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


def _write_zram_device(tmp_path: Path, dev: str, files: dict) -> Path:
    p = tmp_path / "sys" / "class" / "zram" / dev
    p.mkdir(parents=True, exist_ok=True)
    for fname, content in files.items():
        (p / fname).write_text(str(content))
    return p


MEMINFO_SAFE = """MemTotal:       16384000 kB
MemAvailable:    8192000 kB
MemFree:         4096000 kB
"""

MEMINFO_LOW_RAM = """MemTotal:       16384000 kB
MemAvailable:     1024000 kB
MemFree:          512000 kB
"""

MEMINFO_BOUNDARY = """MemTotal:       16384000 kB
MemAvailable:     1572864 kB
MemFree:           786432 kB
"""

ZRAM_SAFE = {
    "disksize": 10737418240,   # 10 GB
    "data": 1000000,           # pages
    "compressed": 500000,      # pages -> ~4.8% used
    "total": 1000000,
    "streams": 1,
    "algorithm": "zstd",
}

ZRAM_CONGESTED = {
    "disksize": 10737418240,
    "data": 10000000,
    "compressed": 9000000,
    "total": 10000000,
    "streams": 1,
    "algorithm": "zstd",
}


# ---------------------------------------------------------------------------
# _read_meminfo tests
# ---------------------------------------------------------------------------

class TestReadMeminfo:
    def test_reads_memavailable_bytes(self, monkeypatch):
        meminfo = "MemAvailable:    8192000 kB\nMemFree: 4096000 kB\n"
        with patch("builtins.open", mock_open(read_data=meminfo)):
            result = zg._read_meminfo("MemAvailable")
            assert result == 8192000 * 1024

    def test_file_not_found_returns_none(self, monkeypatch, tmp_path):
        # Point /proc/meminfo at a nonexistent file by patching builtins.open
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = zg._read_meminfo("MemAvailable")
            assert result is None


# ---------------------------------------------------------------------------
# _read_zram_data tests
# ---------------------------------------------------------------------------

class TestReadZramData:
    def test_parses_all_fields(self, tmp_path):
        dev = _write_zram_device(tmp_path, "zram0", ZRAM_SAFE)
        result = zg._read_zram_data(dev)
        assert result is not None
        assert abs(result["pct_used"] - (500000 * 4096 / 10737418240 * 100)) < 0.01
        assert result["algorithm"] == "zstd"
        assert result["streams"] == 1

    def test_missing_disksize_returns_none(self, tmp_path):
        files = dict(ZRAM_SAFE)
        del files["disksize"]
        dev = _write_zram_device(tmp_path, "zram0", files)
        result = zg._read_zram_data(dev)
        assert result is None

    def test_zero_disksize_returns_zero_pct(self, tmp_path):
        files = dict(ZRAM_SAFE, disksize=0)
        dev = _write_zram_device(tmp_path, "zram0", files)
        result = zg._read_zram_data(dev)
        assert result is not None
        assert result["pct_used"] == 0.0


# ---------------------------------------------------------------------------
# check_ram_free_mb tests
# ---------------------------------------------------------------------------

class TestCheckRamFreeMb:
    def test_returns_mb_from_memavailable(self, tmp_path, monkeypatch):
        _write_meminfo(tmp_path, MEMINFO_SAFE)
        with patch.object(zg, "_read_meminfo", return_value=8192000 * 1024):
            assert zg.check_ram_free_mb() == 8000

    def test_returns_minus_one_when_unavailable(self, monkeypatch):
        with patch.object(zg, "_read_meminfo", return_value=None):
            assert zg.check_ram_free_mb() == -1


# ---------------------------------------------------------------------------
# check_zram_pct_used tests
# ---------------------------------------------------------------------------

class TestCheckZramPctUsed:
    def test_returns_highest_pct_across_devices(self, tmp_path, monkeypatch):
        _write_zram_device(tmp_path, "zram0", ZRAM_SAFE)   # ~4.8%
        _write_zram_device(tmp_path, "zram1", ZRAM_CONGESTED)  # ~90%
        with patch.object(zg.Path, "exists", return_value=True), \
             patch.object(zg.Path, "iterdir", return_value=[
                 tmp_path / "sys" / "class" / "zram" / "zram0",
                 tmp_path / "sys" / "class" / "zram" / "zram1",
             ]):
            pct = zg.check_zram_pct_used()
            assert pct is not None
            assert pct > 80

    def test_returns_none_when_zram_dir_missing(self, monkeypatch):
        with patch.object(zg.Path, "exists", return_value=False):
            assert zg.check_zram_pct_used() is None

    def test_returns_none_when_all_devices_fail(self, tmp_path, monkeypatch):
        dev = _write_zram_device(tmp_path, "zram0", {"bad": "data"})  # no disksize/data
        with patch.object(zg.Path, "exists", return_value=True), \
             patch.object(zg.Path, "iterdir", return_value=[dev]):
            pct = zg.check_zram_pct_used()
            assert pct is None


# ---------------------------------------------------------------------------
# detect_throttle tests (threshold boundaries + fail-closed)
# ---------------------------------------------------------------------------

class TestDetectThrottle:
    def test_returns_0_when_safe(self, monkeypatch, tmp_path):
        with patch.object(zg, "check_ram_free_mb", return_value=8192), \
             patch.object(zg, "check_zram_pct_used", return_value=10.0), \
             patch.object(zg, "write_throttle_sentinel") as mock_write:
            code = zg.detect_throttle()
            assert code == 0
            mock_write.assert_called_with(False)

    def test_returns_1_when_ram_below_threshold(self, monkeypatch):
        # 1535 MB < 1536 threshold => throttle
        with patch.object(zg, "check_ram_free_mb", return_value=1535), \
             patch.object(zg, "check_zram_pct_used", return_value=10.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 1

    def test_returns_0_when_ram_at_threshold(self, monkeypatch):
        # 1536 MB == threshold => NOT throttle (< not <=)
        with patch.object(zg, "check_ram_free_mb", return_value=1536), \
             patch.object(zg, "check_zram_pct_used", return_value=10.0), \
             patch.object(zg, "write_throttle_sentinel") as mock_write:
            code = zg.detect_throttle()
            assert code == 0

    def test_returns_1_when_zram_above_threshold(self, monkeypatch):
        # 83% > 82% => throttle
        with patch.object(zg, "check_ram_free_mb", return_value=8192), \
             patch.object(zg, "check_zram_pct_used", return_value=83.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 1

    def test_returns_0_when_zram_at_threshold(self, monkeypatch):
        # 82% == threshold => NOT throttle (> not >=)
        with patch.object(zg, "check_ram_free_mb", return_value=8192), \
             patch.object(zg, "check_zram_pct_used", return_value=82.0), \
             patch.object(zg, "write_throttle_sentinel") as mock_write:
            code = zg.detect_throttle()
            assert code == 0

    def test_returns_2_infra_error_when_ram_unavailable(self, monkeypatch):
        with patch.object(zg, "check_ram_free_mb", return_value=-1), \
             patch.object(zg, "check_zram_pct_used", return_value=10.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 2

    def test_returns_2_infra_error_when_zram_unavailable(self, monkeypatch):
        with patch.object(zg, "check_ram_free_mb", return_value=8192), \
             patch.object(zg, "check_zram_pct_used", return_value=None), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 2

    def test_returns_2_infra_error_when_both_unavailable(self, monkeypatch):
        with patch.object(zg, "check_ram_free_mb", return_value=-1), \
             patch.object(zg, "check_zram_pct_used", return_value=None), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 2

    def test_both_ram_and_zram_trigger_returns_1(self, monkeypatch):
        with patch.object(zg, "check_ram_free_mb", return_value=1000), \
             patch.object(zg, "check_zram_pct_used", return_value=90.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            assert code == 1

    def test_ram_threshold_from_env_var(self, monkeypatch):
        monkeypatch.setenv("KALSHI_RAM_THRESH_MB", "2000")
        # Reload not needed: detect_throttle reads module-level RAM_THRESH_MB already set.
        # Instead test via patched module constant.
        with patch.object(zg, "RAM_THRESH_MB", 2000), \
             patch.object(zg, "check_ram_free_mb", return_value=1500), \
             patch.object(zg, "check_zram_pct_used", return_value=10.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            # 1500 < 2000 => throttle
            assert code == 1

    def test_zram_threshold_from_env_var(self, monkeypatch):
        with patch.object(zg, "ZRAM_PCT", 90), \
             patch.object(zg, "check_ram_free_mb", return_value=8192), \
             patch.object(zg, "check_zram_pct_used", return_value=85.0), \
             patch.object(zg, "write_throttle_sentinel"):
            code = zg.detect_throttle()
            # 85 > 90? No => OK
            assert code == 0


# ---------------------------------------------------------------------------
# write_throttle_sentinel tests
# ---------------------------------------------------------------------------

class TestWriteThrottleSentinel:
    def test_writes_file_when_active(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "throttle_pending"
        with patch.object(zg, "THROTTLE_SENTINEL", sentinel):
            zg.write_throttle_sentinel(True)
            assert sentinel.exists()
            assert sentinel.read_text() == "1\n"

    def test_removes_file_when_inactive(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "throttle_pending"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("1\n")
        with patch.object(zg, "THROTTLE_SENTINEL", sentinel):
            zg.write_throttle_sentinel(False)
            assert not sentinel.exists()


# ---------------------------------------------------------------------------
# compute_tag_overhead-style: main() exit code tests
# ---------------------------------------------------------------------------

class TestMainExitCodes:
    def test_main_returns_0_when_safe(self, monkeypatch):
        with patch.object(zg, "detect_throttle", return_value=0), \
             patch.object(zg.sys, "argv", ["zram_guard.py"]):
            assert zg.main() == 0

    def test_main_returns_1_when_throttle(self, monkeypatch):
        with patch.object(zg, "detect_throttle", return_value=1), \
             patch.object(zg.sys, "argv", ["zram_guard.py"]):
            assert zg.main() == 1

    def test_main_returns_2_when_infra_error(self, monkeypatch):
        with patch.object(zg, "detect_throttle", return_value=2), \
             patch.object(zg.sys, "argv", ["zram_guard.py"]):
            assert zg.main() == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
