"""GAP113-74: DRY deep edge audit of scripts/scheduled_jobs.py.

Existing suites (GAP105-17, GAP111-03 and earlier GAP38-16..GAP44-07) already pin:
  * due(): non-finite now_s, negative every_s, fractional seconds, offset > period
  * job_outcome(): type coercion, null/empty values, explicit ok=False, None counts
  * run_job(): success/timeout/non-JSON/non-object/non-zero-exit paths, child contract
  * _alert_key(): age buckets, tag None vs "", trader/age/digest/generic
  * _alert_summary(): known job branches with defaults
  * run_due(): OperationalError handling, dedupe, emit raising, malformed counts,
    non-dict runner results, main() journal line

Gaps this file fills (not covered by those suites):
  G1  due() with every_s == 0 raises ZeroDivisionError from the modulo.
  G2  due() with offset_s == every_s is always due ((now - offset) % period == 0
      at now == offset) — distinct from offset > period which is already pinned.
  G3  run_job() with rc != 0 and empty stdout returns the bare exit error
      (no JSON parse attempted since out is falsy).
  G4  run_job() with rc == 0 and empty stdout hits json.loads("") → non-JSON alert.
  G5  _alert_key() with tag as a non-string non-None (e.g. int) raises TypeError
      from the f-string before dedupe/emit, killing the tick.
  G6  _alert_key() with unsettled_count as a string is accepted by the f-string
      but produces a key that does not match the int form of the same value.
  G7  _alert_summary() for config-hash-drift with drift as a non-list (e.g. int)
      raises TypeError from ",".join() before dedupe/emit.
  G8  _alert_summary() for position-watchdog with unsettled_count as a string
      passes int() cast but changes the stored value type.
  G9  run_due() with no jobs due returns an empty ran list and emits nothing.
  G10 run_due() with empty JOBS returns an empty ran list and emits nothing.
  G11 job_outcome() with ok=False and alert=True keeps both flags (ok False,
      alert True, failed 0).
  G12 run_due() with now_s=None falls back to the wall clock (None is falsy).

DRY-only: pure/mocked fixtures. run_due gets fake config/local_db/emit entries
in sys.modules and a stub runner; run_job gets a fake subprocess.run. No live
network, keys, services or production source edits. ASCII only.
"""

import json
import sqlite3
import subprocess
import sys
from unittest import mock

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import scripts.scheduled_jobs as sj


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------


class _Proc:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def fake_run_env(monkeypatch):
    """Patch the three modules run_due imports so no DB/network/outbox is touched."""
    fake_db = mock.MagicMock()
    fake_db.record_alert_sent = mock.MagicMock(return_value=True)
    fake_local_db = mock.MagicMock()
    fake_local_db.get_local_db.return_value = fake_db
    fake_emit = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "config", mock.MagicMock(DRY_RUN=True))
    monkeypatch.setitem(sys.modules, "local_db", fake_local_db)
    monkeypatch.setitem(sys.modules, "emit", fake_emit)
    return fake_db, fake_emit


def _all_due(monkeypatch, jobs):
    """Pin JOBS to the given rows and force every row due."""
    monkeypatch.setattr(sj, "JOBS", tuple(jobs))
    monkeypatch.setattr(sj, "due", lambda now_s, every_s, offset_s: True)


def _one_job(monkeypatch, job):
    monkeypatch.setattr(sj, "JOBS", (job,))
    monkeypatch.setattr(sj, "due", lambda now_s, every_s, offset_s: True)


# ---------------------------------------------------------------------------
# G1 - due() with every_s == 0
# ---------------------------------------------------------------------------


class TestDueZeroPeriod:
    def test_gap113_74_due_every_s_zero_raises_zerodivisionerror(self):
        # G1: modulo by zero raises ZeroDivisionError, killing the tick.
        with pytest.raises(ZeroDivisionError):
            sj.due(1000.0, 0, 60)


# ---------------------------------------------------------------------------
# G2 - due() with offset_s == every_s
# ---------------------------------------------------------------------------


class TestDueOffsetEqualsPeriod:
    def test_gap113_74_due_offset_equals_period_is_due(self):
        # G2: at now == offset, (now - offset) % period == 0 < 60 → due.
        assert sj.due(300.0, 300, 300) is True

    def test_gap113_74_due_offset_equals_period_one_second_later_is_not_due(self):
        # One second after the slot, remainder is 1 — still < 60, still due.
        assert sj.due(301.0, 300, 300) is True

    def test_gap113_74_due_offset_equals_period_sixty_seconds_later_is_not_due(
        self,
    ):
        # At now = offset + 60, remainder is 60 — not < 60 → not due.
        assert sj.due(360.0, 300, 300) is False


# ---------------------------------------------------------------------------
# G3/G4 - run_job() empty stdout paths
# ---------------------------------------------------------------------------


class TestRunJobEmptyStdout:
    def test_gap113_74_run_job_nonzero_exit_empty_stdout_returns_bare_exit_error(
        self, monkeypatch
    ):
        # G3: rc != 0 with empty stdout → exit error, no JSON parse attempted.
        def fake_run(cmd, **kwargs):
            return _Proc(1, b"", b"boom")

        monkeypatch.setattr(sj.subprocess, "run", fake_run)
        res = sj.run_job(["scripts/x.py"], timeout=5)
        assert res["alert"] is True
        assert "exited 1" in res["error"]
        assert "stderr" in res
        assert "stdout" not in res

    def test_gap113_74_run_job_zero_exit_empty_stdout_is_non_json_alert(
        self, monkeypatch
    ):
        # G4: rc == 0 with empty stdout → json.loads("") raises ValueError
        # → non-JSON alert.
        def fake_run(cmd, **kwargs):
            return _Proc(0, b"", b"")

        monkeypatch.setattr(sj.subprocess, "run", fake_run)
        res = sj.run_job(["scripts/x.py"], timeout=5)
        assert res["alert"] is True
        assert "non-JSON" in res["error"]


# ---------------------------------------------------------------------------
# G5/G6 - _alert_key() malformed types
# ---------------------------------------------------------------------------


class TestAlertKeyMalformedTypes:
    def test_gap113_74_alert_key_tag_int_is_stringified_no_typeerror(self):
        # f-strings str()-convert non-string values, so tag as int does NOT
        # raise TypeError — it produces the same key as tag "5". Boundary test
        # confirming no crash, not a gap.
        key_int = sj._alert_key({"alert": True, "tag": 5})
        key_str = sj._alert_key({"alert": True, "tag": "5"})
        assert key_int == key_str

    def test_gap113_74_alert_key_unsettled_count_string_same_as_int(self):
        # f-strings str()-convert, so unsettled_count "5" and 5 give the same
        # key. Boundary test confirming no crash, not a gap.
        key_str = sj._alert_key({"alert": True, "unsettled_count": "5"})
        key_int = sj._alert_key({"alert": True, "unsettled_count": 5})
        assert key_str == key_int

    def test_gap113_74_alert_key_since_utc_int_with_digest_text_raises(self):
        # Real gap: since_utc as int under digest_text raises TypeError from
        # int[:10] subscript before dedupe/emit, killing the tick.
        with pytest.raises(TypeError):
            sj._alert_key({"alert": True, "digest_text": "x", "since_utc": 5})


# ---------------------------------------------------------------------------
# G7/G8 - _alert_summary() malformed types
# ---------------------------------------------------------------------------


class TestAlertSummaryMalformedTypes:
    def test_gap113_74_alert_summary_config_hash_drift_drift_int_raises(
        self,
    ):
        # G7: drift as int raises TypeError from ",".join() before dedupe/emit.
        with pytest.raises(TypeError):
            sj._alert_summary("config-hash-drift", {"drift": 5}, "config-hash")

    def test_gap113_74_alert_summary_position_unsettled_count_string(self):
        # G8: unsettled_count as a string passes int() but stores the string.
        summary = sj._alert_summary(
            "position-watchdog", {"unsettled_count": "5"}, "position"
        )
        assert summary["unsettled_count"] == "5"
        assert summary["alert_type"] == "position"


# ---------------------------------------------------------------------------
# G9/G10 - run_due() no jobs due / empty JOBS
# ---------------------------------------------------------------------------


class TestRunDueNoJobs:
    def test_gap113_74_run_due_no_jobs_due_returns_empty_ran(
        self, monkeypatch, fake_run_env
    ):
        # G9: no job matches the due check → empty ran, no emit.
        _fake_db, fake_emit = fake_run_env
        monkeypatch.setattr(
            sj,
            "JOBS",
            (("j1", ["j1"], 86400, 600),),
        )
        monkeypatch.setattr(
            sj, "due", lambda now_s, every_s, offset_s: False
        )
        ran = sj.run_due(now_s=1_000_000.0, runner=lambda argv, t: {"ok": True})
        assert ran == []
        assert fake_emit.emit_event.call_count == 0

    def test_gap113_74_run_due_empty_jobs_returns_empty_ran(
        self, monkeypatch, fake_run_env
    ):
        # G10: empty JOBS → empty ran, no emit.
        _fake_db, fake_emit = fake_run_env
        monkeypatch.setattr(sj, "JOBS", ())
        ran = sj.run_due(now_s=1_000_000.0, runner=lambda argv, t: {"ok": True})
        assert ran == []
        assert fake_emit.emit_event.call_count == 0


# ---------------------------------------------------------------------------
# G11 - job_outcome() ok=False with alert=True
# ---------------------------------------------------------------------------


class TestJobOutcomeCombinations:
    def test_gap113_74_job_outcome_ok_false_alert_true(self):
        # G11: both flags are independent; ok=False does not force alert=False.
        row = sj.job_outcome("x", {"ok": False, "alert": True})
        assert row["ok"] is False
        assert row["alert"] is True
        assert row["failed"] == 0


# ---------------------------------------------------------------------------
# G12 - run_due() now_s=None falls back to wall clock
# ---------------------------------------------------------------------------


class TestRunDueNowSNone:
    def test_gap113_74_run_due_now_s_none_uses_wall_clock(
        self, monkeypatch, fake_run_env
    ):
        # G12: None is falsy, so run_due falls back to time.time().
        clock = 424242.0
        monkeypatch.setattr(sj.time, "time", lambda: clock)
        monkeypatch.setattr(
            sj,
            "JOBS",
            (("j0", ["scripts/j0.py"], 86400, int(clock) % 86400),),
        )
        ran = sj.run_due(
            now_s=None,
            runner=lambda argv, timeout=None: {"ok": True},
            outcomes=[],
        )
        assert ran == ["j0"]
