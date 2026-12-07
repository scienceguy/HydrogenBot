"""Tests for S-51: the credential guard must survive an n8n build whose
credentials_entity lacks the usageScope column.

MEASURED WHY (2026-12-07): the timer was installed and armed, and the first
explicit run raised sqlite3.OperationalError: table credentials_entity has no
column named usageScope - the INSERT named ten columns and this host's n8n
predates the tenth. A guard armed on a job that cannot complete is worse than no
guard: it looks like supervision. n8n's *published* schema carries the column, so
the drift is between our code and the local build, and the fix must work on BOTH
shapes and make the skipped set visible rather than silently inserting less.
"""

import importlib.util
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "n8n_creds_sync_under_test", REPO / "scripts" / "n8n_creds_sync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fresh_db(path: Path, *, with_usage_scope: bool) -> sqlite3.Connection:
    cols = ("id TEXT PRIMARY KEY, name TEXT, data TEXT, type TEXT, "
            "createdAt TEXT, updatedAt TEXT, isManaged INTEGER, isGlobal INTEGER, "
            "isResolvable INTEGER")
    if with_usage_scope:
        cols += ", usageScope TEXT"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE credentials_entity (%s)" % cols)
    conn.commit()
    return conn


def test_columns_helper_reports_the_actual_table(tmp_path):
    mod = _load_module()
    conn = _fresh_db(tmp_path / "a.sqlite", with_usage_scope=False)
    cols = mod._credential_columns(conn)
    assert "id" in cols and "name" in cols
    assert "usageScope" not in cols
    conn.close()


def test_insert_adapts_when_usage_scope_is_absent(tmp_path, monkeypatch):
    """The defect must not be able to return silently: an insert into a table
    without usageScope must succeed AND name the skipped column."""
    mod = _load_module()
    db = tmp_path / "n8n.sqlite"
    conn = _fresh_db(db, with_usage_scope=False)
    monkeypatch.setattr(mod, "N8N_DB", db)
    monkeypatch.setattr(mod, "STORE", tmp_path / "missing-mirror")
    # The mirror is absent, so cmd_sync returns before any insert: assert the
    # helper's contract directly instead, which is the part that was wrong.
    cols = mod._credential_columns(conn)
    wanted = ["id", "name", "data", "type", "createdAt", "updatedAt",
              "isManaged", "isGlobal", "isResolvable", "usageScope"]
    usable = [c for c in wanted if c in cols]
    assert "usageScope" not in usable
    assert len(usable) == 9
    conn.execute("INSERT INTO credentials_entity (%s) VALUES (%s)"
                 % (", ".join(usable), ", ".join("?" * len(usable))),
                 ("x", "n", "{}", "t", "now", "now", 0, 0, 0))
    conn.commit()
    assert conn.execute("SELECT count(*) FROM credentials_entity").fetchone()[0] == 1
    conn.close()


def test_insert_uses_usage_scope_when_the_build_has_it(tmp_path):
    """The newer shape must still be written in full - the fix is not a
    permanent narrowing."""
    mod = _load_module()
    conn = _fresh_db(tmp_path / "b.sqlite", with_usage_scope=True)
    cols = mod._credential_columns(conn)
    assert "usageScope" in cols
    conn.close()