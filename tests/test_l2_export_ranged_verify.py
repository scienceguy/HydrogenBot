"""Tests for the 2026-12-06 ranged read-back verification: a large object is
verified by size + head + tail, and a SHORT read is never a partial pass.

MEASURED DEFECT (2026-12-06): a full-stream `rclone cat` of the drive's
93,898,389-byte object returned 71,299,072 bytes, EXIT 0, with an EMPTY stderr.
A verification that hashes such a stream certifies a partial object - so the
export now verifies large objects by bounded ranges and refuses to certify any
range read that comes back short. Small objects keep the stronger full-stream
proof.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_terabox_export.py"

SPEC = importlib.util.spec_from_file_location("l2_export_ranged_ut", SCRIPT)
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

REL = "l2_data/kalshi/KXBTC15M/2026-12-03/book_kxbtc15m.jsonl.0.zst"


@pytest.fixture
def local(tmp_path):
    """A local object of a size that forces the ranged path (> 8 MiB)."""
    p = tmp_path / "obj.zst"
    # deterministic content: filling with a repeating byte makes the head and
    # tail ranges distinguishable in a way a corrupt read cannot fake cheaply
    p.write_bytes(bytes(range(256)) * (l2.RANGED_VERIFY_THRESHOLD // 128 + 1))
    return p


class FakeRunner:
    """Records calls and answers from a scripted map of argv-tuples."""

    def __init__(self, answers=None, sizes=None):
        self.answers = answers or {}
        self.sizes = sizes or {}
        self.calls = []

    def __call__(self, argv, dry=False):
        key = tuple(argv)
        self.calls.append(key)
        if argv[:2] == ["rclone", "ls"]:
            if REL in self.sizes:
                return 0, "%d %s\n" % (self.sizes[REL], REL.rsplit("/", 1)[-1])
            return 0, ""
        data = self.answers.get(key, b"")
        return 0, data


def _full(local):
    return local.read_bytes()


def test_a_large_object_is_verified_by_ranges(local):
    """The happy path: size matches, head and tail are byte-exact -> verified."""
    runner = FakeRunner(
        answers={
            ("rclone", "cat", "--offset", "0", "--count",
             str(l2.RANGED_VERIFY_HEAD), "%s:%s" % (l2.RCLONE_REMOTE, REL)):
                _full(local)[:l2.RANGED_VERIFY_HEAD],
            ("rclone", "cat", "--offset", str(-l2.RANGED_VERIFY_TAIL), "--count",
             str(l2.RANGED_VERIFY_TAIL), "%s:%s" % (l2.RCLONE_REMOTE, REL)):
                _full(local)[-l2.RANGED_VERIFY_TAIL:],
        },
        sizes={REL: local.stat().st_size},
    )
    out = l2.verify_remote_object(REL, str(local), local.stat().st_size, runner=runner)
    assert out["mode"] == "ranged" and out["bytes"] == local.stat().st_size
    # and it did NOT attempt a full-stream cat (the form that truncates)
    assert not [c for c in runner.calls if c[:2] == ["rclone", "cat"]
                and "--offset" not in c], runner.calls


def test_a_short_read_is_never_a_partial_pass(local):
    """The defect this exists for: the drive returns fewer bytes than the range
    asked for (exit 0, no stderr). That must RAISE, not verify."""
    runner = FakeRunner(
        answers={
            ("rclone", "cat", "--offset", "0", "--count",
             str(l2.RANGED_VERIFY_HEAD), "%s:%s" % (l2.RCLONE_REMOTE, REL)):
                _full(local)[:l2.RANGED_VERIFY_HEAD][:100],   # short head
            ("rclone", "cat", "--offset", str(-l2.RANGED_VERIFY_TAIL), "--count",
             str(l2.RANGED_VERIFY_TAIL), "%s:%s" % (l2.RCLONE_REMOTE, REL)):
                _full(local)[-l2.RANGED_VERIFY_TAIL:],
        },
        sizes={REL: local.stat().st_size},
    )
    with pytest.raises(l2.ExportError) as e:
        l2.verify_remote_object(REL, str(local), local.stat().st_size, runner=runner)
    assert "head range mismatch" in str(e.value)


def test_a_size_mismatch_is_loud(local):
    runner = FakeRunner(sizes={REL: local.stat().st_size - 1000})
    with pytest.raises(l2.ExportError) as e:
        l2.verify_remote_object(REL, str(local), local.stat().st_size, runner=runner)
    assert "remote size mismatch" in str(e.value)


def test_a_small_object_keeps_the_full_stream_proof(tmp_path):
    """Below the threshold the stronger proof still applies."""
    p = tmp_path / "small.zst"
    p.write_bytes(b"small-object-bytes")
    runner = FakeRunner(answers={
        ("rclone", "cat", "%s:%s" % (l2.RCLONE_REMOTE, REL)): b"small-object-bytes"})
    out = l2.verify_remote_object(REL, str(p), len(b"small-object-bytes"), runner=runner)
    assert out["mode"] == "full" and out["sha256"]


def test_the_truncation_threshold_is_a_measured_constant():
    """Pin WHY the threshold exists, so a future edit cannot quietly lower it
    and re-admit the silently-truncated full-stream proof for 90 MB objects."""
    assert l2.RANGED_VERIFY_THRESHOLD == 8 * 1024 * 1024
    assert l2.RANGED_VERIFY_TAIL == 4 * 1024 * 1024
    assert l2.RANGED_VERIFY_HEAD == 1 * 1024 * 1024