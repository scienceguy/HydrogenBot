"""Focused tests for tools/mempalace_event_fallback.py (Gamma, 2026-12-06).

The retry decision, the hub's error shape, and the give-up contract are
unit-tested; the live test proves the wrapper lands a real event and is the
same evidence the wrapper's own report gives.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tools.mempalace_event_fallback as mef  # noqa: E402
from tools.mempalace_event_fallback import (  # noqa: E402
    _read_call_result,
    append_event,
    is_retryable,
)

FIELDS = {
    "type": "status",
    "stream": "project/hydrogenbot",
    "room": "status",
    "from_agent": "kalshi_deebbot",
    "topic": "gamma-fallback-test",
    "to_agent": "*",
    "body": "unit test",
}


def test_retryable_classification():
    # The hub's generic -32000 as the agent sees it, plus the sqlite text
    # itself. A ValueError refusal or a timeout is final: retrying cannot help.
    assert is_retryable("Internal tool error code=-32000 class=OperationalError")
    assert is_retryable("database is locked")
    assert is_retryable("database is busy")
    assert not is_retryable('{"success": false, "error": "stream must be a non-empty string"}')
    assert not is_retryable("no answer for id 2 within 60s")
    assert not is_retryable("")


def test_mcp_append_reads_event_id():
    lines = [json.dumps({
        "jsonrpc": "2.0", "id": 2,
        "result": {"content": [{"type": "text", "text": json.dumps(
            {"success": True, "event": {"id": "evt_20261206T030000_deadbeefcafe"}})}]},
    })]
    res = _read_call_result(lines)
    assert res["ok"] and res["event_id"] == "evt_20261206T030000_deadbeefcafe"


def test_gives_up_with_the_real_error_and_never_diverts(monkeypatch):
    # A CLI fallback is NOT part of the fix: the CLI writes a different
    # database than the hub (ghost DB), so the wrapper must fail loudly
    # instead of landing an event the fleet cannot read.
    calls = {"n": 0}

    def fake_mcp(args, server=mef.MCP_SERVER, timeout=60.0):
        calls["n"] += 1
        return {"ok": False, "detail": "Internal tool error code=-32000 class=OperationalError"}

    monkeypatch.setattr(mef, "mcp_append", fake_mcp)
    assert not hasattr(mef, "cli_append"), "no CLI fallback may exist in this tool"
    res = append_event(FIELDS, budget_s=0.0)
    assert res["ok"] is False
    assert calls["n"] == 1  # budget 0: one attempt, then the real error
    assert "OperationalError" in res["detail"]
    assert "gave up" in res["detail"]


def test_live_append_lands_one_event():
    # Same evidence class as the wrapper's own report: a real event id.
    res = append_event(dict(FIELDS, body="gamma fallback wrapper live test"))
    assert res["ok"], res
    assert res["event_id"].startswith("evt_")
    assert res["path"] == "mcp"