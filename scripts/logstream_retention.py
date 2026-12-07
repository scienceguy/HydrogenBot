#!/usr/bin/env python3
"""Bounded logstream archive step - MemPalace 3.12.0 exposes no retention knob
(`mempalace logstream` is append/list/wait/watch/ack/sync only).

Order is safety-first and each step verifies before the next one may run:
1. mempalace export (the palace markdown tree) into the backup dir,
2. sqlite VACUUM INTO a fresh file + integrity_check + row-count match,
3. a gzip JSONL archive of only the events older than the retention window,
   verified by line count,
4. only then prune: batched DELETE + wal_checkpoint(TRUNCATE).

Dry-run is the default and --apply is the only way anything is deleted. The
prune is REFUSED when any recorded watcher cursor would be deleted: since_event_id
anchors on rowid and raises "not found" for a pruned anchor (verified in
mempalace/logstream.py:1094-1099), which would break a peer's next list call.

Usage:
  scripts/logstream_retention.py                     # plan only (default)
  scripts/logstream_retention.py --db PATH --retention-days 30
  scripts/logstream_retention.py --db PATH --apply   # backup+archive+prune
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

DEFAULT_DB = "/var/lib/superbot/mempalace/logstream.sqlite3"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_BACKUP_DIR = "/var/lib/superbot/mempalace-backups"
DEFAULT_STATE_FILES = (
    "/home/ubuntu/.opencode/watcher/logstream.state",
    "/home/ubuntu/.opencode/watchdog/vps-watchdog.state",
)
BATCH = 50_000
MEMPALACE_BIN = "mempalace"


class PruneRefused(RuntimeError):
    """A safety gate failed: the stream is left untouched."""


def connect(db_path, timeout_ms=60_000):
    conn = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True, timeout=timeout_ms / 1000)
    conn.execute("PRAGMA busy_timeout=%d" % timeout_ms)
    return conn


def plan(db_path, retention_days):
    cutoff = (dt.datetime.now(dt.timezone.utc)
              - dt.timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        oldest, newest = conn.execute(
            "SELECT MIN(created_at), MAX(created_at) FROM events").fetchone()
        old = conn.execute(
            "SELECT COUNT(*) FROM events WHERE created_at < ?", (cutoff,)).fetchone()[0]
    finally:
        conn.close()
    return {"db": db_path, "total": total, "oldest": oldest, "newest": newest,
            "cutoff": cutoff, "would_archive": old, "would_keep": total - old}


def cursors_in_db(db_path, state_files):
    """Recorded watcher cursors that still exist in this DB."""
    found = []
    for raw in state_files:
        path = Path(raw)
        if not path.exists():
            continue
        try:
            state = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        cursor = state.get("cursor") or state.get("since_event_id")
        if not cursor:
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT created_at FROM events WHERE id = ?", (cursor,)).fetchone()
        finally:
            conn.close()
        if row:
            found.append({"cursor": cursor, "created_at": row[0], "source": str(path)})
    return found


def _unused(path):
    path = Path(path)
    if path.exists():
        raise PruneRefused(f"refusing to overwrite existing {path}")
    return str(path)


def backup(db_path, backup_dir, palace_export=True):
    """VACUUM INTO a fresh consistent copy, verify it, and (optionally) export
    the palace tree. Both must exist and verify before the caller may prune."""
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = Path(_unused(backup_dir / f"logstream_pre_retention_{stamp}.sqlite3"))
    conn = connect(db_path)
    try:
        conn.execute("VACUUM INTO ?", (str(target),))
    finally:
        conn.close()
    _verify_backup(target, db_path)
    if palace_export:
        dest = Path(_unused(backup_dir / f"palace_export_{stamp}"))
        proc = subprocess.run([MEMPALACE_BIN, "export", str(dest)],
                              capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            raise PruneRefused(f"mempalace export failed rc={proc.returncode}: "
                               f"{proc.stderr[-200:]}")
    return str(target)


def _verify_backup(copy, source):
    if not Path(copy).exists() or Path(copy).stat().st_size == 0:
        raise PruneRefused(f"backup {copy} missing or empty")
    conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
    try:
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise PruneRefused(f"integrity_check on the backup: {ok}")
        copied = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        conn.close()
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        original = src.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        src.close()
    if copied != original:
        raise PruneRefused(f"backup row count {copied} != source {original}")


def archive(db_path, cutoff, dest):
    """Old events only, as gzip JSONL; the line count is the verification."""
    dest = _unused(dest)  # never silently overwrite an earlier archive
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    lines = 0
    try:
        with gzip.open(dest, "wt", encoding="ascii") as fh:
            for row in conn.execute(
                    "SELECT id, type, stream, room, topic, from_agent, to_agent, "
                    "correlation_id, status, body, created_at, hlc FROM events "
                    "WHERE created_at < ? ORDER BY created_at", (cutoff,)):
                fh.write(json.dumps(dict(zip(
                    ["id", "type", "stream", "room", "topic", "from_agent",
                     "to_agent", "correlation_id", "status", "body", "created_at",
                     "hlc"], row)), default=str) + "\n")
                lines += 1
    finally:
        conn.close()
    with gzip.open(dest, "rt", encoding="ascii") as fh:
        verified = sum(1 for _ in fh)
    if verified != lines:
        raise PruneRefused(f"archive verify failed: wrote {lines}, read back {verified}")
    return {"archive": dest, "events": lines}


def prune(db_path, cutoff):
    """Batched DELETE of old rows, then a WAL checkpoint. Never newer rows."""
    conn = connect(db_path)
    deleted = 0
    try:
        while True:
            cur = conn.execute(
                "DELETE FROM events WHERE rowid IN "
                "(SELECT rowid FROM events WHERE created_at < ? LIMIT ?)",
                (cutoff, BATCH))
            conn.commit()
            deleted += cur.rowcount if cur.rowcount > 0 else 0
            if cur.rowcount < BATCH:
                break
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return {"deleted": deleted}


def run(db_path, retention_days, backup_dir, apply, state_files, palace_export=True):
    info = plan(db_path, retention_days)
    cursors = cursors_in_db(db_path, state_files)
    inside = [c for c in cursors if c["created_at"] < info["cutoff"]]
    if inside:
        raise PruneRefused(
            "recorded cursor(s) would be pruned, which breaks since_event_id: "
            + "; ".join(f"{c['cursor']} ({c['created_at']}) from {c['source']}"
                        for c in inside))
    if not apply:
        return {**info, "mode": "dry-run", "guarded_cursors": cursors,
                "would_delete": info["would_archive"]}
    copied = backup(db_path, backup_dir, palace_export=palace_export)
    archived = archive(db_path, info["cutoff"],
                       Path(backup_dir) / f"logstream_archive_{info['cutoff'][:10]}"
                       f"_plus.jsonl.gz")
    result = prune(db_path, info["cutoff"])
    return {**info, "mode": "applied", "backup": copied, **archived, **result,
            "guarded_cursors": cursors}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB, help="logstream sqlite path")
    parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    parser.add_argument("--backup-dir", default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--state-file", action="append", default=list(DEFAULT_STATE_FILES),
                        help="watcher cursor state file to guard (repeatable)")
    parser.add_argument("--apply", action="store_true",
                        help="backup, archive and prune; without it nothing changes")
    parser.add_argument("--no-palace-export", action="store_true",
                        help="skip the mempalace export step (sqlite backup still runs)")
    args = parser.parse_args(argv)

    try:
        result = run(args.db, args.retention_days, args.backup_dir, args.apply,
                     args.state_file, palace_export=not args.no_palace_export)
    except PruneRefused as exc:
        print(json.dumps({"mode": "refused", "reason": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())