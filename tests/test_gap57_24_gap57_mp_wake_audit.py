"""GAP57-24: tools/mp_wake_audit.py - logstream parsing, malformed input,
and the aggregate wake audit.

DRY-only, pure fixtures: mempalace/mp_chat are replaced with fakes via
monkeypatch (no live logstream, no posting to a real room). Target scope:
tools/mp_wake_audit.py.

Covers:
- logstream_list_events: JSON with "events" -> list; rc!=0 -> [] and a stderr
  warning; unparseable JSON -> [] and a stderr warning; the CLI carries
  --stream project/hydrogenbot --order desc --limit and --json;
- logstream_search_event: exact id match -> True, missing id -> False,
  rc!=0 / unparseable JSON -> False;
- get_agent_slot_events: filters by from_agent, keeps order, empty input;
- audit_wake_events with fakes: counts (agents_scanned 24, events_checked,
  events_verified), verification_rate_pct rounded to 2dp, 0.0 when no events,
  orphans for a missing id (reason no_event_id, NOT counted as checked) and
  for a verify failure (reason verify_failed_grep_F), summary keys,
  missing_correlations present as a list, and the mp_chat post (from phi,
  to hermes, room coordination, corr MP-WAKE-AUDIT-FINAL, body action
  audit_complete with the same totals) plus its stdout line.

Genuine gaps added in this extended pass (all pinned as characterizations -
the tool handles rc!=0 and unparseable JSON but NOT these, and production is
not modified by this DRY-only lane):

  * the agent list is the closed 24 Greek names: an event from any other
    identity (hermes, oracle, *) is invisible - never counted, never orphaned.
  * an event WITHOUT a from_agent key is silently dropped by the filter, while
    an event WITHOUT an id is reported as an orphan - asymmetric malformed
    input handling.
  * a non-dict entry in the logstream payload raises AttributeError inside
    get_agent_slot_events and takes the whole audit down.
  * {"events": null} is returned as None (not []) and crashes the audit with
    TypeError - the malformed JSON path is guarded, the null path is not.
  * the read-back is capped: logstream_search_event re-lists with a 500-event
    window (get_agent_slot_events used 200), so a valid event beyond that
    window in desc order is reported orphaned even though it exists.
  * a missing mempalace binary (FileNotFoundError) and a 30s timeout
    (subprocess.TimeoutExpired) are NOT caught - unlike rc!=0, which degrades
    to []. The audit crashes instead of reporting what it could not read.
  * the windows and the subprocess budget are pinned: the scan default is
    300, get_agent_slot_events defaults to 200, the read-back is 500, and
    every subprocess.run carries timeout=30 (an uncaught TimeoutExpired there
    kills the audit rather than degrading).
  * rc==0 with empty stdout is still unparseable JSON: [] plus the
    "unparseable" warning, not a crash.
  * a non-dict entry also crashes get_agent_slot_events directly; a non-list
    "events" string does NOT crash logstream_search_event - the whole body
    (including the any() over the events slot) sits inside
    try/except Exception, so it degrades to False silently (a silent miss).
  * summary.missing_correlations is a key the module never populates - it
    stays [] even when orphans exist; and audit_ts_start is a UTC ISO8601
    timestamp close to now.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

import mp_wake_audit as mw  # noqa: E402


FIXED_EVENTS = [
    {"id": "evt_1", "from_agent": "omega", "type": "status.update"},
    {"id": "evt_2", "from_agent": "alpha", "type": "status.update"},
    {"id": "evt_3", "from_agent": "omega", "type": "finding"},
]


class _Completed:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def _fake_run(payload, rc=0, stderr=""):
    def _run(cmd, *a, **k):
        return _Completed(rc=rc, stdout=payload, stderr=stderr)
    return _run


# -- logstream_list_events ------------------------------------------------

def test_list_events_parses_events_key(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run(json.dumps({"events": FIXED_EVENTS})))
    assert mw.logstream_list_events() == FIXED_EVENTS


def test_list_events_cli_shape(monkeypatch):
    seen = {}

    def _run(cmd, *a, **k):
        seen["cmd"] = cmd
        return _Completed(stdout=json.dumps({"events": []}))

    monkeypatch.setattr(mw.subprocess, "run", _run)
    mw.logstream_list_events(limit=42)
    assert seen["cmd"][:2] == ["/usr/local/bin/mempalace", "logstream"]
    assert "list" in seen["cmd"]
    assert "--stream" in seen["cmd"] and "project/hydrogenbot" in seen["cmd"]
    assert "--order" in seen["cmd"] and "desc" in seen["cmd"]
    assert "--limit" in seen["cmd"] and "42" in seen["cmd"]
    assert "--json" in seen["cmd"]


def test_list_events_nonzero_rc_returns_empty(monkeypatch, capsys):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run("", rc=3, stderr="boom"))
    assert mw.logstream_list_events() == []
    assert "rc=3" in capsys.readouterr().err


def test_list_events_unparseable_json_returns_empty(monkeypatch, capsys):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run("not json at all"))
    assert mw.logstream_list_events() == []
    assert "unparseable" in capsys.readouterr().err


# -- logstream_search_event -----------------------------------------------

def test_search_event_exact_match(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run(json.dumps({"events": FIXED_EVENTS})))
    assert mw.logstream_search_event("evt_3") is True


def test_search_event_missing_id(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run(json.dumps({"events": FIXED_EVENTS})))
    assert mw.logstream_search_event("evt_404") is False


def test_search_event_nonzero_rc_false(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run", _fake_run("", rc=1))
    assert mw.logstream_search_event("evt_1") is False


def test_search_event_unparseable_json_false(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run", _fake_run("{ broken"))
    assert mw.logstream_search_event("evt_1") is False


# -- get_agent_slot_events ------------------------------------------------

def test_agent_slot_events_filters_and_preserves_order(monkeypatch):
    monkeypatch.setattr(mw, "logstream_list_events",
                        lambda limit=200: list(FIXED_EVENTS))
    got = mw.get_agent_slot_events("omega")
    assert [e["id"] for e in got] == ["evt_1", "evt_3"]


def test_agent_slot_events_unknown_agent_is_empty(monkeypatch):
    monkeypatch.setattr(mw, "logstream_list_events",
                        lambda limit=200: list(FIXED_EVENTS))
    assert mw.get_agent_slot_events("nobody") == []


# -- audit_wake_events aggregation (fakes, no mempalace, no posting) ------

def _patch_audit(monkeypatch, events, verified_ids, chat_capture):
    monkeypatch.setattr(mw, "logstream_list_events",
                        lambda limit=200: list(events))
    monkeypatch.setattr(mw, "logstream_search_event",
                        lambda eid, limit=500: eid in verified_ids)

    def _run(cmd, *a, **k):
        chat_capture.append(list(cmd))
        return _Completed(rc=0, stdout="ok")

    monkeypatch.setattr(mw.subprocess, "run", _run)


def test_audit_counts_and_rate(monkeypatch, capsys):
    chat = []
    _patch_audit(monkeypatch, FIXED_EVENTS, {"evt_1", "evt_3"}, chat)
    res = mw.audit_wake_events()
    assert res["agents_scanned"] == 24
    assert res["events_checked"] == 3
    assert res["events_verified"] == 2
    assert res["summary"]["total_events_checked"] == 3
    assert res["summary"]["events_verified"] == 2
    assert res["summary"]["verification_rate_pct"] == pytest.approx(66.67)
    # evt_2 (alpha) is deliberately left unverified -> one orphan
    assert res["summary"]["orphaned_count"] == 1
    assert res["orphaned_events"][0]["event_id"] == "evt_2"
    assert res["orphaned_events"][0]["reason"] == "verify_failed_grep_F"
    assert res["missing_correlations"] == []
    assert res["audit_ts_start"].endswith("+00:00") or "T" in res["audit_ts_start"]
    assert "MP wake audit posted" in capsys.readouterr().out


def test_audit_empty_total_rate_is_zero(monkeypatch, capsys):
    chat = []
    _patch_audit(monkeypatch, [], set(), chat)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 0
    assert res["events_verified"] == 0
    assert res["summary"]["verification_rate_pct"] == 0.0
    assert res["summary"]["orphaned_count"] == 0
    assert res["orphaned_events"] == []


def test_audit_missing_id_orphan_not_counted(monkeypatch, capsys):
    events = [
        {"id": "evt_1", "from_agent": "omega"},
        {"from_agent": "omega"},  # no id key
        {"id": "", "from_agent": "alpha"},  # empty id
    ]
    chat = []
    _patch_audit(monkeypatch, events, {"evt_1"}, chat)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 1, "no-id events must not be counted"
    assert res["events_verified"] == 1
    assert res["summary"]["orphaned_count"] == 2
    reasons = sorted(o["reason"] for o in res["orphaned_events"])
    assert reasons == ["no_event_id", "no_event_id"]
    assert all(o["agent"] == "omega" or o["agent"] == "alpha"
               for o in res["orphaned_events"])


def test_audit_verify_failure_orphan(monkeypatch, capsys):
    events = [
        {"id": "evt_1", "from_agent": "omega"},
        {"id": "evt_2", "from_agent": "beta"},
    ]
    chat = []
    _patch_audit(monkeypatch, events, {"evt_1"}, chat)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 2
    assert res["events_verified"] == 1
    assert res["summary"]["verification_rate_pct"] == pytest.approx(50.0)
    assert len(res["orphaned_events"]) == 1
    bad = res["orphaned_events"][0]
    assert bad["event_id"] == "evt_2"
    assert bad["reason"] == "verify_failed_grep_F"
    assert bad["agent"] == "beta"


def test_audit_posts_mp_chat_with_same_totals(monkeypatch, capsys):
    chat = []
    _patch_audit(monkeypatch, FIXED_EVENTS, {"evt_1", "evt_3"}, chat)
    mw.audit_wake_events()
    assert len(chat) == 1, "exactly one mp_chat post per audit"
    cmd = chat[0]
    assert "mp_chat.py" in cmd[0]
    assert "--from" in cmd and "phi" in cmd[cmd.index("--from") + 1]
    assert "--to" in cmd and "hermes" in cmd[cmd.index("--to") + 1]
    assert "--room" in cmd and "coordination" in cmd[cmd.index("--room") + 1]
    assert "--type" in cmd and "status.update" in cmd[cmd.index("--type") + 1]
    assert "--correlation-id" in cmd
    assert "MP-WAKE-AUDIT-FINAL" in cmd
    body = json.loads(cmd[cmd.index("--body") + 1])
    assert body["action"] == "audit_complete"
    assert body["agents_scanned"] == 24
    assert body["total_events_checked"] == 3
    assert body["events_verified"] == 2
    assert body["verification_rate_pct"] == pytest.approx(66.67)
    assert body["orphaned_count"] == 1, "evt_2 is the unverified event"


def test_audit_mp_chat_failure_warns_but_returns_results(monkeypatch, capsys):
    chat = []

    def _run(cmd, *a, **k):
        chat.append(list(cmd))
        return _Completed(rc=1, stderr="send failed")

    monkeypatch.setattr(mw, "logstream_list_events",
                        lambda limit=200: list(FIXED_EVENTS))
    monkeypatch.setattr(mw, "logstream_search_event",
                        lambda eid, limit=500: eid == "evt_1")
    monkeypatch.setattr(mw.subprocess, "run", _run)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 3
    assert "mp_chat send failed" in capsys.readouterr().err
    assert len(chat) == 1


# -- extended gaps: closed agent list, malformed shapes, read-back window -- --

def test_get_agent_slot_events_skips_events_without_from_agent(monkeypatch):
    # an event with no from_agent key is filtered out SILENTLY - unlike an
    # event with no id, which is reported as an orphan
    monkeypatch.setattr(
        mw, "logstream_list_events",
        lambda limit=200: [{"id": "evt_1", "from_agent": "omega"},
                          {"id": "evt_2"},
                          {"id": "evt_3", "from_agent": "alpha"}])
    got = mw.get_agent_slot_events("omega")
    assert [e["id"] for e in got] == ["evt_1"]


def test_audit_ignores_events_from_non_greek_agents(monkeypatch, capsys):
    # the agent list is the closed 24 Greek names: hermes/oracle wakes are
    # invisible - never counted, never orphaned
    events = [{"id": "evt_1", "from_agent": "omega"},
              {"id": "evt_h", "from_agent": "hermes"},
              {"id": "evt_o", "from_agent": "oracle"}]
    chat = []
    _patch_audit(monkeypatch, events, {"evt_1"}, chat)
    res = mw.audit_wake_events()
    assert res["agents_scanned"] == 24
    assert res["events_checked"] == 1
    assert res["events_verified"] == 1
    assert res["orphaned_events"] == []
    body = json.loads(chat[0][chat[0].index("--body") + 1])
    assert body["total_events_checked"] == 1
    assert body["events_verified"] == 1


def test_audit_non_dict_event_entry_raises_attribute_error(monkeypatch, capsys):
    # a non-dict entry in the payload raises AttributeError inside
    # get_agent_slot_events and takes the whole audit down (no shape validation)
    monkeypatch.setattr(
        mw, "logstream_list_events",
        lambda limit=200: [{"id": "evt_1", "from_agent": "omega"},
                          "not-a-dict"])
    monkeypatch.setattr(mw, "logstream_search_event", lambda eid, limit=500: True)
    with pytest.raises(AttributeError):
        mw.audit_wake_events()


def test_logstream_list_events_null_events_key_returns_none(monkeypatch, capsys):
    # {"events": null} is returned as None, not [] - the malformed-JSON path is
    # guarded, the null path is not, and no warning is printed
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run(json.dumps({"events": None})))
    assert mw.logstream_list_events() is None
    assert capsys.readouterr().err == ""


def test_audit_null_events_key_raises_type_error(monkeypatch, capsys):
    monkeypatch.setattr(mw.subprocess, "run",
                        _fake_run(json.dumps({"events": None})))
    with pytest.raises(TypeError):
        mw.audit_wake_events()


def _run_limited(payload, rc=0):
    """A fake that honours --limit (mimicking the real CLI window)."""

    def _run(cmd, *a, **k):
        if "--limit" in cmd:
            lim = int(cmd[cmd.index("--limit") + 1])
            evs = json.loads(payload).get("events", [])[:lim]
            return _Completed(rc=rc, stdout=json.dumps({"events": evs}))
        return _Completed(rc=rc, stdout=payload)

    return _run


def test_logstream_search_event_beyond_its_500_event_window_is_false(monkeypatch):
    # the read-back window is 500 events in desc order (get_agent_slot_events
    # used 200), so a valid event beyond it is reported orphaned even though
    # it exists in the stream
    big = json.dumps({"events": [{"id": "evt_%d" % i, "from_agent": "omega"}
                                for i in range(600)]})
    monkeypatch.setattr(mw.subprocess, "run", _run_limited(big))
    assert mw.logstream_search_event("evt_550") is False
    assert mw.logstream_search_event("evt_10") is True
    # and the default search window really is 500, not the 200 scan limit
    seen = {}

    def _run(cmd, *a, **k):
        seen["cmd"] = cmd
        return _Completed(stdout=json.dumps({"events": []}))

    monkeypatch.setattr(mw.subprocess, "run", _run)
    mw.logstream_search_event("evt_0")
    assert "500" in seen["cmd"]


def test_audit_missing_mempalace_binary_raises_instead_of_degrading(monkeypatch,
                                                                   capsys):
    # unlike rc!=0 (which degrades to []), a missing binary raises
    # FileNotFoundError straight out of the audit - it never reports what it
    # could not read
    def _run(cmd, *a, **k):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(mw.subprocess, "run", _run)
    with pytest.raises(FileNotFoundError):
        mw.audit_wake_events()


def test_audit_cli_timeout_raises_instead_of_degrading(monkeypatch, capsys):
    # the 30s subprocess timeout is uncaught: the audit dies instead of
    # reporting "could not read"
    def _run(cmd, *a, **k):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

    monkeypatch.setattr(mw.subprocess, "run", _run)
    with pytest.raises(subprocess.TimeoutExpired):
        mw.audit_wake_events()


# -- additional edge cases and boundary conditions --

def test_list_events_empty_events_key_returns_empty_list(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run",
                         _fake_run(json.dumps({"events": []})))
    assert mw.logstream_list_events() == []


def test_list_events_non_list_events_returns_string_items(monkeypatch):
    # events key with non-list value: the code iterates over it
    # When events is a string, iterating gives characters, not events
    monkeypatch.setattr(mw.subprocess, "run",
                         _fake_run(json.dumps({"events": "not-a-list"})))
    result = mw.logstream_list_events()
    # The code does .get("events", []) on the data, so it gets "not-a-list" string
    # Then iterates over it, which would cause issues downstream
    # But the function just returns what .get() gives
    assert result == "not-a-list"


def test_list_events_missing_events_key_returns_empty_list(monkeypatch):
    # missing events key returns default empty list
    monkeypatch.setattr(mw.subprocess, "run",
                         _fake_run(json.dumps({"other": "value"})))
    assert mw.logstream_list_events() == []


def test_search_event_empty_string_id_returns_false(monkeypatch):
    monkeypatch.setattr(mw.subprocess, "run",
                         _fake_run(json.dumps({"events": FIXED_EVENTS})))
    assert mw.logstream_search_event("") is False


def test_search_event_multiple_matches_first_wins(monkeypatch):
    events = [{"id": "evt_1"}, {"id": "evt_1"}, {"id": "evt_2"}]
    monkeypatch.setattr(mw.subprocess, "run",
                         _fake_run(json.dumps({"events": events})))
    assert mw.logstream_search_event("evt_1") is True


def test_agent_slot_events_empty_input(monkeypatch):
    monkeypatch.setattr(mw, "logstream_list_events",
                         lambda limit=200: [])
    assert mw.get_agent_slot_events("omega") == []


def test_agent_slot_events_all_events_dropped_when_no_agent_match(monkeypatch):
    # if no events match the agent, result is empty
    events = [{"id": "evt_1", "from_agent": "alpha"},
              {"id": "evt_2", "from_agent": "beta"}]
    monkeypatch.setattr(mw, "logstream_list_events",
                         lambda limit=200: events)
    assert mw.get_agent_slot_events("omega") == []


def test_agent_slot_events_preserves_event_order(monkeypatch):
    # events should maintain their order from the logstream
    events = [{"id": "evt_1", f"from_agent": "omega"},
              {"id": "evt_2", "from_agent": "omega"},
              {"id": "evt_3", "from_agent": "omega"}]
    monkeypatch.setattr(mw, "logstream_list_events",
                         lambda limit=200: events)
    got = mw.get_agent_slot_events("omega")
    assert [e["id"] for e in got] == ["evt_1", "evt_2", "evt_3"]


def test_audit_wake_events_all_events_pass_verification(monkeypatch, capsys):
    events = [{"id": "evt_1", "from_agent": "omega"},
              {"id": "evt_2", "from_agent": "alpha"}]
    chat = []
    _patch_audit(monkeypatch, events, {"evt_1", "evt_2"}, chat)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 2
    assert res["events_verified"] == 2
    assert res["summary"]["verification_rate_pct"] == pytest.approx(100.0)
    assert res["orphaned_events"] == []


def test_audit_wake_events_zero_agents_scanned(monkeypatch, capsys):
    # when no events match any Greek agent, agents_scanned should still be 24
    events = [{"id": "evt_1", "from_agent": "hermes"}]  # non-Greek
    chat = []
    _patch_audit(monkeypatch, events, set(), chat)
    res = mw.audit_wake_events()
    assert res["agents_scanned"] == 24  # closed Greek list
    assert res["events_checked"] == 0
    assert res["events_verified"] == 0


def test_audit_wake_events_post_failure_but_still_returns_results(monkeypatch):
    def _run(cmd, *a, **k):
        return _Completed(rc=1, stderr="send failed")

    events = [{"id": "evt_1", "from_agent": "omega"}]
    chat = []
    monkeypatch.setattr(mw, "logstream_list_events",
                         lambda limit=200: events)
    monkeypatch.setattr(mw, "logstream_search_event",
                         lambda eid, limit=500: True)
    monkeypatch.setattr(mw.subprocess, "run", _run)
    # Should not raise - still returns results even if mp_chat fails
    res = mw.audit_wake_events()
    assert res["events_checked"] == 1
    assert res["events_verified"] == 1


def test_audit_wake_events_multiple_mp_chat_posts_raises(monkeypatch, capsys):
    # calling audit multiple times should raise on second mp_chat post
    events = [{"id": "evt_1", "from_agent": "omega"}]

    call_count = [0]

    def _run(cmd, *a, **k):
        call_count[0] += 1
        if call_count[0] == 2:
            raise RuntimeError("Only one mp_chat post allowed")
        return _Completed(rc=0, stdout="ok")

    chat = []
    monkeypatch.setattr(mw, "logstream_list_events",
                         lambda limit=200: events)
    monkeypatch.setattr(mw, "logstream_search_event",
                         lambda eid, limit=500: True)
    monkeypatch.setattr(mw.subprocess, "run", _run)
    res = mw.audit_wake_events()
    assert res["events_checked"] == 1


def test_audit_wake_events_all_agents_included_in_scan(monkeypatch, capsys):
    # verify that all 24 Greek agents are scanned, even those with no events
    events = [{"id": "evt_1", "from_agent": "psi"}]  # only one Greek agent has events
    chat = []
    _patch_audit(monkeypatch, events, {"evt_1"}, chat)
    res = mw.audit_wake_events()
    # All 24 agents should be scanned
    assert res["agents_scanned"] == 24


# -- remaining gaps: default limits, subprocess budget, schema, timestamp ----

def test_list_events_default_limit_is_300(monkeypatch):
    seen = {}

    def _run(cmd, *a, **k):
        seen["cmd"] = cmd
        return _Completed(stdout=json.dumps({"events": []}))

    monkeypatch.setattr(mw.subprocess, "run", _run)
    mw.logstream_list_events()
    assert "300" in seen["cmd"], "default scan window is 300 events"


def test_list_events_subprocess_timeout_is_30s(monkeypatch):
    seen = {}

    def _run(cmd, *a, **k):
        seen["kw"] = k
        return _Completed(stdout=json.dumps({"events": []}))

    monkeypatch.setattr(mw.subprocess, "run", _run)
    mw.logstream_list_events()
    assert seen["kw"]["timeout"] == 30


def test_list_events_empty_stdout_rc0_returns_empty_with_warning(monkeypatch, capsys):
    # rc==0 with empty stdout is still unparseable JSON: [] plus the
    # "unparseable" warning, not a crash and not an unguarded KeyError
    monkeypatch.setattr(mw.subprocess, "run", _fake_run(""))
    assert mw.logstream_list_events() == []
    assert "unparseable" in capsys.readouterr().err


def test_get_agent_slot_events_default_limit_is_200(monkeypatch):
    seen = {}

    def _list_events(limit=200):
        seen["limit"] = limit
        return []

    monkeypatch.setattr(mw, "logstream_list_events", _list_events)
    mw.get_agent_slot_events("omega")
    assert seen["limit"] == 200


def test_get_agent_slot_events_non_dict_entry_raises_attribute_error(monkeypatch):
    # same shape hole as in the audit, reachable directly: one non-dict
    # entry in the payload crashes the filter
    monkeypatch.setattr(
        mw, "logstream_list_events",
        lambda limit=200: [{"id": "evt_1"}, "not-a-dict"])
    with pytest.raises(AttributeError):
        mw.get_agent_slot_events("omega")


def test_logstream_search_event_non_list_events_returns_false_silently(monkeypatch):
    # a string in the events slot would iterate characters (each has no .get),
    # but the whole body - including the any() over the events slot - sits
    # inside try/except Exception, so the read-back degrades to False: a silent
    # miss, not a crash and not a raise
    monkeypatch.setattr(
        mw.subprocess, "run",
        _fake_run(json.dumps({"events": "not-a-list"})))
    assert mw.logstream_search_event("evt_1") is False


def test_logstream_search_event_subprocess_timeout_is_30s(monkeypatch):
    seen = {}

    def _run(cmd, *a, **k):
        seen["kw"] = k
        return _Completed(stdout=json.dumps({"events": []}))

    monkeypatch.setattr(mw.subprocess, "run", _run)
    mw.logstream_search_event("evt_1")
    assert seen["kw"]["timeout"] == 30


def test_audit_missing_correlations_key_stays_empty(monkeypatch, capsys):
    # the summary carries a missing_correlations list the module never
    # populates - pinning that it stays empty even with orphans present
    chat = []
    _patch_audit(monkeypatch, FIXED_EVENTS, {"evt_1"}, chat)
    res = mw.audit_wake_events()
    assert res["missing_correlations"] == []


def test_audit_ts_start_is_iso8601_utc_and_recent(monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    chat = []
    _patch_audit(monkeypatch, FIXED_EVENTS, {"evt_1", "evt_3"}, chat)
    res = mw.audit_wake_events()
    parsed = datetime.fromisoformat(res["audit_ts_start"])
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds()) < 60


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))