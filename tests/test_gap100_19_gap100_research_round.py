#!/usr/bin/env python3
"""GAP100-19: Unit tests for scripts/research_round.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Every subprocess/MemPalace call is mocked so tests
are hermetic and run offline.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import research_round as rr  # noqa: E402


# ---------------------------------------------------------------- MATRIX_ORDER

class TestMatrixOrder:
    def test_returns_default_order_first(self):
        result = rr.MATRIX_ORDER()
        assert result[:3] == ["tavily", "arctic-shift", "duckduckgo"]

    def test_includes_all_tools(self):
        result = rr.MATRIX_ORDER()
        assert set(result) == set(rr.TOOLS)

    def test_no_duplicates(self):
        result = rr.MATRIX_ORDER()
        assert len(result) == len(set(result))

    def test_extract_lane_at_end(self):
        result = rr.MATRIX_ORDER()
        assert "tavily-extract" in result


# ---------------------------------------------------------------- ToolFailure

class TestToolFailure:
    def test_is_exception(self):
        assert issubclass(rr.ToolFailure, Exception)

    def test_can_raise_and_catch(self):
        with pytest.raises(rr.ToolFailure, match="boom"):
            raise rr.ToolFailure("boom")


# ---------------------------------------------------------------- mcp_call

class TestMcpCall:
    def test_successful_json_rpc(self):
        payload_out = json.dumps({
            "jsonrpc": "2.0", "id": 2,
            "result": {"content": [{"text": "ok"}]}
        })
        with patch("subprocess.run") as mock_run:
            class R:
                returncode = 0
                stdout = payload_out + "\n"
                stderr = ""
            mock_run.return_value = R()
            result = rr.mcp_call("/bin/x", "tool", {"q": "a"})
            assert result == "ok"

    def test_is_error_raises_tool_failure(self):
        payload_err = json.dumps({
            "jsonrpc": "2.0", "id": 2,
            "result": {"isError": True,
                       "content": [{"text": "server error"}]}
        })
        with patch("subprocess.run") as mock_run:
            class R:
                returncode = 0
                stdout = payload_err + "\n"
                stderr = ""
            mock_run.return_value = R()
            with pytest.raises(rr.ToolFailure, match="server error"):
                rr.mcp_call("/bin/x", "tool", {})

    def test_timeout_raises_tool_failure(self):
        import subprocess as sp
        with patch("subprocess.run", side_effect=sp.TimeoutExpired(cmd="x", timeout=5)):
            with pytest.raises(rr.ToolFailure, match="timeout"):
                rr.mcp_call("/bin/x", "tool", {}, timeout=5)

    def test_os_error_raises_tool_failure(self):
        with patch("subprocess.run", side_effect=OSError("no such binary")):
            with pytest.raises(rr.ToolFailure, match="no such binary"):
                rr.mcp_call("/bin/x", "tool", {})

    def test_non_zero_exit_raises_tool_failure(self):
        with patch("subprocess.run") as mock_run:
            class R:
                returncode = 1
                stdout = ""
                stderr = "boom"
            mock_run.return_value = R()
            with pytest.raises(rr.ToolFailure, match="exit 1"):
                rr.mcp_call("/bin/x", "tool", {})

    def test_no_json_response_raises_tool_failure(self):
        with patch("subprocess.run") as mock_run:
            class R:
                returncode = 0
                stdout = "not json at all\n"
                stderr = ""
            mock_run.return_value = R()
            with pytest.raises(rr.ToolFailure, match="no JSON-RPC response"):
                rr.mcp_call("/bin/x", "tool", {})


# ---------------------------------------------------------------- tool_args

class TestToolArgs:
    def test_exa(self):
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

    def test_tavily_extract(self):
        assert rr.tool_args("tavily_extract", "http://example.com") == {"urls": ["http://example.com"]}

    def test_unknown_tool_defaults(self):
        assert rr.tool_args("weird_tool", "kalshi") == {"query": "kalshi"}


# ---------------------------------------------------------------- _result_text

class TestResultText:
    def test_extracts_content_text(self):
        result = {"content": [{"text": "line1"}, {"text": "line2"}]}
        assert rr._result_text(result) == "line1\nline2"

    def test_skips_non_dict(self):
        result = {"content": ["plain", {"text": "ok"}]}
        assert rr._result_text(result) == "ok"

    def test_empty_result(self):
        assert rr._result_text({}) == ""


# ---------------------------------------------------------------- _throttle_kind

class TestThrottleKind:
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
        assert rr._throttle_kind("quota exceeded") == "quota"
        assert rr._throttle_kind("payment required") == "quota"
        assert rr._throttle_kind("credits exhausted") == "quota"

    def test_none(self):
        assert rr._throttle_kind("some other error") is None


# ---------------------------------------------------------------- _cooldown_left

class TestCooldownLeft:
    def test_no_state(self):
        assert rr._cooldown_left("tavily", None, 100.0) == 0.0

    def test_no_cooldown_key(self):
        assert rr._cooldown_left("tavily", {}, 100.0) == 0.0

    def test_in_past(self):
        assert rr._cooldown_left("tavily", {"cooldown": {"tavily": 50.0}}, 100.0) == 0.0

    def test_in_future(self):
        assert rr._cooldown_left("tavily", {"cooldown": {"tavily": 200.0}}, 100.0) == 100.0


# ---------------------------------------------------------------- _hit

class TestHit:
    def test_basic(self):
        h = rr._hit("q", "tavily", "Title", "http://u.com", "snip")
        assert h == {"query": "q", "tool": "tavily", "title": "Title",
                     "url": "http://u.com", "snippet": "snip"}

    def test_empty_defaults(self):
        h = rr._hit("q", "tavily", None, None, None)
        assert h == {"query": "q", "tool": "tavily", "title": "",
                     "url": "", "snippet": ""}

    def test_title_truncated(self):
        h = rr._hit("q", "tavily", "x" * 300, "", "")
        assert len(h["title"]) == 200

    def test_url_truncated(self):
        h = rr._hit("q", "tavily", "", "x" * 500, "")
        assert len(h["url"]) == 400


# ---------------------------------------------------------------- _json_hits

class TestJsonHits:
    def test_results_array(self):
        raw = json.dumps({"results": [
            {"title": "T", "url": "http://u.com", "snippet": "S"},
        ]})
        hits = rr._json_hits(raw, "q", "tinyfish")
        assert len(hits) == 1
        assert hits[0]["url"] == "http://u.com"

    def test_no_results_key(self):
        assert rr._json_hits("not json", "q", "tinyfish") == []

    def test_invalid_json(self):
        assert rr._json_hits("{broken", "q", "tinyfish") == []

    def test_missing_url_skipped(self):
        raw = json.dumps({"results": [
            {"title": "T"},
            {"title": "T2", "url": "http://u.com"},
        ]})
        hits = rr._json_hits(raw, "q", "tinyfish")
        assert len(hits) == 1


# ---------------------------------------------------------------- _ascii

class TestAscii:
    def test_passthrough(self):
        assert rr._ascii("hello world") == "hello world"

    def test_replaces_non_ascii(self):
        assert rr._ascii("caf\u00e9") == "caf?"


# ---------------------------------------------------------------- extract_hit

class TestExtractHit:
    def test_no_url_raises(self):
        with pytest.raises(rr.ToolFailure, match="no URL to extract"):
            rr.extract_hit("q", {})

    def test_non_http_url_raises(self):
        with pytest.raises(rr.ToolFailure, match="no URL to extract"):
            rr.extract_hit("q", {"url": "ftp://x.com"})

    def test_success(self):
        with patch.object(rr, "mcp_call", return_value="extracted text here"):
            text = rr.extract_hit("q", {"url": "http://example.com"})
            assert text == "extracted text here"

    def test_empty_content_raises(self):
        with patch.object(rr, "mcp_call", return_value=""):
            with pytest.raises(rr.ToolFailure, match="no content"):
                rr.extract_hit("q", {"url": "http://example.com"})

    def test_truncated_to_2000(self):
        with patch.object(rr, "mcp_call", return_value="x" * 3000):
            text = rr.extract_hit("q", {"url": "http://example.com"})
            assert len(text) == 2000


# ---------------------------------------------------------------- search_hits

class TestSearchHits:
    def test_cooldown_blocks_call(self):
        state = {"cooldown": {"tavily": 9999.0}}
        with pytest.raises(rr.ToolFailure, match="cooling down"):
            rr.search_hits("tavily", "q", state=state, now=1.0)

    def test_no_cooldown_attempts_call(self):
        calls = []
        def fake_mcp_call(binary, tool, arguments, timeout=60):
            calls.append((binary, tool, arguments))
            return json.dumps({"results": [
                {"title": "T", "url": "http://u.com", "snippet": "S"},
            ]})
        with patch.object(rr, "mcp_call", side_effect=fake_mcp_call):
            hits = rr.search_hits("tinyfish", "q", state={}, now=1.0)
            assert len(hits) == 1
            assert hits[0]["tool"] == "tinyfish"

    def test_tool_failure_propagates(self):
        with patch.object(rr, "mcp_call", side_effect=rr.ToolFailure("dead")):
            with pytest.raises(rr.ToolFailure, match="dead"):
                rr.search_hits("tavily", "q", state={}, now=1.0)

    def test_no_results_prose_raises(self):
        with patch.object(rr, "mcp_call", return_value="0 results found for this query"):
            with pytest.raises(rr.ToolFailure, match="no results"):
                rr.search_hits("tavily", "q", state={}, now=1.0)

    def test_url_lines_become_hits(self):
        raw = "URL: http://one.com\nURL: http://two.com\n"
        with patch.object(rr, "mcp_call", return_value=raw):
            hits = rr.search_hits("tavily", "q", state={}, now=1.0)
            assert len(hits) == 2
            assert hits[0]["url"] == "http://one.com"
            assert hits[1]["url"] == "http://two.com"

    def test_prose_head_becomes_hit(self):
        raw = "Some useful text here about kalshi\nMore text\n"
        with patch.object(rr, "mcp_call", return_value=raw):
            hits = rr.search_hits("tavily", "q", state={}, now=1.0)
            assert len(hits) == 1
            assert hits[0]["title"] == "Some useful text here about kalshi | More text"

    def test_no_hits_raises(self):
        with patch.object(rr, "mcp_call", return_value=""):
            with pytest.raises(rr.ToolFailure, match="no hits"):
                rr.search_hits("tavily", "q", state={}, now=1.0)


# ---------------------------------------------------------------- run_round

class TestRunRound:
    def test_all_assigned_serve(self):
        def fake_search(tool, query, state=None, now=None):
            return [{"query": query, "tool": tool, "title": "T", "url": "", "snippet": ""}]
        with patch.object(rr, "search_hits", side_effect=fake_search):
            result = rr.run_round(["q1", "q2"], order=["tavily", "arctic-shift"],
                                  spacing=0, min_hits=1, sleep=lambda *a: None,
                                  state={}, now=1.0)
            assert len(result["served"]) == 2
            assert len(result["failures"]) == 0

    def test_degradation_records_failure(self):
        def fake_search(tool, query, state=None, now=None):
            if tool == "tavily":
                raise rr.ToolFailure("quota dead")
            if tool == "arctic-shift":
                return [{"query": query, "tool": tool, "title": "T", "url": "", "snippet": ""}]
            raise rr.ToolFailure("down")
        with patch.object(rr, "search_hits", side_effect=fake_search), \
             patch.object(rr, "extract_hit", return_value="extracted"):
            result = rr.run_round(["q1"], order=["tavily", "arctic-shift"],
                                  spacing=0, min_hits=1, sleep=lambda *a: None,
                                  state={}, now=1.0)
            assert len(result["served"]) == 1
            assert result["served"][0]["tool"] == "arctic-shift"
            assert len(result["failures"]) == 2
            assert result["failures"][0]["tool"] == "tavily"
            assert result["failures"][1]["tool"] == "tavily"
            assert "degraded to arctic-shift" in result["failures"][1]["error"]

    def test_all_fail(self):
        with patch.object(rr, "search_hits", side_effect=rr.ToolFailure("all down")):
            result = rr.run_round(["q1"], order=["tavily"],
                                  spacing=0, min_hits=1, sleep=lambda *a: None,
                                  state={}, now=1.0)
            assert result["served"] == []
            assert len(result["failures"]) == 1


# ---------------------------------------------------------------- verify_matrix

class TestVerifyMatrix:
    def test_all_pass(self):
        def fake_search(tool, query, state=None, now=None):
            return [{"query": query, "tool": tool, "title": "T", "url": "", "snippet": ""}]
        with patch.object(rr, "search_hits", side_effect=fake_search):
            out = rr.verify_matrix(order=["tavily"], state={}, now=1.0)
            assert out["served"] == 1
            assert out["failed"] == 0
            assert out["tools"][0]["status"] == "PASS"

    def test_all_fail(self):
        with patch.object(rr, "search_hits", side_effect=rr.ToolFailure("dead")):
            out = rr.verify_matrix(order=["tavily"], state={}, now=1.0)
            assert out["served"] == 0
            assert out["failed"] == 1
            assert out["tools"][0]["status"] == "FAIL"


# ---------------------------------------------------------------- palace_call / land / report_section

class TestPalaceCall:
    def test_success(self):
        with patch.object(rr, "mcp_call", return_value="ok"):
            assert rr.palace_call("tool", {"k": "v"}) == "ok"

    def test_failure_propagates(self):
        with patch.object(rr, "mcp_call", side_effect=rr.ToolFailure("down")):
            with pytest.raises(rr.ToolFailure):
                rr.palace_call("tool", {})


class TestLand:
    def test_artifact_put_and_kg_add(self):
        with patch.object(rr, "palace_call", return_value="ok"):
            landed = rr.land({"queries": ["q"], "served": [], "failures": []},
                             ["S|P|O"], "tag")
            assert landed[0]["op"] == "artifact_put"
            assert landed[0]["status"] == "ok"
            assert landed[1]["op"] == "kg_add"
            assert landed[1]["status"] == "ok"

    def test_bad_triple_skipped(self):
        with patch.object(rr, "palace_call", return_value="ok"):
            landed = rr.land({"queries": [], "served": [], "failures": []},
                             ["bad triple"], "tag")
            assert landed[0]["op"] == "artifact_put"
            assert landed[0]["status"] == "ok"
            assert landed[1]["op"] == "kg_add"
            assert landed[1]["status"] == "skipped: need subject|predicate|object"


class TestReportSection:
    def test_basic(self):
        result = {"queries": ["q1"], "served": [
            {"tool": "tavily", "query": "q1", "url": "http://u.com", "title": "T"},
        ], "failures": [{"tool": "arctic-shift", "error": "down"}], "_alarm": []}
        text = rr.report_section(result, "tag")
        assert "served=1" in text
        assert "failures=1" in text
        assert "tavily" in text
        assert "arctic-shift" in text
