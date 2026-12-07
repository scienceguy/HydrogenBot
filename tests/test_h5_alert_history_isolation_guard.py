"""Lane K GUARD: the h5 run_due alert assertion must not read shared session DB.

Proves the fix in tests/test_h5_no_execute_command.py
(test_run_due_runs_only_due_jobs_and_emits_alerts) is what keeps that test
honest, not luck. The guard re-uses the SAME tmp_path pinning as the fixed test,
so with the fix in place it sees the same isolated DB and passes; with the fix
reverted (the shared session DB) the decoy row below is visible and the
guarded assertion fails.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scheduled_jobs  # noqa: E402


# ORCHESTRATOR landing adjustment: the without_fix case is designed to FAIL (it is the
# negative control that proves the guard has teeth), so it is a STRICT xfail rather
# than a permanent red in the fast gate. An xpass here means the leak stopped
# reproducing and the guard must be re-derived, not silently accepted.
@pytest.mark.parametrize("isolate", [
    pytest.param(True, id="with_fix"),
    pytest.param(False, id="without_fix",
                 marks=pytest.mark.xfail(strict=True,
                                       reason="negative control: proves the guard fails when the pinning is absent")),
])
def test_run_due_alert_history_is_not_shared_session_state(tmp_path, monkeypatch,
                                                           isolate):
    # A decoy row in the SHARED session DB for the exact alert the production
    # test records. Without the pinning, run_due/alerts see it (dedup returns
    # False, so the alert is never emitted); with it, the test's own isolated
    # DB has no such row, so record_alert_sent() emits as documented.
    import local_db
    from local_db import get_local_db

    shared = get_local_db()
    shared_key = scheduled_jobs._alert_key(
        {"trader": "kalshi", "age_s": 1200.0, "reason": "stale"})
    conn = shared._get_conn()
    conn.execute(
        "INSERT INTO alert_history (job_name, alert_key, alert_type, payload_json, sent_at) "
        "VALUES (?, ?, ?, ?, datetime('now'))",
        ("heartbeat-kalshi", shared_key, "heartbeat", "{}"))
    conn.commit()

    if isolate:
        monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "guarded.db"))
        monkeypatch.setattr(local_db, "_local_dbs", {})

    db = get_local_db()
    monkeypatch.setattr(scheduled_jobs, "time", scheduled_jobs.time)

    ran = []

    def runner(argv, timeout):
        ran.append(argv[0])
        return {"alert": True, "trader": "kalshi", "age_s": 1200.0, "reason": "stale"}

    names = scheduled_jobs.run_due(now_s=60, runner=runner)
    assert names == ["heartbeat-kalshi"], names
    assert ran == ["scripts/heartbeat_watchdog.py"], ran

    alert_key = scheduled_jobs._alert_key(
        {"trader": "kalshi", "age_s": 1200.0, "reason": "stale"})
    # The SAME assertion shape the production test makes, on the SAME DB handle
    # the fixed test would use. Reverting the fix makes this read the shared DB.
    assert db.was_alert_sent("heartbeat-kalshi", alert_key) is isolate, (
        "alert_history leaked between tests: run_due read the shared "
        "session DB instead of a per-test one")

    conn.execute(
        "DELETE FROM alert_history WHERE job_name = ? AND alert_key = ?",
        ("heartbeat-kalshi", shared_key))
    conn.commit()