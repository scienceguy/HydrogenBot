#!/usr/bin/env python3
"""GAP103-20: scripts/logstream_retention.py - edge coverage beyond
tests/test_logstream_retention.py (6 tests) and
tests/test_gap61_01_gap61_logstream_retention.py (full class suite).

gap61_01 already pins: plan counts/fixed-now/empty/missing-DB,
cursors_in_db cursor+since_event_id/missing/invalid-JSON/no-cursor/absent,
_unused overwrite refusal, backup verified copy + export-fail refusal +
same-second overwrite refusal, _verify_backup all refusals, archive
old-only/keys/overwrite, prune old-only + batched loop, run dry-run untouched
+ cursor refusal + apply end-to-end, main rc 0/2/0.

This file therefore targets ONLY the edges they leave open:

  connect            busy_timeout passthrough (12345) + default 60000, mode=rw
                     write, missing DB -> OperationalError WITHOUT creating it
  plan               retention_days=0 counts EVERYTHING as old (not "keep all");
                     negative retention counts everything as old too
  cursors_in_db      a DIRECTORY state file is skipped (OSError); empty "cursor"
                     falls through to since_event_id; a valid-JSON NON-object
                     state file crashes with AttributeError (GAP: only
                     JSONDecodeError/OSError are guarded)
  archive            zero old rows -> valid empty gzip, events 0; a row with
                     created_at == cutoff is NOT archived (strict <); a BLOB body
                     is stringified by default=str; a non-ASCII body round-trips
  prune              a row with created_at == cutoff is KEPT (consistent with
                     archive's strict <); empty table -> deleted 0; all-new -> 0;
                     missing DB -> OperationalError without creating it
  run                apply with a NEW-only cursor succeeds (guard boundary: only
                     OLD cursors block) and reports guarded_cursors; a DRY run
                     with an OLD cursor ALSO refuses (GAP: refusal precedes the
                     apply check, so dry-run exits 2 rather than reporting a
                     plan); apply with 0 old rows succeeds with an empty archive;
                     mixed old+new cursors refuse and the reason lists ONLY the
                     old cursor (the new one is not joined in)
  backup             palace_export=False never invokes the export subprocess;
                     a zero-return export still yields the verified target
  PruneRefused       is a RuntimeError subclass carrying its message

CURRENT BEHAVIOR (pinned, not desired contracts): the retention_days=0 and
negative-retention plans; the dry-run refusal; the AttributeError on non-object
state JSON; and the strict < cutoff shared by archive/prune (so a row stamped
exactly at the cutoff is neither archived nor pruned - a documented boundary,
not a gap).

DRY-only: pure/mocked fixtures, temp dirs and temp SQLite, no network/keys/
services, no production source edits. ASCII-only source; the unicode fixture is
built at runtime from \\u escapes so this file stays ASCII-only.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import logstream_retention as lsr  # noqa: E402

OLD_TS = "2026-01-01T00:00:00Z"
MID_TS = "2026-06-01T00:00:00Z"
NEW_TS = "2026-12-31T00:00:00Z"
CUTOFF = "2026-07-01T00:00:00Z"  # between MID and NEW

SCHEMA = """
CREATE TABLE events (
  id TEXT PRIMARY KEY,
  type TEXT, stream TEXT, room TEXT, topic TEXT,
  from_agent TEXT, to_agent TEXT, correlation_id TEXT, status TEXT,
  body TEXT, created_at TEXT, hlc TEXT
)
"""

# Built at runtime from escapes so this file stays ASCII-only.
_UTF8_BODY = "\u00e9\u2014ok"


def _make_db(path, triples):
    """triples: (id, body, created_at)."""
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute(SCHEMA)
        conn.executemany(
            "INSERT INTO events (id,type,stream,room,topic,from_agent,to_agent,"
            "correlation_id,status,body,created_at,hlc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(e, "", "", "", "", "", "", "", "", body, ts, "") for e, body, ts in triples],
        )
        conn.commit()
    finally:
        conn.close()
    return str(path)


def _make_db_blob(path, eid, blob, ts):
    """Like _make_db but binds a real BLOB into the body column."""
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute(SCHEMA)
        conn.execute(
            "INSERT INTO events (id,type,stream,room,topic,from_agent,to_agent,"
            "correlation_id,status,body,created_at,hlc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, "", "", "", "", "", "", "", "", blob, ts, ""),
        )
        conn.commit()
    finally:
        conn.close()
    return str(path)


def _ids(path):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT id FROM events ORDER BY id")]
    finally:
        conn.close()


def _count(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        conn.close()


def _state(tmp_path, payload, name):
    p = tmp_path / name
    p.write_text(json.dumps(payload))
    return str(p)


def _stamp(days_ago=0, hours_ago=0):
    return (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(days=days_ago, hours=hours_ago)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# connect (public symbol, no direct coverage before)
# ---------------------------------------------------------------------------

class TestConnect:
    def test_sets_requested_busy_timeout_and_default(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [("E1", "b", OLD_TS)])

        conn = lsr.connect(db, timeout_ms=12345)
        try:
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 12345
        finally:
            conn.close()

        assert lsr.connect(db).execute("PRAGMA busy_timeout").fetchone()[0] == 60_000

    def test_is_read_write_and_can_write(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [("E1", "b", OLD_TS)])

        conn = lsr.connect(db)  # mode=rw, not ro
        try:
            conn.execute(
                "INSERT INTO events (id,type,stream,room,topic,from_agent,to_agent,"
                "correlation_id,status,body,created_at,hlc) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("E2", "", "", "", "", "", "", "", "", "b2", NEW_TS, ""),
            )
            conn.commit()
        finally:
            conn.close()

        assert _count(db) == 2
        assert "E2" in _ids(db)

    def test_missing_db_raises_and_does_not_create_it(self, tmp_path):
        missing = tmp_path / "nope.db"

        with pytest.raises(sqlite3.OperationalError):
            lsr.connect(str(missing))

        assert not missing.exists()  # mode=rw never silently creates a new DB


# ---------------------------------------------------------------------------
# plan edges
# ---------------------------------------------------------------------------

class TestPlanEdges:
    def test_retention_zero_counts_everything_as_old(self, tmp_path):
        # GAP/current behavior: retention_days=0 is not "keep all"; the cutoff
        # is "now", so rows from the last hour count as old and would_archive
        # equals total. Pinned so a future "fix" cannot change it silently.
        db = _make_db(tmp_path / "ls.db",
                      [("E1", "b", _stamp(40)), ("E2", "b", _stamp(1))])

        info = lsr.plan(db, 0)

        assert info["total"] == 2
        assert info["would_archive"] == 2
        assert info["would_keep"] == 0

    def test_negative_retention_counts_everything_as_old(self, tmp_path):
        # GAP/current behavior: a negative retention pushes the cutoff into the
        # future, so every row is "old" and an apply would delete the stream.
        db = _make_db(tmp_path / "ls.db",
                      [("E1", "b", OLD_TS), ("E2", "b", NEW_TS)])

        info = lsr.plan(db, -1)

        assert info["would_archive"] == 2
        assert info["would_keep"] == 0


# ---------------------------------------------------------------------------
# cursors_in_db edges
# ---------------------------------------------------------------------------

class TestCursorsInDbEdges:
    def test_directory_state_file_is_skipped(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [("E1", "b", OLD_TS)])
        directory = tmp_path / "state-dir"
        directory.mkdir()
        valid = _state(tmp_path, {"cursor": "E1"}, "ok.json")

        # a directory raises IsADirectoryError (an OSError) on read_text and is
        # skipped by the existing guard, alongside a missing file
        found = lsr.cursors_in_db(db, [str(directory), str(tmp_path / "missing.json"),
                                      valid])

        assert [c["cursor"] for c in found] == ["E1"]

    def test_empty_cursor_falls_through_to_since_event_id(self, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [("E1", "b", OLD_TS), ("E2", "b", MID_TS)])
        state = _state(tmp_path, {"cursor": "", "since_event_id": "E2"}, "s.json")

        found = lsr.cursors_in_db(db, [state])

        assert [c["cursor"] for c in found] == ["E2"]
        assert found[0]["created_at"] == MID_TS

    def test_non_object_json_state_file_raises_attribute_error(self, tmp_path):
        # GAP/current behavior: only JSONDecodeError and OSError are caught, so
        # a syntactically valid JSON array/string crashes the guard with
        # AttributeError instead of being skipped. Pinned as observed; a fix
        # (isinstance(state, dict)) would turn this into a skip and update the
        # assertion.
        db = _make_db(tmp_path / "ls.db", [("E1", "b", OLD_TS)])
        bad = tmp_path / "list.json"
        bad.write_text("[1,2,3]")

        with pytest.raises(AttributeError):
            lsr.cursors_in_db(db, [str(bad)])


# ---------------------------------------------------------------------------
# archive edges
# ---------------------------------------------------------------------------

class TestArchiveEdges:
    def test_zero_old_rows_writes_valid_empty_gzip(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [("E1", "b", NEW_TS)])
        dest = tmp_path / "empty.jsonl.gz"

        result = lsr.archive(db, CUTOFF, str(dest))

        assert result == {"archive": str(dest), "events": 0}
        assert Path(dest).exists()
        # the empty archive is still readable gzip, just zero lines
        with gzip.open(dest, "rt", encoding="ascii") as fh:
            assert sum(1 for _ in fh) == 0

    def test_row_equal_to_cutoff_is_not_archived(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [
            ("BEFORE", "b", "2026-06-30T23:59:59Z"),
            ("AT", "b", CUTOFF),
            ("AFTER", "b", "2026-07-01T00:00:01Z"),
        ])
        dest = tmp_path / "arch.jsonl.gz"

        result = lsr.archive(db, CUTOFF, str(dest))

        assert result["events"] == 1
        with gzip.open(dest, "rt", encoding="ascii") as fh:
            ids = {json.loads(line)["id"] for line in fh if line.strip()}
        # strict "<": the boundary row is neither archived nor (see prune) deleted
        assert ids == {"BEFORE"}

    def test_blob_body_is_stringified_by_default_str(self, tmp_path):
        # default=str keeps the archive working for a BLOB body instead of
        # raising TypeError; it stringifies as "b'...'"
        db = _make_db_blob(tmp_path / "ls.db", "BLOBROW", b"\x00\x01\x02raw", OLD_TS)
        dest = tmp_path / "blob.jsonl.gz"

        result = lsr.archive(db, CUTOFF, str(dest))

        assert result["events"] == 1
        with gzip.open(dest, "rt", encoding="ascii") as fh:
            line = json.loads(fh.readline())
        assert isinstance(line["body"], str)
        assert line["body"].startswith("b'") and "raw" in line["body"]

    def test_non_ascii_body_round_trips(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [("U1", _UTF8_BODY, OLD_TS)])
        dest = tmp_path / "uni.jsonl.gz"

        lsr.archive(db, CUTOFF, str(dest))

        with gzip.open(dest, "rt", encoding="ascii") as fh:
            line = json.loads(fh.readline())
        # ensure_ascii escapes on write, the text is decoded back exactly
        assert line["body"] == _UTF8_BODY


# ---------------------------------------------------------------------------
# prune edges
# ---------------------------------------------------------------------------

class TestPruneEdges:
    def test_row_equal_to_cutoff_is_kept(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [
            ("BEFORE", "b", "2026-06-30T23:59:59Z"),
            ("AT", "b", CUTOFF),
            ("AFTER", "b", "2026-07-01T00:00:01Z"),
        ])

        result = lsr.prune(db, CUTOFF)

        assert result == {"deleted": 1}
        # consistent with archive: the cutoff row is kept, not deleted
        assert _ids(db) == ["AFTER", "AT"]

    def test_empty_table_returns_zero(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [])

        assert lsr.prune(db, CUTOFF) == {"deleted": 0}
        assert _count(db) == 0

    def test_all_new_returns_zero(self, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [("E1", "b", NEW_TS), ("E2", "b", NEW_TS)])

        assert lsr.prune(db, CUTOFF) == {"deleted": 0}
        assert _ids(db) == ["E1", "E2"]

    def test_missing_db_raises_and_does_not_create_it(self, tmp_path):
        missing = tmp_path / "nope.db"

        with pytest.raises(sqlite3.OperationalError):
            lsr.prune(str(missing), CUTOFF)

        assert not missing.exists()  # prune never creates a DB either


# ---------------------------------------------------------------------------
# run edges (guard boundary, dry-run refusal, zero-old apply, mixed reason)
# ---------------------------------------------------------------------------

class TestRunEdges:
    def _mixed_db(self, tmp_path):
        return _make_db(tmp_path / "ls.db", [
            ("old1", "b", _stamp(40)),
            ("new1", "b", _stamp(1)),
        ])

    def test_apply_with_new_cursor_only_prunes_old_and_keeps_cursor(self, tmp_path):
        db = self._mixed_db(tmp_path)
        state = _state(tmp_path, {"cursor": "new1"}, "new.json")
        backups = tmp_path / "backups"

        result = lsr.run(db, 30, str(backups), True, [state], palace_export=False)

        assert result["mode"] == "applied"
        assert result["deleted"] == 1
        assert result["events"] == 1
        assert [g["cursor"] for g in result["guarded_cursors"]] == ["new1"]
        assert _ids(db) == ["new1"]  # old row gone, new cursor row survives
        assert Path(result["backup"]).exists()
        assert Path(result["archive"]).exists()

    def test_dry_run_with_old_cursor_refuses_too(self, tmp_path):
        # GAP/current behavior: the cursor guard runs BEFORE the apply check, so
        # a dry-run exits 2 instead of printing a plan. Pinned as observed; a
        # fix would move the check after the apply branch (or warn in dry-run).
        db = self._mixed_db(tmp_path)
        state = _state(tmp_path, {"cursor": "old1"}, "old.json")
        backups = tmp_path / "backups"

        with pytest.raises(lsr.PruneRefused, match="old1"):
            lsr.run(db, 30, str(backups), False, [state], palace_export=False)

        assert _ids(db) == ["new1", "old1"]  # nothing touched
        assert not backups.exists()

    def test_apply_with_zero_old_rows_succeeds_with_empty_archive(self, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [("new1", "b", _stamp(1)), ("new2", "b", _stamp(2))])

        result = lsr.run(db, 30, str(tmp_path / "backups"), True, [],
                         palace_export=False)

        assert result["mode"] == "applied"
        assert result["deleted"] == 0
        assert result["events"] == 0
        assert Path(result["archive"]).exists()
        with gzip.open(result["archive"], "rt", encoding="ascii") as fh:
            assert sum(1 for _ in fh) == 0
        assert _ids(db) == ["new1", "new2"]

    def test_mixed_cursors_refuse_and_reason_lists_only_old(self, tmp_path):
        db = self._mixed_db(tmp_path)
        old_state = _state(tmp_path, {"cursor": "old1"}, "old.json")
        new_state = _state(tmp_path, {"cursor": "new1"}, "new.json")

        with pytest.raises(lsr.PruneRefused) as ei:
            lsr.run(db, 30, str(tmp_path / "backups"), True,
                    [old_state, new_state], palace_export=False)

        reason = str(ei.value)
        assert "old1" in reason
        assert "new1" not in reason  # only the inside (old) cursor is joined
        assert _ids(db) == ["new1", "old1"]  # nothing deleted
        assert not (tmp_path / "backups").exists()


# ---------------------------------------------------------------------------
# backup edges
# ---------------------------------------------------------------------------

class TestBackupEdges:
    def test_palace_export_false_never_invokes_export(self, tmp_path, monkeypatch):
        src = _make_db(tmp_path / "src.db", [("E1", "b", OLD_TS)])
        calls = []

        def forbidden(*args, **kwargs):
            calls.append(args)
            raise AssertionError("export must not run when palace_export=False")

        monkeypatch.setattr(lsr.subprocess, "run", forbidden)

        target = lsr.backup(str(src), str(tmp_path / "backups"), palace_export=False)

        assert calls == []  # the export step is skipped entirely
        assert Path(target).exists()

    def test_successful_export_still_returns_verified_target(self, tmp_path, monkeypatch):
        src = _make_db(tmp_path / "src.db", [("E1", "b", OLD_TS)])
        seen = {}

        def ok_run(cmd, **kwargs):
            seen["cmd"] = cmd
            # the export writes the dest tree; a zero returncode is success
            return type("P", (), {"returncode": 0, "stderr": ""})()

        monkeypatch.setattr(lsr.subprocess, "run", ok_run)

        target = lsr.backup(str(src), str(tmp_path / "backups"), palace_export=True)

        assert seen["cmd"][:2] == [lsr.MEMPALACE_BIN, "export"]
        assert Path(target).exists()
        assert _count(target) == _count(src)


# ---------------------------------------------------------------------------
# PruneRefused (public symbol)
# ---------------------------------------------------------------------------

class TestPruneRefused:
    def test_is_runtime_error_carrying_the_message(self):
        assert issubclass(lsr.PruneRefused, RuntimeError)
        err = lsr.PruneRefused("refusing to prune")
        assert str(err) == "refusing to prune"
        with pytest.raises(RuntimeError, match="refusing to prune"):
            raise lsr.PruneRefused("refusing to prune")