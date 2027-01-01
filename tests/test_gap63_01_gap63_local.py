#!/usr/bin/env python3
"""GAP63-01: local.py - agent continuity / self-model helpers (DRY-only).

Pure/mocked fixtures: no real mempalace CLI, no network, no keys. The six
public symbols the task names are exercised via their real code paths with the
injected seams (_STORE, _mp, _mp_available, _default_checkpoint_state,
checkpoint, _now_iso) replaced.

Covers:
  * get_self_narrative / get_recent_thoughts / get_recent_urls / get_cycles_completed
    defaults and set values (read the module _STORE)
  * on_session_end: increments _session_total, propagates _resume_key, stamps
    last_activity, forwards identity to checkpoint; default resume_key when
    absent; and the real-checkpoint integration that writes _STORE back
  * check_for_tasks: returns events on success, [] on CLI-unavailable / RC!=0 /
    empty stdout / invalid JSON / missing "events" key; asserts the logstream
    args (stream, room, type, to-agent, status, limit)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local  # noqa: E402


class _FakeProc:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def store(monkeypatch):
    """Fresh module _STORE per test (getters read the module global)."""
    monkeypatch.setattr(local, "_STORE", {})
    return local._STORE


# --- the four pure getters --------------------------------------------------

def test_get_self_narrative_default_and_value(store):
    assert local.get_self_narrative() == ""
    store["_self_narrative"] = "I am a careful agent."
    assert local.get_self_narrative() == "I am a careful agent."


def test_get_recent_thoughts_default_and_value(store):
    assert local.get_recent_thoughts() == []
    thoughts = [{"t": "a"}, {"t": "b"}]
    store["_recent_thoughts"] = thoughts
    assert local.get_recent_thoughts() == thoughts


def test_get_recent_urls_default_and_value(store):
    assert local.get_recent_urls() == []
    urls = ["https://example.com/a", "https://example.com/b"]
    store["_recent_urls"] = urls
    assert local.get_recent_urls() == urls


def test_get_cycles_completed_default_and_value(store):
    assert local.get_cycles_completed() == 0
    store["_cycles_completed"] = 7
    assert local.get_cycles_completed() == 7


# --- on_session_end ---------------------------------------------------------

def _capture_checkpoint(monkeypatch):
    """Replace checkpoint with a recorder; return the captured-state list."""
    captured = []

    def fake_checkpoint(state=None, correlation_id=None, identity=None):
        captured.append({"state": state, "correlation_id": correlation_id,
                         "identity": identity})
        return state

    monkeypatch.setattr(local, "checkpoint", fake_checkpoint)
    return captured


def test_on_session_end_increments_total_and_propagates_key(monkeypatch):
    monkeypatch.setattr(local, "_default_checkpoint_state",
                        lambda: {"last_activity": "old", "cycles_completed": 0,
                                 "session_pnl": 0.0, "session_total": 0,
                                 "resume_key": "ignored-by-on_session_end"})
    monkeypatch.setattr(local, "_STORE", {"_session_total": 4, "_resume_key": "rk-1"})
    monkeypatch.setattr(local, "_now_iso", lambda: "2027-01-01T00:00:00+00:00")
    captured = _capture_checkpoint(monkeypatch)

    local.on_session_end(identity="test-agent")

    assert len(captured) == 1
    st = captured[0]["state"]
    assert st["session_total"] == 5          # 4 + 1
    assert st["resume_key"] == "rk-1"        # propagated from _STORE
    assert st["last_activity"] == "2027-01-01T00:00:00+00:00"
    assert captured[0]["identity"] == "test-agent"


def test_on_session_end_defaults_when_store_empty(monkeypatch):
    monkeypatch.setattr(local, "_default_checkpoint_state",
                        lambda: {"cycles_completed": 0, "session_pnl": 0.0})
    monkeypatch.setattr(local, "_STORE", {})
    monkeypatch.setattr(local, "_now_iso", lambda: "T")
    captured = _capture_checkpoint(monkeypatch)

    local.on_session_end()

    st = captured[0]["state"]
    assert st["session_total"] == 1          # 0 + 1
    assert st["resume_key"] == "unknown"     # default when _resume_key absent
    assert captured[0]["identity"] == local.AGENT_IDENTITY


def test_on_session_end_writes_back_through_real_checkpoint(monkeypatch, store):
    """Real checkpoint path: on_session_end persists to _STORE and posts once."""
    monkeypatch.setattr(local, "_default_checkpoint_state",
                        lambda: {"cycles_completed": 0, "session_pnl": 0.0})
    calls = []

    def fake_mp(*args, **kwargs):
        calls.append(args)
        return _FakeProc(rc=0, stdout="")

    monkeypatch.setattr(local, "_mp_available", lambda: True)
    monkeypatch.setattr(local, "_mp", fake_mp)

    local.on_session_end()

    # checkpoint writes "_"+key for each state field
    assert store["_session_total"] == 1
    assert "_last_activity" in store
    assert store["_resume_key"] == "unknown"
    # exactly one logstream append (the checkpoint), status type, continuity room
    assert len(calls) == 1
    assert "--room" in calls[0] and "continuity" in calls[0]
    assert "--type" in calls[0] and "status" in calls[0]


# --- check_for_tasks -------------------------------------------------------

def _check_mp(monkeypatch, *, available=True, rc=0, stdout="", stderr=""):
    """Fake _mp_available/_mp; return the recorded argv list."""
    calls = []

    def fake_mp(*args, **kwargs):
        calls.append(args)
        return _FakeProc(rc=rc, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(local, "_mp_available", lambda: available)
    monkeypatch.setattr(local, "_mp", fake_mp)
    return calls


def test_check_for_tasks_returns_events(monkeypatch):
    events = [{"id": "e1", "type": "task.request"},
              {"id": "e2", "type": "task.request"}]
    calls = _check_mp(monkeypatch, available=True, rc=0,
                     stdout=json.dumps({"events": events}))
    assert local.check_for_tasks() == events
    # contract: correct stream/room/type/to-agent/status/limit
    argv = calls[0]
    assert "--stream" in argv and "project/kalshi_deepbot" in argv
    assert "--room" in argv and "delegation" in argv
    assert "--type" in argv and "task.request" in argv
    assert "--to-agent" in argv and local.AGENT_IDENTITY in argv
    assert "--status" in argv and "open" in argv
    assert "--limit" in argv and "10" in argv
    assert "--json" in argv


def test_check_for_tasks_cli_unavailable_returns_empty_without_calling(monkeypatch):
    calls = _check_mp(monkeypatch, available=False)
    assert local.check_for_tasks() == []
    assert calls == []  # _mp never invoked


def test_check_for_tasks_cli_failure_returns_empty(monkeypatch):
    _check_mp(monkeypatch, available=True, rc=1, stdout="", stderr="boom")
    assert local.check_for_tasks() == []


def test_check_for_tasks_empty_stdout_returns_empty(monkeypatch):
    _check_mp(monkeypatch, available=True, rc=0, stdout="")
    assert local.check_for_tasks() == []


def test_check_for_tasks_invalid_json_returns_empty(monkeypatch):
    _check_mp(monkeypatch, available=True, rc=0, stdout="not json {")
    assert local.check_for_tasks() == []


def test_check_for_tasks_missing_events_key_returns_empty(monkeypatch):
    _check_mp(monkeypatch, available=True, rc=0, stdout=json.dumps({"other": 1}))
    assert local.check_for_tasks() == []


def test_check_for_tasks_empty_events_list_returns_empty(monkeypatch):
    _check_mp(monkeypatch, available=True, rc=0, stdout=json.dumps({"events": []}))
    assert local.check_for_tasks() == []