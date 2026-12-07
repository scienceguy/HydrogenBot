"""Tests for tools/archive_reader.py - the archive as a backtest input.

Everything here is offline: the drive is a fake object serving bytes from a
dict, the manifest is a tmp file, and the cache root is a tmp dir, so no
socket is opened and nothing on the real archive or drive is touched.

Proven here:
  a) a verified segment is cached, and a second read is served from the cache
     WITHOUT a drive call - but re-verified first (a corrupted cache file is
     loud, never used);
  b) a missing manifest row, a digest mismatch and an unreachable segment all
     fail LOUDLY (ArchiveError) and leave no cache file behind;
  c) retention prunes only cache files, never the drive.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import archive_reader as ar  # noqa: E402

ROW = {"local": "/tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl",
       "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_kxbtc15m.zst",
       "snap_bytes": 4000, "sha256": "raw-sha", "zst_sha256": "zst-sha",
       "bytes": 1, "lines": 3, "ts": 1796450107}


class FakeDrive:
    """Serves remote -> bytes, counting every download. Anything not in the
    table is UNREACHABLE, exactly like the two rclone-invisible Kalshi book
    objects (the reader must never fall back to another view of the drive)."""

    def __init__(self, blobs=None):
        self.blobs = blobs or {}
        self.calls = []

    def download_bytes(self, remote, **kw):
        self.calls.append(remote)
        if remote not in self.blobs:
            raise OSError("404 directory not found: %s" % remote)
        return iter([self.blobs[remote]])


def _zst_blob(tmp_path, rows, **overrides):
    """A real .zst of `rows` plus the manifest row that describes it exactly."""
    raw = b"".join((json.dumps(r) + "\n").encode() for r in rows)
    blob = subprocess.run(["zstd", "-q", "-c"], input=raw,
                          capture_output=True, check=True).stdout
    row = dict(ROW)
    row["zst_sha256"] = hashlib.sha256(blob).hexdigest()
    row["bytes"] = len(blob)
    row["lines"] = len(rows)
    row["sha256"] = hashlib.sha256(raw).hexdigest()
    row.update(overrides)
    path = tmp_path / "seg.zst"
    path.write_bytes(blob)
    return row, path.read_bytes()


def _write_manifest(tmp_path, rows):
    p = tmp_path / "manifest.jsonl"
    with open(p, "w") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")
    return str(p)


# (a) fetch verifies, caches, and re-uses the cache without a drive call.
def test_fetch_verifies_then_caches(tmp_path):
    row, blob = _zst_blob(tmp_path, [{"ts": 1, "ticker": "KXBTC15M-26DEC050100-00"},
                                     {"ts": 2, "ticker": "KXBTC15M-26DEC050100-00"},
                                     {"ts": 3, "ticker": "KXBTC15M-26DEC050100-00"}])
    drive = FakeDrive({row["remote"]: blob})
    path, got = ar.fetch_segment(row, cache_root=str(tmp_path / "c"),
                                 drive=drive)
    assert got["source"] == "drive" and got["lines"] == 3
    assert os.path.basename(path) == ar.cache_name(row)
    assert drive.calls == [row["remote"]]
    # a second read in a "fresh process" (new reader state) hits the cache
    drive2 = FakeDrive({row["remote"]: blob})
    path2, got2 = ar.fetch_segment(row, cache_root=str(tmp_path / "c"),
                                   drive=drive2)
    assert drive2.calls == [], "a verified cache copy must not re-download"
    assert path2 == path and got2["source"] == "cache"


def test_corrupt_cache_file_is_loud(tmp_path):
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    drive = FakeDrive({row["remote"]: blob})
    root = str(tmp_path / "c")
    path, _ = ar.fetch_segment(row, cache_root=root, drive=drive)
    with open(path, "r+b") as f:                # flip one byte in the middle
        f.seek(10)
        b = f.read(1)
        f.seek(10)
        f.write(bytes([b[0] ^ 0xFF]))
    with pytest.raises(ar.ArchiveError):
        ar.fetch_segment(row, cache_root=root, drive=FakeDrive())


def test_digest_mismatch_is_loud_and_leaves_no_cache(tmp_path):
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    drive = FakeDrive({row["remote"]: blob[:-1] + b"\x00"})
    with pytest.raises(ar.ArchiveError) as exc:
        ar.fetch_segment(row, cache_root=str(tmp_path / "c"), drive=drive)
    assert "digest mismatch" in str(exc.value)
    assert os.listdir(tmp_path / "c") == [], "a bad segment is never cached"


def test_line_count_mismatch_is_loud(tmp_path):
    row, blob = _zst_blob(tmp_path, [{"ts": 1}], lines=99)
    drive = FakeDrive({row["remote"]: blob})
    with pytest.raises(ar.ArchiveError) as exc:
        ar.fetch_segment(row, cache_root=str(tmp_path / "c"), drive=drive)
    assert "lines" in str(exc.value)


def test_unreachable_segment_is_loud(tmp_path):
    row, _blob = _zst_blob(tmp_path, [{"ts": 1}])
    with pytest.raises(ar.ArchiveError) as exc:
        ar.fetch_segment(row, cache_root=str(tmp_path / "c"),
                         drive=FakeDrive({}))
    assert "unreachable" in str(exc.value)


def test_missing_row_is_loud(tmp_path):
    manifest = _write_manifest(tmp_path, [dict(ROW)])
    with pytest.raises(ar.ArchiveError) as exc:
        ar.select(ar.read_manifest(manifest), series="KXETH15M",
                  kind="book", since="2026-12-05")
    assert "no manifest row" in str(exc.value)


def test_retention_prunes_only_cache_files(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    for i in range(4):
        r = dict(row, zst_sha256=("%012d" % i) + "0" * 52)
        (root / ar.cache_name(r)).write_bytes(blob)
        os.utime(str(root / ar.cache_name(r)), (1000 + i, 1000 + i))
    (root / "notes.txt").write_text("not a segment")
    deleted = ar.prune_cache(str(root), max_segments=2)
    assert len(deleted) == 2 and (root / "notes.txt").exists()
    assert len([f for f in os.listdir(root) if f.endswith(".zst")]) == 2
    assert row["remote"] not in deleted, "the drive is never pruned"


def test_latest_keeps_only_the_newest_generation(tmp_path):
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    stale = dict(row, bytes=1, zst_sha256="old", ts=1)
    manifest = _write_manifest(tmp_path, [stale, row])
    rows = ar.select(ar.read_manifest(manifest), series="KXBTC15M",
                     kind="book", since="2026-12-05")
    kept = ar.segments(rows, cache_root=str(tmp_path / "c"),
                       drive=FakeDrive({row["remote"]: blob}),
                       latest_only=True)
    assert len(kept) == 1 and kept[0][0]["zst_sha256"] == row["zst_sha256"]


def test_row_fields_parses_the_real_archive_shape():
    venue, series, date, kind, stem = ar.row_fields(ROW)
    assert (venue, series, date, kind, stem) == (
        "kalshi", "KXBTC15M", "2026-12-05", "book", "book_kxbtc15m")
    with pytest.raises(ar.ArchiveError):
        ar.row_fields({"remote": "not/a/path"})

# ---- cache byte budget (the 35.9 MB row / 91%-full-disk risk) ---------------
def _seed_cache(root, row, blob, n, base=1000):
    """n cache files, oldest at mtime base, newest at base+n-1."""
    for i in range(n):
        r = dict(row, zst_sha256=("%012d" % i) + "0" * 52)
        p = root / ar.cache_name(r)
        p.write_bytes(blob)
        os.utime(str(p), (base + i, base + i))


def test_prune_is_byte_bounded_and_skips_non_cache_files(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    budget = 3 * len(blob)                    # only three segments fit
    _seed_cache(root, row, blob, 6)
    (root / "manifest.jsonl").write_text("{}")
    (root / "notes.txt").write_text("not a segment")
    deleted = ar.prune_cache(str(root), max_bytes=budget)
    kept = [f for f in os.listdir(root) if f.endswith(".zst")]
    assert len(deleted) == 3, "oldest-verified-first until under budget"
    assert sum(os.path.getsize(str(root / f)) for f in kept) <= budget
    # the survivors are the three NEWEST, not an arbitrary three
    assert all(os.path.getmtime(str(root / f)) >= 1000 + 3 for f in kept)
    assert (root / "manifest.jsonl").exists()
    assert (root / "notes.txt").exists()


def test_single_over_budget_segment_is_not_deleted(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    row, blob = _zst_blob(tmp_path, [{"ts": 1}])
    _seed_cache(root, row, blob, 1, base=500)
    (root / "old.zst").write_bytes(blob)
    os.utime(str(root / "old.zst"), (1, 1))
    deleted = ar.prune_cache(str(root), max_bytes=len(blob) // 2)
    assert deleted == ["old.zst"]
    assert len(list(root.glob("*.zst"))) == 1, \
        "the newest segment survives its own budget: no delete/re-fetch loop"


def test_cache_budget_env_falls_back_and_rejects_junk():
    assert ar.max_cache_bytes({}) == ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ar.CACHE_BUDGET_ENV: "1024"}) == 1024
    assert ar.max_cache_bytes({ar.CACHE_BUDGET_ENV: "  "}) == \
        ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ar.CACHE_BUDGET_ENV: "junk"}) == \
        ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ar.CACHE_BUDGET_ENV: "-5"}) == \
        ar.DEFAULT_MAX_CACHE_BYTES


def test_default_budget_covers_the_whole_15m_cohort():
    """512 MiB >= ~93.7 MB: the largest cohort the archive holds (KXBTC15M +
    KXETH15M, book+trade, 2026-12-04+05, latest generation per path) fits with
    ~5.4x headroom, so a normal run never thrashes the cache."""
    rows = ar.read_manifest()
    sel = []
    for r in rows:
        _v, series, date, kind, _stem = ar.row_fields(r)
        if series in ("KXBTC15M", "KXETH15M") and kind in ("book", "trade") \
                and "2026-12-04" <= date <= "2026-12-05":
            sel.append(r)
    newest = {}
    for r in sel:
        newest[r["remote"]] = r                # manifest order: last wins
    total = sum(r["bytes"] for r in newest.values())
    assert ar.DEFAULT_MAX_CACHE_BYTES >= 5 * total
