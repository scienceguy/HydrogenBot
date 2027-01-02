"""GAP53-14: hold_logstream_writelock.py tests.

Pure tmp sqlite fixtures (no live DB, no network, no keys). The tool takes
BEGIN IMMEDIATE on --db (default the logstream sqlite), sleeps --seconds, then
ROLLBACKs and closes -- writing nothing. Verifies:

  * exit 0 and the hold/release output lines
  * it writes NOTHING (table/rows/schema unchanged after the hold)
  * it switches the db to WAL journal mode
  * --db is honoured (the given db is locked, an unrelated db is not)
  * while held, a concurrent writer gets SQLITE_BUSY/"database is locked"; after
    release a write succeeds (real exclusion, via a threaded holder)
  * while held, a concurrent READER still succeeds (WAL contract: a writer does
    not block readers - GAP53-14 research addendum, sqlite.org/wal.html)
  * --seconds 0 still acquires and releases cleanly

REPORTED GAP (not fixed; lanes must not edit production source): a --db pointing
at a non-existent directory makes sqlite3.connect raise an uncaught
sqlite3.OperationalError ("unable to open database file") -> traceback/exit 1
instead of a clean usage/IO error. Pinned by test_missing_db_directory_is_gap.
DRY-only.
"""

import importlib.util
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/hold_logstream_writelock.py")


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "hold_logstream_writelock", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load_tool()


def _make_db(path, rows=1):
    db = Path(path)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        for i in range(rows):
            conn.execute("INSERT INTO t (v) VALUES (?)", (f"r{i}",))
        conn.commit()
    finally:
        conn.close()
    return db


def _count(db):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        conn.close()


def _journal_mode(db):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# basic hold / release / no-write / WAL
# ---------------------------------------------------------------------------

class TestBasic:
    def test_exit0_and_hold_release_output(self, tmp_path):
        db = _make_db(tmp_path / "log.sqlite")
        rc = V.main(["--db", str(db), "--seconds", "0.2"])
        assert rc == 0

    def test_output_lines_match_format(self, tmp_path, capsys):
        db = _make_db(tmp_path / "log.sqlite")
        V.main(["--db", str(db), "--seconds", "0.2"])
        out = capsys.readouterr().out
        assert re.search(r"write lock held at \d{2}:\d{2}:\d{2} for 0s", out)
        assert re.search(r"lock released at \d{2}:\d{2}:\d{2}", out)

    def test_writes_nothing_schema_and_rows_unchanged(self, tmp_path):
        db = _make_db(tmp_path / "log.sqlite", rows=3)
        before_count = _count(db)
        before_schema = sqlite3.connect(str(db)).execute(
            "SELECT sql FROM sqlite_master WHERE name='t'"
        ).fetchone()[0]
        V.main(["--db", str(db), "--seconds", "0.2"])
        assert _count(db) == before_count == 3
        after_schema = sqlite3.connect(str(db)).execute(
            "SELECT sql FROM sqlite_master WHERE name='t'"
        ).fetchone()[0]
        assert after_schema == before_schema

    def test_sets_wal_journal_mode(self, tmp_path):
        db = _make_db(tmp_path / "log.sqlite")
        V.main(["--db", str(db), "--seconds", "0.1"])
        assert _journal_mode(db).lower() == "wal"

    def test_zero_seconds_still_acquires_and_releases(self, tmp_path, capsys):
        db = _make_db(tmp_path / "log.sqlite")
        rc = V.main(["--db", str(db), "--seconds", "0"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "write lock held" in out
        assert "lock released" in out
        assert _count(db) == 1

    def test_honors_custom_db_not_default(self, tmp_path):
        # locking tmp db A must not block a write to an unrelated db B
        a = _make_db(tmp_path / "a.sqlite")
        b = _make_db(tmp_path / "b.sqlite")
        result = {}

        def hold_a():
            result["rc"] = V.main(["--db", str(a), "--seconds", "1.5"])

        t = threading.Thread(target=hold_a)
        t.start()
        time.sleep(0.6)  # ensure A is held
        conn = sqlite3.connect(str(b), timeout=0.5)
        try:
            conn.execute("INSERT INTO t (v) VALUES ('unrelated')")
            conn.commit()
            result["b_write_ok"] = True
        except sqlite3.OperationalError as ex:
            result["b_write_ok"] = False
            result["b_err"] = str(ex)
        finally:
            conn.close()
            t.join()
        assert result.get("b_write_ok") is True, result.get("b_err")
        assert result.get("rc") == 0


# ---------------------------------------------------------------------------
# real lock exclusion (threaded holder)
# ---------------------------------------------------------------------------

class TestLockExclusion:
    def test_holder_blocks_concurrent_writer_then_releases(self, tmp_path):
        db = _make_db(tmp_path / "log.sqlite")
        state = {}

        def holder():
            state["rc"] = V.main(["--db", str(db), "--seconds", "2.0"])

        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.6)  # let the holder acquire BEGIN IMMEDIATE

        blocked = []
        conn = sqlite3.connect(str(db), timeout=0.5)
        try:
            conn.execute("INSERT INTO t (v) VALUES ('blocked')")
            conn.commit()
            blocked.append("NOT_BLOCKED")
        except sqlite3.OperationalError as ex:
            blocked.append(str(ex))
        finally:
            conn.close()
            t.join()  # wait for the hold to release

        assert blocked[0] != "NOT_BLOCKED"
        assert "locked" in blocked[0].lower() or "busy" in blocked[0].lower()

        # after release, a write succeeds
        conn = sqlite3.connect(str(db), timeout=2.0)
        try:
            conn.execute("INSERT INTO t (v) VALUES ('after')")
            conn.commit()
            after = _count(db)
        finally:
            conn.close()
        assert after == 2  # original 1 + "after"

    def test_reader_unblocked_during_hold(self, tmp_path):
        # WAL contract (sqlite.org/wal.html): "readers do not block writers
        # and a writer does not block readers". The tool only holds the WRITE
        # lock, so a reader SELECT must succeed while the hold is active -
        # deterministic because the tool itself switches the db to WAL.
        db = _make_db(tmp_path / "log.sqlite", rows=2)
        state = {}

        def holder():
            state["rc"] = V.main(["--db", str(db), "--seconds", "1.5"])

        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.6)  # let the holder acquire BEGIN IMMEDIATE (+ WAL)
        try:
            conn = sqlite3.connect(str(db), timeout=0.5)
            try:
                rows = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            finally:
                conn.close()
            assert rows == 2  # reader proceeded while the write lock was held
        finally:
            t.join()
        assert state["rc"] == 0
        assert _count(db) == 2  # read-only hold wrote nothing

    def test_default_db_not_required_for_custom_run(self, tmp_path):
        # running with --db must not touch the real logstream path
        db = _make_db(tmp_path / "custom.sqlite")
        V.main(["--db", str(db), "--seconds", "0.1"])
        assert _count(db) == 1  # still intact, nothing appended


# ---------------------------------------------------------------------------
# gap: unhandled unopenable db path
# ---------------------------------------------------------------------------

class TestGaps:
    def test_missing_db_directory_is_gap(self, tmp_path):
        # GAP (reported, not fixed): --db into a non-existent directory makes
        # sqlite3.connect raise an uncaught OperationalError instead of a clean
        # usage/IO error. Pinned, not worked around.
        bad = tmp_path / "no_such_dir" / "log.sqlite"
        with pytest.raises(sqlite3.OperationalError):
            V.main(["--db", str(bad), "--seconds", "0.1"])