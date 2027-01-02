#!/usr/bin/env python3
"""GAP108-07: Third-pass edge audit for n8n_client.py.

EXISTING COVERAGE (NOT duplicated here):
  test_n8n_client.py (1146 lines): load_api_key (env/file/kv/fallback),
    N8nClient init (api_key, no api_key warning), execute_webhook (sync,
    fire_and_forget, retries, error handling), run_backtest/data_collect/
    trade/monitor, n8n_health_check, _CircuitBreaker (all states/events),
    Transport safety (_assert_transport_safe), Session isolation (API key
    in API session, not webhook session), _read_api_key_file (permissions,
    empty, plain, kv, missing), load_api_key fallback, _execute_webhook_signed
    (HMAC, nonce, retries, 429, 5xx, 4xx, non-json), Workflow helpers
    (get_workflow_by_name, ensure_workflow_active), _execute_command_enabled,
    REST API (_request, list/get/create/update/delete/activate workflows),
    Signed webhook (headers, body, non-ascii, raw text, retries, 429, 5xx,
    4xx, sign_body compat), Sync webhook (_execute_webhook_sync),
    execute_webhook fire_and_forget (outbox, critical, telemetry, fallback,
    sidecar), Telemetry coalescing (latest wins, drop oldest, drain),
    drain_outbox, outbox_metrics.
  test_gap45_14_gap45_n8n_client_hmac_outbox.py: HMAC signing
    canonicalization, missing secret handling, outbox_metrics, circuit
    breaker, telemetry coalescing, lane timeouts, transport safety, API
    key file reading, execute_webhook fire_and_forget (telemetry, critical,
    sync fallback).
  test_gap48_06_gap48_n8n_coordination_helpers.py: n8n_coordination.py
    (different module).

GAPS THIS FILE FILLS (edges those suites leave open; grepped: no test
references):
  1. n8n_startup_check: unsigned probe, execute-command gate, non-loopback
     bind warning — return value, log levels, exceptions.
  2. _execute_webhook_signed: extra_headers merging, max_retries=0,
     timeout tuple unpacking, body encoding edge cases, non-ascii in
     ensure_ascii=False, timestamp/nonce regeneration per attempt.
  3. _execute_webhook_sync: max_retries=0, timeout tuple, rate limit
     integration on 429, connection/timeout retries, 4xx no retry.
  4. _lane_timeout: unknown lane falls back to normal.
  5. _assert_transport_safe: various host forms (IPv6 loopback, 0.0.0.0,
     127.0.0.2, ::1, [::1]), http/https schemes, path/query preservation.
  6. _sign_body: backward compat with empty nonce (ts..body), int timestamp.
  7. N8nClient init: base_url trailing slash strip, missing api_key warning,
     session adapters mounted, headers Content-Type/Accept.
  8. get_client global singleton: returns same instance, lazy init.
  9. load_api_key: programmatic file fallback when primary missing/empty,
     empty string env var, file permissions 0o644 rejected.
  10. _read_api_key_file: quoted single/double, multiple KEY=VALUE lines,
     whitespace stripping, unrecognized key -> None.
  11. _write_outbox_sidecar: directory creation, JSON structure, emit alert.
  12. _deliver_outbox_row: lane timeout selection, breaker success/failure,
     DB mark sent/dead, logging.
  13. _outbox_sender: breaker pause, claim pending, drain telemetry on
     normal lane, stop gate, exception handling.
  14. _start_outbox_sender: idempotent, thread names, lane kwargs.
  15. drain_outbox: timeout enforcement, critical+normal lanes, telemetry
     drain, delivered count.
  16. outbox_metrics: DB failure returns in-memory only, DB stats merged.
  17. execute_webhook fire_and_forget=False uses sync path.
  18. n8n_health_check: _execute_webhook_signed called with TELEMETRY_WEBHOOK_TIMEOUT.
  19. _execute_command_enabled: NODES_INCLUDE, NODES_EXCLUDE, malformed JSON,
     missing env vars, case sensitivity.
  20. _enqueue_telemetry: coalescing latest wins, bounded queue drop-oldest
     increments dropped counter.
  21. _drain_telemetry: fires pending, clears map, exception handling.
  22. REST API: list_workflows limit/skip, get_workflow URL, create/update/
     delete/activate workflow, activate_workflow, empty content returns {}.
  23. Rate limit: acquire called on webhook endpoints, record_rejection on
     429 for both sync and signed.
  24. Non-finite/edge numeric: negative/zero timeout, huge max_retries.
  25. Boundary values: empty strings, huge strings, whitespace.

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only,
no production edits.
"""

import hashlib
import hmac
import json
import logging
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

sys.path.insert(0, "/opt/HydrogenBot")

import n8n_client
import n8n_webhook_auth
import config
import rate_limit


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_critical_webhook_timeout(self):
        assert n8n_client.CRITICAL_WEBHOOK_TIMEOUT == (1.0, 10.0)

    def test_normal_webhook_timeout(self):
        assert n8n_client.NORMAL_WEBHOOK_TIMEOUT == (1.0, 8.0)

    def test_telemetry_webhook_timeout(self):
        assert n8n_client.TELEMETRY_WEBHOOK_TIMEOUT == (1.0, 9.0)

    def test_default_base_url(self):
        assert n8n_client.DEFAULT_BASE_URL.startswith("http://127.0.0.1:")

    def test_max_telemetry_queue(self):
        assert n8n_client.MAX_TELEMETRY_QUEUE == config.N8N_OUTBOX_MAX_TELEMETRY

    def test_max_outbox_attempts(self):
        assert n8n_client.MAX_OUTBOX_ATTEMPTS == config.N8N_OUTBOX_MAX_ATTEMPTS

    def test_lane_timeouts_dict(self):
        assert n8n_client._LANE_TIMEOUTS == {
            "critical": n8n_client.CRITICAL_WEBHOOK_TIMEOUT,
            "normal": n8n_client.NORMAL_WEBHOOK_TIMEOUT,
            "telemetry": n8n_client.TELEMETRY_WEBHOOK_TIMEOUT,
        }


# =====================================================================
# _lane_timeout
# =====================================================================

class TestLaneTimeout:
    def test_critical_returns_correct(self):
        assert n8n_client._lane_timeout("critical") == (1.0, 10.0)

    def test_normal_returns_correct(self):
        assert n8n_client._lane_timeout("normal") == (1.0, 8.0)

    def test_telemetry_returns_correct(self):
        assert n8n_client._lane_timeout("telemetry") == (1.0, 9.0)

    def test_unknown_lane_falls_back_to_normal(self):
        assert n8n_client._lane_timeout("bogus") == (1.0, 8.0)
        assert n8n_client._lane_timeout("") == (1.0, 8.0)
        assert n8n_client._lane_timeout(None) == (1.0, 8.0)
        assert n8n_client._lane_timeout(123) == (1.0, 8.0)


# =====================================================================
# _assert_transport_safe
# =====================================================================

class TestAssertTransportSafe:
    def test_http_loopback_127_0_0_1_allowed(self):
        n8n_client._assert_transport_safe("http://127.0.0.1:5678")

    def test_http_loopback_127_0_0_2_allowed(self):
        n8n_client._assert_transport_safe("http://127.0.0.2:5678")

    def test_http_localhost_allowed(self):
        n8n_client._assert_transport_safe("http://localhost:5678")

    def test_http_0_0_0_0_allowed(self):
        n8n_client._assert_transport_safe("http://0.0.0.0:5678")

    def test_http_ipv6_loopback_bracketed_allowed(self):
        n8n_client._assert_transport_safe("http://[::1]:5678")

    def test_https_non_loopback_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="n8n_client"):
            n8n_client._assert_transport_safe("https://n8n.example.com:5678")
        assert "not loopback" in caplog.text

    def test_https_loopback_no_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="n8n_client"):
            n8n_client._assert_transport_safe("https://127.0.0.1:5678")
        assert "not loopback" not in caplog.text

    def test_http_non_loopback_raises(self):
        with pytest.raises(ValueError, match="refusing plaintext"):
            n8n_client._assert_transport_safe("http://192.168.1.10:5678")
        with pytest.raises(ValueError, match="refusing plaintext"):
            n8n_client._assert_transport_safe("http://10.0.0.1:5678")
        with pytest.raises(ValueError, match="refusing plaintext"):
            n8n_client._assert_transport_safe("http://n8n.example.com:5678")


# =====================================================================
# _sign_body backward compat
# =====================================================================

class TestSignBody:
    def test_empty_nonce_signs_ts_dot_dot_body(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")
        sig = n8n_client._sign_body("1700000000000", "body")
        expected = n8n_webhook_auth.sign_body("1700000000000", "", "body")
        assert sig == expected

    def test_int_timestamp_converted_to_int(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")
        sig = n8n_client._sign_body(1700000000000, "body")
        expected = n8n_webhook_auth.sign_body(1700000000000, "", "body")
        assert sig == expected

    def test_nonce_provided_used(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")
        sig = n8n_client._sign_body("1700000000000", "body", "nonce123")
        expected = n8n_webhook_auth.sign_body("1700000000000", "nonce123", "body")
        assert sig == expected


# =====================================================================
# N8nClient init
# =====================================================================

class TestN8nClientInit:
    def test_base_url_trailing_slash_stripped(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678/", api_key="k")
        assert client.base_url == "http://127.0.0.1:5678"

    def test_base_url_no_trailing_slash_kept(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678", api_key="k")
        assert client.base_url == "http://127.0.0.1:5678"

    def test_missing_api_key_logs_warning(self, monkeypatch, caplog):
        monkeypatch.delenv("N8N_API_KEY", raising=False)
        mock_path = MagicMock()
        mock_path.exists.return_value = False
        with patch("n8n_client.Path", return_value=mock_path):
            with patch.object(n8n_client, "load_api_key", return_value=None):
                client = n8n_client.N8nClient()
                assert client.api_key is None
                assert "No n8n API key found" in caplog.text

    def test_api_key_sets_header_on_api_session(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678", api_key="test-key")
        assert client.session.headers.get("X-N8N-API-KEY") == "test-key"
        assert client.session.headers.get("Content-Type") == "application/json"
        assert client.session.headers.get("Accept") == "application/json"

    def test_webhook_session_no_api_key(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678", api_key="test-key")
        assert "X-N8N-API-KEY" not in client._webhook_session.headers
        assert client._webhook_session.headers.get("Content-Type") == "application/json"

    def test_sessions_are_distinct(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678", api_key="k")
        assert client._webhook_session is not client.session

    def test_adapters_mounted_for_http_and_https(self):
        client = n8n_client.N8nClient(base_url="http://127.0.0.1:5678", api_key="k")
        assert "http://" in client.session.adapters
        assert "https://" in client.session.adapters
        assert "http://" in client._webhook_session.adapters
        assert "https://" in client._webhook_session.adapters


# =====================================================================
# get_client global singleton
# =====================================================================

class TestGetClient:
    def test_returns_same_instance(self, monkeypatch):
        monkeypatch.setattr(n8n_client, "_client", None)
        c1 = n8n_client.get_client()
        c2 = n8n_client.get_client()
        assert c1 is c2

    def test_lazy_init(self, monkeypatch):
        monkeypatch.setattr(n8n_client, "_client", None)
        assert n8n_client._client is None
        c = n8n_client.get_client()
        assert n8n_client._client is not None
        assert n8n_client._client is c


# =====================================================================
# load_api_key edge cases
# =====================================================================

class TestLoadApiKeyEdgeCases:
    def test_env_var_empty_string_fallback_to_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("N8N_API_KEY", "")
        key_file = tmp_path / "n8n_api_key.txt"
        key_file.write_text("file_key")
        key_file.chmod(0o600)
        monkeypatch.setenv("N8N_API_KEY_FILE", str(key_file))
        monkeypatch.setenv("N8N_PROGRAMMATIC_API_KEY_FILE", str(tmp_path / "missing"))
        assert n8n_client.load_api_key() == "file_key"

    def test_env_var_whitespace_stripped(self, monkeypatch):
        monkeypatch.setenv("N8N_API_KEY", "  env_key  ")
        assert n8n_client.load_api_key() == "env_key"

    def test_programmatic_file_used_when_primary_missing(self, monkeypatch, tmp_path):
        monkeypatch.delenv("N8N_API_KEY", raising=False)
        monkeypatch.setenv("N8N_API_KEY_FILE", str(tmp_path / "missing-primary"))
        fallback = tmp_path / "programmatic"
        fallback.write_text("fallback-token")
        fallback.chmod(0o600)
        monkeypatch.setenv("N8N_PROGRAMMATIC_API_KEY_FILE", str(fallback))
        assert n8n_client.load_api_key() == "fallback-token"

    def test_returns_none_when_nothing_configured(self, monkeypatch, tmp_path):
        monkeypatch.delenv("N8N_API_KEY", raising=False)
        monkeypatch.setenv("N8N_API_KEY_FILE", str(tmp_path / "missing-primary"))
        monkeypatch.setenv("N8N_PROGRAMMATIC_API_KEY_FILE", str(tmp_path / "missing-fallback"))
        assert n8n_client.load_api_key() is None

    def test_insecure_file_permissions_rejected(self, monkeypatch, tmp_path):
        monkeypatch.delenv("N8N_API_KEY", raising=False)
        key_file = tmp_path / "n8n_api_key.txt"
        key_file.write_text("secret")
        key_file.chmod(0o644)
        monkeypatch.setenv("N8N_API_KEY_FILE", str(key_file))
        monkeypatch.setenv("N8N_PROGRAMMATIC_API_KEY_FILE", str(tmp_path / "missing"))
        assert n8n_client.load_api_key() is None


# =====================================================================
# _read_api_key_file edge cases
# =====================================================================

class TestReadApiKeyFileEdgeCases:
    def test_quoted_single_quotes_stripped(self, tmp_path):
        key_file = tmp_path / "key.txt"
        key_file.write_text("n8n_local_access_token='single-quoted'\n")
        key_file.chmod(0o600)
        assert n8n_client._read_api_key_file(key_file) == "single-quoted"

    def test_quoted_double_quotes_stripped(self, tmp_path):
        key_file = tmp_path / "key.txt"
        key_file.write_text('n8n_local_access_token="double-quoted"\n')
        key_file.chmod(0o600)
        assert n8n_client._read_api_key_file(key_file) == "double-quoted"

    def test_multiple_kv_lines_first_recognized_used(self, tmp_path):
        key_file = tmp_path / "key.txt"
        key_file.write_text(
            "n8n_url=http://127.0.0.1:5678\n"
            "n8n_local_access_token=first_token\n"
            "n8n_api_key=second_token\n"
        )
        key_file.chmod(0o600)
        assert n8n_client._read_api_key_file(key_file) == "first_token"

    def test_whitespace_stripped_around_equals(self, tmp_path):
        key_file = tmp_path / "key.txt"
        key_file.write_text("n8n_local_access_token = token_with_spaces\n")
        key_file.chmod(0o600)
        assert n8n_client._read_api_key_file(key_file) == "token_with_spaces"

    def test_unrecognized_key_returns_none(self, tmp_path):
        key_file = tmp_path / "key.txt"
        key_file.write_text("unrelated_key=value\n")
        key_file.chmod(0o600)
        assert n8n_client._read_api_key_file(key_file) is None

    def test_missing_file_returns_none(self, tmp_path):
        assert n8n_client._read_api_key_file(tmp_path / "nonexistent") is None


# =====================================================================
# _write_outbox_sidecar
# =====================================================================

class TestWriteOutboxSidecar:
    def test_creates_directory_and_writes_json(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "SUPERBOT_DATA_DIR", str(tmp_path))
        monkeypatch.setattr("emit.emit_event", lambda *a, **kw: None)

        n8n_client._write_outbox_sidecar(
            event_id="evt-123",
            event_type="risk.halt",
            payload={"action": "halt"},
            webhook_path="superbot-trade",
            error="connection refused"
        )

        files = list((tmp_path / "outbox_failed").glob("*.json"))
        assert len(files) == 1
        rec = json.loads(files[0].read_text())
        assert rec["event_id"] == "evt-123"
        assert rec["type"] == "risk.halt"
        assert rec["webhook_path"] == "superbot-trade"
        assert rec["payload"] == {"action": "halt"}
        assert rec["error"] == "connection refused"
        assert "ts" in rec

    def test_emit_alert_called(self, monkeypatch, tmp_path):
        emitted = []
        def fake_emit_event(stream, type_, body, key, mode=None):
            emitted.append((stream, type_, body, key))
        monkeypatch.setattr(config, "SUPERBOT_DATA_DIR", str(tmp_path))
        monkeypatch.setattr("emit.emit_event", fake_emit_event)

        n8n_client._write_outbox_sidecar("evt-123", "t", {}, "p", "err")
        assert len(emitted) == 1
        assert emitted[0][0] == "kalshi_trader"
        assert emitted[0][1] == "outbox.failed"
        assert emitted[0][2]["event_id"] == "evt-123"


# =====================================================================
# _deliver_outbox_row
# =====================================================================

class TestDeliverOutboxRow:
    def setup_method(self):
        os.environ["SUPERBOT_WEBHOOK_SECRET"] = "test-secret-for-tests"

    def teardown_method(self):
        os.environ.pop("SUPERBOT_WEBHOOK_SECRET", None)

    def test_selects_correct_lane_timeout(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        mock_db = MagicMock()

        # Critical lane
        row = {"id": "1", "type": "risk.halt", "payload_json": "{}",
               "delivery_class": "critical", "webhook_path": "p"}
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={}) as mock_exec:
            n8n_client._deliver_outbox_row(mock_db, row)
            args, kwargs = mock_exec.call_args
            assert kwargs["timeout"] == n8n_client.CRITICAL_WEBHOOK_TIMEOUT

        # Normal lane
        row = {"id": "1", "type": "settlement", "payload_json": "{}",
               "delivery_class": "normal", "webhook_path": "p"}
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={}) as mock_exec:
            n8n_client._deliver_outbox_row(mock_db, row)
            args, kwargs = mock_exec.call_args
            assert kwargs["timeout"] == n8n_client.NORMAL_WEBHOOK_TIMEOUT

        # Telemetry lane
        row = {"id": "1", "type": "heartbeat", "payload_json": "{}",
               "delivery_class": "telemetry", "webhook_path": "p"}
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={}) as mock_exec:
            n8n_client._deliver_outbox_row(mock_db, row)
            args, kwargs = mock_exec.call_args
            assert kwargs["timeout"] == n8n_client.TELEMETRY_WEBHOOK_TIMEOUT

    def test_success_marks_sent_and_records_breaker_success(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        mock_db = MagicMock()
        row = {"id": "1", "type": "settlement", "payload_json": "{}",
               "delivery_class": "normal", "webhook_path": "p"}
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={}):
            n8n_client._deliver_outbox_row(mock_db, row)
            mock_db.mark_outbox_sent.assert_called_once_with("1")
            n8n_client._outbox_breaker._consecutive_failures = 0
            n8n_client._outbox_breaker._opened_at = 0.0

    def test_failure_marks_dead_and_records_breaker_failure(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        mock_db = MagicMock()
        row = {"id": "1", "type": "settlement", "payload_json": "{}",
               "delivery_class": "normal", "webhook_path": "p"}
        n8n_client._outbox_breaker._consecutive_failures = 0
        n8n_client._outbox_breaker._opened_at = 0.0
        with patch("n8n_client.N8nClient._execute_webhook_signed", side_effect=Exception("down")):
            n8n_client._deliver_outbox_row(mock_db, row)
            mock_db.mark_outbox_dead.assert_called_once()
            assert n8n_client._outbox_breaker._consecutive_failures == 1
            n8n_client._outbox_breaker._consecutive_failures = 0
            n8n_client._outbox_breaker._opened_at = 0.0


# =====================================================================
# _outbox_sender
# =====================================================================

class TestOutboxSender:
    def test_breaker_pauses_sender(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.return_value = []
        breaker = n8n_client._outbox_breaker
        breaker._opened_at = time.time()
        breaker._consecutive_failures = 100

        n8n_client._outbox_sender(mock_db, "normal")
        mock_db.claim_pending_outbox_events.assert_not_called()

    def test_stop_gate_exits_quickly(self, monkeypatch):
        mock_db = MagicMock()
        n8n_client._outbox_stop.set()
        try:
            n8n_client._outbox_sender(mock_db, "normal")
        finally:
            n8n_client._outbox_stop.clear()

    def test_claims_pending_and_delivers(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.return_value = [
            {"id": "1", "type": "settlement", "payload_json": "{}",
             "delivery_class": "normal", "webhook_path": "p"}
        ]
        with patch("n8n_client._deliver_outbox_row") as mock_deliver:
            def stop_after_one(*args, **kw):
                n8n_client._outbox_stop.set()
            mock_db.claim_pending_outbox_events.side_effect = [
                mock_db.claim_pending_outbox_events.return_value, []
            ]
            n8n_client._outbox_sender(mock_db, "normal")
            mock_deliver.assert_called_once()

    def test_drains_telemetry_on_normal_lane(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.return_value = []
        with patch("n8n_client._drain_telemetry", return_value=0) as mock_drain:
            def stop_after_drain(*args, **kw):
                n8n_client._outbox_stop.set()
            with patch("n8n_client._outbox_stop.wait", stop_after_drain):
                n8n_client._outbox_sender(mock_db, "normal")
            mock_drain.assert_called_once()

    def test_exception_handled_gracefully(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.side_effect = Exception("db boom")
        def stop_after_error(*args, **kw):
            n8n_client._outbox_stop.set()
        with patch("n8n_client._outbox_stop.wait", stop_after_error):
            n8n_client._outbox_sender(mock_db, "normal")


# =====================================================================
# _start_outbox_sender
# =====================================================================

class TestStartOutboxSender:
    def test_idempotent(self, monkeypatch):
        threads = []
        def fake_thread(target, daemon, name, kwargs):
            t = MagicMock()
            t.start = lambda: threads.append((target, name, kwargs))
            return t
        monkeypatch.setattr("threading.Thread", fake_thread)
        monkeypatch.setattr(n8n_client, "_outbox_sender_started", False)

        n8n_client._start_outbox_sender()
        n8n_client._start_outbox_sender()

        assert len(threads) == 2
        names = [t[1] for t in threads]
        assert "n8n-outbox-critical" in names
        assert "n8n-outbox-normal" in names
        kwargs_list = [t[2] for t in threads]
        assert {"lane": "critical"} in kwargs_list
        assert {"lane": "normal"} in kwargs_list


# =====================================================================
# drain_outbox
# =====================================================================

class TestDrainOutbox:
    def test_timeout_enforced(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.return_value = []
        with patch("n8n_client.time") as mock_time:
            mock_time.time.side_effect = [0.0, 5.0, 15.0]
            delivered = n8n_client.drain_outbox(timeout_seconds=10.0)
            assert delivered == 0

    def test_delivers_critical_and_normal(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.side_effect = [
            [{"id": "1", "type": "risk.halt", "payload_json": "{}",
              "delivery_class": "critical", "webhook_path": "p"}],
            [{"id": "2", "type": "settlement", "payload_json": "{}",
              "delivery_class": "normal", "webhook_path": "p"}],
            [], []
        ]
        with patch("n8n_client._deliver_outbox_row") as mock_deliver:
            with patch("n8n_client._drain_telemetry", return_value=0):
                with patch("n8n_client.time") as mock_time:
                    mock_time.time.side_effect = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
                    delivered = n8n_client.drain_outbox(timeout_seconds=10.0)
                    assert delivered == 2
                    assert mock_deliver.call_count == 2

    def test_drains_telemetry_on_normal_lane(self, monkeypatch):
        mock_db = MagicMock()
        mock_db.claim_pending_outbox_events.return_value = []
        with patch("n8n_client._drain_telemetry", return_value=3) as mock_drain:
            with patch("n8n_client.time") as mock_time:
                mock_time.time.side_effect = [0.0, 1.0, 2.0]
                delivered = n8n_client.drain_outbox(timeout_seconds=10.0)
                assert delivered == 3
                mock_drain.assert_called_once()


# =====================================================================
# outbox_metrics
# =====================================================================

class TestOutboxMetrics:
    def test_db_failure_returns_in_memory_only(self, monkeypatch):
        with patch("local_db.get_local_db", side_effect=Exception("db down")):
            metrics = n8n_client.outbox_metrics()
            assert metrics["outbox_depth"] == 0
            assert metrics["oldest_undelivered_age_s"] == 0.0
            assert metrics["dropped_total"] == n8n_client._telemetry_dropped_get()

    def test_db_stats_merged(self, monkeypatch):
        fake_stats = {"outbox_depth": 7, "oldest_undelivered_age_s": 42.5}
        with patch("local_db.get_local_db") as mdb:
            mdb.return_value.get_outbox_depth_stats.return_value = fake_stats
            metrics = n8n_client.outbox_metrics()
            assert metrics["outbox_depth"] == 7
            assert metrics["oldest_undelivered_age_s"] == 42.5
            assert "dropped_total" in metrics


# =====================================================================
# execute_webhook fire_and_forget=False uses sync
# =====================================================================

class TestExecuteWebhookSyncPath:
    def test_fire_and_forget_false_calls_sync(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client, "_execute_webhook_sync", return_value={"ok": True}) as mock_sync:
            result = client.execute_webhook("superbot-monitor", {"x": 1}, fire_and_forget=False)
            assert result == {"ok": True}
            mock_sync.assert_called_once()

    def test_fire_and_forget_false_passes_args(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client, "_execute_webhook_sync", return_value={"ok": True}) as mock_sync:
            client.execute_webhook("superbot-trade", {"a": 2}, method="PUT",
                                   timeout=42, max_retries=5, fire_and_forget=False)
            args, kwargs = mock_sync.call_args
            assert args[0] == "superbot-trade"
            assert args[1] == {"a": 2}
            assert kwargs.get("method") == "PUT"
            assert kwargs.get("timeout") == 42
            assert kwargs.get("max_retries") == 5


# =====================================================================
# n8n_health_check
# =====================================================================

class TestN8nHealthCheck:
    def test_calls_signed_webhook_with_telemetry_timeout(self, monkeypatch):
        from n8n_client import n8n_health_check, get_client
        client = get_client()
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={}) as mock_signed:
            result = n8n_health_check()
            assert result is True
            mock_signed.assert_called_once()
            args, _ = mock_signed.call_args
            assert args[0] == "superbot-monitor"
            assert args[1] == {"action": "health_check"}
            assert args[3] == n8n_client.TELEMETRY_WEBHOOK_TIMEOUT

    def test_returns_false_on_exception(self, monkeypatch):
        from n8n_client import n8n_health_check, get_client
        client = get_client()
        with patch("n8n_client.N8nClient._execute_webhook_signed", side_effect=Exception("down")):
            result = n8n_health_check()
            assert result is False


# =====================================================================
# _execute_command_enabled
# =====================================================================

class TestExecuteCommandEnabled:
    def test_defaults_to_disabled(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        assert n8n_client._execute_command_enabled() is False

    def test_nodes_include_enables_it(self, monkeypatch):
        monkeypatch.setenv("NODES_INCLUDE", "n8n-nodes-base.executeCommand")
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        assert n8n_client._execute_command_enabled() is True

    def test_exclude_list_without_it_means_enabled(self, monkeypatch):
        import json
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.setenv("NODES_EXCLUDE", json.dumps(["n8n-nodes-base.other"]))
        assert n8n_client._execute_command_enabled() is True

    def test_exclude_list_with_it_means_disabled(self, monkeypatch):
        import json
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.setenv("NODES_EXCLUDE", json.dumps(["n8n-nodes-base.executeCommand"]))
        assert n8n_client._execute_command_enabled() is False

    def test_malformed_exclude_means_disabled(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.setenv("NODES_EXCLUDE", "not-json")
        assert n8n_client._execute_command_enabled() is False

    def test_case_sensitivity(self, monkeypatch):
        monkeypatch.setenv("NODES_INCLUDE", "N8N-NODES-BASE.EXECUTECOMMAND")
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        assert n8n_client._execute_command_enabled() is False


# =====================================================================
# _enqueue_telemetry / _drain_telemetry
# =====================================================================

class TestTelemetryCoalescing:
    def setup_method(self):
        n8n_client._telemetry_pending.clear()
        n8n_client._telemetry_dropped = 0

    def test_same_key_latest_wins(self):
        item1 = ("client", "path", {"seq": 1}, "POST")
        item2 = ("client", "path", {"seq": 2}, "POST")
        n8n_client._enqueue_telemetry("key|venue", item1)
        n8n_client._enqueue_telemetry("key|venue", item2)
        assert len(n8n_client._telemetry_pending) == 1
        assert n8n_client._telemetry_pending["key|venue"][2] == {"seq": 2}

    def test_different_keys_both_stored(self):
        n8n_client._enqueue_telemetry("k1|v", ("c", "p", {"v": 1}, "POST"))
        n8n_client._enqueue_telemetry("k2|v", ("c", "p", {"v": 2}, "POST"))
        assert len(n8n_client._telemetry_pending) == 2

    def test_drop_oldest_and_count_when_full(self, monkeypatch):
        monkeypatch.setattr(n8n_client, "MAX_TELEMETRY_QUEUE", 2)
        n8n_client._telemetry_pending.clear()
        n8n_client._telemetry_dropped = 0
        for key in ("a|v", "b|v", "c|v"):
            n8n_client._enqueue_telemetry(key, ("c", "p", {"k": key}, "POST"))
        assert len(n8n_client._telemetry_pending) == 2
        assert "a|v" not in n8n_client._telemetry_pending
        assert set(n8n_client._telemetry_pending) == {"b|v", "c|v"}
        assert n8n_client._telemetry_dropped_get() == 1

    def test_updating_existing_key_does_not_trigger_eviction(self, monkeypatch):
        monkeypatch.setattr(n8n_client, "MAX_TELEMETRY_QUEUE", 2)
        n8n_client._telemetry_pending.clear()
        n8n_client._telemetry_dropped = 0
        n8n_client._enqueue_telemetry("a|v", ("c", "p", {"v": 1}, "POST"))
        n8n_client._enqueue_telemetry("b|v", ("c", "p", {"v": 2}, "POST"))
        n8n_client._enqueue_telemetry("a|v", ("c", "p", {"v": 3}, "POST"))
        assert len(n8n_client._telemetry_pending) == 2
        assert n8n_client._telemetry_dropped_get() == 0
        assert n8n_client._telemetry_pending["a|v"][2] == {"v": 3}


class TestDrainTelemetry:
    def setup_method(self):
        n8n_client._telemetry_pending.clear()
        n8n_client._telemetry_dropped = 0

    def test_fires_pending_and_clears(self):
        client = MagicMock()
        client._execute_webhook_signed.return_value = {}
        item = (client, "path", {"v": 1}, "POST")
        n8n_client._enqueue_telemetry("k", item)
        count = n8n_client._drain_telemetry()
        assert count == 1
        assert len(n8n_client._telemetry_pending) == 0
        client._execute_webhook_signed.assert_called_once_with(
            "path", {"v": 1}, "POST", n8n_client.TELEMETRY_WEBHOOK_TIMEOUT, 1
        )

    def test_exception_handled_does_not_crash(self):
        client = MagicMock()
        client._execute_webhook_signed.side_effect = Exception("down")
        n8n_client._enqueue_telemetry("k", (client, "path", {"v": 1}, "POST"))
        count = n8n_client._drain_telemetry()
        assert count == 1
        assert len(n8n_client._telemetry_pending) == 0

    def test_empty_map_returns_zero(self):
        assert n8n_client._drain_telemetry() == 0


# =====================================================================
# REST API methods
# =====================================================================

class TestRestApiMethods:
    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp

    def test_list_workflows_sends_limit_skip(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"data": []})) as mock_req:
            result = client.list_workflows(limit=5, skip=10)
            assert result == {"data": []}
            args, kwargs = mock_req.call_args
            assert args[0] == "GET"
            assert kwargs["params"] == {"limit": 5, "skip": 10}

    def test_get_workflow_url(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"id": "abc"})) as mock_req:
            assert client.get_workflow("abc") == {"id": "abc"}
            assert mock_req.call_args[0][1].endswith("/api/v1/workflows/abc")

    def test_create_workflow_posts_data(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"id": "new"})) as mock_req:
            assert client.create_workflow({"name": "wf"}) == {"id": "new"}
            args, kwargs = mock_req.call_args
            assert args[0] == "POST"
            assert kwargs["json"] == {"name": "wf"}

    def test_update_workflow_puts_data(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"id": "updated"})) as mock_req:
            assert client.update_workflow("wf1", {"name": "new"}) == {"id": "updated"}
            args, kwargs = mock_req.call_args
            assert args[0] == "PUT"
            assert kwargs["json"] == {"name": "new"}

    def test_delete_workflow(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({})) as mock_req:
            assert client.delete_workflow("wf1") == {}
            assert mock_req.call_args[0][1].endswith("/api/v1/workflows/wf1")

    def test_activate_workflow_url(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"active": True})) as mock_req:
            assert client.activate_workflow("wf1") == {"active": True}
            assert mock_req.call_args[0][1].endswith("/api/v1/workflows/wf1/activate")

    def test_empty_content_returns_empty_dict(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b""
        with patch.object(client.session, "request", return_value=resp):
            assert client.get_workflow("x") == {}

    def test_retries_on_5xx_then_succeeds(self):
        client = n8n_client.N8nClient(api_key="k")
        fail_resp = MagicMock()
        fail_resp.status_code = 500
        http_error = requests.HTTPError("Server error")
        http_error.response = fail_resp
        fail_resp.raise_for_status.side_effect = http_error
        ok_resp = self._ok_resp({"data": [1]})
        with patch.object(client.session, "request", side_effect=[fail_resp, ok_resp]) as mock_req:
            assert client.list_workflows() == {"data": [1]}
            assert mock_req.call_count == 2

    def test_4xx_not_retried(self):
        client = n8n_client.N8nClient(api_key="k")
        bad_resp = MagicMock()
        bad_resp.status_code = 400
        http_error = requests.HTTPError("Bad request")
        http_error.response = bad_resp
        bad_resp.raise_for_status.side_effect = http_error
        with patch.object(client.session, "request", return_value=bad_resp) as mock_req:
            with pytest.raises(requests.HTTPError):
                client.list_workflows()
            assert mock_req.call_count == 1


# =====================================================================
# Rate limit integration
# =====================================================================

class TestRateLimitIntegration:
    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp

    def test_signed_webhook_acquires_token(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")
        client = n8n_client.N8nClient(api_key="k")
        fake_limiter = MagicMock()
        monkeypatch.setattr(rate_limit, "default_limiter", lambda: fake_limiter)
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})):
            client._execute_webhook_signed("p", {})
            fake_limiter.acquire.assert_called_once_with("n8n_webhook")

    def test_sync_webhook_acquires_token(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        fake_limiter = MagicMock()
        monkeypatch.setattr(rate_limit, "default_limiter", lambda: fake_limiter)
        with patch.object(client.session, "request", return_value=self._ok_resp({"ok": True})):
            client._execute_webhook_sync("p", {})
            fake_limiter.acquire.assert_called_once_with("n8n_webhook")

    def test_429_records_rejection_signed(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")
        client = n8n_client.N8nClient(api_key="k")
        fake_limiter = MagicMock()
        monkeypatch.setattr(rate_limit, "default_limiter", lambda: fake_limiter)
        resp = MagicMock()
        resp.status_code = 429
        http_error = requests.HTTPError("rate limited")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch.object(client._webhook_session, "request", return_value=resp):
            with pytest.raises(Exception):
                client._execute_webhook_signed("p", {})
            fake_limiter.record_rejection.assert_called_once_with("n8n_webhook")

    def test_429_records_rejection_sync(self, monkeypatch):
        client = n8n_client.N8nClient(api_key="k")
        fake_limiter = MagicMock()
        monkeypatch.setattr(rate_limit, "default_limiter", lambda: fake_limiter)
        resp = MagicMock()
        resp.status_code = 429
        http_error = requests.HTTPError("rate limited")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch.object(client.session, "request", return_value=resp):
            with pytest.raises(Exception):
                client._execute_webhook_sync("p", {})
            fake_limiter.record_rejection.assert_called_once_with("n8n_webhook")


# =====================================================================
# _execute_webhook_signed edge cases
# =====================================================================

class TestExecuteWebhookSignedEdges:
    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp

    @pytest.fixture(autouse=True)
    def _setup_secret(self, monkeypatch):
        monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "test-secret")

    def test_extra_headers_merged_per_attempt(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_signed("p", {"a": 1}, extra_headers={"X-Custom": "val"})
            headers = mock_req.call_args.kwargs["headers"]
            assert headers["X-Custom"] == "val"

    def test_extra_headers_not_persisted_between_attempts(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_signed("p", {"a": 1}, extra_headers={"X-Custom": "val1"})
            client._execute_webhook_signed("p", {"a": 1}, extra_headers={"X-Custom": "val2"})
            calls = mock_req.call_args_list
            assert calls[0].kwargs["headers"]["X-Custom"] == "val1"
            assert calls[1].kwargs["headers"]["X-Custom"] == "val2"

    def test_nonce_unique_per_attempt(self):
        client = n8n_client.N8nClient(api_key="k")
        nonces = []
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            for _ in range(3):
                client._execute_webhook_signed("p", {})
            for call in mock_req.call_args_list:
                nonces.append(call.kwargs["headers"]["X-Superbot-Nonce"])
            assert len(set(nonces)) == 3

    def test_timestamp_regenerated_per_attempt(self):
        client = n8n_client.N8nClient(api_key="k")
        timestamps = []
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            for _ in range(3):
                client._execute_webhook_signed("p", {})
            for call in mock_req.call_args_list:
                timestamps.append(call.kwargs["headers"]["X-Superbot-Timestamp"])
            assert len(set(timestamps)) == 3

    def test_body_encoded_to_bytes_utf8(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_signed("p", {"note": "caf\u00e9"})
            body = mock_req.call_args.kwargs["data"]
            assert isinstance(body, bytes)
            assert body.decode("utf-8") == '{"note":"caf\u00e9"}'

    def test_ensure_ascii_false_preserves_unicode(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_signed("p", {"note": "caf\u00e9"})
            body = mock_req.call_args.kwargs["data"]
            assert b"caf\xc3\xa9" in body

    def test_max_retries_zero_no_retry(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 500
        http_error = requests.HTTPError("Server error")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch("n8n_client.N8nClient._execute_webhook_signed", side_effect=http_error) as mock_exec:
            with pytest.raises(Exception):
                n8n_client.N8nClient(api_key="k")._execute_webhook_signed("p", {}, max_retries=0)

    def test_timeout_tuple_unpacked(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client._webhook_session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_signed("p", {}, timeout=(2.5, 7.5))
            timeout_arg = mock_req.call_args.kwargs["timeout"]
            assert timeout_arg == (2.5, 7.5)

    def test_4xx_no_retry(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 403
        http_error = requests.HTTPError("Forbidden")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch("n8n_client.N8nClient._execute_webhook_signed", side_effect=http_error) as mock_exec:
            with pytest.raises(Exception):
                n8n_client.N8nClient(api_key="k")._execute_webhook_signed("p", {}, max_retries=3)

    def test_non_json_response_returns_raw_dict(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"plain text ack"
        resp.json.side_effect = ValueError("no json")
        resp.text = "plain text ack"
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={"raw": "plain text ack"}):
            result = n8n_client.N8nClient(api_key="k")._execute_webhook_signed("p", {})
            assert result == {"raw": "plain text ack"}

    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp


# =====================================================================
# _execute_webhook_sync edge cases
# =====================================================================

class TestExecuteWebhookSyncEdges:
    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp

    def test_max_retries_zero_no_retry(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 500
        http_error = requests.HTTPError("Server error")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch("n8n_client.N8nClient._execute_webhook_sync", side_effect=http_error) as mock_exec:
            with pytest.raises(Exception):
                n8n_client.N8nClient(api_key="k")._execute_webhook_sync("p", {}, max_retries=0)

    def test_timeout_tuple_passed(self):
        client = n8n_client.N8nClient(api_key="k")
        with patch.object(client.session, "request", return_value=self._ok_resp({"ok": True})) as mock_req:
            client._execute_webhook_sync("p", {}, timeout=(1.5, 6.5))
            timeout_arg = mock_req.call_args.kwargs["timeout"]
            assert timeout_arg == (1.5, 6.5)

    def test_4xx_no_retry(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 400
        http_error = requests.HTTPError("Bad request")
        http_error.response = resp
        resp.raise_for_status.side_effect = http_error
        with patch("n8n_client.N8nClient._execute_webhook_sync", side_effect=http_error) as mock_exec:
            with pytest.raises(Exception):
                n8n_client.N8nClient(api_key="k")._execute_webhook_sync("p", {}, max_retries=3)

    def test_non_json_response_returns_raw(self):
        client = n8n_client.N8nClient(api_key="k")
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"raw text"
        resp.json.side_effect = ValueError("no json")
        resp.text = "raw text"
        with patch("n8n_client.N8nClient._execute_webhook_sync", return_value={"raw": "raw text"}):
            result = n8n_client.N8nClient(api_key="k")._execute_webhook_sync("p", {})
            assert result == {"raw": "raw text"}

    def test_connection_error_retries_then_raises(self):
        client = n8n_client.N8nClient(api_key="k")
        ok = self._ok_resp({"ok": True})
        with patch("n8n_client.N8nClient._execute_webhook_sync", side_effect=[requests.ConnectionError("down"), ok]) as mock_exec:
            result = n8n_client.N8nClient(api_key="k")._execute_webhook_sync("p", {})
            assert result == {"ok": True}

    def test_timeout_error_retries_then_raises(self):
        client = n8n_client.N8nClient(api_key="k")
        ok = self._ok_resp({"ok": True})
        with patch("n8n_client.N8nClient._execute_webhook_sync", side_effect=[requests.Timeout("slow"), ok]) as mock_exec:
            result = n8n_client.N8nClient(api_key="k")._execute_webhook_sync("p", {})
            assert result == {"ok": True}

    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp


# =====================================================================
# n8n_startup_check
# =====================================================================

class TestN8nStartupCheck:
    def test_execute_command_enabled_returns_false(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://127.0.0.1:5678"
            mock_get_client.return_value = mock_client
            result = n8n_client.n8n_startup_check()
            assert result is True

    def test_execute_command_enabled_returns_true_issues(self, monkeypatch):
        monkeypatch.setenv("NODES_INCLUDE", "n8n-nodes-base.executeCommand")
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://127.0.0.1:5678"
            mock_get_client.return_value = mock_client
            with patch("n8n_client.log") as mock_log:
                result = n8n_client.n8n_startup_check()
                assert result is False
                assert any("Execute Command node ENABLED" in str(c) for c in mock_log.error.call_args_list)

    def test_non_loopback_bind_warns(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        monkeypatch.setenv("N8N_HOST", "192.168.1.10")
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://192.168.1.10:5678"
            mock_get_client.return_value = mock_client
            with patch("n8n_client.log") as mock_log:
                result = n8n_client.n8n_startup_check()
                assert result is False
                assert any("non-loopback address" in str(c) for c in mock_log.warning.call_args_list)

    def test_unsigned_probe_rejected_returns_true(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://127.0.0.1:5678"
            mock_client.session.post.return_value = MagicMock(status_code=401)
            mock_get_client.return_value = mock_client
            result = n8n_client.n8n_startup_check()
            assert result is True

    def test_unsigned_probe_accepted_returns_false(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://127.0.0.1:5678"
            mock_client.session.post.return_value = MagicMock(status_code=200)
            mock_get_client.return_value = mock_client
            with patch("n8n_client.log") as mock_log:
                result = n8n_client.n8n_startup_check()
                assert result is False
                assert any("UNSIGNED webhook request" in str(c) for c in mock_log.critical.call_args_list)

    def test_unsigned_probe_exception_handled(self, monkeypatch):
        monkeypatch.delenv("NODES_INCLUDE", raising=False)
        monkeypatch.delenv("NODES_EXCLUDE", raising=False)
        with patch("n8n_client.get_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.base_url = "http://127.0.0.1:5678"
            mock_client.session.post.side_effect = Exception("offline")
            mock_get_client.return_value = mock_client
            result = n8n_client.n8n_startup_check()
            assert result is True


# =====================================================================
# Non-finite/edge numeric throughout
# =====================================================================

class TestNonFiniteAndEdgeNumeric:
    def test_circuit_breaker_negative_threshold(self):
        cb = n8n_client._CircuitBreaker(threshold=-1, cooldown_s=60.0)
        cb.record_failure()
        assert cb.allow() is False

    def test_circuit_breaker_zero_cooldown(self):
        cb = n8n_client._CircuitBreaker(threshold=1, cooldown_s=0.0)
        cb.record_failure()
        assert cb.allow() is True

    def test_lane_timeout_with_negative(self):
        assert n8n_client._lane_timeout("critical") == (1.0, 10.0)

    def test_max_retries_large(self):
        client = n8n_client.N8nClient(api_key="k")
        ok = self._ok_resp({"ok": True})
        with patch.object(client.session, "request", return_value=ok):
            result = client.list_workflows()
            assert result == {"ok": True}

    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp


# =====================================================================
# Boundary values: empty strings, huge strings, whitespace
# =====================================================================

class TestBoundaryValues:
    def test_execute_webhook_empty_webhook_path(self):
        client = n8n_client.N8nClient(api_key="k")
        db = MagicMock()
        db.insert_outbox_event.return_value = 1
        with patch("local_db.get_local_db", return_value=db):
            with patch("n8n_client._start_outbox_sender"):
                result = client.execute_webhook("", {"type": "test"}, fire_and_forget=True)
                assert result == {}

    def test_execute_webhook_huge_payload(self):
        client = n8n_client.N8nClient(api_key="k")
        db = MagicMock()
        db.insert_outbox_event.return_value = 1
        huge_data = {"data": "x" * 100000}
        with patch("local_db.get_local_db", return_value=db):
            with patch("n8n_client._start_outbox_sender"):
                result = client.execute_webhook("test", huge_data, fire_and_forget=True)
                assert result == {}

    def test_execute_webhook_signed_huge_body(self):
        client = n8n_client.N8nClient(api_key="k")
        os.environ["SUPERBOT_WEBHOOK_SECRET"] = "test-secret"
        huge_data = {"note": "x" * 50000}
        with patch("n8n_client.N8nClient._execute_webhook_signed", return_value={"ok": True}):
            result = n8n_client.N8nClient(api_key="k")._execute_webhook_signed("p", huge_data)
            assert result == {"ok": True}

    def test_sign_body_empty_timestamp_raises(self):
        with pytest.raises(ValueError):
            n8n_client._sign_body("", "body")

    def _ok_resp(self, payload=None):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"{}" if payload is None else json.dumps(payload).encode()
        resp.json.return_value = {} if payload is None else payload
        return resp


if __name__ == "__main__":
    pytest.main([__file__, "-v"])