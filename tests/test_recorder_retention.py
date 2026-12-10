"""Retention for the jsonl recorders: compress-then-verify-then-delete,
keep-limit, active-file safety. Deterministic, no network; uses the real zstd
binary for reads/writes of tiny files."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import logging  # noqa: E402

import pytest  # noqa: E402

import recorder_retention as rr  # noqa: E402


def _seg(base, idx, lines=3):
    p = Path(str(base) + ".%d" % idx)
    p.write_text("".join('{"i":%d,"idx":%d}\n' % (i, idx) for i in range(lines)))
    return p


def _always_raises(path, log=None, zstd_bin="zstd"):
    raise RuntimeError("retention thread died")


def test_count_lines_zst_streams_and_matches_buffered(tmp_path):
    """AUDIT MUST-FIX 3 (Delta, 2026-12-04): the verify count must not hold
    the whole decompressed segment in RAM (it runs inside __roll__/_fh on the
    recorder write path). Streamed count must equal the buffered count, and a
    nonzero zstd exit must still raise so an unverified .zst is never verified.
    Measured on the real 25,036,332-line segment
    /tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl.zst: old
    maxrss 4,531,776 KB / new 14,336 KB, identical count."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    raw = _seg(base, 1, lines=500)
    zst = Path(str(raw) + ".zst")
    subprocess.run(["zstd", "-q", "-f", "-3", str(raw), "-o", str(zst)], check=True)
    buffered = subprocess.run(
        ["zstd", "-dc", str(zst)], stdout=subprocess.PIPE, check=True
    ).stdout.count(b"\n")
    assert buffered == 500
    assert rr._count_lines_zst(str(zst), "zstd") == buffered
    # failure is still a failure: compress_segment keeps the raw file
    bogus = tmp_path / "bogus.zst"
    bogus.write_bytes(b"this is not a zstd frame")
    with pytest.raises(subprocess.SubprocessError):
        rr._count_lines_zst(str(bogus), "zstd")


def test_keep_limit_deletes_only_after_compression(tmp_path):
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"active":true}\n')
    for i in range(1, 5):
        _seg(base, i)
    rr.retain(str(base))
    # active file untouched, still raw
    assert base.read_text() == '{"active":true}\n'
    # newest 2 (keep=3) survive, compressed
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert (tmp_path / "book_kxbtc15m.jsonl.2.zst").exists()
    # older ones deleted (raw and compressed forms)
    for i in (3, 4):
        assert not (tmp_path / ("book_kxbtc15m.jsonl.%d" % i)).exists()
        assert not (tmp_path / ("book_kxbtc15m.jsonl.%d.zst" % i)).exists()
    # surviving compressed copies decompress to the original content
    import subprocess
    for i in (1, 2):
        out = subprocess.run(
            ["zstd", "-dc", str(tmp_path / ("book_kxbtc15m.jsonl.%d.zst" % i))],
            stdout=subprocess.PIPE, check=True).stdout
        assert out == "".join(
            '{"i":%d,"idx":%d}\n' % (j, i) for j in range(3)).encode()


def test_retain_runs_in_the_roll_window_active_absent(tmp_path):
    """__roll__ renames path -> path.1 and calls retain(path) before the
    recorder reopens the active file. retain() must still compress in that
    window: with an early return on a missing active path the hook was a
    no-op and cold segments stayed raw (2026-12-04)."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    raw = _seg(base, 1)
    assert not base.exists()  # the caller has not reopened yet
    rr.retain(str(base))
    assert not raw.exists()                    # raw gone -> compressed
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    # retention must not create the active file the recorder owns
    assert not base.exists()


def test_compression_verified_before_deletion(tmp_path, monkeypatch):
    base = tmp_path / "trade_kxeth15m.jsonl"
    base.write_text('{"active":true}\n')
    raw = _seg(base, 1, lines=5)
    # verification fails: decompressed count differs from the raw count
    monkeypatch.setattr(rr, "_count_lines_zst", lambda p, b: 999)
    rr.retain(str(base))
    # raw segment survives: a segment is never deleted on an unverified copy
    assert raw.exists()
    assert raw.read_text() == "".join('{"i":%d,"idx":1}\n' % j for j in range(5))
    # no stale/incorrect compressed copy left behind
    assert not (tmp_path / "trade_kxeth15m.jsonl.1.zst").exists()


def test_active_file_never_touched(tmp_path, monkeypatch):
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n{"a":2}\n')
    before = (base.read_text(), os.path.getmtime(str(base)))
    time.sleep(0.01)
    _seg(base, 1)
    monkeypatch.setenv("RECORDER_KEEP_SEGMENTS", "1")  # keep only the active file
    rr.retain(str(base))
    assert (base.read_text(), os.path.getmtime(str(base))) == before
    assert not (tmp_path / "book_kxbtc15m.jsonl.zst").exists()
    assert not (tmp_path / "book_kxbtc15m.jsonl.1").exists()

def test_headroom_warns_below_threshold(tmp_path, monkeypatch, caplog):
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    monkeypatch.setenv("RECORDER_MIN_FREE_GB", "1000000")  # always below
    with caplog.at_level(logging.WARNING):
        rr.check_headroom(str(base))
    assert any("RETENTION_DISK_LOW" in r.message for r in caplog.records)


def test_headroom_silent_above_threshold(tmp_path, monkeypatch, caplog):
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    monkeypatch.setenv("RECORDER_MIN_FREE_GB", "0.000001")
    monkeypatch.setenv("RECORDER_MIN_FREE_PCT", "0")  # percentage floor off too
    with caplog.at_level(logging.WARNING):
        rr.check_headroom(str(base))
    assert not caplog.records


def test_headroom_fires_before_writes_fail_on_a_big_volume(tmp_path, monkeypatch):
    """GAP 2026-12-04: on the 96GiB evidence volume a 2GiB absolute floor
    never fired while writes were already failing with ENOSPC at 90-95%
    used. The percentage share of the volume must fire first."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    monkeypatch.setenv("RECORDER_MIN_FREE_GB", "2.0")
    monkeypatch.setenv("RECORDER_MIN_FREE_PCT", "15.0")
    total = 96 * 1024 ** 3
    free = int(total * 0.07)  # 93% used: writes are already failing here
    fake = type("VFS", (), {"f_bavail": free // 4096, "f_frsize": 4096,
                            "f_blocks": total // 4096})()
    monkeypatch.setattr(rr.os, "statvfs", lambda *a, **k: fake)
    got = []
    rr.check_headroom(str(base), log_fn=got.append)
    assert got and "RETENTION_DISK_LOW" in got[0]
    assert "threshold=14.4GiB" in got[0]


def _drain(timeout=10.0):
    """Wait until no family has a retain in flight. Only the private set the
    guard itself maintains; no polling on file effects."""
    deadline = time.monotonic() + timeout
    while rr._RETAIN_RUNNING:
        if time.monotonic() > deadline:
            raise AssertionError("retention still running: %r" % (rr._RETAIN_RUNNING,))
        time.sleep(0.01)


# --- AUDIT 11 (Delta, 2026-12-04): retention off the event loop -----------
#
# retain() used to run synchronously inside the recorders' __roll__ -> _fh,
# i.e. ON the asyncio event loop that also drives the WebSocket. A measured
# 4.3GB rotation stalls that loop ~30s while compression+verify+unlink runs,
# against a websockets 8MB max_size buffer that overflows in ~4.7s at the
# measured ~1700 records/s: one reconnect and a gap in the irreplaceable
# evidence stream. The ordering that makes a worker thread safe is pinned by
# __roll__ itself - it renames path -> path.1 and the recorder closes the old
# handle BEFORE calling retention - so only COLD segments are touched and the
# active file is never blocked.


def test_retain_async_runs_off_the_calling_thread(tmp_path, monkeypatch):
    base = tmp_path / "book_kxbtc15m.jsonl"
    _seg(base, 1)
    seen = {}
    done = threading.Event()
    real_retain = rr.retain

    def wrapped(path, log=None, zstd_bin="zstd"):
        seen["name"] = threading.current_thread().name
        seen["main"] = threading.current_thread() is threading.main_thread()
        done.set()
        return real_retain(path, log=log, zstd_bin=zstd_bin)

    monkeypatch.setattr(rr, "retain", wrapped)
    rr.retain_async(str(base))
    assert done.wait(10), "retention never started"
    assert seen["main"] is False
    assert seen["name"] == "retain-book_kxbtc15m.jsonl"
    _drain()
    # the real job still ran: compresses, verifies, unlinks the raw
    assert not (tmp_path / "book_kxbtc15m.jsonl.1").exists()
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()


def test_retain_async_guards_one_retain_per_family(tmp_path, monkeypatch):
    """Two rotations of the same family inside one retention run would race on
    the same path.N files; the guard must serialise them - and must NOT
    serialise a different family, which has its own files."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    _seg(base, 1)
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def slow(path, log=None, zstd_bin="zstd"):
        calls.append(path)
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(rr, "retain", slow)
    rr.retain_async(str(base))
    assert entered.wait(10)
    # a second rotation of the SAME family while one is still running
    rr.retain_async(str(base))
    assert calls == [str(base)]
    # a different family is not blocked: evidence-plane recorders run four
    other = tmp_path / "trade_kxeth15m.jsonl"
    _seg(other, 1)
    rr.retain_async(str(other))
    assert len(calls) == 2
    assert calls[-1] == str(other)
    release.set()
    _drain()
    # the skipped family's cold segment is still there for the next rotation
    assert (tmp_path / "book_kxbtc15m.jsonl.1").exists()


def test_retain_async_failure_is_not_silent(tmp_path, monkeypatch, caplog):
    """A dead thread must say so: a silently skipped verification is a segment
    that never gets deleted and a disk that fills again. With a sink (every
    recorder passes its own log) the message lands there."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    monkeypatch.setattr(rr, "retain", _always_raises)
    got = []
    with caplog.at_level(logging.ERROR):
        rr.retain_async(str(base), log=got.append)
        _drain()
    assert any("RETENTION_ERROR" in m for m in got)
    # the failure must not wedge the family's guard
    assert str(base) not in rr._RETAIN_RUNNING


def test_retain_async_failure_reaches_the_logger_without_a_sink(
        tmp_path, monkeypatch, caplog):
    """No sink configured: the module logger still reports it, so a failure
    can never vanish. lastResort also sends it to stderr, i.e. the journal."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    monkeypatch.setattr(rr, "retain", _always_raises)
    with caplog.at_level(logging.ERROR):
        rr.retain_async(str(base))
        _drain()
    assert any("RETENTION_ERROR" in r.getMessage() for r in caplog.records)


def test_retain_async_spawn_failure_is_not_silent(tmp_path, monkeypatch, caplog):
    """Cannot even start the thread: that is the one case where a segment would
    stay raw forever, so it is reported to the sink AND the logger, and the
    family's guard must be released so the next rotation can retry."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')

    class _Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("cannot start new thread")

    monkeypatch.setattr(rr.threading, "Thread", _Boom)
    got = []
    with caplog.at_level(logging.ERROR):
        rr.retain_async(str(base), log=got.append)
        assert any("RETENTION_SPAWN_FAIL" in m for m in got)
        other = tmp_path / "trade_kxeth15m.jsonl"
        other.write_text('{"a":1}\n')
        rr.retain_async(str(other))
        assert any("RETENTION_SPAWN_FAIL" in r.getMessage() for r in caplog.records)
    assert str(base) not in rr._RETAIN_RUNNING  # a retry must stay possible
    got = []
    monkeypatch.setenv("RECORDER_MIN_FREE_GB", "1000000")
    # a missing directory must not raise inside a recorder write path
    rr.check_headroom("/nonexistent-dir-xyz/book.jsonl", log_fn=got.append)
    assert not got
    monkeypatch.setattr(rr, "min_free_gb", lambda: 1e9)
    rr.check_headroom("/tmp", log_fn=got.append)
    assert got and "RETENTION_DISK_LOW" in got[0]


def test_retain_skips_verified_segments_unchanged_zst(tmp_path, monkeypatch):
    """When the exporter's manifest has a 'verified' row for a segment,
    retention must not re-compress it: the raw .zst must remain unchanged
    (sha256 and mtime preserved), and the raw .jsonl is deleted.

    This closes the defect: previously retention would re-compress already-
    shipped segments, changing their sha256 and preventing the
    verify-before-delete guard from pruning them."""
    import json
    import hashlib
    import os
    import subprocess

    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n{"b":2}\n')

    # Create a raw segment (simulates a rolled segment)
    raw = _seg(base, 1, lines=3)  # Creates base.1

    # Pre-create a .zst from the raw segment (simulates previous compression
    # by retention followed by exporter ship + manifest verify)
    zst_path = Path(str(raw) + ".zst")
    subprocess.run(
        ["zstd", "-q", "-f", "-3", str(raw), "-o", str(zst_path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Record the original sha256 and mtime of the .zst
    original_zst_sha256 = hashlib.sha256(zst_path.read_bytes()).hexdigest()
    original_zst_mtime = os.path.getmtime(str(zst_path))

    # Create a manifest with a verified row for this segment's local path
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "status": "verified",
        "local": str(raw),
    }) + "\n")

    # Monkeypatch the manifest path function to point to our test manifest
    monkeypatch.setattr(rr, "_manifest_path_for", lambda path: str(manifest))

    # Record original raw file mtime
    original_raw_mtime = os.path.getmtime(str(raw))

    # Run retention
    rr.retain(str(base))

    # The raw segment should have been deleted (it was verified and shipped)
    assert not raw.exists(), "Verified raw segment should have been deleted"

    # The .zst should NOT have been rewritten (sha256 and mtime unchanged)
    assert zst_path.exists(), ".zst should still exist"
    new_zst_sha256 = hashlib.sha256(zst_path.read_bytes()).hexdigest()
    new_zst_mtime = os.path.getmtime(str(zst_path))
    assert new_zst_sha256 == original_zst_sha256, \
        f".zst sha256 changed after retention with verified manifest"
    assert new_zst_mtime == original_zst_mtime, \
        f".zst mtime changed after retention with verified manifest"


def test_retain_behaves_as_before_without_manifest(tmp_path):
    """With an empty or absent manifest, retention behaves exactly as before:
    segments are compressed per the age/keep rules and old compressed segments
    beyond the keep limit are deleted.

    This ensures the manifest consultation is an opt-in skip, not a change
    to the default pruning behaviour."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')

    # Create a raw segment (simulates a rolled segment)
    raw = _seg(base, 1)  # Creates base.1, return the Path

    # No manifest is created - retention must fall back to old behaviour
    rr.retain(str(base))

    # Without a manifest, the segment should be compressed (raw deleted,
    # .zst created).  The exact outcome depends on default keep/age settings:
    # with RECORDER_KEEP_SEGMENTS=3 and COMPRESS_AGE_HOURS=0, the newest
    # cold segment gets compressed and kept, older ones are pruned.
    # At minimum, the retain run must not raise or wedge.
    # Verify at least that no .zst was created for the active file,
    # and the retain did not crash.
    # The key assertion: retain must not have left the raw segment intact
    # when no manifest exists (it should compress or prune).
    # Since we have only one cold segment and keep=3, it gets compressed.
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists(), \
        "Without manifest, cold segment should be compressed"
    assert not raw.exists(), "Without manifest, raw segment should be compressed away"


def test_absent_manifest_is_reported_not_silent(tmp_path, monkeypatch, caplog):
    """A lost exporter manifest must be REPORTED, not reverted-to silently.

    The manifest is a single local file; when it vanished on 2026-12-10 the
    verified-segment skip silently read False for every segment and retention
    re-compressed with no explanation in the log. Absent manifest must now emit
    RETENTION_MANIFEST_ABSENT naming the path, and behaviour must be unchanged
    from the pre-skip code (the raw is compressed, nothing is deleted)."""
    import logging

    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    raw = _seg(base, 1, lines=3)
    manifest = tmp_path / "absent.jsonl"   # deliberately never created

    monkeypatch.setattr(rr, "_manifest_path_for", lambda path: str(manifest))
    got = []
    with caplog.at_level(logging.DEBUG):
        rr.retain(str(base), log=got.append)

    loud = [m for m in got if "RETENTION_MANIFEST_ABSENT" in m]
    assert loud, "absent manifest must be reported, not silent: %r" % (got,)
    assert str(manifest) in loud[0], "the absent path must be named"
    # Behaviour is EXACTLY the pre-skip behaviour: compressed, not deleted.
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert not raw.exists(), "the raw must be compressed away, not deleted raw"


def test_present_manifest_is_not_reported(tmp_path, monkeypatch):
    """With a manifest on disk, no absence alarm is emitted."""
    import json

    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    _seg(base, 1, lines=3)
    manifest = tmp_path / "present.jsonl"
    manifest.write_text(json.dumps({"status": "verified", "local": "x"}) + "\n")

    monkeypatch.setattr(rr, "_manifest_path_for", lambda path: str(manifest))
    got = []
    rr.retain(str(base), log=got.append)
    assert not [m for m in got if "RETENTION_MANIFEST_ABSENT" in m], \
        "a present manifest must not raise the alarm: %r" % (got,)


def test_skip_matches_the_manifest_shape_production_writes(tmp_path, monkeypatch):
    """The skip must match the manifest the EXPORTER writes, not a fixture shape.

    The exporter's rows record the SHIPPED object's path - the .zst - while this
    function is handed the RAW segment by family_segments(). Comparing the raw
    path against the .zst rows can never match, and in production it never did:
    RETENTION_SKIP verified had fired ZERO times (measured 2026-12-10), so
    retention re-compressed already-shipped segments and the exporter's deletion
    guard kept refusing the local copy. The existing test passed only because its
    fixture put the RAW path in the manifest's local field - a shape production
    never produces.
    """
    import json
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"a":1}\n')
    raw = _seg(base, 1, lines=3)
    manifest = tmp_path / "manifest.jsonl"
    # the shape the exporter writes: local is the .zst, not the raw
    manifest.write_text(json.dumps({
        "status": "verified", "local": str(raw) + ".zst", "snap_bytes": 99,
    }) + "\n")

    monkeypatch.setattr(rr, "_manifest_path_for", lambda path: str(manifest))
    assert rr._segment_verified_by_exporter(str(raw)) is True, \
        "a verified .zst row must skip the raw segment it was made from"

    # and the raw path itself must still match, for a manifest that records it
    manifest.write_text(json.dumps({
        "status": "verified", "local": str(raw), "snap_bytes": 99,
    }) + "\n")
    assert rr._segment_verified_by_exporter(str(raw)) is True

    # an unverified row must NOT skip, whatever path it names
    manifest.write_text(json.dumps({
        "status": "uploading", "local": str(raw) + ".zst",
    }) + "\n")
    assert rr._segment_verified_by_exporter(str(raw)) is False
