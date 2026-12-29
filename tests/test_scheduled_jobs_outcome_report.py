"""S-44 tests: the jobs line must carry each job's OUTCOME, not just its name.

Pinned here:
  a) main()'s printed line carries shipped/failed counts and the dry-run flag
     per job, taken from the job's OWN stdout (never invented here).
  b) a job whose leg raises is a FAILED row, not a silent member of "ran".
  c) a dry run and a real ship are distinguishable on the printed line.
  d) run_due's return value is still the job NAMES, so every existing caller
     and every existing assertion in tests/test_h5_no_execute_command.py and
     tests/test_h5_alert_history_isolation_guard.py keeps passing.

Everything is offline: the "jobs" are run through an injected runner, the DB is
pinned to this test's tmp_path, and no subprocess is started except where the
real run_job subprocess path is itself under test.
"""
import importlib.util
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scheduled_jobs.py"
_spec = importlib.util.spec_from_file_location("scheduled_jobs_s44", SCRIPT)
sj = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sj)

# The exporter's own documented stdout shapes (scripts/l2_terabox_export.py
# main()), used verbatim as fixtures so the test cannot drift from the contract.
SHIPPED_1 = {"ok": True, "job": "l2-terabox-export", "pending": 3, "shipped": 1,
             "families": {"kalshi_depth": 3, "poly_us": 1},
             "shipped_families": {"kalshi_depth": 1}, "dry": False}
DRY_RUN = {"ok": True, "job": "l2-terabox-export", "pending": 3, "shipped": 0,
           "families": {"kalshi_depth": 3}, "shipped_families": {}, "dry": True}
RAISED = {"alert": True, "job": "l2-terabox-export",
          "error": "EXPORT_FAIL direct PCS upload failed for x.zst: mount 404"}

ROW = ("l2-terabox-export", ["scripts/l2_terabox_export.py"], 300, 150, 1800)


def _run_main(monkeypatch, tmp_path, results):
    """main() in-process with JOBS narrowed to one due row; returns (rc, line)."""
    import local_db
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "s44.db"))
    monkeypatch.setattr(local_db, "_local_dbs", {})
    monkeypatch.setattr(sj, "JOBS", (ROW,))
    monkeypatch.setattr(sj.time, "time", lambda: 150.0)  # slot 150 % 300 -> due

    queue = list(results)

    def runner(argv, timeout):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    buf = io.StringIO()
    with redirect_stdout(buf):
        # runner is injected so no real job subprocess is ever started here
        rc = sj.main(runner=runner)
    return rc, json.loads(buf.getvalue().strip())


def test_shipped_run_is_visible_on_the_printed_line(monkeypatch, tmp_path):
    rc, line = _run_main(monkeypatch, tmp_path, [SHIPPED_1])
    row = line["outcomes"][0]
    assert rc == 0
    assert line["ran"] == ["l2-terabox-export"]
    assert row["shipped"] == 1
    assert row["failed"] == 0
    assert row["dry"] is False
    assert row["ok"] is True
    assert row["alert"] is False


def test_a_dry_run_and_a_real_ship_are_distinguishable(monkeypatch, tmp_path):
    _rc, line = _run_main(monkeypatch, tmp_path, [DRY_RUN])
    row = line["outcomes"][0]
    assert row["shipped"] == 0 and row["dry"] is True and row["ok"] is True
    # the same job, same name, one bit apart - which the old line could not see
    assert row != {"name": "l2-terabox-export", "ok": True, "alert": False,
                   "shipped": 1, "pending": 3, "failed": 0, "dry": False}


def test_an_exception_is_a_failed_row_not_a_silent_ran(monkeypatch, tmp_path):
    _rc, line = _run_main(monkeypatch, tmp_path,
                          [RuntimeError("mount 404 (JsToken never set)")])
    row = line["outcomes"][0]
    assert row["ok"] is False
    assert row["failed"] == 1
    assert "mount 404" in row["error"]
    # and the NAME is still reported as run - the tick survived the exception
    assert line["ran"] == ["l2-terabox-export"]


def test_an_alerting_failure_row_reports_the_error(monkeypatch, tmp_path):
    _rc, line = _run_main(monkeypatch, tmp_path, [RAISED])
    row = line["outcomes"][0]
    assert row["ok"] is False and row["alert"] is True and row["failed"] == 1
    assert row["error"].startswith("EXPORT_FAIL")


def test_count_zero_is_not_a_failure(monkeypatch, tmp_path):
    """A healthy idempotent no-op (pending 0, shipped 0) is ok, not failed."""
    rc, line = _run_main(monkeypatch, tmp_path,
                          [{"ok": True, "job": "l2-terabox-export",
                            "pending": 0, "shipped": 0, "families": {},
                            "shipped_families": {}, "dry": False}])
    row = line["outcomes"][0]
    assert rc == 0 and row["ok"] is True and row["failed"] == 0


def test_run_job_exception_path_is_a_failed_outcome(monkeypatch, tmp_path):
    """The real subprocess leg: a raising job exits nonzero with no stdout."""
    import local_db
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "s44b.db"))
    monkeypatch.setattr(local_db, "_local_dbs", {})
    result = sj.run_job(["-c", "raise RuntimeError('mount 404')"], timeout=10.0)
    row = sj.job_outcome("l2-terabox-export", result)
    assert result["alert"] is True
    assert row["ok"] is False and row["failed"] == 1


def test_main_default_runner_is_the_real_run_job():
    """The seam is a DEFAULT argument, so the unit still runs the real job."""
    import inspect
    sig = inspect.signature(sj.main)
    assert sig.parameters["runner"].default is sj.run_job


def test_run_due_still_returns_the_job_names(tmp_path, monkeypatch):
    """Backwards compatibility: the return value is unchanged for callers."""
    import local_db
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "s44c.db"))
    monkeypatch.setattr(local_db, "_local_dbs", {})
    monkeypatch.setattr(sj, "JOBS", (ROW,))
    monkeypatch.setattr(sj.time, "time", lambda: 150.0)
    def runner(argv, timeout):
        return {"alert": True, "reason": "stale", "trader": "kalshi",
                "age_s": 1200.0}
    assert sj.run_due(now_s=150.0, runner=runner) == ["l2-terabox-export"]


def test_a_job_reporting_its_own_failed_count_keeps_it():
    """rsi_loop reports test failures as 'failed'; that count is passed through."""
    row = sj.job_outcome("crsi-dry", {"rc": 1, "passed": 0, "failed": 2,
                                      "skipped": 0, "ran": True})
    assert row["failed"] == 2
    assert row["shipped"] == 0
    assert row["ok"] is True

def test_run_job_nonzero_exit_with_json_stdout_is_an_alert():
    result = sj.run_job(
        ["-c", "import json,sys; print(json.dumps({'ok': True})); sys.exit(7)"],
        timeout=10.0)
    assert result["alert"] is True
    assert "exited 7" in result["error"]


def test_alert_key_includes_distinct_identity_fields():
    generic = sj._alert_key({"alert": True})
    assert sj._alert_key({"alert": True, "error": "error-A"}) != generic
    assert sj._alert_key({"alert": True, "error": "error-A"}) != sj._alert_key(
        {"alert": True, "error": "error-B"})
    assert sj._alert_key({"alert": True, "drift": ["row-a"]}) != sj._alert_key(
        {"alert": True, "drift": ["row-b"]})
    assert sj._alert_key({"alert": True, "moved": ["KEY_A"]}) != sj._alert_key(
        {"alert": True, "moved": ["KEY_B"]})
    assert sj._alert_key({"alert": True, "tag": "round-1"}) != sj._alert_key(
        {"alert": True, "tag": "round-2"})
