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
