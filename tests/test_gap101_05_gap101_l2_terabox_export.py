"""Unit tests for scripts/l2_terabox_export.py (DRY, pure/mocked fixtures).

Covers the public surface named in GAP101-05 - segment_series, ExportError,
sha256_and_lines, sha256_file, sha256_and_lines_zst, remote_path_for - plus
the manifest/dedupe helpers they compose with (is_mutating, content_addressed_path,
is_archived, archived_names, stale_uploading_rows, local_delete_refusals) and
the shipping/discovery/reporting layer (ship, discover, any_zst_under_tree,
_ticker_from_segment, main), because a test of the six symbols alone would not
notice that ship deletes the wrong bytes.

Fixtures are tmp_path files and fake Terabox PCS clients injected into
sys.modules. No network, no keys, no services, no production edits. zstd is
used only through the module's own subprocess calls (it is the module's only
external dependency); those tests skip if the binary is absent.

Pinned observed behavior (asserted as-is, not waived, not fixed - audit scope):
  * FINDING A (defect, latent): ship() on a RAW .jsonl always records
    'local_delete_skipped' with reason 'local changed since upload' and keeps
    the local, because the post-upload re-hash compares the RAW sha256 to the
    COMPRESSED .zst sha256. The verified row and sidecar are correct; only the
    delete guard's operand is wrong. The real manifest has zero raw rows (all
    338 verified / 314 local_deleted / 22 skipped / 2 failed rows are .zst
    roll-generation inputs), so the raw path is latent: it fires for a direct
    ship(raw) or a TERABOX_SHIP_LIVE_SNAPSHOTS opt-in pass. For a .zst input
    local_path == zst, so the guard compares like with like and deletes (314
    real local_deleted rows).
  * FINDING B (docstring/code mismatch): discover() INCLUDES a .zst that has a
    verified row at a different size in its result and ships it
    content-addressed, while the docstring says such paths are "skipped and
    counted". The test pins the code.
  * FINDING C (testability/design): content_addressed_path/is_mutating resolve
    the manifest from the module global MANIFEST (content_addressed_path has no
    manifest parameter), so a caller/test must patch the global to inject one.
  * dry-run pre-fidelity: ship(dry=True) content-addresses a mutating .zst but
    returns the PLAIN name for a mutating raw (it hashes .zst names only in
    dry mode); the real ship would content-address the raw.
  * segment_series is case-sensitive about ".zst" and about generation digits:
    "X.ZST", ".abc.zst" and ".-1.zst" are not segments, while
    "l2_x.jsonl.zst" (a pre-convention orphan, retention adopts it as .0.zst)
    IS, and "l2_x.pre_intfix.zst" is not.
  * remote_path_for does NOT content-address; ship() applies S-8 separately.
  * The stage dir is skipped by discover()/any_zst_under_tree() only when it is
    inside the walked root (both compare against STAGE_ROOT).

ship()/archived_names() bind their default arguments at import time (the
is_mutating docstring's call-time resolution applies to its manifest parameter,
not to those two), so the l2 fixture resets them to tmp_path.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TOOL = ROOT / "scripts" / "l2_terabox_export.py"
ZSTD = shutil.which("zstd")
FIXED_MTIME = 1790856000  # 2026-10-01T12:00:00Z, so date segments are stable


def _load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("l2_terabox_export_gap101_05", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = _load_tool()

needs_zstd = pytest.mark.skipif(ZSTD is None, reason="zstd binary required")


# ---------------------------------------------------------------- helpers


def make_zst(path, data: bytes) -> str:
    """Create a real .zst (the module verifies compressed streams with zstd)."""
    raw = Path(str(path) + ".raw")
    raw.write_bytes(data)
    subprocess.run([ZSTD, "-q", "-f", "-o", str(path), str(raw)], check=True)
    raw.unlink()
    return str(path)


def fake_pcs(monkeypatch, verify=None, mutate_local=None):
    """Install a fake terabox_pcs_upload in sys.modules; return the call log."""
    calls = []

    def upload_file(src, dst):
        calls.append((os.path.basename(src), dst))
        if mutate_local is not None:
            mutate_local(src)

    def verify_remote(remote, local):
        if verify is not None:
            return verify(remote, local)
        return {"ok": True, "bytes": os.path.getsize(local),
                "remote_sha256": m.sha256_file(local)}

    monkeypatch.setitem(
        sys.modules, "terabox_pcs_upload",
        type("FakePcs", (), {"upload_file": staticmethod(upload_file),
                             "verify_remote": staticmethod(verify_remote)}))
    return calls


def real_run(argv, dry=False):
    """The module's _run contract: (rc, stdout+stderr)."""
    proc = subprocess.run(argv, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


class _Env:
    """Mutable handle over the tmp_path tree (fixture-constructed)."""

    def __init__(self, manifest, stage, root, monkeypatch):
        self.manifest = manifest
        self.stage = stage
        self.root = root
        self.monkeypatch = monkeypatch

    def write(self, rel, data):
        p = Path(self.root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (FIXED_MTIME, FIXED_MTIME))
        return str(p)

    def rows(self):
        return [json.loads(l) for l in Path(self.manifest).read_text().splitlines() if l.strip()]

    def statuses(self):
        return [r["status"] for r in self.rows()]


@pytest.fixture
def l2(tmp_path, monkeypatch):
    """Point every module global and the import-time-bound defaults at tmp_path."""
    manifest = str(tmp_path / "manifest.jsonl")
    Path(manifest).write_text("")
    stage = str(tmp_path / "stage")
    root = str(tmp_path / "tree")
    os.makedirs(root)

    monkeypatch.setattr(m, "MANIFEST", manifest)
    monkeypatch.setattr(m, "STAGE_ROOT", stage)
    monkeypatch.setattr(m, "LOCAL_ROOT", root)
    monkeypatch.setattr(m.archived_names, "__defaults__", (manifest,))
    monkeypatch.setattr(m.ship, "__defaults__", (False, m._run, stage, manifest))
    return _Env(manifest, stage, root, monkeypatch)


def venue_file(env, rel, data: bytes = b"") -> str:
    return env.write(rel, data)


# ------------------------------------------------------------ segment_series


@pytest.mark.parametrize("name,expected", [
    ("l2_kxbtc15m.jsonl", "KXBTC15M"),
    ("book_kxbtc15m.jsonl", "KXBTC15M"),
    ("trade_kxbtc15m.jsonl", "KXBTC15M"),
    ("tape_kxbtc15m.jsonl", "KXBTC15M"),
    ("l2_x.jsonl", "X"),
    ("book_deltas.jsonl.1.zst", "DELTAS"),
    ("l2_x.jsonl.1.zst", "X"),
    ("l2_x.jsonl.0.zst", "X"),
    ("l2_x.jsonl.0001.zst", "X"),
    ("l2_x.jsonl.12345678901234567890.zst", "X"),
    ("l2_a.b.jsonl.2.zst", "A.B"),
    # pre-convention orphan "<segment>.zst": retention adopts it as .0.zst
    ("l2_x.jsonl.zst", "X"),
    # perps tape prefix and the funding/hourly json data names
    ("perps_forward_2026-01-01.jsonl", "FORWARD_2026-01-01"),
    ("btc_funding_2026.json", "BTC"),
    ("series_hourly_1-2.json", "SERIES"),
    # non-segments
    ("notes.txt", None),
    ("l2_x.jsonl.gz", None),
    ("l2_x.pre_intfix.zst", None),          # trailing suffix is not a generation
    ("l2_x.jsonl.abc.zst", None),
    ("l2_x.jsonl.-1.zst", None),            # negative generation is not digits
    ("l2_x.jsonl.ZST", None),               # suffix match is case-sensitive
    ("l2_x.jsonl.1.ZST", None),
])
def test_segment_series_table(name, expected):
    assert m.segment_series(name) == expected


def test_segment_series_is_case_sensitive_on_prefixes():
    # the recorder names are lower-case prefixed; an upper-case "L2_" is not a segment
    assert m.segment_series("L2_x.jsonl") is None


def test_export_error_is_runtime_error():
    assert issubclass(m.ExportError, RuntimeError)
    assert str(m.ExportError("boom")) == "boom"


# -------------------------------------------------------------- sha256 helpers


def test_sha256_and_lines_known_digest_and_count(tmp_path):
    p = tmp_path / "f.jsonl"
    p.write_bytes(b"line1\nline2\n")
    digest, lines = m.sha256_and_lines(str(p))
    assert digest == "2751a3a2f303ad21752038085e2b8c5f98ecff61a2e4ebbd43506a941725be80"
    assert lines == 2


def test_sha256_and_lines_streaming_chunk_invariance(tmp_path):
    p = tmp_path / "big.jsonl"
    data = b"".join(b"row-%d\n" % i for i in range(5000))
    p.write_bytes(data)
    default = m.sha256_and_lines(str(p))
    chunk1 = m.sha256_and_lines(str(p), chunk=1)
    chunk7 = m.sha256_and_lines(str(p), chunk=7)
    assert default == chunk1 == chunk7
    assert default[1] == 5000


def test_sha256_and_lines_counts_lf_only(tmp_path):
    # CRLF is one \n per line ending - the count is b"\n" occurrences, not splitlines
    p = tmp_path / "crlf.jsonl"
    p.write_bytes(b"a\r\nb\r\n")
    digest, lines = m.sha256_and_lines(str(p))
    assert digest == hashlib.sha256(b"a\r\nb\r\n").hexdigest()
    assert lines == 2


def test_sha256_and_lines_empty_file(tmp_path):
    p = tmp_path / "empty.jsonl"
    p.write_bytes(b"")
    assert m.sha256_and_lines(str(p)) == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", 0)


def test_sha256_file_matches_hashlib_and_missing_raises(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"abc")
    assert m.sha256_file(str(p)) == hashlib.sha256(b"abc").hexdigest()
    with pytest.raises(FileNotFoundError):
        m.sha256_file(str(tmp_path / "missing.bin"))


@needs_zstd
def test_sha256_and_lines_zst_matches_decompressed_stream(tmp_path):
    raw = b"line1\nline2\n" * 100
    raw_p = tmp_path / "raw.jsonl"
    raw_p.write_bytes(raw)
    zst = make_zst(tmp_path / "raw.jsonl.zst", raw)
    assert m.sha256_and_lines_zst(zst) == m.sha256_and_lines(str(raw_p))
    # sha256_file is the COMPRESSED digest - different by design
    assert m.sha256_file(zst) != m.sha256_and_lines_zst(zst)[0]
    assert m.sha256_file(zst) == hashlib.sha256(Path(zst).read_bytes()).hexdigest()


@needs_zstd
def test_sha256_and_lines_zst_corrupt_and_missing_raise_export_error(tmp_path):
    bad = tmp_path / "bad.zst"
    bad.write_bytes(b"not zstd data")
    with pytest.raises(m.ExportError):
        m.sha256_and_lines_zst(str(bad))
    with pytest.raises(m.ExportError):
        m.sha256_and_lines_zst(str(tmp_path / "missing.zst"))


# ------------------------------------------------------------- remote_path_for


def test_remote_path_for_venue_mapping_and_raw_strip(tmp_path, l2):
    for dirname, venue in (("kalshi_depth", "kalshi"), ("poly_us", "polymarket_us"),
                          ("perps", "kalshi_perps")):
        p = venue_file(l2, dirname + "/l2_x.jsonl", b"{}")
        assert m.remote_path_for(p) == (
            f"l2_data/{venue}/X/2026-10-01/l2_x.zst")


def test_remote_path_for_roll_generation_keeps_stem_and_date(tmp_path, l2):
    p = venue_file(l2, "poly_us/book_y.jsonl.3.zst", b"{}")
    assert m.remote_path_for(p) == (
        "l2_data/polymarket_us/Y/2026-10-01/book_y.jsonl.3.zst")


def test_remote_path_for_perps_json_marker_and_series(tmp_path, l2):
    p = venue_file(l2, "perps/btc_funding_2026.json", b"{}")
    assert m.remote_path_for(p) == (
        "l2_data/kalshi_perps/BTC/2026-10-01/btc_funding_2026.zst")


def test_remote_path_for_does_not_content_address(tmp_path, l2):
    # S-8 is applied by ship(), not remote_path_for: a mutating .zst still
    # gets its plain name here.
    p = venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst", b"z" * 100)
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": p, "snap_bytes": 1}) + "\n")
    rel = m.remote_path_for(p)
    assert rel.endswith("/l2_x.jsonl.1.zst")
    assert "0123456789abcdef" not in rel


def test_remote_path_for_errors(tmp_path, l2):
    with pytest.raises(m.ExportError, match="not an l2 segment"):
        m.remote_path_for(str(tmp_path / "kalshi_depth" / "notes.txt"))
    with pytest.raises(m.ExportError, match="no venue mapping"):
        m.remote_path_for(str(tmp_path / "novertune" / "l2_x.jsonl"))


# --------------------------------------------------- manifest dedupe helpers


def test_archived_names_row_shapes(tmp_path):
    man = tmp_path / "manifest.jsonl"
    man.write_text(
        json.dumps({"status": "verified", "local": "/x/a", "snap_bytes": 100}) + "\n"
        + json.dumps({"status": "uploading", "local": "/x/b", "snap_bytes": 200}) + "\n"
        + json.dumps({"status": "weird", "local": "/x/c", "snap_bytes": 300}) + "\n"
        + json.dumps({"local": "/x/d"}) + "\n"                       # no status: verified, legacy
        + json.dumps({"status": "verified", "local": "/x/e"}) + "\n"  # no snap_bytes: any size
        + "not json\n"                                              # malformed skipped
    )
    done = m.archived_names(str(man))
    assert ("/x/a", 100) in done
    assert ("/x/b", 200) not in done            # uploading is never a completion
    assert ("/x/c", 300) not in done            # unknown status never a completion
    assert ("/x/d", None) in done
    assert ("/x/e", None) in done


def test_archived_names_missing_manifest_warns_once(tmp_path, l2, capsys):
    missing = str(tmp_path / "nope.jsonl")
    m._WARNED_MANIFEST_ABSENT.clear()
    assert m.archived_names(missing) == set()
    assert "MANIFEST_ABSENT" in capsys.readouterr().err
    assert m.archived_names(missing) == set()   # once per process per path
    assert "MANIFEST_ABSENT" not in capsys.readouterr().err


def test_is_archived_exact_none_and_wrong_size(tmp_path):
    p = tmp_path / "l2_x.jsonl.1.zst"
    p.write_bytes(b"x" * 101)
    assert m.is_archived(str(p), {(str(p), 101)}) is True
    assert m.is_archived(str(p), {(str(p), None)}) is True
    assert m.is_archived(str(p), {(str(p), 100)}) is False
    assert m.is_archived(str(tmp_path / "missing.zst"),
                         {(str(tmp_path / "missing.zst"), 1)}) is False


def test_is_mutating_requires_verified_different_size(tmp_path):
    p = tmp_path / "l2_x.jsonl.1.zst"
    p.write_bytes(b"x" * 101)
    man = tmp_path / "manifest.jsonl"
    man.write_text(json.dumps({"status": "verified", "local": str(p), "snap_bytes": 100}) + "\n")
    assert m.is_mutating(str(p), manifest=str(man)) is True
    assert m.is_mutating(str(p), size=100, manifest=str(man)) is False
    # an 'uploading' row at a different size is not history (no past ship)
    man.write_text(json.dumps({"status": "uploading", "local": str(p), "snap_bytes": 200}) + "\n")
    assert m.is_mutating(str(p), manifest=str(man)) is False
    # malformed lines are skipped, not fatal
    man.write_text("garbage\n" + json.dumps(
        {"status": "verified", "local": str(p), "snap_bytes": 100}) + "\n")
    assert m.is_mutating(str(p), manifest=str(man)) is True
    # missing manifest / missing file
    assert m.is_mutating(str(p), manifest=str(tmp_path / "nope.jsonl")) is False
    assert m.is_mutating(str(tmp_path / "missing.zst"), manifest=str(man)) is False


def test_content_addressed_path_uses_manifest_global(tmp_path, l2, monkeypatch):
    p = venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst", b"x" * 101)
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": p, "snap_bytes": 100}) + "\n")
    # content_addressed_path has no manifest parameter: it uses the module global
    rel = "l2_data/kalshi/X/D/l2_x.jsonl.1.zst"
    assert m.content_addressed_path(p, rel, "0123456789abcdef") == (
        "l2_data/kalshi/X/D/l2_x.jsonl.1.0123456789abcdef.zst")


def test_stale_uploading_rows_and_refusals(tmp_path):
    man = tmp_path / "manifest.jsonl"
    man.write_text(
        json.dumps({"status": "uploading", "local": "/y", "snap_bytes": 1, "ts": 5}) + "\n"
        + json.dumps({"status": "verified", "local": "/y", "snap_bytes": 1, "ts": 6}) + "\n"
        + json.dumps({"status": "uploading", "local": "/z", "snap_bytes": 2, "ts": 7}) + "\n"
        + json.dumps({"status": "local_delete_skipped", "local": "/keep"}) + "\n"
        + "not json\n"
    )
    assert m.stale_uploading_rows(str(man)) == [("/z", 2)]
    assert m.local_delete_refusals(str(man)) == ["/keep"]
    # missing manifest -> empty, no raise
    assert m.stale_uploading_rows(str(tmp_path / "nope.jsonl")) == []
    assert m.local_delete_refusals(str(tmp_path / "nope.jsonl")) == []


# ---------------------------------------------------------------- ship/dry


def test_ship_dry_plain_and_content_addressed_and_no_writes(tmp_path, l2):
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"a" * 100)
    z = venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst", b"z" * 100)
    # mark z mutating: a verified row at a different size
    seeded = json.dumps({"status": "verified", "local": z, "snap_bytes": 50}) + "\n"
    Path(l2.manifest).write_text(seeded)
    dry_raw = m.ship(raw, dry=True, stage=l2.stage, manifest=l2.manifest)
    dry_z = m.ship(z, dry=True, stage=l2.stage, manifest=l2.manifest)
    assert dry_raw == "l2_data/kalshi/X/2026-10-01/l2_x.zst"  # plain (dry hashes .zst only)
    assert dry_z.startswith("l2_data/kalshi/X/2026-10-01/l2_x.jsonl.1.")
    assert dry_z.endswith(".zst")
    assert len(dry_z.split("/")[-1].split(".")) == 5  # base .1.<sha16> .zst
    assert not os.path.exists(l2.stage)  # dry writes no staging dir
    # dry ships append no rows: the manifest must be byte-identical to the seed
    assert Path(l2.manifest).read_text() == seeded


def test_ship_dry_raw_mutating_returns_plain_name(tmp_path, l2):
    # dry pre-fidelity quirk: dry hashes .zst names only, so a mutating raw
    # gets its plain name in the dry report although the real ship would S-8 it
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"a" * 100)
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": raw, "snap_bytes": 50}) + "\n")
    assert m.ship(raw, dry=True, stage=l2.stage, manifest=l2.manifest) == (
        "l2_data/kalshi/X/2026-10-01/l2_x.zst")


def test_ship_raw_happy_path_pins_finding_a_keep_local(tmp_path, l2):
    # FINDING A: the raw sha256 != the .zst sha256, so the delete guard always
    # skips and keeps the raw. Pinned as observed; the verified row/sidecar are correct.
    payload = b'{"ticker":"KXBTC15M-1","v":1}\nline2\n'
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", payload)
    calls = fake_pcs(l2.monkeypatch)
    rel = m.ship(raw, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    assert rel == "l2_data/kalshi/X/2026-10-01/l2_x.zst"
    assert os.path.exists(raw)  # kept (the defect)
    assert l2.statuses() == ["uploading", "verified", "local_delete_skipped"]
    skip = [r for r in l2.rows() if r["status"] == "local_delete_skipped"][0]
    assert skip["reason"] == "local changed since upload"
    assert skip["local_sha256"] != skip["shipped_sha256"]
    # the verified row itself is correct: sha256 is the DECOMPRESSED digest
    vr = [r for r in l2.rows() if r["status"] == "verified"][0]
    assert vr["sha256"] == hashlib.sha256(payload).hexdigest()
    assert vr["lines"] == 2
    assert vr["ticker"] == "KXBTC15M-1"
    assert vr["zst_sha256"] == m.sha256_file(os.path.join(l2.stage, "l2_x.jsonl.zst"))
    # upload order: object, then sidecar (never the sidecar first)
    assert [c[0] for c in calls] == ["l2_x.jsonl.zst", "l2_x.jsonl.zst.sha256"]
    assert calls[1][1] == rel + ".sha256"
    # the sidecar names the FINAL remote basename (fix B), not the staging name
    sidecar = os.path.join(l2.stage, "l2_x.jsonl.zst.sha256")
    assert open(sidecar).read().split()[1] == "l2_x.zst"


@needs_zstd
def test_ship_roll_generation_happy_path_deletes_local(tmp_path, l2):
    # control: for a .zst input local_path == zst, so the guard compares equal
    # and the local IS deleted (314 real local_deleted rows are all .zst inputs).
    payload = b'{"ticker":"KXBTC15M-9","n":1}\n{"ticker":"KXBTC15M-9","n":2}\n'
    z = make_zst(venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst"), payload)
    fake_pcs(l2.monkeypatch)
    rel = m.ship(z, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    assert rel.endswith("/l2_x.jsonl.1.zst")
    assert not os.path.exists(z)  # deleted
    assert l2.statuses() == ["uploading", "verified", "local_deleted"]
    vr = [r for r in l2.rows() if r["status"] == "verified"][0]
    assert vr["sha256"] == hashlib.sha256(payload).hexdigest()
    assert vr["lines"] == 2
    assert vr["ticker"] == "KXBTC15M-9"


@needs_zstd
def test_ship_roll_generation_mutating_is_content_addressed_and_deleted(tmp_path, l2):
    z = make_zst(venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst"), b"payload\n")
    # a verified row at a different size makes the local object "mutating"
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": z, "snap_bytes": 1}) + "\n")
    fake_pcs(l2.monkeypatch)
    rel = m.ship(z, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    assert ".1." in rel and len(rel.split("/")[-1].split(".")) == 5  # l2_x jsonl 1 <sha16> zst
    assert not os.path.exists(z)
    up = [r for r in l2.rows() if r["status"] == "uploading"][0]
    assert up["remote"] == rel  # the lock names the content-addressed object


def test_ship_verify_failure_raises_and_writes_no_sidecar(tmp_path, l2):
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"line1\nline2\n")
    calls = fake_pcs(
        l2.monkeypatch,
        verify=lambda remote, local: {"ok": False, "bytes": 1,
                                     "remote_sha256": "deadbeefdeadbeef"})
    with pytest.raises(m.ExportError, match="remote bytes differ"):
        m.ship(raw, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    # only the object upload was attempted; the sidecar lands only after verify
    assert [c[0] for c in calls] == ["l2_x.jsonl.zst"]
    assert l2.statuses() == ["uploading"]  # a lock is debris, not a completion


def test_ship_compress_failure_raises_and_writes_no_rows(tmp_path, l2):
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"data")

    def bad_run(argv, dry=False):
        return 1, "boom"

    with pytest.raises(m.ExportError, match="compress failed"):
        m.ship(raw, runner=bad_run, stage=l2.stage, manifest=l2.manifest)
    assert l2.rows() == []


@needs_zstd
def test_ship_genuine_local_mismatch_is_kept_with_reason(tmp_path, l2):
    # the guard DOES work for a genuine mismatch: a .zst input whose local bytes
    # change after the upload is refused and reported (distinct from FINDING A,
    # where the raw-vs-zst comparison misfires on unchanged bytes).
    payload = b"payload\n"
    z = make_zst(venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst"), payload)
    original = Path(z).read_bytes()
    original_sha = hashlib.sha256(original).hexdigest()

    def mutate(p):
        Path(p).write_bytes(original + b"MUTATED")

    def verify(remote, local):
        # the drive holds the pre-mutation bytes; the local no longer matches
        return {"ok": True, "bytes": len(original), "remote_sha256": original_sha}

    fake_pcs(l2.monkeypatch, verify=verify, mutate_local=mutate)
    rel = m.ship(z, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    assert os.path.exists(z)  # kept
    skip = [r for r in l2.rows() if r["status"] == "local_delete_skipped"][0]
    assert skip["reason"] == "local changed since upload"
    assert skip["local_sha256"] != skip["shipped_sha256"]


def test_ship_delete_local_disabled_keeps_local_and_rowless(tmp_path, l2):
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"line1\nline2\n")
    l2.monkeypatch.setenv("SHIP_DELETE_LOCAL", "0")
    fake_pcs(l2.monkeypatch)
    rel = m.ship(raw, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    assert os.path.exists(raw)
    assert l2.statuses() == ["uploading", "verified"]  # no delete row at all


def test_ship_shipped_raw_mutating_content_addresses_before_upload(tmp_path, l2):
    # S-8 non-dry: a raw with a verified row at a different size ships under a
    # content-addressed name (correct; only the delete guard is not)
    raw = venue_file(l2, "kalshi_depth/l2_x.jsonl", b"line1\nline2\n")
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": raw, "snap_bytes": 50}) + "\n")
    calls = fake_pcs(l2.monkeypatch)
    rel = m.ship(raw, runner=real_run, stage=l2.stage, manifest=l2.manifest)
    # rel = .../l2_x.<sha16>.zst (remote_path_for strips .jsonl; S-8 adds the hash)
    assert len(rel.split("/")[-1].split(".")) == 3
    assert calls[0][1] == rel  # the object upload uses the content-addressed name


# ------------------------------------------------------------ discover/any


def test_discover_default_zst_only_stage_skip_ordering(tmp_path, l2, monkeypatch):
    old = venue_file(l2, "kalshi_depth/l2_old.jsonl.1.zst", b"o" * 10)
    new = venue_file(l2, "kalshi_depth/l2_new.jsonl.1.zst", b"n" * 10)
    live = venue_file(l2, "kalshi_depth/l2_live.jsonl", b"b" * 10)
    notes = venue_file(l2, "poly_us/notes.zst", b"c" * 10)
    # the stage must be INSIDE the walked root for the skip to apply
    stage_in_root = Path(l2.root) / "stage"
    stage_in_root.mkdir()
    staged = stage_in_root / "l2_s.jsonl.1.zst"
    staged.write_bytes(b"s" * 10)
    monkeypatch.setattr(m, "STAGE_ROOT", str(stage_in_root))
    os.utime(old, (1700000000, 1700000000))
    os.utime(new, (1700000100, 1700000100))
    found = m.discover()
    assert found == [old, new]  # newest-last; live/notes/stage excluded
    assert not any("live" in p for p in found)
    assert not any("notes" in p for p in found)
    assert not any("stage" in p for p in found)


def test_discover_live_opt_in_and_mutating_reporting(tmp_path, l2, monkeypatch, capsys):
    a = venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst", b"a" * 100)
    live = venue_file(l2, "kalshi_depth/l2_live.jsonl", b"b" * 10)
    # a verified row at a different size marks a mutating .zst
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": a, "snap_bytes": 50}) + "\n")
    monkeypatch.delenv("TERABOX_SHIP_LIVE_SNAPSHOTS", raising=False)
    found = m.discover()
    assert a in found and live not in found
    assert m.LAST_MUTATING == [a]  # the code REPORTS it...
    assert "MUTATING_OBJECT 1" in capsys.readouterr().err  # ...and includes it (FINDING B)
    assert a in found  # the docstring says skipped; the code includes it
    # opt-in also ships live partials
    monkeypatch.setenv("TERABOX_SHIP_LIVE_SNAPSHOTS", "1")
    found2 = m.discover()
    assert live in found2


def test_any_zst_under_tree_stage_skip_and_empty(tmp_path, l2, monkeypatch):
    root = tmp_path / "root2"
    (root / "stage").mkdir(parents=True)
    (root / "stage" / "x.zst").write_bytes(b"s")
    monkeypatch.setattr(m, "LOCAL_ROOT", str(root))
    monkeypatch.setattr(m, "STAGE_ROOT", str(root / "stage"))
    assert m.any_zst_under_tree(str(root)) is False  # only a stage .zst
    (root / "kalshi_depth").mkdir()
    (root / "kalshi_depth" / "l2_a.jsonl.1.zst").write_bytes(b"a")
    assert m.any_zst_under_tree(str(root)) is True
    empty = tmp_path / "empty"
    empty.mkdir()
    assert m.any_zst_under_tree(str(empty)) is False


# -------------------------------------------------------------------- main


def run_main(monkeypatch, l2, argv, verify=None, mutate=None):
    if verify is not None or mutate is not None:
        fake_pcs(monkeypatch, verify=verify, mutate_local=mutate)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = m.main(argv)
    return rc, out.getvalue(), err.getvalue()


def test_main_young_tree_ok_json(tmp_path, l2, monkeypatch):
    venue_file(l2, "kalshi_depth/l2_live.jsonl", b"b" * 10)  # live only: not discovered
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 0
    assert len(out.strip().splitlines()) == 1  # stdout is exactly one JSON object
    obj = json.loads(out)
    assert obj["ok"] is True and obj["pending"] == 0 and obj["shipped"] == 0
    assert obj["dry"] is True and obj["note"].startswith("NO_SEGMENTS nothing rolled yet")


def test_main_no_segments_matched_exit_3(tmp_path, l2, monkeypatch):
    venue_file(l2, "kalshi_depth/notes.zst", b"x" * 10)  # .zst but not a segment
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 3
    obj = json.loads(out)
    assert obj["alert"] is True and "NO_SEGMENTS_MATCHED" in obj["error"]


def test_main_no_segments_family_exit_3(tmp_path, l2, monkeypatch):
    venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst", b"a" * 100)  # valid in kalshi_depth
    venue_file(l2, "poly_us/notes.zst", b"c" * 10)              # .zst but not a segment
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 3
    obj = json.loads(out)
    assert obj["alert"] is True
    assert "NO_SEGMENTS_FAMILY" in obj["error"]
    assert "poly_us" in obj["error"]


def test_main_dry_run_success_json_and_dry_ship(tmp_path, l2, monkeypatch):
    a = venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst", b"a" * 100)
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 0
    obj = json.loads(out)
    assert obj["ok"] is True and obj["pending"] == 1 and obj["shipped"] == 0
    assert obj["dry"] is True and obj["families"] == {"kalshi_depth": 1}
    assert obj["shipped_families"] == {}
    assert "DRY_SHIP" in err
    # dry writes nothing: no staging dir, no manifest rows
    assert not os.path.exists(l2.stage)
    assert Path(l2.manifest).read_text() == ""
    assert os.path.exists(a)


def test_main_dry_run_mutating_zst_content_addressed(tmp_path, l2, monkeypatch):
    a = venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst", b"a" * 100)
    Path(l2.manifest).write_text(json.dumps(
        {"status": "verified", "local": a, "snap_bytes": 50}) + "\n")
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 0
    assert ".1." in err
    assert json.loads(out)["pending"] == 1


@needs_zstd
def test_main_success_ships_and_reports_families(tmp_path, l2, monkeypatch):
    z = make_zst(venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst"),
                 b'{"ticker":"KXBTC15M-1","n":1}\n')
    calls = fake_pcs(monkeypatch)
    rc, out, err = run_main(monkeypatch, l2, [])
    assert rc == 0
    obj = json.loads(out)
    assert obj["ok"] is True and obj["shipped"] == 1
    assert obj["shipped_families"] == {"kalshi_depth": 1}
    assert obj["pending"] == 1  # discovered before shipping; shipped is counted separately
    assert not os.path.exists(z)  # .zst input deleted after verified
    assert any(c[1].endswith(".zst") for c in calls)


def test_main_export_fail_exit_1_with_json_alert(tmp_path, l2, monkeypatch):
    # a discovered .zst that is not valid zstd: ship fails -> EXPORT_FAIL exit 1
    venue_file(l2, "kalshi_depth/l2_a.jsonl.1.zst", b"not zstd")
    rc, out, err = run_main(monkeypatch, l2, [])
    assert rc == 1
    obj = json.loads(out)
    assert obj["alert"] is True and "EXPORT_FAIL" in obj["error"]


def test_main_debris_and_refusal_alarms_stderr_exit_0(tmp_path, l2, monkeypatch):
    Path(l2.manifest).write_text(
        json.dumps({"status": "uploading", "local": "/x", "snap_bytes": 1, "ts": 1}) + "\n"
        + json.dumps({"status": "local_delete_skipped", "local": "/keep"}) + "\n")
    venue_file(l2, "kalshi_depth/l2_live.jsonl", b"b" * 10)  # young tree otherwise
    rc, out, err = run_main(monkeypatch, l2, ["--dry-run"])
    assert rc == 0
    assert "stale 'uploading' row" in err
    assert "local_delete_skipped refusal" in err
    assert json.loads(out)["ok"] is True


# ------------------------------------------------------------ _ticker_from_segment


@needs_zstd
def test_ticker_from_segment_jsonl_zst_and_failures(tmp_path, l2):
    j = venue_file(l2, "kalshi_depth/l2_x.jsonl",
                   b'{"ticker":"KXBTC15M-1","p":1}\n{"ticker":"OTHER","p":2}\n')
    assert m._ticker_from_segment(j) == "KXBTC15M-1"
    z = make_zst(venue_file(l2, "kalshi_depth/l2_x.jsonl.1.zst"),
                 b'{"ticker":"KXBTC15M-2","p":1}\n')
    assert m._ticker_from_segment(z) == "KXBTC15M-2"
    assert m._ticker_from_segment(
        venue_file(l2, "kalshi_depth/l2_bad.jsonl", b"not json\n")) is None
    assert m._ticker_from_segment(
        venue_file(l2, "kalshi_depth/notes.txt", b"{}")) is None
    assert m._ticker_from_segment(str(tmp_path / "missing.jsonl")) is None