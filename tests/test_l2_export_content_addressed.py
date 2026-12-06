"""Tests for the S-8 content-addressed ship in scripts/l2_terabox_export.py.

THE MEASURED DEFECT: the recorder regenerates some .zst objects in place
(l2_kxbtc15m.jsonl.1.zst changed size across ~50 consecutive scheduled runs in
6.5 hours, and book_deltas.jsonl.1.zst the same), so the (local, snap_bytes)
idempotence key could never be satisfied: the object re-shipped to the SAME
remote name every cycle and the drive could hold bytes no verified row
certified - measured on 2026-12-06, the object under 2026-12-06 being
3,821,947 bytes / 231,468 lines while its certified row said 3,694,046 /
229,941.

THE LANDED FIX is the accepted design (restic's blobs: "a number of data bytes
with identifying information like the SHA-256 hash of the data and its length";
Cloudstic: content-addressable bodies plus a mutable index/latest pointer - the
manifest here is that index): a MUTATING object ships under a name carrying its
content hash prefix, so each distinct snapshot is its own immutable object and a
verified row can never certify bytes that are no longer there. An IMMUTABLE roll
generation keeps its own name, so the existing archive layout is untouched.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_terabox_export.py"

SPEC = importlib.util.spec_from_file_location("l2_export_ca_ut", SCRIPT)
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

FIXED_TS = 1764883200
LOCAL = "kalshi_depth/l2_kxbtc15m.jsonl.1.zst"


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "collected"
    (root / "kalshi_depth").mkdir(parents=True)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(l2, "LOCAL_ROOT", str(root))
    monkey.setattr(l2, "MOUNT", str(tmp_path / "mnt"))
    monkey.setattr(l2, "STAGE_ROOT", str(root / "terabox_stage"))
    monkey.setattr(l2, "MANIFEST", str(root / "terabox_stage" / "manifest.jsonl"))
    monkey.setattr(l2, "RCLONE_REMOTE", "fakeremote")
    (tmp_path / "mnt").mkdir()
    yield root
    monkey.undo()


def _roll(path, rows=25):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.parent / (path.name[:-len(".zst")] + ".raw")
    with open(raw, "w") as f:
        for i in range(rows):
            f.write(json.dumps({"ts": 1000 + i, "ticker": "KXBTC15M-T",
                                "type": "l2", "yes": [[60, 300]]}) + "\n")
    os.utime(raw, (FIXED_TS, FIXED_TS))
    zst = str(path)
    rc = subprocess.run(["zstd", "-q", "-f", "-o", zst, str(raw)], capture_output=True)
    assert rc.returncode == 0, rc.stderr
    os.utime(zst, (FIXED_TS, FIXED_TS))
    os.remove(raw)
    return Path(zst)


def _verified_row(local, size, zst_sha):
    return {"local": local, "snap_bytes": size, "status": "verified",
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-06/x.zst",
            "zst_sha256": zst_sha, "sha256": "0" * 64, "ts": FIXED_TS}


def test_a_mutating_object_ships_content_addressed(tree):
    """A path verified at one size that now has a different size gets a name
    carrying its content hash - never the plain name it outgrew."""
    seg = _roll(tree / LOCAL)
    size_now = seg.stat().st_size
    (tree / "terabox_stage").mkdir(parents=True, exist_ok=True)
    with open(tree / "terabox_stage" / "manifest.jsonl", "w") as f:
        f.write(json.dumps(_verified_row(str(seg), size_now + 999, "0" * 64)) + "\n")
    plain = l2.remote_path_for(str(seg))
    ca = l2.content_addressed_path(str(seg), plain, "abc123")
    assert ca != plain, "a mutating object kept the name it outgrew"
    assert ca.endswith(".abc123.zst"), ca
    assert plain.rsplit("/", 1)[0] == ca.rsplit("/", 1)[0], "the date dir changed"


def test_an_immutable_generation_keeps_its_name(tree):
    """The fix must not rename the normal case: no mutating history -> plain name."""
    seg = _roll(tree / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    plain = l2.remote_path_for(str(seg))
    assert l2.content_addressed_path(str(seg), plain, "abc123") == plain


def test_only_a_verified_row_counts_as_mutating_history(tree):
    """An 'uploading' lock never proves a past ship, so it must not make the
    object look mutating."""
    seg = _roll(tree / LOCAL)
    (tree / "terabox_stage").mkdir(parents=True, exist_ok=True)
    with open(tree / "terabox_stage" / "manifest.jsonl", "w") as f:
        f.write(json.dumps({"local": str(seg), "snap_bytes": 1,
                            "status": "uploading", "ts": FIXED_TS}) + "\n")
    assert l2.is_mutating(str(seg)) is False


def test_a_dry_run_reports_the_content_addressed_name(tree):
    """The pre-flight must name the object that WOULD ship - measured defect:
    the dry path used to return before the hash and report the plain name."""
    seg = _roll(tree / LOCAL)
    (tree / "terabox_stage").mkdir(parents=True, exist_ok=True)
    with open(tree / "terabox_stage" / "manifest.jsonl", "w") as f:
        f.write(json.dumps(_verified_row(str(seg), seg.stat().st_size + 5,
                                         "0" * 64)) + "\n")
    rel = l2.ship(str(seg), dry=True)
    assert rel != l2.remote_path_for(str(seg))
    assert rel.rsplit(".", 1)[-1] == "zst" and len(rel.rsplit(".", 2)[-2]) == 16, rel


def test_discover_reports_the_mutating_census(tree, capsys):
    """The growth census is the policy input (never an assumption): each
    mutating object becomes a NEW object per distinct content."""
    seg = _roll(tree / LOCAL)
    (tree / "terabox_stage").mkdir(parents=True, exist_ok=True)
    with open(tree / "terabox_stage" / "manifest.jsonl", "w") as f:
        f.write(json.dumps(_verified_row(str(seg), seg.stat().st_size + 7,
                                         "0" * 64)) + "\n")
    found = l2.discover()
    assert str(seg) in found, "a mutating object is skipped instead of shipped"
    err = capsys.readouterr().err
    assert "MUTATING_OBJECT" in err and "content-addressed" in err, err
    assert l2.LAST_MUTATING == [str(seg)]