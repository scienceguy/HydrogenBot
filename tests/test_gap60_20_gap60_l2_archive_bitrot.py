"""GAP60-20: scripts/l2_archive_bitrot.py -- focused unit tests.

Contract (from the module source):
- family_of(remote) is the second slash component of the archive path
  ("l2_data/<family>/..." -> family), or the whole path when there is no slash.
- read_manifest returns every row with a non-empty "remote", skipping blank
  lines, malformed JSON, non-dict lines and rows without a remote; a missing
  manifest is [].
- weight(row, now) = max(bytes/1 MiB, 0.001) * max(1, days since ts); a row
  missing either field still gets one draw's worth, never zero.
- draw(rows, sample, now, seed_text) is a seeded Efraimidis-Spirakis weighted
  sample without replacement; sample <= 0 or >= len(rows) checks everything;
  each family's heaviest row is a floor that displaces the lightest weighted
  picks, and the total never exceeds sample.
- verify_row prefers the stage file (stage-bytes: the REMOTE digest and the
  byte count must equal the manifest's) and falls back to hashing the
  downloaded stream (manifest-digest); drive errors are captured in "error",
  not raised. age_days/weight are rounded to 3 decimals.
- index_remote indexes basenames (plus .sha256 sidecars) and reports unknown
  objects and empty listings/list errors as orphans, never touching them.
- run() reports a row as superseded when its computed digest matches ANY
  manifest row for the same path, and in_flight when the drive's server_mtime
  is newer than the manifest; only a digest matching no row for that path is
  rot. exit 0 clean / 2 rot / 1 unreadable. Nothing is deleted, rewritten or
  re-uploaded.

GAPS characterised, not asserted as passing:
1. A MISSING manifest: read_manifest returns [] (tolerant), but run() opens
   the manifest unconditionally for its sha, so the `if os.path.exists` guard
   is dead and run()/main() raise FileNotFoundError instead of reporting
   manifest_sha256_16 == "absent" / clean exit 0 (the docstring claims the
   latter). Pinned as-is in test_run_missing_manifest_raises_file_not_found_gap;
   the fix is to move the existence check onto the open itself.
2. The LIVE manifest mixes schemas: 348 rows carry only size/snap_bytes/status
   (no zst_sha256/bytes) and 314 more carry bytes but no zst_sha256, while
   this script reads only zst_sha256/bytes. Those rows compare None against a
   real digest and are flagged rot (exit 2). See test_a_size_only_manifest_row
   _is_false_rot_gap and the docstring in the script.
3. When the number of families exceeds --sample, the result is the
   alphabetically first families NOT in the weighted top-sample, so the
   heaviest family can be dropped (test_draw_families_beyond_sample_
   truncates_by_family_name: with the pinned seed the top-2 are fam_a/fam_d,
   the floors fam_b/fam_c are kept, and fam_d is dropped). index_remote also
   puts every listing entry - including the orphan - in by_name while listing
   it in orphans (see test_index_remote_normalises_basenames_...).
4. The stage-bytes ok gate ignores local_sha256 (the manifest digest is the
   archive's claim, so that is intended); the test pins it.
5. The in_flight computation SKIPS ok/error rows (l2_archive_bitrot.py:307-309
   `if res.get("ok") or res.get("error"): continue`), so an OK row with a
   newer server_mtime is NOT tallied as in_flight. The earlier draft's claim
   that OK rows enter the in_flight tally is FALSE; corrected in
   test_an_ok_row_with_a_newer_mtime_is_not_counted_in_flight.

DRY only: the drive is a fake PCS object; no network, cookies or live tape.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "l2_archive_bitrot.py"

SPEC = importlib.util.spec_from_file_location("l2_archive_bitrot_gap60_20", SCRIPT)
bitrot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bitrot)

NOW = 1796430000.0            # 2026-12-05T00:20:00Z, a fixed point
MIB = 1048576
OLD = NOW - 2 * 86400.0       # shipped two days ago -> age weight 2.0


def sha(b):
    return hashlib.sha256(b).hexdigest()


def row(remote, blob, ts=OLD, **extra):
    r = {"remote": remote, "zst_sha256": sha(blob), "bytes": len(blob),
         "ts": ts}
    r.update(extra)
    return r


def make_manifest(tmp_path, rows, name="manifest.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.utime(p, (NOW, NOW))          # pin mtime so in-flight rules are fixed
    return p


class FakePCS:
    """A drive: remote path -> bytes, plus the listing the lister needs."""

    def __init__(self, files=None, listings=None, mtimes=None, fail=None):
        self.files = dict(files or {})
        self.listings = dict(listings or {})
        self.mtimes = dict(mtimes or {})
        self.fail = set(fail or ())
        self.verify_calls = []
        self.download_calls = []
        self.list_calls = []

    def _entry(self, name):
        return {"path": name, "size": len(self.files.get(name, b"")),
                "server_mtime": self.mtimes.get(name, 0)}

    def verify_remote(self, remote, local, **kw):
        self.verify_calls.append((remote, local))
        if remote in self.fail:
            raise RuntimeError("drive down")
        data = self.files.get(remote)
        if data is None:
            return {"ok": False, "remote_sha256": None, "bytes": 0,
                    "local_sha256": None}
        local = Path(local).read_bytes() if os.path.exists(local) else None
        return {"ok": local == data,
                "local_sha256": sha(local) if local is not None else None,
                "remote_sha256": sha(data),
                "bytes": len(data)}

    def download_bytes(self, remote, **kw):
        self.download_calls.append(remote)
        if remote in self.fail:
            raise RuntimeError("drive down")
        data = self.files.get(remote, b"")
        for i in range(0, len(data), 7):
            yield data[i:i + 7]

    def list_parent(self, parent):
        self.list_calls.append(parent)
        if parent in self.fail:
            raise RuntimeError("list failed")
        return [self._entry(n) if isinstance(n, str) else n
                for n in self.listings.get(parent, [])]


def stage(tmp_path, remote, blob):
    d = tmp_path / "stage"
    d.mkdir(exist_ok=True)
    p = d / os.path.basename(remote)
    p.write_bytes(blob)
    return d


# ------------------------------------------------------------- manifest parsing

def test_read_manifest_skips_malformed_blank_and_non_rows(tmp_path):
    manifest = tmp_path / "m.jsonl"
    lines = [
        json.dumps(row("l2_data/kalshi/A/2026-12-04/a.zst", b"aaa")),
        "",
        "{not json",
        "[1, 2, 3]",
        '"just a string"',
        json.dumps({"status": "uploading"}),
        json.dumps({"remote": ""}),
        json.dumps(row("l2_data/polymarket_us/B/2026-12-04/b.zst", b"bbb")),
    ]
    manifest.write_text("\n".join(lines) + "\n")
    got = bitrot.read_manifest(str(manifest))
    assert [r["remote"] for r in got] == [
        "l2_data/kalshi/A/2026-12-04/a.zst",
        "l2_data/polymarket_us/B/2026-12-04/b.zst",
    ]


def test_read_manifest_missing_file_is_empty(tmp_path):
    assert bitrot.read_manifest(str(tmp_path / "absent.jsonl")) == []


def test_family_of_is_the_second_path_component():
    assert (bitrot.family_of(
        "l2_data/kalshi/KXBTC15M/2026-12-04/a.zst") == "kalshi")
    assert (bitrot.family_of(
        "l2_data/polymarket_us/CONTINUOUS/2026-12-04/a.zst")
        == "polymarket_us")
    assert (bitrot.family_of(
        "l2_data/kalshi_perps/BTC/2026-12-04/a.zst") == "kalshi_perps")
    assert bitrot.family_of("bare.zst") == "bare.zst"   # no slash -> whole path


def test_weight_is_size_times_age_with_floors():
    three_days = NOW - 3 * 86400.0
    assert bitrot.weight({"bytes": MIB, "ts": three_days}, NOW) == pytest.approx(3.0)
    # sub-KiB rows get the 0.001 MiB floor, not zero
    assert bitrot.weight({"bytes": 1000, "ts": three_days}, NOW) == pytest.approx(0.003)
    # a row with no ts still gets one draw's worth (age 1 day)
    assert bitrot.weight({"bytes": 2 * MIB}, NOW) == pytest.approx(2.0)
    # unparseable size -> floor, unparseable ts -> age 1 day
    assert bitrot.weight({"bytes": "abc", "ts": NOW - 5 * 86400.0},
                         NOW) == pytest.approx(0.005)
    assert bitrot.weight({"bytes": MIB, "ts": "not-a-ts"}, NOW) == pytest.approx(1.0)
    # a future ts is not negative age
    assert bitrot.weight({"bytes": 2 * MIB, "ts": NOW + 100 * 86400.0},
                         NOW) == pytest.approx(2.0)
    # missing bytes entirely
    assert bitrot.weight({"ts": three_days}, NOW) == pytest.approx(0.003)


# ------------------------------------------------------------------- sampling

def test_draw_is_deterministic_in_its_seed_and_sensitive_to_it():
    rows = []
    for fam in range(5):
        for i in range(40):
            rows.append(row("l2_data/kalshi/F%02d/%03d.a.zst" % (fam, i),
                            b"x" * (1000 + 100000 * (i % 7)),
                            ts=NOW - (i % 50) * 86400.0))
    a = bitrot.draw(rows, 80, NOW, seed_text="manifest-a")
    b = bitrot.draw(rows, 80, NOW, seed_text="manifest-a")
    assert a == b                       # same seed -> same draw, same order
    assert len(a) == 80
    assert len({r["remote"] for r in a}) == 80
    assert all(any(r["remote"] == x["remote"] for x in rows) for r in a)
    other = {r["remote"] for r in bitrot.draw(rows, 80, NOW, seed_text="manifest-b")}
    assert other != {r["remote"] for r in a}


def test_draw_zero_or_full_sample_checks_everything_in_order():
    rows = [row("l2_data/kalshi/F/%03d/a.zst" % i, b"x" * (i + 1))
            for i in range(10)]
    assert bitrot.draw(rows, 0, NOW) == rows
    assert bitrot.draw(rows, 10, NOW) == rows
    assert bitrot.draw(rows, 11, NOW) == rows
    assert bitrot.draw([], 5, NOW) == []


def test_draw_family_floor_displaces_but_never_exceeds_the_sample():
    # 100 heavy rows in family fam_a (weight 200 each) vs ONE 30 MiB row in
    # family fam_b (weight 60): sample 2 must still include fam_b's heaviest,
    # displacing an fam_a row, and must not exceed 2.
    rows = [row("l2_data/fam_a/t%03d.zst" % i, b"a" * (100 * MIB), ts=OLD)
            for i in range(100)]
    rows.append(row("l2_data/fam_b/heavy.zst", b"b" * (30 * MIB), ts=OLD))
    chosen = bitrot.draw(rows, 2, NOW, seed_text="s")
    assert len(chosen) == 2
    assert len({r["remote"] for r in chosen}) == 2
    assert any(r["remote"].endswith("/fam_b/heavy.zst") for r in chosen)
    assert sum(1 for r in chosen if r["remote"].startswith(
        "l2_data/fam_a/")) == 1


def test_draw_families_beyond_sample_truncates_by_family_name():
    # 4 families, sample 2. The floor set is the families missing from the
    # weighted top-2 (one heaviest per family, minus those already drawn).
    # With this seed the weighted top-2 are fam_a and fam_d, so the floors
    # are fam_b/fam_c and chosen[:2] keeps the alphabetically first floors -
    # the heaviest row (fam_d, weight 20) is dropped for lighter families.
    rows = [row("l2_data/fam_%s/h.zst" % fam, b"y" * (MIB * (i + 1)),
                ts=NOW - 5 * 86400.0)
            for i, fam in enumerate("abcd")]
    chosen = bitrot.draw(rows, 2, NOW, seed_text="s")
    assert len(chosen) == 2
    assert [r["remote"] for r in chosen] == [
        "l2_data/fam_b/h.zst", "l2_data/fam_c/h.zst"]
    assert all(not r["remote"].endswith("/fam_d/h.zst") for r in chosen)


# ---------------------------------------------------------------- verify_row

def test_verify_row_stage_present_reports_remote_digest_and_age_weight(
        tmp_path, monkeypatch):
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    blob = b"a" * (2 * MIB)
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/a.zst"
    stage(tmp_path, remote, blob)
    out = bitrot.verify_row(row(remote, blob, ts=NOW - 100000.0),
                           FakePCS({remote: blob}), now=NOW)
    assert out["ok"] is True
    assert out["source"] == "stage-bytes"
    assert out["sha256"] == sha(blob)       # the REMOTE digest, not the proxy
    assert out["bytes"] == len(blob)
    assert out["expected_sha256"] == sha(blob)
    assert out["expected_bytes"] == len(blob)
    assert out["age_days"] == round(100000.0 / 86400.0, 3)
    assert out["weight"] == round(
        max(len(blob) / MIB, 0.001) * (100000.0 / 86400.0), 3)


def test_verify_row_manifest_digest_mismatch_is_caught_when_stage_and_agree(
        tmp_path, monkeypatch):
    """The stage and the drive agree, but the manifest digest is wrong: the
    archive's claim is the manifest digest, so the row is rot, not clean."""
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    blob = b"recorded" * 16
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/b.zst"
    stage(tmp_path, remote, blob)
    bad = dict(row(remote, blob))
    bad["zst_sha256"] = sha(b"typo-digest")
    out = bitrot.verify_row(bad, FakePCS({remote: blob}), now=NOW)
    assert out["ok"] is False
    assert "error" not in out              # a mismatch, not an unreadable drive
    assert out["source"] == "stage-bytes"
    assert out["sha256"] == sha(blob)      # reports what the drive served
    assert out["expected_sha256"] == sha(b"typo-digest")


def test_verify_row_pruned_stage_hashes_the_downloaded_stream(tmp_path, monkeypatch):
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    blob = b"pruned" * 64
    remote = "l2_data/polymarket_us/C/2026-12-04/c.zst"
    pcs = FakePCS({remote: blob})
    out = bitrot.verify_row(row(remote, blob), pcs, now=NOW)
    assert out["ok"] is True
    assert out["source"] == "manifest-digest"
    assert out["sha256"] == sha(blob)
    assert out["bytes"] == len(blob)
    assert pcs.download_calls == [remote]
    assert pcs.verify_calls == []          # no stage file -> no verify_remote


def test_verify_row_downloaded_stream_corruption_is_a_mismatch_not_an_error(
        tmp_path, monkeypatch):
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    remote = "l2_data/kalshi_perps/BTC/2026-12-04/p.zst"
    recorded = b"recorded-bytes" * 8
    drive_blob = b"corrupted-bytes" * 8    # same length, different bytes
    out = bitrot.verify_row(row(remote, recorded),
                           FakePCS({remote: drive_blob}), now=NOW)
    assert out["ok"] is False
    assert "error" not in out
    assert out["source"] == "manifest-digest"
    assert out["sha256"] == sha(drive_blob)
    assert out["bytes"] == len(drive_blob)


def test_verify_row_captures_a_drive_error_and_truncates_it(tmp_path, monkeypatch):
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    remote = "l2_data/kalshi/D/2026-12-04/d.zst"

    class BoomPCS(FakePCS):
        def download_bytes(self, remote_, **kw):
            self.download_calls.append(remote_)
            raise RuntimeError("x" * 500)

    out = bitrot.verify_row(row(remote, b"z" * 8), BoomPCS({remote: b"z" * 8}),
                           now=NOW)
    assert out["ok"] is False
    assert out["error"] == "RuntimeError: " + "x" * 200
    assert len(out["error"]) == len("RuntimeError: ") + 200   # truncated
    assert "source" not in out


def test_verify_row_missing_ts_is_age_zero_and_weight_size_only(
        tmp_path, monkeypatch):
    monkeypatch.setattr(bitrot, "STAGE_ROOT", str(tmp_path / "stage"))
    blob = b"e" * 1000
    remote = "l2_data/kalshi/E/2026-12-04/e.zst"
    r = {"remote": remote, "zst_sha256": sha(blob), "bytes": len(blob)}
    out = bitrot.verify_row(r, FakePCS({remote: blob}), now=NOW)
    assert out["age_days"] == 0.0
    assert out["weight"] == round(len(blob) / MIB, 3)


# ---------------------------------------------------------------- index_remote

def test_index_remote_normalises_basenames_and_flags_only_unknown_objects():
    rows = [
        {"remote": "p1/sub/a.zst", "zst_sha256": "a", "bytes": 1, "ts": NOW},
        {"remote": "p1/sub/b.zst", "zst_sha256": "b", "bytes": 1, "ts": NOW},
    ]
    listing = {"p1/sub": [
        {"path": "p1/sub/nested/dir/a.zst", "size": 1},   # full path
        {"path": "b.zst", "size": 1},
        {"path": "b.zst.sha256", "size": 0},             # sidecar, known
        {"path": "orphan.zst", "size": 42},
    ]}
    by_name, orphans = bitrot.index_remote(rows, FakePCS(listings=listing))
    # every listing entry is indexed by basename - the sidecar and even the
    # orphan land in by_name; orphans are reported separately, never removed
    assert set(by_name) == {"a.zst", "b.zst", "b.zst.sha256", "orphan.zst"}
    assert by_name["a.zst"]["path"] == "p1/sub/nested/dir/a.zst"
    assert by_name["a.zst"]["size"] == 1
    assert by_name["b.zst.sha256"]["size"] == 0
    assert by_name["orphan.zst"]["size"] == 42
    assert orphans == [{"dir": "p1/sub", "name": "orphan.zst", "bytes": 42}]


def test_index_remote_reports_empty_listings_and_list_errors_as_orphans():
    rows = [
        {"remote": "p1/a.zst", "zst_sha256": "a", "bytes": 1, "ts": NOW},
        {"remote": "p2/b.zst", "zst_sha256": "b", "bytes": 1, "ts": NOW},
    ]
    by_name, orphans = bitrot.index_remote(
        rows, FakePCS(listings={"p1": []}, fail={"p2"}))
    assert by_name == {}
    assert {"dir": "p1", "empty_listing": True} in orphans
    assert any(o.get("dir") == "p2" and o.get("error") == "list failed"
               for o in orphans)


# ------------------------------------------------------------------------ run

def test_run_missing_manifest_raises_file_not_found_gap(tmp_path):
    """GAP: run() means to report a missing manifest as
    manifest_sha256_16 == "absent" (the conditional is in the right place)
    but the `with open(manifest, "rb")` is unconditional, so the digest
    expression raises FileNotFoundError before the conditional is used.
    read_manifest alone is tolerant ([]), but run()/main() are not: a deleted
    manifest is an uncaught traceback, not the clean exit 0 the docstring
    claims. Pinned as-is; the fix is to guard the open itself."""
    absent = tmp_path / "absent.jsonl"
    assert bitrot.read_manifest(str(absent)) == []     # the tolerant half
    pcs = FakePCS()
    with pytest.raises(FileNotFoundError):
        bitrot.run(sample=5, manifest=str(absent), now=NOW, pcs=pcs)
    with pytest.raises(FileNotFoundError):
        bitrot.main(["--sample", "0", "--manifest", str(absent),
                     "--report", "-"])
    assert pcs.list_calls == []            # the drive is never asked


def test_a_size_only_manifest_row_is_false_rot_gap(tmp_path):
    """LIVE SCHEMA GAP: the shipped manifest.jsonl has 348 rows with only
    size/snap_bytes/status and 314 more with bytes but no zst_sha256, while
    this script reads only zst_sha256/bytes. A size-only row compares None
    against the real digest and is flagged rot (exit 2)."""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/s.zst"
    blob = b"size-only-row" * 4
    legacy = {"remote": remote, "size": len(blob), "snap_bytes": len(blob),
              "status": "uploading", "ts": OLD}
    manifest = make_manifest(tmp_path, [legacy])
    stage(tmp_path, remote, blob)
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                    pcs=FakePCS({remote: blob}))
    assert doc["ok"] is False and doc["mismatch"] == 1
    assert doc["rows"][0]["expected_sha256"] is None
    assert doc["rows"][0]["expected_bytes"] is None
    assert doc["rows"][0]["ok"] is False


def test_run_superseded_row_is_not_rot_even_though_the_digest_mismatches(
        tmp_path):
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/s.zst"
    old = row(remote, b"old-generation" * 8, ts=OLD)
    new = row(remote, b"new-generation" * 8, ts=NOW - 3600.0)
    manifest = make_manifest(tmp_path, [old, new])
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    # an empty listing: no entry, so in_flight is False for both rows; the
    # OLD row's computed digest matches the NEW row's digest -> superseded.
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                    pcs=FakePCS({remote: b"new-generation" * 8},
                                listings={parent: []}),
                    )
    old_row = [r for r in doc["rows"]
               if r["expected_sha256"] == old["zst_sha256"]][0]
    assert old_row["ok"] is False
    assert old_row["superseded"] is True
    assert old_row["in_flight"] is False
    assert doc["ok"] is True and doc["mismatch"] == 0
    assert doc["superseded"] == 1


def test_an_ok_row_with_a_newer_mtime_is_not_counted_in_flight(tmp_path):
    """The in_flight computation SKIPS ok/error rows (l2_archive_bitrot.py:307-309
    `if res.get("ok") or res.get("error"): continue`), so a row that verifies
    cleanly but has a newer server_mtime stays ok and is NOT tallied as
    in_flight. (The draft's opposite claim was false; corrected here.)"""
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/f.zst"
    blob = b"clean-but-new" * 8
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                    pcs=FakePCS({remote: blob},
                                listings={parent: [os.path.basename(remote)]},
                                mtimes={os.path.basename(remote): NOW + 60}))
    assert doc["ok"] is True and doc["mismatch"] == 0
    assert doc["in_flight"] == 0
    assert doc["rows"][0]["ok"] is True
    assert "in_flight" not in doc["rows"][0]   # ok rows skipped before in_flight


def test_run_clean_writes_a_report_with_row_and_summary_lines(tmp_path):
    remote = "l2_data/kalshi/KXBTC15M/2026-12-04/g.zst"
    blob = b"report-me" * 8
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    pcs = FakePCS({remote: blob},
                  listings={parent: [os.path.basename(remote)]},
                  mtimes={os.path.basename(remote): NOW - 600})
    report = tmp_path / "nested" / "deeper" / "bitrot.jsonl"
    doc = bitrot.run(sample=0, manifest=str(manifest), now=NOW,
                    pcs=pcs, report_path=str(report))
    assert doc["ok"] is True
    lines = [json.loads(x) for x in report.read_text().splitlines()]
    assert [l["kind"] for l in lines] == ["row", "summary"]
    summary = lines[1]
    assert set(summary) == {"kind", "checked", "mismatch", "superseded",
                           "in_flight", "unreadable", "ts"}
    row_line = lines[0]
    for key in ("remote", "expected_sha256", "expected_bytes", "age_days",
                "weight", "source", "sha256", "bytes", "ok"):
        assert key in row_line
    assert row_line["ok"] is True and row_line["sha256"] == sha(blob)


# --------------------------------------------------------------- main / CLI

def test_main_mixed_tags_on_stderr_and_zero_exit(tmp_path, capsys,
                                                    monkeypatch):
    ok_remote = "l2_data/kalshi/KXBTC15M/2026-12-04/ok.zst"
    sup_remote = "l2_data/kalshi/KXBTC15M/2026-12-04/sup.zst"
    inf_remote = "l2_data/kalshi/KXBTC15M/2026-12-04/inf.zst"
    ok_blob = b"ok-bytes" * 8
    sup_new = b"sup-new" * 8
    inf_recorded = b"inf-recorded" * 8
    inf_live = b"inf-live" * 8
    rows = [
        row(ok_remote, ok_blob),
        row(sup_remote, b"sup-old" * 8, ts=OLD),
        row(sup_remote, sup_new, ts=NOW - 3600.0),
        row(inf_remote, inf_recorded, ts=OLD),   # live blob differs: not ok
    ]
    manifest = make_manifest(tmp_path, rows)
    parent = "l2_data/kalshi/KXBTC15M/2026-12-04"
    pcs = FakePCS(
        {ok_remote: ok_blob, sup_remote: sup_new, inf_remote: inf_live},
        listings={parent: ["ok.zst", "sup.zst", "inf.zst",
                          "stray_orphan.zst"]},
        mtimes={"ok.zst": NOW - 600, "sup.zst": NOW - 600,
                "inf.zst": NOW + 60},
    )
    monkeypatch.setattr(bitrot, "load_drive", lambda: pcs)
    rc = bitrot.main(["--sample", "0", "--manifest", str(manifest),
                      "--report", "-"])
    captured = capsys.readouterr()
    err = captured.err
    assert rc == 0                       # nothing is rot: ok + superseded + inflight
    assert "OK   " + ok_remote in err
    assert "SUPER " + sup_remote in err
    assert "INFLT " + inf_remote in err
    assert "ORPHAN " + parent + "/stray_orphan.zst bytes=" in err
    doc = json.loads(captured.out)
    assert doc["ok"] is True and doc["mismatch"] == 0
    assert doc["superseded"] == 1 and doc["in_flight"] == 1
    assert [o["name"] for o in doc["orphans"]] == ["stray_orphan.zst"]


def test_main_writes_an_explicit_report_and_prints_one_json_object(
        tmp_path, capsys, monkeypatch):
    remote = "l2_data/kalshi_perps/BTC/2026-12-04/h.zst"
    blob = b"main-report" * 8
    manifest = make_manifest(tmp_path, [row(remote, blob)])
    parent = "l2_data/kalshi_perps/BTC/2026-12-04"
    pcs = FakePCS({remote: blob},
                  listings={parent: [os.path.basename(remote)]},
                  mtimes={os.path.basename(remote): NOW - 600})
    monkeypatch.setattr(bitrot, "load_drive", lambda: pcs)
    report = tmp_path / "out" / "r.jsonl"
    rc = bitrot.main(["--sample", "0", "--manifest", str(manifest),
                      "--report", str(report)])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1           # stdout stays ONE json object
    doc = json.loads(out)
    assert doc["job"] == "l2-archive-bitrot" and doc["checked"] == 1
    lines = [json.loads(x) for x in report.read_text().splitlines()]
    assert [l["kind"] for l in lines] == ["row", "summary"]
    assert report.parent.is_dir()


# ------------------------------------------------------------------- Drive adapter

def test_drive_adapter_resolves_the_token_once_and_passes_it_through():
    calls = []

    class FakeUploadModule:
        def load_cookie(self):
            calls.append("load_cookie")
            return "COOKIE"

        def extract_js_token(self, cookie):
            calls.append(("extract", cookie))
            return "TOKEN"

        def verify_remote(self, remote, local, cookie=None, js_token=None):
            calls.append(("verify", remote, local, cookie, js_token))
            return {"ok": True, "remote_sha256": "x", "bytes": 1}

        def download_bytes(self, remote, cookie=None, js_token=None):
            calls.append(("download", remote, cookie, js_token))
            yield b"abc"

        def _list_parent(self, parent, cookie, js_token):
            calls.append(("list", parent, cookie, js_token))
            return [{"path": parent + "/x.zst", "size": 1, "server_mtime": 0}]

    d = bitrot.Drive(FakeUploadModule())
    assert d._auth() == ("COOKIE", "TOKEN")
    assert d._auth() == ("COOKIE", "TOKEN")     # cached, not re-resolved
    assert calls.count("load_cookie") == 1
    assert calls.count(("extract", "COOKIE")) == 1
    assert d.verify_remote("r", "l") == {"ok": True, "remote_sha256": "x",
                                        "bytes": 1}
    assert ("verify", "r", "l", "COOKIE", "TOKEN") in calls
    assert b"".join(d.download_bytes("r")) == b"abc"
    assert ("download", "r", "COOKIE", "TOKEN") in calls
    assert d.list_parent("rel/path") == [
        {"path": "/rel/path/x.zst", "size": 1, "server_mtime": 0}]
    assert ("list", "/rel/path", "COOKIE", "TOKEN") in calls
    assert d.list_parent("/abs/path") is not None
    assert ("list", "/abs/path", "COOKIE", "TOKEN") in calls