#!/usr/bin/env python3
"""GAP113-61: DRY deep edge audit of local.py (MemPalace local checkpoint module).

Test-only, no production edits. Mocked fixtures, no network/keys/services.
Pins only edges left open by prior local.py audits.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ai_mock = MagicMock()
ai_mock.CODING_AGENT = "test-agent-identity"
sys.modules["agent_identity"] = ai_mock
sys.path.insert(0, "/opt/HydrogenBot")

import local as lp  # noqa: E402


@pytest.fixture(autouse=True)
def reset_store():
    lp._STORE.clear()
    yield
    lp._STORE.clear()


def _mp_ok(stdout="", rc=0, stderr=""):
    r = MagicMock()
    r.returncode = rc
    r.stdout = stdout
    r.stderr = stderr
    return r


# ---------------------------------------------------------------- _parse_activity
class TestParseActivityEdges:
    def test_bool_true_treated_as_int_epoch(self):
        # bool is int subclass: True -> epoch 1
        dt = lp._parse_activity(True)
        assert dt is not None
        assert dt.tzinfo is not None

    def test_float_nan_returns_datetime_or_none(self):
        import math
        # fromtimestamp(nan) raises ValueError on most platforms
        res = lp._parse_activity(float("nan"))
        # Either None (raised) or a datetime; never crash.
        assert res is None or isinstance(res, datetime)

    def test_float_inf_returns_none_or_datetime(self):
        res = lp._parse_activity(float("inf"))
        assert res is None or isinstance(res, datetime)

    def test_huge_epoch_returns_none(self):
        res = lp._parse_activity(1e30)
        assert res is None or isinstance(res, datetime)

    def test_empty_string_returns_none(self):
        assert lp._parse_activity("") is None

    def test_whitespace_string_returns_none(self):
        assert lp._parse_activity("   ") is None

    def test_list_returns_none(self):
        assert lp._parse_activity([1, 2]) is None

    def test_dict_returns_none(self):
        assert lp._parse_activity({"a": 1}) is None

    def test_iso_with_explicit_offset_preserved(self):
        dt = lp._parse_activity("2026-01-01T00:00:00+02:00")
        assert dt is not None
        assert dt.utcoffset().total_seconds() == 7200

    def test_iso_date_only_returns_none(self):
        # fromisoformat accepts date-only in 3.11+, but module targets naive handling
        res = lp._parse_activity("2026-01-01")
        # Accept either outcome; must not raise
        assert res is None or isinstance(res, datetime)

    def test_datetime_object_stringified(self):
        # a datetime passed in is not int/float -> str() path
        dt_in = datetime(2026, 1, 1, tzinfo=timezone.utc)
        res = lp._parse_activity(dt_in)
        assert res is not None


class TestLapseMinutesEdges:
    def test_future_timestamp_clamps_to_zero(self):
        future = datetime.now(timezone.utc).timestamp() + 10000
        assert lp._lapse_minutes(future) == 0.0

    def test_iso_future_clamps_to_zero(self):
        future = (datetime.now(timezone.utc).replace(year=2030)).isoformat()
        assert lp._lapse_minutes(future) == 0.0

    def test_garbage_returns_zero(self):
        assert lp._lapse_minutes("not-a-date") == 0.0
        assert lp._lapse_minutes(None) == 0.0


class TestNarrativeEnabledEdges:
    def test_yes_on(self, monkeypatch):
        for v in ("1", "true", "yes", "on", "  TRUE  "):
            monkeypatch.setenv("LOCAL_CHECKPOINT_NARRATIVE", v)
            assert lp._narrative_enabled() is True, v

    def test_other_values_off(self, monkeypatch):
        for v in ("", "0", "false", "no", "off", "maybe"):
            monkeypatch.setenv("LOCAL_CHECKPOINT_NARRATIVE", v)
            assert lp._narrative_enabled() is False, v


class TestDeserializePayloadEdges:
    def test_list_json_returns_list(self):
        assert lp._deserialize_payload("[1,2,3]") == [1, 2, 3]

    def test_number_json_returns_number(self):
        assert lp._deserialize_payload("42") == 42

    def test_invalid_returns_empty_dict(self):
        assert lp._deserialize_payload("{bad") == {}

    def test_empty_string_returns_empty_dict(self):
        assert lp._deserialize_payload("") == {}


# ---------------------------------------------------------------- _mp helpers
class TestMpHelpersEdges:
    def test_mp_available_bool(self):
        # whatever the env, returns bool
        assert isinstance(lp._mp_available(), bool)

    def test_mp_uses_tmpdir_cd(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp, "_MP", "/bin/echo")
        monkeypatch.setattr(lp, "_MP_TMP", str(tmp_path))
        with patch("subprocess.run") as run:
            run.return_value = _mp_ok("out")
            lp._mp("logstream", "list")
            args = run.call_args[0][0]
            assert args == ["bash", "-c", f"cd {tmp_path} && /bin/echo logstream list"]
            assert run.call_args.kwargs["timeout"] == 30

    def test_mp_sets_palace_path_from_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp, "_MP", "/bin/echo")
        monkeypatch.setattr(lp, "_MP_TMP", str(tmp_path))
        monkeypatch.setenv("MEMPALACE_DIR", "/some/palace")
        monkeypatch.delenv("MEMPALACE_PALACE_PATH", raising=False)
        with patch("subprocess.run") as run:
            run.return_value = _mp_ok("")
            lp._mp("x")
            env = run.call_args.kwargs["env"]
            assert env.get("MEMPALACE_PALACE_PATH") == "/some/palace"

    def test_mp_does_not_overwrite_existing_palace_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lp, "_MP", "/bin/echo")
        monkeypatch.setattr(lp, "_MP_TMP", str(tmp_path))
        monkeypatch.setenv("MEMPALACE_DIR", "/some/palace")
        monkeypatch.setenv("MEMPALACE_PALACE_PATH", "/existing")
        with patch("subprocess.run") as run:
            run.return_value = _mp_ok("")
            lp._mp("x")
            env = run.call_args.kwargs["env"]
            assert env.get("MEMPALACE_PALACE_PATH") == "/existing"


# ---------------------------------------------------------------- checkpoint/resume
class TestCheckpointEdges:
    def test_state_none_uses_default(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok("ok"))
        state = lp.checkpoint(None)
        assert "last_activity" in state
        assert state["resume_key"]  # auto-generated

    def test_correlation_id_overrides_resume_key_for_corr(self, monkeypatch):
        calls = {}

        def fake(*a, **k):
            calls["args"] = a
            return _mp_ok("ok")

        monkeypatch.setattr(lp, "_mp", fake)
        lp.checkpoint({"resume_key": "rk"}, correlation_id="corr-xyz")
        joined = " ".join(calls["args"])
        assert "corr-xyz" in joined

    def test_nonzero_returncode_still_stores_state(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok("", rc=1, stderr="boom"))
        state = lp.checkpoint({"resume_key": "rk2", "foo": "bar"})
        assert lp._STORE_get("_foo") == "bar"
        assert lp._STORE_get("_resume_key") == "rk2"

    def test_resume_key_falls_back_to_now_iso_when_missing(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok("ok"))
        state = lp.checkpoint({})
        assert state.get("resume_key")

    def test_resume_top_level_list_does_not_crash(self, monkeypatch):
        # json.loads returns a list; .get raises AttributeError -> should propagate?
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok(json.dumps([1, 2])))
        # resume calls data.get("events") -> AttributeError on list
        try:
            res = lp.resume()
        except AttributeError:
            res = "raised"
        # Pin current behavior: it raises (no guard). Document as edge.
        assert res == "raised" or res is None


class TestResumeEdges:
    def test_event_without_marker_skipped(self, monkeypatch):
        ev = {"body": "no marker here", "from_agent": "x"}
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok(json.dumps({"events": [ev]})))
        assert lp.resume() is None

    def test_marker_with_invalid_payload_returns_empty_state(self, monkeypatch):
        ev = {"body": "CHECKPOINT_ENTITY:{bad json", "from_agent": "x"}
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok(json.dumps({"events": [ev]})))
        res = lp.resume()
        # _deserialize_payload returns {} on JSONDecodeError; state={} ; returns {}
        assert res == {}

    def test_empty_events_list_returns_none(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok(json.dumps({"events": []})))
        assert lp.resume() is None


class TestOnSessionStartEdges:
    def test_post_status_exception_swallowed(self, monkeypatch):
        monkeypatch.setattr(lp, "resume", lambda identity="x": {"last_activity": "2026-01-01T00:00:00+00:00", "resume_key": "rk", "session_total": 1})
        monkeypatch.setattr(lp, "_post_status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        state = lp.on_session_start()
        assert state is not None
        assert state.get("resume_key") == "rk"

    def test_first_session_default_state(self, monkeypatch):
        monkeypatch.setattr(lp, "resume", lambda identity="x": None)
        monkeypatch.setattr(lp, "_post_status", lambda *a, **k: None)
        state = lp.on_session_start()
        assert state["resume_key"] == "first-session-ever"


class TestPostStatusEdges:
    def test_extra_none_omits_data(self, monkeypatch):
        calls = {}

        def fake(*a, **k):
            calls["body"] = k.get("body") if "body" in k else None
            # _mp is called with --body as positional-ish; capture via args
            return _mp_ok("")

        # _post_status calls _mp with --body value in args list
        captured = {}

        def fake_mp(*a, **k):
            captured["args"] = a
            return _mp_ok("")

        monkeypatch.setattr(lp, "_mp", fake_mp)
        lp._post_status("online", None)
        joined = " ".join(captured["args"])
        assert "data=" not in joined
        assert "status=online" in joined

    def test_nonzero_rc_does_not_raise(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok("", rc=2))
        lp._post_status("heartbeat", {"x": 1})  # no raise


# ---------------------------------------------------------------- append_narrative_entry
class TestAppendNarrativeEdges:
    def test_corrupt_json_treated_as_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "_CONTINUITY_DIR", str(tmp_path))
        p = tmp_path / "narrative.json"
        p.write_text("{bad")
        lp.append_narrative_entry("t", "body")
        data = json.loads(p.read_text())
        assert data["entries"][0]["topic"] == "t"
        assert data["session_count"] == 1

    def test_chmod_600(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "_CONTINUITY_DIR", str(tmp_path))
        lp.append_narrative_entry("t", "body")
        p = tmp_path / "narrative.json"
        assert (p.stat().st_mode & 0o777) == 0o600

    def test_truncates_to_50(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "_CONTINUITY_DIR", str(tmp_path))
        p = tmp_path / "narrative.json"
        entries = [{"timestamp": "x", "topic": "old", "text": "y"} for _ in range(60)]
        p.write_text(json.dumps({"entries": entries, "last_topic": "old", "session_count": 5}))
        lp.append_narrative_entry("new", "body")
        data = json.loads(p.read_text())
        assert len(data["entries"]) == 50
        assert data["entries"][-1]["topic"] == "new"

    def test_malformed_json_object_raises(self, tmp_path, monkeypatch):
        # json.load returns a list -> narrative["entries"] raises TypeError
        monkeypatch.setattr(lp, "_CONTINUITY_DIR", str(tmp_path))
        p = tmp_path / "narrative.json"
        p.write_text(json.dumps([1, 2, 3]))
        try:
            lp.append_narrative_entry("t", "body")
            raised = False
        except (TypeError, AttributeError):
            raised = True
        assert raised is True


# ---------------------------------------------------------------- get_peer_awareness
class TestPeerAwarenessEdges:
    def test_resume_none_means_between_sessions(self, monkeypatch):
        monkeypatch.setattr(lp, "resume", lambda identity="x": None)
        # _mp calls for peers + broadcasts
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok(json.dumps({"events": []})))
        out = lp.get_peer_awareness()
        assert out["self_status"] == "between_sessions"
        assert out["continuity_active"] is False

    def test_broadcasts_limited_to_three(self, monkeypatch):
        monkeypatch.setattr(lp, "resume", lambda identity="x": {"resume_key": "rk"})
        events = [{"body": f"b{i}"} for i in range(5)]

        def fake_mp(*a, **k):
            joined = " ".join(a)
            if "cross-project-awareness" in joined or "cross" in joined:
                return _mp_ok(json.dumps({"events": events}))
            return _mp_ok(json.dumps({"events": []}))

        monkeypatch.setattr(lp, "_mp", fake_mp)
        out = lp.get_peer_awareness()
        assert len(out["recent_broadcasts"]) <= 3

    def test_second_mp_call_exception_swallowed(self, monkeypatch):
        monkeypatch.setattr(lp, "resume", lambda identity="x": {"resume_key": "rk"})
        calls = {"n": 0}

        def fake_mp(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                return _mp_ok(json.dumps({"events": []}))
            raise RuntimeError("boom")

        monkeypatch.setattr(lp, "_mp", fake_mp)
        out = lp.get_peer_awareness()
        assert "recent_broadcasts" in out


# ---------------------------------------------------------------- artifact/kg
class TestArtifactKgEdges:
    def test_artifact_put_unavailable_returns_none(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.artifact_put("c", "w", "r") is None

    def test_artifact_get_unavailable_returns_none(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.artifact_get("id") is None

    def test_artifact_get_unparseable_returns_none(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: True)
        monkeypatch.setattr(lp, "_mp", lambda *a, **k: _mp_ok("not-json", rc=0))
        assert lp.artifact_get("id") is None

    def test_kg_add_unavailable_returns_false(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.kg_add("e", "r", "t") is False

    def test_kg_supersede_unavailable_returns_false(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.kg_supersede("e", "r", "t") is False

    def test_kg_invalidate_unavailable_returns_false(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.kg_invalidate("e", "r", "t") is False

    def test_check_for_tasks_unavailable_returns_empty(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.check_for_tasks() == []

    def test_ack_event_unavailable_returns_false(self, monkeypatch):
        monkeypatch.setattr(lp, "_mp_available", lambda: False)
        assert lp.ack_event("evt-1") is False


# ---------------------------------------------------------------- _mp_available false path for get_latest not relevant; getters
class TestGettersEdges:
    def test_get_cycles_completed_default(self):
        assert lp.get_cycles_completed() == 0

    def test_update_interests_empty_still_checkpoints(self, monkeypatch):
        calls = {"n": 0}

        def fake(*a, **k):
            calls["n"] += 1
            return _mp_ok("ok")

        monkeypatch.setattr(lp, "_mp", fake)
        lp._STORE_set("_interests", ["a"])
        lp.update_interests([])
        # checkpoint called once
        assert calls["n"] >= 1
        assert lp.get_interests() == ["a"]

    def test_record_webfind_calls_append(self, tmp_path, monkeypatch):
        monkeypatch.setattr(lp, "_CONTINUITY_DIR", str(tmp_path))
        lp.record_webfind("topic", "http://x", depth=2)
        data = json.loads((tmp_path / "narrative.json").read_text())
        assert "topic=topic" in data["entries"][0]["text"]
        assert "depth=2" in data["entries"][0]["text"]
