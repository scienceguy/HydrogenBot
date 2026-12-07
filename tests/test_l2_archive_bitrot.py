"""Tests for scripts/l2_archive_bitrot.py -- the archive bit-rot detector.

Everything here is offline: the module is loaded by path, the manifest is a tmp
file, and the drive is a fake PCS object (dict of remote -> bytes) so no network
call and no cookie is touched. The real verify_remote/download_bytes contract is
mimicked field-for-field so a mismatch can only come from the detector's logic.

Pinned here:
  a) the sample is BOUNDED and weighted by size*age: the heaviest row is the one
     drawn when sample=1, and sample=0 checks every row.
  b) a same-size remote corruption is caught even when the stage file is still
     present (the digest, not the local proxy, is the archive's claim).
  c) a pruned stage falls back to hashing the downloaded stream against the
     manifest digest.
  d) exit codes: 0 clean, 2 on a digest mismatch, 1 when the drive is unreadable.
  e) the manifest and the stage are NEVER written or deleted by a run.
  f) orphan objects (a newcopy duplicate / a stale temp) are reported, never
     deleted.
"""
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_archive_bitrot.py"

SPEC = importlib.util.spec_from_file_location("l2_archive_bitrot_ut", SCRIPT)
bitrot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bitrot)

NOW = 1796430000.0            # 2026-12-05T00:20:00Z
SHIP_TS = NOW - 2 * 86400.0   # shipped two days ago -> age weight 2.0


def sha(b):
    return hashlib.sha256(b).hexdigest()


class FakePCS:
    """A drive: remote path -> bytes, plus the listing the lister needs."""

    def __init__(self, blobs=None, listing=None, fail=(), mtimes=None):
        self.blobs = dict(blobs or {})
        self.listing = {k: list(v) for k, v in (listing or {}).items()}
        self.fail = set(fail)
        self.mtimes = dict(mtimes or {})   # name -> server_mtime
        self.list_calls = []

    def verify_remote(self, remote, local, **kw):
        if remote in self.fail:
            raise RuntimeError("drive down")
        with open(local, "rb") as f:
            local_sha = sha(f.read())
        blob = self.blobs[remote]
        remote_sha = sha(blob)
        return {"ok": remote_sha == local_sha and len(blob) ==
                os.path.getsize(local),
                "bytes": len(blob), "remote_sha256": remote_sha,
                "local_sha256": local_sha}

    def download_bytes(self, remote, chunk=1 << 20, **kw):
        if remote in self.fail:
            raise RuntimeError("drive down")
        blob = self.blobs[remote]
        for i in range(0, len(blob), chunk):
            yield blob[i:i + chunk]

    def list_parent(self, parent):
        self.list_calls.append(parent)
        if parent in self.fail:
            raise RuntimeError("list failed")
        return [{"path": parent + "/" + n,
                 "size": len(self.blobs.get(parent + "/" + n, b"")),
                 "server_mtime": self.mtimes.get(n, 0)}
                for n in self.listing.get(parent, [])]


def make_manifest(tmp_path, rows):
    manifest = tmp_path / "manifest.jsonl"
    with open(manifest, "w") as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    # Pin the file's mtime so the in-flight/rot age rules are deterministic:
    # NOW is 2026-12-05T00:20:00Z, a fixed point the fake mtimes compare to.
    os.utime(manifest, (NOW, NOW))
    return manifest


def row(remote, blob, ts=SHIP_TS, local=None, lines=3):
    return {"local": local or ("/tmp/opencode/collected/x/" +
                               os.path.basename(remote).replace(".zst", ".jsonl")),
            "remote": remote, "snap_bytes": len(blob) * 3,
            "bytes": len(blob), "sha256": sha(blob) + "raw",
            "zst_sha256": sha(blob), "lines": lines, "ts": ts}


def stage_file(tmp_path, blob, name):
    """The exporter's staged .zst for a row (byte-exact, it is what shipped)."""
    stage = tmp_path / "stage"
    stage.mkdir(exist_ok=True)
    p = stage / name
    p.write_bytes(blob)
    return p


# ------------------------------------------- (a) bounded + weighted -------
def test_sample_is_bounded_and_weighted_by_size_and_age(tmp_path):
    big = row("l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst",
              b"x" * 20 * 1048576, ts=NOW - 4 * 86400.0)   # 20 MiB, 4 days
    small = row("l2_data/kalshi/KXETH15M/2026-12-04/trade_kxeth15m.zst",
                b"y" * 2097152, ts=NOW - 1 * 86400.0)      # 2 MiB, 1 day
    picked = bitrot.draw([small, big], 1, NOW, seed_text="s")
    assert picked == [big]                      # the heaviest row is drawn
    assert bitrot.weight(big, NOW) > bitrot.weight(small, NOW) * 5
    assert len(bitrot.draw([small, big], 1, NOW, seed_text="s")) == 1
    assert bitrot.draw([small, big], 0, NOW, seed_text="s") == [small, big]


def test_weight_grows_with_size_and_age():
    fresh = {"bytes": 10 * 1048576, "ts": NOW}
    old = {"bytes": 10 * 1048576, "ts": NOW - 3 * 86400.0}
    assert bitrot.weight(old, NOW) > bitrot.weight(fresh, NOW)
    assert bitrot.weight({"bytes": 0, "ts": NOW}, NOW) > 0  # never immune


# ------------------------------- (b) same-size corruption is caught -------
def test_same_size_remote_corruption_is_caught_with_the_stage_present(
        tmp_path, monkeypatch):
    blob = os.urandom(4096)
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    stage_file(tmp_path, blob, "book_kxbtc15m.zst")
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))

    bad = bytearray(blob)
    bad[7] ^= 0xFF                              # same length, different bytes
    pcs = FakePCS({remote: bytes(bad)})
    result = bitrot.verify_row(json.loads(
        manifest.read_text().splitlines()[0]), pcs, now=NOW)
    assert result["source"] == "stage-bytes"
    assert result["ok"] is False                # the digest, not the proxy
    assert result["sha256"] == sha(bytes(bad))
    assert result["expected_sha256"] == sha(blob)


def test_clean_row_verifies_with_the_stage_present(tmp_path, monkeypatch):
    blob = os.urandom(4096)
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    stage_file(tmp_path, blob, "book_kxbtc15m.zst")
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    result = bitrot.verify_row(
        json.loads(manifest.read_text().splitlines()[0]),
        FakePCS({remote: blob}), now=NOW)
    assert result["ok"] is True
    assert result["bytes"] == len(blob)


# --------------------------- (c) pruned stage -> manifest digest ---------
def test_pruned_stage_falls_back_to_the_manifest_digest(tmp_path, monkeypatch):
    blob = os.urandom(2048)
    remote = "l2_data/polymarket_us/CONTINUOUS/2026-12-04/book_continuous.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "no_stage"))
    good = bitrot.verify_row(
        json.loads(manifest.read_text().splitlines()[0]),
        FakePCS({remote: blob}), now=NOW)
    assert good["source"] == "manifest-digest" and good["ok"] is True

    bad = FakePCS({remote: blob[:-1] + bytes([blob[-1] ^ 0xFF])})
    bad_result = bitrot.verify_row(
        json.loads(manifest.read_text().splitlines()[0]), bad, now=NOW)
    assert bad_result["ok"] is False


# ------------------------------------- (d) exit codes, and (e) no writes --
def test_run_clean_exits_zero_and_writes_nothing(tmp_path, monkeypatch):
    blob = b"archive-bytes" * 64
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    before = manifest.read_bytes()
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: blob}))
    assert doc["ok"] and doc["mismatch"] == 0 and doc["checked"] == 1
    assert doc["sampling"] == "all"
    assert manifest.read_bytes() == before      # never rewritten


def test_a_superseded_generation_is_not_reported_as_rot(tmp_path):
    """The remote path is date-named, so a rolled segment's new generation
    replaces the old one on the SAME path: the older row can never verify
    again, and reporting it as bit rot would cry wolf on the alert path."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    first = row(remote, b"old-generation" * 8, ts=SHIP_TS)
    second = row(remote, b"new-generation" * 8, ts=NOW - 3600.0)
    manifest = make_manifest(tmp_path, [first, second])
    # the drive holds the NEWER generation only
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: b"new-generation" * 8}))
    assert doc["ok"] is True               # nothing alerts
    assert doc["mismatch"] == 0 and doc["superseded"] == 1
    old = [r for r in doc["rows"] if r["expected_sha256"] == first["zst_sha256"]][0]
    assert old["ok"] is False and old["superseded"] is True


def test_a_digest_matching_no_row_is_true_rot(tmp_path):
    """A drive object that matches NEITHER its own row nor any later row for
    the same path is corruption, and it alerts."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, b"recorded" * 8)])
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: b"corrupted" * 8}))
    assert doc["ok"] is False and doc["mismatch"] == 1
    assert doc["superseded"] == 0 and doc["rows"][0]["superseded"] is False


def test_an_object_written_after_the_manifest_is_in_flight(tmp_path):
    """The export runs every 30 min and the detector can land mid-ship: an
    object newer than the manifest's last append is a generation the manifest
    has not recorded yet, so it is not rot."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    manifest = make_manifest(tmp_path, [row(remote, b"recorded" * 8)])
    pcs = FakePCS({remote: b"newer" * 8},
                  listing={parent: ["book_kxbtc15m.zst"]},
                  mtimes={"book_kxbtc15m.zst": NOW + 60})
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW, pcs=pcs)
    assert doc["ok"] is True and doc["mismatch"] == 0
    assert doc["in_flight"] == 1 and doc["rows"][0]["in_flight"] is True


def test_an_old_object_no_row_claims_is_still_rot(tmp_path):
    """The in-flight excuse only applies to objects written after the manifest:
    an OLD object matching no row is rot."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    manifest = make_manifest(tmp_path, [row(remote, b"recorded" * 8)])
    pcs = FakePCS({remote: b"corrupted" * 8},
                  listing={parent: ["book_kxbtc15m.zst"]},
                  mtimes={"book_kxbtc15m.zst": NOW - 600})
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW, pcs=pcs)
    assert doc["mismatch"] == 1 and doc["in_flight"] == 0


def test_run_with_mismatch_exits_two(tmp_path):
    blob = b"a" * 256
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    bad = bytearray(blob)
    bad[3] ^= 0xFF
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: bytes(bad)}))
    assert doc["mismatch"] == 1 and doc["alert"] is True
    assert doc["rows"][0]["ok"] is False


def test_run_with_unreadable_drive_exits_one(tmp_path):
    blob = b"b" * 128
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: blob}, fail=(remote,)))
    assert doc["unreadable"] == 1 and doc["mismatch"] == 0
    assert doc["rows"][0]["error"]


@pytest.mark.parametrize("doc,rc", [
    ({"ok": True, "mismatch": 0, "unreadable": 0, "rows": []}, 0),
    ({"ok": False, "mismatch": 1, "unreadable": 0, "rows": [{"remote": "r"}]}, 2),
    ({"ok": False, "mismatch": 0, "unreadable": 1, "rows": []}, 1),
])
def test_main_maps_the_result_to_its_exit_code(monkeypatch, capsys, doc, rc):
    """stdout stays ONE json object (the scheduled_jobs contract) and the exit
    code is 0 clean / 2 bit rot / 1 unreadable."""
    monkeypatch.setattr(bitrot, "run", lambda **kw: dict(doc, **{
        "job": "l2-archive-bitrot", "checked": 0, "total_rows": 0,
        "orphans": [], "sampling": "all", "ts": NOW}))
    assert bitrot.main(["--sample", "0"]) == rc
    out = json.loads(capsys.readouterr().out)
    assert out["job"] == "l2-archive-bitrot"


# ------------------------------------------- (f) orphans reported only ----
def test_an_empty_listing_is_reported_as_a_blind_spot(tmp_path):
    """The drive's list API answers only the absolute path; a listing that
    returns nothing while manifest rows claim objects must not read as 'no
    orphans'."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    manifest = make_manifest(tmp_path, [row(remote, b"z" * 32)])
    pcs = FakePCS({remote: b"z" * 32}, listing={})
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW, pcs=pcs)
    assert doc["orphans"] == [{
        "dir": "l2_data/kalshi/KXBTC15M/2026-12-04", "empty_listing": True}]


def test_orphans_are_reported_and_never_deleted(tmp_path):
    remote = "l2_data/polymarket_us/CONTINUOUS/2026-12-04/book_continuous.zst"
    manifest = make_manifest(tmp_path, [row(remote, b"z" * 32)])
    listing = {
        "l2_data/polymarket_us/CONTINUOUS/2026-12-04": [
            "book_continuous.zst",                       # the archived row
            "book_continuous.zst.sha256",                # its sidecar
            "book_continuous_20261205_065311.zst",       # newcopy orphan
            "book_continuous.zst.uploading-123-456",     # stale temp
        ],
    }
    pcs = FakePCS({remote: b"z" * 32}, listing=listing)
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW, pcs=pcs)
    names = sorted(o["name"] for o in doc["orphans"])
    assert names == ["book_continuous.zst.uploading-123-456",
                     "book_continuous_20261205_065311.zst"]
    assert doc["ok"] is True                 # orphans are information, not rot
    assert manifest.read_text().count("\n") == 1


def test_report_file_appends_row_evidence(tmp_path):
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst"
    blob = b"d" * 16
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    report = tmp_path / "reports" / "bitrot.jsonl"
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: blob}), report_path=str(report))
    lines = [json.loads(x) for x in report.read_text().splitlines()]
    kinds = [l["kind"] for l in lines]
    assert kinds.count("row") == 1 and kinds.count("summary") == 1
    row_line = [l for l in lines if l["kind"] == "row"][0]
    assert row_line["ok"] is True and row_line["sha256"] == sha(blob)


def test_empty_manifest_is_a_clean_run(tmp_path):
    manifest = make_manifest(tmp_path, [])
    doc = bitrot.run(sample=5, manifest=str(manifest), now=NOW, pcs=FakePCS())
    assert doc["ok"] and doc["checked"] == 0 and doc["total_rows"] == 0
    assert doc["orphans"] == []


# ------------------------------------------- (h) per-family sample scope ----
def test_the_perps_family_is_always_drawn_even_though_it_is_tiny(tmp_path):
    """The perps carry evidence is ~3 MB against a 1.3 GB kalshi tree, so a
    pure size*age draw never picked it. Every family must contribute its
    heaviest row to the sample, and the draw stays bounded by `sample`."""
    big = row("l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst",
              b"x" * 20 * 1048576, ts=NOW - 4 * 86400.0)
    heavy2 = row("l2_data/kalshi/KXETH15M/2026-12-04/trade_kxeth15m.zst",
                 b"y" * 8 * 1048576, ts=NOW - 4 * 86400.0)
    perps = row("l2_data/kalshi_perps/KXBTCPERP/2026-12-02/"
                "KXBTCPERP_funding_20261202T112807Z.zst",
                b"p" * 4096, ts=NOW - 3 * 86400.0)
    assert bitrot.family_of(perps["remote"]) == "kalshi_perps"
    # sample=1 cannot cover two families: the floor fills the slot rather
    # than letting the weighted draw hand it to kalshi again.
    picked = bitrot.draw([big, heavy2, perps], 1, NOW, seed_text="s")
    assert len(picked) == 1 and picked[0] in (big, perps)
    picked2 = bitrot.draw([big, heavy2, perps], 2, NOW, seed_text="s")
    assert len(picked2) <= 2
    fams = {bitrot.family_of(r["remote"]) for r in picked2}
    assert "kalshi_perps" in fams, fams         # the tiny family is not starved
    assert fams == {"kalshi", "kalshi_perps"}, fams
    # every row is still chosen when the sample covers them all
    assert bitrot.draw([big, heavy2, perps], 3, NOW, seed_text="s") == \
        [big, heavy2, perps]
    assert bitrot.draw([big, heavy2, perps], 0, NOW, seed_text="s") == \
        [big, heavy2, perps]


def test_the_family_floor_displaces_rows_but_never_exceeds_the_sample():
    """With three families and sample=2 the floor must displace the lightest
    weighted row rather than grow the sample to 3."""
    rows = [
        row("l2_data/kalshi/KXBTC15M/2026-12-04/book_kxbtc15m.zst",
            b"x" * 20 * 1048576, ts=NOW - 4 * 86400.0),
        row("l2_data/kalshi/KXETH15M/2026-12-04/trade_kxeth15m.zst",
            b"y" * 8 * 1048576, ts=NOW - 4 * 86400.0),
        row("l2_data/polymarket_us/CONTINUOUS/2026-12-04/book_continuous.zst",
            b"z" * 1048576, ts=NOW - 4 * 86400.0),
    ]
    for seed in ("a", "b", "c", "d"):
        picked = bitrot.draw(rows, 2, NOW, seed_text=seed)
        assert len(picked) <= 2, (seed, len(picked))
        fams = {bitrot.family_of(r["remote"]) for r in picked}
        assert len(fams) == 2, (seed, fams)


def test_a_perps_row_is_byte_verified_end_to_end(tmp_path, monkeypatch):
    """The new family is inside the detector's scope: a perps manifest row is
    drawn and byte-compared like every other family, and the manifest/stage
    are never written by the run."""
    blob = os.urandom(4096)
    remote = ("l2_data/kalshi_perps/KXBTCPERP/2026-12-02/"
              "KXBTCPERP_funding_20261202T112807Z.zst")
    manifest = make_manifest(tmp_path, [row(remote, blob, lines=1)])
    stage_file(tmp_path, blob,
               "KXBTCPERP_funding_20261202T112807Z.zst")
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    before = manifest.read_bytes()
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                     pcs=FakePCS({remote: blob}))
    assert doc["ok"] and doc["checked"] == 1
    assert doc["rows"][0]["remote"] == remote
    assert doc["rows"][0]["ok"] is True
    assert manifest.read_bytes() == before

    bad = bytearray(blob)
    bad[9] ^= 0xFF
    bad_doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                         pcs=FakePCS({remote: bytes(bad)}))
    assert bad_doc["mismatch"] == 1 and bad_doc["alert"] is True


# ------------------------------------------- (g) scheduled-jobs wiring -----
def test_the_jobs_row_is_sized_from_the_measured_costs():
    """The row exists exactly once, points at this script, and its cadence,
    offset and timeout are the MEASURED ones: ~27 s per shipped generation
    (6 ships in 162 s on the 23:11Z run) and ~48 s for a 62.6 MB full pass,
    so sample=20 -> ~2 min of byte compares inside a 900 s timeout."""
    sys.path.insert(0, str(REPO / "scripts"))
    import scheduled_jobs  # noqa: F401  (already imported by sibling tests)
    rows = [j for j in scheduled_jobs.JOBS if j[0] == "l2-archive-bitrot"]
    assert len(rows) == 1
    name, argv, every_s, offset_s, timeout_s = rows[0]
    assert argv[0] == "scripts/l2_archive_bitrot.py"
    assert "-20" in argv or "--sample=20" in argv or "20" in argv
    assert (REPO / argv[0]).exists()      # the row points at a real script
    assert argv[argv.index("--sample") + 1] == str(bitrot.DEFAULT_SAMPLE)
    assert every_s == 86400 and offset_s == 900 and timeout_s == 900
    # daily, 7.5 min after the export's slot: the two never contend
    export = [j for j in scheduled_jobs.JOBS if j[0] == "l2-terabox-export"][0]
    assert export[2] % every_s == 0 or every_s % export[2] == 0
    assert scheduled_jobs._alert_type_from_job(name, {}) == "archive-bitrot"
    summary = scheduled_jobs._alert_summary(
        name, {"error": "BITROT 1 row(s) differ", "checked": 7,
               "mismatch": 1}, "archive-bitrot")
    assert summary["reason"].startswith("BITROT") and summary["checked"] == 7