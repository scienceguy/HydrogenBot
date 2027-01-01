#!/usr/bin/env python3
"""GAP103-01: Unit tests for scheduler/auto_continue_engine.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover AgentContinueRecord and
request_next_continue (stop flag, goal complete, max continues, backoff,
evidence tracking, stagnation) plus constants and state load/save.
"""

import json
import math
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scheduler")

import auto_continue_engine as ace  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_max_auto_continues(self):
        assert ace.MAX_AUTO_CONTINUES == 1_000_000

    def test_base_backoff(self):
        assert ace.BASE_BACKOFF_SEC == 5.0

    def test_max_backoff(self):
        assert ace.MAX_BACKOFF_SEC == 300.0

    def test_stagnation_alert_sec(self):
        assert ace.STAGNATION_ALERT_SEC == 1800.0

    def test_default_state_file(self):
        assert ace.STATE_FILE == Path("/run/hydrogenbot/auto_continue_state.json")

    def test_default_lock_file(self):
        assert ace.LOCK_FILE == Path("/run/hydrogenbot/auto_continue.lock")

    def test_default_stop_flag(self):
        assert ace.STOP_FLAG == Path("/run/hydrogenbot/STOP_ALL_AGENTS")


# =====================================================================
# AgentContinueRecord
# =====================================================================

class TestAgentContinueRecord:
    def test_defaults(self):
        rec = ace.AgentContinueRecord(agent="theta")
        assert rec.agent == "theta"
        assert rec.auto_continues_used == 0
        assert rec.max_auto_continues == ace.MAX_AUTO_CONTINUES
        assert rec.consecutive_errors == 0
        assert rec.last_continue_ts == 0.0
        assert rec.last_progress_ts == 0.0
        assert rec.last_evidence_ref == ""
        assert rec.stagnation_alerted is False
        assert rec.status == "ACTIVE"

    def test_asdict(self):
        rec = ace.AgentContinueRecord(
            agent="theta", auto_continues_used=3, status="PAUSED")
        d = ace.asdict(rec)
        assert d["agent"] == "theta"
        assert d["auto_continues_used"] == 3
        assert d["status"] == "PAUSED"
        assert d["max_auto_continues"] == ace.MAX_AUTO_CONTINUES

    def test_from_dict_partial(self):
        rec = ace.AgentContinueRecord(**{
            k: v for k, v in {"agent": "gamma", "status": "EXHAUSTED"}.items()
            if k in ace.AgentContinueRecord.__dataclass_fields__
        })
        assert rec.agent == "gamma"
        assert rec.status == "EXHAUSTED"
        assert rec.auto_continues_used == 0


# =====================================================================
# _load_all / _save_all
# =====================================================================

class TestStateIO:
    def test_load_missing_file(self):
        with patch.object(ace, "STATE_FILE", Path(tempfile.mkdtemp()) / "missing.json"):
            assert ace._load_all() == {}

    def test_load_corrupt_json(self):
        d = Path(tempfile.mkdtemp()) / "corrupt.json"
        d.write_text("{not valid json")
        with patch.object(ace, "STATE_FILE", d):
            assert ace._load_all() == {}

    def test_load_valid_json(self):
        d = Path(tempfile.mkdtemp()) / "valid.json"
        d.write_text(json.dumps({"theta": {"agent": "theta", "status": "ACTIVE"}}))
        with patch.object(ace, "STATE_FILE", d):
            assert ace._load_all() == {"theta": {"agent": "theta", "status": "ACTIVE"}}

    def test_save_roundtrip(self):
        d = Path(tempfile.mkdtemp()) / "state.json"
        with patch.object(ace, "STATE_FILE", d):
            ace._save_all({"theta": {"agent": "theta", "status": "ACTIVE"}})
            data = json.loads(d.read_text())
            assert data["theta"]["agent"] == "theta"
            assert data["theta"]["status"] == "ACTIVE"

    def test_save_atomic_no_tmp_left(self):
        d = Path(tempfile.mkdtemp()) / "state.json"
        with patch.object(ace, "STATE_FILE", d):
            ace._save_all({"theta": {}})
            tmp_files = list(d.parent.glob(".ac_*.tmp"))
            assert tmp_files == []


# =====================================================================
# state_lock
# =====================================================================

class TestStateLock:
    def test_lock_excludes(self):
        lock = Path(tempfile.mkdtemp()) / "lock"
        with patch.object(ace, "LOCK_FILE", lock):
            with ace.state_lock():
                # while held, a second lock should block - we just verify
                # the context manager enters and exits cleanly
                pass
            assert lock.exists()


# =====================================================================
# request_next_continue - STOP_ALL_AGENTS
# =====================================================================

class TestStopFlag:
    def test_stop_flag_present(self):
        with patch.object(ace, "STOP_FLAG", Path(tempfile.mkdtemp()) / "stop"):
            (ace.STOP_FLAG).parent.mkdir(parents=True, exist_ok=True)
            ace.STOP_FLAG.touch()
            try:
                result = ace.request_next_continue("theta")
                assert result["allow"] is False
                assert result["reason"] == "STOP_ALL_AGENTS_PRESENT"
                assert result["delay_sec"] == 0.0
            finally:
                ace.STOP_FLAG.unlink(missing_ok=True)

    def test_stop_flag_absent(self):
        with patch.object(ace, "STOP_FLAG", Path(tempfile.mkdtemp()) / "stop"):
            result = ace.request_next_continue("theta")
            assert result["allow"] is True


# =====================================================================
# request_next_continue - goal complete / max continues
# =====================================================================

class TestRequestNextContinue:
    def setup_method(self):
        self.state = Path(tempfile.mkdtemp()) / "state.json"
        self.lock = Path(tempfile.mkdtemp()) / "lock"
        self.stop = Path(tempfile.mkdtemp()) / "stop"
        self.patches = [
            patch.object(ace, "STATE_FILE", self.state),
            patch.object(ace, "LOCK_FILE", self.lock),
            patch.object(ace, "STOP_FLAG", self.stop),
        ]
        for p in self.patches:
            p.start()

    def teardown_method(self):
        for p in reversed(self.patches):
            p.stop()

    def test_goal_complete(self):
        result = ace.request_next_continue("theta", goal_completed=True)
        assert result["allow"] is False
        assert result["reason"] == "GOAL_CRITERIA_VERIFIED_COMPLETE"
        assert result["used"] == 0
        assert result["remaining"] == ace.MAX_AUTO_CONTINUES
        assert result["delay_sec"] == 0.0

    def test_max_continues_reached(self):
        rec = ace.AgentContinueRecord(
            agent="theta", auto_continues_used=ace.MAX_AUTO_CONTINUES,
            status="ACTIVE")
        self.state.write_text(json.dumps({rec.agent: ace.asdict(rec)}))
        result = ace.request_next_continue("theta")
        assert result["allow"] is False
        assert result["reason"] == "MAX_AUTO_CONTINUES_REACHED"
        assert result["remaining"] == 0

    def test_agent_lowercased_and_stripped(self):
        result = ace.request_next_continue("  THETA  ")
        assert result["allow"] is True
        assert result["agent"] == "theta"

    def test_normal_continue_increments(self):
        r1 = ace.request_next_continue("theta")
        assert r1["allow"] is True
        assert r1["used"] == 1
        assert r1["remaining"] == ace.MAX_AUTO_CONTINUES - 1
        assert 0.15 <= r1["delay_sec"] <= 0.45

        r2 = ace.request_next_continue("theta")
        assert r2["used"] == 2

    def test_error_backoff(self):
        # First call without error
        r1 = ace.request_next_continue("theta")
        assert r1["consecutive_errors"] == 0
        assert 0.15 <= r1["delay_sec"] <= 0.45

        # Second call with error -> backoff
        r2 = ace.request_next_continue("theta", had_error=True)
        assert r2["consecutive_errors"] == 1
        # base 5.0 * 2^(1-1) = 5.0, jitter [0.55, 1.0] -> [2.75, 5.0]
        assert 2.75 <= r2["delay_sec"] <= 5.0

    def test_error_resets_on_success(self):
        ace.request_next_continue("theta", had_error=True)
        assert ace.request_next_continue("theta")["consecutive_errors"] == 0

    def test_evidence_ref_updates_progress(self):
        ace.request_next_continue("theta", evidence_ref="ref-a")
        rec_state = json.loads(self.state.read_text())
        ts_a = rec_state["theta"]["last_progress_ts"]
        assert ts_a > 0

        ace.request_next_continue("theta", evidence_ref="ref-b")
        rec_state = json.loads(self.state.read_text())
        assert rec_state["theta"]["last_evidence_ref"] == "ref-b"
        assert rec_state["theta"]["last_progress_ts"] >= ts_a

    def test_same_evidence_ref_no_progress_update(self):
        ace.request_next_continue("theta", evidence_ref="ref-a")
        rec_state = json.loads(self.state.read_text())
        ts_a = rec_state["theta"]["last_progress_ts"]

        ace.request_next_continue("theta", evidence_ref="ref-a")
        rec_state = json.loads(self.state.read_text())
        assert rec_state["theta"]["last_progress_ts"] == ts_a

    def test_stagnation_alert(self):
        # Force old last_progress_ts
        rec = ace.AgentContinueRecord(
            agent="theta", last_progress_ts=0.0, stagnation_alerted=False)
        self.state.write_text(json.dumps({rec.agent: ace.asdict(rec)}))
        with patch.object(ace, "time", MagicMock()) as mock_time:
            mock_time.time.return_value = ace.STAGNATION_ALERT_SEC + 100.0
            result = ace.request_next_continue("theta")
        assert result["stagnation_alerted"] is True


# =====================================================================
# request_next_continue return shape
# =====================================================================

class TestReturnShape:
    def setup_method(self):
        self.state = Path(tempfile.mkdtemp()) / "state.json"
        self.lock = Path(tempfile.mkdtemp()) / "lock"
        self.stop = Path(tempfile.mkdtemp()) / "stop"
        self.patches = [
            patch.object(ace, "STATE_FILE", self.state),
            patch.object(ace, "LOCK_FILE", self.lock),
            patch.object(ace, "STOP_FLAG", self.stop),
        ]
        for p in self.patches:
            p.start()

    def teardown_method(self):
        for p in reversed(self.patches):
            p.stop()

    def test_allow_true_shape(self):
        result = ace.request_next_continue("theta")
        assert set(result.keys()) == {
            "allow", "agent", "used", "max", "remaining", "delay_sec",
            "consecutive_errors", "stagnation_alerted",
        }
        assert result["allow"] is True
        assert result["max"] == ace.MAX_AUTO_CONTINUES
        assert isinstance(result["delay_sec"], float)

    def test_allow_false_stop_shape(self):
        self.stop.touch()
        try:
            result = ace.request_next_continue("theta")
            assert set(result.keys()) == {"allow", "reason", "delay_sec"}
            assert result["allow"] is False
        finally:
            self.stop.unlink(missing_ok=True)
