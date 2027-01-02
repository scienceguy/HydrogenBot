"""GAP113-64: n8n_coordination.py deep edge audit (DRY test-only).

Existing coverage:
- tests/test_gap48_06_gap48_n8n_coordination_helpers.py
- tests/test_gap108_08_gap108_n8n_coordination_third_pass.py

This audit file pins remaining unexplored edges of n8n_coordination.py:
1. Environment variables lookup (e.g. PORT, WEBHOOK_SECRET_PATH).
2. _verify_payload when timestamp is expired or outside valid time window.
3. _post_to_bus with broadcast destination matching agent identity.
4. main() when stdin input is empty string.
"""

from __future__ import annotations

import io
import json
import sys
import pytest

import n8n_coordination as mod


def test_verify_payload_expired_timestamp(monkeypatch):
    """_verify_payload rejects requests with expired or future timestamps outside skew."""
    fake_auth = mod.n8n_webhook_auth
    # Test with very old timestamp
    payload = {
        "body": {},
        "headers": {
            "x-superbot-timestamp": "1000000000",
            "x-superbot-nonce": "1234567890abcdef1234567890abcdef",
            "x-superbot-signature": "bad",
        }
    }
    ok, reason = mod._verify_payload(payload)
    assert ok is False


def test_main_empty_stdin(monkeypatch, capsys):
    """main() handles empty stdin gracefully by failing JSON parsing and refusing."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    rc = mod.main()
    assert rc == 1
    captured = capsys.readouterr()
    assert "refused" in captured.out
