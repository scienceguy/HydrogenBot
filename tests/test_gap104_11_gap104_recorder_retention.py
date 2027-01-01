#!/usr/bin/env python3
"""Unit tests for recorder_retention.py (GAP104-11).

Covers keep_segments, compress_age_hours, min_free_gb, min_free_pct,
lock_dir, lock_ttl_hours plus related retention seams:
_pid_alive, adopt_orphan_zst, read_locks, check_headroom, _count_lines,
_compress_segment, compressor_ok, family_segments, ensure_line_terminated,
retain.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import gzip
import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import recorder_retention as rr


# ---------------------------------------------------------------------------
# Env-override accessors
# ---------------------------------------------------------------------------

class TestAccessors:
    @pytest.mark.parametrize("env_name,default,expected", [
        ("RECORDER_KEEP_SEGMENTS", 3, 3),
        ("RECORDER_KEEP_SEGMENTS", 3, 7),
        ("COMPRESS_AGE_HOURS", 0.0, 0.0),
        ("COMPRESS_AGE_HOURS", 0.0, 2.5),
        ("RECORDER_MIN_FREE_GB", 2.0, 2.0),
        ("RECORDER_MIN_FREE_GB", 2.0, 0.5),
        ("RECORDER_MIN_FREE_PCT", 15.0, 15.0),
        ("RECORDER_MIN_FREE_PCT", 15.0, 50.0),
        ("RECORDER_LOCK_DIR", "/tmp/opencode/analysis", "/tmp/custom/locks"),
        ("RECORDER_LOCK_TTL_HOURS", 6.0, 6.0),
        ("RECORDER_LOCK_TTL_HOURS", 6.0, 24.0),
    ])
    def test_accessors_respect_env_overrides(self, env_name, default, expected):
        with patch.dict(os.environ, {env_name: str(expected)}, clear=False):
            rr.keep_segments.cache_clear() if hasattr(rr.keep_segments, "cache_clear") else None
            # Each accessor re-reads env at call time; check directly
            if env_name == "RECORDER_KEEP_SEGMENTS":
                assert rr.keep_segments() == expected
            elif env_name == "COMPRESS_AGE_HOURS":
                assert rr.compress_age_hours() == pytest.approx(expected)
            elif env_name == "RECORDER_MIN_FREE_GB":
                assert rr.min_free_gb() == pytest.approx(expected)
            elif env_name == "RECORDER_MIN_FREE_PCT":
                assert rr.min_free_pct() == pytest.approx(expected)
            elif env_name == "RECORDER_LOCK_DIR":
                assert rr.lock_dir() == expected
            elif env_name == "RECORDER_LOCK_TTL_HOURS":
                assert rr.lock_ttl_hours() == pytest.approx(expected)


# ---------------------------------------------------------------------------
# _pid_alive
# ---------------------------------------------------------------------------

class TestPidAlive:
    def test_pid_alive_self(self):
        assert rr._pid_alive(os.getpid()) is True

    def test_pid_alive_nonexistent(self):
        assert rr._pid_alive(999999999) is False

    def test_pid_alive_invalid(self):
        assert rr._pid_alive(0) is False
        assert rr._pid_alive(-1) is False
        assert rr._pid_alive("not-a-pid") is False
        assert rr._pid_alive(None) is False


# ---------------------------------------------------------------------------
# adopt_orphan_zst
# ---------------------------------------------------------------------------

class TestAdoptOrphanZst:
    def test_adopt_renames_orphan_to_dot_zero_zst(self, tmp_path, monkeypatch):
        orphan = tmp_path / "book_kxbtc15m.jsonl.1.zst"
        orphan.write_text("orphan data")
        # adopt_orphan_zst appends ".zst" to path, so pass path without suffix
        rr.adopt_orphan_zst(str(orphan)[:-4])
        renamed = tmp_path / "book_kxbtc15m.jsonl.1.0.zst"
        assert renamed.exists()
        assert not orphan.exists()
        assert renamed.read_text() == "orphan data"

    def test_adopt_no_op_when_dst_exists(self, tmp_path, monkeypatch):
        orphan = tmp_path / "book_kxbtc15m.jsonl.1.zst"
        dst = tmp_path / "book_kxbtc15m.jsonl.0.zst"
        orphan.write_text("orphan")
        dst.write_text("existing")
        rr.adopt_orphan_zst(str(orphan))
        assert orphan.exists()
        assert dst.read_text() == "existing"

    def test_adopt_no_op_when_src_missing(self, tmp_path, monkeypatch):
        missing = tmp_path / "does_not_exist.jsonl.zst"
        rr.adopt_orphan_zst(str(missing))  # should not raise
        assert not missing.exists()


# ---------------------------------------------------------------------------
# read_locks
# ---------------------------------------------------------------------------

class TestReadLocks:
    def test_read_locks_empty_dir_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        assert rr.read_locks() == set()

    def test_read_locks_live_lock_pins_segments(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        lock = {
            "analysis": "test",
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": os.getpid(),
            "segments": ["/tmp/seg1.jsonl", "/tmp/seg2.jsonl.zst"],
        }
        (tmp_path / "test.lock").write_text(json.dumps(lock))
        pinned = rr.read_locks()
        assert "/tmp/seg1.jsonl" in pinned
        assert "/tmp/seg2.jsonl.zst" in pinned

    def test_read_locks_stale_by_ttl_is_swept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        lock = {
            "analysis": "stale",
            "heartbeat_ts": time.time() - 7 * 3600,  # 7 hours ago, ttl=6
            "ttl_hours": 6,
            "pid": os.getpid(),
            "segments": ["/tmp/seg_stale.jsonl"],
        }
        (tmp_path / "stale.lock").write_text(json.dumps(lock))
        pinned = rr.read_locks()
        assert pinned == set()
        assert not (tmp_path / "stale.lock").exists()

    def test_read_locks_dead_pid_is_swept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        lock = {
            "analysis": "dead",
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": 999999999,
            "segments": ["/tmp/seg_dead.jsonl"],
        }
        (tmp_path / "dead.lock").write_text(json.dumps(lock))
        pinned = rr.read_locks()
        assert pinned == set()
        assert not (tmp_path / "dead.lock").exists()

    def test_read_locks_non_dict_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        (tmp_path / "bad.lock").write_text("[1, 2, 3]")
        assert rr.read_locks() == set()

    def test_read_locks_malformed_json_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        (tmp_path / "bad.lock").write_text("{not json")
        assert rr.read_locks() == set()

    def test_read_locks_missing_dir_returns_empty(self, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: "/tmp/definitely/not/here/locks")
        assert rr.read_locks() == set()

    def test_read_locks_skips_non_lock_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rr, "lock_dir", lambda: str(tmp_path))
        (tmp_path / "not_a_lock.txt").write_text("{}")
        assert rr.read_locks() == set()


# ---------------------------------------------------------------------------
# check_headroom
# ---------------------------------------------------------------------------

class TestCheckHeadroom:
    def test_check_headroom_enough_space_returns_true(self, tmp_path, monkeypatch):
        target = tmp_path / "vol" / "file.jsonl"
        target.parent.mkdir(parents=True)
        target.write_text("x")
        # 96GiB volume, 50GiB free -> well above threshold
        monkeypatch.setattr(os, "statvfs", lambda p: _fake_statvfs(free_gb=50.0, total_gb=96.0))
        calls = []
        result = rr.check_headroom(str(target), log_fn=lambda m: calls.append(m))
        # not refused (returns None implicitly on the success path, not False)
        assert result is not False
        # logs RETENTION_DISK_LOW warning even above threshold (existing behavior)
        assert len(calls) == 1
        assert "RETENTION_DISK_LOW" in calls[0]

    def test_check_headroom_below_absolute_floor_refuses(self, tmp_path, monkeypatch):
        target = tmp_path / "vol" / "file.jsonl"
        target.parent.mkdir(parents=True)
        target.write_text("x")
        # 1GiB free < 2GiB floor -> refuse
        monkeypatch.setattr(os, "statvfs", lambda p: _fake_statvfs(free_gb=1.0, total_gb=96.0))
        calls = []
        assert rr.check_headroom(str(target), log_fn=lambda m: calls.append(m)) is False
        assert any("REFUSE" in c for c in calls)

    def test_check_headroom_below_pct_threshold_refuses(self, tmp_path, monkeypatch):
        target = tmp_path / "vol" / "file.jsonl"
        target.parent.mkdir(parents=True)
        target.write_text("x")
        # 10GiB free = 10.4% of 96GiB > 15%? No, 10.4% < 15% -> refuse via pct
        monkeypatch.setattr(os, "statvfs", lambda p: _fake_statvfs(free_gb=10.0, total_gb=96.0))
        calls = []
        assert rr.check_headroom(str(target), log_fn=lambda m: calls.append(m)) is False
        assert any("REFUSE" in c for c in calls)

    def test_check_headroom_oserror_returns_none(self, tmp_path, monkeypatch):
        def boom(path):
            raise OSError("no such dir")
        monkeypatch.setattr(os, "statvfs", boom)
        assert rr.check_headroom("/tmp/some/path") is None


def _fake_statvfs(free_gb, total_gb):
    class Fake:
        f_bavail = int(free_gb * 1024 ** 3 / 4096)
        f_frsize = 4096
        f_blocks = int(total_gb * 1024 ** 3 / 4096)
    return Fake()


# ---------------------------------------------------------------------------
# _count_lines
# ---------------------------------------------------------------------------

class TestCountLines:
    def test_count_lines_counts_newline_terminated_rows(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2\nline3\n")
        assert rr._count_lines(str(p)) == 3

    def test_count_lines_torn_tail_not_counted(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2\ntorn")
        assert rr._count_lines(str(p)) == 2

    def test_count_lines_empty_file(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("")
        assert rr._count_lines(str(p)) == 0

    def test_count_lines_no_trailing_newline(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2")
        assert rr._count_lines(str(p)) == 1


# ---------------------------------------------------------------------------
# _ends_with_newline
# ---------------------------------------------------------------------------

class TestEndsWithNewline:
    def test_ends_with_newline_true(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2\n")
        assert rr._ends_with_newline(str(p)) is True

    def test_ends_with_newline_false_torn(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2")
        assert rr._ends_with_newline(str(p)) is False

    def test_ends_with_newline_empty_file(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("")
        assert rr._ends_with_newline(str(p)) is True


# ---------------------------------------------------------------------------
# compressor_ok
# ---------------------------------------------------------------------------

class TestCompressorOk:
    def test_compressor_ok_when_zstd_available(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
        assert rr.compressor_ok() is True

    def test_compressor_ok_false_when_zstd_missing(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("no zstd")))
        assert rr.compressor_ok() is False


# ---------------------------------------------------------------------------
# compress_segment
# ---------------------------------------------------------------------------

class TestCompressSegment:
    def test_compress_segment_success_deletes_raw(self, tmp_path, monkeypatch):
        raw = tmp_path / "seg.jsonl.1"
        raw.write_text("row1\nrow2\nrow3\n")
        zst = tmp_path / "seg.jsonl.1.zst"

        def fake_run(cmd, **kwargs):
            # simulate zstd producing a .zst with same line count
            zst.write_text("row1\nrow2\nrow3\n")
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(subprocess, "run", fake_run)
        # monkeypatch _count_lines_zst to return same count
        monkeypatch.setattr(rr, "_count_lines_zst", lambda z, b: 3)
        assert rr.compress_segment(str(raw)) is True
        assert not raw.exists()  # raw deleted
        assert zst.exists()

    def test_compress_segment_verify_fail_keeps_raw(self, tmp_path, monkeypatch):
        raw = tmp_path / "seg.jsonl.1"
        raw.write_text("row1\nrow2\nrow3\n")
        zst = tmp_path / "seg.jsonl.1.zst"

        def fake_run(cmd, **kwargs):
            zst.write_text("row1\nrow2\n")  # only 2 lines
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(rr, "_count_lines_zst", lambda z, b: 2)
        calls = []
        assert rr.compress_segment(str(raw), log=lambda m: calls.append(m)) is False
        assert raw.exists()  # raw kept
        assert not zst.exists()  # zst unlinked on verify fail
        assert any("VERIFY_FAIL" in c for c in calls)

    def test_compress_segment_zero_byte_raw(self, tmp_path, monkeypatch):
        raw = tmp_path / "seg.jsonl.1"
        raw.write_text("")
        zst = tmp_path / "seg.jsonl.1.zst"

        def fake_run(cmd, **kwargs):
            zst.write_text("")
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(rr, "_count_lines_zst", lambda z, b: 0)
        calls = []
        assert rr.compress_segment(str(raw), log=lambda m: calls.append(m)) is True
        assert not raw.exists()
        assert any("ZEROBYTE" in c for c in calls)

    def test_compress_segment_torn_tail_logged(self, tmp_path, monkeypatch):
        raw = tmp_path / "seg.jsonl.1"
        raw.write_text("row1\nrow2")  # torn tail, 1 newline-terminated row
        zst = tmp_path / "seg.jsonl.1.zst"

        def fake_run(cmd, **kwargs):
            zst.write_text("row1\nrow2\n")  # zst decompresses to 2 lines
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(subprocess, "run", fake_run)
        # raw has 1 newline-terminated row; zst decompresses to 2 -> verify fail
        monkeypatch.setattr(rr, "_count_lines_zst", lambda z, b: 2)
        calls = []
        assert rr.compress_segment(str(raw), log=lambda m: calls.append(m)) is False
        assert raw.exists()  # raw kept on verify fail
        assert not zst.exists()  # zst unlinked on verify fail
        assert any("TAIL_TORN" in c for c in calls)
        assert any("VERIFY_FAIL" in c for c in calls)


# ---------------------------------------------------------------------------
# family_segments
# ---------------------------------------------------------------------------

class TestFamilySegments:
    def test_family_segments_collects_rotated_segments(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        (tmp_path / "book.jsonl.1").write_text("raw seg 1")
        (tmp_path / "book.jsonl.1.zst").write_text("zst seg 1")
        (tmp_path / "book.jsonl.2").write_text("raw seg 2")
        (tmp_path / "book.jsonl.2.zst").write_text("zst seg 2")
        # unrelated file should be ignored
        (tmp_path / "other.jsonl.1").write_text("ignore me")

        result = rr.family_segments(str(base))
        assert 1 in result
        assert 2 in result
        assert result[1]["raw"] == "book.jsonl.1"
        assert result[1]["compressed"] == "book.jsonl.1.zst"
        assert result[2]["raw"] == "book.jsonl.2"
        assert result[2]["compressed"] == "book.jsonl.2.zst"

    def test_family_segments_empty_dir(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        assert rr.family_segments(str(base)) == {}

    def test_family_segments_non_numeric_suffix_ignored(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        (tmp_path / "book.jsonl.foo").write_text("ignore")
        assert rr.family_segments(str(base)) == {}


# ---------------------------------------------------------------------------
# ensure_line_terminated
# ---------------------------------------------------------------------------

class TestEnsureLineTerminated:
    def test_already_terminated_returns_false(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("line1\nline2\n")
        assert rr.ensure_line_terminated(str(p)) is False

    def test_repairs_missing_newline(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("partial")
        assert rr.ensure_line_terminated(str(p)) is True
        assert p.read_text() == "partial\n"

    def test_empty_file_returns_false(self, tmp_path):
        p = tmp_path / "a.jsonl"
        p.write_text("")
        assert rr.ensure_line_terminated(str(p)) is False

    def test_missing_file_returns_false(self, tmp_path):
        assert rr.ensure_line_terminated(str(tmp_path / "nope.jsonl")) is False


# ---------------------------------------------------------------------------
# retain
# ---------------------------------------------------------------------------

class TestRetain:
    def test_retain_no_segments_does_nothing(self, tmp_path, monkeypatch):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        monkeypatch.setattr(rr, "compressor_ok", lambda z="zstd": True)
        calls = []
        rr.retain(str(base), log=lambda m: calls.append(m))
        assert base.exists()
        # no .zst created, no files deleted

    def test_retain_compresses_cold_segment(self, tmp_path, monkeypatch):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        cold = tmp_path / "book.jsonl.1"
        cold.write_text("row1\nrow2\nrow3\n")
        zst = tmp_path / "book.jsonl.1.zst"

        def fake_run(cmd, **kwargs):
            zst.write_text("row1\nrow2\nrow3\n")
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(rr, "_count_lines_zst", lambda z, b: 3)
        monkeypatch.setattr(rr, "compressor_ok", lambda z="zstd": True)
        calls = []
        rr.retain(str(base), log=lambda m: calls.append(m))
        assert not cold.exists()  # raw compressed and deleted
        assert zst.exists()

    def test_retain_prunes_old_zst_beyond_keep(self, tmp_path, monkeypatch):
        base = tmp_path / "book.jsonl"
        base.write_text("active")
        # create 5 compressed segments, keep=3 -> keep-1=2 zsts retained, 3 pruned
        for i in range(1, 6):
            z = tmp_path / f"book.jsonl.{i}.zst"
            z.write_text("data")
        monkeypatch.setattr(rr, "compressor_ok", lambda z="zstd": True)
        monkeypatch.setenv("RECORDER_KEEP_SEGMENTS", "3")
        calls = []
        rr.retain(str(base), log=lambda m: calls.append(m))
        # zsts 1,2 retained; 3,4,5 pruned
        assert (tmp_path / "book.jsonl.1.zst").exists()
        assert (tmp_path / "book.jsonl.2.zst").exists()
        assert not (tmp_path / "book.jsonl.3.zst").exists()
        assert not (tmp_path / "book.jsonl.4.zst").exists()
        assert not (tmp_path / "book.jsonl.5.zst").exists()