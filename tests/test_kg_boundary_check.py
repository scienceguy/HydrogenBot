"""Tests for scripts/kg_boundary_check.py: after a supersede there is exactly
one current value at t-1ms and t+1ms, and a hole is a failure."""
import importlib.util
import sqlite3
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "kg_boundary_check.py"
_spec = importlib.util.spec_from_file_location("kg_boundary_check", SCRIPT)
kb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kb)

T_OLD = "2026-12-01T00:00:00Z"
T_NEW = "2026-12-04T00:00:00Z"
T_GAP = "2026-12-02T00:00:00Z"
T_LATER = "2026-12-05T00:00:00Z"


def make_db(path, gap=False, two_current=False, subject="s"):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE triples (id TEXT PRIMARY KEY, subject TEXT, predicate TEXT,"
        " object TEXT, valid_from TEXT, valid_to TEXT)")
    conn.execute("INSERT INTO triples VALUES ('a',?,'p','old',?,?)",
                 (subject, T_OLD, T_GAP if gap else T_NEW))
    conn.execute("INSERT INTO triples VALUES ('b',?,'p','new',?,NULL)",
                 (subject, T_LATER if gap else T_NEW))
    if two_current:
        conn.execute("INSERT INTO triples VALUES ('c',?,'p','dupe',?,NULL)",
                     (subject, T_OLD))
    conn.commit()
    conn.close()
    return str(path)


def test_supersede_has_exactly_one_value_each_side(tmp_path):
    conn = sqlite3.connect(make_db(tmp_path / "kg.sqlite3"))
    result = kb.check_fact(conn, "s", "p")
    conn.close()
    assert result["ok"], result
    assert result["transitions"] == 1 and result["live_current"] == 1


def test_gap_after_supersede_is_reported(tmp_path):
    conn = sqlite3.connect(make_db(tmp_path / "kg.sqlite3", gap=True))
    result = kb.check_fact(conn, "s", "p")
    conn.close()
    assert not result["ok"]
    assert any(pr["at_minus_1ms"] == 1 and pr["at_plus_1ms"] == 0
               for pr in result["problems"])


def test_two_current_values_are_not_single_valued(tmp_path):
    conn = sqlite3.connect(make_db(tmp_path / "kg.sqlite3", two_current=True))
    result = kb.check_fact(conn, "s", "p")
    conn.close()
    assert not result["ok"] and result["live_current"] == 2


def test_scan_flags_the_bad_pair_only(tmp_path):
    good = make_db(tmp_path / "good.sqlite3", subject="ok_subject")
    bad = make_db(tmp_path / "bad.sqlite3", two_current=True, subject="d")
    db = tmp_path / "mixed.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE triples (id TEXT PRIMARY KEY, subject TEXT, predicate TEXT,"
        " object TEXT, valid_from TEXT, valid_to TEXT)")
    for src, tag in ((good, "s"), (bad, "d")):
        for row in sqlite3.connect(src).execute(
                "SELECT id, subject, predicate, object, valid_from, valid_to FROM triples"):
            conn.execute("INSERT INTO triples VALUES (?,?,?,?,?,?)", (row[0] + tag,) + row[1:])
    conn.commit()
    conn.close()
    result = kb.scan(str(db))
    assert not result["ok"]
    subjects = {o["subject"] for o in result["overlapping_intervals"]}
    assert subjects == {"d"}