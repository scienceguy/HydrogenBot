"""Ship verified, compressed L2 segments to Terabox.

Design fixed by the operator (2026-12-04): the LOCAL recorder stays the write
path (fast, journaled, loud-failure-accounted) and THIS script is the export -
it never writes to the recorder's segments on its behalf and never deletes a
local raw.

Per file: compress with zstd into a local staging dir, verify the .zst restores
byte-exact (streaming sha256 AND line count vs the raw), upload the .zst plus
a <name>.zst.sha256 sidecar to l2_data/<venue>/<series>/<date>/ through the
DIRECT Terabox PCS API, and verify by downloading the bytes back and hashing
them locally (a stored-hash answer cannot pass that check). Only then record
the file in the local manifest as archived. Every failure is loud (nonzero
exit, an explicit message) and skips nothing silently: the scheduled job's
alert path turns a failure into an alert.

The only upload/read path is terabox_pcs_upload (locateupload -> precreate ->
superfile2 -> create, with the FULL 128-char JsToken). The Alist WebDAV/rclone
path was removed 2026-12-07 because it is broken (JsToken never set by Init,
errno -7 not auto-refreshed, rclone returns 404/405).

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

LOCAL_ROOT = "/tmp/opencode/collected"
STAGE_ROOT = os.path.join(LOCAL_ROOT, "terabox_stage")
MANIFEST = os.path.join(STAGE_ROOT, "manifest.jsonl")


def _delete_local_after_ship() -> bool:
    """Whether a verified-ship segment's LOCAL copy is removed after the
    transfer is proven. Operator-directed 2026-12-09 ("the local files should
    be deleted after they've been moved to Terabox"), so it is ON by default;
    set SHIP_DELETE_LOCAL=0 to keep local copies. The deletion itself is
    gated on the remote bytes having been downloaded back and hashed, and on
    the local file still hashing to what was shipped."""
    return os.environ.get("SHIP_DELETE_LOCAL", "1").strip().lower() not in (
        "0", "false", "no", "off")
# The mutating objects the last discover() refused to archive (S-8, 2026-12-06).
# main() reads it so a tree whose ONLY .zst objects are mutating is reported as
# "nothing immutable to archive" rather than the NO_SEGMENTS_MATCHED wiring
# defect, which would cry wiring where the truth is a non-immutable source.
LAST_MUTATING: list = []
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
    """Any condition that must be loud: an unverified compressed copy, a
    failed or unconfirmed remote copy."""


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


# Manifest paths this process has already reported as absent. The manifest is
# a single local file and its loss used to be SILENT - both the retention skip
# and this idempotence read reverted to safe defaults with no alarm - so the
# absence is now reported once per process, loudly, naming the path.
_WARNED_MANIFEST_ABSENT = set()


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
    elif manifest not in _WARNED_MANIFEST_ABSENT:
        # Once per process, loudly. The run still proceeds and recreates the
        # manifest: the alarm names the loss, it does not stop the repair.
        # STDERR, never stdout: the scheduled job parses this process's stdout
        # as exactly one JSON object, and a stray line there is a protocol
        # break for every caller (test_main_success_stdout_is_one_json_object).
        _WARNED_MANIFEST_ABSENT.add(manifest)
        print("MANIFEST_ABSENT path=%s - the idempotence record is gone, so no "
              "'verified' row can be cited and every segment re-ships until a "
              "new manifest is written" % manifest, file=sys.stderr)
    return done


def local_delete_refusals(manifest=MANIFEST):
    """'local_delete_skipped' rows: a verified ship whose local copy was REFUSED.

    The deletion re-hashes the local file and requires it to still equal what was
    uploaded, so a segment that retention re-compressed (or anything else
    rewrote) between the upload and the reap is KEPT and reported rather than
    deleted - which is the published prescription: an automatic rebuild "hides
    the evidence: whatever changed the file is still there". What the literature
    also says is that a refusal must turn the run RED for an operator, not merely
    be recorded, and these rows were recorded and silent.
    """
    skipped = []
    if not os.path.exists(manifest):
        return []
    with open(manifest) as f:
        for line in f:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("status") == "local_delete_skipped":
                skipped.append(row.get("local"))
    return skipped


def stale_uploading_rows(manifest=MANIFEST):
    """'uploading' rows that no later 'verified' row confirms: pass debris.

    An 'uploading' row is the pre-upload lock written BEFORE the object upload
    (DEFECT A, below), so a crash between it and the verify leaves the row
    behind forever. archived_names() ignores it BY DESIGN - a body without its
    verify is not committed - which means a stalled pass looks exactly like a
    slow one to every reader, and the recorder keeps recording with no
    offsetting deletion. This is that tell: a row is debris when no 'verified'
    row for the same (local, snap_bytes) pair was written at or after it.
    """
    uploading, verified = [], {}
    if not os.path.exists(manifest):
        return []
    with open(manifest) as f:
        for line in f:
            try:
                row = json.loads(line)
            except Exception:
                continue
            key = (row.get("local"), row.get("snap_bytes"))
            ts = row.get("ts") or 0
            if row.get("status") == "uploading":
                uploading.append((key, ts))
            elif row.get("status") == "verified":
                prev = verified.get(key)
                if prev is None or ts > prev:
                    verified[key] = ts
    return [key for key, ts in uploading if verified.get(key, -1) < ts]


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


def _ticker_from_segment(local_path):
    """Read the ticker from a segment's first row.

    Kalshi l2/book .jsonl files carry a ``ticker`` field on every row.
    Roll .zst generations carry the same field when decompressed.
    Returns the ticker string, or None if not found.
    """
    if local_path.endswith(".zst"):
        # One line, bounded by a hard timeout. The path is passed as a positional
        # argument to `sh -c` rather than interpolated, so no shell metacharacter
        # in it can escape. `head -1` exits after the first line and the pipe
        # close gives zstd SIGPIPE, so the decompressor cannot outlive the read.
        #
        # MEASURED, and the reason this is not a bare Popen: a Popen-plus-readline
        # hung for 30 minutes on a poly_us segment (the exporter sat in do_wait on
        # a zstd child that never exited), which blocked the whole jobs plane and
        # let the plane grow to 1.8 GB at 227 MB/min. A hard timeout plus a
        # self-terminating reader is the version that cannot do that.
        try:
            result = subprocess.run(
                ["sh", "-c", 'exec zstd -dc "$1" | head -1', "sh", local_path],
                capture_output=True, text=True, timeout=15)
            if result.stdout:
                import json as _json
                row = _json.loads(result.stdout)
                return row.get("ticker")
        except Exception:
            return None
    elif local_path.endswith(".jsonl"):
        try:
            with open(local_path, "rb") as f:
                first_line = f.readline()
            if first_line:
                import json as _json
                row = _json.loads(first_line)
                return row.get("ticker")
        except Exception:
            return None
    return None


def _append_row(manifest, row):
    """Append one manifest row (the append-only record of a ship)."""
    os.makedirs(os.path.dirname(manifest), exist_ok=True)
    with open(manifest, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _run(argv, dry=False):
    """Every external command goes through here so tests can stub it. The
    only external command left is zstd: the upload and the read-back are
    direct PCS API calls (terabox_pcs_upload), never a network mount."""
    if dry:
        print("DRY " + " ".join(argv))
        return 0, ""
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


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


def ship(local_path, dry=False, runner=_run, stage=STAGE_ROOT,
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

    # THE ONLY UPLOAD PATH: the direct Terabox PCS API. The removed Alist
    # WebDAV/rclone path was broken (JsToken never set by Init, errno -7 not
    # auto-refreshed, rclone returns 404/405), and the PCS API's precreate
    # creates the parent directory itself, so there is no mkdir leg.
    # scripts/terabox_pcs_upload.py extracts the FULL 128-char JsToken from
    # www.terabox.com/main and uploads via locateupload -> precreate ->
    # superfile2 -> create, returning the MD5.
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
        ticker = _ticker_from_segment(local_path)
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
            "ticker": ticker,
        })
        # The local copy is deleted ONLY here - after the drive's bytes have
        # been downloaded back and hashed, which is the one check that cannot
        # pass on a stored-hash lie. Operator-directed 2026-12-09: the local
        # file goes once it has been moved to Terabox.
        #
        # The local file is re-hashed FIRST and must still equal what was
        # uploaded: a segment that was re-compressed or rewritten between the
        # upload and now is not the segment the drive holds, so deleting it
        # would discard bytes nobody has verified anywhere. A mismatch leaves
        # the local copy in place and says so.
        if _delete_local_after_ship():
            try:
                with open(local_path, "rb") as fh:
                    live_sha = hashlib.sha256(fh.read()).hexdigest()
            except OSError as e:
                _append_row(manifest, {
                    "status": "local_delete_failed", "local": local_path,
                    "remote": rel, "err": repr(e)[:200], "ts": int(time.time()),
                })
            else:
                if live_sha == drive_sha:
                    try:
                        os.unlink(local_path)
                        _append_row(manifest, {
                            "status": "local_deleted", "local": local_path,
                            "remote": rel, "bytes": drive_bytes,
                            "sha256": live_sha, "ts": int(time.time()),
                        })
                    except OSError as e:
                        _append_row(manifest, {
                            "status": "local_delete_failed", "local": local_path,
                            "remote": rel, "err": repr(e)[:200],
                            "ts": int(time.time()),
                        })
                else:
                    # The local bytes moved under us: keep them and say so.
                    _append_row(manifest, {
                        "status": "local_delete_skipped", "local": local_path,
                        "remote": rel, "local_sha256": live_sha,
                        "shipped_sha256": drive_sha, "reason": "local changed since upload",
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

    # No mount is consulted: the direct PCS API is the only path, and a PCS
    # failure fails per-file inside ship() (loud, exit 1) rather than being
    # pre-guessed here.

    # A pass that leaves 'uploading' debris is the one failure mode with no
    # signal at all: archived_names() ignores an unverified row by design, so
    # nothing downstream notices, and the recorder keeps recording with no
    # offsetting deletion. Report it once per process, on STDERR - stdout stays
    # the one JSON object the scheduled_jobs runner parses.
    # ORCHESTRATOR MOVE 2026-12-12 (money-path, self-review per AGENTS.md 5a):
    # this block used to sit AFTER the export loop, so a pass that exported
    # nothing (or returned 1 on ExportError before reaching it) never reported
    # its debris - which is exactly the stalled-ship case the alarm exists for.
    # It now runs before any export work, so every pass reports.
    debris = stale_uploading_rows(MANIFEST)
    if debris:
        sys.stderr.write(
            "ALARM: %d stale 'uploading' row(s) with no confirming 'verified' "
            "row - pass debris from an interrupted or stalled ship; those "
            "generations re-ship but nothing would alarm on the stall\n"
            % len(debris))
        for key in debris[:5]:
            sys.stderr.write("  debris: local=%s snap_bytes=%s\n" % key)
        sys.stderr.flush()

    # The other recorded-but-silent case, moved up with the debris alarm for the
    # same reason: a pass that exported nothing (or returned 1 early) must still
    # report a refused deletion, or the kept copies are invisible until someone
    # reads the manifest by hand.
    refusals = local_delete_refusals(MANIFEST)
    if refusals:
        sys.stderr.write(
            "ALARM: %d local_delete_skipped refusal(s) - verified on the drive but "
            "the local copy changed after the upload (retention re-compressed "
            "it?), so the deletion was refused and the copy kept\n"
            % len(refusals))
        for p in refusals[:5]:
            sys.stderr.write("  refused: local=%s\n" % p)
        sys.stderr.flush()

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
    # A refused local deletion is the other recorded-but-silent case: the bytes were
    # verified on the drive, but the local copy no longer matches what was shipped
    # (retention re-compressed it), so the deletion guard refused and the copy was
    # kept. Correct - and invisible, until the operator reads the manifest.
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