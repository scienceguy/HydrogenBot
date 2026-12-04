"""Tests for scripts/l2_terabox_export.py -- the Terabox L2 archive ship.

Everything here is offline: the module is loaded by path, MOUNT/LOCAL_ROOT/
STAGE/MANIFEST are pointed at tmp dirs, zstd is the real local binary, and the
rclone calls go through a recording fake runner (never a network remote). The
local raw is never removed by the export, so the fixtures double as the
"raw survives" evidence.

Pinned here:
  a) mount_ok() is False for an absent or unwritable mount and main() exits 2
     loudly, shipping nothing.
  b) verify rejects a truncated/corrupt .zst (sha/lines mismatch -> ExportError,
     nothing marked archived).
  c) idempotence: a manifest row makes the second run skip the file.
  d) a failed rclone copy (nonzero rc) leaves the file UNMARKED and raises.
  e) the remote layout is l2_data/<venue>/<series>/<date>/<name>.zst.
  f) the local raw is never deleted.
"""
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_terabox_export.py"

SPEC = importlib.util.spec_from_file_location("l2_terabox_export_ut", SCRIPT)
l2 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(l2)

# Fixed mtime so the <date> path component is deterministic.
FIXED_TS = 1764883200  # 2025-12-05T00:00:00Z


def make_segment(path, rows=25):
    """A recorded-style L2 segment: one full-ladder row per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for i in range(rows):
            f.write(json.dumps({"ts": 1000 + i, "ticker": "KXBTC15M-T",
                                "type": "l2", "yes": [[60, 300]]}) + "\n")
    os.utime(path, (FIXED_TS, FIXED_TS))
    return path


class FakeRunner:
    """Records argv and stands in for zstd/rclone. The zstd branch really
    compresses (the verify step must see a genuine .zst); the rclone branches
    return configured outcomes. dry=True mimics _run's dry short-circuit."""

    def __init__(self, copy_rc=0, ls_rc=0, ls_out=None, zstd_rc=0, corrupt=False,
                 cat_rc=0, cat_bytes=None):
        self.copy_rc = copy_rc
        self.ls_rc = ls_rc
        self.ls_out = ls_out
        self.zstd_rc = zstd_rc
        self.corrupt = corrupt
        self.cat_rc = cat_rc
        self.cat_bytes = cat_bytes   # same-size corruption of the streamed copy
        self.calls = []
        self.last_src = None

    def __call__(self, argv, dry=False):
        self.calls.append(list(argv))
        if argv[0] == "zstd":
            if dry:
                return 0, ""
            out = argv[argv.index("-o") + 1]
            if self.corrupt:
                with open(out, "wb") as f:
                    f.write(b"this is not a zstd frame\x00\x01")
            else:
                subprocess.run(["zstd", "-q", "-f", "-o", out, argv[-1]], check=True)
            return self.zstd_rc, ""
        if argv[0] == "rclone":
            if argv[1] == "copy":
                if argv[2].endswith(".zst"):   # remember the PAYLOAD, not the sidecar
                    self.last_src = argv[2]
                return self.copy_rc, ("copied" if self.copy_rc == 0 else "boom")
            if argv[1] == "cat":
                if self.cat_rc:
                    return self.cat_rc, b""
                if self.cat_bytes is not None:
                    return 0, self.cat_bytes
                if self.last_src and os.path.exists(self.last_src):
                    return 0, open(self.last_src, "rb").read()
                return 0, b""
            if argv[1] == "ls":
                if self.ls_out is not None:
                    return self.ls_rc, self.ls_out
                if self.last_src and os.path.exists(self.last_src):
                    size = os.path.getsize(self.last_src)
                    return self.ls_rc, "  %d %s\n" % (size, argv[2])
                return self.ls_rc, ""
        return 0, ""


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """The module with every path knob redirected under tmp_path. The module
    binds defaults at def time, so each entry point is re-bound explicitly."""
    mount = tmp_path / "mount"
    root = tmp_path / "collected"
    stage = root / "terabox_stage"
    manifest = stage / "manifest.jsonl"
    root.mkdir(parents=True)

    # capture the real entry points before any patching
    orig_mount_ok = l2.mount_ok
    orig_archived = l2.archived_names
    orig_discover = l2.discover
    orig_ship = l2.ship

    monkeypatch.setattr(l2, "MOUNT", str(mount))
    monkeypatch.setattr(l2, "LOCAL_ROOT", str(root))
    monkeypatch.setattr(l2, "STAGE_ROOT", str(stage))
    monkeypatch.setattr(l2, "MANIFEST", str(manifest))
    monkeypatch.setattr(l2, "mount_ok", lambda mount=str(mount): orig_mount_ok(mount))
    monkeypatch.setattr(l2, "archived_names",
                        lambda manifest=str(manifest): orig_archived(manifest))
    monkeypatch.setattr(l2, "discover", lambda root=str(root): orig_discover(root))
    monkeypatch.setattr(l2, "ship",
                        lambda path, *a, **k: orig_ship(
                            path, *a, mount=str(mount), stage=str(stage),
                            manifest=str(manifest),
                            **dict({"runner": FakeRunner()}, **k)))

    class NS:
        pass

    ns = NS()
    ns.mount, ns.root, ns.stage, ns.manifest = mount, root, stage, manifest
    ns.orig_ship = orig_ship          # the unpatched ship(), for main()-path tests
    ns.bind_ship = lambda runner, monkeypatch: monkeypatch.setattr(
        l2, "ship",
        lambda path, *a, **k: orig_ship(path, *a,
                                        mount=str(mount), stage=str(stage),
                                        manifest=str(manifest),
                                        **dict({"runner": runner}, **k)))
    return ns


def rows_of(manifest_path):
    if not manifest_path.exists():
        return []
    return [json.loads(x) for x in manifest_path.read_text().splitlines() if x.strip()]


# ------------------------------------------------- (a) mount down ----------
def test_mount_absent_is_not_ok_and_main_exits_2(wired):
    assert l2.mount_ok(mount=str(wired.mount)) is False
    pending = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    rc = l2.main([])
    assert rc == 2
    assert not wired.manifest.exists()
    assert not list(wired.stage.glob("*.zst"))
    assert pending.exists()


def test_mount_unwritable_is_not_ok(wired):
    wired.mount.mkdir()
    os.chmod(wired.mount, 0o500)  # read-only: present but not writable
    try:
        assert l2.mount_ok(mount=str(wired.mount)) is False
    finally:
        os.chmod(wired.mount, 0o700)


def test_mount_ok_accepts_a_writable_dir(wired):
    wired.mount.mkdir()
    assert l2.mount_ok(mount=str(wired.mount)) is True


# ------------------------------------------------- (b) corrupt verify ------
def test_corrupt_zst_is_rejected_by_sha_or_lines(tmp_path):
    good = make_segment(tmp_path / "raw" / "l2_kxbtc15m.jsonl")
    zst = tmp_path / "bad.zst"
    subprocess.run(["zstd", "-q", "-f", "-o", str(zst), str(good)], check=True)
    data = bytearray(zst.read_bytes())
    zst.write_bytes(bytes(data[:len(data) // 2]))  # truncated frame
    with pytest.raises(l2.ExportError):
        l2.sha256_and_lines_zst(str(zst))


def test_ship_rejects_a_corrupt_frame_and_marks_nothing(wired, monkeypatch):
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    runner = FakeRunner(corrupt=True)
    wired.bind_ship(runner, monkeypatch)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg))
    assert rows_of(wired.manifest) == []       # nothing marked archived
    assert seg.exists()                        # raw untouched
    wired.mount.mkdir()
    rc = l2.main([])                           # main is loud, not silent
    assert rc == 1


# ------------------------------------------------- (c) idempotence --------
def test_manifest_row_makes_the_second_run_skip(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    runner = FakeRunner()
    l2.ship(str(seg), runner=runner)
    copies = [c for c in runner.calls
              if c[:2] == ["rclone", "copy"] and c[2].endswith(".zst")]
    assert len(copies) == 1
    assert rows_of(wired.manifest)[0]["local"] == str(seg)

    runner2 = FakeRunner()
    assert l2.main([]) == 0        # main() ships nothing new
    assert [c for c in runner2.calls] == []
    assert len(rows_of(wired.manifest)) == 1


# ------------------------------------------------- (d) failed rclone -------
def test_failed_rclone_copy_leaves_file_unmarked_and_raises(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    runner = FakeRunner(copy_rc=3)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=runner)
    assert rows_of(wired.manifest) == []
    assert seg.exists()


def test_failed_sidecar_copy_leaves_file_unmarked(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    runner = FakeRunner(copy_rc=4)   # every remote write fails
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=runner)
    assert rows_of(wired.manifest) == []
    assert seg.exists()


# ------------------------------------------------- (e) remote layout ------
def test_remote_path_layout(tmp_path):
    # build a local file so getmtime is deterministic
    real = make_segment(tmp_path / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    date = time.strftime("%Y-%m-%d", time.gmtime(FIXED_TS))
    assert l2.remote_path_for(str(real)) == \
        "l2_data/kalshi/KXBTC15M/%s/l2_kxbtc15m.zst" % date
    poly = make_segment(tmp_path / "poly_us" / "l2_pmyes-26dec04.jsonl")
    assert l2.remote_path_for(str(poly)).startswith("l2_data/polymarket_us/")
    with pytest.raises(l2.ExportError):
        l2.remote_path_for("/somewhere/else/l2_x.jsonl")  # no venue dir


# ------------------------------------------------- (f) raw survives -------
def test_local_raw_is_never_deleted(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    before = seg.read_bytes()
    l2.ship(str(seg), runner=FakeRunner())
    assert seg.exists()
    assert seg.read_bytes() == before
    assert (wired.stage / (seg.name + ".zst")).exists()  # the staged copy is kept


def test_discover_skips_the_stage_dir(wired):
    make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    wired.stage.mkdir(parents=True)
    make_segment(wired.stage / "l2_kxbtc15m.jsonl.zst")
    found = l2.discover(root=str(wired.root))
    assert len(found) == 1 and "terabox_stage" not in found[0]

# ------------------------------------------------- main()'s stdout contract
def test_main_success_stdout_is_one_json_object(wired, capsys):
    wired.mount.mkdir()
    make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    rc = l2.main([])
    assert rc == 0
    cap = capsys.readouterr()
    doc = json.loads(cap.out)          # exactly one JSON object on stdout
    assert doc["ok"] is True and doc["shipped"] == 1
    assert "SHIPPED" in cap.err


def test_main_mount_down_is_loud(wired, capsys):
    make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    rc = l2.main([])
    assert rc == 2
    assert "TERABOX_MOUNT_DOWN" in capsys.readouterr().out


def test_dry_run_reports_without_touching_the_remote(wired, monkeypatch, capsys):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    rc = l2.main(["--dry-run"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["shipped"] == 0          # dry ships nothing
    assert seg.exists() and not wired.manifest.exists()


# ------------- (g) sidecar sha + hash-the-stream remote verify -------------
def test_ship_ships_a_sidecar_and_verifies_the_remote_bytes(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    runner = FakeRunner()
    l2.ship(str(seg), runner=runner)
    zst = wired.stage / (seg.name + ".zst")
    sidecar = wired.stage / (zst.name + ".sha256")
    assert sidecar.exists()                                  # sidecar shipped
    want = l2.sha256_file(str(zst))
    assert sidecar.read_text().split()[0] == want
    cats = [c for c in runner.calls if c[:2] == ["rclone", "cat"]]
    assert len(cats) == 1                                    # hashed the stream
    copies = [c for c in runner.calls if c[:2] == ["rclone", "copy"]]
    assert len(copies) == 2                                  # .zst + .sha256
    row = rows_of(wired.manifest)[0]
    assert row["zst_sha256"] == want and row["sha256"]


def test_same_size_remote_corruption_is_rejected(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    good = FakeRunner()
    l2.ship(str(seg), runner=good)                 # learn the true stream size
    stream = (wired.stage / (seg.name + ".zst")).read_bytes()
    bad = bytearray(stream)
    bad[10] ^= 0xFF                             # same length, different bytes
    runner = FakeRunner(cat_bytes=bytes(bad))
    before = rows_of(wired.manifest)
    assert len(before) == 1                        # the clean run is recorded
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=runner)
    assert rows_of(wired.manifest) == before      # corrupt copy adds NO row
    assert seg.exists()


def test_remote_cat_failure_is_loud(wired):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=FakeRunner(cat_rc=1))
    assert rows_of(wired.manifest) == []
