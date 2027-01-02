#!/usr/bin/env python3
"""GAP113-28: events.py deep edge audit — third pass (DRY test-only).

PRIOR SUITES (not duplicated here):
- test_gap48_21_gap48_events_parse.py: creation, deterministic id, delivery
  class, severity_for_lane, schema version/properties, serialization roundtrip,
  uuid vs key event_id, unknown type -> critical, invalid source -> default origin.
- test_gap107_10_gap107_events_audit.py: deterministic_event_id (empty key,
  huge key, special chars, unicode); make_event (empty/None source/mode/type,
  non-finite/negative/huge/zero ts, None/non-dict payload, severity override,
  agent_id override, key+severity, explicit event_id, ts override);
  delivery_class (None/empty/non-string/bytes/list, all types per lane);
  severity_for_lane (unknown/None/empty/non-string, all lanes);
  validate_event (None/non-dict/list/int, missing each required field, extra
  field, ts-as-string, mode/source/severity not in enum, schema_version wrong,
  payload not object, valid envelope, n8n_outbox source);
  Event dataclass (defaults, overrides, to_dict, payload factory distinct);
  EVENT_TYPES/LANES/_LANE_SEVERITY/EVENT_SCHEMA_VERSION immutability/contents;
  _default_origin host:pid format; validate_event fallback path.

GENUINE OPEN GAPS pinned in THIS file:
  G1 deterministic_event_id: None key and non-string (int) key still return a
     32-char hex digest (no TypeError from f-string interpolation).
  G2 make_event payload alias protection: `dict(payload)` is a shallow copy, so
     mutating the caller's input dict after make_event must not change
     event.payload (top level).
  G3 make_event with source="n8n_outbox": n8n_outbox is in EVENT_SCHEMA's source
     enum but NOT in _SOURCE_AGENTS, so agent_id falls back to _default_origin().
  G4 validate_event: empty-string values for minLength-1 fields
     (event_id, type, agent_id) are rejected by jsonschema.
  G5 validate_event: None values for typed/enum fields (ts, mode, source,
     severity) are rejected by jsonschema.

Pure/mocked fixtures — no live network, keys, services, or production edits.
"""

import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import events  # noqa: E402


# ===========================================================================
# G1: deterministic_event_id — None / non-string key
# ===========================================================================

class TestDeterministicEventIdNoneNonStringKey:
    def test_none_key_returns_32_char_hex(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry",
                                            "order.placed", None)
        assert isinstance(eid, str)
        assert len(eid) == 32
        assert all(c in "0123456789abcdef" for c in eid)

    def test_int_key_returns_32_char_hex(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry",
                                            "order.placed", 12345)
        assert isinstance(eid, str)
        assert len(eid) == 32
        assert all(c in "0123456789abcdef" for c in eid)

    def test_none_key_different_from_empty_key(self):
        eid_none = events.deterministic_event_id("kalshi_trader", "dry",
                                                 "order.placed", None)
        eid_empty = events.deterministic_event_id("kalshi_trader", "dry",
                                                  "order.placed", "")
        assert eid_none != eid_empty


# ===========================================================================
# G2: make_event — payload alias protection (shallow copy)
# ===========================================================================

class TestMakeEventPayloadAlias:
    def test_input_dict_mutation_does_not_leak_into_event(self):
        """make_event does dict(payload); top-level mutation of the caller's
        dict after the call must not change event.payload."""
        original = {"instrument": "BTC-USD", "price": "100.00"}
        e = events.make_event(source="kalshi_trader", mode="dry",
                              event_type="order.placed", payload=original)
        original["instrument"] = "ETH-USD"
        original["extra"] = "should not appear"
        assert e.payload == {"instrument": "BTC-USD", "price": "100.00"}
        assert "extra" not in e.payload

    def test_event_payload_mutation_does_not_leak_back_to_input(self):
        original = {"instrument": "BTC-USD"}
        e = events.make_event(source="kalshi_trader", mode="dry",
                              event_type="order.placed", payload=original)
        e.payload["instrument"] = "ETH-USD"
        assert original == {"instrument": "BTC-USD"}


# ===========================================================================
# G3: make_event — source="n8n_outbox" agent_id fallback
# ===========================================================================

class TestMakeEventN8nOutboxSource:
    def test_n8n_outbox_source_agent_id_is_default_origin(self):
        """n8n_outbox is in the schema enum but not in _SOURCE_AGENTS, so
        _origin_for_source falls back to _default_origin()."""
        e = events.make_event(source="n8n_outbox", mode="dry",
                              event_type="breaker.trip", payload={})
        assert e.source == "n8n_outbox"
        assert e.agent_id == events._default_origin()

    def test_n8n_outbox_source_envelope_validates(self):
        e = events.make_event(source="n8n_outbox", mode="dry",
                              event_type="breaker.trip", payload={"code": 1})
        events.validate_event(e.to_dict())


# ===========================================================================
# G4: validate_event — empty-string minLength-1 fields
# ===========================================================================

class TestValidateEventEmptyStringMinLength:
    BASE = {"schema_version": 1, "event_id": "x", "ts": 1.0,
            "source": "kalshi_trader", "agent_id": "a", "mode": "dry",
            "type": "heartbeat", "severity": "info", "payload": {}}

    def _env(self, **overrides):
        env = dict(self.BASE)
        env.update(overrides)
        return env

    def test_empty_event_id_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(event_id=""))

    def test_empty_type_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(type=""))

    def test_empty_agent_id_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(agent_id=""))


# ===========================================================================
# G5: validate_event — None typed/enum fields
# ===========================================================================

class TestValidateEventNoneTypedFields:
    BASE = {"schema_version": 1, "event_id": "x", "ts": 1.0,
            "source": "kalshi_trader", "agent_id": "a", "mode": "dry",
            "type": "heartbeat", "severity": "info", "payload": {}}

    def _env(self, **overrides):
        env = dict(self.BASE)
        env.update(overrides)
        return env

    def test_ts_none_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(ts=None))

    def test_mode_none_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(mode=None))

    def test_source_none_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(source=None))

    def test_severity_none_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(severity=None))

    def test_type_none_rejected(self):
        with pytest.raises((ValueError, Exception)):
            events.validate_event(self._env(type=None))


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
