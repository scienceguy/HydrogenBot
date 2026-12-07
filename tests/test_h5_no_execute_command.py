"""H5 — n8n has no shell: no Execute Command node anywhere, jobs via timers.

Covers:
- every workflow JSON shipped in n8n/workflows/ is free of executeCommand;
- the injected workflow builder never emits it (see test_inject_n8n_workflows);
- n8n_startup_check errors when the node is re-enabled;
- scripts/scheduled_jobs.py replaces the schedule triggers (due slots, alert
  payload, posting rule);
- scripts/job_bridge.py runs an allowlisted argv and refuses unknown routes.
"""

import io
import json
import sys
import time
import subprocess
from pathlib import Path

import config
import n8n_client
import n8n_webhook_auth

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import job_bridge  # noqa: E402  (scripts are not an installed package)
import scheduled_jobs  # noqa: E402


def test_no_workflow_json_contains_execute_command():
    workflows = Path(__file__).resolve().parents[1] / "n8n" / "workflows"
    files = sorted(workflows.glob("*.json"))
    assert files  # the scan must actually look at something
    for path in files:
        raw = path.read_text()
        assert "executeCommand" not in raw, f"{path.name} still uses Execute Command"
        for node in json.loads(raw).get("nodes", []):
            assert node["type"] != "n8n-nodes-base.executeCommand"


def test_startup_check_errors_when_execute_command_enabled(monkeypatch):
    monkeypatch.setenv("NODES_EXCLUDE", "[]")
    monkeypatch.delenv("NODES_INCLUDE", raising=False)
    assert n8n_client._execute_command_enabled() is True
    monkeypatch.setenv("NODES_EXCLUDE",
                       '["n8n-nodes-base.executeCommand"]')
    assert n8n_client._execute_command_enabled() is False
    monkeypatch.delenv("NODES_EXCLUDE")
    assert n8n_client._execute_command_enabled() is False  # n8n 2.x default
    monkeypatch.setenv("NODES_INCLUDE", "n8n-nodes-base.executeCommand")
    assert n8n_client._execute_command_enabled() is True


def test_due_slots_are_once_per_interval():
    every, offset = 300, 60
    hits = [t for t in range(0, 1200, 60) if scheduled_jobs.due(t, every, offset)]
    assert hits == [60, 360, 660, 960]


def test_digest_alert_key_is_deterministic():
    """Same alert content produces same dedup key."""
    key1 = scheduled_jobs._alert_key({"digest_text": "3 signals", "since_utc": "2026-11-19 00:00:00"})
    key2 = scheduled_jobs._alert_key({"digest_text": "3 signals", "since_utc": "2026-11-19 00:00:00"})
    assert key1 == key2
    # Different date -> different key
    key3 = scheduled_jobs._alert_key({"digest_text": "3 signals", "since_utc": "2026-11-20 00:00:00"})
    assert key1 != key3


def test_watchdog_alert_key_rounds_age():
    """Age rounded to nearest 60s for stable dedup."""
    key1 = scheduled_jobs._alert_key({"trader": "kalshi", "age_s": 125.0, "reason": "stale heartbeat"})
    key2 = scheduled_jobs._alert_key({"trader": "kalshi", "age_s": 175.0, "reason": "stale heartbeat"})
    # Both round to 120s bucket
    assert key1 == key2
    # Different bucket
    key3 = scheduled_jobs._alert_key({"trader": "kalshi", "age_s": 185.0, "reason": "stale heartbeat"})
    assert key1 != key3


def test_run_due_runs_only_due_jobs_and_emits_alerts(tmp_path, monkeypatch):
    """J8: run_due calls runner for due jobs and records alert in history.

    The DB is pinned to this test's tmp_path (NOT the session-shared one) because
    the assertion reads a real on-disk artifact: run_due writes an alert_history
    row into whatever get_local_db() resolves to, and was_alert_sent() reads it
    back through the 3600 s age window. Any earlier test in the same session that
    leaves (or ages) a ('heartbeat-kalshi', <same alert_key>) row changes this
    test's outcome - proven by tests/test_h5_alert_history_isolation_guard.py.
    """
    import local_db
    from local_db import get_local_db
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(tmp_path / "h5.db"))
    monkeypatch.setattr(local_db, "_local_dbs", {})
    db = get_local_db()

    ran = []

    def runner(argv, timeout):
        ran.append(argv[0])
        return {"alert": True, "trader": "kalshi", "age_s": 1200.0, "reason": "stale"}

    # First run: alert should be emitted and recorded
    names = scheduled_jobs.run_due(now_s=60, runner=runner)
    assert names == ["heartbeat-kalshi"]
    assert ran == ["scripts/heartbeat_watchdog.py"]

    # Check alert was recorded in history
    alert_key = scheduled_jobs._alert_key({"trader": "kalshi", "age_s": 1200.0, "reason": "stale"})
    assert db.was_alert_sent("heartbeat-kalshi", alert_key)

    # Second run with same alert: should be deduped (runner not called again for same alert)
    ran.clear()
    names = scheduled_jobs.run_due(now_s=60, runner=runner)
    # Job is still due, but alert is deduped so no new emission
    # runner is still called (job runs) but alert not re-emitted
    assert names == ["heartbeat-kalshi"]
    assert ran == ["scripts/heartbeat_watchdog.py"]


def test_run_job_reports_a_failed_script_as_an_alert():
    result = scheduled_jobs.run_job(["-c", "import sys; sys.exit(3)"], timeout=5.0)
    assert result["alert"] is True
    assert "exited 3" in result["error"]


def test_run_job_timeout_reports_alert():
    """J8: timeout is reported as alert."""
    result = scheduled_jobs.run_job(["-c", "import time; time.sleep(10)"], timeout=0.1)
    assert result["alert"] is True
    assert "timed out" in result["error"]


def test_job_timeout_override():
    """J8: per-job timeout in JOBS tuple overrides global."""
    # Find a job with explicit timeout
    for job in scheduled_jobs.JOBS:
        if len(job) == 5:
            name, argv, every_s, offset_s, timeout_s = job
            assert timeout_s is not None
            assert timeout_s != scheduled_jobs.GLOBAL_TIMEOUT_SECONDS
            break
    else:
        assert False, "No job with per-job timeout found"


def test_job_bridge_allowlist_only():
    assert set(job_bridge.ROUTES) == {"command", "coordinate", "backtest", "collect"}
    for argv, _stdin in job_bridge.ROUTES.values():
        assert all(isinstance(a, str) for a in argv)  # argv list, never a shell string
        assert (job_bridge.BASE_DIR / argv[0]).is_file()


class _BridgeRequest:
    def __init__(self, route, body, headers):
        self.path = "/" + route
        self.headers = {"Host": f"{job_bridge.HOST}:{job_bridge.PORT}",
                        "Content-Length": str(len(body)), **headers}
        self.rfile = io.BytesIO(body)
        self.response = None

    def _json(self, code, payload):
        self.response = code, payload


def _post_bridge(route, body, headers=None):
    request = _BridgeRequest(route, body, headers or {})
    job_bridge._Handler.do_POST(request)
    return request.response


def test_job_bridge_outer_hmac_is_fresh_and_replay_protected(
        monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_NONCE_STORE_FILE",
                       str(tmp_path / "bridge-nonces.json"))
    import n8n_coordination
    monkeypatch.setattr(job_bridge, "_NONCE_STORE",
                        n8n_coordination._NonceStore(), raising=False)
    monkeypatch.delenv("SUPERBOT_JOB_BRIDGE_HMAC_SECRET", raising=False)
    body = b'{"limit":50}'
    ts = str(int(time.time() * 1000))
    nonce = "ab" * 16
    sig = n8n_webhook_auth.sign_body(ts, nonce, body.decode())
    headers = {"X-Superbot-Timestamp": ts, "X-Superbot-Nonce": nonce,
               "X-Superbot-Signature": sig}
    request = _BridgeRequest("backtest", body, headers)
    assert job_bridge._verify_hmac(request, body) is True
    assert job_bridge._verify_hmac(request, body) is False


def test_job_bridge_replay_store_survives_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_NONCE_STORE_FILE",
                       str(tmp_path / "bridge-nonces.json"))
    import n8n_coordination
    monkeypatch.setattr(job_bridge, "_NONCE_STORE",
                        n8n_coordination._NonceStore(), raising=False)
    body = b'{"limit":50}'
    ts = str(int(time.time() * 1000))
    nonce = "ef" * 16
    sig = n8n_webhook_auth.sign_body(ts, nonce, body.decode())
    headers = {"X-Superbot-Timestamp": ts, "X-Superbot-Nonce": nonce,
               "X-Superbot-Signature": sig}
    request = _BridgeRequest("backtest", body, headers)
    assert job_bridge._verify_hmac(request, body) is True
    monkeypatch.setattr(job_bridge, "_NONCE_STORE",
                        n8n_coordination._NonceStore(), raising=False)
    assert job_bridge._verify_hmac(request, body) is False


def test_job_bridge_forbids_no_hmac_override():
    env = dict(__import__("os").environ)
    env["SUPERBOT_ALLOW_NO_HMAC"] = "1"
    env["PYTHONPATH"] = str(job_bridge.BASE_DIR / "scripts")
    proc = subprocess.run(
        [sys.executable, "-c", "import job_bridge"], cwd=job_bridge.BASE_DIR,
        env=env, capture_output=True, text=True, timeout=10)
    assert proc.returncode != 0
    assert "SUPERBOT_ALLOW_NO_HMAC" in proc.stderr


def test_gate_failure_does_not_consume_outer_nonce(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setattr(config, "SUPERBOT_GATE_KEY", "expected-gate")
    monkeypatch.setattr(config, "SUPERBOT_REQUIRE_GATE_KEY", True)
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_NONCE_STORE_FILE",
                       str(tmp_path / "bridge-nonces.json"))
    import n8n_coordination
    monkeypatch.setattr(job_bridge, "_NONCE_STORE",
                        n8n_coordination._NonceStore(), raising=False)
    monkeypatch.setattr(job_bridge, "run_route",
                        lambda *a, **k: {"ok": True, "result": {}})
    body = b'{"limit":50}'
    ts = str(int(time.time() * 1000))
    nonce = "ba" * 16
    sig = n8n_webhook_auth.sign_body(ts, nonce, body.decode())
    headers = {"X-Superbot-Timestamp": ts, "X-Superbot-Nonce": nonce,
               "X-Superbot-Signature": sig, "X-Superbot-Gate-Key": "wrong"}
    code, _result = _post_bridge("backtest", body, headers)
    assert code == 403
    headers["X-Superbot-Gate-Key"] = "expected-gate"
    code, result = _post_bridge("backtest", body, headers)
    assert code == 200
    assert result["ok"] is True


def test_backtest_and_collect_retain_outer_hmac(monkeypatch):
    monkeypatch.setattr(job_bridge, "run_route",
                        lambda *a, **k: {"ok": True, "result": {}})
    for route in ("backtest", "collect"):
        code, result = _post_bridge(route, b"{}")
        assert code == 401
        assert result["reason"] == "invalid HMAC"


def test_command_and_coordinate_use_signed_inner_envelopes(
        monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET", "bridge-test")
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR", "operator-test")

    def stub_child(route, body, timeout=None):
        payload = json.loads(body)
        low = {k.lower(): v for k, v in payload["headers"].items()}
        raw = json.dumps(payload["body"], separators=(",", ":"))
        identity = "operator" if route == "command" else None
        ok, reason = n8n_webhook_auth.verify_request(
            low["x-superbot-timestamp"], low["x-superbot-nonce"], raw,
            low["x-superbot-signature"], identity=identity)
        return {"ok": ok, "exit": 0 if ok else 2, "result": {"ok": ok}}

    monkeypatch.setattr(job_bridge, "run_route", stub_child)
    for index, route in enumerate(("command", "coordinate")):
        command = {"command": "pause_entries", "agent_id": "operator"}
        message = {"to_agent": "*", "type": "status", "body": "test"}
        inner = command if route == "command" else message
        raw = json.dumps(inner, separators=(",", ":"))
        ts = str(int(time.time() * 1000))
        nonce = f"{index + 1:02x}" * 16
        identity = "operator" if route == "command" else None
        sig = n8n_webhook_auth.sign_body(ts, nonce, raw, identity=identity)
        headers = {"x-superbot-timestamp": ts, "x-superbot-nonce": nonce,
                   "x-superbot-signature": sig}
        envelope = json.dumps({"body": inner, "headers": headers}).encode()
        code, result = _post_bridge(route, envelope)
        assert code == 200, result
        assert result["ok"] is True

        bad = json.loads(envelope)
        bad["headers"]["x-superbot-signature"] = "0" * 64
        code, result = _post_bridge(route, json.dumps(bad).encode())
        assert code == 200
        assert result["ok"] is False
        assert result["exit"] == 2
