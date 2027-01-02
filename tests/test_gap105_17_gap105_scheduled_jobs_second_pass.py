"""GAP105-17: scheduled_jobs.py second-pass edge audit.

DRY-only: pure/mocked fixtures. run_due gets fake config/local_db/emit modules
in sys.modules and a stub runner; run_job gets a fake subprocess.run. No live
network, keys, services or production source edits.

Existing suites (GAP38-16, GAP39-13, GAP40-12, GAP41-10, GAP42-10,
GAP43-10, GAP44-07) already pin: the JOBS registry/cadences/argv, due()
boundaries including fractional seconds and offset > period, job_outcome basic
rows and 200-char truncation, run_job success/timeout/non-JSON/non-object/
non-zero-exit-no-stdout, _alert_key trader/age/digest/generic,
_alert_type_from_job mappings, _alert_summary for the known jobs with values,
run_due mode/outcomes/dedupe(runner=False)/runner exceptions, and main()'s
journal line.

Gaps this file fills (not covered by those suites):
1. job_outcome: explicit ok=False with no alert; None counts; numeric-string
   and bool counts; failed=None with an error falls back to 1.
2. run_job: rc!=0 with valid JSON alert True is returned untouched; rc!=0 with
   JSON alert False preserves parsed fields and adds alert/error but not
   stderr; rc==0 ignores invalid-UTF8 stderr; non-UTF8 stdout is reported as
   non-JSON; a timeout discards partial output; the child contract
   (sys.executable, cwd=BASE_DIR, PYTHONPATH=BASE_DIR, capture_output, timeout).
3. _alert_key: age floors into 60s buckets (59.9 == 0, 60.0 == 60); tag None
   is excluded from the key while "" is included.
4. _alert_summary: missing optional keys default for daily-digest/heartbeat/
   position; l2-archive-bitrot without an error; research-round with None
   lists; config-fingerprint with moved None.
5. run_due: sqlite3.OperationalError from record_alert_sent emits nothing and
   keeps the tick going (diagnostic rows, 0 emits); daily-digest empty
   digest_text falls back to the full JSON and long digest text is not
   truncated; a heartbeat alert's text is the bounded summary, not the raw
   result (stderr/noise dropped); the 4-tuple and the 5-tuple-with-None timeout
   both use GLOBAL_TIMEOUT_SECONDS; the outcomes row is exactly
   job_outcome(name, result).
"""

from __future__ import annotations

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


@pytest.fixture
def fake_run_env(monkeypatch):
    """Patch the three modules run_due imports so no DB/network is touched."""
    fake_db = mock.MagicMock()
    fake_db.record_alert_sent = mock.MagicMock(return_value=True)
    fake_local_db = mock.MagicMock()
    fake_local_db.get_local_db.return_value = fake_db
    fake_emit = mock.MagicMock()
    monkeypatch.setitem(sys.modules, "config", mock.MagicMock(DRY_RUN=True))
    monkeypatch.setitem(sys.modules, "local_db", fake_local_db)
    monkeypatch.setitem(sys.modules, "emit", fake_emit)
    return fake_db, fake_emit


def _one_job(monkeypatch, job):
    monkeypatch.setattr(sj, "JOBS", (job,))
    monkeypatch.setattr(sj, "due", lambda now_s, every_s, offset_s: True)


# ---------------------------------------------------------------------------
# job_outcome: falsy/None counts and explicit ok
# ---------------------------------------------------------------------------

def test_job_outcome_explicit_ok_false_without_alert():
    row = sj.job_outcome("x", {"ok": False})
    assert row["ok"] is False
    assert row["alert"] is False
    assert row["failed"] == 0


def test_job_outcome_none_counts_are_zero():
    row = sj.job_outcome(
        "x", {"shipped": None, "pending": None, "failed": None})
    assert row["shipped"] == 0
    assert row["pending"] == 0
    assert row["failed"] == 0


def test_job_outcome_numeric_string_and_bool_counts():
    row = sj.job_outcome(
        "x", {"shipped": "4", "pending": True, "failed": "2"})
    assert row["shipped"] == 4
    assert row["pending"] == 1
    assert row["failed"] == 2


def test_job_outcome_failed_none_with_error_falls_back_to_one():
    row = sj.job_outcome("x", {"error": "boom", "failed": None})
    assert row["failed"] == 1
    assert row["error"] == "boom"


# ---------------------------------------------------------------------------
# run_job: exit codes with JSON, encoding, timeout partial output, child env
# ---------------------------------------------------------------------------

def test_run_job_nonzero_exit_with_json_alert_true_returns_parsed_untouched(
        monkeypatch):
    parsed = {"ok": False, "alert": True, "reason": "x"}

    def fake_run(cmd, **kwargs):
        return _Proc(1, json.dumps(parsed).encode(), b"boom")

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    # alert True wins over the nonzero exit: no error/exit_code/stderr added.
    assert sj.run_job(["scripts/x.py"], timeout=5) == parsed


def test_run_job_nonzero_exit_json_alert_false_preserves_fields(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _Proc(2, b'{"ok": false, "reason": "x"}', b"detail")

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    res = sj.run_job(["scripts/x.py"], timeout=5)
    assert res["alert"] is True
    assert res["error"] == "scripts/x.py exited 2"
    assert res["ok"] is False
    assert res["reason"] == "x"


def test_run_job_zero_exit_invalid_utf8_stderr_still_parses_stdout(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _Proc(0, b'{"ok": true}', b"\xff\xfe not utf8")

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    # stderr is only decoded on the empty-stdout/non-JSON paths.
    assert sj.run_job(["scripts/x.py"], timeout=5) == {"ok": True}


def test_run_job_non_utf8_stdout_reported_as_non_json(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _Proc(0, b"\xffnot json", b"")

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    res = sj.run_job(["scripts/x.py"], timeout=5)
    assert res["alert"] is True
    assert "non-JSON" in res["error"]
    assert res["stdout"].endswith("not json")


def test_run_job_timeout_discards_partial_output(monkeypatch):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd=cmd, timeout=0.5, output=b"partial", stderr=b"err")

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    res = sj.run_job(["scripts/x.py"], timeout=0.5)
    assert res["alert"] is True
    assert "timed out after 0.5s" in res["error"]
    assert "stdout" not in res and "stderr" not in res


def test_run_job_child_env_cwd_and_timeout_contract(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured.update(cmd=cmd, **kwargs)
        return _Proc(0, b'{"ok": true}')

    monkeypatch.setattr(sj.subprocess, "run", fake_run)
    res = sj.run_job(["scripts/x.py"], timeout=17)
    assert captured["cmd"][0] == sys.executable
    assert captured["cmd"][1:] == ["scripts/x.py"]
    assert captured["cwd"] == str(sj.BASE_DIR)
    assert captured["env"]["PYTHONPATH"] == str(sj.BASE_DIR)
    assert captured["timeout"] == 17
    assert captured["capture_output"] is True
    assert res == {"ok": True}


# ---------------------------------------------------------------------------
# _alert_key: age floor buckets and tag None vs ""
# ---------------------------------------------------------------------------

def test_alert_key_age_floor_buckets_60s():
    assert sj._alert_key({"alert": True, "age_s": 59.9}) == \
        sj._alert_key({"alert": True, "age_s": 0})
    assert sj._alert_key({"alert": True, "age_s": 60.0}) != \
        sj._alert_key({"alert": True, "age_s": 0})


def test_alert_key_tag_none_excluded_empty_included():
    assert sj._alert_key({"alert": True, "tag": None}) == \
        sj._alert_key({"alert": True})
    assert sj._alert_key({"alert": True, "tag": ""}) != \
        sj._alert_key({"alert": True})


# ---------------------------------------------------------------------------
# _alert_summary: missing-key defaults and None lists
# ---------------------------------------------------------------------------

def test_alert_summary_digest_defaults_missing_keys():
    summary = sj._alert_summary("daily-digest", {}, "digest")
    assert summary == {
        "alert_type": "digest",
        "since_utc": "",
        "markets": 0,
        "fills": 0,
        "pnl": 0.0,
    }


def test_alert_summary_heartbeat_defaults_missing_keys():
    summary = sj._alert_summary("heartbeat-kalshi", {}, "heartbeat")
    assert summary == {
        "alert_type": "heartbeat",
        "trader": "",
        "reason": "",
        "age_s": 0.0,
    }


def test_alert_summary_position_defaults_missing_keys():
    summary = sj._alert_summary("position-watchdog", {}, "position")
    assert summary == {
        "alert_type": "position",
        "trader": "",
        "reason": "",
        "unsettled_count": 0,
        "age_s": 0.0,
    }


def test_alert_summary_l2_archive_bitrot_without_error():
    summary = sj._alert_summary(
        "l2-archive-bitrot", {"checked": 7, "mismatch": 2}, "archive-bitrot")
    assert summary == {
        "alert_type": "archive-bitrot",
        "reason": "archive bitrot",
        "checked": 7,
        "mismatch": 2,
    }


def test_alert_summary_research_round_none_lists():
    summary = sj._alert_summary(
        "research-round", {"served": None, "queries": None}, "research")
    assert summary == {
        "alert_type": "research",
        "reason": "no research tool served this round",
        "served": 0,
        "queries": 0,
        "tag": "",
    }


def test_alert_summary_config_fingerprint_moved_none():
    summary = sj._alert_summary(
        "config-fingerprint", {"moved": None}, "config-hash")
    assert summary["reason"] == "config fingerprint"
    assert summary["alert_type"] == "config-hash"


# ---------------------------------------------------------------------------
# run_due: DB failure must not emit and must not stop the tick
# ---------------------------------------------------------------------------

def test_run_due_operational_error_does_not_emit_and_continues(
        fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    fake_db.record_alert_sent.side_effect = boom
    monkeypatch.setattr(sj, "JOBS", sj.JOBS[:2])

    def due_now(now_s, every_s, offset_s):
        return True

    monkeypatch.setattr(sj, "due", due_now)
    outcomes = []
    ran = sj.run_due(
        now_s=1_000_000.0,
        runner=lambda argv, timeout=None: {"alert": True, "reason": "boom"},
        outcomes=outcomes,
    )
    # The tick ran every due job, emitted nothing (alert not durably recorded)
    # and appended one diagnostic row per failed record attempt.
    assert ran == [job[0] for job in sj.JOBS]
    assert fake_emit.emit_event.call_count == 0
    assert len(outcomes) == 4  # 2 job_outcome rows + 2 diagnostic rows
    diags = [r for r in outcomes
             if "alert_not_durably_recorded" in str(r.get("error", ""))]
    assert len(diags) == 2
    for diag in diags:
        assert diag["alert"] is True
        assert diag["failed"] == 1


# ---------------------------------------------------------------------------
# run_due: digest text fallback / no truncation
# ---------------------------------------------------------------------------

def test_run_due_daily_digest_empty_digest_text_falls_back_to_full_json(
        fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    result = {
        "alert": True,
        "digest_text": "",
        "since_utc": "2026-12-05T00:00:00Z",
        "markets": 3,
        "fills": 1,
        "pnl": 12.5,
    }
    _one_job(
        monkeypatch,
        ("daily-digest", ["scripts/daily_digest.py"], 86400, 600, 600),
    )
    sj.run_due(
        now_s=1_000_000.0,
        runner=lambda argv, timeout=None: result,
        outcomes=[],
    )
    emit_kwargs = fake_emit.emit_event.call_args.kwargs
    payload = emit_kwargs["payload"]
    assert payload["subject"] == "[SuperBot] daily digest"
    # event_type/severity/mode are emit_event kwargs, not payload keys.
    assert emit_kwargs["event_type"] == "daily.summary"
    assert emit_kwargs["severity"] == "info"
    # Empty digest_text is falsy: the full result JSON is the fallback text.
    assert json.loads(payload["text"]) == result
    assert payload["since_utc"] == "2026-12-05T00:00:00Z"
    assert payload["markets"] == 3
    assert emit_kwargs["mode"] == "dry"


def test_run_due_long_digest_text_not_truncated(fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    body = "x" * 5000
    result = {
        "alert": True,
        "digest_text": body,
        "since_utc": "2026-12-05T00:00:00Z",
    }
    _one_job(
        monkeypatch,
        ("daily-digest", ["scripts/daily_digest.py"], 86400, 600, 600),
    )
    sj.run_due(
        now_s=1_000_000.0,
        runner=lambda argv, timeout=None: result,
        outcomes=[],
    )
    # The digest path is not sliced to 800 chars (only the generic alert path is).
    assert fake_emit.emit_event.call_args.kwargs["payload"]["text"] == body
    assert len(fake_emit.emit_event.call_args.kwargs["payload"]["text"]) == 5000


# ---------------------------------------------------------------------------
# run_due: emitted text is the bounded summary, not the raw result
# ---------------------------------------------------------------------------

def test_run_due_heartbeat_alert_emits_bounded_summary_not_raw_result(
        fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    result = {
        "alert": True,
        "trader": "mu",
        "reason": "stale",
        "age_s": 1234,
        "stderr": "E" * 5000,
        "noise": "ignored",
    }
    _one_job(
        monkeypatch,
        ("heartbeat-kalshi", ["scripts/heartbeat_watchdog.py"], 300, 60, 120),
    )
    sj.run_due(
        now_s=1_000_000.0,
        runner=lambda argv, timeout=None: result,
        outcomes=[],
    )
    payload = fake_emit.emit_event.call_args.kwargs["payload"]
    summary = {
        "alert_type": "heartbeat",
        "trader": "mu",
        "reason": "stale",
        "age_s": 1234,
    }
    assert payload["text"] == json.dumps(summary)
    assert "stderr" not in payload["text"]
    assert "E" * 100 not in payload["text"]
    assert payload["subject"] == "[SuperBot] ALERT: mu"
    assert payload["alert_type"] == "heartbeat"
    assert payload["job_name"] == "heartbeat-kalshi"


# ---------------------------------------------------------------------------
# run_due: timeout resolution and the outcomes row shape
# ---------------------------------------------------------------------------

def test_run_due_4_tuple_uses_global_timeout(fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    seen = {}

    def runner(argv, timeout=None):
        seen["timeout"] = timeout
        return {"ok": True}

    _one_job(
        monkeypatch,
        ("heartbeat-kalshi", ["scripts/x.py"], 300, 60),
    )
    sj.run_due(
        now_s=1_000_000.0, runner=runner, outcomes=[])
    assert seen["timeout"] == sj.GLOBAL_TIMEOUT_SECONDS


def test_run_due_5_tuple_none_timeout_uses_global_timeout(
        fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    seen = {}

    def runner(argv, timeout=None):
        seen["timeout"] = timeout
        return {"ok": True}

    _one_job(
        monkeypatch,
        ("heartbeat-kalshi", ["scripts/x.py"], 300, 60, None),
    )
    sj.run_due(
        now_s=1_000_000.0, runner=runner, outcomes=[])
    assert seen["timeout"] == sj.GLOBAL_TIMEOUT_SECONDS


def test_run_due_outcomes_row_is_job_outcome_shape(fake_run_env, monkeypatch):
    fake_db, fake_emit = fake_run_env
    result = {"ok": True, "shipped": 2, "pending": 1, "dry": True}
    _one_job(
        monkeypatch,
        ("heartbeat-kalshi", ["scripts/x.py"], 300, 60, 120),
    )
    outcomes = []
    sj.run_due(
        now_s=1_000_000.0,
        runner=lambda argv, timeout=None: result,
        outcomes=outcomes,
    )
    assert outcomes == [sj.job_outcome("heartbeat-kalshi", result)]
    assert set(outcomes[0]) == {
        "name", "ok", "alert", "shipped", "pending", "failed", "dry",
    }