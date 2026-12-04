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
RCLONE_REMOTE = "terabox"
REMOTE_ROOT = "l2_data"
ZSTD = "zstd"

# venue mapping from the local tree's directory to the guide's layout
_VENUE_BY_DIR = {"kalshi_depth": "kalshi", "poly_us": "polymarket_us"}

# The recorder units' ACTUAL segment names (kalshi_depth_recorder.py:229 writes
# "<kind>_<series>.jsonl" with kind in {book, trade}; poly_us_recorder.py:55-56
# writes book_continuous.jsonl / tape_continuous_trades.jsonl). Delta's audit
# found the export matched only an "l2_" prefix that no recorder emits, so
# scheduled runs archived NOTHING while exiting 0. l2_ stays accepted for
# backfill/compat; anything unprefixed (e.g. analysis scratch) is excluded.
SEGMENT_PREFIXES = ("l2_", "book_", "trade_", "tape_")


def segment_series(name):
    """The series part of a recorder segment name, or None if not a segment."""
    if not name.endswith(".jsonl"):
        return None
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
    """The guide's layout: l2_data/<venue>/<series>/<date>/<name>."""
    parts = local_path.split(os.sep)
    name = os.path.basename(local_path)
    series = segment_series(name)
    if series is None:
        raise ExportError("not an l2 segment: %s" % local_path)
    venue = None
    for part in parts:
        if part in _VENUE_BY_DIR:
            venue = _VENUE_BY_DIR[part]
            break
    if venue is None:
        raise ExportError("no venue mapping in path: %s" % local_path)
    date = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(local_path)))
    return "%s/%s/%s/%s/%s.zst" % (REMOTE_ROOT, venue, series, date, name[:-len(".jsonl")])


def archived_names(manifest=MANIFEST):
    """The local manifest is the idempotence source of truth (it works with
    the mount down)."""
    done = set()
    if os.path.exists(manifest):
        with open(manifest) as f:
            for line in f:
                try:
                    done.add(json.loads(line)["local"])
                except Exception:
                    continue
    return done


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
    """sha256 of the .zst AS THE DRIVE RETURNS IT. This WebDAV remote has no
    checksum support, so the only verification that cannot pass a same-size
    corruption is hashing the bytes the drive hands back; the sidecar shipped
    next to the .zst is the recorded digest of what was sent."""
    rc, out = runner(["rclone", "cat", "%s:%s" % (RCLONE_REMOTE, rel)], dry=dry)
    if dry:
        return ""
    if rc != 0:
        raise ExportError("rclone cat failed rc=%d for %s" % (rc, rel))
    data = out if isinstance(out, bytes) else out.encode()
    return hashlib.sha256(data).hexdigest()


def ship(local_path, dry=False, runner=_run, mount=MOUNT, stage=STAGE_ROOT,
         manifest=MANIFEST):
    """Compress, verify, copy, verify remotely, record. Returns the remote
    path, or raises ExportError (loud) on any failure. The local raw is NEVER
    deleted here - retention owns local pruning."""
    name = os.path.basename(local_path)
    rel = remote_path_for(local_path)
    if dry:
        # Report only: the dry runner writes no .zst, so compressing would
        # leave the verify steps hashing a missing file.
        sys.stderr.write("DRY_SHIP %s -> %s\n" % (local_path, rel))
        return rel
    os.makedirs(stage, exist_ok=True)
    zst = os.path.join(stage, name + ".zst")

    rc, out = runner([ZSTD, "-q", "-f", "-o", zst, local_path], dry=dry)
    if rc != 0:
        raise ExportError("compress failed rc=%d %s: %s" % (rc, local_path, out.strip()[:200]))

    raw_sha, raw_lines = sha256_and_lines(local_path)
    zst_sha, zst_lines = sha256_and_lines_zst(zst)
    if (zst_sha, zst_lines) != (raw_sha, raw_lines):
        raise ExportError(
            "verify failed %s: sha/lines %s/%d vs %s/%d"
            % (name, zst_sha[:12], zst_lines, raw_sha[:12], raw_lines))

    rc, out = runner(["rclone", "copy", zst, "%s:%s" % (RCLONE_REMOTE, rel.rsplit("/", 1)[0])],
                     dry=dry)
    if rc != 0:
        raise ExportError("rclone copy failed rc=%d %s: %s" % (rc, rel, out.strip()[:200]))

    # This WebDAV remote has NO checksum support, so a size-only listing cannot
    # detect a same-size corruption. Ship the .zst's sha in a sidecar next to
    # it, then verify by hashing the bytes the drive hands back: that is the
    # only check that cannot pass either a same-size corruption or a backend
    # reporting a stored hash it does not have.
    zst_sha = sha256_file(zst)
    sidecar = zst + ".sha256"
    with open(sidecar, "w") as f:
        f.write("%s  %s\n" % (zst_sha, os.path.basename(zst)))
    rc, out = runner(["rclone", "copy", sidecar, "%s:%s.sha256" % (RCLONE_REMOTE, rel)],
                     dry=dry)
    if rc != 0:
        raise ExportError("sidecar copy failed rc=%d %s: %s" % (rc, rel, out.strip()[:200]))

    got = remote_sha256(rel, runner=runner, dry=dry)
    if got != zst_sha:
        raise ExportError(
            "remote bytes differ for %s: sidecar says %s, drive returned %s"
            % (rel, zst_sha[:12], got[:12]))

    if not dry:
        os.makedirs(os.path.dirname(manifest), exist_ok=True)
        with open(manifest, "a") as f:
            f.write(json.dumps({
                "local": local_path,
                "remote": rel,
                "bytes": os.path.getsize(zst),
                "sha256": raw_sha,
                "zst_sha256": zst_sha,
                "lines": raw_lines,
                "ts": int(time.time()),
            }, sort_keys=True) + "\n")
    return rel


def discover(root=LOCAL_ROOT):
    """Every recorder segment under the tree, newest-last (stable order).

    Matches the recorders' actual names (book_/trade_/tape_/l2_, see
    SEGMENT_PREFIXES) - before the 2026-12-04 fix this matched only l2_* and
    therefore found nothing, so scheduled runs shipped nothing.
    """
    found = []
    for dirpath, _dirs, files in os.walk(root):
        if dirpath.startswith(STAGE_ROOT):
            continue
        for fn in files:
            if segment_series(fn) is not None:
                found.append(os.path.join(dirpath, fn))
    return sorted(found, key=lambda p: (os.path.getmtime(p), p))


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
    if not all_segments:
        # No segments at all is a WIRING DEFECT, not an idle run: before the
        # 2026-12-04 prefix fix this was the steady state (recorders emit
        # book_/trade_/tape_ names, the export matched l2_ only) and every
        # scheduled run exited 0 while archiving nothing. Fail loudly so the
        # alert path fires instead of a silent success.
        print(json.dumps({"alert": True, "job": "l2-terabox-export",
                          "error": "NO_SEGMENTS no recorder segments under %s"
                          % LOCAL_ROOT}))
        return 3
    pending = [p for p in all_segments if p not in done]
    shipped = 0
    for path in pending:
        try:
            rel = ship(path, dry=args.dry_run)
            shipped += 0 if args.dry_run else 1
            # stdout is the scheduled_jobs contract: ONE json object, so a
            # healthy run is silent and a failure raises the alert. The
            # per-file progress goes to stderr (the journal), like the rest
            # of the evidence plane.
            sys.stderr.write("%s %s -> %s\n" % (
                "DRY_SHIP" if args.dry_run else "SHIPPED", path, rel))
            sys.stderr.flush()
        except ExportError as e:
            print(json.dumps({"alert": True, "job": "l2-terabox-export",
                              "error": "EXPORT_FAIL %s" % e}))
            return 1
    print(json.dumps({"ok": True, "job": "l2-terabox-export",
                      "pending": len(pending), "shipped": shipped,
                      "dry": bool(args.dry_run)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())