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
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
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
PERPS_TS = 1764662400  # 2025-12-02T00:00:00Z (the perps provenance date)


def make_segment(path, rows=25):
    """A recorded-style L2 segment: one full-ladder row per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for i in range(rows):
            f.write(json.dumps({"ts": 1000 + i, "ticker": "KXBTC15M-T",
                                "type": "l2", "yes": [[60, 300]]}) + "\n")
    os.utime(path, (FIXED_TS, FIXED_TS))
    return path


def make_roll(path, rows=25):
    """A PRECOMPRESSED ROLL GENERATION, the shape retention writes
    ("<segment>.jsonl.<gen>.zst") and the only archive object the export may
    ship since the 2026-12-05 roll-only directive. Built by really compressing
    a live segment, so ship()'s decompressed-stream proof has a genuine frame.
    The .zst's own mtime drives the <date> path component."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = path.parent / (path.name[:-len(".zst")] + ".raw")
    make_segment(raw, rows=rows)
    subprocess.run(["zstd", "-q", "-f", "-o", str(path), str(raw)], check=True)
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
                # remember the PAYLOAD (the local .zst), not the sidecar and
                # not the remote destination. The argv position moves when
                # flags are added (2026-12-05: --transfers 1), so scan.
                for a in argv[2:]:
                    if a.endswith(".zst") and not a.startswith("terabox:"):
                        self.last_src = a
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


class FakePCS:
    """Stands in for scripts/terabox_pcs_upload.py - the direct PCS path that
    replaced rclone copy/cat in ship() (2026-12-05). It records every upload,
    keeps the bytes that "landed", and serves them back to verify_remote, so a
    same-size corruption and a failed upload are both reproducible offline."""

    def __init__(self, fail_upload=False, fail_sidecar=False, corrupt=False,
                 fail_verify=False):
        self.fail_upload = fail_upload
        self.fail_sidecar = fail_sidecar
        self.corrupt = corrupt
        self.fail_verify = fail_verify
        self.uploads = []      # [(local, remote)]
        self.verified = []     # [(remote, local)]
        self.store = {}         # remote -> the bytes that "landed"

    def upload_file(self, local, remote, **kw):
        if self.fail_upload or (self.fail_sidecar and remote.endswith(".sha256")):
            raise RuntimeError("precreate errno 2")
        with open(local, "rb") as f:
            data = f.read()
        if self.corrupt:
            flipped = bytearray(data)
            flipped[min(10, len(flipped) - 1)] ^= 0xFF   # same size, new bytes
            data = bytes(flipped)
        self.store[remote] = data
        self.uploads.append((local, remote))
        return {"remote_path": remote, "size": len(data)}

    def verify_remote(self, remote, local, **kw):
        self.verified.append((remote, local))
        with open(local, "rb") as f:
            local_data = f.read()
        stored = self.store.get(remote, b"")
        if self.fail_verify:
            stored = b"\x00not-the-bytes-we-shipped"
        return {"ok": stored == local_data, "bytes": len(stored),
                "remote_sha256": hashlib.sha256(stored).hexdigest(),
                "local_sha256": hashlib.sha256(local_data).hexdigest()}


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

    # ship() imports the drive module BY NAME, so the double is installed in
    # sys.modules rather than monkeypatched onto l2
    pcs = FakePCS()
    monkeypatch.setitem(sys.modules, "terabox_pcs_upload", pcs)

    class NS:
        pass

    ns = NS()
    ns.mount, ns.root, ns.stage, ns.manifest = mount, root, stage, manifest
    ns.pcs = pcs
    ns.bind_pcs = lambda obj, monkeypatch: monkeypatch.setitem(
        sys.modules, "terabox_pcs_upload", obj)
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


def verified_rows(manifest_path):
    """Only the two-phase record's COMPLETION rows ('verified')."""
    return [r for r in rows_of(manifest_path) if r.get("status") == "verified"]


# ------------------------------------------------- (a) mount down ----------
def test_mount_absent_is_not_ok_and_main_exits_2(wired):
    assert l2.mount_ok(mount=str(wired.mount)) is False
    pending = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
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
    good = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    seg = wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst"
    subprocess.run(["zstd", "-q", "-f", "-o", str(seg), str(good)], check=True)
    with open(seg, "r+b") as f:
        f.truncate(8)          # a truncated frame, not a frame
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
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    runner = FakeRunner()
    l2.ship(str(seg), runner=runner)
    # the shippable object IS the roll generation: it ships as-is, and its
    # sidecar is written next to it in the stage dir
    sidecar = wired.stage / (seg.name + ".sha256")
    assert [os.path.basename(r) for _, r in wired.pcs.uploads] == [
        "l2_kxbtc15m.jsonl.1.zst", "l2_kxbtc15m.jsonl.1.zst.sha256"]
    assert [l for l, _ in wired.pcs.uploads] == [str(seg), str(sidecar)]
    # every shipped object is byte-compared back off the drive
    assert len(wired.pcs.verified) == 1
    assert rows_of(wired.manifest)[0]["local"] == str(seg)

    runner2 = FakeRunner()
    assert l2.main([]) == 0        # main() ships nothing new
    assert [c for c in runner2.calls] == []
    assert len(verified_rows(wired.manifest)) == 1


# ------------------------------------------------- (d) failed rclone -------
def test_a_failed_pcs_upload_leaves_file_unmarked_and_raises(wired, monkeypatch):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    wired.bind_pcs(FakePCS(fail_upload=True), monkeypatch)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=FakeRunner())
    assert verified_rows(wired.manifest) == []   # the lock row is not a completion
    assert seg.exists()


def test_failed_sidecar_upload_leaves_file_unmarked(wired, monkeypatch):
    """The sidecar is the recorded digest; an upload that fails on it must not
    leave the .zst marked archived."""
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    wired.bind_pcs(FakePCS(fail_sidecar=True), monkeypatch)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=FakeRunner())
    assert verified_rows(wired.manifest) == []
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
    make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    wired.stage.mkdir(parents=True, exist_ok=True)
    make_roll(wired.stage / "l2_kxbtc15m.jsonl.0.zst")
    found = l2.discover(root=str(wired.root))
    assert len(found) == 1 and "terabox_stage" not in found[0]

# ------------------------------------------------- main()'s stdout contract
def test_main_success_stdout_is_one_json_object(wired, capsys):
    wired.mount.mkdir()
    make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    rc = l2.main([])
    assert rc == 0
    cap = capsys.readouterr()
    doc = json.loads(cap.out)          # exactly one JSON object on stdout
    assert doc["ok"] is True and doc["shipped"] == 1
    assert "SHIPPED" in cap.err


def test_main_mount_down_is_loud(wired, capsys):
    make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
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
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    runner = FakeRunner()
    l2.ship(str(seg), runner=runner)
    zst = seg                      # a roll generation ships AS-IS (no re-zst)
    sidecar = wired.stage / (seg.name + ".sha256")
    assert sidecar.exists()                                  # sidecar shipped
    want = l2.sha256_file(str(zst))
    assert sidecar.read_text().split()[0] == want
    # the .zst is uploaded, its sidecar too, and the .zst is downloaded back
    # and byte-compared - the only check a stored-hash lie cannot pass
    assert [r for _, r in wired.pcs.uploads] == [
        "l2_data/kalshi/KXBTC15M/2025-12-04/l2_kxbtc15m.jsonl.1.zst",
        "l2_data/kalshi/KXBTC15M/2025-12-04/l2_kxbtc15m.jsonl.1.zst.sha256"]
    assert len(wired.pcs.verified) == 1
    assert wired.pcs.verified[0][0].endswith("l2_kxbtc15m.jsonl.1.zst")
    row = verified_rows(wired.manifest)[0]
    assert row["zst_sha256"] == want and row["sha256"]


def test_same_size_remote_corruption_is_rejected(wired, monkeypatch):
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    l2.ship(str(seg), runner=FakeRunner())         # the clean run is recorded
    before = verified_rows(wired.manifest)
    assert len(before) == 1
    # the drive hands back a same-length object whose bytes differ
    wired.bind_pcs(FakePCS(corrupt=True), monkeypatch)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=FakeRunner())
    assert verified_rows(wired.manifest) == before  # corrupt copy certifies nothing
    assert seg.exists()


def test_remote_verify_failure_is_loud(wired, monkeypatch):
    """A verify that cannot confirm the bytes is a loud failure, never a
    silent 'archived' row."""
    wired.mount.mkdir()
    seg = make_segment(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    wired.bind_pcs(FakePCS(fail_verify=True), monkeypatch)
    with pytest.raises(l2.ExportError):
        l2.ship(str(seg), runner=FakeRunner())
    assert verified_rows(wired.manifest) == []


# --------- (h) 2026-12-05 fixes: ancestors, post-roll generations ----------
def test_ensure_remote_dirs_creates_every_ancestor():
    """One MKCOL of the leaf left l2_data/ and l2_data/kalshi/ uncreated, so
    the first copy 404'd. The MKCOLs must go shallowest-first and cover every
    parent, not only the deepest one."""
    runner = FakeRunner()
    l2.ensure_remote_dirs(
        ["l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.jsonl.zst"], runner=runner)
    mkdirs = [c[2] for c in runner.calls if c[:2] == ["rclone", "mkdir"]]
    assert mkdirs == [
        "terabox:l2_data",
        "terabox:l2_data/kalshi",
        "terabox:l2_data/kalshi/KXBTC15M",
        "terabox:l2_data/kalshi/KXBTC15M/2026-12-04",
    ], mkdirs


def test_a_new_roll_generation_of_the_same_path_ships_again(wired, monkeypatch):
    """The manifest key is (path, size), and retention writes a NEW generation
    per roll: generation .2 of the same path has its own bytes and its own
    size, so it must ship instead of being skipped by a path-only key. The
    snapshot proof is gone by design now (a rolled .zst is immutable), but the
    size must still be the object's own byte count."""
    wired.mount.mkdir()
    gen1 = make_roll(wired.root / "kalshi_depth" / "trade_kxbtc15m.jsonl.1.zst")
    runner1 = FakeRunner()
    l2.ship(str(gen1), runner=runner1)
    first = verified_rows(wired.manifest)[0]
    assert first["snap_bytes"] == gen1.stat().st_size
    assert first["sha256"] == l2.sha256_and_lines_zst(str(gen1))[0]
    assert first["zst_sha256"] == l2.sha256_file(str(gen1))

    gen2 = make_roll(wired.root / "kalshi_depth" / "trade_kxbtc15m.jsonl.2.zst",
                     rows=11)                       # smaller generation
    runner2 = FakeRunner()
    wired.bind_ship(runner2, monkeypatch)
    assert l2.main([]) == 0
    assert len(verified_rows(wired.manifest)) == 2
    assert [os.path.basename(r) for _, r in wired.pcs.uploads
            if r.endswith(".zst")] == [
        "trade_kxbtc15m.jsonl.1.zst", "trade_kxbtc15m.jsonl.2.zst"], \
        "each generation is its own remote object, both shipped"


def test_a_roll_generation_is_never_recompressed(wired):
    """The roll-only directive: ship() must perform ZERO zstd invocations for
    a .zst source. A second compression would change the bytes retention
    verified, so the runner (where every zstd call goes) is asserted
    untouched. The proofs stay the decompressed-stream sha/lines and the
    byte-exact read-back, and the local generation is not touched."""
    wired.mount.mkdir()
    seg = make_roll(wired.root / "poly_us" / "book_continuous.jsonl.1.zst")
    before = seg.read_bytes()
    runner = FakeRunner()
    l2.ship(str(seg), runner=runner)
    assert [c for c in runner.calls if c[0] == "zstd"] == [], \
        "ship() must never re-compress a roll generation"
    assert seg.read_bytes() == before, "the roll generation is shipped as-is"
    row = verified_rows(wired.manifest)[0]
    assert row["snap_bytes"] == seg.stat().st_size
    assert row["bytes"] == seg.stat().st_size
    assert row["zst_sha256"] == l2.sha256_file(str(seg))
    assert row["sha256"] == l2.sha256_and_lines_zst(str(seg))[0]
    assert wired.pcs.uploads[0][0] == str(seg), "the object shipped is the roll"

# (i) the manifest row records the bytes the byte-compare PROVED on the
# drive, and a verify failure leaves no sidecar and no row (the 20261205
# orphan was a sidecar parked beside a mis-swapped object).
def test_row_records_the_verified_drive_bytes_and_no_sidecar_on_failure(wired, monkeypatch):
    local = str(make_roll(wired.root / "poly_us" / "book_continuous.jsonl.1.zst"))
    l2.ship(local, runner=FakeRunner())
    row = verified_rows(wired.manifest)[0]
    stored = wired.pcs.store[row["remote"]]
    assert row["bytes"] == len(stored), \
        "the row must record the drive's byte count, not the stage copy's"
    assert row["zst_sha256"] == hashlib.sha256(stored).hexdigest()
    sidecars = [r for _l, r in wired.pcs.uploads if r.endswith(".sha256")]
    assert len(sidecars) == 1, "the sidecar ships after a passing verify"

    wired2_pcs = FakePCS(fail_verify=True)
    wired.bind_pcs(wired2_pcs, monkeypatch)
    local2 = str(make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst"))
    with pytest.raises(l2.ExportError):
        l2.ship(local2, runner=FakeRunner())
    assert not [r for _l, r in wired2_pcs.uploads if r.endswith(".sha256")], \
        "a verify failure must not park a sidecar on the drive"
    assert verified_rows(wired.manifest) == [row], "no verified row for an unverified ship"


# (j) the dry-run journal prints ONE line per pending segment (main()'s)
def test_dry_run_prints_one_line_per_segment(wired, monkeypatch, capsys):
    for one in ("poly_us/book_continuous.jsonl",
                "kalshi_depth/book_kxbtc15m.jsonl"):
        make_roll(wired.root / (one + ".1.zst"))
    monkeypatch.setattr(l2, "archived_names", lambda: set())
    rc = l2.main(["--dry-run"])
    err = capsys.readouterr().err
    assert err.count("DRY_SHIP") == 2


# ------------- (k) the perps family: venue mapping + the .json extension ----
def make_perps_json(path, rows=None):
    """A perps provenance row file (the carry evidence shape)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if rows is None:
        rows = [{"ts": "2026-06-03T20:00:00Z", "funding_rate": 0.0001}]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    os.utime(path, (PERPS_TS, PERPS_TS))
    return path


def test_perps_venue_mapping_and_layout(tmp_path):
    """The perps tree maps to the kalshi_perps family on the guide's layout:
    l2_data/kalshi_perps/<series>/<date>/<name>.zst."""
    date = time.strftime("%Y-%m-%d", time.gmtime(PERPS_TS))
    for one, series in (
            ("KXBTCPERP_funding_20261202T112807Z.json", "KXBTCPERP"),
            ("KXETHPERP_funding_20261202T112807Z.json", "KXETHPERP"),
            ("KXBTCPERP_hourly_20260603_20261202.json", "KXBTCPERP"),
            ("Coinbase_BTC-USD_hourly_20260603_20261202.json",
             "COINBASE_BTC-USD")):
        seg = make_perps_json(tmp_path / "perps" / one)
        assert l2.segment_series(seg.name) == series
        assert l2.remote_path_for(str(seg)) == \
            "l2_data/kalshi_perps/%s/%s/%s.zst" % (
                series, date, seg.name[:-len(".json")])
    # the recorder of record's own segment name
    tape = make_perps_json(tmp_path / "perps" / "forward" /
                           "perps_forward_20261203.jsonl")
    assert l2.segment_series(tape.name) == "FORWARD_20261203"
    assert l2.remote_path_for(str(tape)) == \
        "l2_data/kalshi_perps/FORWARD_20261203/%s/perps_forward_20261203.zst" % date


def test_json_extension_keeps_the_whole_stem(tmp_path):
    """The remote stem is the name minus its OWN extension: slicing a .json
    name by ".jsonl"'s length would truncate it ("KXBTCPERP_funding_20" -
    the archive would hold a new garbage name every stamp)."""
    seg = make_perps_json(tmp_path / "perps" / "KXBTCPERP_funding_20261202T112807Z.json")
    rel = l2.remote_path_for(str(seg))
    assert rel.endswith("/KXBTCPERP_funding_20261202T112807Z.zst")
    assert "_funding_20.zst" not in rel
    # a .jsonl name is stemmed exactly as before (no regression)
    old = make_segment(tmp_path / "kalshi_depth" / "l2_kxbtc15m.jsonl")
    assert l2.remote_path_for(str(old)).endswith("/l2_kxbtc15m.zst")


def test_perps_analysis_files_are_not_segments(tmp_path):
    """The perps directory also holds analysis .py, __pycache__, .log, .pid and
    forward_manifest.json: none of them is a segment, so they are excluded
    rather than silently shipped as evidence."""
    for one in ("funding_stats_summary.json", "recorder.log", "recorder.pid",
                "forward_manifest.json", "2026-12-02_forward.jsonl",
                "alpha_opt_dynamic.py"):
        p = tmp_path / "perps" / one
        if one.endswith("/"):
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}\n")
        assert l2.segment_series(one) is None


def test_the_perps_family_is_discovered_and_shipped(wired):
    """The perps subtree sat local-only because nothing matched its name shape
    or venue dir. Its ROLL GENERATIONS now ship: the carry tape lives at
    perps/forward/perps_forward_<date>.jsonl.<gen>.zst, and a live provenance
    .json is NOT shipped (a partial segment is never an archive object)."""
    wired.mount.mkdir()
    tape = make_roll(wired.root / "perps" / "forward" /
                     "perps_forward_20261203.jsonl.1.zst", rows=4)
    make_perps_json(
        wired.root / "perps" / "KXBTCPERP_funding_20261202T112807Z.json")
    # a kalshi generation alongside, so this is not a perps-only vacuum
    make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")

    rc = l2.main([])
    assert rc == 0
    rows = verified_rows(wired.manifest)
    assert [os.path.basename(r["local"]) for r in rows] == [
        "book_kxbtc15m.jsonl.1.zst", "perps_forward_20261203.jsonl.1.zst"]
    perps_rows = [r for r in rows if l2.venue_dir(r["local"]) == "perps"]
    assert len(perps_rows) == 1
    assert perps_rows[0]["remote"].startswith("l2_data/kalshi_perps/")
    assert os.path.basename(perps_rows[0]["remote"]) == \
        "perps_forward_20261203.jsonl.1.zst"
    # the four-proof chain: the decompressed stream's digest/lines and the
    # object's own bytes, exactly as the drive returned them
    r = perps_rows[0]
    assert r["lines"] == 4
    assert r["sha256"] == l2.sha256_and_lines_zst(str(tape))[0]
    assert r["zst_sha256"] == l2.sha256_file(str(tape))
    assert r["bytes"] == len(wired.pcs.store[r["remote"]])
    # the raws survive, and the archive holds the verified bytes
    assert tape.exists()

def test_a_present_family_with_only_live_segments_is_not_a_defect(wired, capsys):
    """A venue directory with LIVE segments but nothing rolled yet is the
    normal young-tree state: it must NOT alert (nothing has rolled there), and
    the other families still ship."""
    wired.mount.mkdir()
    (wired.root / "perps" / "forward").mkdir(parents=True)
    make_segment(wired.root / "perps" / "forward" /
                 "perps_forward_20261203.jsonl")
    make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    assert l2.main([]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert len(verified_rows(wired.manifest)) == 1

def test_unmatched_zst_under_a_venue_dir_is_a_wiring_defect(wired, capsys):
    """The same defect at its true shape: a roll generation exists in a venue
    directory but its name matches no recorder segment (the 2026-12-04
    "l2_ only" bug). The tree-wide .zst guard must fire (exit 3), because a
    scheduled run that ships nothing while exit-0ing is the failure mode this
    whole guard exists for."""
    make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    (wired.root / "perps" / "forward").mkdir(parents=True)
    (wired.root / "perps" / "forward" /
     "perps_forward_20261203.jsonl.1.pre_intfix.zst").write_bytes(b"junk")
    wired.mount.mkdir()
    rc = l2.main([])
    assert rc == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["alert"] is True
    assert "NO_SEGMENTS_FAMILY perps" in doc["error"]
    assert rows_of(wired.manifest) == []


def test_a_young_tree_with_nothing_rolled_is_not_a_defect(wired, capsys):
    """Nothing has rolled yet: the recorders are still appending to live
    segments. That is the normal steady state, so the run reports ok and skips
    nothing silently (the NO_SEGMENTS alert must NOT fire here)."""
    wired.mount.mkdir()
    make_segment(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl")
    make_segment(wired.root / "perps" / "forward" /
                 "perps_forward_20261203.jsonl")
    rc = l2.main([])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and "alert" not in doc
    assert doc["note"] == "NO_SEGMENTS nothing rolled yet"
    assert rows_of(wired.manifest) == []

def test_no_family_guard_when_no_venue_dir_is_present(wired):
    """The guard is about a PRESENT directory with no segment. A tree with one
    venue dir and no perps tree is a legitimate run, not a wiring defect."""
    wired.mount.mkdir()
    make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    assert l2.main([]) == 0
    assert len(verified_rows(wired.manifest)) == 1


# ---------- DEFECT A: the two-phase record (uploading -> verified) ---------
def _row_for(wired, seg, status, ts=None, **kw):
    """Write one manifest row for seg's current snapshot."""
    size = os.path.getsize(seg)
    row = {"local": str(seg), "remote": l2.remote_path_for(str(seg)),
           "snap_bytes": size, "ts": int(time.time()) if ts is None else ts}
    row.update(kw)
    if status is not None:
        row["status"] = status
    wired.stage.mkdir(parents=True, exist_ok=True)
    wired.manifest.write_text(json.dumps(row, sort_keys=True) + "\n")
    return row


def _is_archived(wired, seg):
    return l2.is_archived(str(seg), l2.archived_names(manifest=str(wired.manifest)))


def test_uploading_row_is_not_done(wired):
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    _row_for(wired, seg, "uploading")
    assert _is_archived(wired, seg) is False


def test_verified_row_is_done(wired):
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    _row_for(wired, seg, "verified")
    assert _is_archived(wired, seg) is True


def test_stale_uploading_row_is_still_not_done(wired):
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    _row_for(wired, seg, "uploading", ts=int(time.time()) - 10 * 86400)
    assert _is_archived(wired, seg) is False


def test_legacy_row_without_status_still_counts(wired):
    # the 76 pre-2026-12-05 rows have no status field: backward compat
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    _row_for(wired, seg, None)
    assert _is_archived(wired, seg) is True


def test_main_reships_when_only_an_uploading_row_exists(wired, capsys):
    # the crash-window risk: the object landed but the completion row was lost,
    # so only the lock exists - the generation must re-ship, not be skipped.
    wired.mount.mkdir()
    seg = make_roll(wired.root / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst")
    _row_for(wired, seg, "uploading")
    assert l2.main([]) == 0
    assert "SHIPPED" in capsys.readouterr().err


# ---------- DEFECT B: the sidecar records the FINAL remote basename --------
def test_sidecar_records_the_final_remote_basename(wired, monkeypatch):
    # the drift is only on the live-snapshot branch (staged "<name>.jsonl.zst"
    # vs remote "<name>.zst"), so it is exercised with the opt-in on
    wired.mount.mkdir()
    monkeypatch.setenv(l2.SHIP_LIVE_SNAPSHOTS_ENV, "1")
    seg = make_segment(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl")
    l2.ship(str(seg), runner=FakeRunner())
    rel = l2.remote_path_for(str(seg))
    sidecar = wired.stage / (seg.name + ".zst.sha256")
    recorded = sidecar.read_text().split()[1]
    assert os.path.basename(rel) == "book_kxbtc15m.zst"
    assert recorded == os.path.basename(rel)                  # the final name
    assert recorded != os.path.basename(str(seg)) + ".zst"    # not .jsonl.zst
    # ...and the sidecar is uploaded LAST, after the payload
    assert wired.pcs.uploads[-1][1].endswith(".sha256")


# ---------- RULE (c): roll generations default, live snapshots opt-in ------
def test_live_snapshot_is_not_discovered_by_default(wired, monkeypatch):
    monkeypatch.delenv(l2.SHIP_LIVE_SNAPSHOTS_ENV, raising=False)
    make_segment(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl")
    assert l2.discover(root=str(wired.root)) == []


def test_live_snapshot_is_not_shipped_by_default(wired, monkeypatch, capsys):
    monkeypatch.delenv(l2.SHIP_LIVE_SNAPSHOTS_ENV, raising=False)
    wired.mount.mkdir()
    make_segment(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl")
    assert l2.main([]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["shipped"] == 0 and doc["ok"] is True
    assert verified_rows(wired.manifest) == []
    assert wired.pcs.uploads == []


def test_live_snapshot_is_shipped_with_the_opt_in(wired, monkeypatch, capsys):
    wired.mount.mkdir()
    monkeypatch.setenv(l2.SHIP_LIVE_SNAPSHOTS_ENV, "1")
    make_segment(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl")
    assert l2.main([]) == 0
    err = capsys.readouterr().err
    assert "LIVE_SNAPSHOT" in err and l2.SHIP_LIVE_SNAPSHOTS_ENV in err
    assert len(verified_rows(wired.manifest)) == 1
    assert [os.path.basename(r) for _l, r in wired.pcs.uploads
            if r.endswith(".zst")] == ["book_kxbtc15m.zst"]


def test_a_roll_generation_is_always_shipped_by_default(wired, monkeypatch):
    monkeypatch.delenv(l2.SHIP_LIVE_SNAPSHOTS_ENV, raising=False)
    wired.mount.mkdir()
    make_roll(wired.root / "kalshi_depth" / "book_kxbtc15m.jsonl.1.zst")
    assert l2.main([]) == 0
    assert len(verified_rows(wired.manifest)) == 1
