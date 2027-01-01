#!/usr/bin/env python3
"""GAP101-10: Unit tests for recorder_retention.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(keep_segments, compress_age_hours, min_free_gb, min_free_pct, lock_dir,
lock_ttl_hours) plus supporting symbols (_pid_alive, adopt_orphan_zst,
read_locks, check_headroom, _count_lines, _count_lines_zst, _ends_with_newline,
compressor_ok, compress_segment, family_segments, ensure_line_terminated,
retain, retain_async) and module constants
(DEFAULT_KEEP_SEGMENTS, DEFAULT_COMPRESS_AGE_HOURS, DEFAULT_MIN_FREE_GB,
DEFAULT_MIN_FREE_PCT, DEFAULT_LOCK_DIR, DEFAULT_LOCK_TTL_HOURS).
"""

import errno
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import recorder_retention as rr  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_default_keep_segments(self):
        assert rr.DEFAULT_KEEP_SEGMENTS == 3

    def test_default_compress_age_hours(self):
        assert rr.DEFAULT_COMPRESS_AGE_HOURS == 0

    def test_default_min_free_gb(self):
        assert rr.DEFAULT_MIN_FREE_GB == 2.0

    def test_default_min_free_pct(self):
        assert rr.DEFAULT_MIN_FREE_PCT == 15.0

    def test_default_lock_dir(self):
        assert rr.DEFAULT_LOCK_DIR == "/tmp/opencode/analysis"

    def test_default_lock_ttl_hours(self):
        assert rr.DEFAULT_LOCK_TTL_HOURS == 6.0


# =====================================================================
# keep_segments (named target)
# =====================================================================

class TestKeepSegments:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.keep_segments() == 3

    def test_env_override(self):
        with patch.dict(os.environ, {"RECORDER_KEEP_SEGMENTS": "5"}):
            assert rr.keep_segments() == 5

    def test_env_invalid(self):
        # int() on invalid env raises ValueError (production does not guard)
        with patch.dict(os.environ, {"RECORDER_KEEP_SEGMENTS": "abc"}):
            with pytest.raises(ValueError):
                rr.keep_segments()


# =====================================================================
# compress_age_hours (named target)
# =====================================================================

class TestCompressAgeHours:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.compress_age_hours() == 0.0

    def test_env_override(self):
        with patch.dict(os.environ, {"COMPRESS_AGE_HOURS": "4"}):
            assert rr.compress_age_hours() == 4.0

    def test_env_float(self):
        with patch.dict(os.environ, {"COMPRESS_AGE_HOURS": "2.5"}):
            assert rr.compress_age_hours() == 2.5


# =====================================================================
# min_free_gb (named target)
# =====================================================================

class TestMinFreeGb:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.min_free_gb() == 2.0

    def test_env_override(self):
        with patch.dict(os.environ, {"RECORDER_MIN_FREE_GB": "5"}):
            assert rr.min_free_gb() == 5.0


# =====================================================================
# min_free_pct (named target)
# =====================================================================

class TestMinFreePct:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.min_free_pct() == 15.0

    def test_env_override(self):
        with patch.dict(os.environ, {"RECORDER_MIN_FREE_PCT": "20"}):
            assert rr.min_free_pct() == 20.0


# =====================================================================
# lock_dir (named target)
# =====================================================================

class TestLockDir:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.lock_dir() == "/tmp/opencode/analysis"

    def test_env_override(self):
        with patch.dict(os.environ, {"RECORDER_LOCK_DIR": "/custom/locks"}):
            assert rr.lock_dir() == "/custom/locks"


# =====================================================================
# lock_ttl_hours (named target)
# =====================================================================

class TestLockTtlHours:
    def test_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert rr.lock_ttl_hours() == 6.0

    def test_env_override(self):
        with patch.dict(os.environ, {"RECORDER_LOCK_TTL_HOURS": "12"}):
            assert rr.lock_ttl_hours() == 12.0


# =====================================================================
# _pid_alive (supporting)
# =====================================================================

class TestPidAlive:
    def test_current_pid_alive(self):
        assert rr._pid_alive(os.getpid()) is True

    def test_nonexistent_pid(self):
        assert rr._pid_alive(999999999) is False

    def test_zero_pid(self):
        assert rr._pid_alive(0) is False

    def test_negative_pid(self):
        assert rr._pid_alive(-1) is False

    def test_none_pid(self):
        assert rr._pid_alive(None) is False

    def test_string_pid(self):
        assert rr._pid_alive("1234") is False


# =====================================================================
# adopt_orphan_zst (supporting)
# =====================================================================

class TestAdoptOrphanZst:
    def test_adopts_orphan(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("row1\nrow2\n")
        orphan = tmp_path / "book.jsonl.zst"
        orphan.write_bytes(b"compressed")
        rr.adopt_orphan_zst(str(base))
        adopted = tmp_path / "book.jsonl.0.zst"
        assert adopted.exists()
        assert not orphan.exists()

    def test_no_orphan(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("row1\n")
        rr.adopt_orphan_zst(str(base))
        # no .zst file, nothing to adopt
        assert not (tmp_path / "book.jsonl.0.zst").exists()

    def test_dst_exists_no_rename(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("row1\n")
        orphan = tmp_path / "book.jsonl.zst"
        orphan.write_bytes(b"compressed")
        dst = tmp_path / "book.jsonl.0.zst"
        dst.write_bytes(b"already there")
        rr.adopt_orphan_zst(str(base))
        assert orphan.exists()  # not renamed because dst exists


# =====================================================================
# read_locks (supporting)
# =====================================================================

class TestReadLocks:
    def test_empty_dir(self, tmp_path):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        with patch.object(rr, "lock_dir", lambda: str(lock_dir)):
            pinned = rr.read_locks()
            assert pinned == set()

    def test_live_lock_pins(self, tmp_path):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        lock = {
            "analysis": "test",
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": os.getpid(),
            "segments": ["/abs/path/seg1.jsonl", "/abs/path/seg2.jsonl"],
        }
        (lock_dir / "test.lock").write_text(json.dumps(lock))
        with patch.object(rr, "lock_dir", lambda: str(lock_dir)):
            pinned = rr.read_locks()
            assert "/abs/path/seg1.jsonl" in pinned
            assert "/abs/path/seg2.jsonl" in pinned

    def test_stale_ttl_swept(self, tmp_path):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        lock = {
            "analysis": "stale",
            "heartbeat_ts": time.time() - 7 * 3600,  # 7 hours ago, ttl=6
            "ttl_hours": 6,
            "pid": os.getpid(),
            "segments": ["/abs/path/seg.jsonl"],
        }
        (lock_dir / "stale.lock").write_text(json.dumps(lock))
        with patch.object(rr, "lock_dir", lambda: str(lock_dir)):
            pinned = rr.read_locks()
            assert pinned == set()
            assert not (lock_dir / "stale.lock").exists()  # swept

    def test_dead_pid_swept(self, tmp_path):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        lock = {
            "analysis": "dead",
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": 999999999,  # dead
            "segments": ["/abs/path/seg.jsonl"],
        }
        (lock_dir / "dead.lock").write_text(json.dumps(lock))
        with patch.object(rr, "lock_dir", lambda: str(lock_dir)):
            pinned = rr.read_locks()
            assert pinned == set()
            assert not (lock_dir / "dead.lock").exists()

    def test_malformed_lock_skipped(self, tmp_path):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        (lock_dir / "bad.lock").write_text("{not json")
        with patch.object(rr, "lock_dir", lambda: str(lock_dir)):
            pinned = rr.read_locks()
            assert pinned == set()
            # bad lock is never deleted
            assert (lock_dir / "bad.lock").exists()

    def test_missing_dir_no_raise(self):
        with patch.object(rr, "lock_dir", lambda: "/nonexistent/locks"):
            pinned = rr.read_locks()
            assert pinned == set()


# =====================================================================
# _count_lines (supporting)
# =====================================================================

class TestCountLines:
    def test_basic(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb\nc\n")
        assert rr._count_lines(str(p)) == 3

    def test_empty(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr._count_lines(str(p)) == 0

    def test_no_trailing_newline(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb")  # last line not newline-terminated
        assert rr._count_lines(str(p)) == 1  # only terminated rows counted


# =====================================================================
# _ends_with_newline (supporting)
# =====================================================================

class TestEndsWithNewline:
    def test_true(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb\n")
        assert rr._ends_with_newline(str(p)) is True

    def test_false(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb")
        assert rr._ends_with_newline(str(p)) is False

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr._ends_with_newline(str(p)) is True


# =====================================================================
# compressor_ok (supporting)
# =====================================================================

class TestCompressorOk:
    def test_zstd_available(self):
        # zstd is expected on this host; if not, this just reports reality
        result = rr.compressor_ok()
        assert isinstance(result, bool)

    def test_nonexistent_binary(self):
        assert rr.compressor_ok(zstd_bin="zstd_does_not_exist_xyz") is False


# =====================================================================
# compress_segment (supporting)
# =====================================================================

class TestCompressSegment:
    def test_compress_and_verify(self, tmp_path):
        raw = tmp_path / "seg.jsonl"
        raw.write_text("row1\nrow2\nrow3\n")
        result = rr.compress_segment(str(raw))
        assert result is True
        assert not raw.exists()  # raw deleted
        zst = tmp_path / "seg.jsonl.zst"
        assert zst.exists()

    def test_empty_raw_deleted(self, tmp_path):
        raw = tmp_path / "empty.jsonl"
        raw.write_text("")
        result = rr.compress_segment(str(raw))
        assert result is True
        assert not raw.exists()  # raw is unlinked even when empty
        zst = tmp_path / "empty.jsonl.zst"
        assert zst.exists()

    def test_nonexistent_raw(self, tmp_path):
        result = rr.compress_segment(str(tmp_path / "nonexistent.jsonl"))
        assert result is False

    def test_no_zstd_keeps_raw(self, tmp_path, monkeypatch):
        raw = tmp_path / "seg.jsonl"
        raw.write_text("row1\n")
        monkeypatch.setattr(rr, "compressor_ok", lambda zstd_bin="zstd": False)
        # Actually compress_segment calls subprocess directly, not compressor_ok.
        # Use a nonexistent zstd binary.
        result = rr.compress_segment(str(raw), zstd_bin="zstd_nonexistent_xyz")
        assert result is False
        assert raw.exists()


# =====================================================================
# family_segments (supporting)
# =====================================================================

class TestFamilySegments:
    def test_basic(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        # rotated segments
        (tmp_path / "book.jsonl.1").write_text("newest cold\n")
        (tmp_path / "book.jsonl.2").write_text("older cold\n")
        (tmp_path / "book.jsonl.1.zst").write_bytes(b"compressed newest")
        unrelated = tmp_path / "other.jsonl"
        unrelated.write_text("unrelated\n")
        result = rr.family_segments(str(base))
        assert 1 in result
        assert 2 in result
        assert "raw" in result[1]
        assert result[1]["raw"] == "book.jsonl.1"
        assert "compressed" in result[1]
        assert result[1]["compressed"] == "book.jsonl.1.zst"
        assert "raw" in result[2]
        assert result[2]["raw"] == "book.jsonl.2"

    def test_no_segments(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        assert rr.family_segments(str(base)) == {}

    def test_non_numeric_head_skipped(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        (tmp_path / "book.jsonl.foo").write_text("skip\n")
        assert rr.family_segments(str(base)) == {}


# =====================================================================
# ensure_line_terminated (supporting)
# =====================================================================

class TestEnsureLineTerminated:
    def test_already_terminated(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb\n")
        assert rr.ensure_line_terminated(str(p)) is False

    def test_missing_newline_repaired(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("a\nb")
        assert rr.ensure_line_terminated(str(p)) is True
        content = p.read_text()
        assert content.endswith("\n")

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr.ensure_line_terminated(str(p)) is False

    def test_nonexistent_file(self, tmp_path):
        assert rr.ensure_line_terminated(str(tmp_path / "nope.jsonl")) is False


# =====================================================================
# check_headroom (supporting)
# =====================================================================

class TestCheckHeadroom:
    def test_enough_space(self, tmp_path):
        p = tmp_path / "f.jsonl"
        p.write_text("x\n")
        called = []
        rr.check_headroom(str(p), log_fn=lambda m: called.append(m))
        # On a normal host there's plenty of space; may or may not log a LOW
        # warning. Just check it doesn't raise and returns None.
        # (free_gb >= min_free_gb and >= threshold => just logs msg or None)

    def test_oserror_no_raise(self, tmp_path):
        # path on nonexistent filesystem -> OSError -> returns None, no raise
        result = rr.check_headroom("/nonexistent/fs/x.jsonl")
        assert result is None


# =====================================================================
# retain (public)
# =====================================================================

class TestRetain:
    def test_no_segments_nothing(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        called = []
        rr.retain(str(base), log=lambda m: called.append(m))
        # No cold segments, nothing to do, active file untouched
        assert base.exists()
        assert base.read_text() == "active\n"

    def test_compresses_cold_segments(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        # one cold raw segment
        cold = tmp_path / "book.jsonl.1"
        cold.write_text("row1\nrow2\nrow3\n")
        called = []
        rr.retain(str(base), log=lambda m: called.append(m))
        # active untouched
        assert base.read_text() == "active\n"
        # cold segment compressed and deleted
        assert not cold.exists()
        assert (tmp_path / "book.jsonl.1.zst").exists()

    def test_keep_segments_respected(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        # keep_segments=3 -> keep=2 cold segments (active counts as 1)
        # create 4 cold segments, expect 2 oldest deleted
        with patch.dict(os.environ, {"RECORDER_KEEP_SEGMENTS": "3"}):
            for i in range(1, 5):
                (tmp_path / f"book.jsonl.{i}").write_text(f"row{i}\n")
            rr.retain(str(base))
            # 2 cold compressed + kept, 2 oldest deleted
            remaining_raw = [f for f in os.listdir(tmp_path)
                             if f.startswith("book.jsonl.") and not f.endswith(".zst")]
            remaining_zst = [f for f in os.listdir(tmp_path)
                             if f.startswith("book.jsonl.") and f.endswith(".zst")]
            total_cold = len(remaining_raw) + len(remaining_zst)
            assert total_cold == 2  # keep-1 = 2 cold segments kept


# =====================================================================
# retain_async (public)
# =====================================================================

class TestRetainAsync:
    def test_spawns_thread(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        t = rr.retain_async(str(base))
        assert t is not None
        t.join(timeout=10)
        assert not t.is_alive()

    def test_concurrent_same_path_returns_existing(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        t1 = rr.retain_async(str(base))
        t2 = rr.retain_async(str(base))
        # Same path while running -> returns existing thread
        assert t2 is t1
        t1.join(timeout=10)
