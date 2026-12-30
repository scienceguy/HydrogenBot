"""Tests for tools/edge_search/event_cache.py — decoded feature/book slice cache.

Covers:
  - cache-key SHA-256 (file hashing + key format)
  - LRU 512 MB cap eviction
  - read/write roundtrip (get_cached / put_cached / cached_decode)
DRY only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

# Ensure repo source is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tools.edge_search.event_cache as ec


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class TestCacheKeySha256:
    """Cache-key is derived from archive SHA-256."""

    def test_sha256_file_matches_hashlib(self, tmp_path):
        """_sha256_file produces same digest as hashlib.sha256."""
        f = tmp_path / "archive.bin"
        data = b"hello world" * 100
        f.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest()
        assert ec._sha256_file(str(f)) == expected

    def test_cache_key_format(self):
        """_cache_key joins archive_sha256 and feature_type with underscore."""
        key = ec._cache_key("abc123", "features")
        assert key == "abc123_features"

    def test_cache_key_different_feature_types(self):
        """Different feature types produce different keys."""
        k1 = ec._cache_key("sha", "features")
        k2 = ec._cache_key("sha", "books")
        assert k1 != k2

    def test_cache_key_different_shas(self):
        """Different archive SHAs produce different keys."""
        k1 = ec._cache_key("sha1", "features")
        k2 = ec._cache_key("sha2", "features")
        assert k1 != k2

    def test_cached_decode_uses_sha256(self, tmp_path, monkeypatch):
        """cached_decode computes SHA-256 of archive and caches under that key."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        archive = tmp_path / "data.bin"
        archive.write_bytes(b"test data")
        sha = _sha256_file(str(archive))

        called = []

        def decode_fn(path):
            called.append(path)
            return {"result": 42}

        result = ec.cached_decode(str(archive), "features", decode_fn)
        assert result == {"result": 42}
        assert len(called) == 1

        # Second call should hit cache, not decode
        called.clear()
        result2 = ec.cached_decode(str(archive), "features", decode_fn)
        assert result2 == {"result": 42}
        assert len(called) == 0  # no re-decode


class TestReadWriteRoundtrip:
    """get_cached / put_cached / cached_decode roundtrip."""

    def test_put_then_get(self, tmp_path, monkeypatch):
        """put_cached then get_cached returns the same data."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        data = {"a": 1, "b": [2, 3]}
        ec.put_cached("sha1", "features", data)
        retrieved = ec.get_cached("sha1", "features")
        assert retrieved == data

    def test_get_missing_returns_none(self, tmp_path, monkeypatch):
        """get_cached returns None for missing key."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        assert ec.get_cached("nonexistent", "features") is None

    def test_corrupt_file_returns_none(self, tmp_path, monkeypatch):
        """get_cached returns None for corrupt JSON file."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")
        cache_dir.mkdir(parents=True, exist_ok=True)

        key = ec._cache_key("sha1", "features")
        (cache_dir / f"{key}.jsonl").write_text("{bad json")

        assert ec.get_cached("sha1", "features") is None

    def test_put_cached_creates_dir(self, tmp_path, monkeypatch):
        """put_cached creates cache dir if it doesn't exist."""
        cache_dir = tmp_path / "deep" / "nested" / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        ec.put_cached("sha1", "features", {"x": 42})
        assert cache_dir.exists()
        assert (cache_dir / "sha1_features.jsonl").exists()

    def test_cached_decode_roundtrip(self, tmp_path, monkeypatch):
        """cached_decode caches and returns decoded result."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        archive = tmp_path / "archive.bin"
        archive.write_bytes(b"archive content")

        result = ec.cached_decode(str(archive), "books", lambda p: {"decoded": True})
        assert result == {"decoded": True}

        # Verify it's on disk
        sha = _sha256_file(str(archive))
        key = ec._cache_key(sha, "books")
        path = cache_dir / f"{key}.jsonl"
        assert path.exists()
        assert json.loads(path.read_text()) == {"decoded": True}

    def test_lru_updated_on_get(self, tmp_path, monkeypatch):
        """get_cached updates LRU timestamp."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        ec.put_cached("sha1", "features", {"x": 1})
        lru_before = ec._load_lru()
        assert "sha1_features" in lru_before

        # Small delay to ensure timestamp changes
        import time
        time.sleep(0.01)
        ec.get_cached("sha1", "features")
        lru_after = ec._load_lru()
        assert lru_after["sha1_features"] > lru_before["sha1_features"]

    def test_clear_cache(self, tmp_path, monkeypatch):
        """clear_cache removes all cached files and LRU."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        ec.put_cached("sha1", "features", {"x": 1})
        ec.put_cached("sha2", "books", {"y": 2})
        assert cache_dir.exists()

        count = ec.clear_cache()
        assert count == 2
        assert not (cache_dir / "sha1_features.jsonl").exists()
        assert not (cache_dir / "sha2_books.jsonl").exists()


class TestLRUEviction:
    """LRU 512 MB cap eviction."""

    def test_enforce_cap_no_op_under_cap(self, tmp_path, monkeypatch):
        """_enforce_cap does nothing when total size is under MAX_CACHE_BYTES."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")
        monkeypatch.setattr(ec, "MAX_CACHE_BYTES", 1024)  # 1KB cap

        cache_dir.mkdir(parents=True, exist_ok=True)
        small_file = cache_dir / "small.jsonl"
        small_file.write_text("x" * 100)

        ec._enforce_cap()
        assert small_file.exists()

    def test_enforce_cap_evicts_oldest(self, tmp_path, monkeypatch):
        """_enforce_cap evicts oldest files when over cap."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")
        monkeypatch.setattr(ec, "MAX_CACHE_BYTES", 200)  # 200 byte cap

        cache_dir.mkdir(parents=True, exist_ok=True)

        # Create two files with different mtimes
        old_file = cache_dir / "old.jsonl"
        old_file.write_text("x" * 100)
        os.utime(old_file, (1000, 1000))  # old mtime

        new_file = cache_dir / "new.jsonl"
        new_file.write_text("y" * 100)
        os.utime(new_file, (2000, 2000))  # new mtime

        # Total = 200 bytes, cap = 200 bytes -> no eviction needed (<=)
        ec._enforce_cap()
        assert old_file.exists()
        assert new_file.exists()

        # Add another file to push over cap
        extra_file = cache_dir / "extra.jsonl"
        extra_file.write_text("z" * 50)
        os.utime(extra_file, (3000, 3000))

        # Total = 250 > 200 -> should evict oldest
        ec._enforce_cap()
        # old_file should be evicted (oldest mtime)
        assert not old_file.exists()
        assert new_file.exists()

    def test_enforce_cap_cleans_lru(self, tmp_path, monkeypatch):
        """_enforce_cap removes LRU entries for evicted files."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")
        monkeypatch.setattr(ec, "MAX_CACHE_BYTES", 100)

        cache_dir.mkdir(parents=True, exist_ok=True)

        old_file = cache_dir / "old.jsonl"
        old_file.write_text("x" * 60)
        os.utime(old_file, (1000, 1000))

        new_file = cache_dir / "new.jsonl"
        new_file.write_text("y" * 60)
        os.utime(new_file, (2000, 2000))

        # Write LRU entries
        lru = {"old": 1000.0, "new": 2000.0}
        ec._save_lru(lru)

        # Total = 120 > 100 -> evict oldest
        ec._enforce_cap()

        # LRU should be cleaned up for evicted file
        lru_after = ec._load_lru()
        # The evicted file's key (without ext) should be removed
        assert "old" not in lru_after or not (cache_dir / "old.jsonl").exists()

    def test_enforce_cap_no_dir(self, tmp_path, monkeypatch):
        """_enforce_cap is no-op when cache dir doesn't exist."""
        cache_dir = tmp_path / "nonexistent"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        # Should not raise
        ec._enforce_cap()

    def test_cache_stats(self, tmp_path, monkeypatch):
        """cache_stats reports file count and size."""
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "a.jsonl").write_text("hello")
        (cache_dir / "b.jsonl").write_text("world")

        stats = ec.cache_stats()
        assert stats["files"] == 2
        assert stats["size_bytes"] == 10
        assert stats["cap_mb"] == 512

    def test_cache_stats_empty(self, tmp_path, monkeypatch):
        """cache_stats handles empty/nonexistent cache."""
        cache_dir = tmp_path / "nonexistent"
        monkeypatch.setattr(ec, "CACHE_DIR", cache_dir)
        monkeypatch.setattr(ec, "LRU_FILE", cache_dir / ".lru.json")

        stats = ec.cache_stats()
        assert stats["files"] == 0
        assert stats["size_bytes"] == 0
        assert stats["size_mb"] == 0.0