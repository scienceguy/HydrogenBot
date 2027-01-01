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

ASCII only. No production edits.
"""
from __future__ import annotations

import json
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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))