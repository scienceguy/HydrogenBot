#!/usr/bin/env python3
"""GAP113-53: agent_bus.py - fifth-pass deep edge audit of what the four prior
suites left open.

Prior coverage (NOT duplicated): test_gap63_23 (55 tests), test_gap110_23
(24 tests, G1-G20), test_gap107_01 (17 tests), test_c1_agent_bus (15),
test_gap46_01 (5). GAP110-23 already pins G1-G20 incl. int ttl 0 -> default
TTL, non-numeric ts/ttl strings, persisted True/0/None, duplicate handling,
_parse_iso list/dict, and the HTTP 404/invalid-JSON/array paths.

This file pins ONLY these open edges (each probed before writing):

  1. Type-dependent ttl falsy: the receive() guard is
     `env.get("ttl_s") or DEFAULT_TTL_S`, so a numeric 0 falls back to the
     default TTL and is processed, but the JSON string "0" is truthy and
     yields a 0ms TTL -> expired/dead-letter, and the empty string is falsy
     -> default. The same logical zero has three outcomes by JSON type.
     (GAP110-23 G3 covers int 0 only.)

  2. _parse_iso bool asymmetry: bool is an int subclass, so True reaches the
     numeric branch and becomes epoch 1.0 (1970-01-01T00:00:01Z), while
     False is caught by `if not value` and returns None. A bool created_at
     is therefore silently interpreted as epoch 1 instead of unknown.

  3. HTTP body cap / bad Content-Length: do_POST reads min(length, 1 MiB)
     and treats a non-numeric Content-Length as 0, so an oversized body is
     reported "invalid JSON" (truncated) and a bad length header is also
     "invalid JSON" - there is no distinct oversize/413 or bad-length path.
     The prior HTTP test covers 404/invalid JSON/array but not the cap or a
     non-numeric length header.

DRY-only: pure/mocked fixtures, no network/keys/services; the HTTP edge is
exercised with a fake handler, no socket. ASCII-only source.
"""

import io
import json
import types

import pytest

import agent_bus
import config
import n8n_webhook_auth

SECRET = "gap113-53-test-secret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    monkeypatch.delenv("AGENT_BUS_PORT_OVERRIDES", raising=False)


def _receive_with_raw_ttl(raw_ttl, ts=1000000, now=1005000, mid="m1"):
    """Sign a raw envelope whose ttl_s is the given JSON value, then receive it."""
    env = agent_bus.envelope(to_agent="me", body={}, ttl_s=0, now_ms=ts, message_id=mid)
    env["ttl_s"] = raw_ttl
    env["signature"] = n8n_webhook_auth.sign_body(
        env["ts_ms"], env["nonce"], agent_bus.canonical_envelope(env))
    receiver = agent_bus.BusReceiver("me", lambda e: {"persisted": True})
    receiver.now_ms = lambda: now
    return receiver.receive(env)


class TestTtlTypeDependentFalsy:
    def test_numeric_zero_uses_default_ttl(self):
        # CONTROL: numeric 0 is falsy -> default TTL, message processed.
        assert _receive_with_raw_ttl(0) == {"ok": True, "message_id": "m1"}

    def test_string_zero_expires_but_numeric_zero_is_default(self):
        # GAP: the same logical zero as a JSON string is truthy -> 0ms TTL ->
        # expired/dead-letter, while numeric 0 uses the default. Type-dependent.
        result = _receive_with_raw_ttl("0")
        assert result["ok"] is False
        assert result["reason"] == "expired"
        assert result["dead_letter"] is True

    def test_empty_string_ttl_uses_default_ttl(self):
        # GAP/contrast: the empty string is falsy -> default, unlike "0".
        assert _receive_with_raw_ttl("") == {"ok": True, "message_id": "m1"}


class TestParseIsoBoolAsymmetry:
    def test_true_becomes_epoch_one_but_false_is_unknown(self):
        # GAP: bool is an int subclass; True hits the numeric branch -> epoch
        # 1.0, while False is caught by `if not value` -> None. A bool
        # created_at is silently epoch 1 instead of unknown.
        assert agent_bus._parse_iso(True) == 1.0
        assert agent_bus._parse_iso(False) is None


class _FakeHTTPHandler(agent_bus._BusHTTPHandler):
    """Handler with a canned request; no socket, no server thread."""

    def __init__(self, path, headers, body, receiver):
        self.path = path
        self.headers = headers
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.server = types.SimpleNamespace(receiver=receiver)
        self.status = None
        self.response = None

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass


class TestHttpBodyCapAndBadLength:
    def test_oversized_body_is_reported_invalid_json_not_oversized(self):
        calls = []
        receiver = agent_bus.BusReceiver("me", lambda e: calls.append(e) or {"ok": True})
        body = b'{"message_id": "m1", "pad": "' + b"x" * (2 * 1024 * 1024)
        handler = _FakeHTTPHandler(
            "/message", {"Content-Length": str(len(body))}, body, receiver)
        handler.do_POST()
        # GAP: the 1 MiB read truncates the body, so the response is
        # "invalid JSON" rather than a distinct oversized/413 rejection.
        assert handler.status == 400
        assert json.loads(handler.wfile.getvalue())["reason"] == "invalid JSON"
        assert calls == []

    def test_non_numeric_content_length_is_treated_as_zero(self):
        calls = []
        receiver = agent_bus.BusReceiver("me", lambda e: calls.append(e) or {"ok": True})
        handler = _FakeHTTPHandler(
            "/message", {"Content-Length": "abc"}, b'{"message_id": "m1"}', receiver)
        handler.do_POST()
        # GAP: a bad length header silently becomes 0 bytes -> "invalid JSON"
        # instead of a distinct bad-Length rejection.
        assert handler.status == 400
        assert json.loads(handler.wfile.getvalue())["reason"] == "invalid JSON"
        assert calls == []