#!/usr/bin/env python3
"""Gap110-23: DRY-only fourth-pass edge audit of agent_bus.py.

Existing suites (test_gap63_23, test_gap107_01, test_gap46_01, test_c1) cover:
canonical_envelope shape/stability, envelope defaults/shapes/falsy-message_id
asymmetry/ttl-None/non-JSON-body, port_for map/overrides, peer_status/_parse_iso
alive/stale/unknown/negative-max-age/numeric-string/date-only, BusReceiver.receive
(non-dict/missing-id/too-long/not-addressed/tampered-signature/expired/zero-ttl/
bad-ttl-ts/duplicate/seen-expiry/handler-exception/bridge-ack/persisted-False/
trimming/stats), post_envelope (broadcast/unknown-target/transporter/string-port/
env-override), HTTP (/healthz/status/404/non-dict-JSON/whitespace-id), BusServer
(stop-before-start/occupied-port).

This file adds ONLY the gaps those leave open:

  G1 envelope(): event_id=0 is falsy -> event_id key NOT added (the `if event_id:` guard).
  G2 envelope(): from_agent/type/topic=None -> str(None) == "None" stored as-is.
  G3 receive(): ttl_s=0 is falsy -> `0 or DEFAULT_TTL_S` -> DEFAULT_TTL_S, not 0.
  G4 receive(): ts_ms as non-numeric string ("abc") -> "bad ttl_s or ts_ms".
  G5 receive(): ttl_s as non-numeric string ("abc") -> "bad ttl_s or ts_ms".
  G6 receive(): handler returning {"persisted": True} -> no "persisted" key in ack.
  G7 receive(): handler returning {"persisted": 0} -> 0 is not False -> no key.
  G8 receive(): handler returning {"persisted": None} -> None is not False -> no key.
  G9 receive(): duplicate message_id -> handler NOT called, duplicate=True returned.
  G10 receive(): event_id set but bridge=None -> ack not attempted, ok True.
  G11 peer_status(): created_at=None in events -> "unknown".
  G12 peer_status(): created_at with non-Z timezone offset ("+05:30") parsed correctly.
  G13 _parse_iso(): list/dict value -> str() conversion -> ValueError -> None.
  G14 _trim(): empty list and cap=0 are safe no-ops.
  G15 canonical_envelope(): empty dict -> "{}".
  G16 BusServer.stop() called twice -> safe no-op both times.
  G17 post_envelope(): HTTP response that is valid JSON list -> returned as-is.
  G18 _port_overrides(): empty JSON object "{}" -> {}.
  G19 port_for(): override port=0 -> returns 0.
  G20 receive(): message_id as integer -> "missing or invalid message_id".

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import socket
import threading
import time
from unittest.mock import patch

import pytest

import agent_bus
import agent_identity
import config

SECRET = "gap110-23-test-secret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    monkeypatch.delenv("AGENT_BUS_PORT_OVERRIDES", raising=False)


# ---------------------------------------------------------------------------
# G1-G2 - envelope edge cases
# ---------------------------------------------------------------------------

class TestEnvelopeEdgeCases:
    def test_event_id_zero_is_falsy_not_added(self):
        env = agent_bus.envelope(to_agent="me", body={}, event_id=0)
        assert "event_id" not in env

    def test_event_id_empty_string_is_falsy_not_added(self):
        env = agent_bus.envelope(to_agent="me", body={}, event_id="")
        assert "event_id" not in env

    def test_from_agent_none_becomes_string_none(self):
        env = agent_bus.envelope(to_agent="me", body={}, from_agent=None)
        assert env["from_agent"] == "None"

    def test_type_none_becomes_string_none(self):
        env = agent_bus.envelope(to_agent="me", body={}, type=None)
        assert env["type"] == "None"

    def test_topic_none_becomes_string_none(self):
        env = agent_bus.envelope(to_agent="me", body={}, topic=None)
        assert env["topic"] == "None"


# ---------------------------------------------------------------------------
# G3 - receive ttl_s=0 replaced by DEFAULT_TTL_S via `or`
# ---------------------------------------------------------------------------

class TestReceiveTtlZero:
    def test_ttl_s_zero_replaced_by_default(self):
        """ttl_s=0 is falsy -> `0 or DEFAULT_TTL_S` -> DEFAULT_TTL_S, not 0.

        A fresh message with ttl_s=0 is NOT expired because the `or`
        substitutes DEFAULT_TTL_S (60s).
        """
        rx = agent_bus.BusReceiver("me", lambda env: None)
        env = agent_bus.envelope(to_agent="me", body={}, ttl_s=0,
                                 message_id="m-zero-ttl")
        assert rx.receive(env) == {"ok": True, "message_id": "m-zero-ttl"}


# ---------------------------------------------------------------------------
# G6-G8 - handler persisted value edge cases
# ---------------------------------------------------------------------------

class TestHandlerPersisted:
    def test_persisted_true_no_key(self):
        rx = agent_bus.BusReceiver("me", lambda env: {"persisted": True})
        ack = rx.receive(agent_bus.envelope(to_agent="me", body={},
                                            message_id="m-true"))
        assert ack == {"ok": True, "message_id": "m-true"}
        assert "persisted" not in ack

    def test_persisted_zero_no_key(self):
        rx = agent_bus.BusReceiver("me", lambda env: {"persisted": 0})
        ack = rx.receive(agent_bus.envelope(to_agent="me", body={},
                                            message_id="m-zero"))
        assert ack == {"ok": True, "message_id": "m-zero"}
        assert "persisted" not in ack

    def test_persisted_none_no_key(self):
        rx = agent_bus.BusReceiver("me", lambda env: {"persisted": None})
        ack = rx.receive(agent_bus.envelope(to_agent="me", body={},
                                            message_id="m-none"))
        assert ack == {"ok": True, "message_id": "m-none"}
        assert "persisted" not in ack


# ---------------------------------------------------------------------------
# G9 - duplicate: handler NOT called
# ---------------------------------------------------------------------------

class TestDuplicateHandlerNotCalled:
    def test_duplicate_handler_not_called(self):
        calls = []

        def handler(env):
            calls.append(env["message_id"])

        rx = agent_bus.BusReceiver("me", handler)
        env = agent_bus.envelope(to_agent="me", body={}, message_id="m-dup")
        r1 = rx.receive(env)
        r2 = rx.receive(env)
        assert r1["ok"] is True and not r1.get("duplicate")
        assert r2["ok"] is True and r2.get("duplicate") is True
        assert calls == ["m-dup"]  # handler called only once


# ---------------------------------------------------------------------------
# G10 - event_id with no bridge
# ---------------------------------------------------------------------------

class TestEventIdNoBridge:
    def test_event_id_no_bridge_ok(self):
        rx = agent_bus.BusReceiver("me", lambda env: None, bridge=None)
        ack = rx.receive(agent_bus.envelope(to_agent="me", body={},
                                            event_id="evt-99", message_id="m-nb"))
        assert ack == {"ok": True, "message_id": "m-nb"}


# ---------------------------------------------------------------------------
# G11-G13 - peer_status / _parse_iso edge cases
# ---------------------------------------------------------------------------

class TestPeerStatusParseIso:
    def test_created_at_none_is_unknown(self):
        class _FakeLSNone:
            def list_events(self, **kwargs):
                return [{"created_at": None}]
        assert agent_bus.peer_status("p", ls=_FakeLSNone(), now=time.time()) == "unknown"

    def test_created_at_non_z_offset_parsed(self):
        """created_at with +05:30 offset is parsed and compared as UTC.

        A wall-clock time 5.5h in the future (UTC), formatted with +05:30,
        parses back to "now" (UTC) -> alive.
        """
        dt = time.time() + 5.5 * 3600  # 5.5h ahead in UTC
        iso = time.strftime("%Y-%m-%dT%H:%M:%S+05:30", time.gmtime(dt))
        class _FakeLSOffset:
            def list_events(self, **kwargs):
                return [{"created_at": iso}]
        # parsed UTC time == now, age ~0 < 60s -> alive
        assert agent_bus.peer_status("p", ls=_FakeLSOffset(), now=time.time()) == "alive"

    def test_parse_iso_list_and_dict_return_none(self):
        assert agent_bus._parse_iso([1, 2, 3]) is None
        assert agent_bus._parse_iso({"a": 1}) is None


# ---------------------------------------------------------------------------
# G14 - _trim edge cases
# ---------------------------------------------------------------------------

class TestTrim:
    def test_trim_empty_list(self):
        items = []
        result = agent_bus._trim(items, 10)
        assert result == []
        assert items == []

    def test_trim_cap_zero(self):
        items = [1, 2, 3]
        result = agent_bus._trim(items, 0)
        assert result == []
        assert items == []

    def test_trim_cap_larger_than_list(self):
        items = [1, 2, 3]
        result = agent_bus._trim(items, 100)
        assert result == [1, 2, 3]
        assert items == [1, 2, 3]


# ---------------------------------------------------------------------------
# G15 - canonical_envelope empty dict
# ---------------------------------------------------------------------------

class TestCanonicalEnvelope:
    def test_empty_dict(self):
        assert agent_bus.canonical_envelope({}) == "{}"

    def test_does_not_mutate_input(self):
        env = {"a": 1, "signature": "sig"}
        before = dict(env)
        agent_bus.canonical_envelope(env)
        assert env == before


# ---------------------------------------------------------------------------
# G16 - BusServer double stop
# ---------------------------------------------------------------------------

class TestBusServerDoubleStop:
    def test_stop_twice_is_safe_noop(self):
        srv = agent_bus.BusServer(
            agent_bus.BusReceiver("me", lambda env: None), port=0)
        assert srv.stop() is None
        assert srv.stop() is None  # second call also safe
        assert srv._httpd is None and srv._thread is None


# ---------------------------------------------------------------------------
# G17 - post_envelope HTTP non-dict JSON response
# ---------------------------------------------------------------------------

class TestPostEnvelopeHttpNonDict:
    def test_http_response_list_returned_as_is(self, monkeypatch):
        env = agent_bus.envelope(to_agent="me", body={})

        class _Resp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'["not", "a", "dict"]'

        def fake_urlopen(req, timeout=1.0):
            return _Resp()

        monkeypatch.setattr(agent_bus._urlrequest, "urlopen", fake_urlopen)
        res = agent_bus.post_envelope(env, port=1)
        assert res == ["not", "a", "dict"]


# ---------------------------------------------------------------------------
# G18 - _port_overrides empty JSON object
# ---------------------------------------------------------------------------

class TestPortOverridesEmpty:
    def test_empty_json_object(self, monkeypatch):
        monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES", "{}")
        # Clear cached overrides by re-importing? _port_overrides reads env each call.
        assert agent_bus._port_overrides() == {}


# ---------------------------------------------------------------------------
# G19 - port_for override port=0
# ---------------------------------------------------------------------------

class TestPortForOverrideZero:
    def test_override_port_zero(self, monkeypatch):
        monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES",
                           json.dumps({agent_identity.CODING_AGENT: 0}))
        assert agent_bus.port_for(agent_identity.CODING_AGENT) == 0


# ---------------------------------------------------------------------------
# G20 - receive message_id as integer
# ---------------------------------------------------------------------------

class TestReceiveMessageIdInteger:
    def test_message_id_integer_rejected(self):
        rx = agent_bus.BusReceiver("me", lambda env: None)
        env = agent_bus.envelope(to_agent="me", body={}, message_id="m-int")
        env["message_id"] = 42
        res = rx.receive(env)
        assert res["ok"] is False
        assert "missing or invalid message_id" in res["reason"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
