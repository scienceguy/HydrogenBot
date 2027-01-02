"""GAP111-03: scheduled_jobs.py third-pass edge audit.

DRY-only: pure/mocked fixtures. run_due gets fake config/local_db/emit entries
in sys.modules and a stub runner; nothing touches the real DB, outbox, network
or production source. No live orders, keys or services.

Existing suites (GAP38-16, GAP39-13, GAP40-12, GAP41-10, GAP42-10, GAP43-10,
GAP44-07, GAP105-17 and the test_scheduled_jobs_* files) already pin: the JOBS
registry/cadences/argv/timeouts, due() positive boundaries and offset > period,
job_outcome basic rows/200-char truncation/numeric-string counts, run_job's
success/timeout/non-JSON/non-object/non-zero-exit paths, _alert_key for the
known fields and generic fallback, _alert_summary for the branched jobs,
dedupe(record_alert_sent False)/runner exceptions/OperationalError-continues,
and main()'s journal line.

Gaps this file fills (not covered by those suites):
G1  due() with a non-finite now_s (NaN/inf/-inf) raises ValueError/OverflowError
    from int(now_s) instead of being rejected with a clear message, so a bad
    clock value kills the tick rather than reporting it.
G2  due() with a negative every_s silently returns True: Python's modulo with a
    negative divisor yields a negative remainder, always < 60, so a negative
    period makes the job due on every evaluation instead of never/erroring.
G3  job_outcome() casts shipped/pending/failed with int(...) outside any guard,
    so a non-numeric or non-finite count (string, NaN, inf) raises ValueError/
    OverflowError. run_due() calls job_outcome OUTSIDE its per-job try, and
    main() passes outcomes=[], so one malformed job count kills the whole tick:
    later jobs never run, the journal JSON line is never printed, and the unit
    exits nonzero.
G4  job_outcome() truthiness is blind to type: ok/dry "false"/"no" are truthy
    strings and become True, while ok:null present-but-null becomes False with
    alert False and failed 0 (an inconsistent row: not ok, not alerting, not
    failed), and an empty-string error is dropped as if absent.
G5  _alert_summary() has branches only for 6 job names; the other 9 JOBS rows
    (l2-terabox-export, incentive-monitor, kg-boundary-scan,
    universe-discovery, bench-region-latency, logstream-retention-plan,
    n8n-workflow-parity, orch-rm-weights, lip-surface) fall through to
    {"alert_type": ...} only, so the job's error/reason/counts are dropped from
    the durable event text (the subject keeps the name but not the reason).
G6  _alert_key() assumes drift/moved are iterables and since_utc/age_s are
    numeric/str: an int drift or moved, an int since_utc or a string age_s raise
    TypeError from join/subscript/floor-divide, and that happens before the
    dedupe/emit path, killing the tick on a malformed alert payload.
G7  run_due() only catches sqlite3.OperationalError from record_alert_sent; any
    other DB failure (sqlite3.DatabaseError such as "disk image malformed", or a
    non-sqlite RuntimeError) propagates and aborts the tick, so the comment's
    "DB write failure ... let the next cycle retry" holds only for one errno
    class.
G8  run_due() does not guard emit_event: an outbox emit raising propagates and
    aborts the tick, losing the later jobs' outcomes (the per-job try only wraps
    the runner, not the dedupe/emit tail).
G9  run_due() does not route a non-dict runner result through job_outcome's
    normalization (job_outcome does: non-dict -> {}), so a runner seam returning
    a list/tuple/float dies on result.get with AttributeError and aborts the
    tick; the normalization is applied only when outcomes is not None.

Boundaries pinned (correct current behaviour, not gaps):
B1  run_due(now_s=0) treats 0 as unset (`now_s or time.time()`) and uses the
    wall clock, so epoch 0 is unreachable as an explicit "now"; a test mocks the
    clock and shows the job due at the mocked time is the one run.
"""

from __future__ import annotations

import sqlite3
import sys
from unittest import mock

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import scripts.scheduled_jobs as sj


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------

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


def _runner_by_name(results):
    """Return a runner stub that records argv[0] and dispatches on it."""
    calls = []

    def runner(argv, timeout=None):
        calls.append(argv[0])
        return results[argv[0]]

    runner.calls = calls
    return runner


# ---------------------------------------------------------------------------
# G1 - due() with a non-finite now_s
# ---------------------------------------------------------------------------

class TestDueNonFiniteNow:
    @pytest.mark.parametrize(
        "now, exc",
        [
            (float("nan"), ValueError),
            (float("inf"), OverflowError),
            (float("-inf"), OverflowError),
        ],
        ids=["nan", "inf", "neg_inf"],
    )
    def test_gap111_03_due_non_finite_now_raises(self, now, exc):
        # G1: int(now_s) is not guarded; NaN raises ValueError, infinities
        # raise OverflowError, so a bad clock kills the tick instead of a
        # clear rejection.
        with pytest.raises(exc):
            sj.due(now, 300, 60)


# ---------------------------------------------------------------------------
# G2 - due() with a negative every_s
# ---------------------------------------------------------------------------

class TestDueNegativePeriod:
    def test_gap111_03_due_negative_every_s_is_always_true(self):
        # G2: negative modulo yields a negative remainder, always < 60.
        assert sj.due(1000, -300, 60) is True

    def test_gap111_03_due_negative_every_s_zero_offset_is_true(self):
        assert sj.due(0, -300, 0) is True

    def test_gap111_03_due_positive_period_control_is_not_due(self):
        # Control: the same instant with a positive period is outside the 60s
        # window, so the negative-period True is the period's sign, not the time.
        assert sj.due(1000, 300, 0) is False


# ---------------------------------------------------------------------------
# G4 - job_outcome type coercion / null / empty error
# ---------------------------------------------------------------------------

class TestJobOutcomeTypeEdges:
    def test_gap111_03_job_outcome_string_false_ok_is_truthy(self):
        # G4: a string "false" is truthy, so ok becomes True.
        row = sj.job_outcome("j", {"ok": "false"})
        assert row["ok"] is True

    def test_gap111_03_job_outcome_string_false_dry_is_truthy(self):
        row = sj.job_outcome("j", {"dry": "false"})
        assert row["dry"] is True

    def test_gap111_03_job_outcome_null_ok_is_inconsistent_row(self):
        # G4: ok present but null -> False, while alert is False and failed 0:
        # not ok, not alerting, not failed.
        row = sj.job_outcome("j", {"ok": None})
        assert row["ok"] is False
        assert row["alert"] is False
        assert row["failed"] == 0

    def test_gap111_03_job_outcome_empty_error_string_is_dropped(self):
        # G4: "" is falsy, so the error key is absent and failed is 0.
        row = sj.job_outcome("j", {"error": ""})
        assert "error" not in row
        assert row["failed"] == 0


# ---------------------------------------------------------------------------
# G5 - _alert_summary branch-less jobs drop diagnostics
# ---------------------------------------------------------------------------

class TestAlertSummaryBranchlessJobs:
    @pytest.mark.parametrize(
        "name",
        [
            "l2-terabox-export",
            "incentive-monitor",
            "kg-boundary-scan",
            "universe-discovery",
        ],
        ids=["l2-terabox", "incentive", "kg-boundary", "universe"],
    )
    def test_gap111_03_alert_summary_branchless_is_only_alert_type(self, name):
        # G5: no branch for these jobs, so error/reason/counts are dropped.
        result = {"alert": True, "error": "boom", "reason": "why", "checked": 9}
        assert sj._alert_summary(name, result, "unknown") == {"alert_type": "unknown"}

    def test_gap111_03_alert_summary_branchless_emitted_text_drops_the_error(
        self, monkeypatch, fake_run_env
    ):
        # G5 end-to-end: the durable event text is the thin summary, so the
        # job's own error is not in the payload (only the name is in the subject).
        _all_due(
            monkeypatch,
            (("l2-terabox-export", ["scripts/l2_terabox_export.py"], 300, 0),),
        )
        _db, fake_emit = fake_run_env
        runner = _runner_by_name(
            {"l2-terabox-export": {"alert": True, "error": "mount down"}}
        )
        sj.run_due(now_s=99900, runner=runner, outcomes=[])
        assert fake_emit.emit_event.call_count == 1
        payload = fake_emit.emit_event.call_args.kwargs["payload"]
        assert payload["text"] == '{"alert_type": "unknown"}'
        assert "mount down" not in payload["text"]
        assert payload["subject"] == "[SuperBot] ALERT: l2-terabox-export"


# ---------------------------------------------------------------------------
# G6 - _alert_key malformed types
# ---------------------------------------------------------------------------

class TestAlertKeyMalformedTypes:
    @pytest.mark.parametrize(
        "result, exc",
        [
            ({"drift": 5}, TypeError),
            ({"moved": 5}, TypeError),
            ({"since_utc": 5, "digest_text": "x"}, TypeError),
            ({"age_s": "5"}, TypeError),
        ],
        ids=["drift_int", "moved_int", "since_utc_int", "age_str"],
    )
    def test_gap111_03_alert_key_malformed_type_raises_typeerror(self, result, exc):
        # G6: join/subscript/floor-divide assume list-or-None and numeric/str.
        with pytest.raises(exc):
            sj._alert_key(result)


# ---------------------------------------------------------------------------
# G3 - malformed counts kill the tick (job_outcome outside the per-job try)
# ---------------------------------------------------------------------------

class TestRunDueMalformedCountKillsTick:
    @pytest.mark.parametrize(
        "bad, exc",
        [
            ("abc", ValueError),
            (float("nan"), ValueError),
            (float("inf"), OverflowError),
        ],
        ids=["str", "nan", "inf"],
    )
    def test_gap111_03_malformed_count_raises_and_skips_later_jobs(
        self, monkeypatch, fake_run_env, bad, exc
    ):
        # G3: job_outcome raises before the alert/emit tail, so j2 never runs
        # and the outcomes list stays empty (main prints no journal line).
        _all_due(
            monkeypatch,
            (
                ("j1", ["j1"], 300, 0),
                ("j2", ["j2"], 300, 0),
            ),
        )
        runner = _runner_by_name(
            {
                "j1": {"ok": True, "shipped": bad},
                "j2": {"ok": True},
            }
        )
        outcomes = []
        with pytest.raises(exc):
            sj.run_due(now_s=99900, runner=runner, outcomes=outcomes)
        assert runner.calls == ["j1"]
        assert outcomes == []

    def test_gap111_03_main_propagates_malformed_count_without_a_journal_line(
        self, monkeypatch, fake_run_env, capsys
    ):
        # G3 via main(): the exception escapes before the json.dumps print, so
        # the minute produces no JSON line and a nonzero exit.
        _all_due(monkeypatch, (("j1", ["j1"], 300, 0),))
        runner = _runner_by_name({"j1": {"ok": True, "pending": "abc"}})

        def raiser(argv, timeout=None):
            return runner(argv, timeout)

        with pytest.raises(ValueError):
            sj.main(runner=raiser)
        assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# G7 - non-OperationalError DB failure kills the tick
# ---------------------------------------------------------------------------

class TestRunDueNonOperationalDBErrorKillsTick:
    @pytest.mark.parametrize(
        "exc",
        [sqlite3.DatabaseError("disk image malformed"), RuntimeError("db down")],
        ids=["database_error", "runtime_error"],
    )
    def test_gap111_03_non_operational_db_failure_raises_and_skips_later_jobs(
        self, monkeypatch, fake_run_env, exc
    ):
        # G7: only sqlite3.OperationalError is caught; anything else propagates
        # before j2 runs and before the journal line.
        _all_due(
            monkeypatch,
            (
                ("j1", ["j1"], 300, 0),
                ("j2", ["j2"], 300, 0),
            ),
        )
        fake_db, _fake_emit = fake_run_env
        fake_db.record_alert_sent.side_effect = exc
        runner = _runner_by_name(
            {"j1": {"alert": True, "reason": "r"}, "j2": {"ok": True}}
        )
        with pytest.raises(type(exc)):
            sj.run_due(now_s=99900, runner=runner, outcomes=[])
        assert runner.calls == ["j1"]


# ---------------------------------------------------------------------------
# G8 - emit_event raising kills the tick
# ---------------------------------------------------------------------------

class TestRunDueEmitRaisesKillsTick:
    def test_gap111_03_emit_event_raising_raises_and_skips_later_jobs(
        self, monkeypatch, fake_run_env
    ):
        # G8: the emit tail is outside the per-job try; j1's outcome row was
        # appended before the emit, then the tick dies before j2.
        _all_due(
            monkeypatch,
            (
                ("j1", ["j1"], 300, 0),
                ("j2", ["j2"], 300, 0),
            ),
        )
        _fake_db, fake_emit = fake_run_env
        fake_emit.emit_event.side_effect = RuntimeError("emit down")
        runner = _runner_by_name(
            {"j1": {"alert": True, "reason": "r"}, "j2": {"ok": True}}
        )
        outcomes = []
        with pytest.raises(RuntimeError):
            sj.run_due(now_s=99900, runner=runner, outcomes=outcomes)
        assert runner.calls == ["j1"]
        assert len(outcomes) == 1
        assert outcomes[0]["name"] == "j1"


# ---------------------------------------------------------------------------
# G9 - non-dict runner result is not normalized by run_due
# ---------------------------------------------------------------------------

class TestRunDueNonDictRunnerResult:
    def test_gap111_03_non_dict_runner_result_raises_attribute_error(
        self, monkeypatch, fake_run_env
    ):
        # G9: job_outcome normalizes non-dict to {}, but run_due reads
        # result.get("alert") on the raw result, so the tick dies with
        # AttributeError before j2 runs.
        _all_due(
            monkeypatch,
            (
                ("j1", ["j1"], 300, 0),
                ("j2", ["j2"], 300, 0),
            ),
        )
        calls = []

        def runner(argv, timeout=None):
            calls.append(argv[0])
            return ["not", "a", "dict"]

        with pytest.raises(AttributeError):
            sj.run_due(now_s=99900, runner=runner, outcomes=[])
        assert calls == ["j1"]


# ---------------------------------------------------------------------------
# B1 - run_due(now_s=0) is falsy and falls back to the wall clock
# ---------------------------------------------------------------------------

class TestRunDueNowSZeroFalsy:
    def test_gap111_03_run_due_now_s_zero_uses_wall_clock_not_epoch(
        self, monkeypatch, fake_run_env
    ):
        # B1: now_s=0 is treated as unset, so the mocked clock (12345) is the
        # "now". A job due at 12345 runs; with epoch 0 it would not (offset
        # 12345 mod 86400 leaves a 74055s remainder).
        clock = 12345.0
        monkeypatch.setattr(sj.time, "time", lambda: clock)
        monkeypatch.setattr(
            sj,
            "JOBS",
            (("j0", ["scripts/j0.py"], 86400, int(clock) % 86400),),
        )
        ran = sj.run_due(
            now_s=0,
            runner=lambda argv, timeout=None: {"ok": True},
            outcomes=[],
        )
        assert ran == ["j0"]