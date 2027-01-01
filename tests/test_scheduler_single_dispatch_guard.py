#!/usr/bin/env python3
"""Regression checks for single-owner dispatch, path dedupe, and refill gating.

DRY only: temp state/log files and mocked HTTP; no live sessions or orders.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
from scheduler import greek_slot_scheduler as gss


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(gss, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gss, "BACKLOG_FILE", tmp_path / "backlog.json")
    monkeypatch.setattr(gss, "LOCK_FILE", tmp_path / "sched.lock")
    monkeypatch.setattr(gss, "LOGSTREAM_FILE", tmp_path / "log.jsonl")
    monkeypatch.setattr(gss, "http_request", lambda *a, **kw: {"data": {}})
    yield


def _slots(status="IDLE"):
    return {a: gss.SlotRecord(slot_id=i, agent=a, status=status)
            for i, a in enumerate(gss.GREEK_AGENTS)}


def test_dispatch_refuses_owned_or_in_progress_task():
    slot = gss.SlotRecord(slot_id=0, agent="Alpha")
    owned = gss.TaskItem(task_id="T1", title="t", prompt="p", status="READY",
                         owner_agent="Beta", target_paths=["tests/a.py"])
    gss._dispatch_task(slot, owned)
    assert slot.status == "IDLE" and slot.current_task_id is None
    assert owned.status == "READY"

    running = gss.TaskItem(task_id="T2", title="t", prompt="p",
                           status="IN_PROGRESS", target_paths=["tests/b.py"])
    gss._dispatch_task(slot, running)
    assert slot.status == "IDLE" and running.status == "IN_PROGRESS"


def test_select_next_task_respects_owner_and_unique_path():
    s = gss.GreekSlotScheduler()
    s.slots = _slots()
    t1 = gss.TaskItem(task_id="T1", title="1", prompt="p", status="READY",
                      owner_agent="Alpha", target_paths=["tests/a.py"])
    t2 = gss.TaskItem(task_id="T2", title="2", prompt="p", status="READY",
                      target_paths=["tests/a.py"])
    t3 = gss.TaskItem(task_id="T3", title="3", prompt="p", status="READY",
                      target_paths=["tests/b.py"])
    s.tasks = [t1, t2, t3]
    assert s.select_next_task("Alpha").task_id == "T1"
    assert s.select_next_task("Beta").task_id == "T3"


def test_tick_blocks_task_after_requeue_cap(monkeypatch):
    s = gss.GreekSlotScheduler()
    s.slots = _slots()
    task = gss.TaskItem(task_id="T1", title="t", prompt="p",
                        status="IN_PROGRESS", assigned_agent="Alpha",
                        target_paths=["tests/a.py"])
    s.tasks = [task]
    monkeypatch.setattr(s, "poll_session_liveness", lambda: 0)
    s.tick(max_launches=0)
    assert task.status == "READY" and task.requeue_count == 1
    task.status = "IN_PROGRESS"
    task.assigned_agent = "Alpha"
    s.tick(max_launches=0)
    assert task.status == "BLOCKED"


def test_enqueue_cli_rejects_duplicate_path(tmp_path):
    state = {"slots": {a: {"status": "BACKOFF", "backoff_until_ts": 9999999999}
                       for a in gss.GREEK_AGENTS}}
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "backlog.json").write_text(json.dumps({"tasks": [{
        "task_id": "A", "title": "a", "prompt": "p", "status": "READY",
        "target_paths": ["tests/x.py"]}]}), encoding="utf-8")
    env = dict(os.environ,
               HBOT_SCHEDULER_DIR=str(tmp_path),
               HBOT_SCHEDULER_STATE=str(tmp_path / "state.json"),
               HBOT_TASK_BACKLOG=str(tmp_path / "backlog.json"),
               HBOT_SCHEDULER_LOCK=str(tmp_path / "sched.lock"),
               OPENCODE_SERVER_URL="http://127.0.0.1:9")
    cmd = [sys.executable, "/opt/HydrogenBot/scheduler/greek_slot_scheduler.py",
           "enqueue", "--task-id", "B", "--title", "b", "--prompt", "p",
           "--paths", "tests/x.py"]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    tasks = json.loads((tmp_path / "backlog.json").read_text(encoding="utf-8"))["tasks"]
    assert [t["task_id"] for t in tasks] == ["A"]

    cmd2 = cmd[:4] + ["C", "--title", "c", "--prompt", "p", "--paths", "tests/y.py"]
    r2 = subprocess.run(cmd2, env=env, capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0
    tasks = json.loads((tmp_path / "backlog.json").read_text(encoding="utf-8"))["tasks"]
    assert [t["task_id"] for t in tasks] == ["A", "C"]


def test_poll_session_liveness_treats_recent_busy_as_live(monkeypatch):
    s = gss.GreekSlotScheduler()
    s.slots = _slots()
    slot = s.slots["Alpha"]
    slot.status = "RUNNING"
    slot.session_id = "ses_x"
    now_ms = time.time() * 1000.0

    def fake_http(method, path, body=None, timeout=10.0):
        if path == "/api/session/active":
            return {"data": {}}
        return {"data": [{"id": "ses_x", "time": {"busy": now_ms}}]}

    monkeypatch.setattr(gss, "http_request", fake_http)
    assert s.poll_session_liveness() == 1
    assert slot.last_heartbeat_ts > 0 and slot.stale_polls == 0

    old_ms = now_ms - (gss.SESSION_IDLE_GRACE_SEC + 10) * 1000.0
    monkeypatch.setattr(gss, "http_request",
                        lambda method, path, body=None, timeout=10.0:
                        {"data": {} if path == "/api/session/active"
                         else [{"id": "ses_x", "time": {"busy": old_ms}}]})
    assert s.poll_session_liveness() == 0


def test_refill_alert_suppressed_when_no_idle_slots(monkeypatch):
    s = gss.GreekSlotScheduler()
    s.slots = _slots(status="RUNNING")
    s.tasks = []
    monkeypatch.setattr(s, "poll_session_liveness", lambda: 0)
    s.tick(max_launches=0)
    assert not gss.LOGSTREAM_FILE.exists() or "BACKLOG_REFILL_NEEDED" not in gss.LOGSTREAM_FILE.read_text()
