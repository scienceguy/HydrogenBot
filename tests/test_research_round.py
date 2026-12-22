"""Tests for scripts/research_round.py: a failing tool degrades to the next.

Offline/HTTP-402/rate-limit are all the same shape here - the tool raises
ToolFailure - so one fake registry covers all of them.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "research_round.py"
_spec = importlib.util.spec_from_file_location("research_round", SCRIPT)
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)


def test_tool_failure_degrades_to_next_tool():
    calls = []

    def fake_hits(tool, query, timeout=60, state=None, now=None):
        calls.append(tool)
        if tool == "exa":
            raise rr.ToolFailure("web_search_exa error (402): payment required")
        return [{"query": query, "tool": tool, "title": "t", "url": "u", "snippet": "s"}]

    orig = rr.search_hits
    rr.search_hits = fake_hits
    try:
        result = rr.run_round(["q1", "q2", "q3"], order=["exa", "tavily", "tinyfish"],
                              spacing=0)
    finally:
        rr.search_hits = orig

    # q1 assigned to exa -> failed -> served by tavily (degraded, recorded)
    assert len(result["served"]) == 3
    assert all(hit["tool"] in ("tavily", "tinyfish") for hit in result["served"])
    exa_failures = [f for f in result["failures"] if f["tool"] == "exa"]
    assert exa_failures and "402" in exa_failures[0]["error"]
    degraded = [f for f in result["failures"] if "degraded" in f["error"]]
    assert degraded and degraded[0]["tool"] == "exa"


def test_all_tools_down_is_recorded_not_raised():
    def dead(tool, query, timeout=60, state=None, now=None):
        raise rr.ToolFailure(f"{tool} offline")

    orig = rr.search_hits
    rr.search_hits = dead
    try:
        result = rr.run_round(["q1"], order=["exa", "tavily"], spacing=0)
    finally:
        rr.search_hits = orig

    assert result["served"] == []
    assert [f["error"] for f in result["failures"]] == ["exa offline", "tavily offline"]


def test_round_spreads_across_tools_via_round_robin():
    seen = []

    def fake_hits(tool, query, timeout=60, state=None, now=None):
        seen.append(tool)
        return [{"query": query, "tool": tool, "title": "t", "url": "u", "snippet": "s"}]

    orig = rr.search_hits
    rr.search_hits = fake_hits
    # The order is passed explicitly, so the assertion is against the order
    # GIVEN, not against DEFAULT_ORDER: the default was trimmed on 2026-12-10
    # (exa and tinyfish are unavailable-in-this-environment and were wasting a
    # round slot), and a test that asserts the default list would fail on every
    # deliberate change to it while proving nothing about the round-robin.
    order = ["exa", "tavily", "tinyfish", "arctic-shift", "duckduckgo"]
    try:
        rr.run_round([f"q{i}" for i in range(10)], order=order, spacing=0)
    finally:
        rr.search_hits = orig

    # each of the 5 tools served 2 of the 10 queries
    assert sorted(set(seen)) == sorted(order)
    assert all(seen.count(t) == 2 for t in set(seen))


def test_json_hits_parses_tinyfish_shape():
    raw = json.dumps({"results": [
        {"title": "A", "url": "https://a", "snippet": "sa"},
        {"title": "B", "url": "", "snippet": "no url dropped"},
    ]})
    hits = rr._json_hits(raw, "q", "tinyfish")
    assert len(hits) == 1 and hits[0]["url"] == "https://a"


def test_explicit_no_results_degrades(monkeypatch):
    def fake_call(binary, tool, args, timeout=60):
        return "Found 0 posts."

    monkeypatch.setattr(rr, "mcp_call", fake_call)
    with pytest.raises(rr.ToolFailure, match="no results"):
        rr.search_hits("arctic-shift", "mempalace retention")


def test_mcp_call_reports_rate_limit_as_failure():
    # duckduckgo's real answer shape right now: isError with the anomaly text
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}}) + "\n" + \
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n" + \
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "x", "arguments": {}}}) + "\n"
    response = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {
        "content": [{"type": "text", "text":
                     "Error: DDG detected an anomaly in the request"}],
        "isError": True}}) + "\n"
    import subprocess
    import unittest.mock as mock
    with mock.patch.object(rr.subprocess, "run",
                           return_value=subprocess.CompletedProcess(
                               args=[], returncode=0, stdout=response, stderr="")):
        with pytest.raises(rr.ToolFailure, match="anomaly"):
            rr.mcp_call("/bin/true", "x", {})


def test_report_section_is_ascii():
    section = rr.report_section(
        {"queries": ["q"], "served": [{"query": "q", "tool": "exa",
                                       "title": "t", "url": "u", "snippet": "s"}],
         "failures": [{"query": "q", "tool": "exa", "error": "402"}]}, "tag")
    section.encode("ascii")
    assert "RESEARCH ROUND" in section and "FAILED" in section


# ---------------------------------------------------------------- 2026-12-05
# measured matrix encoded: per-tool health, tavily extract fallback,
# cooldown-aware degradation for the throttled tools.

def test_measured_matrix_records_each_tools_status():
    m = rr.MEASURED_MATRIX
    assert m["websearch"]["status"] == "WORKS"
    assert "refutes" in m["websearch"]["evidence"]
    assert m["tavily_search"]["status"] == "QUOTA-DEAD"
    assert m["tavily_extract"]["fallback_for"] == "tavily_search"
    assert m["arctic-shift"]["status"] == "THROTTLED"
    assert m["duckduckgo"]["status"] == "THROTTLED"
    # the tavily-extract lane is registered but never joins the search round-robin
    assert "tavily-extract" in rr.TOOLS
    assert "tavily-extract" not in rr.DEFAULT_ORDER
    assert "tavily-extract" in rr.MATRIX_ORDER()


def test_tavily_quota_dead_degrades_and_extract_annotates(monkeypatch):
    calls = []

    def fake_hits(tool, query, timeout=60, state=None, now=None):
        calls.append(tool)
        if tool == "tavily":
            raise rr.ToolFailure("tavily_search error (402): payment required "
                                 "/ quota exhausted")
        return [{"query": query, "tool": tool, "title": "t",
                 "url": "https://kalshi.com/fees", "snippet": "s"}]

    def fake_mcp(binary, tool_name, arguments, timeout=60):
        assert arguments == {"urls": ["https://kalshi.com/fees"]}
        return "Kalshi fee schedule: taker fee ..."

    monkeypatch.setattr(rr, "search_hits", fake_hits)
    monkeypatch.setattr(rr, "mcp_call", fake_mcp)
    result = rr.run_round(["q1", "q2", "q3"], order=["exa", "tavily", "tinyfish"],
                          spacing=0)
    served = result["served"]
    # q2 is the tavily-assigned query: tavily is quota-dead, exa serves it, and
    # that hit alone is annotated through tavily's still-working extract lane
    assert len(served) == 3
    tavily_fail = [f for f in result["failures"] if f["tool"] == "tavily"]
    assert tavily_fail and "quota" in tavily_fail[0]["error"].lower()
    annotated = [h for h in served if h.get("extract")]
    assert len(annotated) == 1 and annotated[0]["query"] == "q2"
    assert annotated[0]["extract"].startswith("Kalshi fee")
    assert not result["failures"] or all(
        f["tool"] != "tavily-extract" for f in result["failures"])


def test_throttled_tool_cools_down_for_the_rest_of_the_round(monkeypatch):
    # the real search_hits/cooldown path runs; only the MCP transport is stubbed
    calls = []
    hit = json.dumps({"results": [{"title": "t", "url": "https://u",
                                   "snippet": "s"}]})

    def fake_call(binary, tool_name, arguments, timeout=60):
        calls.append(binary)
        if binary == rr.TOOLS["arctic-shift"][0]:
            raise rr.ToolFailure("search_submissions: 422 Timeout. Maybe slow "
                                 "down a bit")
        return hit

    monkeypatch.setattr(rr, "mcp_call", fake_call)
    state = {}
    now = 1_000_000.0
    result = rr.run_round(
        [f"q{i}" for i in range(1, 7)],
        order=["exa", "arctic-shift", "tinyfish", "duckduckgo", "exa",
               "arctic-shift"],
        spacing=0, state=state, now=now, sleep=lambda s: None)
    # after the first 422 the cooldown skips arctic-shift for the whole round:
    # one 422 call, one "cooling down" skip, and every query is still served
    assert calls.count(rr.TOOLS["arctic-shift"][0]) == 1
    cooling = [f for f in result["failures"] if "cooling down" in f["error"]]
    assert len(cooling) == 1
    assert state["cooldown"]["arctic-shift"] > now
    assert len(result["served"]) == 6


def test_min_spacing_caps_a_throttled_tool(monkeypatch):
    slept = []
    monkeypatch.setattr(rr, "search_hits",
                        lambda tool, query, timeout=60, state=None, now=None:
                        [{"query": query, "tool": tool, "title": "t", "url": "u",
                          "snippet": "s"}])
    rr.run_round(["q1"], order=["duckduckgo"], spacing=3.0,
                 sleep=lambda s: slept.append(s))
    # the DDG IP limit needs >=30s between calls; 3.0s spacing is raised, not ignored
    assert slept and max(slept) >= rr.TOOL_MIN_SPACING["duckduckgo"]


def test_verify_matrix_carries_measured_health(monkeypatch):
    monkeypatch.setattr(rr, "search_hits", lambda tool, query, **kw: [
        {"query": query, "tool": tool, "title": "t", "url": "u", "snippet": "s"}])
    matrix = rr.verify_matrix(spacing=0)
    entries = {e["tool"]: e for e in matrix["tools"]}
    assert entries["tavily"]["measured"]["status"] == "QUOTA-DEAD"
    assert entries["tavily-extract"]["measured"]["fallback_for"] == "tavily_search"
    assert matrix["failed"] == 0

def test_a_tool_that_is_not_attempted_does_not_alarm(tmp_path, monkeypatch):
    """A tool outside the round's order is not ATTEMPTED, so it must not
    accumulate consecutive failures: otherwise a tool nobody calls alarms after
    N rounds, which is exactly what would happen to exa/tinyfish now that
    DEFAULT_ORDER no longer includes them."""
    state = tmp_path / "state.json"
    monkeypatch.setattr(rr, "STATE_FILE", state)

    def fake_hits(tool, query, timeout=60, state=None, now=None):
        # only tavily serves; the others fail the way the code signals it, so a
        # tool that was never ATTEMPTED is distinguishable from one attempted
        # and failed
        if tool == "tavily":
            return [{"query": query, "tool": tool, "title": "t",
                     "url": "u", "snippet": "s"}]
        raise rr.ToolFailure("%s unavailable in this environment" % tool)

    monkeypatch.setattr(rr, "search_hits", fake_hits)
    # 6 rounds x 3 queries: the round-robin advances per query, so all three
    # tools in the order are attempted every round; only tavily serves.
    for _ in range(6):
        rr.run_round(["q1", "q2", "q3"],
                     order=["tavily", "arctic-shift", "duckduckgo"], spacing=0)
    saved = json.loads(state.read_text())
    # tavily served every round -> reset; the others were attempted and failed
    assert saved["tavily"]["consecutive_failures"] == 0
    assert saved["arctic-shift"]["consecutive_failures"] >= 5
    assert saved["duckduckgo"]["consecutive_failures"] >= 5
    # exa/tinyfish were never in the order: _load_failure_state normalises every
    # known tool to an entry, so they ARE present - but at zero, never
    # incremented, because a tool nobody attempts is not a failing tool. A tool
    # nobody calls must never reach the alarm threshold.
    assert saved["exa"]["consecutive_failures"] == 0, saved
    assert saved["tinyfish"]["consecutive_failures"] == 0, saved


def test_all_providers_down_skips_report_and_backs_off(tmp_path, monkeypatch):
    """When every provider fails, do not append to the report file and set a
    60-minute backoff in the failure state so the next scheduled round skips."""
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(rr, "STATE_FILE", state_file)
    report_file = tmp_path / "research_rounds.md"

    def dead(tool, query, timeout=60, state=None, now=None):
        raise rr.ToolFailure(f"{tool} rate-limited (429)")

    monkeypatch.setattr(rr, "search_hits", dead)
    # time is real; last_full_failure will be now-ish, so backoff check won't
    # trigger in this same call — we only assert state is written and report
    # is not appended.
    result = rr.main(
        ["q1", "--order", "exa,tavily", "--report", str(report_file)],
    )

    # All tools failed: nothing served -> exit 1
    assert result == 1
    # Report file was NOT created (nothing appended)
    assert not report_file.exists()
    # last_full_failure was recorded in state
    saved = json.loads(state_file.read_text())
    assert "last_full_failure" in saved
    assert saved["last_full_failure"] > 0


def test_backoff_skips_round_within_window(monkeypatch, tmp_path):
    """Within ROUND_BACKOFF_S of a fully-failed round, main() returns 0
    without running any tool or touching the report."""
    import time as _time

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({
        "last_full_failure": _time.time() - 5.0,  # 5s ago, well within 3600s
        "exa": {"consecutive_failures": 5},
        "tavily": {"consecutive_failures": 5},
    }))
    monkeypatch.setattr(rr, "STATE_FILE", state_file)

    calls = []
    monkeypatch.setattr(rr, "search_hits",
                        lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(rr.ToolFailure("x")))

    report_file = tmp_path / "r.md"
    result = rr.main(["q1", "--order", "exa,tavily", "--report", str(report_file)])

    # Backoff active: round skipped, exit 0, no tool calls, no report
    assert result == 0
    assert calls == []
    assert not report_file.exists()
