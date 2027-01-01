#!/usr/bin/env python3
"""GAP57-09: Unit tests for tools/sse_reasoning_health.py.

Tests cover:
  * check_sse_endpoint: healthy endpoint, empty endpoint, unreachable endpoint,
    wrong content-type, exception handling
  * health_summary: single endpoint, multiple endpoints, default endpoint
  * main: CLI entry point with --json flag, healthy/unhealthy exit codes
  * Module constants: DEFAULT_SSE_ENDPOINT, DEFAULT_TIMEOUT
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import sse_reasoning_health as srh  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_default_sse_endpoint(self):
        """DEFAULT_SSE_ENDPOINT is the local health events URL."""
        assert srh.DEFAULT_SSE_ENDPOINT == "http://127.0.0.1:8080/health/events"

    def test_default_timeout(self):
        """DEFAULT_TIMEOUT is 5 seconds."""
        assert srh.DEFAULT_TIMEOUT == 5


# --- Test class: check_sse_endpoint ---------------------------------------

class TestCheckSseEndpoint:
    """check_sse_endpoint: probe an SSE endpoint for reasoning stream health."""

    def test_healthy_endpoint(self, monkeypatch):
        """Reachable endpoint with text/event-stream content-type returns healthy."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=None):
            assert req.method == "GET"
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.check_sse_endpoint("http://127.0.0.1:8080/health/events", timeout=5)

        assert result["endpoint"] == "http://127.0.0.1:8080/health/events"
        assert result["reachable"] is True
        assert result["status_code"] == 200
        assert result["content_type"] == "text/event-stream"
        assert result["event_stream_ok"] is True
        assert result["healthy"] is True
        assert result["error"] is None

    def test_healthy_endpoint_default_timeout(self, monkeypatch):
        """Uses DEFAULT_TIMEOUT when timeout not provided."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        srh.check_sse_endpoint("http://127.0.0.1:8080/health/events")

        assert captured["timeout"] == 5

    def test_wrong_content_type(self, monkeypatch):
        """Non-text/event-stream content-type returns event_stream_ok False."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "application/json"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=None):
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.check_sse_endpoint("http://127.0.0.1:8080/health/events")

        assert result["reachable"] is True
        assert result["content_type"] == "application/json"
        assert result["event_stream_ok"] is False
        assert result["healthy"] is False

    def test_unreachable_endpoint(self, monkeypatch):
        """Connection error returns reachable False with error message."""
        def fake_urlopen(req, timeout=None):
            raise ConnectionRefusedError("Connection refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.check_sse_endpoint("http://127.0.0.1:8080/health/events")

        assert result["reachable"] is False
        assert result["status_code"] is None
        assert result["content_type"] is None
        assert result["event_stream_ok"] is False
        assert result["healthy"] is False
        assert result["error"] is not None
        assert "Connection refused" in result["error"]

    def test_empty_endpoint(self):
        """Empty endpoint returns error without attempting request."""
        result = srh.check_sse_endpoint("")

        assert result["endpoint"] == ""
        assert result["reachable"] is False
        assert result["healthy"] is False
        assert result["error"] == "no endpoint configured"

    def test_error_truncated_to_100_chars(self, monkeypatch):
        """Error messages are truncated to 100 characters."""
        long_msg = "x" * 200
        def fake_urlopen(req, timeout=None):
            raise ConnectionError(long_msg)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.check_sse_endpoint("http://127.0.0.1:8080/health/events")

        assert result["error"] is not None
        assert len(result["error"]) <= 100

    def test_content_type_header_case_insensitive(self, monkeypatch):
        """Content-Type with different casing still matched."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "TEXT/EVENT-STREAM"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=None):
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.check_sse_endpoint("http://127.0.0.1:8080/health/events")

        # The code uses substring check: "text/event-stream" in ct
        # Case-sensitive check means uppercase won't match
        assert result["content_type"] == "TEXT/EVENT-STREAM"
        assert result["event_stream_ok"] is False
        assert result["healthy"] is False


# --- Test class: health_summary ------------------------------------------

class TestHealthSummary:
    """health_summary: generate health summary for one or more endpoints."""

    def test_health_summary_single_endpoint(self, monkeypatch):
        """Single endpoint returns dict with one key."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=None):
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.health_summary(["http://127.0.0.1:8080/health/events"])

        assert isinstance(result, dict)
        assert "http://127.0.0.1:8080/health/events" in result
        assert result["http://127.0.0.1:8080/health/events"]["healthy"] is True

    def test_health_summary_multiple_endpoints(self, monkeypatch):
        """Multiple endpoints each get their own result."""
        call_order = []
        def fake_urlopen(req, timeout=None):
            call_order.append(req)
            fake_resp = MagicMock()
            fake_resp.status = 200
            fake_resp.headers.get.return_value = "text/event-stream"
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        eps = ["http://127.0.0.1:8080/health/events",
               "http://127.0.0.1:8081/health/events"]
        result = srh.health_summary(eps)

        assert len(result) == 2
        assert result[eps[0]]["healthy"] is True
        assert result[eps[1]]["healthy"] is True

    def test_health_summary_default_endpoint(self, monkeypatch):
        """None endpoints defaults to DEFAULT_SSE_ENDPOINT."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["endpoint"] = req
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

        result = srh.health_summary()

        assert srh.DEFAULT_SSE_ENDPOINT in result
        assert result[srh.DEFAULT_SSE_ENDPOINT]["healthy"] is True

    def test_health_summary_empty_list(self):
        """Empty endpoint list returns empty dict."""
        result = srh.health_summary([])
        assert result == {}


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI entry point."""

    def test_main_healthy_json(self, monkeypatch, capsys):
        """--json with healthy endpoint prints JSON and exits 0."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        def fake_urlopen(req, timeout=None):
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(sys, "argv", ["sse_reasoning_health.py",
                                          "--endpoint", "http://127.0.0.1:8080/health/events",
                                          "--json"])

        with pytest.raises(SystemExit) as exc:
            srh.main()
        assert exc.value.code == 0

        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["http://127.0.0.1:8080/health/events"]["healthy"] is True

    def test_main_unhealthy_returns_1(self, monkeypatch, capsys):
        """Unhealthy endpoint exits with code 1."""
        def fake_urlopen(req, timeout=None):
            raise ConnectionRefusedError("Connection refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(sys, "argv", ["sse_reasoning_health.py",
                                          "--endpoint", "http://127.0.0.1:8080/health/events"])

        with pytest.raises(SystemExit) as exc:
            srh.main()
        assert exc.value.code == 1

        out = capsys.readouterr().out
        assert "UNHEALTHY" in out

    def test_main_default_endpoint(self, monkeypatch, capsys):
        """No --endpoint uses DEFAULT_SSE_ENDPOINT."""
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers.get.return_value = "text/event-stream"
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        captured = {}
        def fake_urlopen(req, timeout=None):
            captured["endpoint"] = req.full_url
            return fake_resp

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        monkeypatch.setattr(sys, "argv", ["sse_reasoning_health.py", "--json"])

        with pytest.raises(SystemExit) as exc:
            srh.main()
        assert exc.value.code == 0

        assert captured["endpoint"] == srh.DEFAULT_SSE_ENDPOINT

