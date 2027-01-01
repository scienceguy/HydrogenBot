#!/usr/bin/env python3
"""GAP103-08: Unit tests for scripts/archive_research_to_terabox.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover load_done, record, walk, group_of,
shards, verify_gate, ship_large, ship_shard, self_check, main, and module
constants (SRC, REMOTE, MANIFEST, LARGE_BYTES, SHARD_BYTES).
"""

import json
import os
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import archive_research_to_terabox as a  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_src(self):
        assert a.SRC == "/opt/superbot/local_data/research"

    def test_remote(self):
        assert a.REMOTE == "/research_archive"

    def test_manifest(self):
        assert a.MANIFEST == "/tmp/opencode/research_archive_manifest.jsonl"

    def test_large_bytes(self):
        assert a.LARGE_BYTES == 50 * 1024 * 1024

    def test_shard_bytes(self):
        assert a.SHARD_BYTES == 1200 * 1024 * 1024


# =====================================================================
# load_done
# =====================================================================

class TestLoadDone:
    def test_missing_manifest(self, tmp_path, monkeypatch):
        monkeypatch.setattr(a, "MANIFEST", str(tmp_path / "nonexistent.jsonl"))
        assert a.load_done() == set()

    def test_verified_entries(self, tmp_path, monkeypatch):
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(
            json.dumps({"status": "verified", "local": "/a/file1", "members": []}) + "\n"
            + json.dumps({"status": "verified", "local": "/a/file2",
                          "members": ["/a/m1", "/a/m2"]}) + "\n"
            + json.dumps({"status": "failed", "local": "/a/file3"}) + "\n"
            + "not json at all\n"
        )
        monkeypatch.setattr(a, "MANIFEST", str(manifest))
        done = a.load_done()
        assert done == {"/a/file1", "/a/file2", "/a/m1", "/a/m2"}
        assert "/a/file3" not in done

    def test_malformed_json_skipped(self, tmp_path, monkeypatch):
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text("{broken json\n")
        monkeypatch.setattr(a, "MANIFEST", str(manifest))
        assert a.load_done() == set()


# =====================================================================
# record
# =====================================================================

class TestRecord:
    def test_append_row(self, tmp_path, monkeypatch):
        manifest = tmp_path / "manifest.jsonl"
        monkeypatch.setattr(a, "MANIFEST", str(manifest))
        a.record({"kind": "file", "local": "/x", "status": "verified"})
        lines = manifest.read_text().strip().split("\n")
        assert len(lines) == 1
        row = json.loads(lines[0])
        assert row["kind"] == "file"
        assert row["local"] == "/x"
        assert row["status"] == "verified"
        # Keys should be sorted
        assert list(row.keys()) == sorted(row.keys())


# =====================================================================
# walk
# =====================================================================

class TestWalk:
    def test_empty_dir(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        monkeypatch.setattr(a, "SRC", str(src))
        large, small = a.walk()
        assert large == []
        assert small == []

    def test_large_and_small(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "big.txt").write_bytes(b"x" * (a.LARGE_BYTES + 1))
        (src / "tiny.txt").write_bytes(b"hello")
        monkeypatch.setattr(a, "SRC", str(src))
        large, small = a.walk()
        assert len(large) == 1
        assert large[0][1] == a.LARGE_BYTES + 1
        assert len(small) == 1
        assert small[0][1] == 5

    def test_skips_symlinks_and_dirs(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "real.txt").write_bytes(b"data")
        (src / "link.txt").symlink_to("real.txt")
        monkeypatch.setattr(a, "SRC", str(src))
        large, small = a.walk()
        assert len(small) == 1
        assert small[0][0].endswith("real.txt")

    def test_sorted_output(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "b.txt").write_bytes(b"b")
        (src / "a.txt").write_bytes(b"a")
        monkeypatch.setattr(a, "SRC", str(src))
        large, small = a.walk()
        assert small[0][0].endswith("a.txt")
        assert small[1][0].endswith("b.txt")


# =====================================================================
# group_of
# =====================================================================

class TestGroupOf:
    def test_us_datasets(self):
        assert a.group_of("us-datasets/kalshi/file.jsonl") == "us-datasets/kalshi"
        assert a.group_of("us-datasets/polymarket/data.parquet") == "us-datasets/polymarket"

    def test_top_level(self):
        assert a.group_of("crypto/btc.jsonl") == "crypto"
        assert a.group_of("eth/data.jsonl") == "eth"

    def test_single_part(self):
        assert a.group_of("rootfile.jsonl") == "_root"

    def test_multi_level_us_datasets(self):
        assert a.group_of("us-datasets/kalshi/sub/file.jsonl") == "us-datasets/kalshi"


# =====================================================================
# shards
# =====================================================================

class TestShards:
    def test_empty(self):
        assert a.shards([]) == []

    def test_single_group(self, tmp_path, monkeypatch):
        monkeypatch.setattr(a, "SRC", str(tmp_path))
        small = [(str(tmp_path / "a.txt"), 100), (str(tmp_path / "b.txt"), 200)]
        result = a.shards(small)
        assert len(result) == 1
        assert result[0][0] == "_root"
        assert len(result[0][1]) == 2

    def test_split_by_size(self, tmp_path, monkeypatch):
        monkeypatch.setattr(a, "SRC", str(tmp_path))
        small = [(str(tmp_path / "big.txt"), a.SHARD_BYTES + 1)]
        result = a.shards(small)
        assert len(result) == 1

    def test_groups_sorted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(a, "SRC", str(tmp_path))
        small = [
            (str(tmp_path / "z" / "f.txt"), 10),
            (str(tmp_path / "a" / "f.txt"), 10),
        ]
        result = a.shards(small)
        groups = [g for g, _ in result]
        assert groups == sorted(groups)


# =====================================================================
# verify_gate
# =====================================================================

class TestVerifyGate:
    def test_success(self, tmp_path):
        local = tmp_path / "file.bin"
        local.write_bytes(b"hello world")
        remote = "/remote/file.bin"
        v = {"ok": True, "bytes": len(b"hello world"),
             "local_sha256": "abc123"}
        with patch.object(a, "upload_file"), \
             patch.object(a, "verify_remote", return_value=v), \
             patch.object(os.path, "getsize", return_value=len(b"hello world")):
            result = a.verify_gate(str(local), remote)
            assert result == v

    def test_readback_mismatch(self, tmp_path):
        local = tmp_path / "file.bin"
        local.write_bytes(b"hello world")
        remote = "/remote/file.bin"
        v = {"ok": True, "bytes": 0, "local_sha256": "abc123"}
        with patch.object(a, "upload_file"), \
             patch.object(a, "verify_remote", return_value=v), \
             patch.object(os.path, "getsize", return_value=len(b"hello world")):
            with pytest.raises(a.UploadError, match="read-back mismatch"):
                a.verify_gate(str(local), remote)

    def test_verify_not_ok(self, tmp_path):
        local = tmp_path / "file.bin"
        local.write_bytes(b"x")
        remote = "/remote/file.bin"
        v = {"ok": False, "bytes": 1, "local_sha256": "abc"}
        with patch.object(a, "upload_file"), \
             patch.object(a, "verify_remote", return_value=v), \
             patch.object(os.path, "getsize", return_value=1):
            with pytest.raises(a.UploadError):
                a.verify_gate(str(local), remote)


# =====================================================================
# ship_large
# =====================================================================

class TestShipLarge:
    def test_success(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        local = src / "big.bin"
        local.write_bytes(b"x" * 1000)
        monkeypatch.setattr(a, "SRC", str(src))
        monkeypatch.setattr(a, "REMOTE", "/remote")
        v = {"ok": True, "bytes": 1000, "local_sha256": "deadbeef"}
        with patch.object(a, "verify_gate", return_value=v), \
             patch.object(a, "record"), \
             patch.object(os, "remove") as mock_remove:
            a.ship_large(str(local), 1000)
            mock_remove.assert_called_once_with(str(local))

    def test_upload_failure(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        local = src / "big.bin"
        local.write_bytes(b"x")
        monkeypatch.setattr(a, "SRC", str(src))
        monkeypatch.setattr(a, "REMOTE", "/remote")
        with patch.object(a, "verify_gate", side_effect=a.UploadError("boom")):
            with pytest.raises(a.UploadError, match="boom"):
                a.ship_large(str(local), 100)


# =====================================================================
# ship_shard
# =====================================================================

class TestShipShard:
    def test_success(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        f1 = src / "a.txt"
        f2 = src / "b.txt"
        f1.write_bytes(b"aaa")
        f2.write_bytes(b"bbb")
        monkeypatch.setattr(a, "SRC", str(src))
        monkeypatch.setattr(a, "REMOTE", "/remote")
        v = {"ok": True, "bytes": 500, "local_sha256": "shardhash"}
        members = [(str(f1), 3), (str(f2), 3)]
        with patch.object(a, "verify_gate", return_value=v), \
             patch.object(a, "record"), \
             patch.object(os, "remove") as mock_remove:
            a.ship_shard("us-datasets/kalshi", members, 0)
            # f1, f2, and tmp tar removed
            assert mock_remove.call_count == 3

    def test_upload_failure(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        f1 = src / "a.txt"
        f1.write_bytes(b"aaa")
        monkeypatch.setattr(a, "SRC", str(src))
        monkeypatch.setattr(a, "REMOTE", "/remote")
        members = [(str(f1), 3)]
        with patch.object(a, "verify_gate", side_effect=a.UploadError("shard boom")):
            with pytest.raises(a.UploadError, match="shard boom"):
                a.ship_shard("g", members, 0)


# =====================================================================
# self_check
# =====================================================================

class TestSelfCheck:
    def test_passes(self, tmp_path, monkeypatch):
        import hashlib
        monkeypatch.setattr(a, "hashlib", hashlib)
        # Uses /tmp/opencode paths; just ensure it doesn't raise
        a.self_check()


# =====================================================================
# main
# =====================================================================

class TestMain:
    def test_self_check_flag(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["archive_research_to_terabox.py", "--self-check"])
        rc = a.main(["--self-check"])
        assert rc == 0

    def test_dry_run(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(a, "SRC", str(tmp_path / "empty_src"))
        (tmp_path / "empty_src").mkdir()
        monkeypatch.setattr(a, "MANIFEST", str(tmp_path / "manifest.jsonl"))
        rc = a.main(["--dry-run"])
        assert rc == 0

    def test_probe(self, tmp_path, monkeypatch, capsys):
        probe_file = tmp_path / "probe.bin"
        probe_file.write_bytes(b"probe data")
        v = {"ok": True, "bytes": 10}
        with patch.object(a, "verify_gate", return_value=v):
            rc = a.main(["--probe", str(probe_file)])
            assert rc == 0
            out = capsys.readouterr().out
            assert "probe" in out

    def test_no_args_no_files(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(a, "SRC", str(tmp_path / "empty_src"))
        (tmp_path / "empty_src").mkdir()
        monkeypatch.setattr(a, "MANIFEST", str(tmp_path / "manifest.jsonl"))
        rc = a.main([])
        assert rc == 0
        out = capsys.readouterr().out
        assert "pending: 0 large files" in out

