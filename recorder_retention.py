"""Retention for the jsonl recorders: compress cold rotated segments and keep
only the newest N per family. Recorders rotate (RECORDER_ROLL_MB) but had no
retention, which is what filled the disk (2026-12-03 ENOSPC).

Retention runs inside __roll__ and only when a rotation actually happened
(once per ROLL_BYTES of writes), so it is off the per-record write path.
A rotated segment is compressed with zstd, the compressed copy is verified
to decompress to the same line count, and only then is the original deleted.
Older verified compressed segments beyond RECORDER_KEEP_SEGMENTS are deleted
afterwards. The active file is never touched. Each rotation also probes the
filesystem's free space and warns below a threshold (RETENTION_DISK_LOW).

retain_async() runs that whole job on a worker thread instead of the caller's
thread: the recorders call it from an asyncio event loop and one rotation is
worth tens of seconds of blocking (AUDIT 11, 2026-12-04).

ANALYSIS LOCKFILE (Delta, 2026-12-04). A multi-hour analysis over the
evidence plane outlives retention's cold-segment life (keep=3 is ~47 min of
BTC book at the measured 282.6 KB/s, and a restart burns one cold lifetime
per family with zero new bytes), so an analysis can pin the segments it
intends to read. Retention is never blocked by a lock - a lock is an
optimisation, so any read failure falls through to the normal behaviour.

Lock shape (written by ANALYSES, e.g. tools/, never by retention), one JSON
object per lock file /tmp/opencode/analysis/<name>.lock
(RECORDER_LOCK_DIR overrides the directory), written atomically
(tmp + os.replace) and REWRITTEN with a fresh heartbeat_ts on every pass:

    {"analysis": "<name>", "created_ts": <epoch>, "heartbeat_ts": <epoch>,
     "ttl_hours": 6, "pid": <int>, "recorder": "kalshi-depth",
     "segments": ["/abs/path/book_kxbtc15m.jsonl",
                  "/abs/path/book_kxbtc15m.jsonl.1.zst"]}

segments are absolute paths exactly as they appear in family_segments()
plus the active file. The analysis removes its lock on exit (finally:); a
crash leaves the lock file to the TTL. A lock is STALE (ignored, and swept
off disk on the next read so the lock dir cannot grow forever) when its
heartbeat is older than ttl_hours (RECORDER_LOCK_TTL_HOURS, default 6) OR
its pid is dead - a bounded disk hold, never an infinite pin.
"""
import errno
import hashlib
import json
import logging
import os
import subprocess
import threading
import time

DEFAULT_KEEP_SEGMENTS = 3      # active file + newest (N-1) cold segments
DEFAULT_COMPRESS_AGE_HOURS = 0  # 0 = compress as soon as the segment is cold
DEFAULT_MIN_FREE_GB = 2.0      # warn when the recorder volume has less headroom than this
DEFAULT_MIN_FREE_PCT = 15.0    # ...or less than this share of the volume free
DEFAULT_LOCK_DIR = "/tmp/opencode/analysis"  # where analyses write their .lock files
DEFAULT_LOCK_TTL_HOURS = 6.0   # a lock older than this is stale even with a live pid

log = logging.getLogger(__name__)


def keep_segments():
    return int(os.environ.get("RECORDER_KEEP_SEGMENTS", DEFAULT_KEEP_SEGMENTS))


def compress_age_hours():
    return float(os.environ.get("COMPRESS_AGE_HOURS", DEFAULT_COMPRESS_AGE_HOURS))


def min_free_gb():
    return float(os.environ.get("RECORDER_MIN_FREE_GB", DEFAULT_MIN_FREE_GB))


def min_free_pct():
    return float(os.environ.get("RECORDER_MIN_FREE_PCT", DEFAULT_MIN_FREE_PCT))


def lock_dir():
    return os.environ.get("RECORDER_LOCK_DIR", DEFAULT_LOCK_DIR)


def lock_ttl_hours():
    return float(os.environ.get("RECORDER_LOCK_TTL_HOURS", DEFAULT_LOCK_TTL_HOURS))


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        # ESRCH: no such process. EPERM: it exists but is not ours.
        return e.errno == errno.EPERM
    return True


def adopt_orphan_zst(path):
    """Adopt a pre-convention orphan <base>.zst as <base>.0.zst so
    family_segments() sees it as the OLDEST segment: it is counted against
    keep, so the keep loop (zsts[keep:]) deletes it LAST, never pruning the
    two live orphans (93.9MB and 34.6MB, 2026-12-03) while
    .pre_intfix.zst archives stay invisible. EXACT-NAME match only: any other
    suffixed archive is deliberate and stays untouched. A rename failure is
    not retention's business: the orphan simply stays unmanaged."""
    try:
        src = os.path.join(
            os.path.dirname(path) or ".", os.path.basename(path) + ".zst")
        dst = src[:-4] + ".0.zst"
        if os.path.exists(src) and not os.path.exists(dst):
            os.replace(src, dst)
    except OSError:
        pass


def read_locks():
    """The absolute paths pinned by LIVE analysis locks, one pass over the
    lock dir (RECORDER_LOCK_DIR). Every stale lock (heartbeat older than its
    ttl_hours, RECORDER_LOCK_TTL_HOURS as the default, OR a dead pid) is
    swept off disk here so the lock dir cannot grow forever.
    NEVER RAISES: a lock is an optimisation, so a missing dir, an unreadable
    or malformed lock yields no pins and retention proceeds normally."""
    pinned = set()
    try:
        now = time.time()
        default_ttl = lock_ttl_hours()
        for name in os.listdir(lock_dir()):
            if not name.endswith(".lock"):
                continue
            p = os.path.join(lock_dir(), name)
            try:
                with open(p, "r") as f:
                    lock = json.load(f)
                if not isinstance(lock, dict):
                    continue
                hb = float(lock.get("heartbeat_ts", 0.0))
                ttl_h = float(lock.get("ttl_hours", default_ttl))
                segments = lock.get("segments") or []
                if _pid_alive(lock.get("pid")) and now - hb < ttl_h * 3600.0:
                    pinned.update(
                        os.path.abspath(s) for s in segments
                        if isinstance(s, str)
                    )
                else:
                    os.unlink(p)  # stale: ignored AND swept
            except (OSError, ValueError, TypeError, AttributeError):
                continue  # a bad lock pins nothing and is never deleted
    except OSError:
        pass
    return pinned


def check_headroom(path, log_fn=None):
    """Bounded disk-headroom probe for the evidence plane: warn once per rotation
    when the recorder's volume drops under max(RECORDER_MIN_FREE_GB,
    RECORDER_MIN_FREE_PCT% of the volume). Called only from retain(), i.e. on
    the rotation cadence, never from a per-record write path.
    Never raises; never deletes anything (deleting data is retention's job).
    """
    msg = None
    try:
        st = os.statvfs(os.path.dirname(path) or ".")
        free_gb = (st.f_bavail * st.f_frsize) / (1024.0 ** 3)
        # GAP 2026-12-04: an absolute 2GiB floor never fired on a 96GiB
        # volume sitting at 90-95% used, i.e. exactly when recorder writes
        # started failing with ENOSPC. The effective threshold is the larger
        # of the absolute floor and a share of the volume, so it fires
        # BEFORE the writes fail. Both stay env-overridable.
        total_gb = (st.f_blocks * st.f_frsize) / (1024.0 ** 3)
        threshold = max(min_free_gb(), total_gb * min_free_pct() / 100.0)
        if free_gb < min_free_gb():
            if log_fn:
                log_fn("RETENTION_DISK_REFUSE free=%.1fGiB below minimum 2.0GiB; "
                       "compression refused, raw kept" % free_gb)
            return False
        if free_gb < threshold:
            if log_fn:
                log_fn("RETENTION_DISK_REFUSE free=%.1fGiB below 15%% threshold "
                       "(%.1fGiB); compression refused, raw kept" % (free_gb, threshold / total_gb * 100.0))
            return False
        msg = "RETENTION_DISK_LOW free=%.1fGiB threshold=%.1fGiB path=%s" % (
            free_gb, threshold, path)
    except OSError:
        return
    # After the gate passes — fall through to existing warning path
    if log_fn:
        log_fn(msg)
    else:
        # lastResort handler sends WARNING to stderr -> journal, so recorders
        # work without configuring logging.
        log.warning(msg)


def _count_lines(path):
    """Count NEWLINE-TERMINATED rows, matching _count_lines_zst.

    Measured defect this fixes (2026-12-05): iterating a binary file counts a
    torn last line as a row while the zstd counter counts newlines, so a
    segment with a torn tail never verified - RETENTION_VERIFY_FAIL - and
    retention then refused to compress it FOREVER, leaving raw files on disk
    while every other family was pruned. Counting the same thing on both sides
    lets the torn tail stay loud (RETENTION_TAIL_TORN) without stalling
    retention; the torn row itself is already marked and counted.
    """
    n = 0
    with open(path, "rb") as f:
        for line in f:
            if line.endswith(b"\n"):
                n += 1
    return n


def _count_lines_zst(zst_path, zstd_bin):
    """Count newlines in the decompressed segment WITHOUT buffering it.

    This runs inside compress_segment, i.e. inside retain -> __roll__ -> _fh
    on the recorder's write path. The old subprocess.run(stdout=PIPE) held a
    whole 400MB decompressed segment in RAM (~400MB RSS spike, measured
    2026-12-04) for a count that is needed once per rotation. Streaming keeps
    RSS flat at the 1MB read buffer. A nonzero zstd exit still raises
    (CalledProcessError is a SubprocessError), so an unverified compressed copy
    is never treated as verified.
    """
    n = 0
    proc = subprocess.Popen(
        [zstd_bin, "-dc", zst_path], stdout=subprocess.PIPE
    )
    if proc.stdout is None:  # pragma: no cover - Popen with a pipe always sets it
        raise OSError("no stdout pipe from zstd")
    try:
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):
            n += chunk.count(b"\n")
    finally:
        proc.stdout.close()
        returncode = proc.wait()
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, [zstd_bin, "-dc", zst_path])
    return n


def _ends_with_newline(path, block=65536):
    """True when the file's last byte is a newline (or the file is empty).

    A segment whose last line is torn means a process died mid-write. Retention
    cannot repair it - the row is gone - but it must be LOUD at the moment the
    segment is frozen, because verify_capture.py only reports it after the fact
    (book_kxbtc15m.jsonl.0.zst carried exactly one torn tail: line 25,036,333).
    """
    with open(path, "rb") as fh:
        if fh.seek(0, 2) == 0:
            return True
        fh.seek(-min(block, fh.tell()), 1)
        return fh.read().endswith(b"\n")


def compressor_ok(zstd_bin="zstd"):
    """False when zstd is unavailable: retention must then be a no-op, never
    a reason to delete or to raise inside a recorder write path."""
    try:
        subprocess.run(
            [zstd_bin, "--version"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def compress_segment(raw_path, log=None, zstd_bin="zstd"):
    """Compress raw_path to raw_path + ".zst", verify the line count, and only
    then unlink raw_path. Returns True when the raw file is gone. Any failure
    keeps the raw file (the uncompressed segment is the honest record)."""
    zst_path = raw_path + ".zst"
    try:
        if os.path.exists(zst_path):
            os.unlink(zst_path)
        if not _ends_with_newline(raw_path):
            if log:
                log("RETENTION_TAIL_TORN path=%s (a process died mid-write; "
                    "the last row is incomplete and stays incomplete)" % raw_path)
        before = _count_lines(raw_path)
        subprocess.run(
            [zstd_bin, "-q", "-f", "-3", raw_path, "-o", zst_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3600, check=True,
        )
        after = _count_lines_zst(zst_path, zstd_bin)
        if after != before:
            if log:
                log("RETENTION_VERIFY_FAIL path=%s raw_lines=%d zst_lines=%d"
                    % (raw_path, before, after))
            os.unlink(zst_path)
            return False
        if before == 0:
            if log:
                log("RETENTION_ZEROBYTE path=%s (raw segment is empty; "
                    "compression refused, raw kept for manual review)" % raw_path)
        os.unlink(raw_path)
        # fsync containing dir after unlink for crash-consistency (R5)
        try:
            dirfd = os.open(os.path.dirname(raw_path) or ".", os.O_RDONLY | os.O_DIRECTORY)
            os.fsync(dirfd)
            os.close(dirfd)
        except OSError:
            pass  # best-effort only; do not block deletion on fsync failure
        return True
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log("RETENTION_COMPRESS_FAIL path=%s err=%r" % (raw_path, e))
        try:
            if os.path.exists(zst_path):
                os.unlink(zst_path)
        except OSError:
            pass
        return False


def _note(sink, msg):
    """A retention failure must be visible: the caller's log sink first (each
    recorder's own recorder.log), the module logger - lastResort sends ERROR to
    stderr, i.e. the journal - when there is none or it itself fails."""
    if sink:
        try:
            sink(msg)
            return
        except Exception:
            pass
    log.error(msg)


_RETAIN_RUNNING = set()
# The live worker thread per path, so a caller (or a test) can join it
# deterministically instead of polling the filesystem for the .zst.
_RETAIN_THREADS = {}
_RETAIN_LOCK = threading.Lock()


def retain_async(path, log=None, zstd_bin="zstd"):
    """Run retain() for ONE family on a worker thread, never on the caller's
    thread. Recorders call this from __roll__ -> _fh on their asyncio event
    loop, where one rotation was worth tens of seconds of loop stall
    (AUDIT 11, Delta, 2026-12-04: ~30s for a 4.3GB rotation against a
    websockets 8MB max_size buffer that overflows in ~4.7s at ~1700 records/s
    - one reconnect and a gap in the irreplaceable evidence stream).

    The caller has already renamed path -> path.1 and closed its handle, so
    only COLD segments are read/unlinked and the active file never waits.
    One thread per family at a time: two rotations of the same family would
    race on the same path.N files. A skipped call is not a loss - the next
    rotation's sweep compresses every cold segment of the family anyway. A
    failure to spawn is logged, never silent: that segment stays raw and the
    next rotation picks it up.
    """
    with _RETAIN_LOCK:
        if path in _RETAIN_RUNNING:
            return _RETAIN_THREADS.get(path)
        _RETAIN_RUNNING.add(path)

    def _work():
        try:
            retain(path, log=log, zstd_bin=zstd_bin)
        except Exception as e:  # a dying thread must never fail silently
            _note(log, "RETENTION_ERROR path=%s err=%r" % (path, e))
        finally:
            with _RETAIN_LOCK:
                _RETAIN_RUNNING.discard(path)
                _RETAIN_THREADS.pop(path, None)

    try:
        t = threading.Thread(
            target=_work, name="retain-%s" % os.path.basename(path),
            daemon=True,
        )
        with _RETAIN_LOCK:
            _RETAIN_THREADS[path] = t
        t.start()
        return t
    except Exception as e:
        _note(log, "RETENTION_SPAWN_FAIL path=%s err=%r" % (path, e))
        with _RETAIN_LOCK:
            _RETAIN_RUNNING.discard(path)


def family_segments(path):
    """Cold segments of ONE family: base path is the active file, .N (and
    .N.zst) are the rotated ones, .1 being the newest."""
    out = {}
    for name in os.listdir(os.path.dirname(path) or "."):
        prefix = os.path.basename(path) + "."
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        if not rest:
            continue
        head, zst = (rest[:-4], True) if rest.endswith(".zst") else (rest, False)
        if not head.isdigit():
            continue
        out.setdefault(int(head), {})["compressed" if zst else "raw"] = name
    return out


def ensure_line_terminated(path, log=None):
    """Repair a tape whose last line is incomplete.

    A process killed mid-write leaves the active file ending without a
    newline. The next append would then GLUE the first new row onto that
    partial row, silently destroying both - and the offline verifier would
    only see one corrupt line instead of two. Measured on this host:
    book_kxbtc15m.jsonl.0.zst ends mid-JSON (that generation was compressed
    from a raw file that ended without a newline), which is exactly the
    partial-line hazard this removes. Repairing means writing the missing
    newline, which keeps the partial row as its own unparseable (loud) line
    instead of letting it eat the next good one.

    Returns True when it repaired, False when the file was absent, empty, or
    already newline-terminated. Never raises: a read-only or vanished file is
    reported and the caller's append proceeds.
    """
    try:
        with open(path, "rb") as fh:
            if fh.seek(0, 2) == 0:
                return False
            fh.seek(-1, 1)
            last = fh.read(1)
        if last == b"\n":
            return False
        with open(path, "ab") as fh:
            fh.write(b"\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        if log:
            log("TRUNCATED_TAIL_CHECK_FAIL path=%s err=%r" % (path, exc))
        return False
    if log:
        log("TRUNCATED_TAIL_REPAIRED path=%s (a prior process died mid-write; "
            "the partial row stays loud, the next row is safe)" % (path,))
    return True


def retain(path, log=None, zstd_bin="zstd"):
    """Compress cold segments, then delete old ones. Never touches the active
    file. Safe to call on every rotation; does nothing without work to do.

    The active path may be absent: __roll__ renames it to path.1 and calls
    retain(path) before the recorder reopens it. The segments define the
    family, so retention must still run in that window - otherwise the hook
    is a no-op and cold segments stay raw forever (2026-12-04)."""
    try:
        check_headroom(path, log)
        _retain(path, log, zstd_bin)
    except Exception as e:  # retention must never kill a recorder write path
        if log:
            log("RETENTION_ERROR path=%s err=%r" % (path, e))


def _manifest_path_for(path):
    """Derive the exporter's manifest path from the recorder's output path.

    The exporter's manifest lives at <LOCAL_ROOT>/terabox_stage/manifest.jsonl
    where LOCAL_ROOT is two directory levels above the active recorder file.
    e.g. /tmp/opencode/collected/kalshi_depth/book_kxbtc15m.jsonl
    -> manifest at /tmp/opencode/collected/terabox_stage/manifest.jsonl"""
    parent_dir = os.path.dirname(path)  # e.g. /tmp/opencode/collected/kalshi_depth
    grandparent_dir = os.path.dirname(parent_dir)  # e.g. /tmp/opencode/collected
    return os.path.join(grandparent_dir, "terabox_stage", "manifest.jsonl")


def _segment_verified_by_exporter(raw_path, manifest_path=None):
    """Check whether raw_path already has a 'verified' row in the exporter's
    manifest. If so, the segment has already been shipped and verified; retention
    should not re-compress it."""
    if manifest_path is None:
        manifest_path = _manifest_path_for(raw_path)
    if not os.path.exists(manifest_path):
        return False
    try:
        with open(manifest_path) as f:
            cur_sha = None  # current raw sha256, computed once (see below)
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("status") != "verified":
                    continue
                # The manifest records the SHIPPED object's path - the .zst -
                # while raw_path here is the RAW segment (the .jsonl.N that
                # family_segments() returns). Comparing the two directly can
                # never match, so this skip had fired ZERO times in production
                # (measured 2026-12-10: grep -c "RETENTION_SKIP verified" == 0),
                # which meant retention re-compressed already-shipped segments
                # forever and the exporter's deletion guard kept refusing the
                # local copy it no longer recognised. The shipped object is the
                # raw path plus the compressor's suffix.
                if row.get("local") in (os.path.abspath(raw_path),
                                        os.path.abspath(raw_path + ".zst")):
                    # CONTENT match (2026-12-22): the .1 path is reused every
                    # roll, so a stale verified row from a previous roll
                    # matches the path but not the content. Only treat the
                    # segment as shipped when the row's decompressed sha256
                    # equals THIS raw's sha256; otherwise it is unshipped and
                    # must be compressed + exported, not deleted.
                    # Compute the current raw sha256 ONCE, lazily after the
                    # first path match, and stream it (hashlib.file_digest) so
                    # a 400 MiB segment is hashed a single time instead of
                    # once per append-only manifest row for .1/.1.zst.
                    if cur_sha is None:
                        try:
                            with open(raw_path, "rb") as fh:
                                cur_sha = hashlib.file_digest(
                                    fh, "sha256").hexdigest()
                        except OSError:
                            # raw missing/unreadable: cannot be shipped-verified
                            return False
                    if row.get("sha256") == cur_sha:
                        return True
    except (OSError, ValueError):
        pass
    return False


def _retain(path, log, zstd_bin):
    adopt_orphan_zst(path)
    if not compressor_ok(zstd_bin):
        if log:
            log("RETENTION_SKIPPED no_zstd path=%s" % path)
        return
    if not os.access(os.path.dirname(path) or ".", os.W_OK):
        return
    # one lock pass per retain() call; pinned segments are neither
    # compressed nor pruned (an analysis is reading them)
    pinned = read_locks()
    # active absent (mid-rotation): age gate against wall clock, not mtime
    now = os.path.getmtime(path) if os.path.exists(path) else time.time()
    age_hours = compress_age_hours()
    manifest_path = _manifest_path_for(path)
    if not os.path.exists(manifest_path) and log:
        # The manifest's loss is no longer silent: without it the
        # verified-segment skip is disabled, so every rolled raw is
        # re-compressed until the exporter writes a new one. That is the safe
        # direction, and this says so instead of leaving it unexplained.
        log("RETENTION_MANIFEST_ABSENT path=%s - the exporter's manifest is "
            "gone, so the verified-segment skip is disabled and every rolled "
            "raw is re-compressed until a new manifest is written"
            % manifest_path)
    for idx, entry in sorted(family_segments(path).items()):
        raw_name = entry.get("raw")
        if not raw_name:
            continue
        raw_path = os.path.join(os.path.dirname(path) or ".", raw_name)
        if os.path.abspath(raw_path) in pinned:
            if log:
                log("RETENTION_PINNED path=%s" % raw_path)
            continue
        # GAP 2026-12-: if this segment already has a 'verified' row in the
        # exporter's manifest, it has already been shipped and verified; skip
        # re-compression and delete the raw file instead of rewriting it.
        if _segment_verified_by_exporter(raw_path, manifest_path=manifest_path):
            if log:
                log("RETENTION_SKIP verified path=%s (already shipped and verified by exporter)"
                    % raw_path)
            try:
                os.unlink(raw_path)
                if log:
                    log("RETENTION_DELETED verified path=%s" % raw_path)
            except OSError as e:
                if log:
                    log("RETENTION_DELETE_FAIL verified path=%s err=%r" % (raw_path, e))
            continue
        try:
            age_h = (now - os.path.getmtime(raw_path)) / 3600.0
        except OSError:
            continue
        if age_hours and age_h < age_hours:
            continue
        if compress_segment(raw_path, log=log, zstd_bin=zstd_bin):
            entry["compressed"] = raw_name + ".zst"
            entry.pop("raw", None)
    keep = keep_segments() - 1  # the active file itself counts as one
    if keep <= 0:
        return
    family = family_segments(path)
    zsts = sorted(i for i, e in family.items() if "compressed" in e)
    for idx in zsts[keep:]:
        entry = family[idx]
        zst_path = os.path.join(
            os.path.dirname(path) or ".", entry["compressed"])
        if os.path.abspath(zst_path) in pinned:
            if log:
                log("RETENTION_PINNED path=%s" % zst_path)
            continue
        try:
            os.unlink(zst_path)
            if log:
                log("RETENTION_DELETED path=%s" % zst_path)
        except OSError as e:
            if log:
                log("RETENTION_DELETE_FAIL path=%s err=%r" % (zst_path, e))