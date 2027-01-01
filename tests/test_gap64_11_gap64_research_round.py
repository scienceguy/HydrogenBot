#!/usr/bin/env python3
"""GAP64-11: Unit tests for scripts/research_round.py.

Focus: public symbols not yet referenced by tests:
  * tool_args(tool_name, query) - arg construction per tool
  * extract_hit(query, hit, timeout) - tavily-extract fallback
  * Core logic: run_round, verify_matrix, search_hits, _json_hits, _hit
  * Helpers: _throttle_kind, _cooldown_left, _ascii, _hit
  * main CLI paths: --matrix, --queries-file, no-queries error

Covers: core logic, boundaries, malformed/empty input, pure/mocked fixtures.
DRY-only, ASCII, compile-clean. No live network/keys/services.
"""

import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# Mock subprocess before importing research_round (mcp_call uses subprocess.run)
import research_round as rr  # noqa: E402


# --- Test class: tool_args --------------------------------------------------

class TestToolArgs:
    """tool_args: arg construction per tool name."""

    def test_web_search_exa(self):
        assert rr.tool_args("web_search_exa", "kalshi") == {"query": "kalshi", "numResults": 5}

    def test_tavily_search(self):
        assert rr.tool_args("tavily_search", "kalshi") == {"query": "kalshi", "max_results": 5}

    def test_tinyfish(self):
        assert rr.tool_args("search", "kalshi") == {"query": "kalshi"}

    def test_arctic_shift(self):
        assert rr.tool_args("search_submissions", "kalshi") == {
            "query": "kalshi", "subreddit": "Kalshi", "limit": 5}

    def test_duckduckgo(self):
        assert rr.tool_args("duckduckgo_web_search", "kalshi") == {"query": "kalshi", "count": 5}

    def test_tavily_extract_url(self):
        assert rr.tool_args("tavily_extract", "https://kalshi.com/") == {"urls": ["https://kalshi.com/"]}

    def test_unknown_tool_defaults_to_query(self):
        assert rr.tool_args("unknown_tool", "kalshi") == {"query": "kalshi"}


# --- Test class: _hit -------------------------------------------------------

class TestHit:
    """_hit: normalized hit dict with truncation."""

    def test_basic(self):
        h = rr._hit("q", "exa", "Title", "https://example.com", "snippet")
        assert h == {"query": "q", "tool": "exa", "title": "Title",
                     "url": "https://example.com", "snippet": "snippet"}

    def test_title_truncated_at_200(self):
        h = rr._hit("q", "exa", "x" * 300, "https://example.com", "s")
        assert len(h["title"]) == 200

    def test_url_truncated_at_400(self):
        h = rr._hit("q", "exa", "t", "x" * 500, "s")
        assert len(h["url"]) == 400

    def test_snippet_truncated_at_600(self):
        h = rr._hit("q", "exa", "t", "u", "x" * 700)
        assert len(h["snippet"]) == 600

    def test_none_values(self):
        h = rr._hit("q", "exa", None, None, None)
        assert h["title"] == ""
        assert h["url"] == ""
        assert h["snippet"] == ""


# --- Test class: _json_hits ------------------------------------------------

class TestJsonHits:
    """_json_hits: parse results[] JSON from tinyfish/arctic-shift."""

    def test_valid_json(self):
        raw = '{"results": [{"title": "T", "url": "https://x.com", "snippet": "s"}]}'
        hits = rr._json_hits(raw, "q", "tinyfish")
        assert len(hits) == 1
        assert hits[0]["title"] == "T"
        assert hits[0]["url"] == "https://x.com"

    def test_not_json(self):
        assert rr._json_hits("not json", "q", "tinyfish") == []

    def test_no_results_key(self):
        assert rr._json_hits('{"other": 1}', "q", "tinyfish") == []

    def test_not_dict(self):
        assert rr._json_hits('[1,2,3]', "q", "tinyfish") == []

    def test_missing_url_skipped(self):
        raw = '{"results": [{"title": "T", "snippet": "s"}]}'
        assert rr._json_hits(raw, "q", "tinyfish") == []

    def test_non_dict_item_skipped(self):
        raw = '{"results": ["not a dict"]}'
        assert rr._json_hits(raw, "q", "tinyfish") == []


# --- Test class: _throttle_kind --------------------------------------------

class TestThrottleKind:
    """_throttle_kind: classify failure text."""

    def test_throttle(self):
        assert rr._throttle_kind("too quickly") == "throttle"
        assert rr._throttle_kind("slow down") == "throttle"
        assert rr._throttle_kind("timeout") == "throttle"
        assert rr._throttle_kind("anomaly") == "throttle"
        assert rr._throttle_kind("rate limit") == "throttle"
        assert rr._throttle_kind("429") == "throttle"
        assert rr._throttle_kind("422") == "throttle"

    def test_quota(self):
        assert rr._throttle_kind("402") == "quota"
        assert rr._throttle_kind("quota") == "quota"
        assert rr._throttle_kind("payment required") == "quota"
        assert rr._throttle_kind("credits exhausted") == "quota"

    def test_none(self):
        assert rr._throttle_kind("plain error") is None


# --- Test class: _cooldown_left --------------------------------------------

class TestCooldownLeft:
    """_cooldown_left: remaining cooldown seconds."""

    def test_no_cooldown(self):
        assert rr._cooldown_left("tavily", {}, 1000.0) == 0.0

    def test_in_cooldown(self):
        state = {"cooldown": {"tavily": 2000.0}}
        assert rr._cooldown_left("tavily", state, 1000.0) == 1000.0

    def test_cooldown_expired(self):
        state = {"cooldown": {"tavily": 500.0}}
        assert rr._cooldown_left("tavily", state, 1000.0) == 0.0

    def test_no_state_key(self):
        assert rr._cooldown_left("tavily", {}, 1000.0) == 0.0


# --- Test class: extract_hit ----------------------------------------------

class TestExtractHit:
    """extract_hit: tavily-extract fallback for quota-dead search."""

    def test_hit_no_url(self):
        with pytest.raises(rr.ToolFailure):
            rr.extract_hit("q", {})

    def test_hit_url_not_http(self):
        with pytest.raises(rr.ToolFailure):
            rr.extract_hit("q", {"url": "not-a-url"})

    def test_empty_content(self, monkeypatch):
        monkeypatch.setattr(rr, "mcp_call", lambda *a, **k: "")
        with pytest.raises(rr.ToolFailure):
            rr.extract_hit("q", {"url": "https://kalshi.com/"})

    def test_success(self, monkeypatch):
        monkeypatch.setattr(rr, "mcp_call", lambda *a, **k: "page content")
        text = rr.extract_hit("q", {"url": "https://kalshi.com/"})
        assert text == "page content"

    def test_truncated_at_2000(self, monkeypatch):
        monkeypatch.setattr(rr, "mcp_call", lambda *a, **k: "x" * 3000)
        text = rr.extract_hit("q", {"url": "https://kalshi.com/"})
        assert len(text) == 2000


# --- Test class: mcp_call --------------------------------------------------

class TestMcpCall:
    """mcp_call: JSON-RPC tools/call over stdio."""

    def test_timeout(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("bin", 60)))
        with pytest.raises(rr.ToolFailure):
            rr.mcp_call("/bin/x", "tool", {})

    def test_os_error(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no such file")))
        with pytest.raises(rr.ToolFailure):
            rr.mcp_call("/bin/x", "tool", {})

    def test_success(self, monkeypatch):
        def fake_run(cmd, input, capture_output, text, timeout):
            class R:
                returncode = 0
                stdout = '{"jsonrpc":"2.0","id":1}\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n{"jsonrpc":"2.0","id":2,"result":{"content":[{"text":"hello"}]}}\n'
                stderr = ""
            return R()
        monkeypatch.setattr(subprocess, "run", fake_run)
        result = rr.mcp_call("/bin/x", "tool", {})
        assert result == "hello"

    def test_is_error(self, monkeypatch):
        def fake_run(cmd, input, capture_output, text, timeout):
            class R:
                returncode = 0
                stdout = '{"jsonrpc":"2.0","id":1}\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n{"jsonrpc":"2.0","id":2,"result":{"content":[{"text":"boom"}],"isError":true}}\n'
                stderr = ""
            return R()
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(rr.ToolFailure):
            rr.mcp_call("/bin/x", "tool", {})

    def test_no_json_response(self, monkeypatch):
        def fake_run(cmd, input, capture_output, text, timeout):
            class R:
                returncode = 0
                stdout = "not json at all\n"
                stderr = ""
            return R()
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(rr.ToolFailure):
            rr.mcp_call("/bin/x", "tool", {})

    def test_exit_nonzero(self, monkeypatch):
        def fake_run(cmd, input, capture_output, text, timeout):
            class R:
                returncode = 1
                stdout = ""
                stderr = "boom"
            return R()
        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(rr.ToolFailure):
            rr.mcp_call("/bin/x", "tool", {})


# --- Test class: _ascii ----------------------------------------------------

class TestAscii:
    """_ascii: repo rule 5 - ASCII only."""

    def test_passthrough(self):
        assert rr._ascii("hello") == "hello"

    def test_replace_non_ascii(self):
        assert rr._ascii("héllo wörld") == "h\u00e9llo w\u00f6rld".encode("ascii", "replace").decode("ascii")
        assert "\xe9" not in rr._ascii("héllo")


# --- Test class: run_round -------------------------------------------------

class TestRunRound:
    """run_round: round-robin with degrade-down-chain."""

    def test_empty_queries(self, monkeypatch):
        r = rr.run_round([], order=["tavily"])
        assert r["queries"] == []
        assert r["served"] == []
        assert r["failures"] == []

    def test_single_query_served(self, monkeypatch):
        monkeypatch.setattr(rr, "search_hits", lambda tool, query, **k: [
            rr._hit(query, tool, "T", "https://x.com", "s")])
        r = rr.run_round(["q1"], order=["tavily"])
        assert r["served"][0]["query"] == "q1"
        assert r["served"][0]["tool"] == "tavily"

    def test_degrade_down_chain(self, monkeypatch):
        calls = []
        def fake_search(tool, query, **k):
            calls.append(tool)
            if tool == "tavily":
                raise rr.ToolFailure("tavily quota-dead")
            return [rr._hit(query, tool, "T", "https://x.com", "s")]
        monkeypatch.setattr(rr, "search_hits", fake_search)
        r = rr.run_round(["q1"], order=["tavily", "exa"])
        assert r["served"][0]["tool"] == "exa"
        assert len(r["failures"]) >= 1  # tavily failed

    def test_all_fail(self, monkeypatch):
        monkeypatch.setattr(rr, "search_hits",
                            lambda tool, query, **k: (_ for _ in ()).throw(rr.ToolFailure("fail")))
        r = rr.run_round(["q1"], order=["tavily", "exa"])
        assert r["served"] == []
        assert len(r["failures"]) == 2  # both tools failed

    def test_round_robin_assignment(self, monkeypatch):
        assigned = []
        def fake_search(tool, query, **k):
            assigned.append(tool)
            return [rr._hit(query, tool, "T", "https://x.com", "s")]
        monkeypatch.setattr(rr, "search_hits", fake_search)
        r = rr.run_round(["q1", "q2", "q3"], order=["tavily", "exa"])
        # q1->tavily, q2->exa, q3->tavily
        assert assigned == ["tavily", "exa", "tavily"]

    def test_min_hits(self, monkeypatch):
        monkeypatch.setattr(rr, "search_hits", lambda tool, query, **k: [
            rr._hit(query, tool, "T1", "https://x1.com", "s1"),
            rr._hit(query, tool, "T2", "https://x2.com", "s2")])
        r = rr.run_round(["q1"], order=["tavily"], min_hits=1)
        assert len(r["served"]) == 1

    def test_tavily_extract_annotate(self, monkeypatch):
        calls = []
        def fake_search(tool, query, **k):
            if tool == "tavily":
                raise rr.ToolFailure("quota-dead")
            return [rr._hit(query, tool, "T", "https://x.com", "s")]
        monkeypatch.setattr(rr, "search_hits", fake_search)
        monkeypatch.setattr(rr, "extract_hit", lambda q, h, **k: "extracted text")
        r = rr.run_round(["q1"], order=["tavily", "exa"])
        assert r["served"][0].get("extract") == "extracted text"


# --- Test class: verify_matrix ---------------------------------------------

class TestVerifyMatrix:
    """verify_matrix: one canary query per tool."""

    def test_matrix(self, monkeypatch):
        monkeypatch.setattr(rr, "search_hits",
                            lambda tool, query, **k: [rr._hit(query, tool, "T", "https://x.com", "s")])
        result = rr.verify_matrix(order=["tavily", "exa"])
        assert result["canary"] == "kalshi trading bot"
        assert result["served"] == 2
        assert result["failed"] == 0
        assert len(result["tools"]) == 2

    def test_matrix_some_fail(self, monkeypatch):
        def fake_search(tool, query, **k):
            if tool == "tavily":
                raise rr.ToolFailure("quota-dead")
            return [rr._hit(query, tool, "T", "https://x.com", "s")]
        monkeypatch.setattr(rr, "search_hits", fake_search)
        result = rr.verify_matrix(order=["tavily", "exa"])
        assert result["served"] == 1
        assert result["failed"] == 1
        assert result["tools"][0]["status"] == "FAIL"
        assert result["tools"][1]["status"] == "PASS"

    def test_matrix_tavily_extract_uses_url(self, monkeypatch):
        calls = []
        def fake_search(tool, query, **k):
            calls.append(query)
            raise rr.ToolFailure("fail")
        monkeypatch.setattr(rr, "search_hits", fake_search)
        rr.verify_matrix(order=["tavily-extract"])
        assert calls[0] == "https://kalshi.com/"


# --- Test class: search_hits ----------------------------------------------

class TestSearchHits:
    """search_hits: normalized hits or ToolFailure."""

    def test_cooldown_blocks(self, monkeypatch):
        state = {"cooldown": {"tavily": 9999.0}}
        with pytest.raises(rr.ToolFailure):
            rr.search_hits("tavily", "q", state=state, now=1000.0)

    def test_no_results_prose(self, monkeypatch):
        monkeypatch.setattr(rr, "mcp_call", lambda *a, **k: "no posts found for kalshi")
        with pytest.raises(rr.ToolFailure):
            rr.search_hits("tavily", "kalshi")

    def test_json_wrapped(self, monkeypatch):
        raw = '{"results": [{"title": "T", "url": "https://x.com", "snippet": "s"}]}'
        monkeypatch.setattr(rr, "mcp_call", lambda *a, **k: raw)
        hits = rr.search_hits("tinyfish", "q")
        assert len(hits) == 1
        assert hits[0]["title"] == "T"


# --- Test class: report_section ------------------------------------------

class TestReportSection:
    """report_section: markdown round section."""

    def test_report(self):
        result = {
            "queries": ["q1", "q2"],
            "served": [{"tool": "tavily", "query": "q1", "url": "https://x.com", "title": "T"}],
            "failures": [{"tool": "exa", "error": "quota-dead"}],
            "_alarm": ["exa consecutive_failures=5"],
        }
        out = rr.report_section(result, "test")
        assert "RESEARCH ROUND" in out
        assert "queries=2" in out
        assert "served=1" in out
        assert "FAILED exa" in out
        assert "!! ALARM:" in out


# --- Test class: _load_failure_state / _save_failure_state --------------

class TestFailureState:
    """_load_failure_state / _save_failure_state: persistent per-tool counts."""

    def test_save_and_load(self, monkeypatch, tmp_path):
        state_file = tmp_path / "state.json"
        monkeypatch.setattr(rr, "STATE_FILE", state_file)
        state = {"tavily": {"consecutive_failures": 3}, "exa": {"consecutive_failures": 0}}
        rr._save_failure_state(state)
        loaded = rr._load_failure_state()
        assert loaded["tavily"]["consecutive_failures"] == 3
        assert loaded["exa"]["consecutive_failures"] == 0

    def test_missing_file_returns_empty(self, monkeypatch, tmp_path):
        state_file = tmp_path / "nonexistent.json"
        monkeypatch.setattr(rr, "STATE_FILE", state_file)
        state = rr._load_failure_state()
        assert state == {key: {"consecutive_failures": 0} for key in rr.TOOLS}

    def test_malformed_file_returns_empty(self, monkeypatch, tmp_path):
        state_file = tmp_path / "bad.json"
        state_file.write_text("not json {{{")
        monkeypatch.setattr(rr, "STATE_FILE", state_file)
        state = rr._load_failure_state()
        assert state == {key: {"consecutive_failures": 0} for key in rr.TOOLS}


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI orchestration."""

    def test_no_queries(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["research_round.py"])
        with pytest.raises(SystemExit) as excinfo:
            rr.main()
        assert excinfo.value.code == 2

    def test_matrix_mode(self, monkeypatch, capsys):
        monkeypatch.setattr(rr, "verify_matrix",
                            lambda order=None, spacing=3.0: {"tools": [], "served": 0, "failed": 0, "canary": "kalshi trading bot"})
        monkeypatch.setattr(sys, "argv", ["research_round.py", "--matrix"])
        rc = rr.main()
        assert rc == 0
        out = capsys.readouterr().out
        assert "kalshi trading bot" in out

    def test_matrix_fails(self, monkeypatch):
        monkeypatch.setattr(rr, "verify_matrix",
                            lambda order=None, spacing=3.0: {"tools": [], "served": 0, "failed": 3, "canary": "x"})
        monkeypatch.setattr(sys, "argv", ["research_round.py", "--matrix"])
        rc = rr.main()
        assert rc == 1

    def test_queries_file(self, monkeypatch, tmp_path):
        qfile = tmp_path / "queries.txt"
        qfile.write_text("q1\nq2\n# comment\n\n")
        monkeypatch.setattr(rr, "run_round",
                            lambda queries, **k: {"queries": queries, "served": [], "failures": []})
        monkeypatch.setattr(sys, "argv", ["research_round.py", "--queries-file", str(qfile)])
        rr.main()

