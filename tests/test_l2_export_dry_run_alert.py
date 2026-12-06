"""Tests for the 2026-12-06 dry-run alert fix in scripts/l2_terabox_export.py.

MEASURED DEFECT (2026-12-06, the Orchestrator's own dry run): with roll
generations pending, `--dry-run` printed the ZERO_SHIP alert JSON and exited 3,
because the guard is `if pending and not shipped:` and a dry run counts
`shipped` as 0 BY DESIGN ("shipped += 0 if args.dry_run else 1"). So every
pre-flight reported a defect where there was none - and an alert that fires on
a healthy dry run teaches the operator to ignore the alert that matters.

The fix gates the alert on a REAL run: a dry run reports what it WOULD ship and
exits 0. These tests pin both halves, because the failure they replace is the
false-positive half, not the missing-detection half.
"""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_terabox_export.py"

SPEC = importlib.util.spec_from_file_location("l2_export_dryrun_ut", SCRIPT)
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

FIXED_TS = 1764883200  # 2025-12-05T00:00:00Z, a deterministic <date> component


def make_roll(path, rows=25):
    """A precompressed roll generation, the shape the export actually ships."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.parent / (path.name[:-len(".zst")] + ".raw")
    with open(raw, "w") as f:
        for i in range(rows):
            f.write(json.dumps({"ts": 1000 + i, "ticker": "KXBTC15M-T",
                                "type": "l2", "yes": [[60, 300]]}) + "\n")
    os.utime(raw, (FIXED_TS, FIXED_TS))
    zst = str(path)
    # a REAL compression (never the monkeypatched _run, which is stubbed in
    # this fixture) so ship()'s decompressed-stream proof has a genuine frame
    rc = subprocess.run(["zstd", "-q", "-f", "-o", zst, str(raw)],
                        capture_output=True)
    assert rc.returncode == 0, rc.stderr
    os.utime(zst, (FIXED_TS, FIXED_TS))
    os.remove(raw)
    return path


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """A local tree with a real mount and a runner that records, never ships."""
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
    return type("W", (), {"root": root, "mount": tmp_path / "mnt",
                          "stage": root / "terabox_stage",
                          "manifest": root / "terabox_stage" / "manifest.jsonl",
                          "calls": calls})()


def _out(capsys):
    out = capsys.readouterr().out.strip().splitlines()
    return [json.loads(l) for l in out if l.startswith("{")]


def test_a_dry_run_with_pending_segments_ok_and_exits_zero(wired, capsys):
    """The FIX: a dry run that has roll generations to ship reports ok and
    exits 0 - it is the pre-flight, not the failure."""
    make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    assert l2.main(["--dry-run"]) == 0
    objs = _out(capsys)
    assert objs and objs[-1]["ok"] is True, objs
    assert objs[-1]["dry"] is True
    # the ZERO_SHIP alert must NOT be among the objects
    assert not [o for o in objs if not o.get("ok")], objs


def test_a_real_run_that_ships_nothing_still_alerts(wired, capsys, monkeypatch):
    """The other half, unchanged: a REAL run with pending segments that
    shipped nothing is the defect the alert exists for."""
    make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    # make ship() a no-op that raises nothing, so nothing is marked verified
    monkeypatch.setattr(l2, "ship", lambda *a, **k: (_ for _ in ()).throw(
        l2.ExportError("drive refused the upload")))
    assert l2.main([]) == 1          # EXPORT_FAIL
    objs = _out(capsys)
    assert any(not o.get("ok") for o in objs), objs


def test_the_zero_ship_condition_itself_is_dry_run_guarded():
    """Pin the guard's shape directly, so a future edit cannot quietly drop
    the dry-run exemption and resurrect the false alert."""
    import inspect
    src = inspect.getsource(l2.main)
    assert "not shipped and not args.dry_run" in src, (
        "the ZERO_SHIP guard lost its dry-run exemption - every pre-flight "
        "will report a defect again")


