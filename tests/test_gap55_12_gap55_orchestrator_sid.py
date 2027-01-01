#!/usr/bin/env python3
"""Tests for tools/orchestrator_sid.py - SID resolution/fallback logic.

Covers the object-JSON contract (all green):
- get_current_sid: missing file / invalid JSON / blank / non-string -> None;
  current_session_id, then sid, then session_id key; strips surrounding whitespace
- fallbacksession: current wins; otherwise last_known_sid; neither -> None
- safe_sid_operation: SID or the literal "unknown_session"; never None
- check_sid_fallback_health: missing file -> healthy 0/False/True; valid object
  with current SID -> healthy; no SID and no fallback -> degraded 2/False/False;
  invalid JSON -> degraded 2/False/False
- safe_load_scheduler_state: missing / invalid JSON -> {}; valid object -> it
- get_effective_sid == fallbacksession; reset_sid_fallback is a no-op (returns
  None, leaves the state file unchanged)

KNOWN GAPS (xfail, reported not hidden - GAP55-12): valid JSON that is not an
object (list/str/int/bool/null) makes get_current_sid, fallbacksession and
check_sid_fallback_health raise AttributeError ('list' object has no attribute
'.get') although the docstrings promise "never raises / returns None", and
safe_load_scheduler_state returns the non-dict instead of {}. Each gap test
asserts the DOCUMENTED contract and is xfail, so the suite stays green while
the defect is visible and flips to xpassed once the tool is fixed.

DRY only - pure/mocked fixtures, tmp_path state file, no live keys/services.
The hardcoded state path is redirected to tmp_path; /opt/HydrogenBot/scheduler/
scheduler_state.json is never written or read.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/tools/orchestrator_sid.py")
_spec = importlib.util.spec_from_file_location("orchestrator_sid", TOOL_PATH)
osid = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(osid)

REAL_STATE = "/opt/HydrogenBot/scheduler/scheduler_state.json"

NON_OBJECT_JSON = [
    json.dumps([1, 2, 3]),
    json.dumps("hello"),
    json.dumps(123),
    json.dumps(True),
    json.dumps(None),
]


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Redirect the hardcoded state path to tmp_path/state.json.

    Returns a setter: state(None) removes the file (missing); state(str) writes
    raw text; state(obj) writes json.dumps(obj).
    """
    p = tmp_path / "state.json"

    def fake_path(x):
        return p if str(x) == REAL_STATE else pathlib.Path(x)

    monkeypatch.setattr(osid, "Path", fake_path)

    def set_content(content):
        if content is None:
            if p.exists():
                p.unlink()
        elif isinstance(content, str):
            p.write_text(content, encoding="utf-8")
        else:
            p.write_text(json.dumps(content), encoding="utf-8")

    return set_content


# ---------------------------------------------------------------------------
# get_current_sid - object JSON
# ---------------------------------------------------------------------------

def test_get_current_sid_missing_file_returns_none(state):
    state(None)
    assert osid.get_current_sid() is None


def test_get_current_sid_reads_current_session_id(state):
    state({"current_session_id": "abc123"})
    assert osid.get_current_sid() == "abc123"


def test_get_current_sid_falls_back_to_sid_key(state):
    state({"sid": "xyz"})
    assert osid.get_current_sid() == "xyz"


def test_get_current_sid_falls_back_to_session_id_key(state):
    state({"session_id": "qqq"})
    assert osid.get_current_sid() == "qqq"


def test_get_current_sid_prefers_current_session_id(state):
    state({"current_session_id": "cur", "sid": "sid", "session_id": "sess"})
    assert osid.get_current_sid() == "cur"


def test_get_current_sid_strips_whitespace(state):
    state({"current_session_id": "  padded  "})
    assert osid.get_current_sid() == "padded"


@pytest.mark.parametrize("blank", ["", "   ", "\t\n", " \t "])
def test_get_current_sid_blank_string_returns_none(state, blank):
    state({"current_session_id": blank})
    assert osid.get_current_sid() is None


@pytest.mark.parametrize("non_string", [123, 0, True, False, 1.5])
def test_get_current_sid_non_string_returns_none(state, non_string):
    state({"current_session_id": non_string})
    assert osid.get_current_sid() is None


def test_get_current_sid_invalid_json_returns_none(state):
    state("{not json")
    assert osid.get_current_sid() is None


# ---------------------------------------------------------------------------
# fallbacksession
# ---------------------------------------------------------------------------

def test_fallbacksession_current_wins(state):
    state({"current_session_id": "cur", "last_known_sid": "old"})
    assert osid.fallbacksession() == "cur"


def test_fallbacksession_falls_back_to_last_known(state):
    state({"last_known_sid": "old"})
    assert osid.fallbacksession() == "old"


def test_fallbacksession_blank_current_uses_last_known(state):
    state({"current_session_id": "   ", "last_known_sid": "old"})
    assert osid.fallbacksession() == "old"


def test_fallbacksession_neither_returns_none(state):
    state({})
    assert osid.fallbacksession() is None


def test_fallbacksession_invalid_json_returns_none(state):
    state("{bad")
    assert osid.fallbacksession() is None


# ---------------------------------------------------------------------------
# safe_sid_operation
# ---------------------------------------------------------------------------

def test_safe_sid_operation_returns_current(state):
    state({"current_session_id": "cur"})
    assert osid.safe_sid_operation() == "cur"


def test_safe_sid_operation_does_not_consult_last_known(state):
    # safe_sid_operation is current-only: with no current SID it returns the
    # safe default even when last_known_sid exists (fallback-aware accessor
    # is get_effective_sid / fallbacksession, not this one).
    state({"last_known_sid": "old"})
    assert osid.safe_sid_operation() == "unknown_session"


def test_safe_sid_operation_unknown_when_nothing(state):
    state({})
    assert osid.safe_sid_operation() == "unknown_session"


# ---------------------------------------------------------------------------
# check_sid_fallback_health
# ---------------------------------------------------------------------------

def test_health_missing_file_is_healthy(state):
    state(None)
    assert osid.check_sid_fallback_health() == {
        "fallback_errors": 0,
        "current_sid_available": False,
        "fallback_available": True,
        "status": "healthy",
    }


def test_health_with_current_is_healthy(state):
    state({"current_session_id": "cur", "last_known_sid": "old"})
    assert osid.check_sid_fallback_health() == {
        "fallback_errors": 0,
        "current_sid_available": True,
        "fallback_available": True,
        "status": "healthy",
    }


def test_health_current_only_is_healthy(state):
    # fallback_available is True because fallbacksession() returns the current SID
    state({"current_session_id": "cur"})
    assert osid.check_sid_fallback_health() == {
        "fallback_errors": 0,
        "current_sid_available": True,
        "fallback_available": True,
        "status": "healthy",
    }


def test_health_no_sid_no_fallback_is_degraded(state):
    state({})
    assert osid.check_sid_fallback_health() == {
        "fallback_errors": 2,
        "current_sid_available": False,
        "fallback_available": False,
        "status": "degraded",
    }


def test_health_invalid_json_is_degraded(state):
    state("{bad")
    assert osid.check_sid_fallback_health() == {
        "fallback_errors": 2,
        "current_sid_available": False,
        "fallback_available": False,
        "status": "degraded",
    }


# ---------------------------------------------------------------------------
# safe_load_scheduler_state
# ---------------------------------------------------------------------------

def test_safe_load_missing_returns_empty_dict(state):
    state(None)
    assert osid.safe_load_scheduler_state() == {}


def test_safe_load_invalid_json_returns_empty_dict(state):
    state("{bad")
    assert osid.safe_load_scheduler_state() == {}


def test_safe_load_valid_object_returns_it(state):
    state({"current_session_id": "cur", "n": 1})
    assert osid.safe_load_scheduler_state() == {"current_session_id": "cur", "n": 1}


# ---------------------------------------------------------------------------
# reset_sid_fallback / get_effective_sid
# ---------------------------------------------------------------------------

def test_reset_sid_fallback_is_noop(state):
    state({"current_session_id": "cur"})
    assert osid.reset_sid_fallback() is None
    # idempotent: state file unchanged and still readable
    assert osid.get_current_sid() == "cur"
    osid.reset_sid_fallback()
    assert osid.get_current_sid() == "cur"


def test_get_effective_sid_equals_fallbacksession(state):
    state({"last_known_sid": "old"})
    assert osid.get_effective_sid() == osid.fallbacksession() == "old"


def test_get_effective_sid_current(state):
    state({"current_session_id": "cur"})
    assert osid.get_effective_sid() == "cur"


# ---------------------------------------------------------------------------
# KNOWN GAPS - valid JSON that is not an object (xfail, reported not hidden)
# ---------------------------------------------------------------------------

@pytest.mark.xfail(
    reason="GAP55-12: non-object JSON raises AttributeError; docstring promises "
    "never raises / returns None",
    strict=False,
)
@pytest.mark.parametrize("raw", NON_OBJECT_JSON)
def test_get_current_sid_non_object_json_returns_none(state, raw):
    state(raw)
    assert osid.get_current_sid() is None


@pytest.mark.xfail(
    reason="GAP55-12: non-object JSON raises AttributeError in fallbacksession; "
    "docstring promises None",
    strict=False,
)
@pytest.mark.parametrize("raw", NON_OBJECT_JSON)
def test_fallbacksession_non_object_json_returns_none(state, raw):
    state(raw)
    assert osid.fallbacksession() is None


@pytest.mark.xfail(
    reason="GAP55-12: non-object JSON raises AttributeError in "
    "check_sid_fallback_health; docstring promises a dict",
    strict=False,
)
@pytest.mark.parametrize("raw", NON_OBJECT_JSON)
def test_check_sid_fallback_health_non_object_json_returns_dict(state, raw):
    state(raw)
    result = osid.check_sid_fallback_health()
    assert isinstance(result, dict)


@pytest.mark.xfail(
    reason="GAP55-12: safe_load_scheduler_state returns the non-dict for "
    "non-object JSON; docstring promises an empty dict",
    strict=False,
)
@pytest.mark.parametrize("raw", NON_OBJECT_JSON)
def test_safe_load_scheduler_state_non_object_json_returns_empty_dict(state, raw):
    state(raw)
    assert osid.safe_load_scheduler_state() == {}