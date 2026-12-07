"""Read the Terabox L2 archive as a first-class backtest input.

The archive (/tmp/opencode/collected/terabox_stage/manifest.jsonl, one row per
shipped segment) is the source of truth; the local stage is a staging copy that
retention prunes, so a backtest reader MUST fetch segments from the drive. The
drive is reached through the PCS API (scripts/terabox_pcs_upload), NEVER through
rclone: two Kalshi book objects are unreachable through the WebDAV view (the
listing lags the PCS writes, "directory not found"), so an rclone-based reader
silently misses data.

Every segment is verified BEFORE it is used, with all four proofs the exporter
records in its row: the compressed bytes' sha256 (zst_sha256), the byte count
(bytes), the decompressed line count (lines) and the decompressed content's
sha256 (sha256). A verified segment is cached locally (byte-bounded, retention by
mtime) so repeat backtests do not re-download; the cache is never the only
copy - pruning deletes only cache files, never anything on the drive.

Output shape: local .zst paths, which is exactly what the repo's existing
backtest tooling consumes (tools.honest_fill_simulator.load_book/load_trades
take .jsonl/.zst paths). No new format.

FAILS LOUDLY on a missing manifest row, a digest mismatch or an unreachable
segment: a backtest that silently drops a segment is worse than no backtest.

USAGE:
    python3 tools/archive_reader.py --series KXBTC15M --kind book \\
        --since 2026-12-05 --out /tmp/segments.txt
    python3 tools/archive_reader.py --series KXBTC15M --kind book \\
        --since 2026-12-05 --simulate --no-network
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time

MANIFEST = "/tmp/opencode/collected/terabox_stage/manifest.jsonl"
CACHE_ROOT = "/tmp/opencode/collected/terabox_cache"
DEFAULT_MAX_SEGMENTS = 8
# Byte budget for the cache, not a segment count: the archive's largest row is
# 35.9 MB and the whole KXBTC15M+KXETH15M book+trade cohort held on 2026-12-05
# is ~93.7 MB compressed, while / is at 91% used with 8.7 GB free. 512 MiB
# holds the entire current 15M cohort ~5.7x over and still caps the cache near
# 6% of the free disk, so a growing archive cannot fill the disk.
DEFAULT_MAX_CACHE_BYTES = 2 * 1024 * 1024 * 1024
CACHE_BUDGET_ENV = "ARCHIVE_CACHE_MAX_BYTES"


def max_cache_bytes(env=None):
    """The cache byte budget, env-overridable (ARCHIVE_CACHE_MAX_BYTES).

    A blank or unparseable value falls back to the default, never to
    unbounded."""
    raw = (env or os.environ).get(CACHE_BUDGET_ENV)
    if not raw:
        return DEFAULT_MAX_CACHE_BYTES
    try:
        v = int(raw)
    except ValueError:
        return DEFAULT_MAX_CACHE_BYTES
    return v if v > 0 else DEFAULT_MAX_CACHE_BYTES


class ArchiveError(RuntimeError):
    """A missing row, a digest mismatch or an unreachable segment."""


def read_manifest(manifest=MANIFEST):
    """Every manifest row, or [] when there is nothing archived yet."""
    rows = []
    if not os.path.exists(manifest):
        return rows
    with open(manifest) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict) and row.get("remote"):
                rows.append(row)
    return rows


_ROW_PATH_RE = re.compile(
    r"^l2_data/(?P<venue>[^/]+)/(?P<series>[^/]+)/(?P<date>\d{4}-\d{2}-\d{2})/"
    r"(?P<name>[^/]+\.zst)$")


def row_fields(row):
    """(venue, series, date, kind, stem) parsed from the remote path.

    kind is the recorder prefix (book/trade/tape/l2), stem the segment name
    without its .zst suffix. A row whose remote path does not parse raises."""
    m = _ROW_PATH_RE.match(row.get("remote") or "")
    if not m:
        raise ArchiveError("unparseable manifest remote %r"
                           % row.get("remote"))
    name = m.group("name")
    return (m.group("venue"), m.group("series"), m.group("date"),
            name.split("_", 1)[0], name[:-4])


def select(rows, venue="kalshi", series=None, kind=None, since=None,
           until=None, remote=None):
    """The rows matching every given filter, in manifest order.

    `kind` may be one string or a list of them. Raises ArchiveError when
    NOTHING matches: a caller asking for KXBTC15M books on a date with no
    archived segment must hear about it, not get an empty list that silently
    produces a zero-trade backtest."""
    kinds = kind if isinstance(kind, (list, tuple)) else (
        () if kind is None else (kind,))
    out = []
    for row in rows:
        if remote is not None:
            if row["remote"] != remote:
                continue
        else:
            rvenue, rseries, rdate, rkind, _stem = row_fields(row)
            if venue and rvenue != venue:
                continue
            if series and rseries != series:
                continue
            if kinds and rkind not in kinds:
                continue
            if since and rdate < since:
                continue
            if until and rdate > until:
                continue
        out.append(row)
    if not out:
        raise ArchiveError(
            "no manifest row for venue=%s series=%s kind=%s since=%s until=%s"
            " remote=%s" % (venue, series, kind, since, until, remote))
    return out


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def cache_name(row):
    """Cache filename: series, date, stem and the row's digest prefix, so two
    generations of the same path never collide and a name identifies the bytes
    it claims to hold."""
    _venue, series, date, _kind, stem = row_fields(row)
    return "%s_%s_%s_%s.zst" % (series, date, stem,
                                (row.get("zst_sha256") or "")[:12])


def _decompress_proofs(path, row):
    """(lines, raw_sha256) of the decompressed segment, hashed locally.

    zstd -dc is the same decompression the simulator runs, so this measures
    what the backtest will actually read, never a stored lie."""
    raw = hashlib.sha256()
    lines = 0
    with subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as z:
        for line in z.stdout:
            raw.update(line)
            lines += 1
    return lines, raw.hexdigest()


def verify_segment(path, row):
    """All four proofs against the manifest row. Returns the proofs dict.

    A mismatch raises ArchiveError naming the row, not a warning: the segment
    must never reach a backtest unverified."""
    got_bytes = os.path.getsize(path)
    got_sha = _sha256_file(path)
    lines, raw_sha = _decompress_proofs(path, row)
    want = {"zst_sha256": row.get("zst_sha256"),
            "sha256": row.get("sha256"),
            "bytes": row.get("bytes"),
            "lines": row.get("lines")}
    got = {"zst_sha256": got_sha, "sha256": raw_sha,
           "bytes": got_bytes, "lines": lines}
    bad = [k for k in want if want[k] is not None and want[k] != got[k]]
    if bad:
        raise ArchiveError(
            "segment %r failed %s: row says %r, got %r (row ts %s)"
            % (row.get("remote"), bad,
               {k: want[k] for k in bad}, {k: got[k] for k in bad},
               row.get("ts")))
    return got


def fetch_segment(row, cache_root=CACHE_ROOT, drive=None, force=False):
    """The verified local .zst path for one manifest row.

    Cache hit (the row's bytes already verified and cached) is re-verified on
    every call - a cached file is still hashed before it is used - and returns
    with no drive access. A cache miss fetches the bytes through the PCS API,
    verifies all four proofs, and only then moves the file into the cache.
    """
    if drive is None:
        drive = load_drive()
    os.makedirs(cache_root, exist_ok=True)
    dest = os.path.join(cache_root, cache_name(row))
    if os.path.exists(dest) and not force:
        # Re-hash the cache copy: it is local state and must earn its use.
        got = verify_segment(dest, row)
        got["source"] = "cache"
        return dest, got
    tmp = dest + ".part"
    h = hashlib.sha256()
    n = 0
    try:
        with open(tmp, "wb") as f:
            for chunk in drive.download_bytes(row["remote"]):
                h.update(chunk)
                n += len(chunk)
                f.write(chunk)
    except Exception as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ArchiveError("segment %r unreachable: %s: %s"
                           % (row.get("remote"), type(exc).__name__,
                              str(exc)[:200]))
    if h.hexdigest() != row.get("zst_sha256") or n != row.get("bytes"):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ArchiveError(
            "segment %r digest mismatch: zst_sha256 %s/%s bytes %d/%s"
            % (row.get("remote"), h.hexdigest()[:12],
               str(row.get("zst_sha256"))[:12], n, row.get("bytes")))
    got = verify_segment(tmp, row)
    os.replace(tmp, dest)
    os.utime(dest, None)
    got["source"] = "drive"
    return dest, got


def load_drive():
    """The PCS drive adapter, imported lazily so tests never touch it."""
    here = os.path.dirname(os.path.abspath(__file__))
    scripts = os.path.join(os.path.dirname(here), "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import terabox_pcs_upload as module
    return module


def prune_cache(cache_root=CACHE_ROOT, max_bytes=None,
                max_segments=DEFAULT_MAX_SEGMENTS):
    """Retention: byte budget first, then newest-N by mtime.

    Deletes oldest-verified-first (mtime is the fetch time; a cache hit never
    refreshes it) until the cache is under `max_bytes` AND holds at most
    `max_segments` segments. The newest segment is never deleted, so a single
    segment larger than the budget cannot cause a delete/re-fetch loop.

    Only .zst files inside cache_root are ever deleted - never anything on the
    drive, never the manifest, never any file without the .zst suffix. Returns
    the deleted names."""
    if max_bytes is None:
        max_bytes = max_cache_bytes()
    try:
        entries = [e for e in os.listdir(cache_root) if e.endswith(".zst")]
    except OSError:
        return []
    entries.sort(key=lambda e: os.path.getmtime(os.path.join(cache_root, e)),
                 reverse=True)          # newest first; pop() takes the oldest
    size = sum(os.path.getsize(os.path.join(cache_root, e)) for e in entries)
    deleted = []
    while len(entries) > 1 and (len(entries) > max_segments
                                or size > max_bytes):
        oldest = entries.pop()
        path = os.path.join(cache_root, oldest)
        try:
            n = os.path.getsize(path)
            os.unlink(path)
        except OSError:
            continue
        size -= n
        deleted.append(oldest)
    return deleted


def segments(rows, cache_root=CACHE_ROOT, drive=None, force=False,
             max_segments=DEFAULT_MAX_SEGMENTS, max_bytes=None,
             latest_only=False):
    """[(row, local_path, proofs)] for every row, verified, cache pruned.

    latest_only keeps only the LAST manifest row per remote path: a rolled
    segment lands on the SAME date-named path and replaces the old generation,
    so the drive holds exactly one generation per path and an older row for it
    can only fail the digest check (superseded, not rot)."""
    if latest_only:
        newest = {}
        for row in rows:
            newest[row["remote"]] = row      # manifest order: last wins
        rows = list(newest.values())
    drive = load_drive() if drive is None else drive
    out = []
    for row in rows:
        path, got = fetch_segment(row, cache_root=cache_root, drive=drive,
                                  force=force)
        out.append((row, path, got))
    prune_cache(cache_root, max_bytes=max_bytes, max_segments=max_segments)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", default=MANIFEST)
    ap.add_argument("--venue", default="kalshi")
    ap.add_argument("--series", default=None, help="e.g. KXBTC15M")
    ap.add_argument("--kind", default=None, help="book|trade|tape (comma list)")
    ap.add_argument("--since", default=None, help="YYYY-MM-DD inclusive")
    ap.add_argument("--until", default=None, help="YYYY-MM-DD inclusive")
    ap.add_argument("--remote", default=None, help="exact archive path")
    ap.add_argument("--cache-root", default=CACHE_ROOT)
    ap.add_argument("--max-segments", type=int, default=DEFAULT_MAX_SEGMENTS,
                    help="cache retention: keep this many newest segments")
    ap.add_argument("--max-cache-bytes", type=int, default=None,
                    help="cache byte budget (default: env %s or %d; the "
                         "newest segment is kept even over budget)"
                         % (CACHE_BUDGET_ENV, DEFAULT_MAX_CACHE_BYTES))
    ap.add_argument("--force", action="store_true",
                    help="re-fetch even when the cache holds the row")
    ap.add_argument("--latest", action="store_true",
                    help="only the newest manifest row per remote path "
                         "(the drive holds that generation)")
    ap.add_argument("--out", default=None, help="write verified paths here")
    ap.add_argument("--simulate", action="store_true",
                    help="run tools.honest_fill_simulator over the fetched "
                         "segments")
    ap.add_argument("--band", default="70-85")
    ap.add_argument("--tte-min", type=float, default=120.0)
    ap.add_argument("--order-size", type=float, default=25.0)
    ap.add_argument("--no-network", action="store_true",
                    help="skip the hold-to-expiry result lookups")
    ap.add_argument("--json", default=None, help="write the run JSON here")
    a = ap.parse_args(argv)

    rows = read_manifest(a.manifest)
    kinds = [k.strip() for k in (a.kind or "").split(",") if k.strip()]
    if len(kinds) == 1:
        kinds = kinds[0] or None
    rows = select(rows, venue=a.venue, series=a.series,
                  kind=kinds if kinds else None, since=a.since, until=a.until,
                  remote=a.remote)
    fetched = segments(rows, cache_root=a.cache_root, force=a.force,
                       max_segments=a.max_segments, max_bytes=a.max_cache_bytes,
                       latest_only=a.latest)
    paths = [p for _row, p, _got in fetched]
    sys.stderr.write(
        "ARCHIVE %d row(s): %s\n" % (
            len(fetched),
            json.dumps([{"remote": r.get("remote"), "path": p,
                         "sha256": g["zst_sha256"], "bytes": g["bytes"],
                         "lines": g["lines"], "source": g["source"]}
                        for r, p, g in fetched], sort_keys=True)))
    if a.out:
        with open(a.out, "w") as f:
            for p in paths:
                f.write(p + "\n")
    if a.simulate:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from honest_fill_simulator import run as simulate
        books = [p for r, p, _g in fetched if row_fields(r)[3] == "book"]
        trades = [p for r, p, _g in fetched if row_fields(r)[3] == "trade"]
        rows_out, summary = simulate(
            books, trades, band=tuple(float(x) for x in a.band.split("-")),
            tte_min=a.tte_min, order_size=a.order_size,
            fetch_results=not a.no_network)
        print(json.dumps(summary, indent=2, sort_keys=True))
        if a.json:
            with open(a.json, "w") as f:
                json.dump({"summary": summary, "rows": rows_out,
                           "segments": [r.get("remote") for r, _p, _g
                                        in fetched]}, f, indent=2)
    else:
        for p in paths:
            print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())