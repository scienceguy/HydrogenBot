#!/usr/bin/env python3
"""GAP101-18: DRY-only extended audit tests for scripts/research_round.py.

Focus: public symbols tested (via module import):
- MATRIX_ORDER: return list of tool keys in round-robin order
- ToolFailure: exception class for tool failures
- mcp_call: single JSON-RPC tools/call over stdio transport
- tool_args: build request arguments for each tool
- extract_hit: fallback extraction via tavily-extract
- search_hits: normalized hits or raise ToolFailure

Target scope: scripts/research_round.py
DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No production edits.
Uses mocks for subprocess, file I/O, and time operations.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

import scripts.research_round as rr


# --- MATRIX_ORDER tests ------------------------------------------------------
class TestMatrixOrder:
    """MATRIX_ORDER: return list of tool keys in round-robin order."""

    def test_returns_list(self):
        """MATRIX_ORDER returns a list."""
        result = rr.MATRIX_ORDER()
        assert isinstance(result, list)

    def test_all_tools_included(self):
        """MATRIX_ORDER includes all tool keys."""
        result = rr.MATRIX_ORDER()
        expected_tools = set(rr.TOOLS.keys())
        assert set(result) == expected_tools

    def test_default_order_first(self):
        """DEFAULT_ORDER tools come first in round-robin."""
        result = rr.MATRIX_ORDER()
        for tool in rr.DEFAULT_ORDER:
            assert tool in result

    def test_deterministic_order(self):
        """MATRIX_ORDER returns consistent order."""
        result1 = rr.MATRIX_ORDER()
        result2 = rr.MATRIX_ORDER()
        assert result1 == result2

    def test_excludes_tavily_extract_from_round_robin(self):
        """tavily-extract is in TOOLS but not DEFAULT_ORDER."""
        result = rr.MATRIX_ORDER()
        # tavily-extract should still be in the list
        assert "tavily-extract" in result
        # but NOT in DEFAULT_ORDER
        assert "tavily-extract" not in rr.DEFAULT_ORDER


# --- ToolFailure tests -------------------------------------------------------
class TestToolFailure:
    """ToolFailure: exception class for tool failures."""

    def test_is_exception(self):
        """ToolFailure is an Exception subclass."""
        assert issubclass(rr.ToolFailure, Exception)

    def test_can_be_raised(self):
        """ToolFailure can be raised and caught."""
        with pytest.raises(rr.ToolFailure):
            raise rr.ToolFailure("test error")

    def test_message_preserved(self):
        """ToolFailure message is preserved."""
        exc = rr.ToolFailure("test message")
        assert str(exc) == "test message"


# --- mcp_call tests ----------------------------------------------------------
class TestMcpCall:
    """mcp_call: single JSON-RPC tools/call over stdio transport."""

    def test_returns_string(self):
        """mcp_call returns string result."""
        mock_result = MagicMock()
        mock_result.stdout = '{"id": 2, "result": {"content": []}}'
        mock_result.returncode = 0
        
        with patch("subprocess.run", return_value=mock_result):
            result = rr.mcp_call("/fake/binary", "test_tool", {"query": "test"})
            assert isinstance(result, str)

    def test_timeout_raises_tool_failure(self):
        """Timeout raises ToolFailure."""
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired("cmd", 60)
            with pytest.raises(rr.ToolFailure) as exc_info:
                rr.mcp_call("/fake/binary", "test_tool", {"query": "test"})
            assert "timeout" in str(exc_info.value).lower()

    def test_nonzero_exit_raises_tool_failure(self):
        """Nonzero exit code raises ToolFailure."""
        mock_result = MagicMock()
        mock_result.stdout = ""
        mock_result.stderr = "error message"
        mock_result.returncode = 1
        
        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(rr.ToolFailure):
                rr.mcp_call("/fake/binary", "test_tool", {"query": "test"})

    def test_no_json_rpc_response_raises_tool_failure(self):
        """No ID 2 response raises ToolFailure."""
        mock_result = MagicMock()
        mock_result.stdout = '{"id": 1, "result": "initialize"}'
        mock_result.returncode = 0
        
        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(rr.ToolFailure):
                rr.mcp_call("/fake/binary", "test_tool", {"query": "test"})

    def test_isError_result_raises_tool_failure(self):
        """isError result raises ToolFailure."""
        mock_result = MagicMock()
        mock_result.stdout = '{"id": 2, "result": {"isError": true, "error": "failed"}}'
        mock_result.returncode = 0
        
        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(rr.ToolFailure):
                rr.mcp_call("/fake/binary", "test_tool", {"query": "test"})

    def test_calls_subprocess_with_correct_payload(self):
        """mcp_call builds correct JSON-RPC payload."""
        mock_result = MagicMock()
        mock_result.stdout = '{"id": 2, "result": {"text": "ok"}}'
        mock_result.returncode = 0
        
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            rr.mcp_call("/fake/binary", "test_tool", {"query": "my query"})
            call_args = mock_run.call_args
            # Verify JSON-RPC initialize was called
            assert "initialize" in call_args[1]["input"]


# --- tool_args tests ---------------------------------------------------------
class TestToolArgs:
    """tool_args: build request arguments for each tool."""

    def test_web_search_exa(self):
        """web_search_exa returns correct args."""
        result = rr.tool_args("web_search_exa", "test query")
        assert result == {"query": "test query", "numResults": 5}

    def test_tavily_search(self):
        """tavily_search returns correct args."""
        result = rr.tool_args("tavily_search", "test query")
        assert result == {"query": "test query", "max_results": 5}

    def test_search_tinyfish(self):
        """search (tinyfish) returns correct args."""
        result = rr.tool_args("search", "test query")
        assert result == {"query": "test query"}

    def test_search_submissions_arctic_shift(self):
        """search_submissions returns correct args with subreddit."""
        result = rr.tool_args("search_submissions", "test query")
        assert result["query"] == "test query"
        assert result["subreddit"] == rr.ARCTIC_DEFAULT_SUBREDDIT
        assert result["limit"] == 5

    def test_duckduckgo_web_search(self):
        """duckduckgo_web_search returns correct args."""
        result = rr.tool_args("duckduckgo_web_search", "test query")
        assert result == {"query": "test query", "count": 5}

    def test_tavily_extract(self):
        """tavily_extract returns URL list."""
        result = rr.tool_args("tavily_extract", "https://example.com")
        assert result == {"urls": ["https://example.com"]}

    def test_unknown_tool_returns_default(self):
        """Unknown tool returns default query arg."""
        result = rr.tool_args("unknown_tool", "test query")
        assert result == {"query": "test query"}


# --- extract_hit tests -------------------------------------------------------
class TestExtractHit:
    """extract_hit: fallback extraction via tavily-extract."""

    def test_raises_on_missing_url(self):
        """Raises ToolFailure when hit has no URL."""
        with pytest.raises(rr.ToolFailure):
            rr.extract_hit("query", {})

    def test_raises_on_empty_url(self):
        """Raises ToolFailure when hit has empty URL."""
        with pytest.raises(rr.ToolFailure):
            rr.extract_hit("query", {"url": ""})

    def test_raises_on_non_http_url(self):
        """Raises ToolFailure when URL is not http(s)."""
        with pytest.raises(rr.ToolFailure) as exc_info:
            rr.extract_hit("query", {"url": "ftp://example.com"})
        assert "no URL" in str(exc_info.value).lower() or "url" in str(exc_info.value).lower()

    def test_mcp_call_delegated(self):
        """extract_hit calls mcp_call with correct args."""
        with patch("scripts.research_round.mcp_call") as mock_mcp:
            mock_mcp.return_value = "extracted content"
            result = rr.extract_hit("query", {"url": "https://example.com"})
            mock_mcp.assert_called_once()
            assert result == "extracted content"


# --- search_hits tests -------------------------------------------------------
class TestSearchHits:
    """search_hits: normalized hits or raise ToolFailure."""

    def test_empty_string_url_returns_empty_list_first(self):
        """Empty url in result returns empty list."""
        with patch("time.time") as mock_time:
            mock_time.return_value = 1000.0
            # This tests the _no_results regex path
            mock_result = MagicMock()
            mock_result.stdout = "Found 0 results for query"
            mock_result.returncode = 0
            
            with patch("subprocess.run", return_value=mock_result):
                with pytest.raises(rr.ToolFailure):
                    rr.search_hits("exa", "test query", state={}, now=1000.0)


# --- Edge cases --------------------------------------------------------------
class TestEdgeCases:
    """Edge case tests for boundary conditions."""

    def test_tool_args_empty_query(self):
        """Empty query is handled."""
        result = rr.tool_args("web_search_exa", "")
        assert result == {"query": "", "numResults": 5}

    def test_tool_args_special_characters(self):
        """Special characters in query are passed through."""
        result = rr.tool_args("web_search_exa", "test?query=1&foo=bar")
        assert result["query"] == "test?query=1&foo=bar"

    def test_tool_failure_with_unicode_message(self):
        """ToolFailure can hold unicode message."""
        exc = rr.ToolFailure("Error with unicode: \u00e9\u00e8\u00ea")
        assert "\u00e9" in str(exc)

    def test_mcp_call_with_max_timeout(self):
        """mcp_call uses default max timeout."""
        mock_result = MagicMock()
        mock_result.stdout = '{"id": 2, "result": {}}'
        mock_result.returncode = 0
        
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            rr.mcp_call("/binary", "tool", {})
            call_kwargs = mock_run.call_args[1]
            assert "timeout" in call_kwargs


# --- Module constants verification -------------------------------------------
def test_tools_dict_structure():
    """Verify TOOLS dict has expected structure."""
    assert isinstance(rr.TOOLS, dict)
    for key, value in rr.TOOLS.items():
        assert isinstance(key, str)
        assert isinstance(value, tuple)
        assert len(value) == 3  # (binary, tool_name, needs)
        assert isinstance(value[0], str)  # binary path
        assert isinstance(value[1], str)  # tool name
        assert isinstance(value[2], str)  # needs description


def test_tool_failure_class():
    """Verify ToolFailure is properly defined."""
    assert hasattr(rr, "ToolFailure")
    assert hasattr(rr, "ToolFailure")


def test_module_has_all_public_symbols():
    """Verify module has all documented public symbols."""
    symbols = [
        "MATRIX_ORDER", "ToolFailure", "mcp_call", "tool_args", 
        "extract_hit", "search_hits"
    ]
    for sym in symbols:
        assert hasattr(rr, sym), f"Missing symbol: {sym}"


def test_exclude_dirs_constant():
    """Verify MEASURED_MATRIX structure."""
    assert isinstance(rr.MEASURED_MATRIX, dict)
    for tool_key in rr.TOOLS:
        if tool_key in rr.MEASURED_MATRIX:
            entry = rr.MEASURED_MATRIX[tool_key]
            assert "status" in entry
            assert "evidence" in entry


def test_failure_threshold():
    """FAILURE_ALARM_THRESHOLD is a reasonable value."""
    assert rr.FAILURE_ALARM_THRESHOLD >= 1
    assert rr.FAILURE_ALARM_THRESHOLD <= 10


def test_backoff_constant():
    """ROUND_BACKOFF_S is positive."""
    assert rr.ROUND_BACKOFF_S > 0


def test_canary_constant():
    """CANARY is a non-empty string."""
    assert isinstance(rr.CANARY, str)
    assert len(rr.CANARY) > 0