"""Tests for the S-8 guard in scripts/l2_terabox_export.py: a *.zst whose size
changes since its last VERIFIED ship is not an immutable roll generation.

MEASURED DEFECT (2026-12-06): the recorder re-generates
l2_kxbtc15m.jsonl.1.zst every cycle, so the (local, snap_bytes) idempotence key
re-shipped ~3.8 MB every 5 minutes and the manifest accumulated ~50 'uploading'
rows for ONE path in 6.5 hours - and the drive could hold bytes no verified row
certifies. A roll generation is written once at roll time and never touched
again; a mutating object is neither a roll generation nor a live partial (.jsonl),
so the export now REFUSES to archive it under a stable name and says so loudly.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_terabox_export.py"

SPEC = importlib.util.spec_from_file_location("l2_export_mutating_ut", SCRIPT)
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

FIXED_TS = 1764883200


def make_roll(path, rows=25):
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
    return path


@pytest.fixture
def wired(tmp_path, monkeypatch):
    root = tmp_path / "collected"
    (root / "kalshi_depth").mkdir(parents=True)
    monkeypatch.setattr(l2, "LOCAL_ROOT", str(root))
    monkeypatch.setattr(l2, "MOUNT", str(tmp_path / "mnt"))
    monkeypatch.setattr(l2, "STAGE_ROOT", str(root / "terabox_stage"))
    monkeypatch.setattr(l2, "MANIFEST", str(root / "terabox_stage" / "manifest.jsonl"))
    monkeypatch.setattr(l2, "RCLONE_REMOTE", "fakeremote")
    (tmp_path / "mnt").mkdir()

    calls = []

    def fake_run(argv, dry=False):
        calls.append(list(argv))
        return 0, ""

    monkeypatch.setattr(l2, "_run", fake_run)
    monkeypatch.setattr(l2, "remote_sha256", lambda *a, **k: (0, "0" * 64))
    return type("W", (), {"root": root, "mount": tmp_path / "mnt",
                          "stage": root / "terabox_stage",
                          "manifest": root / "terabox_stage" / "manifest.jsonl",
                          "calls": calls})()


def _verified_row(local, size):
    return json.dumps({"local": local, "snap_bytes": size, "status": "verified",
                       "remote": "l2_data/kalshi/KXBTC15M/2026-12-06/x.zst",
                       "sha256": "0" * 64, "zst_sha256": "0" * 64, "ts": FIXED_TS})


def _out(capsys):
    return [json.loads(l) for l in capsys.readouterr().out.splitlines()
            if l.startswith("{")]


def test_a_zst_whose_size_changed_is_classified_and_counted(wired, capsys):
    """The defect's exact shape: a path verified at one size that now has a
    different size is NOT an immutable roll generation.

    SUPERSEDED 2026-12-06 by the S-8 fix: it used to be SKIPPED; it now ships
    under a CONTENT-ADDRESSED name (tests/test_l2_export_content_addressed.py),
    so this test pins the classification and the census, and that a run still
    reports ok.
    """
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    size_now = seg.stat().st_size
    # the manifest says this path was previously verified at a DIFFERENT size
    wired.stage.mkdir(parents=True, exist_ok=True)
    with open(wired.manifest, "w") as f:
        f.write(_verified_row(str(seg), size_now + 12345) + "\n")
    found = l2.discover()
    assert str(seg) in found, "a mutating object is skipped instead of shipped"
    err = capsys.readouterr().err
    assert "MUTATING_OBJECT" in err and "content-addressed" in err, err
    # and a run reports ok (the classification is loud, not fatal)
    assert l2.main(["--dry-run"]) == 0
    objs = _out(capsys)
    assert objs and objs[-1]["ok"] is True, objs


def test_an_unchanged_roll_generation_still_ships(wired, capsys):
    """The guard must not swallow the normal case: a stable .zst with a
    matching verified size is skipped as already-archived, and one with no
    history is discovered."""
    seg = make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    wired.stage.mkdir(parents=True, exist_ok=True)
    with open(wired.manifest, "w") as f:
        f.write(_verified_row(str(seg), seg.stat().st_size) + "\n")
    found = l2.discover()
    assert "MUTATING_OBJECT" not in capsys.readouterr().err
    # discovered (main() then skips it via is_archived, which is the idempotence
    # path the guard does not change)
    assert str(seg) in found


def test_only_a_verified_row_counts_as_history(wired):
    """An 'uploading' lock row must NOT make a later, differently-sized
    generation look mutating - it never proved a ship."""
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    wired.stage.mkdir(parents=True, exist_ok=True)
    with open(wired.manifest, "w") as f:
        f.write(json.dumps({"local": str(seg), "snap_bytes": 1,
                            "status": "uploading", "ts": FIXED_TS}) + "\n")
    found = l2.discover()
    assert str(seg) in found, "an 'uploading' lock suppressed a real ship"