"""Tests for tools/silent_job_check.py.

The detector exists for the failure that produces NO failed run and NO alert -
the CRSI loop's own state before this session's fix (green journal entries, zero
patches, zero rounds, indistinguishable from healthy). These tests pin the
published rule (2 x interval + 5 min) and, more importantly, that an UNREADABLE
journal is UNKNOWN rather than a silent pass.
"""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from silent_job_check import GRACE_MINUTES, check  # noqa: E402


def _write(path: Path, entries: list) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def test_a_fresh_journal_is_ok(tmp_path):
    jp = tmp_path / "j.jsonl"
    _write(jp, [{"ts": time.time(), "verdict": "green_baseline"}])
    r = check(jp, 900.0, "test")
    assert r["verdict"] == "OK", r
    assert r["entries"] == 1
    assert r["silence_threshold_s"] == 2.0 * 900.0 + GRACE_MINUTES * 60.0


def test_a_stale_journal_is_silent_past_the_rule(tmp_path):
    """2 x interval + 5 min is the published threshold; past it is SILENT."""
    jp = tmp_path / "j.jsonl"
    # 900s interval -> threshold 2100s. Age 2500s is past it; 2000s is not.
    _write(jp, [{"ts": time.time() - 2500.0}])
    r = check(jp, 900.0, "test")
    assert r["verdict"] == "SILENT", r
    assert "no failed run and no alert" in r["why"]


def test_inside_the_rule_is_not_silent(tmp_path):
    jp = tmp_path / "j.jsonl"
    _write(jp, [{"ts": time.time() - 2000.0}])
    assert check(jp, 900.0, "test")["verdict"] == "OK"


def test_the_boundary_is_the_rule_not_an_approximation(tmp_path):
    """Exactly at 2x interval + grace: the rule's own edge, both sides."""
    jp = tmp_path / "j.jsonl"
    thr = 2.0 * 900.0 + GRACE_MINUTES * 60.0
    _write(jp, [{"ts": time.time() - (thr - 2.0)}])
    assert check(jp, 900.0, "test")["verdict"] == "OK"
    _write(jp, [{"ts": time.time() - (thr + 2.0)}])
    assert check(jp, 900.0, "test")["verdict"] == "SILENT"


def test_a_missing_journal_is_unknown_not_a_pass(tmp_path):
    """The failure this tool exists for produces no entry at all, so an absent
    journal must be UNKNOWN - never the OK that a rubber stamp would give."""
    r = check(tmp_path / "nope.jsonl", 900.0, "test")
    assert r["verdict"] == "UNKNOWN", r
    assert "MISSING heartbeat" in r["why"]


def test_an_empty_journal_is_unknown(tmp_path):
    jp = tmp_path / "empty.jsonl"
    jp.write_text("")
    assert check(jp, 900.0, "test")["verdict"] == "UNKNOWN"


def test_unparseable_lines_are_counted_not_swallowed(tmp_path):
    jp = tmp_path / "j.jsonl"
    jp.write_text("not json at all\n")
    r = check(jp, 900.0, "test")
    assert r["verdict"] == "UNKNOWN"
    assert "unparseable" in r["note"], r


def test_liveness_is_carried_when_the_journal_has_it(tmp_path):
    """The CRSI journal now writes liveness; the check must surface it, because
    'fired recently' and 'state moving' are different questions."""
    jp = tmp_path / "j.jsonl"
    _write(jp, [{"ts": time.time(), "liveness": "SPINNING"}])
    r = check(jp, 900.0, "test")
    assert r["verdict"] == "OK"
    assert r["last_liveness"] == "SPINNING"


def test_a_future_timestamp_warns_about_the_clock(tmp_path):
    jp = tmp_path / "j.jsonl"
    _write(jp, [{"ts": time.time() + 600.0}])
    r = check(jp, 900.0, "test")
    assert r["verdict"] == "OK"
    assert "FUTURE" in r.get("warning", ""), r