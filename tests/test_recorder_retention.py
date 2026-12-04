"""Retention for the jsonl recorders: compress-then-verify-then-delete,
keep-limit, active-file safety. Deterministic, no network; uses the real zstd
binary for reads/writes of tiny files."""
import os
import subprocess
import sys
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
    with caplog.at_level(logging.WARNING):
        rr.check_headroom(str(base))
    assert not caplog.records


def test_headroom_callback_sink_and_no_raise(monkeypatch):
    got = []
    monkeypatch.setenv("RECORDER_MIN_FREE_GB", "1000000")
    # a missing directory must not raise inside a recorder write path
    rr.check_headroom("/nonexistent-dir-xyz/book.jsonl", log_fn=got.append)
    assert not got
    monkeypatch.setattr(rr, "min_free_gb", lambda: 1e9)
    rr.check_headroom("/tmp", log_fn=got.append)
    assert got and "RETENTION_DISK_LOW" in got[0]
