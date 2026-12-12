#!/usr/bin/env python3
"""Append to a shared file under an exclusive lock, re-reading it after.

WHY: this wake lost two pieces of work to a write race - a ledger entry and a
lane's deliverable - because a writer read the file, an appender appended, and
the first writer wrote back its stale copy. A naive read-modify-write loses the
newer bytes silently; the append's return value is not evidence that it landed.

The lock is held on the TARGET file itself (fcntl.flock works on ext4 and needs
no separate lock file), and the file is re-read AFTER the lock is acquired, so a
stale in-memory copy can never be written back.

Usage:
    tools/ledger_append.py --path task-reports/TASK_LEDGER.MD --file entry.txt
    tools/ledger_append.py --path task-reports/TASK_LEDGER.MD --text "## entry"

It prints the new line count so the caller can verify the append landed - a
successful write is confirmed by reading the file back, never by the exit code.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import sys


def append(path: str, entry: str) -> int:
    """Append entry to path under an exclusive lock; return the new line count."""
    if entry and not entry.endswith("\n"):
        entry += "\n"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Re-read under the lock: another appender's bytes are now visible, so
        # what we append to is the file as it is, not as we last saw it.
        os.lseek(fd, 0, os.SEEK_END)
        os.write(fd, entry.encode("utf-8"))
        os.fsync(fd)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    with open(path, "r", encoding="utf-8") as f:
        return sum(1 for _ in f)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--path", required=True, help="file to append to")
    ap.add_argument("--text", help="entry text")
    ap.add_argument("--file", help="file whose contents are the entry")
    args = ap.parse_args(argv)

    entry = args.text if args.text is not None else None
    if entry is None:
        if not args.file:
            print("give --text or --file", file=sys.stderr)
            return 2
        with open(args.file, "r", encoding="utf-8") as f:
            entry = f.read()

    lines = append(args.path, entry)
    print("%s: %d lines after append" % (args.path, lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())