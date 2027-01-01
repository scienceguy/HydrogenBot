#!/usr/bin/env python3
"""Tests for tools/tape_manifest.py — SHA-256 tape manifest emitter/verifier.

Covers: emit manifest (path/size/mtime/sha256), verify round-trip,
mismatch refusal (hash/size/mtime), missing file, unmanifested file.
DRY only. Read-only on tape files.
"""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from tools.tape_manifest import emit_manifest, verify_manifest


# ---------- 1. emit_manifest ----------
def test_emit_manifest_basic():
    """Emit a manifest with one tape file."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        f = d / "sample.jsonl"
        f.write_bytes(b"line1\nline2\n")
        entries = emit_manifest(str(d))
        assert len(entries) == 1
        e = entries[0]
        assert e["path"] == "sample.jsonl"
        assert e["size"] == len(b"line1\nline2\n")
        assert e["sha256"] == hashlib.sha256(b"line1\nline2\n").hexdigest()
        assert "mtime" in e


def test_emit_manifest_multiple_files():
    """Emit a manifest with multiple tape files."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        (d / "b.csv").write_bytes(b"bbb")
        (d / "c.txt").write_bytes(b"ccc")
        entries = emit_manifest(str(d))
        assert len(entries) == 3
        paths = {e["path"] for e in entries}
        assert paths == {"a.jsonl", "b.csv", "c.txt"}


def test_emit_manifest_excludes_non_tape_files():
    """Non-tape extensions (e.g. .py, .json manifest) are excluded."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "tape.jsonl").write_bytes(b"data")
        (d / "script.py").write_bytes(b"code")
        (d / "manifest.json").write_bytes(b"{}")
        entries = emit_manifest(str(d))
        assert len(entries) == 1
        assert entries[0]["path"] == "tape.jsonl"


def test_emit_manifest_empty_dir():
    """Empty directory yields empty manifest."""
    with tempfile.TemporaryDirectory() as tmp:
        entries = emit_manifest(tmp)
        assert entries == []


def test_emit_manifest_nested():
    """Nested directories are walked."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        sub = d / "sub"
        sub.mkdir()
        (sub / "nested.jsonl").write_bytes(b"nested")
        (d / "top.jsonl").write_bytes(b"top")
        entries = emit_manifest(str(d))
        assert len(entries) == 2
        paths = {e["path"] for e in entries}
        assert paths == {"sub/nested.jsonl", "top.jsonl"}


# ---------- 2. verify_manifest (round-trip) ----------
def test_verify_round_trip():
    """Emit then verify: all entries match."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        (d / "b.jsonl").write_bytes(b"bbb")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert ok, f"Expected OK, got errors: {errors}"
        assert errors == []


def test_verify_empty_manifest():
    """Empty manifest verifies OK."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        manifest_path = d / "manifest.json"
        manifest_path.write_text("[]", encoding="utf-8")
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert ok
        assert errors == []


# ---------- 3. mismatch refusal ----------
def test_verify_hash_mismatch():
    """Hash mismatch → refusal."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        # Modify file content
        (d / "a.jsonl").write_bytes(b"aaa MODIFIED")
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert not ok
        assert any("HASH_MISMATCH" in e for e in errors)


def test_verify_size_mismatch():
    """Size mismatch → refusal."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        # Append to file (changes size)
        with open(d / "a.jsonl", "a") as f:
            f.write("X")
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert not ok
        assert any("SIZE_MISMATCH" in e for e in errors)


def test_verify_mtime_mismatch():
    """Mtime mismatch → refusal."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        # Touch file to change mtime
        os.utime(d / "a.jsonl", (os.path.getmtime(d / "a.jsonl") + 100, os.path.getmtime(d / "a.jsonl") + 100))
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert not ok
        assert any("MTIME_MISMATCH" in e for e in errors)


def test_verify_missing_file():
    """Missing file → refusal."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        # Delete the file
        (d / "a.jsonl").unlink()
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert not ok
        assert any("MISSING" in e for e in errors)


def test_verify_unmanifested_file():
    """Unmanifested file → refusal."""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "a.jsonl").write_bytes(b"aaa")
        entries = emit_manifest(str(d))
        import json
        manifest_path = d / "manifest.json"
        manifest_path.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
        # Add new file not in manifest
        (d / "b.jsonl").write_bytes(b"bbb")
        ok, errors = verify_manifest(str(manifest_path), str(d))
        assert not ok
        assert any("UNMANIFESTED" in e for e in errors)


# ---------- 4. CLI integration ----------
def test_cli_emit_verify_round_trip():
    """CLI emit + verify round-trip."""
    import subprocess
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "tape.jsonl").write_bytes(b"tape data")
        manifest_path = d / "manifest.json"
        # Emit
        result = subprocess.run(
            [sys.executable, "tools/tape_manifest.py", "emit", "--dir", str(d), "--output", str(manifest_path)],
            capture_output=True, text=True, cwd="/opt/HydrogenBot"
        )
        assert result.returncode == 0
        # Verify
        result = subprocess.run(
            [sys.executable, "tools/tape_manifest.py", "verify", "--manifest", str(manifest_path), "--dir", str(d)],
            capture_output=True, text=True, cwd="/opt/HydrogenBot"
        )
        assert result.returncode == 0
        assert "VERIFY OK" in result.stdout


def test_cli_verify_mismatch_exit_code():
    """CLI verify refuses on mismatch with exit code 1."""
    import subprocess
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "tape.jsonl").write_bytes(b"tape data")
        manifest_path = d / "manifest.json"
        # Emit
        subprocess.run(
            [sys.executable, "tools/tape_manifest.py", "emit", "--dir", str(d), "--output", str(manifest_path)],
            capture_output=True, text=True, cwd="/opt/HydrogenBot"
        )
        # Modify file
        (d / "tape.jsonl").write_bytes(b"modified")
        # Verify should fail
        result = subprocess.run(
            [sys.executable, "tools/tape_manifest.py", "verify", "--manifest", str(manifest_path), "--dir", str(d)],
            capture_output=True, text=True, cwd="/opt/HydrogenBot"
        )
        assert result.returncode == 1
        assert "VERIFY FAIL" in result.stderr

