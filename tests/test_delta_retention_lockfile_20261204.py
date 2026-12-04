"""Delta 2026-12-04: analysis lockfile pinning + orphan-zst adoption in
recorder_retention. Covers the DESTROY paths retention takes: compress (raw
-> .zst unlink) and prune (keep-loop unlink), each with an absent, a live, a
TTL-expired and a dead-pid lock. Deterministic; real zstd on tiny files; the
lock dir is redirected to tmp_path so the live /tmp/opencode/analysis locks
of other lanes are never read."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

import recorder_retention as rr  # noqa: E402


def _seg(base, idx, lines=3):
    p = Path(str(base) + ".%d" % idx)
    p.write_text("".join('{"i":%d,"idx":%d}\n' % (i, idx) for i in range(lines)))
    return p


def _zst(base, idx, lines=3):
    """A pre-made, verified compressed segment (the archival form the keep
    loop deletes)."""
    p = Path(str(base) + ".%d.zst" % idx)
    raw = _seg(base, idx, lines)
    subprocess.run(
        ["zstd", "-q", "-f", "-3", str(raw), "-o", str(p)], check=True)
    raw.unlink()
    return p


def _write_lock(lock_dir, lock, name="analysis_test.lock"):
    lock_dir.mkdir(parents=True, exist_ok=True)
    p = lock_dir / name
    p.write_text(json.dumps(lock))
    return p


def _live(now, segments, ttl_hours=6.0, pid=None):
    return {"analysis": "delta_lock_test", "created_ts": now,
            "heartbeat_ts": now, "ttl_hours": ttl_hours,
            "pid": os.getpid() if pid is None else pid,
            "recorder": "kalshi-depth", "segments": [str(s) for s in segments]}


@pytest.fixture
def lock_dir(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    monkeypatch.setenv("RECORDER_LOCK_DIR", str(d))
    return d


def _a_dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert proc.returncode == 0
    return proc.pid


# --- live lock: pinned from BOTH destroy paths ----------------------------


def test_live_lock_pins_raw_and_compressed(tmp_path, lock_dir):
    """A live analysis lock protects its raw segment from compression AND its
    compressed segment from the keep-loop prune, while unpinned siblings of
    the same family are still compressed and pruned normally."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"active":true}\n')
    raw_pinned = _seg(base, 1)                    # pinned: must stay raw
    raw_free = _seg(base, 2)                      # unpinned: compressed
    zst_pruned = _zst(base, 5)                  # beyond keep, unpinned: pruned
    zst_pinned = _zst(base, 4)                  # beyond keep but pinned: lives
    zst_within = _zst(base, 3)                  # within keep: untouched
    now = time.time()
    _write_lock(lock_dir, _live(now, [raw_pinned, zst_pinned]))
    logs = []
    rr.retain(str(base), log=logs.append)
    # compress path skipped for the pinned raw segment
    assert raw_pinned.exists() and raw_pinned.read_text().startswith('{"i":0')
    assert not (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    # prune path skipped for the pinned compressed segment
    assert zst_pinned.exists()
    # the unpinned siblings still went through retention
    assert not raw_free.exists()
    assert (tmp_path / "book_kxbtc15m.jsonl.2.zst").exists()
    assert not zst_pruned.exists()   # beyond keep=3 -> pruned
    assert zst_within.exists()       # within keep -> untouched
    assert any("RETENTION_PINNED" in m for m in logs)


def test_stale_lock_does_not_protect_and_is_swept(tmp_path, lock_dir):
    """A heartbeat older than ttl_hours is stale: the lock pins nothing (the
    raw segment is compressed) and the lock file is removed from the dir."""
    base = tmp_path / "trade_kxeth15m.jsonl"
    base.write_text('{"active":true}\n')
    raw = _seg(base, 1)
    stale = _live(time.time() - 10 * 3600, [raw])  # 10h > default 6h TTL
    p = _write_lock(lock_dir, stale)
    rr.retain(str(base))
    assert not raw.exists()
    assert (tmp_path / "trade_kxeth15m.jsonl.1.zst").exists()
    assert not p.exists()  # swept
    assert rr.read_locks() == set()


def test_dead_pid_lock_does_not_protect_and_is_swept(tmp_path, lock_dir):
    """A crashed analysis leaves a fresh heartbeat: the dead pid still makes
    the lock stale (a bounded pin, never an infinite one) and it is swept."""
    base = tmp_path / "book_kxeth15m.jsonl"
    base.write_text('{"active":true}\n')
    raw = _seg(base, 1)
    now = time.time()
    lock = _live(now, [raw], pid=_a_dead_pid())
    p = _write_lock(lock_dir, lock)
    rr.retain(str(base))
    assert not raw.exists()                       # pin ignored
    assert (tmp_path / "book_kxeth15m.jsonl.1.zst").exists()
    assert not p.exists()                         # swept


def test_lock_read_failure_never_breaks_retention(tmp_path, lock_dir):
    """A lock is an optimisation: malformed JSON, a missing lock dir and an
    unreadable file must leave retention's behaviour unchanged."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"active":true}\n')
    _seg(base, 1)
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "garbage.lock").write_text("not json {")
    (lock_dir / "notes.txt").write_text("ignored, not a *.lock")
    rr.retain(str(base))
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert (lock_dir / "garbage.lock").exists()   # a bad lock is never deleted


# --- orphan adoption ------------------------------------------------------


def test_orphan_zst_is_adopted_and_survives(tmp_path, lock_dir):
    """<base>.zst (pre-convention orphan, invisible to family_segments) is
    renamed <base>.0.zst on the retain call: sorted() first -> deleted LAST
    by the keep loop, so the segment is counted, not destroyed."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"active":true}\n')
    orphan = Path(str(base) + ".zst")
    orphan.parent.mkdir(parents=True, exist_ok=True)
    raw = _seg(tmp_path / "book_kxbtc15m.jsonl.orphan", 1, lines=4)
    subprocess.run(
        ["zstd", "-q", "-f", "-3", str(raw), "-o", str(orphan)], check=True)
    raw.unlink()
    before = orphan.read_bytes()
    for i in (1, 2):
        _seg(base, i)
    rr.retain(str(base))
    adopted = tmp_path / "book_kxbtc15m.jsonl.0.zst"
    assert adopted.exists() and adopted.read_bytes() == before
    assert not orphan.exists()
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    # a sibling beyond keep is still pruned: adoption only changed the index
    assert not (tmp_path / "book_kxbtc15m.jsonl.2.zst").exists()


def test_suffixed_archives_are_not_adopted(tmp_path, lock_dir):
    """EXACT-NAME rule: .pre_intfix.zst and every other suffixed archive is
    a deliberate archive and must stay invisible to the family."""
    base = tmp_path / "book_kxeth15m.jsonl"
    base.write_text('{"active":true}\n')
    archive = Path(str(base) + ".pre_intfix.zst")
    raw = _seg(tmp_path / "book_kxeth15m.jsonl.archive", 1, lines=4)
    subprocess.run(
        ["zstd", "-q", "-f", "-3", str(raw), "-o", str(archive)], check=True)
    raw.unlink()
    before = archive.read_bytes()
    _seg(base, 1)
    rr.retain(str(base))
    assert archive.exists() and archive.read_bytes() == before
    assert not (tmp_path / "book_kxeth15m.jsonl.pre_intfix.0.zst").exists()


def test_no_orphan_no_index_zero(tmp_path, lock_dir):
    """Normal (non-orphan) family: adoption is a no-op, retention behaves
    exactly as before."""
    base = tmp_path / "book_kxbtc15m.jsonl"
    base.write_text('{"active":true}\n')
    for i in range(1, 5):
        _seg(base, i)
    rr.retain(str(base))
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert (tmp_path / "book_kxbtc15m.jsonl.2.zst").exists()
    assert not (tmp_path / "book_kxbtc15m.jsonl.0.zst").exists()
    for i in (3, 4):
        assert not (tmp_path / ("book_kxbtc15m.jsonl.%d" % i)).exists()
        assert not (tmp_path / ("book_kxbtc15m.jsonl.%d.zst" % i)).exists()