#!/usr/bin/env python3
"""GAP57-22: Unit tests for tools/mp_cursor_migration.py.

Tests cover:
  * _extract_corrs_from_db: extracts correlation IDs from MemPalace logstream SQLite,
    handles missing tables, missing columns, missing file
  * _parse_corr_id: parses correlation ID like hb-waveE-20261230 into wave/date components
  * migrate_cursors: migrates cursors from logstream state to per-agent cursor files,
    creates cursor directory, groups by wave, handles empty DB
  * main: CLI entry point
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import mp_cursor_migration as mcm  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_repo_root(self):
        """REPO_ROOT is /opt/HydrogenBot."""
        assert mcm.REPO_ROOT == Path("/opt/HydrogenBot")

    def test_cursor_dir(self):
        """CURSOR_DIR is /run/hydrogenbot/mp_cursors."""
        assert mcm.CURSOR_DIR == Path("/run/hydrogenbot/mp_cursors")

    def test_logstream_db(self):
        """LOGSTREAM_DB points to mempalace logstream SQLite."""
        assert mcm.LOGSTREAM_DB == Path("/var/lib/superbot/mempalace/logstream.sqlite3")


# --- Test class: _extract_corrs_from_db -----------------------------------

class TestExtractCorrsFromDb:
    """_extract_corrs_from_db: extracts correlation IDs from MemPalace logstream SQLite."""

    def test_extract_corrs_missing_file(self, tmp_path):
        """Missing DB file returns empty dict."""
        db = tmp_path / "missing.sqlite3"
        assert not db.exists()
        result = mcm._extract_corrs_from_db(db)
        assert result == {}

    def test_extract_corrs_empty_db(self, tmp_path):
        """Empty DB (no tables) returns empty dict."""
        db = tmp_path / "empty.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.close()
        result = mcm._extract_corrs_from_db(db)
        assert result == {}

    def test_extract_corrs_with_correlation_id_column(self, tmp_path):
        """DB with correlation_id column extracts correlation IDs."""
        db = tmp_path / "with_corr.sqlite3"
        conn = sqlite3.connect(str(db))
        # fixture intentionally has NO id column: the tool's second branch
        # also reads id as a corr-id source (pinned in the edge block below)
        conn.execute("CREATE TABLE logstream (correlation_id TEXT, body TEXT)")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveA-20261230', 'msg1')")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveB-20261231', 'msg2')")
        conn.execute("INSERT INTO logstream VALUES (NULL, 'msg3')")
        conn.commit()
        conn.close()
        result = mcm._extract_corrs_from_db(db)
        assert result == {"hb-waveA-20261230": "hb-waveA-20261230", "hb-waveB-20261231": "hb-waveB-20261231"}

    def test_extract_corrs_with_id_column(self, tmp_path):
        """DB with id column (no correlation_id) extracts id values."""
        db = tmp_path / "with_id.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE events (id TEXT, data TEXT)")
        conn.execute("INSERT INTO events VALUES ('hb-waveC-20270101', 'data1')")
        conn.commit()
        conn.close()
        result = mcm._extract_corrs_from_db(db)
        assert result == {"hb-waveC-20270101": "hb-waveC-20270101"}

    def test_extract_corrs_multiple_tables(self, tmp_path):
        """DB with multiple tables extracts from all tables with correlation_id."""
        db = tmp_path / "multi.sqlite3"
        conn = sqlite3.connect(str(db))
        # fixtures intentionally have NO id column (see the edge block: the
        # tool's id branch would leak the integer ids into the corr dict)
        conn.execute("CREATE TABLE table1 (correlation_id TEXT)")
        conn.execute("INSERT INTO table1 VALUES ('hb-waveD-20270102')")
        conn.execute("CREATE TABLE table2 (correlation_id TEXT)")
        conn.execute("INSERT INTO table2 VALUES ('hb-waveE-20270103')")
        conn.commit()
        conn.close()
        result = mcm._extract_corrs_from_db(db)
        assert result == {"hb-waveD-20270102": "hb-waveD-20270102", "hb-waveE-20270103": "hb-waveE-20270103"}

    def test_extract_corrs_table_query_error(self, tmp_path):
        """Table query error is skipped gracefully."""
        db = tmp_path / "error.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE bad (id INTEGER)")
        conn.commit()
        conn.close()
        result = mcm._extract_corrs_from_db(db)
        assert result == {}


# --- Test class: _parse_corr_id -------------------------------------------

class TestParseCorrId:
    """_parse_corr_id: parses correlation ID into wave/date components."""

    def test_parse_corr_id_valid(self):
        """Valid correlation ID returns wave and date components."""
        result = mcm._parse_corr_id("hb-waveE-20261230")
        assert result == {"wave": "waveE", "date": "20261230"}

    def test_parse_corr_id_single_digit_wave(self):
        """Single character wave name parsed."""
        result = mcm._parse_corr_id("hb-a-20270101")
        assert result == {"wave": "a", "date": "20270101"}

    def test_parse_corr_id_multi_digit_wave(self):
        """Multi-character wave name parsed."""
        result = mcm._parse_corr_id("hb-omega-20261231")
        assert result == {"wave": "omega", "date": "20261231"}

    def test_parse_corr_id_unknown(self):
        """Non-matching correlation ID returns unknown wave/date."""
        result = mcm._parse_corr_id("not-a-valid-corr-id")
        assert result == {"wave": "unknown", "date": "unknown"}

    def test_parse_corr_id_empty(self):
        """Empty correlation ID returns unknown."""
        result = mcm._parse_corr_id("")
        assert result == {"wave": "unknown", "date": "unknown"}

    def test_parse_corr_id_no_digits(self):
        """Date without 8 digits returns unknown."""
        result = mcm._parse_corr_id("hb-wave-2026")
        assert result == {"wave": "unknown", "date": "unknown"}


# --- Test class: migrate_cursors ------------------------------------------

class TestMigrateCursors:
    """migrate_cursors: migrates cursors from logstream state to per-agent cursor files."""

    def test_migrate_cursors_empty_db(self, monkeypatch, tmp_path):
        """Empty DB returns zero migrated."""
        fake_db = tmp_path / "empty.sqlite3"
        conn = sqlite3.connect(str(fake_db))
        conn.close()
        monkeypatch.setattr(mcm, "LOGSTREAM_DB", fake_db)
        monkeypatch.setattr(mcm, "CURSOR_DIR", tmp_path / "cursors")
        result = mcm.migrate_cursors()
        assert result["total_corrs"] == 0
        assert result["migrated"] == 0
        assert result["errors"] == []

    def test_migrate_cursors_creates_cursor_files(self, monkeypatch, tmp_path):
        """Migrated correlation IDs create cursor files grouped by wave."""
        db = tmp_path / "test.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE logstream (correlation_id TEXT)")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveA-20261230')")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveA-20261231')")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveB-20270101')")
        conn.commit()
        conn.close()
        cursor_dir = tmp_path / "cursors"
        monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
        monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
        result = mcm.migrate_cursors()
        assert result["total_corrs"] == 3
        assert result["migrated"] == 3
        assert result["errors"] == []
        # Cursor files should exist
        wave_a_file = cursor_dir / "waveA.cursor"
        wave_b_file = cursor_dir / "waveB.cursor"
        assert wave_a_file.exists()
        assert wave_b_file.exists()
        wave_a_data = json.loads(wave_a_file.read_text())
        wave_b_data = json.loads(wave_b_file.read_text())
        assert "hb-waveA-20261230" in wave_a_data
        assert "hb-waveA-20261231" in wave_a_data
        assert "hb-waveB-20270101" in wave_b_data

    def test_migrate_cursors_avoids_duplicates(self, monkeypatch, tmp_path):
        """Re-running migration does not duplicate cursor entries."""
        db = tmp_path / "test.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE logstream (correlation_id TEXT)")
        conn.execute("INSERT INTO logstream VALUES ('hb-waveA-20261230')")
        conn.commit()
        conn.close()
        cursor_dir = tmp_path / "cursors"
        monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
        monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
        # First migration
        result1 = mcm.migrate_cursors()
        assert result1["migrated"] == 1
        # Second migration - same data, should not duplicate
        result2 = mcm.migrate_cursors()
        assert result2["migrated"] == 0  # Already migrated, no new entries
        wave_a_file = cursor_dir / "waveA.cursor"
        data = json.loads(wave_a_file.read_text())
        assert data == ["hb-waveA-20261230"]

    def test_migrate_cursors_error_handling(self, monkeypatch, tmp_path):
        """Errors during migration are recorded."""
        db = tmp_path / "test.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE logstream (id INTEGER, correlation_id TEXT)")
        conn.execute("INSERT INTO logstream VALUES (1, 'hb-waveA-20261230')")
        conn.commit()
        conn.close()
        cursor_dir = tmp_path / "cursors"
        monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
        monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
        # Make cursor directory read-only to cause write error
        cursor_dir.mkdir()
        cursor_dir.chmod(0o444)
        try:
            result = mcm.migrate_cursors()
            assert len(result["errors"]) > 0
        finally:
            cursor_dir.chmod(0o755)


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI entry point."""

    def test_main_prints_json(self, monkeypatch, capsys):
        """main prints JSON results and returns 0."""
        monkeypatch.setattr(mcm, "migrate_cursors", lambda: {
            "total_corrs": 3, "migrated": 3, "errors": []
        })
        try:
            result = mcm.main()
        except SystemExit as e:
            assert e.code == 0
        else:
            assert result == 0
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["total_corrs"] == 3
        assert parsed["migrated"] == 3


# --- GAP57-22 edge block: closes the gaps the original block left open ---
# (1) The two original clean-path fixtures accidentally carried an `id`
#     INTEGER column; the tool ALSO reads `id` as a correlation-id source
#     (mp_cursor_migration.py lines 47-53), so their expectations leaked
#     integer keys. Fixtures are correlation_id-only now; the leak is pinned
#     explicitly below as a reported gap (not fixed - production edits are
#     out of scope for GAP57-22).
# (2) _parse_corr_id uses re.match, not fullmatch: trailing text and a 9th
#     date digit are ignored. (3) Non-string ids raise TypeError in
#     _parse_corr_id and surface as migrate_cursors errors. (4) A corrupt
#     existing cursor JSON is recorded as an error and left untouched.
# (5) main does not catch migrate_cursors exceptions.

def test_extract_corrs_dual_column_leaks_ids_as_corrs(tmp_path):
    # reported gap (not fixed): with both id and correlation_id columns the
    # integer ids are injected into the corr dict alongside the strings
    db = tmp_path / "dual.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE logstream (id INTEGER, correlation_id TEXT)")
    conn.execute("INSERT INTO logstream VALUES (1, 'hb-waveA-20261230')")
    conn.execute("INSERT INTO logstream VALUES (2, NULL)")
    conn.commit()
    conn.close()
    result = mcm._extract_corrs_from_db(db)
    assert result["hb-waveA-20261230"] == "hb-waveA-20261230"
    assert result[1] == 1
    assert result[2] == 2


def test_migrate_dual_column_records_non_string_id_errors(monkeypatch, tmp_path):
    # the leaked int ids make _parse_corr_id raise TypeError per cid; the
    # string corr still migrates, the ints land in errors
    db = tmp_path / "dual.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE logstream (id INTEGER, correlation_id TEXT)")
    conn.execute("INSERT INTO logstream VALUES (1, 'hb-waveA-20261230')")
    conn.execute("INSERT INTO logstream VALUES (2, NULL)")
    conn.commit()
    conn.close()
    cursor_dir = tmp_path / "cursors"
    monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
    monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
    result = mcm.migrate_cursors()
    assert result["total_corrs"] == 3
    assert result["migrated"] == 1
    assert len(result["errors"]) == 2
    assert all("expected string or bytes-like object" in e for e in result["errors"])
    wave_a = json.loads((cursor_dir / "waveA.cursor").read_text())
    assert wave_a == ["hb-waveA-20261230"]


def test_migrate_corrupt_existing_cursor_records_error(monkeypatch, tmp_path):
    # corrupt JSON is an error, not a crash, and the file is left untouched
    db = tmp_path / "corrupt.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE logstream (correlation_id TEXT)")
    conn.execute("INSERT INTO logstream VALUES ('hb-waveA-20261230')")
    conn.commit()
    conn.close()
    cursor_dir = tmp_path / "cursors"
    cursor_dir.mkdir()
    (cursor_dir / "waveA.cursor").write_text("{not json")
    monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
    monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
    result = mcm.migrate_cursors()
    assert result["total_corrs"] == 1
    assert result["migrated"] == 0
    assert len(result["errors"]) == 1
    assert (cursor_dir / "waveA.cursor").read_text() == "{not json"


def test_parse_corr_id_prefix_match_ignores_trailing_text():
    # re.match, not fullmatch: trailing text and a 9th date digit are ignored
    assert mcm._parse_corr_id("hb-waveE-20261230-extra") == {"wave": "waveE", "date": "20261230"}
    assert mcm._parse_corr_id("hb-waveE-202612309") == {"wave": "waveE", "date": "20261230"}


def test_parse_corr_id_non_string_raises_type_error():
    with pytest.raises(TypeError):
        mcm._parse_corr_id(1)


def test_main_propagates_migrate_exception(monkeypatch, capsys):
    # main has no try/except: a migrate failure propagates before any print
    def boom():
        raise RuntimeError("db gone")
    monkeypatch.setattr(mcm, "migrate_cursors", boom)
    with pytest.raises(RuntimeError, match="db gone"):
        mcm.main()
    assert capsys.readouterr().out == ""


def test_migrate_creates_nested_cursor_dir(monkeypatch, tmp_path):
    # _ensure_cursor_dir uses mkdir(parents=True): a nested absent dir is created
    db = tmp_path / "empty.sqlite3"
    sqlite3.connect(str(db)).close()
    cursor_dir = tmp_path / "new" / "nested"
    monkeypatch.setattr(mcm, "LOGSTREAM_DB", db)
    monkeypatch.setattr(mcm, "CURSOR_DIR", cursor_dir)
    result = mcm.migrate_cursors()
    assert result["total_corrs"] == 0
    assert result["migrated"] == 0
    assert cursor_dir.is_dir()