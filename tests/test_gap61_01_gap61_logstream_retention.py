#!/usr/bin/env python3
"""GAP61-01: scripts/logstream_retention.py audit (DRY only, pure/mocked fixtures).

The module is a safety-first bounded retention step: plan -> cursor guard ->
backup+verify -> archive+verify -> prune, with --apply the only delete path.
Covered here:

  plan            counts + cutoff format, empty table, missing DB (OperationalError)
  cursors_in_db   cursor/since_event_id, missing file, invalid JSON, no cursor,
                  cursor absent from the DB
  _unused         refuses to overwrite an existing archive/backup target
  backup          verified VACUUM INTO copy; refuses when mempalace export fails;
                  refuses a same-second overwrite
  _verify_backup  missing / empty / row-count-mismatch refused; good copy passes
  archive         gzip JSONL of OLD events only, 12 keys, line-count verify,
                  refuses to overwrite
  prune           deletes OLD only, never NEW, batched loop (BATCH=2)
  run             dry-run leaves the DB untouched and reports counts; refuses
                  when a recorded cursor would be pruned (nothing deleted, no
                  backup); apply does backup+archive+prune and reports them
  main            dry-run rc 0 + JSON stdout; refused rc 2 + JSON stderr;
                  apply end-to-end rc 0

No live services and no real mempalace binary (export disabled or subprocess
mocked); all state is temp dirs and temp SQLite. Production source read-only.
"""

from __future__ import annotations

import datetime as _dt
import gzip
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import logstream_retention as lsr  # noqa: E402


OLD = "2026-01-01T00:00:00Z"
MID = "2026-06-01T00:00:00Z"
NEW = "2026-12-31T00:00:00Z"
CUTOFF = "2026-07-01T00:00:00Z"  # between MID and NEW

SCHEMA = """
CREATE TABLE events (
  id TEXT PRIMARY KEY,
  type TEXT, stream TEXT, room TEXT, topic TEXT,
  from_agent TEXT, to_agent TEXT, correlation_id TEXT, status TEXT,
  body TEXT, created_at TEXT, hlc TEXT
)
"""

COLUMNS = ["id", "type", "stream", "room", "topic", "from_agent", "to_agent",
           "correlation_id", "status", "body", "created_at", "hlc"]


class _FixedDateTime:
    @classmethod
    def now(cls, tz=None):
        return _dt.datetime(2026, 12, 15, 0, 0, 0, tzinfo=_dt.timezone.utc)


class _FakeDT:
    """Deterministic 'now' (2026-12-15) for plan/backup stamps."""
    datetime = _FixedDateTime
    timezone = _dt.timezone
    timedelta = _dt.timedelta


def _row(eid, created_at, **kw):
    d = {"id": eid, "created_at": created_at}
    d.update(kw)
    return d


def _make_db(path, rows):
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute(SCHEMA)
        # explicit ordered insert (id first, then the rest in SCHEMA order)
        conn.executemany(
            "INSERT INTO events (id,type,stream,room,topic,from_agent,to_agent,"
            "correlation_id,status,body,created_at,hlc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(r["id"], r.get("type", ""), r.get("stream", ""), r.get("room", ""),
              r.get("topic", ""), r.get("from_agent", ""), r.get("to_agent", ""),
              r.get("correlation_id", ""), r.get("status", ""), r.get("body", ""),
              r["created_at"], r.get("hlc", "")) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _count(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        conn.close()


def _ids(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [r[0] for r in conn.execute("SELECT id FROM events ORDER BY id")]
    finally:
        conn.close()


def _fixed(monkeypatch):
    monkeypatch.setattr(lsr, "dt", _FakeDT)


def _state(tmp_path, payload, name="state.json"):
    p = tmp_path / name
    if payload is not None:
        p.write_text(json.dumps(payload))
    return p


class TestPlan:
    def test_counts_old_and_new_with_fixed_now(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID), _row("E3", NEW)])
        info = lsr.plan(str(db), 30)  # cutoff 2026-11-15T00:00:00Z
        assert info["total"] == 3
        assert info["would_archive"] == 2
        assert info["would_keep"] == 1
        assert info["cutoff"] == "2026-11-15T00:00:00Z"
        assert info["oldest"] == OLD
        assert info["newest"] == NEW
        assert info["db"] == str(db)

    def test_cutoff_has_utc_z_format(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = _make_db(tmp_path / "ls.db", [_row("E1", OLD)])
        info = lsr.plan(str(db), 30)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
                            info["cutoff"])

    def test_empty_table(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = _make_db(tmp_path / "ls.db", [])
        info = lsr.plan(str(db), 30)
        assert info["total"] == 0
        assert info["oldest"] is None and info["newest"] is None
        assert info["would_archive"] == 0 and info["would_keep"] == 0

    def test_missing_db_raises_operational_error(self, tmp_path):
        with pytest.raises(sqlite3.OperationalError):
            lsr.plan(str(tmp_path / "nope.db"), 30)


class TestCursorsInDb:
    def test_reads_cursor_and_since_event_id_and_skips_bad(self, monkeypatch, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID)])
        s1 = _state(tmp_path, {"cursor": "E1"}, "a.json")
        s2 = _state(tmp_path, {"since_event_id": "E2"}, "b.json")
        s3 = tmp_path / "missing.json"           # absent -> skipped
        s4 = _state(tmp_path, None, "bad.json")  # written below as invalid JSON
        s4.write_text("{not json")
        s5 = _state(tmp_path, {}, "empty.json")  # no cursor -> skipped
        s6 = _state(tmp_path, {"cursor": "NOPE"}, "unknown.json")  # not in DB

        found = lsr.cursors_in_db(str(db), [str(s1), str(s2), str(s3), str(s4),
                                           str(s5), str(s6)])
        by_cursor = {c["cursor"]: c for c in found}
        assert set(by_cursor) == {"E1", "E2"}
        assert by_cursor["E1"]["created_at"] == OLD
        assert by_cursor["E1"]["source"] == str(s1)
        assert by_cursor["E2"]["created_at"] == MID
        assert by_cursor["E2"]["source"] == str(s2)

    def test_no_state_files_returns_empty(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [_row("E1", OLD)])
        assert lsr.cursors_in_db(str(db), []) == []


class TestUnused:
    def test_refuses_overwrite_and_returns_str_when_free(self, tmp_path):
        taken = tmp_path / "taken.bin"
        taken.write_bytes(b"x")
        with pytest.raises(lsr.PruneRefused):
            lsr._unused(taken)
        free = tmp_path / "free.bin"
        assert lsr._unused(free) == str(free)
        assert not free.exists()  # _unused never creates the file


class TestBackup:
    def test_creates_verified_copy(self, tmp_path):
        src = _make_db(tmp_path / "src.db",
                       [_row("E1", OLD), _row("E2", NEW)])
        out = tmp_path / "backups"
        target = lsr.backup(str(src), str(out), palace_export=False)
        assert Path(target).exists()
        assert Path(target).name.startswith("logstream_pre_retention_")
        assert Path(target).suffix == ".sqlite3"
        assert _count(target) == _count(src)
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()

    def test_refuses_when_mempalace_export_fails(self, tmp_path, monkeypatch):
        src = _make_db(tmp_path / "src.db", [_row("E1", OLD)])
        calls = {}

        def fake_run(cmd, **kw):
            calls["cmd"] = cmd
            return type("P", (), {"returncode": 1, "stderr": "boom"})()

        monkeypatch.setattr(lsr.subprocess, "run", fake_run)
        with pytest.raises(lsr.PruneRefused) as ei:
            lsr.backup(str(src), str(tmp_path / "backups"), palace_export=True)
        assert "mempalace export failed rc=1" in str(ei.value)
        assert calls["cmd"][:2] == [lsr.MEMPALACE_BIN, "export"]

    def test_refuses_same_second_overwrite(self, tmp_path, monkeypatch):
        _fixed(monkeypatch)
        src = _make_db(tmp_path / "src.db", [_row("E1", OLD)])
        first = lsr.backup(str(src), str(tmp_path / "backups"), palace_export=False)
        with pytest.raises(lsr.PruneRefused):
            lsr.backup(str(src), str(tmp_path / "backups"), palace_export=False)
        assert Path(first).exists()


class TestVerifyBackup:
    def _src_and_copy(self, tmp_path, src_rows, copy_rows):
        src = _make_db(tmp_path / "src.db", src_rows)
        copy = _make_db(tmp_path / "copy.db", copy_rows)
        return src, copy

    def test_good_copy_passes(self, tmp_path):
        src = _make_db(tmp_path / "src.db", [_row("E1", OLD), _row("E2", NEW)])
        copy = _make_db(tmp_path / "copy.db", [_row("E1", OLD), _row("E2", NEW)])
        assert lsr._verify_backup(str(copy), str(src)) is None

    def test_missing_copy_refused(self, tmp_path):
        src = _make_db(tmp_path / "src.db", [_row("E1", OLD)])
        with pytest.raises(lsr.PruneRefused):
            lsr._verify_backup(str(tmp_path / "nope.db"), str(src))

    def test_empty_copy_refused(self, tmp_path):
        src = _make_db(tmp_path / "src.db", [_row("E1", OLD)])
        empty = tmp_path / "empty.db"
        empty.write_bytes(b"")
        with pytest.raises(lsr.PruneRefused):
            lsr._verify_backup(str(empty), str(src))

    def test_row_count_mismatch_refused(self, tmp_path):
        src, copy = self._src_and_copy(
            tmp_path, [_row("E1", OLD), _row("E2", NEW)], [_row("E1", OLD)])
        with pytest.raises(lsr.PruneRefused):
            lsr._verify_backup(str(copy), str(src))


class TestArchive:
    def test_writes_only_old_events_with_all_keys(self, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID), _row("E3", NEW)])
        dest = tmp_path / "arch.jsonl.gz"
        res = lsr.archive(str(db), CUTOFF, str(dest))
        assert res["events"] == 2
        assert res["archive"] == str(dest)
        with gzip.open(dest, "rt", encoding="ascii") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        assert len(lines) == 2
        assert {ln["id"] for ln in lines} == {"E1", "E2"}
        assert all(set(ln) == set(COLUMNS) for ln in lines)
        assert all(ln["created_at"] < CUTOFF for ln in lines)
        assert "E3" not in {ln["id"] for ln in lines}

    def test_refuses_to_overwrite(self, tmp_path):
        db = _make_db(tmp_path / "ls.db", [_row("E1", OLD)])
        dest = tmp_path / "arch.jsonl.gz"
        dest.write_bytes(b"existing")
        with pytest.raises(lsr.PruneRefused):
            lsr.archive(str(db), CUTOFF, str(dest))


class TestPrune:
    def test_deletes_old_only(self, tmp_path):
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID),
                       _row("E3", NEW), _row("E4", NEW), _row("E5", NEW)])
        res = lsr.prune(str(db), CUTOFF)
        assert res["deleted"] == 2
        assert _ids(db) == ["E3", "E4", "E5"]

    def test_batched_loop_deletes_all(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lsr, "BATCH", 2)
        db = _make_db(tmp_path / "ls.db",
                      [_row(f"E{i}", OLD) for i in range(5)])
        res = lsr.prune(str(db), CUTOFF)
        assert res["deleted"] == 5
        assert _ids(db) == []


class TestRun:
    def _db(self, tmp_path):
        return _make_db(tmp_path / "ls.db",
                       [_row("E1", OLD), _row("E2", MID), _row("E3", NEW)])

    def test_dry_run_leaves_db_untouched(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = self._db(tmp_path)
        backups = tmp_path / "backups"
        res = lsr.run(str(db), 30, str(backups), False, [])
        assert res["mode"] == "dry-run"
        assert res["would_archive"] == 2 and res["would_keep"] == 1
        assert res["would_delete"] == 2
        assert res["guarded_cursors"] == []
        assert _count(db) == 3
        assert not backups.exists() or not any(backups.iterdir())

    def test_refuses_when_cursor_would_be_pruned(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = self._db(tmp_path)
        state = _state(tmp_path, {"cursor": "E1"})  # OLD, before cutoff
        backups = tmp_path / "backups"
        with pytest.raises(lsr.PruneRefused) as ei:
            lsr.run(str(db), 30, str(backups), True, [str(state)],
                    palace_export=False)
        assert "cursor" in str(ei.value).lower()
        assert _count(db) == 3           # nothing deleted
        assert not backups.exists() or not any(backups.iterdir())

    def test_apply_does_backup_archive_prune(self, monkeypatch, tmp_path):
        _fixed(monkeypatch)
        db = self._db(tmp_path)
        state = _state(tmp_path, {})      # no cursor
        backups = tmp_path / "backups"
        res = lsr.run(str(db), 30, str(backups), True, [str(state)],
                      palace_export=False)
        assert res["mode"] == "applied"
        assert res["deleted"] == 2
        assert res["events"] == 2
        assert Path(res["backup"]).exists()
        assert Path(res["archive"]).exists()
        assert _ids(db) == ["E3"]
        archived = [json.loads(l) for l in
                    gzip.open(res["archive"], "rt", encoding="ascii")]
        assert {ln["id"] for ln in archived} == {"E1", "E2"}


class TestMain:
    def _patch_defaults(self, monkeypatch):
        # avoid the real watcher state files leaking into the test
        monkeypatch.setattr(lsr, "DEFAULT_STATE_FILES", [])
        _fixed(monkeypatch)

    def test_dry_run_prints_json_and_returns_0(self, monkeypatch, tmp_path, capsys):
        self._patch_defaults(monkeypatch)
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID), _row("E3", NEW)])
        rc = lsr.main(["--db", str(db), "--retention-days", "30",
                       "--backup-dir", str(tmp_path / "backups"),
                       "--state-file", str(tmp_path / "none.json")])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["mode"] == "dry-run"
        assert payload["would_archive"] == 2

    def test_refused_returns_2_and_json_on_stderr(self, monkeypatch, tmp_path,
                                                  capsys):
        self._patch_defaults(monkeypatch)
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", NEW)])
        state = _state(tmp_path, {"cursor": "E1"})
        rc = lsr.main(["--db", str(db), "--retention-days", "30",
                       "--backup-dir", str(tmp_path / "backups"),
                       "--state-file", str(state)])
        assert rc == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        payload = json.loads(captured.err)
        assert payload["mode"] == "refused"
        assert "cursor" in payload["reason"].lower()

    def test_apply_end_to_end_returns_0(self, monkeypatch, tmp_path, capsys):
        self._patch_defaults(monkeypatch)
        db = _make_db(tmp_path / "ls.db",
                      [_row("E1", OLD), _row("E2", MID), _row("E3", NEW)])
        state = _state(tmp_path, {})
        rc = lsr.main(["--db", str(db), "--retention-days", "30",
                       "--backup-dir", str(tmp_path / "backups"),
                       "--state-file", str(state),
                       "--apply", "--no-palace-export"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["mode"] == "applied"
        assert payload["deleted"] == 2
        assert _ids(db) == ["E3"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])