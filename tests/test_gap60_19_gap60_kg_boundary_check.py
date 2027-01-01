"""GAP60-19: scripts/kg_boundary_check.py - KG single-valued boundary check.

Contract (from the module source):
- _to_ms(ts): None/empty -> None; strips; trailing "Z" -> "+00:00";
  naive -> UTC; invalid -> None; returns int(epoch*1000) (microsecond
  precision truncated by int()).
- _rows(conn, subject, predicate): tries subject, subject.replace("_","%5F")
  and unquote(subject), dedups by (object, valid_from, valid_to); excludes
  rows with valid_from NULL.
- current_count(conn, subject, predicate, at): rows with frm <= at and
  (to is NULL or to >= at) - CLOSED interval, so both sides of a transition
  instant count 2 at the instant itself.
- value_at(conn, subject, predicate, at): the current row with the LATEST
  valid_from at `at`; None when none current.
- shift(ts, millis): "%Y-%m-%dT%H:%M:%SZ" only, ms precision, 3-digit ms,
  trailing Z; ValueError on any other format.
- check_fact(conn, subject, predicate): every distinct valid_to is a
  transition; t-1ms and t+1ms must each have exactly one current value;
  live = current at real now (second precision); ok = live == 1 and no
  problems.
- scan(db): read-only; overlaps = any earlier row with NULL valid_to or
  rows[j].from < rows[i].to (O(n^2) over sorted rows); dangling = valid_to
  with no successor whose valid_from string EQUALS it (string equality, not
  instant); ok/alert = no overlaps and no dangling.
- main(argv): --scan prints JSON exit 0/1; without --scan requires
  --subject and --predicate (parser.error -> exit 2); prints check_fact JSON
  exit 0/1.

Fixtures: tmp SQLite copy with the triples table (object, subject, predicate,
valid_from, valid_to). Pure/mocked, no live hub DB. DRY only.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

_SPEC = importlib.util.spec_from_file_location(
    "kgbc", Path("/opt/HydrogenBot/scripts/kg_boundary_check.py"),
)
kgbc = importlib.util.module_from_spec(_SPEC)
sys.modules["kgbc"] = kgbc
_SPEC.loader.exec_module(kgbc)

SUBJECT = "poly_us_trader"
PREDICATE = "measured_win_rate_92_99c"


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _db(tmp_path, rows):
    p = tmp_path / "kg.sqlite3"
    conn = sqlite3.connect(str(p))
    conn.execute(
        "CREATE TABLE triples (object TEXT, subject TEXT, predicate TEXT, "
        "valid_from TEXT, valid_to TEXT)")
    conn.executemany("INSERT INTO triples VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return p


def _conn(db):
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


# ---------------------------------------------------------------------------
# _to_ms
# ---------------------------------------------------------------------------

class TestToMs:
    def test_z_form_epoch_ms(self):
        assert kgbc._to_ms("2026-01-01T00:00:00Z") == 1767225600000

    def test_offset_form_equals_z_form(self):
        assert kgbc._to_ms("2026-01-01T00:00:00+00:00") == \
            kgbc._to_ms("2026-01-01T00:00:00Z")

    def test_naive_assumed_utc(self):
        assert kgbc._to_ms("2026-01-01T00:00:00") == \
            kgbc._to_ms("2026-01-01T00:00:00Z")

    def test_whitespace_stripped(self):
        assert kgbc._to_ms("  2026-01-01T00:00:00Z  ") == \
            kgbc._to_ms("2026-01-01T00:00:00Z")

    def test_millisecond_precision(self):
        assert kgbc._to_ms("2026-01-01T00:00:00.500Z") == \
            1767225600500

    def test_microseconds_truncated_by_int(self):
        # quirk: int(timestamp*1000) truncates sub-ms rather than rounding
        assert kgbc._to_ms("2026-01-01T00:00:00.123456Z") == \
            kgbc._to_ms("2026-01-01T00:00:00.123Z")

    def test_none_and_empty(self):
        assert kgbc._to_ms(None) is None
        assert kgbc._to_ms("") is None
        assert kgbc._to_ms("   ") is None

    def test_invalid_returns_none(self):
        assert kgbc._to_ms("not-a-time") is None
        assert kgbc._to_ms("2026-13-01T00:00:00Z") is None


# ---------------------------------------------------------------------------
# shift
# ---------------------------------------------------------------------------

class TestShift:
    def test_minus_one_ms(self):
        assert kgbc.shift("2026-01-01T00:00:00Z", -1) == \
            "2025-12-31T23:59:59.999Z"

    def test_plus_one_ms(self):
        assert kgbc.shift("2026-01-01T00:00:00Z", 1) == \
            "2026-01-01T00:00:00.001Z"

    def test_mid_milliseconds(self):
        assert kgbc.shift("2026-01-01T00:00:00Z", 1500) == \
            "2026-01-01T00:00:01.500Z"

    def test_bad_format_raises(self):
        # quirk/gap: only second-precision "Z" strings are accepted, so a
        # millisecond-precision valid_to would crash the transition loop
        with pytest.raises(ValueError):
            kgbc.shift("2026-01-01T00:00:00.500Z", -1)


# ---------------------------------------------------------------------------
# _rows
# ---------------------------------------------------------------------------

class TestRows:
    def test_encoded_subject_matches_decoded(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", "poly%5Fus%5Ftrader", PREDICATE,
             "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            rows = kgbc._rows(conn, "poly_us_trader", PREDICATE)
        assert len(rows) == 1
        assert rows[0][0] == "v1"

    def test_decoded_subject_matches_encoded(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", "poly_us_trader", PREDICATE,
             "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            rows = kgbc._rows(conn, "poly%5Fus%5Ftrader", PREDICATE)
        assert len(rows) == 1
        assert rows[0][0] == "v1"

    def test_no_duplicate_rows(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", "poly%5Fus%5Ftrader", PREDICATE,
             "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            rows = kgbc._rows(conn, "poly_us_trader", PREDICATE)
        keys = [(r[0], r[1], r[2]) for r in rows]
        assert len(keys) == len(set(keys))

    def test_null_valid_from_excluded(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, None, None),
            ("v2", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            rows = kgbc._rows(conn, SUBJECT, PREDICATE)
        assert [r[0] for r in rows] == ["v2"]

    def test_other_predicate_excluded(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, "other", "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            assert kgbc._rows(conn, SUBJECT, PREDICATE) == []


# ---------------------------------------------------------------------------
# current_count (closed interval)
# ---------------------------------------------------------------------------

class TestCurrentCount:
    def test_one_current(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
        ])
        with _conn(db) as conn:
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T00:30:00Z") == 1

    def test_none_validity_counts_as_open(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z", None),
        ])
        with _conn(db) as conn:
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2030-01-01T00:00:00Z") == 1

    def test_boundary_instant_counts_both_sides(self, tmp_path):
        # quirk: closed interval -> at the exact boundary both rows are current
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
            ("v2", SUBJECT, PREDICATE, "2026-01-01T01:00:00Z", None),
        ])
        with _conn(db) as conn:
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T01:00:00Z") == 2
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T00:59:59.999Z") == 1
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T01:00:00.001Z") == 1

    def test_no_current(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2020-01-01T00:00:00Z",
             "2020-01-02T00:00:00Z"),
        ])
        with _conn(db) as conn:
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T00:00:00Z") == 0

    def test_valid_from_after_at_excluded(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
            ("v2", SUBJECT, PREDICATE, "2026-01-01T02:00:00Z", None),
        ])
        with _conn(db) as conn:
            assert kgbc.current_count(
                conn, SUBJECT, PREDICATE, "2026-01-01T00:30:00Z") == 1


# ---------------------------------------------------------------------------
# value_at
# ---------------------------------------------------------------------------

class TestValueAt:
    def test_latest_valid_from_wins(self, tmp_path):
        db = _db(tmp_path, [
            ("old", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
            ("new", SUBJECT, PREDICATE, "2026-01-01T01:00:00Z", None),
        ])
        with _conn(db) as conn:
            assert kgbc.value_at(
                conn, SUBJECT, PREDICATE, "2026-01-01T02:00:00Z") == ["new"]

    def test_boundary_returns_successor(self, tmp_path):
        db = _db(tmp_path, [
            ("old", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
            ("new", SUBJECT, PREDICATE, "2026-01-01T01:00:00Z", None),
        ])
        with _conn(db) as conn:
            # both current at the instant, latest valid_from wins
            assert kgbc.value_at(
                conn, SUBJECT, PREDICATE, "2026-01-01T01:00:00Z") == ["new"]

    def test_none_when_nothing_current(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2020-01-01T00:00:00Z",
             "2020-01-02T00:00:00Z"),
        ])
        with _conn(db) as conn:
            assert kgbc.value_at(
                conn, SUBJECT, PREDICATE, "2026-01-01T00:00:00Z") is None


# ---------------------------------------------------------------------------
# check_fact
# ---------------------------------------------------------------------------

class TestCheckFact:
    def _clean_rows(self, now):
        return [
            ("v1", SUBJECT, PREDICATE, _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=30))),
            ("v2", SUBJECT, PREDICATE, _iso(now - timedelta(minutes=30)),
             None),
        ]

    def test_clean_transitions_ok(self, tmp_path):
        now = _now()
        db = _db(tmp_path, self._clean_rows(now))
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, SUBJECT, PREDICATE)
        assert r["transitions"] == 1
        assert r["problems"] == []
        assert r["live_current"] == 1
        assert r["ok"] is True

    def test_gap_creates_problem(self, tmp_path):
        now = _now()
        rows = [
            ("v1", SUBJECT, PREDICATE, _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=30))),
            ("v2", SUBJECT, PREDICATE, _iso(now - timedelta(minutes=29)),
             None),
        ]
        db = _db(tmp_path, rows)
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, SUBJECT, PREDICATE)
        assert r["ok"] is False
        assert len(r["problems"]) == 1
        assert r["problems"][0]["at_plus_1ms"] == 0
        assert r["problems"][0]["value_after"] is None

    def test_overlap_creates_problem(self, tmp_path):
        now = _now()
        rows = [
            ("v1", SUBJECT, PREDICATE, _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=10))),
            ("v2", SUBJECT, PREDICATE, _iso(now - timedelta(minutes=30)),
             _iso(now + timedelta(hours=1))),
        ]
        db = _db(tmp_path, rows)
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, SUBJECT, PREDICATE)
        assert r["ok"] is False
        assert r["problems"][0]["at_minus_1ms"] == 2

    def test_no_rows_not_ok(self, tmp_path):
        db = _db(tmp_path, [])
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, SUBJECT, PREDICATE)
        assert r["transitions"] == 0
        assert r["live_current"] == 0
        assert r["problems"] == []
        assert r["ok"] is False

    def test_all_expired_not_ok(self, tmp_path):
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2020-01-01T00:00:00Z",
             "2020-01-02T00:00:00Z"),
        ])
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, SUBJECT, PREDICATE)
        assert r["transitions"] == 1
        assert len(r["problems"]) == 1
        assert r["problems"][0]["at_plus_1ms"] == 0
        assert r["live_current"] == 0
        assert r["ok"] is False

    def test_encoded_subject_accepted(self, tmp_path):
        now = _now()
        db = _db(tmp_path, [
            ("v1", "poly%5Fus%5Ftrader", PREDICATE,
             _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=30))),
            ("v2", "poly%5Fus%5Ftrader", PREDICATE,
             _iso(now - timedelta(minutes=30)),
             _iso(now + timedelta(hours=1))),
        ])
        with _conn(db) as conn:
            r = kgbc.check_fact(conn, "poly_us_trader", PREDICATE)
        assert r["ok"] is True
        assert r["live_current"] == 1

    def test_millisecond_transition_crashes(self, tmp_path):
        # gap pinned: shift() only accepts second-precision "Z" strings, so a
        # ms-precision valid_to raises ValueError inside check_fact
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, "2026-01-01T00:00:00Z",
             "2026-01-01T00:00:00.500Z"),
        ])
        with _conn(db) as conn:
            with pytest.raises(ValueError):
                kgbc.check_fact(conn, SUBJECT, PREDICATE)


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

class TestScan:
    def test_clean_db_ok(self, tmp_path):
        t0, t1, t2 = ("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z",
                      "2026-01-01T02:00:00Z")
        db = _db(tmp_path, [
            ("v1", "s1", "p1", t0, t1),
            ("v2", "s1", "p1", t1, None),
        ])
        r = kgbc.scan(str(db))
        assert r["overlapping_intervals"] == []
        assert r["expired_without_successor"] == []
        assert r["ok"] is True
        assert r["alert"] is False
        assert r["db"] == str(db)

    def test_overlap_reported(self, tmp_path):
        t0, t1, t2, t3 = ("2026-01-01T00:00:00Z", "2026-01-01T00:30:00Z",
                          "2026-01-01T01:00:00Z", "2026-01-01T02:00:00Z")
        db = _db(tmp_path, [
            ("v1", "s1", "p1", t0, t2),
            ("v2", "s1", "p1", t1, t3),
        ])
        r = kgbc.scan(str(db))
        assert r["ok"] is False
        assert r["alert"] is True
        assert len(r["overlapping_intervals"]) == 1
        ov = r["overlapping_intervals"][0]
        assert (ov["object_a"], ov["object_b"]) in (("v1", "v2"), ("v2", "v1"))

    def test_dangling_expired_without_successor(self, tmp_path):
        t0, t1 = "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"
        db = _db(tmp_path, [
            ("v1", "s1", "p1", t0, t1),
        ])
        r = kgbc.scan(str(db))
        assert r["ok"] is False
        assert r["alert"] is True
        assert r["expired_without_successor"] == [
            {"subject": "s1", "predicate": "p1", "valid_to": t1}
        ]

    def test_string_equal_successor_not_dangling_but_instant_mismatch_is(self,
                                                                     tmp_path):
        # quirk/gap: dangling uses string equality, so an equivalent instant
        # in a different format is reported as dangling
        db = _db(tmp_path, [
            ("v1", "s1", "p1", "2026-01-01T00:00:00Z",
             "2026-01-01T01:00:00Z"),
            ("v2", "s1", "p1", "2026-01-01T01:00:00.000Z", None),
        ])
        r = kgbc.scan(str(db))
        assert len(r["expired_without_successor"]) == 1
        assert r["ok"] is False

    def test_missing_db_raises(self, tmp_path):
        # gap pinned: a nonexistent DB raises OperationalError instead of an
        # empty/ok result (main would propagate it)
        with pytest.raises(sqlite3.OperationalError):
            kgbc.scan(str(tmp_path / "nope.sqlite3"))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

class TestMain:
    def _clean_db(self, tmp_path):
        now = _now()
        return _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=30))),
            ("v2", SUBJECT, PREDICATE, _iso(now - timedelta(minutes=30)),
             None),
        ])

    def test_single_fact_exit_0_json(self, tmp_path, capsys):
        db = self._clean_db(tmp_path)
        rc = kgbc.main(["--db", str(db), "--subject", SUBJECT,
                        "--predicate", PREDICATE])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True
        assert data["live_current"] == 1
        assert data["transitions"] == 1

    def test_single_fact_exit_1_on_problem(self, tmp_path, capsys):
        now = _now()
        db = _db(tmp_path, [
            ("v1", SUBJECT, PREDICATE, _iso(now - timedelta(hours=2)),
             _iso(now - timedelta(minutes=30))),
            ("v2", SUBJECT, PREDICATE, _iso(now - timedelta(minutes=29)),
             None),
        ])
        rc = kgbc.main(["--db", str(db), "--subject", SUBJECT,
                        "--predicate", PREDICATE])
        assert rc == 1
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False
        assert len(data["problems"]) == 1

    def test_scan_clean_exit_0(self, tmp_path, capsys):
        t0, t1, t2 = ("2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z",
                      "2026-01-01T02:00:00Z")
        db = _db(tmp_path, [
            ("v1", "s1", "p1", t0, t1),
            ("v2", "s1", "p1", t1, None),
        ])
        rc = kgbc.main(["--db", str(db), "--scan"])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True
        assert data["alert"] is False

    def test_scan_broken_exit_1(self, tmp_path, capsys):
        t0, t1, t2, t3 = ("2026-01-01T00:00:00Z", "2026-01-01T00:30:00Z",
                          "2026-01-01T01:00:00Z", "2026-01-01T02:00:00Z")
        db = _db(tmp_path, [
            ("v1", "s1", "p1", t0, t2),
            ("v2", "s1", "p1", t1, t3),
        ])
        rc = kgbc.main(["--db", str(db), "--scan"])
        assert rc == 1
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False
        assert data["alert"] is True

    def test_missing_subject_and_predicate_exits_2(self, tmp_path, capsys):
        db = self._clean_db(tmp_path)
        with pytest.raises(SystemExit) as exc:
            kgbc.main(["--db", str(db)])
        assert exc.value.code == 2
        assert "subject" in capsys.readouterr().err

    def test_only_subject_exits_2(self, tmp_path, capsys):
        db = self._clean_db(tmp_path)
        with pytest.raises(SystemExit) as exc:
            kgbc.main(["--db", str(db), "--subject", SUBJECT])
        assert exc.value.code == 2