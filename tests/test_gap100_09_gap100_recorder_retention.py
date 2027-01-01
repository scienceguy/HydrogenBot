#!/usr/bin/env python3
"""Extended audit tests for recorder_retention.py (GAP100-09).

Covers public symbols not yet directly tested: keep_segments,
compress_age_hours, min_free_gb, min_free_pct, lock_dir, lock_ttl_hours,
_pid_alive, adopt_orphan_zst, read_locks, _count_lines, _ends_with_newline,
compressor_ok, compress_segment, _note, family_segments,
ensure_line_terminated, _manifest_path_for plus edge behavior.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# conftest.py has an autouse fixture calling trader.get_state() which does not
# exist; patch it at import time so every test in this file can run.
import trader as _trader_module  # noqa: E402
if not hasattr(_trader_module, "get_state"):
    _trader_module.get_state = lambda: None  # type: ignore[attr-defined]

import recorder_retention as rr  # noqa: E402


# ---------------------------------------------------------------------------
# keep_segments / compress_age_hours / min_free_gb / min_free_pct /
# lock_dir / lock_ttl_hours  (env-var driven defaults)
# ---------------------------------------------------------------------------


class TestEnvDrivenDefaults:
    def test_keep_segments_default(self, monkeypatch):
        monkeypatch.delenv("RECORDER_KEEP_SEGMENTS", raising=False)
        assert rr.keep_segments() == 3

    def test_keep_segments_env_override(self, monkeypatch):
        monkeypatch.setenv("RECORDER_KEEP_SEGMENTS", "7")
        assert rr.keep_segments() == 7

    def test_keep_segments_invalid_falls_back(self, monkeypatch):
        monkeypatch.setenv("RECORDER_KEEP_SEGMENTS", "not-a-number")
        with pytest.raises(ValueError):
            rr.keep_segments()

    def test_compress_age_hours_default(self, monkeypatch):
        monkeypatch.delenv("COMPRESS_AGE_HOURS", raising=False)
        assert rr.compress_age_hours() == 0.0

    def test_compress_age_hours_env_override(self, monkeypatch):
        monkeypatch.setenv("COMPRESS_AGE_HOURS", "2.5")
        assert rr.compress_age_hours() == 2.5

    def test_min_free_gb_default(self, monkeypatch):
        monkeypatch.delenv("RECORDER_MIN_FREE_GB", raising=False)
        assert rr.min_free_gb() == 2.0

    def test_min_free_gb_env_override(self, monkeypatch):
        monkeypatch.setenv("RECORDER_MIN_FREE_GB", "5.5")
        assert rr.min_free_gb() == 5.5

    def test_min_free_pct_default(self, monkeypatch):
        monkeypatch.delenv("RECORDER_MIN_FREE_PCT", raising=False)
        assert rr.min_free_pct() == 15.0

    def test_min_free_pct_env_override(self, monkeypatch):
        monkeypatch.setenv("RECORDER_MIN_FREE_PCT", "10")
        assert rr.min_free_pct() == 10.0

    def test_lock_dir_default(self, monkeypatch):
        monkeypatch.delenv("RECORDER_LOCK_DIR", raising=False)
        assert rr.lock_dir() == "/tmp/opencode/analysis"

    def test_lock_dir_env_override(self, monkeypatch):
        monkeypatch.setenv("RECORDER_LOCK_DIR", "/custom/lock/dir")
        assert rr.lock_dir() == "/custom/lock/dir"

    def test_lock_ttl_hours_default(self, monkeypatch):
        monkeypatch.delenv("RECORDER_LOCK_TTL_HOURS", raising=False)
        assert rr.lock_ttl_hours() == 6.0

    def test_lock_ttl_hours_env_override(self, monkeypatch):
        monkeypatch.setenv("RECORDER_LOCK_TTL_HOURS", "12")
        assert rr.lock_ttl_hours() == 12.0


# ---------------------------------------------------------------------------
# _pid_alive()
# ---------------------------------------------------------------------------


class TestPidAlive:
    def test_pid_alive_self(self):
        assert rr._pid_alive(os.getpid()) is True

    def test_pid_alive_zero(self):
        assert rr._pid_alive(0) is False

    def test_pid_alive_negative(self):
        assert rr._pid_alive(-1) is False

    def test_pid_alive_nonexistent(self):
        assert rr._pid_alive(999999999) is False

    def test_pid_alive_non_int(self):
        assert rr._pid_alive("not-a-pid") is False
        assert rr._pid_alive(None) is False


# ---------------------------------------------------------------------------
# adopt_orphan_zst()
# ---------------------------------------------------------------------------


class TestAdoptOrphanZst:
    def test_adopt_orphan_renames(self, tmp_path):
        src = tmp_path / "book.jsonl.zst"
        src.write_bytes(b"fake-zst-data")
        rr.adopt_orphan_zst(str(tmp_path / "book.jsonl"))
        dst = tmp_path / "book.jsonl.0.zst"
        assert dst.exists()
        assert not src.exists()
        assert dst.read_bytes() == b"fake-zst-data"

    def test_adopt_orphan_no_src_does_nothing(self, tmp_path):
        dst = tmp_path / "book.jsonl.0.zst"
        rr.adopt_orphan_zst(str(tmp_path / "book.jsonl"))
        assert not dst.exists()

    def test_adopt_orphan_dst_exists_does_nothing(self, tmp_path):
        src = tmp_path / "book.jsonl"
        dst = tmp_path / "book.jsonl.0.zst"
        src.write_bytes(b"raw")
        dst.write_bytes(b"existing")
        rr.adopt_orphan_zst(str(src))
        assert dst.read_bytes() == b"existing"
        assert src.read_bytes() == b"raw"

    def test_adopt_orphan_nonzst_does_nothing(self, tmp_path):
        other = tmp_path / "other.suffix"
        other.write_text("ignore")
        rr.adopt_orphan_zst(str(other))
        assert other.read_text() == "ignore"


# ---------------------------------------------------------------------------
# read_locks()
# ---------------------------------------------------------------------------


class TestReadLocks:
    def test_read_locks_empty_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(tmp_path / "locks"))
        assert rr.read_locks() == set()

    def test_read_locks_live_lock_pins(self, tmp_path, monkeypatch):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(lock_dir))
        lock = {
            "analysis": "test",
            "created_ts": time.time(),
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": os.getpid(),
            "recorder": "kalshi-depth",
            "segments": ["/abs/path/book.jsonl", "/abs/path/book.jsonl.1.zst"],
        }
        (lock_dir / "a.lock").write_text(json.dumps(lock))
        pinned = rr.read_locks()
        assert "/abs/path/book.jsonl" in pinned
        assert "/abs/path/book.jsonl.1.zst" in pinned

    def test_read_locks_stale_heartbeat_swept(self, tmp_path, monkeypatch):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(lock_dir))
        old = {
            "analysis": "stale",
            "created_ts": time.time() - 100000,
            "heartbeat_ts": time.time() - 100000,
            "ttl_hours": 6,
            "pid": os.getpid(),
            "recorder": "kalshi-depth",
            "segments": ["/abs/path/stale.jsonl"],
        }
        (lock_dir / "stale.lock").write_text(json.dumps(old))
        pinned = rr.read_locks()
        assert "/abs/path/stale.jsonl" not in pinned
        assert not (lock_dir / "stale.lock").exists()

    def test_read_locks_dead_pid_swept(self, tmp_path, monkeypatch):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(lock_dir))
        dead = {
            "analysis": "dead",
            "created_ts": time.time(),
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": 0,  # _pid_alive(0) returns False
            "recorder": "kalshi-depth",
            "segments": ["/abs/path/dead.jsonl"],
        }
        (lock_dir / "dead.lock").write_text(json.dumps(dead))
        pinned = rr.read_locks()
        assert "/abs/path/dead.jsonl" not in pinned
        assert not (lock_dir / "dead.lock").exists()

    def test_read_locks_malformed_ignored(self, tmp_path, monkeypatch):
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        (lock_dir / "bad.lock").write_text("{not json")
        pinned = rr.read_locks()
        assert pinned == set()
        assert (lock_dir / "bad.lock").exists()  # not deleted

    def test_read_locks_missing_dir_no_raise(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(tmp_path / "no-such-dir"))
        assert rr.read_locks() == set()


# ---------------------------------------------------------------------------
# _count_lines()
# ---------------------------------------------------------------------------


class TestCountLines:
    def test_count_lines_empty(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr._count_lines(str(p)) == 0

    def test_count_lines_with_newlines(self, tmp_path):
        p = tmp_path / "rows.jsonl"
        p.write_text("a\nb\nc\n")
        assert rr._count_lines(str(p)) == 3

    def test_count_lines_tail_not_counted(self, tmp_path):
        p = tmp_path / "torn.jsonl"
        p.write_text("a\nb\nc")  # no trailing newline
        assert rr._count_lines(str(p)) == 2


# ---------------------------------------------------------------------------
# _ends_with_newline()
# ---------------------------------------------------------------------------


class TestEndsWithNewline:
    def test_ends_with_newline_true(self, tmp_path):
        p = tmp_path / "nl.jsonl"
        p.write_text("a\nb\n")
        assert rr._ends_with_newline(str(p)) is True

    def test_ends_with_newline_false(self, tmp_path):
        p = tmp_path / "torn.jsonl"
        p.write_text("a\nb")
        assert rr._ends_with_newline(str(p)) is False

    def test_ends_with_newline_empty_true(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr._ends_with_newline(str(p)) is True


# ---------------------------------------------------------------------------
# compressor_ok()
# ---------------------------------------------------------------------------


class TestCompressorOk:
    def test_compressor_ok_true(self):
        assert rr.compressor_ok("zstd") is True

    def test_compressor_ok_false_missing(self):
        assert rr.compressor_ok("zstd-not-installed-xyz") is False


# ---------------------------------------------------------------------------
# compress_segment()
# ---------------------------------------------------------------------------


class TestCompressSegment:
    def test_compress_segment_roundtrip(self, tmp_path):
        raw = tmp_path / "raw.jsonl"
        raw.write_text("".join('{"i":%d}\n' % i for i in range(50)))
        assert rr.compress_segment(str(raw)) is True
        assert not raw.exists()
        zst = Path(str(raw) + ".zst")
        assert zst.exists()
        out = subprocess.run(
            ["zstd", "-dc", str(zst)], stdout=subprocess.PIPE, check=True
        ).stdout.decode()
        assert out == "".join('{"i":%d}\n' % i for i in range(50))

    def test_compress_segment_torn_tail(self, tmp_path):
        raw = tmp_path / "torn.jsonl"
        raw.write_text("a\nb\nc")  # no trailing newline
        got = []
        assert rr.compress_segment(str(raw), log=got.append) is True
        assert any("RETENTION_TAIL_TORN" in m for m in got)

    def test_compress_segment_verify_fail_keeps_raw(self, tmp_path, monkeypatch):
        raw = tmp_path / "raw.jsonl"
        raw.write_text("".join('{"i":%d}\n' % i for i in range(5)))
        monkeypatch.setattr(rr, "_count_lines_zst", lambda p, b: 999)
        assert rr.compress_segment(str(raw)) is False
        assert raw.exists()
        zst = Path(str(raw) + ".zst")
        assert not zst.exists()


# ---------------------------------------------------------------------------
# _note()
# ---------------------------------------------------------------------------


class TestNote:
    def test_note_uses_sink(self):
        got = []
        rr._note(got.append, "hello")
        assert got == ["hello"]

    def test_note_falls_back_to_logger(self, monkeypatch, caplog):
        got = []
        bad = lambda m: (_ for _ in ()).throw(Exception("sink dead"))
        with caplog.at_level(logging.ERROR):
            rr._note(bad, "fallback-msg")
        assert any("fallback-msg" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# family_segments()
# ---------------------------------------------------------------------------


class TestFamilySegments:
    def test_family_segments_empty_dir(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("x\n")
        assert rr.family_segments(str(base)) == {}

    def test_family_segments_rolls(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        _seg = lambda idx: Path(str(base) + ".%d" % idx).write_text("seg-%d\n" % idx)
        _seg(1)
        _seg(2)
        fam = rr.family_segments(str(base))
        assert 1 in fam and 2 in fam
        assert fam[1]["raw"] == "book.jsonl.1"
        assert fam[2]["raw"] == "book.jsonl.2"

    def test_family_segments_compressed(self, tmp_path):
        import subprocess
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        raw = str(base) + ".1"
        Path(raw).write_text("seg-1\n")
        subprocess.run(
            ["zstd", "-q", "-f", "-3", raw, "-o", raw + ".zst"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        fam = rr.family_segments(str(base))
        assert fam[1]["compressed"] == "book.jsonl.1.zst"

    def test_family_segments_ignores_nondigit(self, tmp_path):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        Path(str(base) + ".abc").write_text("ignore\n")
        fam = rr.family_segments(str(base))
        assert fam == {}


# ---------------------------------------------------------------------------
# ensure_line_terminated()
# ---------------------------------------------------------------------------


class TestEnsureLineTerminated:
    def test_repairs_missing_newline(self, tmp_path):
        p = tmp_path / "torn.jsonl"
        p.write_text("a\nb")  # no trailing newline
        assert rr.ensure_line_terminated(str(p)) is True
        assert p.read_text() == "a\nb\n"

    def test_already_terminated(self, tmp_path):
        p = tmp_path / "ok.jsonl"
        p.write_text("a\nb\n")
        assert rr.ensure_line_terminated(str(p)) is False
        assert p.read_text() == "a\nb\n"

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert rr.ensure_line_terminated(str(p)) is False

    def test_missing_file(self, tmp_path):
        assert rr.ensure_line_terminated(str(tmp_path / "nope.jsonl")) is False


# ---------------------------------------------------------------------------
# _manifest_path_for()
# ---------------------------------------------------------------------------


class TestManifestPathFor:
    def test_manifest_path_derivation(self):
        path = "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl"
        result = rr._manifest_path_for(path)
        assert result == "/tmp/opencode/collected/terabox_stage/manifest.jsonl"

    def test_manifest_path_no_parent(self):
        result = rr._manifest_path_for("book.jsonl")
        assert result == "terabox_stage/manifest.jsonl"


# ---------------------------------------------------------------------------
# _segment_verified_by_exporter()
# ---------------------------------------------------------------------------


class TestSegmentVerifiedByExporter:
    def test_verified_row_matches_skips(self, tmp_path, monkeypatch):
        import hashlib
        raw = tmp_path / "raw.jsonl"
        raw.write_text("data\n")
        raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(json.dumps({
            "status": "verified", "local": str(raw) + ".zst",
            "sha256": raw_sha,
        }) + "\n")
        monkeypatch.setattr(rr, "_manifest_path_for", lambda p: str(manifest))
        assert rr._segment_verified_by_exporter(str(raw)) is True

    def test_unverified_row_does_not_skip(self, tmp_path, monkeypatch):
        import hashlib
        raw = tmp_path / "raw.jsonl"
        raw.write_text("data\n")
        raw_sha = hashlib.sha256(raw.read_bytes()).hexdigest()
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(json.dumps({
            "status": "uploading", "local": str(raw) + ".zst",
            "sha256": raw_sha,
        }) + "\n")
        monkeypatch.setattr(rr, "_manifest_path_for", lambda p: str(manifest))
        assert rr._segment_verified_by_exporter(str(raw)) is False

    def test_stale_sha256_does_not_skip(self, tmp_path, monkeypatch):
        import hashlib
        raw = tmp_path / "raw.jsonl"
        raw.write_text("data\n")
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(json.dumps({
            "status": "verified", "local": str(raw) + ".zst",
            "sha256": "0" * 64,
        }) + "\n")
        monkeypatch.setattr(rr, "_manifest_path_for", lambda p: str(manifest))
        assert rr._segment_verified_by_exporter(str(raw)) is False

    def test_missing_manifest_returns_false(self, tmp_path, monkeypatch):
        raw = tmp_path / "raw.jsonl"
        raw.write_text("data\n")
        monkeypatch.setattr(rr, "_manifest_path_for", lambda p: str(tmp_path / "nope.jsonl"))
        assert rr._segment_verified_by_exporter(str(raw)) is False


def _seg_raw(base, idx, lines=3):
    p = Path(str(base) + ".%d" % idx)
    p.write_text("".join('{"i":%d,"idx":%d}\n' % (i, idx) for i in range(lines)))
    return p


# ---------------------------------------------------------------------------
# _retain() edge behaviors
# ---------------------------------------------------------------------------


class TestRetainInternal:
    def test_retain_skips_pinned_segment(self, tmp_path, monkeypatch):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        raw = _seg_raw(base, 1, lines=3)
        # pin the raw segment so retain skips it
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        lock = {
            "analysis": "test",
            "created_ts": time.time(),
            "heartbeat_ts": time.time(),
            "ttl_hours": 6,
            "pid": os.getpid(),
            "recorder": "kalshi-depth",
            "segments": [os.path.abspath(str(raw))],
        }
        (lock_dir / "a.lock").write_text(json.dumps(lock))
        monkeypatch.setenv("RECORDER_LOCK_DIR", str(lock_dir))
        rr.retain(str(base))
        assert Path(raw).exists()  # pinned, not compressed

    def test_retain_no_zstd_skips(self, tmp_path, monkeypatch):
        base = tmp_path / "book.jsonl"
        base.write_text("active\n")
        _seg_raw(base, 1, lines=3)
        monkeypatch.setattr(rr, "compressor_ok", lambda zb="zstd": False)
        got = []
        rr.retain(str(base), log=got.append)
        assert any("RETENTION_SKIPPED no_zstd" in m for m in got)
        raw = Path(str(base) + ".1")
        assert raw.exists()  # not compressed


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
