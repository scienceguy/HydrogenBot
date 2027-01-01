#!/usr/bin/env python3
"""Extended audit tests for scheduler/greek_slot_scheduler.py (GAP101-11).

Covers public symbols not yet directly referenced by tests:
- SlotRecord (dataclass fields and defaults)
- sd_notify (systemd readiness/watchdog notification)
- TaskItem (dataclass fields and defaults)
- CloudYieldEntry (dataclass fields and defaults)
- CloudYieldManager: record_slot_yield, check_github_ref_ready,
  poll_and_collect_wake_candidates, clear_resumed_lane
- atomic_write_json (atomic JSON write with fsync)
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Pre-import guard: conftest.py autouse fixture calls trader.get_state(),
# which does not exist. Patch trader module before any other import. ---
import types as _types

_mock_trader = _types.ModuleType("trader")
_mock_trader.get_state = lambda: None
_mock_trader.state = None
sys.modules["trader"] = _mock_trader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scheduler.greek_slot_scheduler as sched  # noqa: E402


# ---------------------------------------------------------------------------
# SlotRecord
# ---------------------------------------------------------------------------


class TestSlotRecord:
    def test_defaults(self):
        s = sched.SlotRecord(slot_id=0, agent="Lambda")
        assert s.slot_id == 0
        assert s.agent == "Lambda"
        assert s.status == "IDLE"
        assert s.session_id is None
        assert s.current_task_id is None
        assert s.locked_paths == []
        assert s.last_heartbeat_ts == 0.0
        assert s.started_ts == 0.0
        assert s.backoff_until_ts == 0.0
        assert s.backoff_sec == sched.DEFAULT_BACKOFF_MIN_SEC
        assert s.tasks_completed == 0
        assert s.local_exec_held is False
        assert s.worktree_path is None
        assert s.stale_polls == 0

    def test_explicit_fields(self):
        s = sched.SlotRecord(
            slot_id=3,
            agent="Epsilon",
            status="RUNNING",
            session_id="ses_xxx",
            current_task_id="task-1",
            locked_paths=["tools/a.py"],
            last_heartbeat_ts=100.0,
            started_ts=90.0,
            backoff_until_ts=200.0,
            backoff_sec=10.0,
            tasks_completed=5,
            local_exec_held=True,
            worktree_path="/tmp/hb-worktrees/epsilon",
            stale_polls=2,
        )
        assert s.slot_id == 3
        assert s.agent == "Epsilon"
        assert s.status == "RUNNING"
        assert s.session_id == "ses_xxx"
        assert s.current_task_id == "task-1"
        assert s.locked_paths == ["tools/a.py"]
        assert s.last_heartbeat_ts == 100.0
        assert s.started_ts == 90.0
        assert s.backoff_until_ts == 200.0
        assert s.backoff_sec == 10.0
        assert s.tasks_completed == 5
        assert s.local_exec_held is True
        assert s.worktree_path == "/tmp/hb-worktrees/epsilon"
        assert s.stale_polls == 2

    def test_asdict_roundtrip(self):
        s = sched.SlotRecord(slot_id=1, agent="Beta", status="BACKOFF")
        d = sched.asdict(s)
        assert d["slot_id"] == 1
        assert d["agent"] == "Beta"
        assert d["status"] == "BACKOFF"
        assert isinstance(d["locked_paths"], list)


# ---------------------------------------------------------------------------
# TaskItem
# ---------------------------------------------------------------------------


class TestTaskItem:
    def test_defaults(self):
        t = sched.TaskItem(task_id="t1", title="title", prompt="prompt")
        assert t.task_id == "t1"
        assert t.title == "title"
        assert t.prompt == "prompt"
        assert t.priority == 50
        assert t.preferred_agent is None
        assert t.target_paths == []
        assert t.depends_on == []
        assert t.status == "READY"
        assert t.assigned_agent is None
        assert t.owner_agent is None
        assert t.requeue_count == 0
        assert isinstance(t.created_ts, float)
        assert isinstance(t.updated_ts, float)
        assert t.attempts == 0

    def test_explicit_fields(self):
        t = sched.TaskItem(
            task_id="t2",
            title="t2 title",
            prompt="p2 prompt",
            priority=80,
            preferred_agent="Gamma",
            target_paths=["/a.py", "/b.py"],
            depends_on=["dep-1"],
            status="IN_PROGRESS",
            assigned_agent="Delta",
            owner_agent="Delta",
            requeue_count=2,
            attempts=3,
        )
        assert t.task_id == "t2"
        assert t.title == "t2 title"
        assert t.prompt == "p2 prompt"
        assert t.priority == 80
        assert t.preferred_agent == "Gamma"
        assert t.target_paths == ["/a.py", "/b.py"]
        assert t.depends_on == ["dep-1"]
        assert t.status == "IN_PROGRESS"
        assert t.assigned_agent == "Delta"
        assert t.owner_agent == "Delta"
        assert t.requeue_count == 2
        assert t.attempts == 3


# ---------------------------------------------------------------------------
# CloudYieldEntry
# ---------------------------------------------------------------------------


class TestCloudYieldEntry:
    def test_defaults(self):
        e = sched.CloudYieldEntry(
            agent="Lambda", provider="github-mcp", ref="ref-1", yielded_at=0.0
        )
        assert e.agent == "Lambda"
        assert e.provider == "github-mcp"
        assert e.ref == "ref-1"
        assert e.yielded_at == 0.0
        assert e.last_checked == 0.0
        assert e.status == "ASYNC_CLOUD_PENDING"

    def test_explicit_fields(self):
        e = sched.CloudYieldEntry(
            agent="Mu",
            provider="copilot-cli",
            ref="ref-2",
            yielded_at=10.0,
            last_checked=20.0,
            status="WAKE_QUEUED",
        )
        assert e.agent == "Mu"
        assert e.provider == "copilot-cli"
        assert e.ref == "ref-2"
        assert e.yielded_at == 10.0
        assert e.last_checked == 20.0
        assert e.status == "WAKE_QUEUED"

    def test_asdict_roundtrip(self):
        e = sched.CloudYieldEntry(
            agent="Zeta", provider="copilot-cli", ref="r3", yielded_at=5.0
        )
        d = sched.asdict(e)
        assert d["agent"] == "Zeta"
        assert d["provider"] == "copilot-cli"
        assert d["ref"] == "r3"
        assert d["status"] == "ASYNC_CLOUD_PENDING"


# ---------------------------------------------------------------------------
# CloudYieldManager
# ---------------------------------------------------------------------------


class TestCloudYieldManager:
    def setup_method(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cym = sched.CloudYieldManager(state_file=self.tmp / "yield.json")

    def test_record_slot_yield_enforces_provider(self):
        entry = self.cym.record_slot_yield("kappa", "github-mcp", "ref-1")
        assert entry.provider == "copilot-cli"
        assert entry.agent == "kappa"
        assert entry.ref == "ref-1"
        assert entry.status == "ASYNC_CLOUD_PENDING"
        assert entry.yielded_at <= time.time()
        assert entry.last_checked == entry.yielded_at

    def test_record_slot_yield_gamma(self):
        entry = self.cym.record_slot_yield("gamma", "copilot-cli", "ref-2")
        assert entry.provider == "github-mcp"

    def test_record_slot_yield_dual_provider_passthrough(self):
        entry = self.cym.record_slot_yield("alpha", "some-provider", "ref-3")
        assert entry.provider == "some-provider"

    def test_record_slot_yield_persists(self):
        self.cym.record_slot_yield("delta", "copilot-cli", "ref-4")
        data = json.loads(self.cym.state_file.read_text())
        assert "delta" in data
        assert data["delta"]["provider"] == "copilot-cli"
        assert data["delta"]["ref"] == "ref-4"

    def test_record_slot_yield_returns_entry(self):
        entry = self.cym.record_slot_yield("epsilon", "github-mcp", "ref-5")
        assert isinstance(entry, sched.CloudYieldEntry)
        assert entry.agent == "epsilon"

    def test_check_github_ref_ready_merged(self, monkeypatch):
        def fake_run(cmd, capture_output=True, text=True, timeout=15):
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = '{"state":"MERGED","isDraft":false,"statusCheckRollup":{}}'
            return mock

        monkeypatch.setattr(sched.subprocess, "run", fake_run)
        assert sched.CloudYieldManager().check_github_ref_ready("owner/repo#42") is True

    def test_check_github_ref_ready_closed(self, monkeypatch):
        def fake_run(cmd, capture_output=True, text=True, timeout=15):
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = '{"state":"CLOSED","isDraft":false,"statusCheckRollup":{}}'
            return mock

        monkeypatch.setattr(sched.subprocess, "run", fake_run)
        assert sched.CloudYieldManager().check_github_ref_ready("owner/repo#42") is True

    def test_check_github_ref_ready_open_draft(self, monkeypatch):
        def fake_run(cmd, capture_output=True, text=True, timeout=15):
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = '{"state":"OPEN","isDraft":true,"statusCheckRollup":{}}'
            return mock

        monkeypatch.setattr(sched.subprocess, "run", fake_run)
        assert sched.CloudYieldManager().check_github_ref_ready("owner/repo#42") is False

    def test_check_github_ref_ready_no_hash(self, monkeypatch):
        called = []
        monkeypatch.setattr(
            sched.subprocess,
            "run",
            lambda *a, **k: called.append(a) or MagicMock(returncode=0, stdout="{}"),
        )
        assert sched.CloudYieldManager().check_github_ref_ready("owner/repo") is False
        assert called == []

    def test_check_github_ref_ready_nondigit(self, monkeypatch):
        monkeypatch.setattr(
            sched.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stdout="{}")
        )
        assert sched.CloudYieldManager().check_github_ref_ready("owner/repo#abc") is False

    def test_poll_and_collect_wake_candidates(self, tmp_path, monkeypatch):
        cym = sched.CloudYieldManager(state_file=tmp_path / "yield2.json")
        cym.record_slot_yield("zeta", "copilot-cli", "ref-a")
        cym.record_slot_yield("eta", "copilot-cli", "ref-b")
        state = cym._load()
        state["eta"]["last_checked"] = time.time()
        cym._atomic_save(state)

        monkeypatch.setattr(cym, "check_github_ref_ready", lambda ref: ref == "ref-a")
        ready = cym.poll_and_collect_wake_candidates(min_interval_sec=0)
        assert len(ready) == 1
        assert ready[0].agent == "zeta"
        assert ready[0].status == "WAKE_QUEUED"
        state2 = cym._load()
        assert state2["eta"]["status"] == "ASYNC_CLOUD_PENDING"

    def test_clear_resumed_lane(self, tmp_path):
        cym = sched.CloudYieldManager(state_file=tmp_path / "yield3.json")
        cym.record_slot_yield("theta", "copilot-cli", "ref-x")
        assert "theta" in cym._load()
        cym.clear_resumed_lane("theta")
        assert "theta" not in cym._load()
        cym.clear_resumed_lane("nonexistent")


# ---------------------------------------------------------------------------
# atomic_write_json
# ---------------------------------------------------------------------------


class TestAtomicWriteJson:
    def test_writes_and_returns_none(self, tmp_path):
        p = tmp_path / "sub" / "out.json"
        result = sched.atomic_write_json(p, {"a": 1, "b": [1, 2, 3]})
        assert result is None
        assert p.exists()
        data = json.loads(p.read_text())
        assert data == {"a": 1, "b": [1, 2, 3]}

    def test_creates_parent_dirs(self, tmp_path):
        p = tmp_path / "deep" / "nested" / "file.json"
        sched.atomic_write_json(p, {"x": 0})
        assert p.exists()
        assert json.loads(p.read_text()) == {"x": 0}

    def test_atomic_on_crash(self, tmp_path, monkeypatch):
        p = tmp_path / "crash.json"
        orig_replace = os.replace

        def fail_replace(src, dst):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError):
            sched.atomic_write_json(p, {"k": "v"})
        assert not any(f.name.startswith(f".{p.name}.") for f in tmp_path.iterdir())
        monkeypatch.setattr(os, "replace", orig_replace)


# ---------------------------------------------------------------------------
# sd_notify
# ---------------------------------------------------------------------------


class TestSdNotify:
    def test_no_notify_socket_noop(self, monkeypatch):
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        sched.sd_notify(b"READY=1")

    def test_sends_message(self, monkeypatch):
        sent = []

        class FakeSocket:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def sendto(self, msg, addr):
                sent.append((msg, addr))

            def close(self):
                pass

        monkeypatch.setattr(sched.socket, "socket", FakeSocket)
        monkeypatch.setenv("NOTIFY_SOCKET", "/tmp/fake.sock")
        sched.sd_notify(b"READY=1")
        assert len(sent) == 1
        assert sent[0][0] == b"READY=1"


# ---------------------------------------------------------------------------
# normalize_path / paths_overlap
# ---------------------------------------------------------------------------


class TestNormalizePath:
    def test_absolute_unchanged(self):
        assert sched.normalize_path("/opt/HydrogenBot/tools/x.py") == "/opt/HydrogenBot/tools/x.py"

    def test_relative_resolved(self):
        assert sched.normalize_path("tools/x.py") == "/opt/HydrogenBot/tools/x.py"

    def test_trailing_slash_stripped(self):
        assert sched.normalize_path("/opt/HydrogenBot/tools/") == "/opt/HydrogenBot/tools"


class TestPathsOverlap:
    def test_overlap_exact(self):
        assert sched.paths_overlap(["/a/b/c"], ["/a/b/c"]) is True

    def test_overlap_child(self):
        assert sched.paths_overlap(["/a/b/c/d"], ["/a/b"]) is True
        assert sched.paths_overlap(["/a/b"], ["/a/b/c/d"]) is True

    def test_no_overlap(self):
        assert sched.paths_overlap(["/a/b"], ["/a/bc/d"]) is False
        assert sched.paths_overlap(["/x"], ["/y"]) is False

    def test_empty_lists(self):
        assert sched.paths_overlap([], ["/a"]) is False
        assert sched.paths_overlap(["/a"], []) is False


# ---------------------------------------------------------------------------
# GreekSlotScheduler
# ---------------------------------------------------------------------------


class TestGreekSlotScheduler:
    def setup_method(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._saved_state = sched.STATE_FILE
        self._saved_backlog = sched.BACKLOG_FILE
        sched.STATE_FILE = self.tmp / "state.json"
        sched.BACKLOG_FILE = self.tmp / "backlog.json"
        self.sched = sched.GreekSlotScheduler()

    def teardown_method(self):
        sched.STATE_FILE = self._saved_state
        sched.BACKLOG_FILE = self._saved_backlog

    def test_load_empty(self):
        self.sched.load()
        assert len(self.sched.slots) == 24
        assert all(s.status == "IDLE" for s in self.sched.slots.values())
        assert self.sched.tasks == []

    def test_save_and_load_roundtrip(self):
        self.sched.load()
        self.sched.slots["Lambda"].status = "RUNNING"
        self.sched.slots["Lambda"].current_task_id = "task-1"
        self.sched.slots["Lambda"].locked_paths = ["tools/x.py"]
        self.sched.tasks.append(
            sched.TaskItem(task_id="task-1", title="t", prompt="p")
        )
        self.sched.save()
        s2 = sched.GreekSlotScheduler()
        s2.load()
        assert s2.slots["Lambda"].status == "RUNNING"
        assert s2.slots["Lambda"].current_task_id == "task-1"
        assert s2.slots["Lambda"].locked_paths == ["tools/x.py"]
        assert len(s2.tasks) == 1
        assert s2.tasks[0].task_id == "task-1"

    def test_select_next_task_ready(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", priority=50)
        )
        task = self.sched.select_next_task("Alpha")
        assert task is not None
        assert task.task_id == "t1"

    def test_select_next_task_skips_done(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", status="DONE")
        )
        assert self.sched.select_next_task("Alpha") is None

    def test_select_next_task_skips_in_progress(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", status="IN_PROGRESS")
        )
        assert self.sched.select_next_task("Alpha") is None

    def test_select_next_task_respects_owner(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", owner_agent="Beta")
        )
        assert self.sched.select_next_task("Alpha") is None
        assert self.sched.select_next_task("Beta") is not None

    def test_select_next_task_path_overlap(self):
        self.sched.load()
        # t1 is IN_PROGRESS on /tools/a.py (assigned to Alpha)
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p",
                          target_paths=["/tools/a.py"], status="IN_PROGRESS",
                          assigned_agent="Alpha")
        )
        # t2 is READY on the SAME path - should be skipped for everyone
        self.sched.tasks.append(
            sched.TaskItem(task_id="t2", title="t2", prompt="p2",
                          target_paths=["/tools/a.py"])
        )
        first = self.sched.select_next_task("Alpha")
        assert first is None
        second = self.sched.select_next_task("Beta")
        assert second is None

    def test_select_next_task_different_paths_ok(self):
        self.sched.load()
        # t1 is IN_PROGRESS on /tools/a.py
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p",
                          target_paths=["/tools/a.py"], status="IN_PROGRESS",
                          assigned_agent="Alpha")
        )
        # t2 is READY on a DIFFERENT path - should be available to Beta
        self.sched.tasks.append(
            sched.TaskItem(task_id="t2", title="t2", prompt="p2",
                          target_paths=["/tools/b.py"])
        )
        second = self.sched.select_next_task("Beta")
        assert second is not None
        assert second.task_id == "t2"

    def test_select_next_task_depends_on_not_done(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", depends_on=["dep-x"])
        )
        assert self.sched.select_next_task("Alpha") is None

    def test_select_next_task_depends_on_done(self):
        self.sched.load()
        self.sched.tasks.append(
            sched.TaskItem(task_id="dep-x", title="d", prompt="d", status="DONE")
        )
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", depends_on=["dep-x"])
        )
        task = self.sched.select_next_task("Alpha")
        assert task is not None
        assert task.task_id == "t1"

    def test_complete_and_chain_marks_done(self):
        self.sched.load()
        self.sched.slots["Lambda"].status = "RUNNING"
        self.sched.slots["Lambda"].current_task_id = "t1"
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", status="IN_PROGRESS")
        )
        self.sched.complete_and_chain("Lambda", "t1")
        task = [t for t in self.sched.tasks if t.task_id == "t1"][0]
        assert task.status == "DONE"
        slot = self.sched.slots["Lambda"]
        assert slot.status == "IDLE"
        assert slot.current_task_id is None
        assert slot.locked_paths == []

    def test_complete_and_chain_late(self):
        self.sched.load()
        self.sched.slots["Lambda"].status = "RUNNING"
        self.sched.slots["Lambda"].current_task_id = "t1"
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", status="IN_PROGRESS")
        )
        self.sched.complete_and_chain("Lambda", "t2")
        assert self.sched.slots["Lambda"].status == "RUNNING"

    def test_mark_rate_limited(self):
        self.sched.load()
        self.sched.slots["Lambda"].status = "RUNNING"
        self.sched.slots["Lambda"].current_task_id = "t1"
        self.sched.tasks.append(
            sched.TaskItem(task_id="t1", title="t", prompt="p", status="IN_PROGRESS")
        )
        self.sched.mark_rate_limited("Lambda")
        slot = self.sched.slots["Lambda"]
        assert slot.status == "BACKOFF"
        assert slot.backoff_until_ts > time.time()
        assert slot.local_exec_held is False
        assert slot.current_task_id is None

    def test_acquire_release_local_exec(self):
        self.sched.load()
        assert self.sched.acquire_local_exec("Alpha") is True
        assert self.sched.slots["Alpha"].local_exec_held is True
        assert self.sched.acquire_local_exec("Beta") is True
        assert self.sched.acquire_local_exec("Gamma") is False
        self.sched.release_local_exec("Alpha")
        assert self.sched.slots["Alpha"].local_exec_held is False
        assert self.sched.acquire_local_exec("Gamma") is True

    def test_poll_session_liveness_no_server(self, monkeypatch):
        monkeypatch.setattr(
            sched,
            "http_request",
            lambda *a, **k: (_ for _ in ()).throw(Exception("no server")),
        )
        result = self.sched.poll_session_liveness()
        assert result is None


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
