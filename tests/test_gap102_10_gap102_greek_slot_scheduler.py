#!/usr/bin/env python3
"""GAP102-10: Unit tests for scheduler/greek_slot_scheduler.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(SlotRecord, sd_notify, TaskItem, CloudYieldEntry, CloudYieldManager,
atomic_write_json) plus supporting symbols (read_json, emit_logstream,
scheduler_lock, normalize_path, paths_overlap, GreekSlotScheduler,
GREEK_AGENTS, MAX_ACTIVE_SLOTS).
"""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scheduler")

import greek_slot_scheduler as gs  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_greek_agents(self):
        assert len(gs.GREEK_AGENTS) == 24
        assert "Alpha" in gs.GREEK_AGENTS
        assert "Theta" in gs.GREEK_AGENTS
        assert "Omega" in gs.GREEK_AGENTS
        assert gs.GREEK_AGENTS[0] == "Alpha"
        assert gs.GREEK_AGENTS[-1] == "Omega"

    def test_max_active_slots(self):
        assert gs.MAX_ACTIVE_SLOTS == 24

    def test_wave_size(self):
        assert gs.WAVE_SIZE == 6

    def test_wave_interval_sec(self):
        assert gs.WAVE_INTERVAL_SEC == 8

    def test_poll_interval_sec(self):
        assert gs.POLL_INTERVAL_SEC == 5

    def test_max_local_exec_concurrency(self):
        assert gs.MAX_LOCAL_EXEC_CONCURRENCY == 2

    def test_max_per_provider(self):
        assert gs.MAX_PER_PROVIDER == 2

    def test_heartbeat_stale_sec(self):
        assert gs.HEARTBEAT_STALE_SEC == 90

    def test_task_orphan_sec(self):
        assert gs.TASK_ORPHAN_SEC == 300

    def test_stale_requeue_confirm_polls(self):
        assert gs.STALE_REQUEUE_CONFIRM_POLLS == 2

    def test_max_task_requeues(self):
        assert gs.MAX_TASK_REQUEUES == 1

    def test_session_idle_grace_sec(self):
        assert gs.SESSION_IDLE_GRACE_SEC == 1800

    def test_default_backoff_min_sec(self):
        assert gs.DEFAULT_BACKOFF_MIN_SEC == 5.0

    def test_default_backoff_max_sec(self):
        assert gs.DEFAULT_BACKOFF_MAX_SEC == 300.0


# =====================================================================
# SlotRecord (dataclass)
# =====================================================================

class TestSlotRecord:
    def test_defaults(self):
        r = gs.SlotRecord(slot_id=0, agent="Alpha")
        assert r.slot_id == 0
        assert r.agent == "Alpha"
        assert r.status == "IDLE"
        assert r.session_id is None
        assert r.current_task_id is None
        assert r.locked_paths == []
        assert r.last_heartbeat_ts == 0.0
        assert r.started_ts == 0.0
        assert r.backoff_until_ts == 0.0
        assert r.backoff_sec == gs.DEFAULT_BACKOFF_MIN_SEC
        assert r.tasks_completed == 0
        assert r.local_exec_held is False
        assert r.worktree_path is None
        assert r.stale_polls == 0

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(gs.SlotRecord)

    def test_construction(self):
        r = gs.SlotRecord(
            slot_id=7,
            agent="Theta",
            status="RUNNING",
            session_id="ses_abc123",
            current_task_id="GAP-1",
            locked_paths=["tests/x.py"],
            last_heartbeat_ts=100.0,
            started_ts=90.0,
            backoff_until_ts=200.0,
            backoff_sec=10.0,
            tasks_completed=5,
            local_exec_held=True,
            worktree_path="/tmp/x",
            stale_polls=2,
        )
        assert r.slot_id == 7
        assert r.agent == "Theta"
        assert r.status == "RUNNING"
        assert r.session_id == "ses_abc123"
        assert r.current_task_id == "GAP-1"
        assert r.locked_paths == ["tests/x.py"]
        assert r.last_heartbeat_ts == 100.0
        assert r.started_ts == 90.0
        assert r.backoff_until_ts == 200.0
        assert r.backoff_sec == 10.0
        assert r.tasks_completed == 5
        assert r.local_exec_held is True
        assert r.worktree_path == "/tmp/x"
        assert r.stale_polls == 2


# =====================================================================
# TaskItem (dataclass)
# =====================================================================

class TestTaskItem:
    def test_defaults(self):
        t = gs.TaskItem(task_id="GAP-1", title="Test", prompt="do it")
        assert t.task_id == "GAP-1"
        assert t.title == "Test"
        assert t.prompt == "do it"
        assert t.priority == 50
        assert t.preferred_agent is None
        assert t.target_paths == []
        assert t.depends_on == []
        assert t.status == "READY"
        assert t.assigned_agent is None
        assert t.owner_agent is None
        assert t.requeue_count == 0
        assert t.attempts == 0
        assert t.created_ts > 0
        assert t.updated_ts > 0

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(gs.TaskItem)

    def test_construction(self):
        t = gs.TaskItem(
            task_id="GAP-2",
            title="Test 2",
            prompt="do it 2",
            priority=75,
            preferred_agent="Beta",
            target_paths=["a.py", "b.py"],
            depends_on=["GAP-1"],
            status="IN_PROGRESS",
            assigned_agent="Beta",
            owner_agent="Beta",
            requeue_count=1,
            attempts=2,
        )
        assert t.task_id == "GAP-2"
        assert t.title == "Test 2"
        assert t.prompt == "do it 2"
        assert t.priority == 75
        assert t.preferred_agent == "Beta"
        assert t.target_paths == ["a.py", "b.py"]
        assert t.depends_on == ["GAP-1"]
        assert t.status == "IN_PROGRESS"
        assert t.assigned_agent == "Beta"
        assert t.owner_agent == "Beta"
        assert t.requeue_count == 1
        assert t.attempts == 2


# =====================================================================
# sd_notify
# =====================================================================

class TestSdNotify:
    def test_no_notify_socket(self, monkeypatch):
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        # Should not raise
        gs.sd_notify(b"READY=1")

    def test_sends_message(self, monkeypatch, tmp_path):
        monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "notify.sock"))
        gs.sd_notify(b"READY=1")


# =====================================================================
# CloudYieldEntry (dataclass)
# =====================================================================

class TestCloudYieldEntry:
    def test_construction(self):
        e = gs.CloudYieldEntry(
            agent="Alpha",
            provider="copilot-cli",
            ref="scienceguy/HydrogenBot#42",
            yielded_at=100.0,
        )
        assert e.agent == "Alpha"
        assert e.provider == "copilot-cli"
        assert e.ref == "scienceguy/HydrogenBot#42"
        assert e.yielded_at == 100.0
        assert e.last_checked == 0.0
        assert e.status == "ASYNC_CLOUD_PENDING"

    def test_is_dataclass(self):
        from dataclasses import is_dataclass
        assert is_dataclass(gs.CloudYieldEntry)


# =====================================================================
# CloudYieldManager
# =====================================================================

class TestCloudYieldManager:
    def setup_method(self):
        self.tmp = tempfile.mkdtemp()
        self.state_file = Path(self.tmp) / "cloud_yield.json"
        self.m = gs.CloudYieldManager(state_file=self.state_file)

    def teardown_method(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_initial_state_empty(self):
        assert self.m._load() == {}

    def test_record_slot_yield(self):
        entry = self.m.record_slot_yield("Theta", "copilot-cli", "scienceguy/HydrogenBot#42")
        assert entry.agent == "theta"
        assert entry.provider == "copilot-cli"
        assert entry.ref == "scienceguy/HydrogenBot#42"
        assert entry.yielded_at > 0
        assert entry.last_checked > 0
        assert entry.status == "ASYNC_CLOUD_PENDING"

    def test_record_slot_yield_persists(self):
        self.m.record_slot_yield("Theta", "copilot-cli", "scienceguy/HydrogenBot#42")
        state = self.m._load()
        assert "theta" in state
        assert state["theta"]["agent"] == "theta"
        assert state["theta"]["provider"] == "copilot-cli"

    def test_validate_provider_permanent(self):
        assert self.m.validate_provider_for_agent("kappa", "github-mcp") == "copilot-cli"
        assert self.m.validate_provider_for_agent("gamma", "copilot-cli") == "github-mcp"
        assert self.m.validate_provider_for_agent("theta", "github-mcp") == "github-mcp"

    def test_check_github_ref_ready_invalid(self):
        assert self.m.check_github_ref_ready("nohash") is False
        assert self.m.check_github_ref_ready("repo#abc") is False

    def test_poll_and_collect_wake_candidates_empty(self):
        result = self.m.poll_and_collect_wake_candidates()
        assert result == []

    def test_clear_resumed_lane(self):
        self.m.record_slot_yield("Theta", "copilot-cli", "scienceguy/HydrogenBot#42")
        assert "theta" in self.m._load()
        self.m.clear_resumed_lane("Theta")
        assert "theta" not in self.m._load()


# =====================================================================
# atomic_write_json
# =====================================================================

class TestAtomicWriteJson:
    def test_basic(self, tmp_path):
        p = tmp_path / "test.json"
        gs.atomic_write_json(p, {"a": 1, "b": 2})
        data = json.loads(p.read_text())
        assert data == {"a": 1, "b": 2}

    def test_creates_parent_dirs(self, tmp_path):
        p = tmp_path / "sub" / "deep" / "test.json"
        gs.atomic_write_json(p, {"x": 1})
        assert p.exists()

    def test_round_trip(self, tmp_path):
        p = tmp_path / "rt.json"
        payload = {"k": [1, 2, 3], "v": "hello"}
        gs.atomic_write_json(p, payload)
        assert json.loads(p.read_text()) == payload


# =====================================================================
# read_json
# =====================================================================

class TestReadJson:
    def test_missing_file_returns_default(self):
        assert gs.read_json(Path("/nonexistent/file.json"), default={"x": 1}) == {"x": 1}

    def test_basic(self, tmp_path):
        p = tmp_path / "r.json"
        p.write_text('{"a": 1, "b": 2}')
        assert gs.read_json(p, default={}) == {"a": 1, "b": 2}

    def test_malformed_returns_default(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text("{not json")
        assert gs.read_json(p, default={}) == {}


# =====================================================================
# emit_logstream
# =====================================================================

class TestEmitLogstream:
    def test_basic(self, tmp_path, monkeypatch):
        log_file = tmp_path / "logstream.jsonl"
        monkeypatch.setattr(gs, "LOGSTREAM_FILE", log_file)
        gs.emit_logstream("TEST_EVENT", agent="Theta", task_id="GAP-1")
        line = log_file.read_text().strip()
        data = json.loads(line)
        assert data["event"] == "TEST_EVENT"
        assert data["agent"] == "Theta"
        assert data["task_id"] == "GAP-1"
        assert data["source"] == "greek_slot_scheduler"
        assert "ts" in data


# =====================================================================
# scheduler_lock
# =====================================================================

class TestSchedulerLock:
    def test_basic(self, tmp_path, monkeypatch):
        lock_file = tmp_path / "scheduler.lock"
        monkeypatch.setattr(gs, "LOCK_FILE", lock_file)
        with gs.scheduler_lock():
            assert lock_file.exists()
        assert lock_file.exists()

    def test_reentrant(self, tmp_path, monkeypatch):
        lock_file = tmp_path / "scheduler.lock"
        monkeypatch.setattr(gs, "LOCK_FILE", lock_file)
        with gs.scheduler_lock():
            with gs.scheduler_lock():
                assert lock_file.exists()
        assert lock_file.exists()


# =====================================================================
# normalize_path
# =====================================================================

class TestNormalizePath:
    def test_absolute(self):
        assert gs.normalize_path("/abs/path") == "/abs/path"

    def test_relative(self):
        result = gs.normalize_path("relative/path")
        assert os.path.isabs(result)
        assert result.endswith("relative/path")

    def test_normalizes(self):
        result = gs.normalize_path("/a/b/../c")
        assert result == "/a/c"


# =====================================================================
# paths_overlap
# =====================================================================

class TestPathsOverlap:
    def test_same_path(self):
        assert gs.paths_overlap(["/a/b/c"], ["/a/b/c"]) is True

    def test_parent(self):
        assert gs.paths_overlap(["/a/b"], ["/a/b/c/d"]) is True

    def test_child(self):
        assert gs.paths_overlap(["/a/b/c/d"], ["/a/b"]) is True

    def test_disjoint(self):
        assert gs.paths_overlap(["/a/b"], ["/c/d"]) is False

    def test_empty(self):
        assert gs.paths_overlap([], ["/a"]) is False
        assert gs.paths_overlap(["/a"], []) is False


# =====================================================================
# GreekSlotScheduler
# =====================================================================

class TestGreekSlotSchedulerInit:
    def test_defaults(self):
        s = gs.GreekSlotScheduler()
        assert s.slots == {}
        assert s.tasks == []
        assert s.running is True

    def test_slots_initialized(self, tmp_path, monkeypatch):
        state_file = tmp_path / "state.json"
        state_file.write_text('{"slots": {}}')
        monkeypatch.setattr(gs, "STATE_FILE", state_file)
        s = gs.GreekSlotScheduler()
        s.load()
        assert len(s.slots) == 24
        for i, agent in enumerate(gs.GREEK_AGENTS):
            assert agent in s.slots
            assert s.slots[agent].slot_id == i
            assert s.slots[agent].status == "IDLE"


# =====================================================================
# load / save
# =====================================================================

class TestLoadSave:
    def test_save_load_roundtrip(self, tmp_path, monkeypatch):
        state_file = tmp_path / "state.json"
        backlog_file = tmp_path / "backlog.json"
        monkeypatch.setattr(gs, "STATE_FILE", state_file)
        monkeypatch.setattr(gs, "BACKLOG_FILE", backlog_file)

        s = gs.GreekSlotScheduler()
        t = gs.TaskItem(task_id="T1", title="T", prompt="p")
        s.tasks.append(t)
        s.save()

        s2 = gs.GreekSlotScheduler()
        s2.load()
        assert len(s2.tasks) == 1
        assert s2.tasks[0].task_id == "T1"
        assert s2.tasks[0].title == "T"


# =====================================================================
# select_next_task
# =====================================================================

class TestSelectNextTask:
    def setup_method(self):
        self.s = gs.GreekSlotScheduler()

    def test_no_tasks(self):
        result = self.s.select_next_task("Theta")
        assert result is None

    def test_ready_task(self):
        t = gs.TaskItem(task_id="T1", title="T", prompt="p")
        self.s.tasks.append(t)
        result = self.s.select_next_task("Theta")
        assert result is not None
        assert result.task_id == "T1"

    def test_excludes_done(self):
        t = gs.TaskItem(task_id="T1", title="T", prompt="p", status="DONE")
        self.s.tasks.append(t)
        result = self.s.select_next_task("Theta")
        assert result is None

    def test_excludes_in_progress(self):
        t = gs.TaskItem(task_id="T1", title="T", prompt="p", status="IN_PROGRESS")
        self.s.tasks.append(t)
        result = self.s.select_next_task("Theta")
        assert result is None

    def test_excludes_assigned_to_other_agent(self):
        t = gs.TaskItem(task_id="T1", title="T", prompt="p", assigned_agent="Alpha", owner_agent="Alpha")
        self.s.tasks.append(t)
        result = self.s.select_next_task("Theta")
        assert result is None

    def test_preferred_agent_first(self):
        t1 = gs.TaskItem(task_id="T1", title="T1", prompt="p1", priority=10)
        t2 = gs.TaskItem(task_id="T2", title="T2", prompt="p2", priority=100, preferred_agent="Theta")
        self.s.tasks.extend([t1, t2])
        result = self.s.select_next_task("Theta")
        assert result.task_id == "T2"


# =====================================================================
# complete_and_chain
# =====================================================================

class TestCompleteAndChain:
    def setup_method(self):
        self.s = gs.GreekSlotScheduler()
        self.s.slots["Theta"] = gs.SlotRecord(
            slot_id=7, agent="Theta", status="RUNNING",
            current_task_id="T1", locked_paths=["tests/x.py"]
        )

    def test_completes_task(self):
        t = gs.TaskItem(task_id="T1", title="T", prompt="p")
        self.s.tasks.append(t)
        self.s.slots["Theta"].current_task_id = "T1"
        self.s.slots["Theta"].status = "RUNNING"
        self.s.slots["Theta"].locked_paths = ["tests/x.py"]
        self.s.complete_and_chain("Theta", "T1")
        assert self.s.tasks[0].status == "DONE"
        assert self.s.slots["Theta"].status == "IDLE"
        assert self.s.slots["Theta"].current_task_id is None
        assert self.s.slots["Theta"].locked_paths == []

    def test_no_task_id(self):
        # current_task_id is None, so finished_id is None and method returns early
        self.s.slots["Theta"].current_task_id = None
        self.s.complete_and_chain("Theta", None)
        assert self.s.slots["Theta"].status == "RUNNING"  # unchanged, no task to complete

