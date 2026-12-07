"""Tests for scripts/logstream_retention.py.

The safety property under test: a failure at any verification step leaves the
stream untouched, and a guarded cursor blocks the prune entirely.
"""
import datetime as dt
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "logstream_retention.py"
_spec = importlib.util.spec_from_file_location("logstream_retention", SCRIPT)
lr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lr)

EVENTS_SQL = """
CREATE TABLE events (
    id TEXT PRIMARY KEY, type TEXT NOT NULL, stream TEXT NOT NULL,
    room TEXT NOT NULL, topic TEXT, from_agent TEXT NOT NULL, to_agent TEXT,
    correlation_id TEXT, branch TEXT, base_commit TEXT, status TEXT,
    body TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}', origin_replica TEXT,
    origin_seq INTEGER, hlc TEXT);
"""
# Relative to now, so a test written at 23:00 and run at 00:05 splits the same way.
OLD_DAYS = 40
NEW_HOURS = 1
# Sits between the two stamps: old rows fall out of the window, new rows stay.
CUTOFF = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).strftime(
    "%Y-%m-%dT%H:%M:%SZ")


def _stamp(delta):
    return (dt.datetime.now(dt.timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_db(path, old=50, new=50):
    old_stamp, new_stamp = (_stamp(dt.timedelta(days=OLD_DAYS)),
                            _stamp(dt.timedelta(hours=NEW_HOURS)))
    conn = sqlite3.connect(path)
    conn.execute(EVENTS_SQL)
    for i in range(old):
        conn.execute("INSERT INTO events (id, type, stream, room, from_agent, body,"
                     " created_at, hlc) VALUES (?, 'status', 's', 'r', 'a', 'b', ?, ?)",
                     (f"old{i:04d}", old_stamp, f"h{i}"))
    for i in range(new):
        conn.execute("INSERT INTO events (id, type, stream, room, from_agent, body,"
                     " created_at, hlc) VALUES (?, 'status', 's', 'r', 'a', 'b', ?, ?)",
                     (f"new{i:04d}", new_stamp, f"n{i}"))
    conn.commit()
    conn.close()
    return path


def test_plan_splits_old_and_new(tmp_path):
    db = str(make_db(tmp_path / "log.sqlite3"))
    info = lr.plan(db, retention_days=30)
    assert info["total"] == 100
    assert info["would_archive"] == 50 and info["would_keep"] == 50


def test_archive_verifies_line_count(tmp_path):
    db = str(make_db(tmp_path / "log.sqlite3"))
    out = str(tmp_path / "a.jsonl.gz")
    result = lr.archive(db, CUTOFF, out)
    assert result["events"] == 50
    assert Path(out).exists()
    with pytest.raises(Exception):
        lr.archive(db, CUTOFF, out)  # never overwrite silently


def test_prune_removes_only_old_rows(tmp_path):
    db = str(make_db(tmp_path / "log.sqlite3"))
    lr.prune(db, CUTOFF)
    conn = sqlite3.connect(db)
    left = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    oldest = conn.execute("SELECT MIN(created_at) FROM events").fetchone()[0]
    conn.close()
    assert left == 50 and oldest >= CUTOFF  # only rows at/after the cutoff remain


def test_guarded_cursor_blocks_prune_and_leaves_stream_untouched(tmp_path):
    db = str(make_db(tmp_path / "log.sqlite3"))
    state = tmp_path / "watcher.state"
    state.write_text(json.dumps({"cursor": "old0042"}))
    before = lr.plan(db, retention_days=30)
    with pytest.raises(lr.PruneRefused, match="since_event_id"):
        lr.run(db, retention_days=30, backup_dir=str(tmp_path / "b"), apply=True,
               state_files=[str(state)])
    assert lr.plan(db, retention_days=30) == before


def test_failed_backup_leaves_stream_untouched(tmp_path, monkeypatch):
    db = str(make_db(tmp_path / "log.sqlite3"))
    before = lr.plan(db, retention_days=1)

    def broken(*args, **kwargs):
        raise lr.PruneRefused("simulated VACUUM INTO failure")

    monkeypatch.setattr(lr, "backup", broken)
    with pytest.raises(lr.PruneRefused, match="simulated"):
        lr.run(db, retention_days=1, backup_dir=str(tmp_path / "b"), apply=True,
               state_files=[])
    assert lr.plan(db, retention_days=1) == before


def test_dry_run_changes_nothing(tmp_path):
    db = str(make_db(tmp_path / "log.sqlite3"))
    result = lr.run(db, retention_days=1, backup_dir=str(tmp_path / "b"), apply=False,
                    state_files=[])
    assert result["mode"] == "dry-run" and result["would_delete"] == 50
    assert lr.plan(db, retention_days=1)["total"] == 100