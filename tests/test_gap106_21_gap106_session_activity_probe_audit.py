#!/usr/bin/env python3
"""GAP106-21 edge audit: tools/session_activity_probe.py.

Existing coverage this pass builds on (all green):
  GAP57-05 (50 tests): GREEKS list/threshold, _is_greek_session basics,
    _extract_session_meta (defaults, ms->s, error/lastError, refused detection,
    non-refused errors), classify_session (refused/busy/api/recent/exactly-30s/
    negative/zero/no-update, non-mutation), probe_sessions (empty input, greek
    filter/counts, integrated classifications, active-map key/falsy scalar/non-
    dict, updated_age rounding/None, per-fetch errors, counts sum, epoch/timestamp,
    input order), _http_request (json/timeout/empty body/HTTP error/generic wrap/
    auth header present+absent), _get_active_sessions/_get_all_sessions unwrapping,
    _auth_header (none/env/service.json fallback/invalid json ignored).
  GAP37-10, GAP38-02, test_oak_activity_detection: overlapping classify/meta basics.

Gaps this pass FILLS (each pins current behaviour; where there is no validation
the test records the gap rather than pretending it is safe):

  G1 _is_greek_session requires the exact literal " [" separator: a double space
     or tab between the Greek name and "[" does NOT match (and an empty suffix
     "alpha [" does match).
  G2 string timestamps are not coerced: _extract returns the string and
     classify_session then raises TypeError on the > 0 comparison.
  G3 bool timestamps pass the int check (bool is int): updated_ts=True is used
     as 1 and the session classifies idle.
  G4 a non-dict "time" value (e.g. a string) raises AttributeError in
     _extract_session_meta instead of defaulting.
  G5 a string busy value ("false") is truthy -> bool() makes the session
     actively_working; there is no strict bool coercion.
  G6 only the spaced "rate limit" is refused: a hyphenated "rate-limit" error
     is NOT refused (contrast the spaced form, which is).
  G7 a future updated_ts (negative age) classifies actively_working.
  G8 classify_session on a meta missing "refused" raises KeyError (no .get).
  G9 probe_sessions does not dedupe: duplicate session ids both appear and are
     counted twice, in input order.
  G10 a Greek session with an empty id is still included with session_id "".
  G11 _http_request wraps a malformed JSON body in RuntimeError (generic handler).
  G12 main() prints the probe summary as valid JSON (json.loads round-trips) and
     returns normally (exit 0 path); no catch/exit-code logic.

Pure/mocked fixtures, no live network/keys/services, ASCII only, no production
edits. Characterization tests for known gaps: if a future change adds validation
or dedupe, update the affected test to the safe behavior rather than deleting it.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "session_activity_probe.py"
spec = importlib.util.spec_from_file_location("session_activity_probe_gap106_21", TOOL)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def _sess(sid, title, updated, busy=False, status="idle", error=""):
    return {
        "id": sid,
        "title": title,
        "busy": busy,
        "status": status,
        "time": {"updated": updated, "created": 0},
        "error": error,
    }


def _meta(**over):
    base = {
        "id": "s1",
        "title": "alpha [x]",
        "busy": False,
        "status": "idle",
        "time": {"updated": time.time() - 5, "created": 0},
        "error": "",
    }
    base.update(over)
    return base


# --- G1: greek separator literal boundary -------------------------------------

def test_greek_single_space_and_empty_suffix_match():
    assert probe._is_greek_session({"title": "alpha [x]"}) is True
    assert probe._is_greek_session({"title": "alpha ["}) is True


@pytest.mark.parametrize("separator", ["  ", "\t", "  "])
def test_greek_double_space_or_tab_separator_does_not_match(separator):
    # The literal is "<greek> [" so two spaces or a tab breaks the prefix.
    assert probe._is_greek_session({"title": "alpha" + separator + "[x]"}) is False


# --- G2/G3: timestamp types ---------------------------------------------------

def test_string_timestamp_not_coerced_and_classify_raises():
    """Gap: a string updated_ts is passed through uncoerced and classify then
    raises TypeError on the > 0 comparison (no numeric coercion)."""
    meta = probe._extract_session_meta(
        _meta(time={"updated": "1700000000", "created": 0})
    )
    assert meta["updated_ts"] == "1700000000"
    with pytest.raises(TypeError):
        probe.classify_session(meta, False)


def test_bool_timestamp_true_is_treated_as_one_and_idle():
    """Gap: bool passes the isinstance(int) check, so updated_ts=True becomes 1
    and the session is idle (huge age) instead of being rejected/validated."""
    meta = probe._extract_session_meta(_meta(time={"updated": True, "created": 0}))
    assert meta["updated_ts"] is True
    assert probe.classify_session(meta, False) == "idle"


# --- G4: non-dict time --------------------------------------------------------

def test_non_dict_time_raises_attribute_error():
    """Gap: time="notadict" is truthy and .get is called on it -> AttributeError;
    there is no mapping guard."""
    with pytest.raises(AttributeError):
        probe._extract_session_meta(_meta(time="notadict"))


# --- G5/G6: busy and refused string handling -----------------------------------

def test_string_busy_is_truthy_active():
    """Gap: busy="false" is a non-empty string, bool() is True, so the session
    is actively_working; there is no strict bool coercion."""
    meta = probe._extract_session_meta(
        _meta(busy="false", time={"updated": time.time() - 100000, "created": 0})
    )
    assert meta["busy"] is True
    assert probe.classify_session(meta, False) == "actively_working"


def test_hyphenated_rate_limit_not_refused_but_spaced_is():
    """Gap: refused detection matches the spaced 'rate limit' but not the
    hyphenated 'rate-limit', so an HTTP 429 rate-limit error is not refused."""
    hyphen = probe._extract_session_meta(
        _meta(error="HTTP 429 rate-limit exceeded")
    )
    spaced = probe._extract_session_meta(
        _meta(error="HTTP 429 rate limit exceeded")
    )
    assert hyphen["refused"] is False
    assert spaced["refused"] is True


# --- G7/G8: classify boundaries and missing keys ------------------------------

def test_future_updated_timestamp_is_active():
    """Gap: a future updated_ts yields a negative age, which is < 30s, so the
    session is actively_working (no future-timestamp rejection)."""
    meta = probe._extract_session_meta(
        _meta(time={"updated": time.time() + 100000, "created": 0})
    )
    assert probe.classify_session(meta, False) == "actively_working"


def test_classify_missing_refused_key_raises_key_error():
    """Gap: classify_session indexes meta['refused'] directly, so a minimal meta
    without that key raises KeyError instead of defaulting."""
    with pytest.raises(KeyError):
        probe.classify_session({"busy": False, "updated_ts": 0}, False)


# --- G9/G10: probe duplicates and empty ids -----------------------------------

def test_probe_duplicate_ids_both_listed_and_counted(monkeypatch):
    """Gap: probe_sessions does not dedupe; two sessions with the same id both
    appear in results and are counted twice, in input order."""
    s1 = _sess("s1", "alpha [one]", time.time() - 5)
    s2 = _sess("s1", "beta [two]", time.time() - 5)
    monkeypatch.setattr(probe, "_get_active_sessions", lambda: {})
    monkeypatch.setattr(probe, "_get_all_sessions", lambda: [s1, s2])

    summary = probe.probe_sessions()

    assert summary["greek_sessions"] == 2
    assert [r["session_id"] for r in summary["sessions"]] == ["s1", "s1"]
    assert summary["actively_working"] == 2
    assert summary["idle"] == 0


def test_probe_greek_session_with_empty_id_is_included(monkeypatch):
    """Gap: an empty session id is not filtered; the Greek-titled session is
    included with session_id ''."""
    s = _sess("", "gamma [empty]", time.time() - 5)
    monkeypatch.setattr(probe, "_get_active_sessions", lambda: {})
    monkeypatch.setattr(probe, "_get_all_sessions", lambda: [s])

    summary = probe.probe_sessions()

    assert summary["greek_sessions"] == 1
    assert summary["sessions"][0]["session_id"] == ""
    assert summary["sessions"][0]["classification"] == "actively_working"


# --- G11: malformed JSON through _http_request --------------------------------

def test_http_request_malformed_json_raises_runtime_error(monkeypatch):
    """Gap: a non-JSON body is wrapped by the generic handler into RuntimeError;
    there is no JSON-specific message/exit path."""
    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"not json"

    monkeypatch.setattr(probe.urllib.request, "urlopen", lambda *a, **k: _FakeResp())
    with pytest.raises(RuntimeError, match="GET /api/session/active failed"):
        probe._http_request("GET", "/api/session/active")


# --- G12: main() prints valid JSON and returns --------------------------------

def test_main_prints_valid_json_and_returns(monkeypatch, capsys):
    """Gap/behavior: main() serializes the probe summary with default=str and
    returns normally (exit 0); there is no explicit exit-code or catch logic."""
    sentinel = {"probe_epoch": 1.0, "sessions": [], "actively_working": 0}
    monkeypatch.setattr(probe, "probe_sessions", lambda: sentinel)

    assert probe.main() is None
    out = capsys.readouterr().out
    assert json.loads(out) == sentinel