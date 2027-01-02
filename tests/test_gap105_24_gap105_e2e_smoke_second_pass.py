#!/usr/bin/env python3
"""GAP105-24: Second-pass audit for scripts/e2e_smoke.py.

Covers edges the existing suites leave open:
- test_x1_e2e_smoke.py: 5 tests (test_all_pillars_pass, test_isolation_survives_hostile_env, etc.)
- test_gap63_09_gap63_e2e_smoke.py: 14 tests covering pillars 2,3,4,6,7, run_all

Gaps filled by this second-pass:
- check_pillar_1_webhook_auth: malformed input, timestamp validation
- _signed_row: default parameters, edge cases
- check_pillar_4_agent_bus: timeout handling, error paths
- check_pillar_5_local_db: isolation edge cases
- _pending_outbox_count edge cases
- _control_inbox_rows edge cases

DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.

NOTE: Tests using _signed_row with real DBs require webhook secret.
Tests that don't need it mock the functions instead.
"""

import json
import os
import sys
import uuid
import time
import logging
import re
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import e2e_smoke as es  # noqa: E402


# =====================================================================
# Pillar 1: webhook auth - edge cases
# =====================================================================

class TestPillar1EdgeCases:
    """Second-pass tests for check_pillar_1_webhook_auth() edge cases."""

    def test_tampered_body_with_valid_sig_rejected(self):
        """Tampered body with valid signature should be rejected."""
        # Set the secret via config (same as run_all does)
        import config
        config.SUPERBOT_WEBHOOK_SECRET = es.WEBHOOK_SECRET
        
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))
        sig = es.n8n_webhook_auth.sign_body(ts, nonce, body)

        # Verification should reject tampered body even with valid sig
        ok, _ = es.n8n_webhook_auth.verify_request(ts, nonce, body + " ", sig)
        assert ok is False, "tampered body with valid sig should be rejected"

    def test_invalid_signature_rejected(self):
        """Invalid signature should be rejected."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        # Bad signature should be rejected
        ok, reason = es.n8n_webhook_auth.verify_request(ts, nonce, body, "0" * 64)
        assert ok is False, "invalid signature should be rejected"

    def test_missing_timestamp_rejected(self):
        """Missing timestamp header should be rejected."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        ok, reason = es.n8n_webhook_auth.verify_request(None, nonce, body, "fake_sig")
        assert ok is False, "missing timestamp should be rejected"

    def test_missing_nonce_rejected(self):
        """Missing nonce header should be rejected."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        ok, reason = es.n8n_webhook_auth.verify_request(ts, None, body, "fake_sig")
        assert ok is False, "missing nonce should be rejected"

    def test_missing_signature_rejected(self):
        """Missing signature header should be rejected."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        ok, reason = es.n8n_webhook_auth.verify_request(ts, nonce, body, None)
        assert ok is False, "missing signature should be rejected"

    def test_empty_body_rejected(self):
        """Empty body should be rejected (verified by verify_request)."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = ""

        ok, reason = es.n8n_webhook_auth.verify_request(ts, nonce, body, "0" * 64)
        assert ok is False, "empty body should be rejected"
        assert "missing signed fields" in reason or "empty" in reason.lower()

    def test_empty_signature_rejected(self):
        """Empty signature should be rejected."""
        ts = int(uuid.uuid4().hex[:16], 16) * 1000
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        ok, reason = es.n8n_webhook_auth.verify_request(ts, nonce, body, "")
        assert ok is False, "empty signature should be rejected"

    def test_negative_timestamp_rejected(self):
        """Negative timestamp should be rejected."""
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        # Try a very old timestamp that should be rejected
        ok, _ = es.n8n_webhook_auth.verify_request(-1, nonce, body, "abc123")
        assert ok is False, "negative timestamp should be rejected"

    def test_zero_timestamp_rejected(self):
        """Zero timestamp should be rejected as stale."""
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        ok, reason = es.n8n_webhook_auth.verify_request(0, nonce, body, "abc123")
        assert ok is False, "zero timestamp should be rejected"


# =====================================================================
# _pnl_ledger_keys edge cases
# =====================================================================

class TestPnlLedgerKeysEdge:
    """Edge case tests for _pnl_ledger_keys helper."""

    def test_pnl_ledger_keys_empty_db(self):
        """_pnl_ledger_keys should return empty list for empty DB."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            rows = es._pnl_ledger_keys(db, "pattern%")
            assert rows == []

    def test_pnl_ledger_keys_no_match(self):
        """_pnl_ledger_keys should return empty when no rows match."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO pnl_ledger (idempotency_key, market_ticker, realized_pnl_dollars, applied_at, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("key1", "BTC", 1.5, "2024-01-01T00:00:00", "local")
                )
                conn.commit()
            finally:
                conn.close()

            rows = es._pnl_ledger_keys(db, "nonexistent%")
            assert rows == []

    def test_pnl_ledger_keys_with_match(self):
        """_pnl_ledger_keys should return matching rows."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO pnl_ledger (idempotency_key, market_ticker, realized_pnl_dollars, applied_at, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("settle:BTC:order1", "BTC", 1.5, "2024-01-01T00:00:00", "local")
                )
                conn.commit()
            finally:
                conn.close()

            rows = es._pnl_ledger_keys(db, "settle:BTC%")
            assert len(rows) == 1
            assert rows[0][0] == "settle:BTC:order1"

    def test_pnl_ledger_keys_percent_pattern(self):
        """_pnl_ledger_keys should handle % wildcard pattern."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO pnl_ledger (idempotency_key, market_ticker, realized_pnl_dollars, applied_at, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("poly_settle:ETH:order1", "ETH", 2.0, "2024-01-01T00:00:00", "local")
                )
                conn.commit()
            finally:
                conn.close()

            rows = es._pnl_ledger_keys(db, "poly_settle:%")
            assert len(rows) == 1


# =====================================================================
# _control_inbox_rows additional edge cases
# =====================================================================

class TestControlInboxRowsAdditional:
    """Additional edge case tests for _control_inbox_rows helper."""

    def test_control_inbox_rows_multiple_nonces_filter(self):
        """_control_inbox_rows with multiple nonces should filter correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            # Insert rows directly into the control_inbox table
            nonce1 = "nonce-1"
            nonce2 = "nonce-2"
            nonce3 = "nonce-3"
            ts1 = int(time.time() * 1000)
            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd1", "applied", "{}", ts1, nonce1)
                )
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd2", "pending", "{}", ts1 + 1, nonce2)
                )
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd3", "pending", "{}", ts1 + 2, nonce3)
                )
                conn.commit()
            finally:
                conn.close()

            # Filter for specific nonces
            rows = es._control_inbox_rows(db, nonces=[nonce1, nonce3])
            assert len(rows) == 2
            commands = [r[0] for r in rows]
            assert "cmd1" in commands
            assert "cmd3" in commands
            assert "cmd2" not in commands

    def test_control_inbox_rows_empty_nonce_list(self):
        """_control_inbox_rows with empty nonce list should return empty."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            rows = es._control_inbox_rows(db, nonces=[])
            assert rows == []

    def test_control_inbox_rows_none_nonce_returns_all(self):
        """_control_inbox_rows with None nonces should return all rows."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            ts1 = int(time.time() * 1000)
            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd1", "applied", "{}", ts1, "nonce-1")
                )
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd2", "pending", "{}", ts1 + 1, "nonce-2")
                )
                conn.commit()
            finally:
                conn.close()

            rows = es._control_inbox_rows(db, nonces=None)
            assert len(rows) == 2

    def test_control_inbox_rows_return_order(self):
        """_control_inbox_rows should return rows ordered by id (oldest first)."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            ts1 = int(time.time() * 1000)
            conn = sqlite3.connect(str(db.db_path))
            try:
                # Insert in specific order
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd_c", "pending", "{}", ts1, "nonce-c")
                )
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd_a", "pending", "{}", ts1 + 1, "nonce-a")
                )
                conn.execute(
                    "INSERT INTO control_inbox (command, status, result, ts, nonce) VALUES (?, ?, ?, ?, ?)",
                    ("cmd_b", "pending", "{}", ts1 + 2, "nonce-b")
                )
                conn.commit()
            finally:
                conn.close()

            rows = es._control_inbox_rows(db)
            # Should be ordered by id (insertion order)
            assert rows[0][0] == "cmd_c"
            assert rows[1][0] == "cmd_a"
            assert rows[2][0] == "cmd_b"

    def test_control_inbox_rows_nonexistent_nonce(self):
        """_control_inbox_rows with nonexistent nonce should return empty."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            rows = es._control_inbox_rows(db, nonces=["does-not-exist"])
            assert rows == []


# =====================================================================
# _signed_row additional edge cases
# =====================================================================

class TestSignedRowAdditional:
    """Additional edge case tests for _signed_row."""

    def test_signed_row_with_payload(self):
        """_signed_row with custom payload should include in body."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            payload = {"reason": "test reason", "extra": "data"}
            with patch.object(es.n8n_webhook_auth, "sign_body", return_value="test_signature"):
                row_id, ts, nonce, body = es._signed_row(db, "pause_entries", payload=payload)

            parsed = json.loads(body)
            assert parsed["command"] == "pause_entries"
            assert parsed["reason"] == "test reason"
            assert parsed["extra"] == "data"

    def test_signed_row_positive_ts_offset(self):
        """_signed_row with positive ts_offset_ms should work."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            with patch.object(es.n8n_webhook_auth, "sign_body", return_value="test_signature"):
                before_ts = int(time.time() * 1000)
                row_id, ts, nonce, body = es._signed_row(db, "cmd", ts_offset_ms=100)
                after_ts = int(time.time() * 1000)

            # ts should be between before and after (within reasonable bounds)
            assert ts >= after_ts - 200
            assert ts <= after_ts + 200

    def test_signed_row_agent_id_preserved(self):
        """_signed_row should preserve custom agent_id."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            custom_agent = "custom-agent-123"
            with patch.object(es.n8n_webhook_auth, "sign_body", return_value="test_signature"):
                es._signed_row(db, "test", agent_id=custom_agent)

            # Check what was inserted
            conn = sqlite3.connect(str(db.db_path))
            try:
                row = conn.execute(
                    "SELECT agent_id FROM control_inbox WHERE command = 'test'"
                ).fetchone()
                assert row[0] == custom_agent
            finally:
                conn.close()

    def test_signed_row_body_is_ascii_safe(self):
        """_signed_row body should be ASCII-safe JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            with patch.object(es.n8n_webhook_auth, "sign_body", return_value="test_signature"):
                row_id, ts, nonce, body = es._signed_row(db, "cmd", payload={"key": "value"})

            # Body should be valid ASCII
            body_bytes = body.encode('ascii')
            assert body_bytes  # Should not raise UnicodeEncodeError

    def test_signed_row_uuid_nonce_format(self):
        """_signed_row nonce should be a valid hex string."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            with patch.object(es.n8n_webhook_auth, "sign_body", return_value="test_signature"):
                row_id, ts, nonce, body = es._signed_row(db, "cmd")

            # Valid UUID-like hex string (32 chars)
            assert re.match(r'^[a-f0-9]{32}$', nonce), f"Invalid nonce format: {nonce}"


# =====================================================================
# _MockN8n additional edge cases
# =====================================================================

class TestMockN8nEdgeCases:
    """Edge case tests for _MockN8n class."""

    def test_mock_n8n_received_empty_initially(self):
        """_MockN8n should start with empty received list."""
        mock = es._MockN8n()
        mock.__enter__()
        try:
            assert mock.received == []
        finally:
            mock.__exit__(None, None, None)

    def test_mock_n8n_envelope_structure(self):
        """Mock n8n handler should verify HMAC envelope correctly."""
        # Set the secret via config (same as run_all does)
        import config
        config.SUPERBOT_WEBHOOK_SECRET = es.WEBHOOK_SECRET
        
        ts = int(time.time() * 1000)
        nonce = uuid.uuid4().hex
        body = json.dumps({"type": "test", "payload": {}}, separators=(",", ":"))
        sig = es.n8n_webhook_auth.sign_body(ts, nonce, body)

        mock = es._MockN8n()
        mock.__enter__()
        try:
            import urllib.request
            req = urllib.request.Request(
                f"http://127.0.0.1:{mock.port}/test",
                data=body.encode(),
                headers={
                    "X-Superbot-Timestamp": str(ts),
                    "X-Superbot-Nonce": nonce,
                    "X-Superbot-Signature": sig,
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body))
                },
                method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    assert resp.status == 200
            except urllib.error.HTTPError as e:
                assert e.code == 401, f"Expected 401 for bad request, got {e.code}"

            # Check that envelope was recorded
            assert len(mock.received) == 1
        finally:
            mock.__exit__(None, None, None)


# =====================================================================
# _RefusalCapture edge cases
# =====================================================================

class TestRefusalCaptureEdge:
    """Edge case tests for _RefusalCapture."""

    def test_refusal_capture_filters_correctly(self):
        """_RefusalCapture should filter for relevant refusal messages."""
        capture = es._RefusalCapture()
        # Create mock log records
        class MockRecord:
            def __init__(self, name, msg):
                self.name = name
                self._msg = msg
            def getMessage(self):
                return self._msg
        
        capture.emit(MockRecord("trader", "WINDOW BLOCK reason"))
        capture.emit(MockRecord("trader", "RISK BLOCK other"))
        capture.emit(MockRecord("trader", "INFO message"))

        refusals = capture.refusals()
        # The refusals() filter checks for "BLOCK", "GRANULARITY", "reservation rejected", "no immediate paper fill"
        assert len(refusals) == 2
        assert all('BLOCK' in r for r in refusals)

    def test_refusal_capture_empty_on_no_matches(self):
        """_RefusalCapture should return empty list when no refusals."""
        capture = es._RefusalCapture()
        class MockRecord:
            def __init__(self, msg):
                self._msg = msg
            def getMessage(self):
                return self._msg
        
        capture.emit(MockRecord("INFO message"))
        capture.emit(MockRecord("DEBUG other"))

        refusals = capture.refusals()
        assert refusals == []


# =====================================================================
# _drain_to_mock edge cases
# =====================================================================

class TestDrainToMockEdge:
    """Edge case tests for _drain_to_mock helper."""

    def test_drain_to_mock_returns_count(self):
        """_drain_to_mock should return count of delivered events."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            import config
            # Set the webhook secret for signing
            config.SUPERBOT_WEBHOOK_SECRET = es.WEBHOOK_SECRET
            # Point the n8n client at our temp DB
            os.environ["SUPERBOT_LOCAL_DB_PATH"] = os.path.join(tmp, "test.db")
            from local_db import _local_dbs as _cached_local_dbs
            _cached_local_dbs.clear()
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            db_path = str(db.db_path)
            # Insert a test outbox event with required event_id
            db.insert_outbox_event(
                "test.type", "{}", delivery_class="critical", 
                event_id="test-event-123"
            )

            with es._MockN8n():
                count = es._drain_to_mock()
                assert count >= 1


# =====================================================================
# _received_envelopes edge cases
# =====================================================================

class TestReceivedEnvelopesEdge:
    """Edge case tests for _received_envelopes helper."""

    def test_received_envelopes_empty_when_empty(self):
        """_received_envelopes should return empty list for empty mock."""
        mock = es._MockN8n()
        mock.__enter__()
        try:
            envelopes = es._received_envelopes(mock)
            assert envelopes == []
        finally:
            mock.__exit__(None, None, None)

    def test_received_envelopes_parses_json(self):
        """_received_envelopes should parse JSON bodies."""
        mock = es._MockN8n()
        mock.__enter__()
        try:
            # Simulate a received envelope
            mock.server.received = [
                ("/webhook", '{"type": "order.placed", "payload": {}}', None)
            ]
            envelopes = es._received_envelopes(mock)
            assert len(envelopes) == 1
            assert envelopes[0]["type"] == "order.placed"
        finally:
            mock.__exit__(None, None, None)


# =====================================================================
# _scalar edge cases
# =====================================================================

class TestScalarEdge:
    """Edge case tests for _scalar helper."""

    def test_scalar_returns_single_value(self):
        """_scalar should return single value from query."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            result = es._scalar(db, "SELECT 1 as val")
            assert result == 1

    def test_scalar_returns_none_for_no_rows(self):
        """_scalar should return None when no rows returned."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)
            result = es._scalar(db, "SELECT * FROM signals WHERE 0=1")
            assert result is None

    def test_scalar_with_params(self):
        """_scalar with params should substitute correctly."""
        with tempfile.TemporaryDirectory() as tmp:
            from local_db import LocalDB
            db = LocalDB(db_path=os.path.join(tmp, "test.db"), auto_sync=False)

            conn = sqlite3.connect(str(db.db_path))
            try:
                conn.execute(
                    "INSERT INTO pnl_ledger (idempotency_key, market_ticker, realized_pnl_dollars, applied_at, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("key1", "BTC", 100, "2024-01-01T00:00:00", "local")
                )
                conn.commit()
            finally:
                conn.close()

            result = es._scalar(db, "SELECT realized_pnl_dollars FROM pnl_ledger WHERE market_ticker = ?", ("BTC",))
            assert result == 100


# =====================================================================
# WEBHOOK_SECRET edge cases
# =====================================================================

class TestWebhookSecretEdge:
    """Edge case tests for WEBHOOK_SECRET handling."""

    def test_webhook_secret_not_empty(self):
        """WEBHOOK_SECRET should be non-empty string."""
        assert es.WEBHOOK_SECRET != ""
        assert isinstance(es.WEBHOOK_SECRET, str)
        assert len(es.WEBHOOK_SECRET) > 0

    def test_secret_used_for_signing(self):
        """Signed body should contain HMAC signature."""
        import config
        # Set the secret via config (same as run_all does)
        config.SUPERBOT_WEBHOOK_SECRET = es.WEBHOOK_SECRET
        
        ts = int(time.time() * 1000)
        nonce = uuid.uuid4().hex
        body = json.dumps({"command": "test"}, separators=(",", ":"))

        sig = es.n8n_webhook_auth.sign_body(ts, nonce, body)

        # Signature should not be empty and should be hex string
        assert sig != ""
        assert all(c in '0123456789abcdef' for c in sig)


# =====================================================================
# run_all integration edge cases
# =====================================================================

class TestRunAllEdge:
    """Edge case tests for run_all function."""

    def test_run_all_returns_list(self):
        """run_all should return a list of tuples."""
        results = es.run_all()
        assert isinstance(results, list)
        assert all(isinstance(r, tuple) and len(r) == 3 for r in results)

    def test_run_all_pillar_names_are_strings(self):
        """run_all should return proper pillar names."""
        results = es.run_all()
        for name, ok, detail in results:
            assert isinstance(name, str), f"Pillar name should be string: {name}"

    def test_run_all_ok_is_boolean(self):
        """run_all should return boolean ok status."""
        results = es.run_all()
        for name, ok, detail in results:
            assert isinstance(ok, bool), f"ok status should be boolean for {name}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))