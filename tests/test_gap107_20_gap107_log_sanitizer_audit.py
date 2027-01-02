#!/usr/bin/env python3
"""GAP107-20: log_sanitizer.py - EDGE audit beyond the existing suites.

Existing coverage (NOT duplicated):
  tests/test_log_sanitizer.py (3): keyed amounts/tokens, dollar amounts/auth
      header, plain text untouched.
  tests/test_gap46_11_gap46_log_sanitizer_redaction.py (33): every secret
      label (api_key ... credentials, refresh/api token, n8n key, account id),
      every auth header (bearer/x-api-key/proxy-authorization/x-n8n-api-key),
      text preservation (plain/ticker/market data/log levels), dollar amounts
      (plain/negative/comma), keyed amounts (cash/balance/equity/session_pnl
      + quoted-not-redacted), empty/None messages, multiple secrets, and
      traceback raise redaction (double-quote variants).

This file fills ONLY the edges those leave open (EP/BVA/error-guessing; the
module has no CLI/process exit surface - it is a logging.Formatter, exercised
via LogRecord):

  GAP/current-behavior pins (documented, not asserted as contracts):
  1. NON-FINITE leaks: "balance: NaN/Infinity/-Infinity/nan" are NOT redacted
     (the amount regex requires digits; a non-finite token passes through).
  2. SCIENTIFIC NOTATION leaks the exponent: "equity: 1e3" ->
     "equity: [REDACTED]e3" (mantissa redacted, "e3" visible); "1.5e-3" and
     "1E+3" behave the same.
  3. LEADING-DOT off-by-one leaks: "$.5" / "$-.5" are NOT redacted (the
     dollar regex requires a leading digit).
  4. MALFORMED double sign leaks: "balance: --5" is NOT redacted.
  5. KEY-SPELLING variant leaks: "session pnl: 5" (space, not underscore) is
     NOT redacted - the keyed regex keys on the literal "session_pnl".
  6. TRACEBACK CLOSING DELIMITER EATEN: "raise ValueError('password: hunter2')"
     -> "raise ValueError('password: [REDACTED]" - the trailing "'" and ")"
     are lost (the traceback pass restores them, but the follow-up
     _SENSITIVE_FIELD pass then swallows them as part of the value).
  7. DELIMITER STOPS THE VALUE: "password: a,b" -> "password: [REDACTED],b"
     - comma/semicolon/brace terminate the value by design, so a secret
     containing one leaks the tail after it (documented delimiter boundary).

  CONTROLS (must redact - BVA huge/tiny/negative, valid escapes, unicode,
  whitespace, multiline, equals-not-a-delimiter):
  8. huge/tiny/negative dollar and keyed amounts redact ($0, $007,
     $0.0000001, 20-digit, $-0.5; balance: 0/-0/20-digit, equity: 0.0000001)
  9. escaped-quote values and quoted values containing spaces redact
  10. unicode secret redacts (built from unicode escapes; this file stays ASCII)
  11. tab separators and whitespace-only value redact; multiline secret redacts
      in place without touching other lines; "password: x=y" redacts fully
      (equals is not a delimiter)

DRY-only: pure fixtures (LogRecord + formatter), tmp_path-free, no network/
keys/services, no production source edits. ASCII-only source; unicode built at
runtime from escapes.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

TOOL_PATH = Path("/opt/HydrogenBot/log_sanitizer.py")
_spec = importlib.util.spec_from_file_location("gap107_log_sanitizer", TOOL_PATH)
ls = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ls)

# Built at runtime from escapes so this file stays ASCII-only.
_UNICODE_SECRET = "p\u00e4ss\u2019word"


def _fmt(msg: str) -> str:
    """Run the sanitizer over a log message (no args, no exception info)."""
    record = logging.LogRecord("n", logging.INFO, "p", 1, msg, None, None)
    return ls.SanitizingFormatter().format(record)


# ---------------------------------------------------------------------------
# GAP/current-behavior pins: non-finite, scientific notation, leading dot,
# double sign, key-spelling variant, traceback delimiter eaten, delimiters
# ---------------------------------------------------------------------------

class TestNonFiniteAndNotationGaps:
    def test_non_finite_keyed_amounts_leak(self):
        # GAP: NaN/Infinity/-Infinity/nan are not redacted - the amount regex
        # requires digits, so a non-finite sentinel passes through untouched.
        for msg in ("balance: NaN", "balance: Infinity", "balance: -Infinity",
                    "balance: nan"):
            assert _fmt(msg) == msg

    def test_scientific_notation_exponent_leaks(self):
        # GAP: the mantissa is redacted but the exponent ("e3"/"e-3"/"E+3")
        # stays visible - a partial leak for scientific-notation amounts.
        assert _fmt("equity: 1e3") == "equity: [REDACTED]e3"
        assert _fmt("balance: 1.5e-3") == "balance: [REDACTED]e-3"
        assert _fmt("cash: 1E+3") == "cash: [REDACTED]E+3"


class TestDollarOffByOneAndMalformedGaps:
    def test_leading_dot_dollar_not_redacted(self):
        # GAP/off-by-one: "$.5" and "$-.5" need a leading digit, so they leak.
        assert _fmt("$.5") == "$.5"
        assert _fmt("$-.5") == "$-.5"

    def test_double_sign_keyed_not_redacted(self):
        # GAP/malformed: "--5" has a double sign the optional single [+-]? does
        # not consume, so the whole token passes through.
        assert _fmt("balance: --5") == "balance: --5"


class TestKeySpellingVariantGap:
    def test_space_variant_session_pnl_not_redacted(self):
        # GAP/key spelling: the keyed regex keys on the literal "session_pnl";
        # a space variant "session pnl" leaks its value.
        assert _fmt("session pnl: 5") == "session pnl: 5"


class TestTracebackClosingDelimiterEatenGap:
    def test_traceback_single_quote_loses_closing_delimiter(self):
        # GAP: the traceback pass restores the closing "'" + ")", but the
        # follow-up _SENSITIVE_FIELD pass re-matches and swallows them as part
        # of the value, so the formatted traceback loses its closing delimiter.
        assert _fmt("raise ValueError('password: hunter2')") == (
            "raise ValueError('password: [REDACTED]")

    def test_traceback_double_quote_loses_closing_delimiter(self):
        # GAP: same loss with double quotes.
        assert _fmt('raise ValueError("password: hunter2")') == (
            'raise ValueError("password: [REDACTED]')


class TestDelimiterStopsValue:
    def test_comma_semicolon_brace_terminate_value(self):
        # Documented delimiter boundary: the value pattern excludes , ; } so a
        # secret containing one leaks the tail after it (current behavior).
        assert _fmt("password: a,b") == "password: [REDACTED],b"
        assert _fmt("password: a;b") == "password: [REDACTED];b"
        assert _fmt("password: a}b") == "password: [REDACTED]}b"


# ---------------------------------------------------------------------------
# CONTROLS: BVA huge/tiny/negative, valid escapes, unicode, whitespace, multiline
# ---------------------------------------------------------------------------

class TestBvaHugeTinyNegativeRedacted:
    def test_huge_tiny_negative_dollar_redacted(self):
        # BVA: zero, leading zeros, tiny fractions, 20-digit and negative-signed
        # dollar amounts all redact (the regex has no length/exponent limit).
        for msg in ("$0", "$007", "$0.0000001",
                    "$12345678901234567890", "$-0.5"):
            assert _fmt(msg) == "$[REDACTED]"

    def test_huge_tiny_negative_keyed_redacted(self):
        # BVA on the keyed side: zero, negative zero, 20 digits, tiny fraction.
        for msg in ("balance: 0", "balance: -0",
                    "balance: 99999999999999999999", "equity: 0.0000001"):
            assert _fmt(msg) == msg.split(":")[0] + ": [REDACTED]"


class TestQuotedEscapeAndUnicodeControls:
    def test_escaped_quote_values_redacted(self):
        # Escaped quotes inside a quoted value are part of the value and redact.
        assert _fmt('password: "a\\"b"') == "password: [REDACTED]"
        assert _fmt("password: 'it\\'s'") == "password: [REDACTED]"

    def test_quoted_value_with_spaces_redacted(self):
        # A quoted value containing spaces is one value and redacts fully.
        assert _fmt("password: 'a b c'") == "password: [REDACTED]"
        assert _fmt('password: "a b"') == "password: [REDACTED]"

    def test_unicode_secret_redacted(self):
        # Non-ASCII secrets redact (built from escapes; source stays ASCII).
        assert _fmt("password: " + _UNICODE_SECRET) == "password: [REDACTED]"


class TestWhitespaceAndMultilineControls:
    def test_tab_separator_redacted(self):
        assert _fmt("password:\t\tsecret") == "password:\t\t[REDACTED]"

    def test_whitespace_only_value_yields_redacted(self):
        # Pins the quirk: a whitespace-only value still yields [REDACTED] with
        # the leading spaces kept (the prefix's \s* backtracks so the value
        # matches at least one space). Documented, not a leak of a secret.
        assert _fmt("password:   ") == "password:  [REDACTED]"

    def test_multiline_secret_redacted_in_place(self):
        # A multiline message redacts the secret on its own line; other lines
        # are untouched and the value does not cross the newline.
        assert _fmt("line1\npassword: s3cret\nline3") == (
            "line1\npassword: [REDACTED]\nline3")

    def test_equals_is_not_a_delimiter(self):
        # "=" is not a value delimiter, so an equals-containing value redacts
        # fully (contrast with , ; } which terminate it).
        assert _fmt("password: x=y") == "password: [REDACTED]"