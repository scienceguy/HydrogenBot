"""Unit tests for log_sanitizer.SanitizingFormatter (GH-merge 2026-12-04)."""

import logging

from log_sanitizer import SanitizingFormatter


def _format(message: str) -> str:
    fmt = SanitizingFormatter("%(message)s")
    return fmt.format(logging.LogRecord("t", logging.INFO, "p", 1, message, (), None))


def test_redacts_keyed_amounts_and_tokens():
    out = _format("equity=56.78 cash: 90.12 session_pnl: -4.56 api_key=abc123")
    assert "56.78" not in out and "equity=[REDACTED]" in out
    assert "90.12" not in out and "cash: [REDACTED]" in out
    assert "-4.56" not in out and "session_pnl: [REDACTED]" in out
    assert "abc123" not in out and "api_key=[REDACTED]" in out


def test_redacts_dollar_amounts_and_auth_header():
    out = _format("amount=$12.34 Authorization: Bearer supersecret")
    assert "12.34" not in out and "$[REDACTED]" in out
    assert "supersecret" not in out
    assert "Authorization: Bearer [REDACTED]" in out


def test_leaves_ordinary_text_untouched():
    text = "cycle complete: 3 signals evaluated, 1 order placed"
    assert _format(text) == text