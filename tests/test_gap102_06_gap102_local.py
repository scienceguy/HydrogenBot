#!/usr/bin/env python3
"""GAP102-06: Unit tests for local.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(get_latest_checkpoint, checkpoint, resume, on_session_start, on_session_end,
heartbeat) plus supporting symbols (_parse_activity, _lapse_minutes,
_default_checkpoint_state, _serialize, _deserialize_payload, _now_iso,
_mp_available, CHECKPOINT_ENTITY, get_cycles_completed, update_interests,
get_interests, get_self_narrative, get_recent_thoughts, get_recent_urls,
ack_event, check_for_tasks, get_peer_awareness, artifact_put, artifact_get,
kg_add, kg_supersede, kg_invalidate, record_webfind, append_narrative_entry)
and module constants.

The module imports agent_identity at module level; both it and subprocess
calls (_mp) are mocked via sys.modules / patch before use.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Mock agent_identity imported at module level ---
ai_mock = MagicMock()
ai_mock.CODING_AGENT = "test-agent-identity"
sys.modules["agent_identity"] = ai_mock

sys.path.insert(0, "/opt/HydrogenBot")

import local as lp  # noqa: E402


# =====================================================================
# Fixture: reset module _STORE between tests
# =====================================================================

@pytest.fixture(autouse=True)
def reset_store():
    lp._STORE.clear()
    yield
    lp._STORE.clear()


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_checkpoint_entity(self):
        assert lp.CHECKPOINT_ENTITY == "agent_continuity_checkpoint"


# =====================================================================
# get_latest_checkpoint (named target)
# =====================================================================

class TestGetLatestCheckpoint:
    def test_defaults(self):
        result = lp.get_latest_checkpoint()
        assert result["cycles_completed"] == 0
        assert result["session_pnl"] == 0.0
        assert result["session_total"] == 0
        assert result["last_activity"] == ""
        assert result["checkpoint_key"] == "active"

    def test_from_store(self):
        lp._STORE_set("_cycles_completed", 5)
        lp._STORE_set("_session_pnl", 12.5)
        lp._STORE_set("_session_total", 3)
        lp._STORE_set("_last_activity", "2026-01-01T00:00:00+00:00")
        lp._STORE_set("_resume_key", "my-key")
        result = lp.get_latest_checkpoint()
        assert result["cycles_completed"] == 5
        assert result["session_pnl"] == 12.5
        assert result["session_total"] == 3
        assert result["last_activity"] == "2026-01-01T00:00:00+00:00"
        assert result["checkpoint_key"] == "my-key"


# =====================================================================
# _STORE_set / _STORE_get (supporting)
# =====================================================================

class TestStoreHelpers:
    def test_set_get(self):
        lp._STORE_set("foo", 42)
        assert lp._STORE_get("foo") == 42
        assert lp._STORE_get("missing", "default") == "default"


# =====================================================================
# _default_checkpoint_state (supporting)
# =====================================================================

class TestDefaultCheckpointState:
    def test_default(self):
        lp._STORE.clear()
        state = lp._default_checkpoint_state()
        assert "last_activity" in state
        assert state["cycles_completed"] == 0
        assert state["session_pnl"] == 0.0
        assert state["session_total"] == 0
        assert state["resume_key"] == "first-session-ever"

    def test_narrative_disabled_by_default(self):
        lp._STORE.clear()
        state = lp._default_checkpoint_state()
        assert "last_topic" not in state
        assert "interests" not in state

    def test_narrative_enabled(self, monkeypatch):
        lp._STORE.clear()
        monkeypatch.setenv("LOCAL_CHECKPOINT_NARRATIVE", "1")
        lp._STORE_set("_last_topic", "topic-x")
        lp._STORE_set("_interests", ["a", "b"])
        lp._STORE_set("_last_url", "http://x")
        lp._STORE_set("_exploration_depth", 3)
        lp._STORE_set("_self_narrative", "narrative")
        lp._STORE_set("_recent_thoughts", ["t1"])
        lp._STORE_set("_recent_urls", ["u1"])
        state = lp._default_checkpoint_state()
        assert state["last_topic"] == "topic-x"
        assert state["interests"] == ["a", "b"]
        assert state["last_url"] == "http://x"
        assert state["exploration_depth"] == 3
        assert state["self_narrative"] == "narrative"
        assert state["recent_thoughts"] == ["t1"]
        assert state["recent_urls"] == ["u1"]


# =====================================================================
# _serialize / _deserialize_payload (supporting)
# =====================================================================

class TestSerializeDeserialize:
    def test_serialize(self):
        assert lp._serialize({"a": 1}) == json.dumps({"a": 1})

    def test_deserialize_valid(self):
        assert lp._deserialize_payload('{"a": 1}') == {"a": 1}

    def test_deserialize_invalid(self):
        assert lp._deserialize_payload("not json") == {}


# =====================================================================
# _now_iso (supporting)
# =====================================================================

class TestNowIso:
    def test_returns_iso_with_tz(self):
        result = lp._now_iso()
        parsed = datetime.fromisoformat(result)
        assert parsed.tzinfo is not None


# =====================================================================
# _parse_activity (supporting)
# =====================================================================

class TestParseActivity:
    def test_none(self):
        assert lp._parse_activity(None) is None

    def test_float_epoch(self):
        ts = datetime.now(timezone.utc).timestamp()
        result = lp._parse_activity(ts)
        assert result is not None
        assert abs((result - datetime.now(timezone.utc)).total_seconds()) < 1.0

    def test_iso_string(self):
        result = lp._parse_activity("2026-01-01T00:00:00+00:00")
        assert result is not None
        assert result.year == 2026

    def test_iso_string_naive(self):
        result = lp._parse_activity("2026-01-01T00:00:00")
        assert result is not None
        assert result.tzinfo is not None

    def test_garbage(self):
        assert lp._parse_activity("not-a-date") is None


# =====================================================================
# _lapse_minutes (supporting)
# =====================================================================

class TestLapseMinutes:
    def test_none(self):
        assert lp._lapse_minutes(None) == 0.0

    def test_garbage(self):
        assert lp._lapse_minutes("garbage") == 0.0

    def test_recent(self):
        ts = datetime.now(timezone.utc).timestamp()
        lapse = lp._lapse_minutes(ts)
        assert 0.0 <= lapse < 0.1

    def test_old(self):
        old = (datetime.now(timezone.utc).timestamp() - 3600)  # 1 hour ago
        lapse = lp._lapse_minutes(old)
        assert 59.0 < lapse < 61.0


# =====================================================================
# checkpoint (named target)
# =====================================================================

class TestCheckpoint:
    def test_default_state_checkpoint(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            state = lp.checkpoint()
        assert "resume_key" in state
        assert state["cycles_completed"] == 0
        assert state["session_pnl"] == 0.0
        # stored in _STORE
        assert lp._STORE_get("_cycles_completed") == 0

    def test_custom_state(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            state = lp.checkpoint(
                {"cycles_completed": 3, "session_pnl": 5.0, "session_total": 2},
                correlation_id="my-corr",
                identity="test-agent",
            )
        assert state["cycles_completed"] == 3
        assert state["session_pnl"] == 5.0
        assert state["session_total"] == 2
        assert lp._STORE_get("_cycles_completed") == 3
        assert lp._STORE_get("_session_pnl") == 5.0

    def test_resume_key_auto_generated(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            state = lp.checkpoint({})
        assert state["resume_key"] != ""
        assert state["resume_key"] is not None

    def test_nonzero_returncode_logs_warning(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=1, stderr=b"error")):
            # should not raise
            lp.checkpoint({"cycles_completed": 1})

    def test_passes_identity_and_body(self):
        captured = {}
        def fake_mp(*args):
            captured["args"] = args
            return MagicMock(returncode=0)
        with patch.object(lp, "_mp", side_effect=fake_mp):
            lp.checkpoint({"cycles_completed": 1}, identity="my-agent")
        args = captured["args"]
        # args[0] is the subcommand list passed to _mp
        assert "--from-agent" in args
        assert "my-agent" in args


# =====================================================================
# resume (named target)
# =====================================================================

class TestResume:
    def test_no_events_returns_none(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout="")):
            assert lp.resume() is None

    def test_nonzero_returncode_returns_none(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=1, stdout="")):
            assert lp.resume() is None

    def test_invalid_json_returns_none(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout="not json")):
            assert lp.resume() is None

    def test_events_no_checkpoint_returns_none(self):
        with patch.object(lp, "_mp", return_value=MagicMock(
            returncode=0, stdout=json.dumps({"events": [{"body": "hello"}]}))):
            assert lp.resume() is None

    def test_resume_from_checkpoint(self):
        state = {"cycles_completed": 2, "session_pnl": 3.5, "resume_key": "rk-1"}
        payload = json.dumps(state)
        body = "CHECKPOINT_ENTITY:" + payload
        events = [{"body": body}]
        with patch.object(lp, "_mp", return_value=MagicMock(
            returncode=0, stdout=json.dumps({"events": events}))):
            result = lp.resume()
        assert result is not None
        assert result["cycles_completed"] == 2
        assert result["session_pnl"] == 3.5
        assert result["resume_key"] == "rk-1"
        # stored in _STORE
        assert lp._STORE_get("_cycles_completed") == 2

    def test_takes_newest_valid_checkpoint(self):
        old_state = {"cycles_completed": 1, "resume_key": "old"}
        new_state = {"cycles_completed": 2, "resume_key": "new"}
        events = [
            {"body": "CHECKPOINT_ENTITY:" + json.dumps(old_state)},
            {"body": "CHECKPOINT_ENTITY:" + json.dumps(new_state)},
        ]
        with patch.object(lp, "_mp", return_value=MagicMock(
            returncode=0, stdout=json.dumps({"events": events}))):
            result = lp.resume()
        assert result["resume_key"] == "new"
        assert result["cycles_completed"] == 2


# =====================================================================
# on_session_start (named target)
# =====================================================================

class TestOnSessionStart:
    def test_first_session_no_checkpoint(self):
        with patch.object(lp, "resume", return_value=None), \
             patch.object(lp, "_post_status"):
            state = lp.on_session_start()
        assert state is not None
        assert state["resume_key"] == "first-session-ever"
        assert lp._STORE_get("_cycles_completed") == 0

    def test_resumes_existing_checkpoint(self):
        prior = {"cycles_completed": 4, "session_pnl": 1.0, "session_total": 3,
                 "resume_key": "prior-key", "last_activity": "now"}
        with patch.object(lp, "resume", return_value=prior), \
             patch.object(lp, "_post_status"):
            state = lp.on_session_start()
        assert state["cycles_completed"] == 4
        assert state["session_total"] == 3
        assert lp._STORE_get("_cycles_completed") == 4

    def test_posts_online_status(self):
        posted = []
        def fake_post(status, extra=None, identity="test-agent-identity"):
            posted.append((status, extra, identity))
        with patch.object(lp, "resume", return_value=None), \
             patch.object(lp, "_post_status", side_effect=fake_post):
            lp.on_session_start()
        assert len(posted) == 1
        assert posted[0][0] == "online"


# =====================================================================
# on_session_end (named target)
# =====================================================================

class TestOnSessionEnd:
    def test_basic(self):
        lp._STORE_set("_session_total", 2)
        lp._STORE_set("_resume_key", "existing-key")
        with patch.object(lp, "checkpoint") as mock_cp:
            lp.on_session_end()
        mock_cp.assert_called_once()
        args, kwargs = mock_cp.call_args
        state = args[0]
        assert state["last_activity"] != ""
        assert state["session_total"] == 3  # 2 + 1
        assert state["resume_key"] == "existing-key"

    def test_no_prior_store(self):
        lp._STORE.clear()
        with patch.object(lp, "checkpoint") as mock_cp:
            lp.on_session_end()
        args, kwargs = mock_cp.call_args
        state = args[0]
        assert state["session_total"] == 1  # 0 + 1


# =====================================================================
# heartbeat (named target)
# =====================================================================

class TestHeartbeat:
    def test_basic(self):
        lp._STORE_set("_cycles_completed", 7)
        posted = []
        def fake_post(status, extra=None, identity="test-agent-identity"):
            posted.append((status, extra))
        with patch.object(lp, "_post_status", side_effect=fake_post):
            lp.heartbeat()
        assert len(posted) == 1
        assert posted[0][0] == "heartbeat"
        assert posted[0][1]["cycles_completed"] == 7


# =====================================================================
# _post_status (supporting)
# =====================================================================

class TestPostStatus:
    def test_nonzero_rc_does_not_raise(self):
        with patch.object(lp, "_mp", return_value=MagicMock(returncode=1, stderr=b"err")):
            lp._post_status("test", {"a": 1})

    def test_body_contains_status_and_agent(self):
        captured = {}
        def fake_mp(*args):
            captured["args"] = args
            return MagicMock(returncode=0)
        with patch.object(lp, "_mp", side_effect=fake_mp):
            lp._post_status("online", {"key": "val"})
        args = captured["args"]
        body = [a for a in args if isinstance(a, str) and "status=online" in a]
        assert len(body) == 1


# =====================================================================
# ack_event (supporting)
# =====================================================================

class TestAckEvent:
    def test_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            assert lp.ack_event("evt-1") is True

    def test_failure(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=1, stderr=b"err")):
            assert lp.ack_event("evt-1") is False

    def test_unavailable(self):
        with patch.object(lp, "_mp_available", return_value=False):
            assert lp.ack_event("evt-1") is False


# =====================================================================
# check_for_tasks (supporting)
# =====================================================================

class TestCheckForTasks:
    def test_unavailable(self):
        with patch.object(lp, "_mp_available", return_value=False):
            assert lp.check_for_tasks() == []

    def test_no_events(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout="")):
            assert lp.check_for_tasks() == []

    def test_events(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(
                 returncode=0, stdout=json.dumps({"events": [{"id": "1"}]}))):
            result = lp.check_for_tasks()
            assert len(result) == 1
            assert result[0]["id"] == "1"

    def test_invalid_json(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout="not json")):
            assert lp.check_for_tasks() == []


# =====================================================================
# get_cycles_completed / update_interests / get_interests (supporting)
# =====================================================================

class TestCyclesInterests:
    def test_get_cycles_default(self):
        assert lp.get_cycles_completed() == 0

    def test_get_cycles_from_store(self):
        lp._STORE_set("_cycles_completed", 9)
        assert lp.get_cycles_completed() == 9

    def test_update_interests_merges(self):
        lp._STORE_set("_interests", ["a"])
        captured = {}
        def fake_cp(state, **kwargs):
            captured["state"] = state
        with patch.object(lp, "checkpoint", side_effect=fake_cp):
            lp.update_interests(["b", "a"])
        # merged = list(set(["a"] + ["b", "a"])) = ["a", "b"]
        assert set(captured["state"]["interests"]) == {"a", "b"}

    def test_get_interests_default(self):
        assert lp.get_interests() == []


# =====================================================================
# get_self_narrative / get_recent_thoughts / get_recent_urls (supporting)
# =====================================================================

class TestNarrativeAccessors:
    def test_defaults(self):
        assert lp.get_self_narrative() == ""
        assert lp.get_recent_thoughts() == []
        assert lp.get_recent_urls() == []

    def test_from_store(self):
        lp._STORE_set("_self_narrative", "story")
        lp._STORE_set("_recent_thoughts", ["t1"])
        lp._STORE_set("_recent_urls", ["u1"])
        assert lp.get_self_narrative() == "story"
        assert lp.get_recent_thoughts() == ["t1"]
        assert lp.get_recent_urls() == ["u1"]


# =====================================================================
# artifact_put / artifact_get (supporting)
# =====================================================================

class TestArtifact:
    def test_put_unavailable(self):
        with patch.object(lp, "_mp_available", return_value=False):
            assert lp.artifact_put("content", "wing", "room") is None

    def test_put_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(
                 returncode=0, stdout=json.dumps({"id": "art-1", "sha256": "abc"}))):
            result = lp.artifact_put("content", "wing", "room")
            assert result == {"id": "art-1", "sha256": "abc"}

    def test_put_bad_output(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout="not json")):
            assert lp.artifact_put("content", "wing", "room") is None

    def test_get_unavailable(self):
        with patch.object(lp, "_mp_available", return_value=False):
            assert lp.artifact_get("art-1") is None

    def test_get_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(
                 returncode=0, stdout=json.dumps({"id": "art-1"}))):
            result = lp.artifact_get("art-1")
            assert result == {"id": "art-1"}


# =====================================================================
# kg_add / kg_supersede / kg_invalidate (supporting)
# =====================================================================

class TestKg:
    def test_add_unavailable(self):
        with patch.object(lp, "_mp_available", return_value=False):
            assert lp.kg_add("e", "r", "t") is False

    def test_add_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            assert lp.kg_add("e", "r", "t") is True

    def test_add_failure(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=1)):
            assert lp.kg_add("e", "r", "t") is False

    def test_supersede_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            assert lp.kg_supersede("e", "r", "t") is True

    def test_invalidate_success(self):
        with patch.object(lp, "_mp_available", return_value=True), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0)):
            assert lp.kg_invalidate("e", "r", "t") is True


# =====================================================================
# get_peer_awareness (supporting)
# =====================================================================

class TestGetPeerAwareness:
    def test_no_checkpoint(self):
        with patch.object(lp, "resume", return_value=None), \
             patch.object(lp, "_mp", return_value=MagicMock(returncode=0, stdout=json.dumps({"events": []}))):
            result = lp.get_peer_awareness()
            assert result["self_status"] == "between_sessions"
            assert result["continuity_active"] is False
            assert result["peers_working"] == []

    def test_with_checkpoint_and_peers(self):
        with patch.object(lp, "resume", return_value={"key": "x"}), \
             patch.object(lp, "_mp", side_effect=[
                 MagicMock(returncode=0, stdout=json.dumps({
                     "events": [{"from_agent": "peer-1", "topic": "trading", "topic": "trading"}]
                 })),
                 MagicMock(returncode=0, stdout=json.dumps({"events": []})),
             ]):
            result = lp.get_peer_awareness()
            assert result["self_status"] == "working"
            assert result["continuity_active"] is True


# =====================================================================
# record_webfind / append_narrative_entry (supporting)
# =====================================================================

class TestNarrativeWrite:
    def test_append_narrative_entry(self, tmp_path):
        lp._CONTINUITY_DIR = str(tmp_path / ".continuity")
        lp.append_narrative_entry("webfind", "topic=x url=y depth=0")
        narrative_file = Path(lp._CONTINUITY_DIR) / "narrative.json"
        assert narrative_file.exists()
        data = json.loads(narrative_file.read_text())
        assert len(data["entries"]) == 1
        assert data["entries"][0]["topic"] == "webfind"
        assert data["last_topic"] == "webfind"

    def test_record_webfind(self, tmp_path):
        lp._CONTINUITY_DIR = str(tmp_path / ".continuity")
        lp.record_webfind("topic-x", "http://x", depth=2)
        narrative_file = Path(lp._CONTINUITY_DIR) / "narrative.json"
        data = json.loads(narrative_file.read_text())
        assert data["entries"][0]["text"] == "topic=topic-x url=http://x depth=2"
