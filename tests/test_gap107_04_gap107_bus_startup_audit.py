#!/usr/bin/env python3
"""GAP107-04 DRY-only edge audit: tests/test_gap107_04_gap107_bus_startup_audit.py

Target scope: bus_startup.py (repo root; the H11 durable-bus startup wiring).
Locked path: tests/test_gap107_04_gap107_bus_startup_audit.py

Existing coverage (tests/test_h11_bus_inbox.py, not duplicated here):
- drain happy path, ordering and default limit 100 through the real SQLite DB
  (test_process_pending_marks_delivered_and_returns_rows)
- a handler exception leaves its row pending (test_handler_failure_leaves_row_pending)
- watcher_command partial shape/flags and one explicit cursor
  (test_watcher_command_shape_and_cursor)
- arm_watcher announce + spawn=False with an explicit bridge and a real cursor
  (test_arm_watcher_announces_filter_and_cursor_without_spawn)
- sweep degrades when _MEMPALACE_AVAILABLE is False
  (test_sweep_degrades_when_mempalace_unavailable)
- startup happy path with a patched sweep/bridge, no explicit limit/handler
  (test_startup_drains_and_arms_with_fakes)

Gaps this file fills (all new):
1. watcher_command: cursor="" is falsy and omits --since-event-id exactly like
   None; a non-string cursor is str()-coerced (123 -> "123"); the exact default
   argv order/flags.
2. arm_watcher: cursor=None announces "" in the bridge status but returns None
   in the result; spawn=True launches the CLI and returns its pid (fake Popen,
   start_new_session/DEVNULL asserted), shutil.which miss -> pid None and no
   spawn, Popen raising -> pid None (both exception paths), and bridge=None
   delegates to get_default_bridge().
3. sweep_logstream_inbox: forwards since_event_id/limit/order="asc"/to_agent to
   Logstream.list_events and takes the cursor from latest_event_id even when
   the event list is empty; a Logstream constructor that raises and a
   list_events that raises both degrade to {"events": [], "cursor": None,
   "skipped": <error>} (the existing test only covers the
   _MEMPALACE_AVAILABLE False branch).
4. process_pending_bus_inbox: the limit is forwarded verbatim (custom 2 with a
   third row still pending = off-by-one, default 100, tiny 0, huge 10**6);
   mark_bus_message_delivered False leaves the row out of the delivered list;
   handler=None uses _default_handler (monkeypatched recorder); db=None
   delegates to local_db.get_local_db (monkeypatched); an empty inbox returns
   [].
5. startup: limit and handler are forwarded to the drain; sweep_skipped is
   surfaced and the watcher is armed with a None cursor; the delivered
   projection has exactly id/message_id/type/correlation_id (no body/
   from_agent); the sweep is called with the SWEEP_LIMIT constant.
6. main: --no-arm passes spawn_watcher=False and prints parseable JSON with
   rc 0; the default passes True; an unknown flag exits 2 (argparse exit
   code).
7. Constants: WATCHER_TYPES/SWEEP_LIMIT/DRAIN_LIMIT exact values.
8. _default_handler({}) and a message missing keys does not raise (all reads
   are .get).

Boundaries named in the directive: empty/null (cursor None/"", empty events,
empty inbox, handler {}), huge/tiny (limit 10**6 / 0), off-by-one (limit 2 of
3 rows), non-finite: N/A -- bus_startup.py performs no numeric parsing (no
float/infinity input path; limits are integers forwarded verbatim), and
negative limits are deliberately not pinned because the module forwards them
verbatim and any negative-limit semantics belong to local_db, not this module.

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_identity
import bus_startup as bs
import local_db


def _row(i, mid=None, **kw):
    r = {"id": i, "message_id": mid or f"m-{i}", "type": "task.request",
         "correlation_id": f"c-{i}", "body": "{}"}
    r.update(kw)
    return r


class _FakeDb:
    def __init__(self, rows, mark_result=True):
        self.rows = rows
        self.mark_result = mark_result
        self.calls = []

    def get_pending_bus_messages(self, limit=100):
        self.calls.append(("get_pending", limit))
        if limit is not None and limit <= 0:
            return []
        return list(self.rows[:limit])

    def mark_bus_message_delivered(self, mid):
        self.calls.append(("mark", mid))
        return self.mark_result


class _FakeBridge:
    def __init__(self):
        self.started = 0
        self.statuses = []

    def start(self):
        self.started += 1

    def status(self, status, extra=None):
        self.statuses.append((status, extra or {}))


class _FakeLogstream:
    events = [{"id": "e1"}]
    cursor = "evt_z"
    raise_list = False
    instances = []

    def __init__(self, db_path=None):
        _FakeLogstream.instances.append(self)
        self.kwargs = None

    def list_events(self, **kwargs):
        self.kwargs = kwargs
        if self.raise_list:
            raise RuntimeError("list fail")
        return self.events

    def latest_event_id(self):
        return self.cursor


def _patch_sweep_fake(monkeypatch):
    monkeypatch.setattr(bs, "_MEMPALACE_AVAILABLE", True)
    monkeypatch.setattr(bs, "Logstream", _FakeLogstream, raising=False)


# ===========================================================================
# 1. watcher_command edges
# ===========================================================================

class TestWatcherCommandEdges:
    def test_exact_default_argv(self):
        assert bs.watcher_command() == [
            "mempalace", "logstream", "watch", "--agent",
            agent_identity.CODING_AGENT,
            "--type", "task.request", "--type", "task.reply",
            "--type", "patch.ready",
            "--json",
        ]

    def test_empty_cursor_omits_since_event_id(self):
        assert bs.watcher_command("") == bs.watcher_command(None)
        assert "--since-event-id" not in bs.watcher_command("")

    def test_non_string_cursor_coerced(self):
        cmd = bs.watcher_command(123)
        assert cmd[cmd.index("--since-event-id") + 1] == "123"


# ===========================================================================
# 2. arm_watcher edges (spawn path was untested)
# ===========================================================================

class TestArmWatcherEdges:
    def test_cursor_none_announces_empty_but_returns_none(self):
        bridge = _FakeBridge()
        result = bs.arm_watcher(cursor=None, bridge=bridge, spawn=False)
        assert bridge.statuses == [("watcher-armed", {
            "filter": list(bs.WATCHER_TYPES), "cursor": ""})]
        assert result["cursor"] is None and result["pid"] is None

    def test_spawn_true_returns_child_pid(self, monkeypatch):
        calls = []

        class _Proc:
            def __init__(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                self.pid = 4321

        monkeypatch.setattr(bs.shutil, "which",
                            lambda name: "/usr/bin/mempalace")
        monkeypatch.setattr(bs.subprocess, "Popen", _Proc)
        result = bs.arm_watcher(cursor="e1", bridge=_FakeBridge(), spawn=True)
        assert result["pid"] == 4321
        cmd, kwargs = calls[0]
        assert cmd == bs.watcher_command("e1")
        assert kwargs["start_new_session"] is True
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL

    def test_which_miss_does_not_spawn(self, monkeypatch):
        calls = []

        def boom(*a, **k):
            calls.append((a, k))
            raise AssertionError("Popen must not be called when mempalace is absent")

        monkeypatch.setattr(bs.shutil, "which", lambda name: None)
        monkeypatch.setattr(bs.subprocess, "Popen", boom)
        result = bs.arm_watcher(cursor="e2", bridge=_FakeBridge(), spawn=True)
        assert result["pid"] is None
        assert calls == []

    def test_popen_failure_is_swallowed(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("popen fail")

        monkeypatch.setattr(bs.shutil, "which",
                            lambda name: "/usr/bin/mempalace")
        monkeypatch.setattr(bs.subprocess, "Popen", boom)
        result = bs.arm_watcher(cursor="e3", bridge=_FakeBridge(), spawn=True)
        assert result["pid"] is None

    def test_default_bridge_used_when_bridge_none(self, monkeypatch):
        bridge = _FakeBridge()
        monkeypatch.setattr(bs, "get_default_bridge", lambda: bridge)
        result = bs.arm_watcher(cursor=None, spawn=False)
        assert bridge.started == 1
        assert result["pid"] is None and result["cursor"] is None


# ===========================================================================
# 3. sweep_logstream_inbox edges (kwargs forwarding and both degrade paths)
# ===========================================================================

class TestSweepLogstreamEdges:
    def test_forwards_since_limit_and_order(self, monkeypatch):
        _patch_sweep_fake(monkeypatch)
        out = bs.sweep_logstream_inbox("evt_a", 7)
        assert out == {"events": [{"id": "e1"}], "cursor": "evt_z"}
        assert _FakeLogstream.instances[-1].kwargs == {
            "to_agent": agent_identity.CODING_AGENT,
            "since_event_id": "evt_a",
            "limit": 7,
            "order": "asc",
        }

    def test_cursor_from_latest_when_events_empty(self, monkeypatch):
        _patch_sweep_fake(monkeypatch)
        monkeypatch.setattr(_FakeLogstream, "events", [])
        assert bs.sweep_logstream_inbox() == {"events": [], "cursor": "evt_z"}

    def test_constructor_failure_degrades(self, monkeypatch):
        monkeypatch.setattr(bs, "_MEMPALACE_AVAILABLE", True)

        class _Boom:
            def __init__(self, db_path=None):
                raise RuntimeError("init fail")

        monkeypatch.setattr(bs, "Logstream", _Boom, raising=False)
        assert bs.sweep_logstream_inbox() == {"events": [], "cursor": None,
                                             "skipped": "init fail"}

    def test_list_failure_degrades(self, monkeypatch):
        _patch_sweep_fake(monkeypatch)

        class _Raising(_FakeLogstream):
            def list_events(self, **kwargs):
                raise RuntimeError("list fail")

        monkeypatch.setattr(bs, "Logstream", _Raising, raising=False)
        assert bs.sweep_logstream_inbox() == {"events": [], "cursor": None,
                                             "skipped": "list fail"}


# ===========================================================================
# 4. process_pending_bus_inbox edges (limit, mark-false, default handler,
#    db=None, empty inbox)
# ===========================================================================

class TestProcessPendingEdges:
    def test_limit_forwarded_custom_off_by_one_and_default(self):
        db = _FakeDb([_row(1), _row(2), _row(3)])
        out = bs.process_pending_bus_inbox(
            db=db, handler=lambda m: None, limit=2)
        assert [r["message_id"] for r in out] == ["m-1", "m-2"]
        assert ("get_pending", 2) in db.calls

        db2 = _FakeDb([_row(1), _row(2)])
        bs.process_pending_bus_inbox(db=db2, handler=lambda m: None)
        assert ("get_pending", bs.DRAIN_LIMIT) in db2.calls

    def test_limit_forwarded_verbatim_tiny_and_huge(self):
        tiny = _FakeDb([_row(1), _row(2)])
        assert bs.process_pending_bus_inbox(
            db=tiny, handler=lambda m: None, limit=0) == []
        assert ("get_pending", 0) in tiny.calls

        huge = _FakeDb([_row(1), _row(2)])
        out = bs.process_pending_bus_inbox(
            db=huge, handler=lambda m: None, limit=10 ** 6)
        assert len(out) == 2
        assert ("get_pending", 10 ** 6) in huge.calls

    def test_mark_delivered_false_leaves_row_out(self):
        db = _FakeDb([_row(1)], mark_result=False)
        assert bs.process_pending_bus_inbox(db=db, handler=lambda m: None) == []

    def test_default_handler_used_when_handler_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(bs, "_default_handler",
                            lambda m: calls.append(m["message_id"]))
        db = _FakeDb([_row(1)])
        out = bs.process_pending_bus_inbox(db=db)
        assert calls == ["m-1"]
        assert [r["message_id"] for r in out] == ["m-1"]

    def test_db_none_delegates_to_local_db(self, monkeypatch):
        fake = _FakeDb([_row(9)])
        monkeypatch.setattr(local_db, "get_local_db", lambda: fake)
        out = bs.process_pending_bus_inbox(handler=lambda m: None)
        assert [r["message_id"] for r in out] == ["m-9"]
        assert ("get_pending", bs.DRAIN_LIMIT) in fake.calls

    def test_empty_inbox_returns_empty(self):
        assert bs.process_pending_bus_inbox(
            db=_FakeDb([]), handler=lambda m: None) == []


# ===========================================================================
# 5. startup edges (limit/handler forwarding, sweep_skipped, projection)
# ===========================================================================

class TestStartupEdges:
    def test_limit_handler_forwarded_and_sweep_skipped(self, monkeypatch):
        db = _FakeDb([_row(1), _row(2)])
        sweep_calls = []

        def fake_sweep(**kwargs):
            sweep_calls.append(kwargs)
            return {"events": [], "cursor": None, "skipped": "palace down"}

        arms = []

        def fake_arm(**kwargs):
            arms.append(kwargs)
            return {"filter": ["x"], "cursor": kwargs.get("cursor"), "pid": None}

        monkeypatch.setattr(bs, "sweep_logstream_inbox", fake_sweep)
        monkeypatch.setattr(bs, "arm_watcher", fake_arm)
        seen = []
        summary = bs.startup(
            db=db, handler=lambda m: seen.append(m["message_id"]),
            bridge=_FakeBridge(), spawn_watcher=False, limit=7)

        assert summary["sweep_skipped"] == "palace down"
        assert summary["cursor"] is None
        assert summary["logstream_events"] == []
        assert arms[0]["cursor"] is None
        assert sweep_calls == [{"limit": bs.SWEEP_LIMIT}]
        assert ("get_pending", 7) in db.calls
        assert seen == ["m-1", "m-2"]
        assert [r["message_id"] for r in summary["delivered"]] == ["m-1", "m-2"]
        for delivered in summary["delivered"]:
            assert set(delivered) == {"id", "message_id", "type",
                                      "correlation_id"}


# ===========================================================================
# 6. main exit codes and JSON output (main was untested by every suite)
# ===========================================================================

class TestMainEdges:
    def _patch_startup(self, monkeypatch, summary):
        captured = {}

        def fake_startup(**kwargs):
            captured.update(kwargs)
            return summary

        monkeypatch.setattr(bs, "startup", fake_startup)
        return captured

    def test_no_arm_passes_false_and_prints_json(self, monkeypatch):
        summary = {"delivered": [], "logstream_events": [], "cursor": None,
                   "watcher": {}}
        captured = self._patch_startup(monkeypatch, summary)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = bs.main(["--no-arm"])
        assert rc == 0
        assert captured["spawn_watcher"] is False
        assert json.loads(buf.getvalue()) == summary

    def test_default_passes_true(self, monkeypatch):
        summary = {"delivered": [], "logstream_events": [], "cursor": None,
                   "watcher": {}}
        captured = self._patch_startup(monkeypatch, summary)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = bs.main([])
        assert rc == 0
        assert captured["spawn_watcher"] is True
        assert json.loads(buf.getvalue()) == summary

    def test_unknown_flag_exits_2(self):
        with pytest.raises(SystemExit) as exc:
            bs.main(["--bogus"])
        assert exc.value.code == 2


# ===========================================================================
# 7. constants and default-handler tolerance
# ===========================================================================

class TestConstantsAndDefaultHandler:
    def test_constants_exact(self):
        assert bs.WATCHER_TYPES == ("task.request", "task.reply", "patch.ready")
        assert bs.SWEEP_LIMIT == 50
        assert bs.DRAIN_LIMIT == 100

    def test_default_handler_tolerates_missing_keys(self):
        assert bs._default_handler({}) is None
        assert bs._default_handler({"message_id": "m", "body": "x"}) is None