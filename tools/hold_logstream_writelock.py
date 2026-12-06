"""hold_logstream_writelock.py -- hold the logstream write lock for N seconds.

REPRO HELPER ONLY. Opens the SAME database the hub writes
(/var/lib/superbot/mempalace/logstream.sqlite3) and takes BEGIN IMMEDIATE
without writing anything, so every concurrent writer sees SQLITE_BUSY and
waits on its busy handler. Rolls back and exits -- nothing is committed.

WHY: the reported defect (mempalace_event_append -> -32000 "Internal tool
error") was diagnosed from the hub log as sqlite3.OperationalError: database
is locked (hub.log line ~99298), which is a race, so a plain re-run usually
succeeds and cannot reproduce it. Holding the lock makes the exact failure
deterministic.

Usage: python hold_logstream_writelock.py --seconds 15
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time

DB = "/var/lib/superbot/mempalace/logstream.sqlite3"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--db", default=DB)
    args = ap.parse_args(argv)

    conn = sqlite3.connect(args.db, timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("BEGIN IMMEDIATE")  # takes the write lock, writes nothing
    print("write lock held at %s for %.0fs" % (time.strftime("%H:%M:%S"), args.seconds))
    try:
        time.sleep(args.seconds)
    finally:
        conn.execute("ROLLBACK")
        conn.close()
        print("lock released at %s" % time.strftime("%H:%M:%S"))
    return 0


if __name__ == "__main__":
    sys.exit(main())