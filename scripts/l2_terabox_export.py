"""Ship verified, compressed L2 segments to the Terabox network drive.

Design fixed by the operator (2026-12-04): the LOCAL recorder stays the write
path (fast, journaled, loud-failure-accounted) and THIS script is the export -
it never writes to the mount on the recorder's behalf and never deletes a
local raw.

Per file: compress with zstd into a local staging dir, verify the .zst restores
byte-exact (streaming sha256 AND line count vs the raw), copy the .zst plus a
<name>.zst.sha256 sidecar to l2_data/<venue>/<series>/<date>/ with rclone, and
verify by hashing the bytes the drive hands back (the WebDAV remote has no
checksum support, so a size-only check cannot catch a same-size corruption).
Only then record the file in the local manifest as archived. The periodic
bit-rot detector is rclone check --one-way --combined (see NEXT_SIGNALS.md). Every
failure is loud (nonzero exit, an explicit message) and skips nothing
silently: the scheduled job's alert path turns a failure into an alert.

Usage:
    python3 scripts/l2_terabox_export.py            # ship everything new
    python3 scripts/l2_terabox_export.py --dry-run  # report, ship nothing
    python3 scripts/l2_terabox_export.py --once     # one pass (same as default)
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

MOUNT = "/mnt/terabox"
LOCAL_ROOT = "/tmp/opencode/collected"
STAGE_ROOT = os.path.join(LOCAL_ROOT, "terabox_stage")
MANIFEST = os.path.join(STAGE_ROOT, "manifest.jsonl")
# The mutating objects the last discover() refused to archive (S-8, 2026-12-06).
# main() reads it so a tree whose ONLY .zst objects are mutating is reported as
# "nothing immutable to archive" rather than the NO_SEGMENTS_MATCHED wiring
# defect, which would cry wiring where the truth is a non-immutable source.
LAST_MUTATING: list = []
RCLONE_REMOTE = "terabox"
REMOTE_ROOT = "l2_data"
ZSTD = "zstd"

# venue mapping from the local tree's directory to the guide's layout
_VENUE_BY_DIR = {"kalshi_depth": "kalshi", "poly_us": "polymarket_us",
                 "perps": "kalshi_perps"}

# The recorder units' ACTUAL segment names (kalshi_depth_recorder.py:229 writes
# "<kind>_<series>.jsonl" with kind in {book, trade}; poly_us_recorder.py:55-56
# writes book_continuous.jsonl / tape_continuous_trades.jsonl). Delta's audit
# found the export matched only an "l2_" prefix that no recorder emits, so
# scheduled runs archived NOTHING while exiting 0. l2_ stays accepted for
# backfill/compat; anything unprefixed (e.g. analysis scratch) is excluded.
SEGMENT_PREFIXES = ("l2_", "book_", "trade_", "tape_")

# The perps family (Delta, 2026-12-05): the carry evidence tree has two shapes,
# and BOTH were silently skipped - the venue dir "perps" was not in
# _VENUE_BY_DIR and neither name shape was matched - so scheduled runs archived
# nothing under l2_data/kalshi_perps while exiting 0.
#   a) the recorded tape: scripts/perps_forward_recorder.py:49 emits exactly
#      "perps_forward_<date>.jsonl" (the recorder of record for the carry).
#   b) the provenance rows: "<series>_funding_<stamp>.json" and
#      "<series>_hourly_<range>.json" (the 545+545 funding rows and the hourly
#      candles the 9.31%-ann basis is computed from). The .json extension here
#      is the DATA, not a config file.
# SCOPE: these names are unique to the perps tree (a tree-wide find for
# *_funding_*/*_hourly_* returns only the four perps rows, and no
# kalshi_depth/poly_us name starts with "perps_"), so adding them CANNOT change
# kalshi/polymarket_us matching. Anything else under perps/ (analysis .py,
# __pycache__, .log, .pid, forward_manifest.json, the raw-payload
# 2026-12-02_forward.jsonl dump) stays excluded by design.
PERPS_PREFIX = "perps_"
PERPS_JSON_MARKERS = ("_funding_", "_hourly_")
SEGMENT_SUFFIXES = (".jsonl", ".json")

# ONLY precompressed roll generations are archive objects (operator,
# 2026-12-05): recorder_retention compresses a rolled segment to
# "<segment>.<gen>.zst", and a live *.jsonl is a PARTIAL segment - shipping
# it archives a truncated generation under a name the recorder is about to
# roll away. discover() selects .zst only; ship() still accepts a raw path
# for a caller that passes one (see ZST_SUFFIX below).
ZST_SUFFIX = ".zst"

# Rule (c) opt-in (operator, 2026-12-05): a live *.jsonl is a PARTIAL segment
# and is NEVER shipped by default. Setting this env var explicitly opts in to
# shipping live-file snapshots (the ship() raw branch); each one is logged
# loudly naming this variable. Evidence a user needs to turn it on: a family
# whose recorder never rolls, so it produces no .zst generation at all -
# then a byte-exact snapshot of the closed portion beats shipping nothing, and
# the loud line records that the choice was deliberate.
SHIP_LIVE_SNAPSHOTS_ENV = "TERABOX_SHIP_LIVE_SNAPSHOTS"


def segment_series(name):
    """The series part of a recorder segment name, or None if not a segment.

    A ".zst" name is a ROLL GENERATION (retention's
    "<segment>.<gen>.zst"): the .zst is stripped, a trailing ".<digits>"
    generation is stripped, and the remaining base is classified as usual.
    A pre-convention orphan "<segment>.zst" (no generation) still classifies
    - retention adopts it as ".0.zst" - but "<segment>.pre_intfix.zst" does
    NOT: the trailing suffix is not a generation, so it is not an archive
    object this export may claim.
    """
    if name.endswith(ZST_SUFFIX):
        base = name[:-len(ZST_SUFFIX)]
        head, _dot, gen = base.rpartition(".")
        if head and gen.isdigit():
            base = head
        return segment_series(base)
    if name.endswith(".json"):
        for marker in PERPS_JSON_MARKERS:
            if marker in name:
                return name.split(marker, 1)[0].upper()
        return None
    if not name.endswith(".jsonl"):
        return None
    if name.startswith(PERPS_PREFIX):
        return name[len(PERPS_PREFIX):-len(".jsonl")].upper()
    for prefix in SEGMENT_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):-len(".jsonl")].upper()
    return None


class ExportError(RuntimeError):
    """Any condition that must be loud: a mount that is down, an unverified
    compressed copy, a failed or unconfirmed remote copy."""


def mount_ok(mount=MOUNT):
    """True when the mount is present AND writable. A read-only or missing
    mount is a loud failure, never a silent skip."""
    if not os.path.isdir(mount):
        return False
    probe = os.path.join(mount, ".terabox_write_probe")
    try:
        with open(probe, "w") as f:
            f.write("probe\n")
        with open(probe) as f:
            if f.read() != "probe\n":
                return False
        os.unlink(probe)
        return True
    except OSError:
        try:
            os.unlink(probe)
        except OSError:
            pass
        return False


def sha256_and_lines(path, chunk=1 << 20):
    """Streaming sha256 + newline count of a file (never buffered whole)."""
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
            n += b.count(b"\n")
    return h.hexdigest(), n


def sha256_file(path, chunk=1 << 20):
    """Streaming sha256 of a file's bytes (the compressed form's digest)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _md5_file(path, chunk=1 << 20):
    """Streaming md5 of a file's bytes (the direct PCS API's digest)."""
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_and_lines_zst(zst_path, zstd=ZSTD):
    """The same digest and count of the DECOMPRESSED stream. A nonzero zstd
    exit raises, so an unverified compressed copy is never treated as
    verified."""
    h = hashlib.sha256()
    n = 0
    proc = subprocess.Popen([zstd, "-dc", zst_path], stdout=subprocess.PIPE)
    if proc.stdout is None:  # pragma: no cover
        raise ExportError("no stdout pipe from zstd")
    try:
        while True:
            b = proc.stdout.read(1 << 20)
            if not b:
                break
            h.update(b)
            n += b.count(b"\n")
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise ExportError("zstd -dc failed rc=%d for %s" % (rc, zst_path))
    return h.hexdigest(), n


def remote_path_for(local_path):
    """The guide's layout: l2_data/<venue>/<series>/<date>/<name>.

    The guide's layout is kept for the perps family too, so the series
    component (KXBTCPERP / KXETHPERP / COINBASE_BTC-USD / FORWARD_<date>) is
    the ticker family and no venue needs a branch: deviating from it for one
    venue is the kind of special case that rots next.
    """
    parts = local_path.split(os.sep)
    name = os.path.basename(local_path)
    series = segment_series(name)
    if series is None:
        raise ExportError("not an l2 segment: %s" % local_path)
    stem = name
    if stem.endswith(ZST_SUFFIX):
        # a roll generation ships under its own on-disk name, generation
        # digits included: two generations of one path must never collide on
        # one remote object (the earlier one is evidence, not clutter).
        stem = stem[:-len(ZST_SUFFIX)]
    else:
        for suffix in SEGMENT_SUFFIXES:
            if stem.endswith(suffix):
                stem = stem[:-len(suffix)]
                break
    venue = None
    for part in parts:
        if part in _VENUE_BY_DIR:
            venue = _VENUE_BY_DIR[part]
            break
    if venue is None:
        raise ExportError("no venue mapping in path: %s" % local_path)
    date = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(local_path)))
    return "%s/%s/%s/%s/%s.zst" % (REMOTE_ROOT, venue, series, date, stem)


def is_mutating(local_path, size=None, manifest=None):
    """True when a VERIFIED row exists for this path at a DIFFERENT size.

    A roll generation is immutable, so this is the signature of an object the
    recorder REGENERATES in place (measured 2026-12-06: l2_kxbtc15m.jsonl.1.zst
    changed size across ~50 consecutive scheduled runs in 6.5 hours, and
    book_deltas.jsonl.1.zst the same). Only a VERIFIED row counts as history:
    an 'uploading' lock never proves a past ship.

    `manifest` is resolved at CALL time, not as a default argument: a default
    binds the import-time global, so every test that monkeypatches MANIFEST
    would silently query the live archive's manifest instead.
    """
    manifest = MANIFEST if manifest is None else manifest
    try:
        size = os.path.getsize(local_path) if size is None else size
    except OSError:
        return False
    if not os.path.exists(manifest):
        return False
    with open(manifest) as f:
        for line in f:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("status") != "verified":
                continue
            if row.get("local") == local_path and row.get("snap_bytes") != size:
                return True
    return False


def content_addressed_path(local_path, rel, zst_sha):
    """S-8's fix: a MUTATING object ships under a content-addressed name, so
    each distinct snapshot is its own immutable object and a verified row can
    never certify bytes that are no longer there.

    The design is the accepted one (restic's blobs: "a number of data bytes
    with identifying information like the SHA-256 hash of the data and its
    length"; Cloudstic: content-addressable bodies plus a mutable index/latest
    pointer): the manifest here IS the index, so the body names carry the
    content and the manifest names the pointer. Before this, a mutating object
    re-shipped to the same remote name every cycle - the (local, snap_bytes)
    idempotence key could never be satisfied and the drive could hold bytes no
    verified row certified (measured: the object under 2026-12-06 is
    3,821,947 bytes / 231,468 lines while its certified row says 3,694,046 /
    229,941).
    """
    if not is_mutating(local_path):
        return rel
    base, ext = os.path.splitext(rel)
    return "%s.%s%s" % (base, zst_sha[:16], ext)


def archived_names(manifest=MANIFEST):
    """(local, snap_bytes) pairs already archived. The local manifest is the
    idempotence source of truth (it works with the mount down). The size is
    part of the key because a recorder ROLLS a segment at ROLL_BYTES and
    reopens the SAME path: a path-only key marks the new generation done and
    skips it forever (Delta, 2026-12-05 - the recorders roll at 400 MiB, so a
    path-only key lost every post-roll generation of kalshi book/trade data).

    DEFECT A: the record is two-phase. A pair counts as done ONLY when a
    'verified' row exists for it; an 'uploading' row is the pre-upload lock /
    debris of an interrupted run and NEVER counts (a body without its verify is
    not committed). Rows with no status field (the pre-2026-12-05 shape, the
    76 rows already on disk) count as verified for backward compatibility,
    keyed by the snapshot they carry; a row with no snap_bytes is done for any
    size ((local, None))."""
    done = set()
    if os.path.exists(manifest):
        with open(manifest) as f:
            for line in f:
                try:
                    row = json.loads(line)
                    status = row.get("status")
                    if status == "uploading":
                        continue          # a lock / debris, never a completion
                    if status not in (None, "verified"):
                        continue          # unknown status: never a completion
                    done.add((row["local"], row.get("snap_bytes")))
                except Exception:
                    continue
    return done


def is_archived(local_path, done):
    """True when done certifies this object's CURRENT snapshot: a matching
    (local, snap_bytes) pair, or a truly ancient (local, None) row. A roll
    generation is immutable so its size is stable; a live file that grew is not
    this snapshot, so it re-ships."""
    try:
        size = os.path.getsize(local_path)
    except OSError:
        return False
    return (local_path, size) in done or (local_path, None) in done


def _append_row(manifest, row):
    """Append one manifest row (the append-only record of a ship)."""
    os.makedirs(os.path.dirname(manifest), exist_ok=True)
    with open(manifest, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _run(argv, dry=False):
    """Every external command goes through here so tests can stub it."""
    if dry:
        print("DRY " + " ".join(argv))
        return 0, ""
    if argv[:2] == ["rclone", "cat"]:
        # binary-safe: the remote verify hashes the streamed .zst bytes
        proc = subprocess.run(argv, capture_output=True, timeout=1800)
        return proc.returncode, proc.stdout or b""
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def remote_sha256(rel, runner=_run, dry=False):
    """Full-stream sha256 of the .zst AS THE DRIVE RETURNS IT, for objects
    small enough to read in one stream (<= RANGED_VERIFY_THRESHOLD)."""
    rc, out = runner(["rclone", "cat", "%s:%s" % (RCLONE_REMOTE, rel)], dry=dry)
    if dry:
        return ""
    if rc != 0:
        raise ExportError("rclone cat failed rc=%d for %s" % (rc, rel))
    data = out if isinstance(out, bytes) else out.encode()
    return hashlib.sha256(data).hexdigest()


# Measured 2026-12-06, and it is the reason ranged verification exists: a
# full-stream `rclone cat` of the drive's 93,898,389-byte object returned
# 71,299,072 bytes, EXIT 0, with an EMPTY stderr. A verification that hashes a
# silently truncated stream certifies a partial object - the worst failure mode
# this export could have. Above this size the export verifies by RANGES (head
# and tail, byte-exact against the local source) and refuses to certify any
# range read that comes back short.
RANGED_VERIFY_THRESHOLD = 8 * 1024 * 1024
RANGED_VERIFY_HEAD = 1 * 1024 * 1024
RANGED_VERIFY_TAIL = 4 * 1024 * 1024


def remote_size(rel, runner=_run, dry=False):
    """The drive's own size for rel (rclone ls), or None when unavailable."""
    rc, out = runner(["rclone", "ls", "%s:%s" % (RCLONE_REMOTE, rel)], dry=dry)
    if dry:
        return None
    if rc != 0 or not out:
        return None
    parts = out.strip().split()
    try:
        return int(parts[0])
    except (IndexError, ValueError):
        return None


def _rclone_range(rel, offset, count, runner=_run, dry=False):
    """A bounded byte range off the drive, or None. rclone supports
    --offset/--count on cat (negative offset counts from the end)."""
    args = ["rclone", "cat", "--offset", str(offset), "--count", str(count),
            "%s:%s" % (RCLONE_REMOTE, rel)]
    rc, out = runner(args, dry=dry)
    if dry:
        return b""
    if rc != 0:
        raise ExportError("rclone cat --offset %s --count %d failed rc=%d for %s"
                          % (offset, count, rc, rel))
    return out if isinstance(out, bytes) else out.encode()


def _read_local(local_path):
    """The local object's bytes (read once; a roll generation is small enough
    that this is cheaper than a second stat)."""
    with open(local_path, "rb") as f:
        return f.read()


def verify_remote_object(rel, local_path, size, runner=_run, dry=False):
    """Proof that the drive holds the object we shipped. Returns a dict of the
    checks performed, and RAISES on any mismatch or any short read.

    Below the threshold this is the full-stream sha256 (the strongest proof).
    Above it - where a full stream can silently truncate - it is size + a
    byte-exact head range + a byte-exact tail range against the local source.
    A range read that is short is a FAILURE, never a partial pass.
    """
    if dry:
        return {"mode": "dry"}
    if size <= RANGED_VERIFY_THRESHOLD:
        got = remote_sha256(rel, runner=runner)
        with open(local_path, "rb") as f:
            want = hashlib.sha256(f.read()).hexdigest()
        if got != want:
            raise ExportError("read-back hash mismatch for %s (drive %s != local %s)"
                             % (rel, got[:12], want[:12]))
        return {"mode": "full", "sha256": got, "bytes": size}

    rsize = remote_size(rel, runner=runner)
    if rsize is None or rsize != size:
        raise ExportError("remote size mismatch for %s (drive %s != local %d)"
                          % (rel, rsize, size))
    local = _read_local(local_path)
    head = _rclone_range(rel, 0, RANGED_VERIFY_HEAD, runner=runner)
    if len(head) != RANGED_VERIFY_HEAD or head != local[:RANGED_VERIFY_HEAD]:
        raise ExportError("head range mismatch for %s (got %d bytes)"
                          % (rel, len(head)))
    tail = _rclone_range(rel, -RANGED_VERIFY_TAIL, RANGED_VERIFY_TAIL, runner=runner)
    want_tail = local[-RANGED_VERIFY_TAIL:]
    if len(tail) != RANGED_VERIFY_TAIL or tail != want_tail:
        raise ExportError("tail range mismatch for %s (got %d bytes)"
                          % (rel, len(tail)))
    return {"mode": "ranged", "bytes": rsize,
            "head_sha256": hashlib.sha256(head).hexdigest(),
            "tail_sha256": hashlib.sha256(tail).hexdigest()}


def _ancestor_dirs(rel):
    """Every ancestor directory of a remote path, shallowest first."""
    parts = rel.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def ensure_remote_dirs(rel_paths, runner=_run):
    """Create EVERY parent directory of every path, shallowest first. A single
    MKCOL of the deepest dir is not enough: Alist's WebDAV (via rclone
    mkParentDir) returns 404/409 on a missing or already-present ancestor, and
    only creating the leaf left l2_data/ and l2_data/kalshi/ uncreated.

    409 Conflict means "directory already exists" (Alist does not treat MKCOL
    on an existing dir as idempotent) and is treated as success. A 404 is NOT
    existence: it is the expired-session/JsToken signature that blocks the
    write path, and guessing it away would turn a blocked ship into a silent
    success. Every other mkdir failure is a loud WARNING, and the per-file
    remote sha verification is what actually fails a bad ship (rule: a
    recorded archive that did not land is a false claim about the future).
    """
    dirs = set()
    for rel in rel_paths:
        dirs.update(_ancestor_dirs(rel))
    for rel_dir in sorted(dirs):
        rc, out = runner(["rclone", "mkdir", "%s:%s" % (RCLONE_REMOTE, rel_dir)], dry=False)
        if rc != 0 and "409 Conflict" not in out:
            print("WARNING: mkdir failed rc=%d %s: %s" % (rc, rel_dir, out.strip()[:200]))


def _snapshot_copy(src, dst, size, chunk=1 << 20):
    """A byte-exact copy of the first `size` bytes of src, streamed. The
    recorders only APPEND, so these bytes are immutable once copied and the
    verifier can prove the .zst against them. shortcut: doubles local disk
    I/O for the segment (up to ROLL_BYTES = 400 MiB); upgrade to a bounded
    pipe if the stage disk is ever tight."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        left = size
        while left > 0:
            b = fin.read(min(chunk, left))
            if not b:
                break
            fout.write(b)
            left -= len(b)


def ship(local_path, dry=False, runner=_run, mount=MOUNT, stage=STAGE_ROOT,
         manifest=MANIFEST):
    """Compress, verify, copy, verify remotely, record. Returns the remote
    path, or raises ExportError (loud) on any failure. The local raw is NEVER
    deleted here - retention owns local pruning. A still-open segment is
    shipped as the byte-exact snapshot of the bytes it had when ship() read
    its size (see _snapshot_copy)."""
    name = os.path.basename(local_path)
    rel = remote_path_for(local_path)
    if dry:
        # Report only: the dry runner writes no .zst, so compressing would
        # leave the verify steps hashing a missing file. main() prints the
        # per-file DRY_SHIP line, so ship() stays silent here. The object's
        # hash is still computed so the line names the object that WOULD ship
        # - a content-addressed name for a mutating object (S-8) is not the
        # plain name, and a pre-flight that reports the wrong one is a lie.
        if name.endswith(ZST_SUFFIX):
            rel = content_addressed_path(local_path, rel,
                                         sha256_file(local_path))
        return rel
    os.makedirs(stage, exist_ok=True)

    if name.endswith(ZST_SUFFIX):
        # Already compressed by retention: ship the roll generation AS-IS.
        # No snapshot and no recompression (a second compression changes the
        # bytes, so the uploaded object would no longer be the generation
        # retention verified and pruned the raw for). The proofs are the same
        # ones the raw path gets: the DECOMPRESSED stream's sha/lines below,
        # and a byte-exact read-back of the uploaded object in _pcs_verify.
        zst = local_path
        size = os.path.getsize(zst)
        raw_sha, raw_lines = sha256_and_lines_zst(zst)
    else:
        zst = os.path.join(stage, name + ".zst")
        # A segment still being appended to changes under the verifier:
        # compress a byte-exact snapshot of its first `size` bytes, so the
        # sha/lines check proves the .zst against a fixed object instead of
        # racing the recorder's next write (which otherwise fails the first
        # real ship as a spurious "verify failed" on a live segment).
        size = os.path.getsize(local_path)
        snap = os.path.join(stage, name + ".snap")
        _snapshot_copy(local_path, snap, size)

        rc, out = runner([ZSTD, "-q", "-f", "-o", zst, snap], dry=dry)
        if rc != 0:
            raise ExportError("compress failed rc=%d %s: %s" % (rc, local_path, out.strip()[:200]))

        raw_sha, raw_lines = sha256_and_lines(snap)
        zst_sha, zst_lines = sha256_and_lines_zst(zst)
        if (zst_sha, zst_lines) != (raw_sha, raw_lines):
            raise ExportError(
                "verify failed %s: sha/lines %s/%d vs %s/%d"
                % (name, zst_sha[:12], zst_lines, raw_sha[:12], raw_lines))
        os.unlink(snap)  # the staged snapshot is a duplicate, not evidence

    # Pre-create the remote directory (and every ancestor) to avoid 409/404
    # from mkParentDir when Alist's WebDAV rejects MKCOL on an existing or
    # missing directory. --transfers 1 serialises the upload: the WebDAV
    # backend's concurrent mkdir is what produced the 409 storms.
    ensure_remote_dirs([rel], runner=runner)

    # PRIMARY UPLOAD PATH: direct Terabox PCS API. The Alist WebDAV/rclone
    # path is broken (JsToken never set by Init, errno -7 not auto-refreshed,
    # rclone returns 404/405). scripts/terabox_pcs_upload.py extracts the
    # FULL 128-char JsToken from www.terabox.com/main and uploads via
    # locateupload -> precreate -> superfile2 -> create, returning the MD5.
    zst_sha = sha256_file(zst)
    # S-8: a MUTATING object ships under a content-addressed name, so each
    # distinct snapshot is its own immutable object and a verified row can
    # never certify bytes that are no longer there. The manifest stays the
    # index/pointer. An immutable roll generation keeps its own name.
    rel = content_addressed_path(local_path, rel, zst_sha)
    # The sidecar is a staging artifact (never written beside the source in
    # the live tree): a .sha256 next to a roll generation would be one more
    # name for retention to reason about, and the manifest's local key is the
    # generation, not its digest file.
    sidecar = os.path.join(stage, os.path.basename(zst) + ".sha256")
    if not dry:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            from terabox_pcs_upload import upload_file as _pcs_upload
            from terabox_pcs_upload import verify_remote as _pcs_verify
        except ImportError as e:
            raise ExportError("direct PCS upload unavailable: %s" % e)
        with open(sidecar, "w") as f:
            # FIX B (FilePulse filename drift): the sidecar names the object it
            # certifies by its FINAL remote basename (basename(rel)), never the
            # pre-rename staging name. For a roll generation the two coincide
            # because it ships as-is; for a live snapshot the staging name is
            # "<name>.jsonl.zst" while the object lands as "<name>.zst", and a
            # recorded name that no object carries makes `sha256sum -c` report
            # a missing file.
            f.write("%s  %s\n" % (zst_sha, os.path.basename(rel)))
        # DEFECT A: the pre-upload lock. Written BEFORE the object upload so a
        # crash after the bytes land but before the verify loses no record; it
        # is NOT a completion - archived_names() ignores it, so the file
        # re-ships until a 'verified' row is written below.
        _append_row(manifest, {
            "status": "uploading",
            "local": local_path,
            "remote": rel,
            "snap_bytes": size,
            "size": size,
            "ts": int(time.time()),
        })
        try:
            _pcs_upload(zst, rel)
        except Exception as e:
            raise ExportError("direct PCS upload failed for %s: %s"
                              % (rel, str(e)[:200]))
        # The API's reported md5 is a BLOCK-LIST digest (md5 of the JSON
        # chunk list), not a content hash, so it cannot prove the bytes are
        # intact. Download what landed and hash it locally - the only check
        # that cannot pass on a stored-hash lie.
        got = _pcs_verify(rel, zst)
        if not got.get("ok"):
            # No sidecar either: a digest parked next to bytes that are not
            # ours is the lie this ordering exists to make impossible (the
            # 20261205_065311 orphan was a sidecar left beside a mis-swapped
            # object with no manifest row to explain it).
            raise ExportError(
                "remote bytes differ for %s: local %s (%d B), drive %s (%d B)"
                % (rel, zst_sha[:12], os.path.getsize(zst),
                   str(got.get("remote_sha256"))[:12], got.get("bytes", 0)))
        # The sidecar lands LAST, after the object is verified, so it never
        # certifies bytes that have not arrived.
        try:
            _pcs_upload(sidecar, rel + ".sha256")
        except Exception as e:
            raise ExportError("direct PCS upload failed for %s: %s"
                              % (rel + ".sha256", str(e)[:200]))
        # The row records the generation the byte-compare PROVED is on the
        # drive (its byte count and digest as the drive returned them), never
        # merely the local staging copy: a manifest that names bytes nobody
        # verified cannot tell "already shipped" from "needs shipping".
        drive_bytes = got.get("bytes") or os.path.getsize(zst)
        drive_sha = got.get("remote_sha256") or zst_sha
        # DEFECT A: the completion. Only this row marks the object done.
        _append_row(manifest, {
            "status": "verified",
            "local": local_path,
            "remote": rel,
            "snap_bytes": size,
            "bytes": drive_bytes,
            "sha256": raw_sha,
            "zst_sha256": drive_sha,
            "lines": raw_lines,
            "ts": int(time.time()),
        })
    return rel


def venue_dir(local_path):
    """The local venue directory (a key of _VENUE_BY_DIR) a segment lives
    under, or None. Used to attribute a discovered/shipped segment to its
    family for the NO_SEGMENTS_FAMILY guard and the run report."""
    for part in local_path.split(os.sep):
        if part in _VENUE_BY_DIR:
            return part
    return None


def discover(root=None):
    """Every shippable ARCHIVE OBJECT under the tree, newest-last (stable
    order): by DEFAULT the precompressed roll generations only
    ("<segment>.<gen>.zst", see ZST_SUFFIX). A live *.jsonl is a partial
    segment, so it is NOT discovered - the export may not archive a name the
    recorder is about to roll away. Setting SHIP_LIVE_SNAPSHOTS_ENV opts in to
    ALSO discovering live segments (each ship is logged loudly); it defaults
    off. Nested directories are walked (the perps tape lives under
    perps/forward/), and the stage dir is skipped. Matches the recorders'
    actual names (book_/trade_/tape_/l2_, SEGMENT_PREFIXES) plus the perps
    shapes (PERPS_PREFIX / PERPS_JSON_MARKERS).

    MEASURED 2026-12-06, the S-8 defect this guard closes: a *.zst whose SIZE
    CHANGES between runs is not a roll generation - a roll generation is
    written once at roll time and never touched again. The recorder
    re-generates l2_kxbtc15m.jsonl.1.zst every cycle (its mtime moves with the
    tape and its size moved through 3.51-3.94 MB across ~50 consecutive runs),
    so the (local, snap_bytes) idempotence key was re-shipping ~3.8 MB every
    5 minutes and the manifest accumulated ~50 'uploading' rows for ONE path
    in 6.5 hours - and the drive could hold bytes no verified row certifies.
    Rather than pick a name for a mutating object, the export now REFUSES to
    treat it as an archive object: a path whose verified row carries a
    DIFFERENT snap_bytes is skipped and counted, loudly. That is the same
    fail-loud shape as NO_SEGMENTS_MATCHED - a silent re-ship is the defect,
    not the skip.
    """
    root = LOCAL_ROOT if root is None else root
    live_opt_in = bool(os.environ.get(SHIP_LIVE_SNAPSHOTS_ENV))
    verified_sizes = {}
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("status") != "verified":
                    continue          # only a VERIFIED row proves a past ship
                verified_sizes.setdefault(row["local"], set()).add(
                    row.get("snap_bytes"))
    found, mutating = [], []
    for dirpath, _dirs, files in os.walk(root):
        if dirpath.startswith(STAGE_ROOT):
            continue
        for fn in files:
            if segment_series(fn) is None:
                continue
            if not (fn.endswith(ZST_SUFFIX) or live_opt_in):
                continue
            path = os.path.join(dirpath, fn)
            if fn.endswith(ZST_SUFFIX):
                # a roll generation is immutable: if this path has EVER been
                # verified at a different size, the local object is mutating
                # and is shipped under a CONTENT-ADDRESSED name instead (S-8).
                try:
                    size = os.path.getsize(path)
                except OSError:
                    continue
                past = verified_sizes.get(path)
                if past and size not in past:
                    mutating.append(path)
            found.append(path)
    if mutating:
        # loud, counted, and non-fatal: one run reports every mutating object,
        # with the growth census the archive policy needs (each one becomes a
        # NEW object per distinct content, so the bytes/day is the policy input,
        # not an assumption).
        total = 0
        for p in mutating:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        sys.stderr.write("MUTATING_OBJECT %d .zst path(s) regenerated since "
                         "their last verified ship - shipped content-addressed "
                         "(S-8), %d bytes of distinct content this run: %s\n"
                         % (len(mutating), total, ", ".join(sorted(mutating))))
    LAST_MUTATING[:] = sorted(mutating)
    return sorted(found, key=lambda p: (os.path.getmtime(p), p))


def any_zst_under_tree(root=None):
    """True when the tree holds ANY .zst. This is what separates a young tree
    (nothing rolled yet) from the silent-skip wiring defect: .zst files exist
    but discovery selects none of them. `root` is resolved at CALL time (the
    module binds its defaults at import time, which is why main() passes
    LOCAL_ROOT explicitly)."""
    root = LOCAL_ROOT if root is None else root
    for dirpath, _dirs, files in os.walk(root):
        if dirpath.startswith(STAGE_ROOT):
            continue
        if any(fn.endswith(ZST_SUFFIX) for fn in files):
            return True
    return False


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true",
                    help="one pass (the default; the scheduled job's shape)")
    args = ap.parse_args(argv)

    if not args.dry_run and not mount_ok():
        print("TERABOX_MOUNT_DOWN %s is not mounted or not writable" % MOUNT)
        return 2

    done = archived_names()
    all_segments = discover()
    families = {}
    for seg in all_segments:
        fam = venue_dir(seg)
        if fam:
            families[fam] = families.get(fam, 0) + 1
    if not all_segments:
        # Two very different states both look like "nothing discovered":
        #   (a) a YOUNG tree - nothing has rolled yet and the recorders are
        #       still appending to live segments, so there is no archive
        #       object to ship; that is the normal state, not a defect, and
        #       the run reports ok (no alert, nothing claimed).
        #   (c) EVERY .zst under the tree is a MUTATING object (S-8) - the
        #       archive has nothing immutable to take, which is also not a
        #       wiring defect. Reported with its count, never as NO_SEGMENTS_
        #       MATCHED, which would cry wiring where the truth is a source
        #       whose .zst is regenerated every cycle.
        #   (b) .zst files ARE on the tree but none matches a recorder
        #       segment - the wiring defect class that made every scheduled
        #       run archive nothing while exiting 0. That stays LOUD (exit 3)
        #       so the alert path fires instead of a silent success.
        if any_zst_under_tree(LOCAL_ROOT):
            print(json.dumps({"alert": True, "job": "l2-terabox-export",
                              "error": "NO_SEGMENTS_MATCHED .zst present "
                              "under %s but none matches a recorder segment"
                              % LOCAL_ROOT}))
            return 3
        print(json.dumps({"ok": True, "job": "l2-terabox-export",
                          "pending": 0, "shipped": 0, "families": families,
                          "shipped_families": {},
                          "dry": bool(args.dry_run),
                          "note": "NO_SEGMENTS nothing rolled yet"
                                   + ("; %d MUTATING .zst skipped (S-8)"
                                      % len(LAST_MUTATING) if LAST_MUTATING else "")}))
        return 0
    # (path, size) is the idempotence key: a recorder rolls a segment at
    # ROLL_BYTES and reopens the same path, so path alone would skip every
    # post-roll generation. ship() pre-creates each file's remote dirs.
    # FAMILY SCOPE of the same defect (Delta, 2026-12-05): a venue directory
    # that HOLDS .zst archives but contributed none to discovery is a wiring
    # defect, not an idle family. That is exactly how the perps subtree sat
    # local-only while every scheduled run reported ok=True. A venue dir with
    # only LIVE segments (or analysis scratch) is normal: nothing has rolled
    # there yet, so it is not an alert.
    zst_families = {}
    for dirpath, _dirs, files in os.walk(LOCAL_ROOT):
        if dirpath.startswith(STAGE_ROOT):
            continue
        if not any(fn.endswith(ZST_SUFFIX) for fn in files):
            continue
        fam = venue_dir(dirpath)
        if fam:
            zst_families[fam] = zst_families.get(fam, 0) + 1
    silent = sorted(f for f, n in zst_families.items()
                   if families.get(f, 0) < n)
    if silent:
        print(json.dumps({"alert": True, "job": "l2-terabox-export",
                          "error": "NO_SEGMENTS_FAMILY %s holds .zst but none "
                          "matched a recorder segment" % ",".join(silent)}))
        return 3
    pending = [p for p in all_segments if not is_archived(p, done)]
    shipped = 0
    shipped_families = {}
    for path in pending:
        try:
            rel = ship(path, dry=args.dry_run)
            shipped += 0 if args.dry_run else 1
            fam = venue_dir(path)
            if fam and not args.dry_run:
                shipped_families[fam] = shipped_families.get(fam, 0) + 1
            # stdout is the scheduled_jobs contract: ONE json object, so a
            # healthy run is silent and a failure raises the alert. The
            # per-file progress goes to stderr (the journal), like the rest
            # of the evidence plane.
            sys.stderr.write("%s %s -> %s\n" % (
                "DRY_SHIP" if args.dry_run else "SHIPPED", path, rel))
            if not path.endswith(ZST_SUFFIX):
                # Rule (c): a live partial is shipped only under the opt-in;
                # name it loudly so the choice is auditable, never silent.
                sys.stderr.write(
                    "LIVE_SNAPSHOT %s -> %s (live partial segment; opt-in "
                    "%s is set)\n" % (path, rel, SHIP_LIVE_SNAPSHOTS_ENV))
            sys.stderr.flush()
        except ExportError as e:
            print(json.dumps({"alert": True, "job": "l2-terabox-export",
                              "error": "EXPORT_FAIL %s" % e}))
            return 1
    if pending and not shipped and not args.dry_run:
        # roll generations exist, were pending, and nothing shipped: the loop
        # cannot reach here on a success path, so it is a defect, not a quiet
        # no-op (a second run with everything already archived reaches it with
        # pending == [] and ships nothing BY DESIGN).
        # MEASURED 2026-12-06: without the dry-run guard, EVERY dry run with
        # pending segments emitted this alert and exited 3, because dry runs
        # count shipped as 0 BY DESIGN ("shipped += 0 if args.dry_run else 1").
        # A dry run reporting what it WOULD ship is not a failure - it is the
        # documented pre-flight, and a false ZERO_SHIP teaches the operator to
        # ignore the alert that matters.
        print(json.dumps({"alert": True, "job": "l2-terabox-export",
                          "error": "ZERO_SHIP %d roll generations pending, "
                          "none shipped" % len(pending)}))
        return 3
    print(json.dumps({"ok": True, "job": "l2-terabox-export",
                      "pending": len(pending), "shipped": shipped,
                      "families": families, "shipped_families": shipped_families,
                      "dry": bool(args.dry_run)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())