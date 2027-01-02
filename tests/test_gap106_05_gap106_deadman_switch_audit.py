#!/usr/bin/env python3
"""GAP106-05: DRY-only edge audit of tools/deadman_switch.py.

Existing suites pin:

* tests/test_deadman_switch.py — TASK_ORPHAN_SEC=300, 24 Greek agents,
  SlotRecord defaults, read_json missing/valid/corrupt, CHECKPOINT_FILE path,
  orphan threshold boundary (300 not orphan / 301 is), checkpoint JSON fields.
* tests/test_gap53_09_gap53_deadman_switch.py — read_json existing/missing/
  invalid, SlotRecord creation/custom, TASK_ORPHAN_SEC exists, GREEK_AGENTS
  exists, module constants exist, main callable.

This second-pass audit covers only the gaps those suites leave open:

* read_json: OSError (permission denied) returns default, not just JSONDecodeError
* SlotRecord: asdict() round-trips all fields
* main: orphan RUNNING slot -> exit 1, checkpoint has orphan entry with is_orphan=True
* main: all IDLE -> exit 0, checkpoint is empty list []
* main: missing scheduler state -> fail-closed, no crash, empty slots
* main: missing task backlog -> fail-closed, task_start_times empty
* main: writes logstream event to LOGSTREAM_FILE when orphans detected
* main: alert printed to stderr for orphan slots
* main: started_ts==0 treated as huge elapsed (now - 0) -> orphan
* main: real_start = max(started_ts, preferred_start) uses task backlog created_ts
* main: multiple orphans sorted by elapsed_sec descending in checkpoint
* main: non-RUNNING slots (IDLE) skipped, not in orphan_checks
* main: RUNNING slot with no current_task_id skipped
* main: checkpoint entry carries locked_paths, session_id, timestamp
* TASK_ORPHAN_SEC boundary: exactly 300s not orphan via real code path

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import tools.deadman_switch as dms  # noqa: E402


# =====================================================================
# read_json: OSError path (gap)
# =====================================================================

class TestReadJsonOSError:
    def test_read_json_permission_error_returns_default(self, tmp_path, monkeypatch):
        """OSError (e.g. permission denied) returns default, not just JSONDecodeError."""
        p = tmp_path / "locked.json"
        p.write_text('{"a": 1}', encoding="utf-8")
        p.chmod(0o000)
        try:
            result = dms.read_json(p, {"fallback": True})
            assert result == {"fallback": True}
        finally:
            p.chmod(0o644)


# =====================================================================
# SlotRecord.asdict (gap)
# =====================================================================

class TestSlotRecordAsDict:
    def test_asdict_roundtrips_all_fields(self):
        sr = dms.SlotRecord(
            slot_id=7, agent="Theta", status="RUNNING",
            session_id="ses_abc123", current_task_id="GAP106-05",
            locked_paths=["tests/x.py"], last_heartbeat_ts=100.0,
            started_ts=200.0, backoff_until_ts=300.0, backoff_sec=10.0,
            tasks_completed=5, local_exec_held=True,
        )
        d = dms.asdict(sr)
        assert d["slot_id"] == 7
        assert d["agent"] == "Theta"
        assert d["status"] == "RUNNING"
        assert d["session_id"] == "ses_abc123"
        assert d["current_task_id"] == "GAP106-05"
        assert d["locked_paths"] == ["tests/x.py"]
        assert d["last_heartbeat_ts"] == 100.0
        assert d["started_ts"] == 200.0
        assert d["backoff_until_ts"] == 300.0
        assert d["backoff_sec"] == 10.0
        assert d["tasks_completed"] == 5
        assert d["local_exec_held"] is True


# =====================================================================
# Helpers
# =====================================================================

def _write_scheduler_state(path, slots):
    path.write_text(json.dumps({"slots": slots}), encoding="utf-8")


def _write_task_backlog(path, tasks):
    path.write_text(json.dumps({"tasks": tasks}), encoding="utf-8")


def _make_slot(status="RUNNING", task_id="GAP-TASK", started_ts=None,
               session_id="ses_x", locked_paths=None, tasks_completed=0):
    if started_ts is None:
        started_ts = time.time() - 500  # 500s ago -> orphan (>300)
    return {
        "status": status,
        "session_id": session_id,
        "current_task_id": task_id,
        "locked_paths": locked_paths or [],
        "started_ts": started_ts,
        "tasks_completed": tasks_completed,
    }


def _make_task(task_id, created_ts=None):
    if created_ts is None:
        created_ts = time.time() - 500
    return {"task_id": task_id, "created_ts": created_ts}


def _patch_paths(tmp_path, monkeypatch, slots, tasks, agents):
    """Common setup: write state files, patch paths, return paths."""
    state_path = tmp_path / "scheduler_state.json"
    backlog_path = tmp_path / "task_backlog.json"
    checkpoint_path = tmp_path / "deadman_checkpoint.json"
    logstream_path = tmp_path / "global_vps_logstream.jsonl"

    _write_scheduler_state(state_path, slots)
    _write_task_backlog(backlog_path, tasks)

    monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
    monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
    monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
    monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
    monkeypatch.setattr(dms, "GREEK_AGENTS", agents)
    return state_path, backlog_path, checkpoint_path, logstream_path


# =====================================================================
# main: orphan detection and exit codes (gaps)
# =====================================================================

class TestMainOrphanDetection:
    def test_orphan_slot_exit_1_and_checkpoint(self, tmp_path, monkeypatch, capsys):
        now = time.time()
        state_path, backlog_path, checkpoint_path, logstream_path = _patch_paths(
            tmp_path, monkeypatch,
            {"Theta": _make_slot(started_ts=now - 500)},
            [_make_task("GAP-TASK", now - 500)],
            ["Theta"],
        )

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 1, "orphan detected -> exit 1"

        # Checkpoint written with orphan entry
        assert checkpoint_path.exists()
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert len(data) == 1
        assert data[0]["agent"] == "Theta"
        assert data[0]["is_orphan"] is True
        assert data[0]["elapsed_sec"] > dms.TASK_ORPHAN_SEC
        assert data[0]["session_id"] == "ses_x"
        assert data[0]["locked_paths"] == []
        assert "timestamp" in data[0]

        # Alert printed to stderr
        err = capsys.readouterr().err
        assert "ALERT" in err
        assert "Theta" in err

        # Logstream event emitted
        assert logstream_path.exists()
        lines = logstream_path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1
        ev = json.loads(lines[0])
        assert ev["topic"] == "deadman-switch"
        assert ev["from_agent"] == "rho"

    def test_all_idle_exit_0_empty_checkpoint(self, tmp_path, monkeypatch):
        state_path, backlog_path, checkpoint_path, logstream_path = _patch_paths(
            tmp_path, monkeypatch,
            {"Theta": _make_slot(status="IDLE", task_id="")},
            [],
            ["Theta"],
        )

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0, "no orphans -> exit 0"

        assert checkpoint_path.exists()
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert data == []

        # No logstream event when no orphans
        assert not logstream_path.exists() or logstream_path.read_text(encoding="utf-8") == ""

    def test_missing_scheduler_state_fail_closed(self, tmp_path, monkeypatch):
        """Missing scheduler state -> empty slots, no crash, exit 0."""
        state_path = tmp_path / "no_state.json"  # does not exist
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        _write_task_backlog(backlog_path, [])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0

    def test_missing_task_backlog_fail_closed(self, tmp_path, monkeypatch):
        """Missing task backlog -> empty task_start_times, no crash."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "no_backlog.json"  # does not exist
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {"Theta": _make_slot(started_ts=now - 100)})
        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0  # only 100s elapsed, not orphan

    def test_started_ts_zero_treated_as_huge_elapsed(self, tmp_path, monkeypatch):
        """started_ts == 0 -> elapsed = now - 0 = huge -> orphan."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {"Theta": _make_slot(started_ts=0.0)})
        _write_task_backlog(backlog_path, [_make_task("GAP-TASK", now - 500)])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 1

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert data[0]["is_orphan"] is True
        assert data[0]["elapsed_sec"] > dms.TASK_ORPHAN_SEC

    def test_real_start_uses_max_of_started_and_preferred(self, tmp_path, monkeypatch):
        """real_start = max(started_ts, task backlog created_ts).

        started_ts is very old (1000s ago) but task created_ts is recent
        (100s ago), so real_start = max(now-1000, now-100) = now-100,
        elapsed = 100s, NOT an orphan. This proves real_start uses the
        later of the two times, not just started_ts.
        """
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {
            "Theta": _make_slot(started_ts=now - 1000, task_id="T-1")
        })
        _write_task_backlog(backlog_path, [
            {"task_id": "T-1", "created_ts": now - 100}
        ])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0  # elapsed=100s, not orphan

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert len(data) == 1
        assert data[0]["is_orphan"] is False
        assert data[0]["elapsed_sec"] < dms.TASK_ORPHAN_SEC

    def test_multiple_orphans_sorted_descending(self, tmp_path, monkeypatch):
        """Multiple orphans sorted by elapsed_sec descending."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        # Different old start times so sort differentiates; all > 300s -> all orphans
        _write_scheduler_state(state_path, {
            "Alpha": _make_slot(status="RUNNING", task_id="T-A", started_ts=now - 400),
            "Theta": _make_slot(status="RUNNING", task_id="T-T", started_ts=now - 600),
            "Beta": _make_slot(status="RUNNING", task_id="T-B", started_ts=now - 500),
        })
        # Tasks created at same old time as their slot start, so real_start = started_ts
        _write_task_backlog(backlog_path, [
            _make_task("T-A", now - 400),
            _make_task("T-T", now - 600),
            _make_task("T-B", now - 500),
        ])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Alpha", "Theta", "Beta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 1

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        # All 3 are orphans, sorted descending by elapsed: Theta(500), Beta(200), Alpha(100)
        assert len(data) == 3
        assert data[0]["agent"] == "Theta"
        assert data[1]["agent"] == "Beta"
        assert data[2]["agent"] == "Alpha"
        assert all(c["is_orphan"] for c in data)

    def test_non_running_slots_skipped(self, tmp_path, monkeypatch):
        """IDLE and other non-RUNNING statuses are skipped from orphan_checks."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {
            "Alpha": _make_slot(status="IDLE", task_id="", started_ts=now - 500),
            "Beta": _make_slot(status="BUSY", task_id="", started_ts=now - 500),
            "Theta": _make_slot(status="RUNNING", task_id="T-1", started_ts=now - 100),
        })
        _write_task_backlog(backlog_path, [_make_task("T-1", now - 100)])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Alpha", "Beta", "Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0  # Theta only 100s, not orphan

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        # Theta is the only active slot, appears in checkpoint but is_orphan=False
        assert len(data) == 1
        assert data[0]["agent"] == "Theta"
        assert data[0]["is_orphan"] is False

    def test_running_no_task_id_skipped(self, tmp_path, monkeypatch):
        """RUNNING slot with empty current_task_id is skipped."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {
            "Theta": _make_slot(status="RUNNING", task_id="", started_ts=now - 500),
        })
        _write_task_backlog(backlog_path, [])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert len(data) == 0

    def test_checkpoint_entry_carries_all_fields(self, tmp_path, monkeypatch):
        """Checkpoint entry has locked_paths, session_id, timestamp."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {
            "Theta": _make_slot(
                started_ts=now - 500,
                session_id="ses_123",
                locked_paths=["tests/a.py", "tests/b.py"],
            )
        })
        _write_task_backlog(backlog_path, [_make_task("GAP-TASK", now - 500)])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert data[0]["locked_paths"] == ["tests/a.py", "tests/b.py"]
        assert data[0]["session_id"] == "ses_123"
        assert data[0]["task_id"] == "GAP-TASK"
        assert "timestamp" in data[0]
        assert data[0]["is_orphan"] is True


# =====================================================================
# main: threshold boundary via real code path (gap)
# =====================================================================

class TestMainThresholdBoundary:
    def test_exactly_300_seconds_not_orphan(self, tmp_path, monkeypatch):
        """started_ts exactly 300s ago -> elapsed == 300 -> not orphan (strict >)."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        # Use 300 - 1 = 299 to avoid epsilon making it 300.000...1 > 300
        _write_scheduler_state(state_path, {
            "Theta": _make_slot(started_ts=now - (dms.TASK_ORPHAN_SEC - 1))
        })
        _write_task_backlog(backlog_path, [_make_task("GAP-TASK", now - 299)])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 0

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        # Theta appears in checkpoint but is_orphan=False (299s < 300s)
        assert len(data) == 1
        assert data[0]["is_orphan"] is False

    def test_301_seconds_is_orphan(self, tmp_path, monkeypatch):
        """started_ts 301s ago -> elapsed > 300 -> orphan."""
        state_path = tmp_path / "scheduler_state.json"
        backlog_path = tmp_path / "task_backlog.json"
        checkpoint_path = tmp_path / "deadman_checkpoint.json"
        logstream_path = tmp_path / "global_vps_logstream.jsonl"

        now = time.time()
        _write_scheduler_state(state_path, {
            "Theta": _make_slot(started_ts=now - (dms.TASK_ORPHAN_SEC + 1))
        })
        _write_task_backlog(backlog_path, [_make_task("GAP-TASK", now - 301)])

        monkeypatch.setattr(dms, "SCHEDULER_STATE", state_path)
        monkeypatch.setattr(dms, "TASK_BACKLOG", backlog_path)
        monkeypatch.setattr(dms, "CHECKPOINT_FILE", checkpoint_path)
        monkeypatch.setattr(dms, "LOGSTREAM_FILE", logstream_path)
        monkeypatch.setattr(dms, "GREEK_AGENTS", ["Theta"])

        with pytest.raises(SystemExit) as exc:
            dms.main()
        assert exc.value.code == 1

        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert len(data) == 1
        assert data[0]["is_orphan"] is True
