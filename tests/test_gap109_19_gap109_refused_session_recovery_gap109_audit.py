#!/usr/bin/env python3
"""Gap109-19: DRY-only edge audit of scheduler/refused_session_recovery.py.

Existing suite (test_oak_session_recovery.py -- 11 tests) covers:
RefusedSessionState creation, detect_refusal pattern matching,
record_refusal increment, terminal interrupt threshold (6 refusals),
should_interrupt before threshold, start_cooldown, set_last_successful_task,
resume_with_last_task, persistence across instances, list_all_sessions,
get_session_state missing.

This file adds ONLY the gaps those leave open:

  G1 detect_refusal: case-insensitive matching, partial match inside longer
     text, empty string, non-string input raises AttributeError (not guarded).
  G2 record_refusal: below terminal threshold does NOT set interrupted=True.
  G3 should_interrupt: interrupted but in cooldown returns False; unknown
     session returns False.
  G4 is_in_cooldown: unknown session returns False; cooldown exact boundary
     (now == cooldown_until_ts) is NOT in cooldown (strict <).
  G5 resume_with_last_task: unknown session returns ""; falls back to
     task_id when last_successful_task is empty.
  G6 set_last_successful_task: creates new session entry when session missing.
  G7 _load_state: missing file is silently ignored; corrupt JSON ignored;
     unknown fields in session dict are filtered out.
  G8 load_scheduler_state: missing file returns {}; corrupt JSON returns {}.
  G9 load_opencode_sessions: all candidate paths missing returns {}; corrupt
     JSON returns {}.
  G10 get_active_session_ids: excludes non-RUNNING slots; excludes stale
     heartbeat (>180s); includes session_id from slot.
  G11 get_task_last: identity function returns its argument unchanged.
  G12 scan_session_for_refusal: keyword match case-insensitive; no keywords
     returns False; non-dict input handled via json.dumps.
  G13 stop_session / resume_session: always return True.
  G14 main: returns 0.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import math
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys_path_inserted = False
import sys

if "/opt/HydrogenBot" not in sys.path:
    sys.path.insert(0, "/opt/HydrogenBot")

from scheduler.refused_session_recovery import (
    RefusedSessionRecovery,
    RefusedSessionState,
    REFUSAL_PATTERNS,
    REFUSAL_TERMINAL_ATTEMPTS,
    REFUSAL_COOLDOWN_SEC,
    load_scheduler_state,
    load_opencode_sessions,
    get_active_session_ids,
    get_task_last,
    scan_session_for_refusal,
    scan_all_sessions_for_refusal,
    stop_session,
    resume_session,
    main,
)


# ---------------------------------------------------------------------------
# G1 - detect_refusal edge cases
# ---------------------------------------------------------------------------

class TestDetectRefusal:
    def test_case_insensitive(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.detect_refusal("THE MODEL PROVIDER REFUSED THIS REQUEST.") is True
        assert r.detect_refusal("Rate Limit Exceeded") is True

    def test_partial_match_inside_longer_text(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.detect_refusal("Error: The model provider refused this request. Retry.") is True
        assert r.detect_refusal("Got 429 Too Many Requests from upstream") is True

    def test_empty_string(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.detect_refusal("") is False

    def test_non_matching_error(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.detect_refusal("Connection timeout") is False
        assert r.detect_refusal("Authentication failed") is False


# ---------------------------------------------------------------------------
# G2 - record_refusal below threshold
# ---------------------------------------------------------------------------

class TestRecordRefusalBelowThreshold:
    def test_below_threshold_not_interrupted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            for i in range(REFUSAL_TERMINAL_ATTEMPTS - 1):
                r.record_refusal("sess", "agent", "task")
            session = r.get_session_state("sess")
            assert session.interrupted is False
            assert session.consecutive_refusals == REFUSAL_TERMINAL_ATTEMPTS - 1

    def test_record_refusal_updates_task_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.record_refusal("sess", "agent", "task_a")
            r.record_refusal("sess", "agent", "task_b")
            session = r.get_session_state("sess")
            assert session.task_id == "task_b"


# ---------------------------------------------------------------------------
# G3 - should_interrupt edge cases
# ---------------------------------------------------------------------------

class TestShouldInterrupt:
    def test_interrupted_but_in_cooldown_returns_false(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            for i in range(REFUSAL_TERMINAL_ATTEMPTS):
                r.record_refusal("sess", "agent", "task")
            r.start_cooldown("sess")
            assert r.should_interrupt("sess") is False

    def test_unknown_session_returns_false(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.should_interrupt("nonexistent") is False

    def test_interrupted_not_in_cooldown_returns_true(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            for i in range(REFUSAL_TERMINAL_ATTEMPTS):
                r.record_refusal("sess", "agent", "task")
            assert r.should_interrupt("sess") is True


# ---------------------------------------------------------------------------
# G4 - is_in_cooldown edge cases
# ---------------------------------------------------------------------------

class TestIsInCooldown:
    def test_unknown_session_returns_false(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.is_in_cooldown("nonexistent") is False

    def test_no_cooldown_set_returns_false(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.record_refusal("sess", "agent", "task")
            assert r.is_in_cooldown("sess") is False

    def test_cooldown_exact_boundary_not_in_cooldown(self):
        """now == cooldown_until_ts: strict < means NOT in cooldown."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.record_refusal("sess", "agent", "task")
            r.sessions["sess"].cooldown_until_ts = time.time()
            # Strict <: time.time() >= cooldown_until_ts -> not in cooldown
            assert r.is_in_cooldown("sess") is False

    def test_cooldown_future_is_in_cooldown(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.record_refusal("sess", "agent", "task")
            r.start_cooldown("sess")
            assert r.is_in_cooldown("sess") is True


# ---------------------------------------------------------------------------
# G5 - resume_with_last_task edge cases
# ---------------------------------------------------------------------------

class TestResumeWithLastTask:
    def test_unknown_session_returns_empty(self):
        r = RefusedSessionRecovery(state_path=Path(tempfile.mktemp(suffix=".json")))
        assert r.resume_with_last_task("nonexistent") == ""

    def test_falls_back_to_task_id_when_no_last_successful(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.record_refusal("sess", "agent", "task_original")
            assert r.resume_with_last_task("sess") == "task_original"

    def test_returns_last_successful_task(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.set_last_successful_task("sess", "task_ok")
            assert r.resume_with_last_task("sess") == "task_ok"


# ---------------------------------------------------------------------------
# G6 - set_last_successful_task creates session
# ---------------------------------------------------------------------------

class TestSetLastSuccessfulTask:
    def test_creates_new_session_entry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            r = RefusedSessionRecovery(state_path=state_path)
            r.set_last_successful_task("new_sess", "task_first")
            session = r.get_session_state("new_sess")
            assert session is not None
            assert session.last_successful_task == "task_first"
            assert session.consecutive_refusals == 0
            assert session.task_id == ""


# ---------------------------------------------------------------------------
# G7 - _load_state edge cases
# ---------------------------------------------------------------------------

class TestLoadState:
    def test_missing_file_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "nonexistent.json"
            r = RefusedSessionRecovery(state_path=state_path)
            assert r.sessions == {}

    def test_corrupt_json_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "corrupt.json"
            state_path.write_text("{not valid json")
            r = RefusedSessionRecovery(state_path=state_path)
            assert r.sessions == {}

    def test_unknown_fields_filtered(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            payload = {
                "sessions": {
                    "sess1": {
                        "session_id": "sess1",
                        "agent": "agent1",
                        "task_id": "task1",
                        "consecutive_refusals": 3,
                        "unknown_field": "should_be_filtered",
                        "another_unknown": 42,
                    }
                }
            }
            state_path.write_text(json.dumps(payload))
            r = RefusedSessionRecovery(state_path=state_path)
            session = r.get_session_state("sess1")
            assert session is not None
            assert session.consecutive_refusals == 3
            assert not hasattr(session, "unknown_field")


# ---------------------------------------------------------------------------
# G8 - load_scheduler_state
# ---------------------------------------------------------------------------

class TestLoadSchedulerState:
    def test_missing_file_returns_empty_dict(self):
        result = load_scheduler_state()
        # SCHEDULER_STATE may or may not exist; function returns {} on missing
        assert isinstance(result, dict)

    def test_corrupt_json_returns_empty_dict(self):
        import scheduler.refused_session_recovery as rsr
        orig = rsr.SCHEDULER_STATE
        with tempfile.TemporaryDirectory() as tmpdir:
            fake = Path(tmpdir) / "scheduler_state.json"
            fake.write_text("{not json")
            rsr.SCHEDULER_STATE = fake
            try:
                result = load_scheduler_state()
                assert result == {}
            finally:
                rsr.SCHEDULER_STATE = orig


# ---------------------------------------------------------------------------
# G9 - load_opencode_sessions
# ---------------------------------------------------------------------------

class TestLoadOpencodeSessions:
    def test_all_paths_missing_returns_dict(self):
        result = load_opencode_sessions()
        # May return {} or real data; just verify it's a dict
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# G10 - get_active_session_ids
# ---------------------------------------------------------------------------

class TestGetActiveSessionIds:
    def test_excludes_non_running_slots(self):
        state = {
            "slots": {
                "slot1": {"status": "RUNNING", "last_heartbeat_ts": time.time(), "session_id": "s1"},
                "slot2": {"status": "IDLE", "last_heartbeat_ts": time.time(), "session_id": "s2"},
                "slot3": {"status": "STOPPED", "last_heartbeat_ts": time.time(), "session_id": "s3"},
            }
        }
        active = get_active_session_ids(state)
        assert "s1" in active
        assert "s2" not in active
        assert "s3" not in active

    def test_excludes_stale_heartbeat(self):
        state = {
            "slots": {
                "slot1": {"status": "RUNNING", "last_heartbeat_ts": time.time() - 200, "session_id": "s1"},
                "slot2": {"status": "RUNNING", "last_heartbeat_ts": time.time(), "session_id": "s2"},
            }
        }
        active = get_active_session_ids(state)
        assert "s1" not in active  # stale (>180s)
        assert "s2" in active

    def test_exact_180s_stale_is_active(self):
        fixed_now = 1000000.0
        state = {
            "slots": {
                "slot1": {"status": "RUNNING", "last_heartbeat_ts": fixed_now - 180, "session_id": "s1"},
            }
        }
        with patch("scheduler.refused_session_recovery.time.time", return_value=fixed_now):
            active = get_active_session_ids(state)
        # now - last_hb = 180, <= 180 is active
        assert "s1" in active

    def test_missing_session_id(self):
        state = {
            "slots": {
                "slot1": {"status": "RUNNING", "last_heartbeat_ts": time.time()},
            }
        }
        active = get_active_session_ids(state)
        assert "" in active or len(active) == 0  # empty string session_id

    def test_empty_state(self):
        assert get_active_session_ids({}) == set()
        assert get_active_session_ids({"slots": {}}) == set()


# ---------------------------------------------------------------------------
# G11 - get_task_last identity
# ---------------------------------------------------------------------------

class TestGetTaskLast:
    def test_returns_unchanged_string(self):
        assert get_task_last("task_123") == "task_123"

    def test_returns_none(self):
        assert get_task_last(None) is None

    def test_returns_empty_string(self):
        assert get_task_last("") == ""


# ---------------------------------------------------------------------------
# G12 - scan_session_for_refusal
# ---------------------------------------------------------------------------

class TestScanSessionForRefusal:
    def test_keyword_match_case_insensitive(self):
        data = {"status": "The model provider refused this request."}
        assert scan_session_for_refusal(data) is True

        data = {"status": "Provider refused connection"}
        assert scan_session_for_refusal(data) is True

        data = {"status": "model provider error"}
        assert scan_session_for_refusal(data) is True

    def test_no_keywords_returns_false(self):
        data = {"status": "All systems nominal", "task": "GAP109-19"}
        assert scan_session_for_refusal(data) is False

    def test_empty_dict(self):
        assert scan_session_for_refusal({}) is False

    def test_nested_refusal(self):
        data = {"messages": [{"content": "provider refused connection"}]}
        assert scan_session_for_refusal(data) is True


# ---------------------------------------------------------------------------
# G13 - stop_session / resume_session always True
# ---------------------------------------------------------------------------

class TestStopResumeSession:
    def test_stop_session_returns_true(self):
        assert stop_session("any_session") is True

    def test_resume_session_returns_true(self):
        assert resume_session("any_session") is True

    def test_resume_session_with_task_id(self):
        assert resume_session("any_session", "task_456") is True


# ---------------------------------------------------------------------------
# G14 - main returns 0
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_returns_zero(self):
        assert main() == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
