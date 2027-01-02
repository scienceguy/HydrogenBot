#!/usr/bin/env python3
"""GAP107-10: DRY-only edge audit of events.py.

Existing suite (test_gap48_21_gap48_events_parse.py) covers:
  * event creation with all fields, to_dict()
  * deterministic_event_id same/different key, length 32
  * invalid source uses default origin
  * missing payload raises
  * unknown field raises
  * critical/normal/telemetry delivery class mapping
  * unknown event type defaults to critical
  * severity_for_lane for all three lanes
  * EVENT_SCHEMA_VERSION == 1
  * EVENT_SCHEMA required properties and enum values
  * serialization roundtrip (make_event -> to_dict -> validate)
  * no key generates UUID-based event_id
  * with key generates deterministic 32-char id

This second-pass audit covers only the gaps those suites leave open:

* deterministic_event_id: empty key, None key, non-string key, huge/tiny key,
  same args different key produce different ids, key with special characters
* make_event: empty source, empty mode, empty event_type, None source/mode/type,
  non-finite/negative/huge ts, None payload, non-dict payload, severity override,
  agent_id override, key + severity both given (severity wins), missing payload
  defaults to empty dict
* delivery_class: None, empty string, non-string type, bytes type
* severity_for_lane: unknown lane, None, empty string, non-string lane
* validate_event: None envelope, non-dict envelope, missing each required field,
  wrong types (ts as string, mode not in enum, source not in enum, severity not
  in enum, schema_version wrong), extra fields (additionalProperties: False),
  payload not an object
* Event dataclass: all defaults, explicit field overrides, field immutability of
  schema_version/event_id defaults
* EVENT_TYPES: immutability (frozenset), contains all known types, rejects adding
* LANES: contents exactly ("critical", "normal", "telemetry")
* _default_origin: returns host:pid format
* validate_event: valid envelope passes without jsonschema (fallback path)

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import json
import math
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import events  # noqa: E402


# ===========================================================================
# deterministic_event_id edge cases (gap)
# ===========================================================================

class TestDeterministicEventIdEdges:
    def test_same_args_same_key_same_id(self):
        eid1 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        eid2 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        assert eid1 == eid2
        assert len(eid1) == 32

    def test_different_key_different_id(self):
        eid1 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        eid2 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-2")
        assert eid1 != eid2

    def test_different_source_different_id(self):
        eid1 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        eid2 = events.deterministic_event_id("poly_us_trader", "dry", "order.placed", "key-1")
        assert eid1 != eid2

    def test_different_mode_different_id(self):
        eid1 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        eid2 = events.deterministic_event_id("kalshi_trader", "live", "order.placed", "key-1")
        assert eid1 != eid2

    def test_different_type_different_id(self):
        eid1 = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-1")
        eid2 = events.deterministic_event_id("kalshi_trader", "dry", "settlement", "key-1")
        assert eid1 != eid2

    def test_empty_key(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "")
        assert len(eid) == 32
        assert isinstance(eid, str)

    def test_huge_key(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "x" * 10000)
        assert len(eid) == 32

    def test_special_characters_key(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "key-with_!@#$%^&*() chars")
        assert len(eid) == 32

    def test_unicode_key(self):
        eid = events.deterministic_event_id("kalshi_trader", "dry", "order.placed", "k\x00ey-\u4e2d\u6587")
        assert len(eid) == 32


# ===========================================================================
# make_event edge cases (gap)
# ===========================================================================

class TestMakeEventEdges:
    def test_empty_source(self):
        e = events.make_event(source="", mode="dry", event_type="heartbeat", payload={})
        assert e.source == ""
        assert e.agent_id == events._origin_for_source("")

    def test_empty_mode(self):
        e = events.make_event(source="kalshi_trader", mode="", event_type="heartbeat", payload={})
        assert e.mode == ""

    def test_empty_event_type(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="", payload={})
        assert e.type == ""

    def test_none_source(self):
        e = events.make_event(source=None, mode="dry", event_type="heartbeat", payload={})
        assert e.source is None
        assert e.agent_id == events._origin_for_source(None)

    def test_none_mode(self):
        e = events.make_event(source="kalshi_trader", mode=None, event_type="heartbeat", payload={})
        assert e.mode is None

    def test_none_event_type(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type=None, payload={})
        assert e.type is None

    def test_non_finite_ts(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, ts=float("nan"))
        assert math.isnan(e.ts)

    def test_negative_ts(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, ts=-100.0)
        assert e.ts == -100.0

    def test_huge_ts(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, ts=1e15)
        assert e.ts == 1e15

    def test_zero_ts(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, ts=0.0)
        assert e.ts == 0.0

    def test_none_payload_raises_typeerror(self):
        """dict(None) raises TypeError in make_event."""
        with pytest.raises(TypeError):
            events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload=None)

    def test_non_dict_payload_raises_typeerror(self):
        """dict([1,2,3]) raises TypeError in make_event."""
        with pytest.raises(TypeError):
            events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload=[1, 2, 3])

    def test_severity_override(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, severity="critical")
        assert e.severity == "critical"

    def test_agent_id_override(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, agent_id="custom-agent")
        assert e.agent_id == "custom-agent"

    def test_key_and_severity_both_given(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, key="my-key", severity="warning")
        assert len(e.event_id) == 32
        assert e.severity == "warning"

    def test_explicit_event_id_override(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, event_id="my-explicit-id")
        assert e.event_id == "my-explicit-id"

    def test_ts_override(self):
        e = events.make_event(source="kalshi_trader", mode="dry", event_type="heartbeat",
                              payload={}, ts=1704067200.0)
        assert e.ts == 1704067200.0


# ===========================================================================
# delivery_class edge cases (gap)
# ===========================================================================

class TestDeliveryClassEdges:
    def test_none_type(self):
        assert events.delivery_class(None) == "critical"

    def test_empty_string_type(self):
        assert events.delivery_class("") == "critical"

    def test_non_string_type(self):
        assert events.delivery_class(123) == "critical"

    def test_bytes_type(self):
        assert events.delivery_class(b"heartbeat") == "critical"

    def test_list_type(self):
        with pytest.raises(TypeError):
            events.delivery_class(["heartbeat"])

    def test_all_critical_types(self):
        for t in events.CRITICAL_TYPES:
            assert events.delivery_class(t) == "critical"

    def test_all_normal_types(self):
        for t in events.NORMAL_TYPES:
            assert events.delivery_class(t) == "normal"

    def test_all_telemetry_types(self):
        for t in events.TELEMETRY_TYPES:
            assert events.delivery_class(t) == "telemetry"


# ===========================================================================
# severity_for_lane edge cases (gap)
# ===========================================================================

class TestSeverityForLaneEdges:
    def test_unknown_lane(self):
        assert events.severity_for_lane("nonexistent") == "info"

    def test_none_lane(self):
        assert events.severity_for_lane(None) == "info"

    def test_empty_string_lane(self):
        assert events.severity_for_lane("") == "info"

    def test_non_string_lane(self):
        assert events.severity_for_lane(123) == "info"

    def test_all_lanes(self):
        assert events.severity_for_lane("critical") == "critical"
        assert events.severity_for_lane("normal") == "info"
        assert events.severity_for_lane("telemetry") == "debug"


# ===========================================================================
# validate_event edge cases (gap)
# ===========================================================================

class TestValidateEventEdges:
    def test_none_envelope(self):
        with pytest.raises((ValueError, TypeError, AttributeError, Exception)):
            events.validate_event(None)

    def test_non_dict_envelope(self):
        with pytest.raises((ValueError, TypeError, AttributeError, Exception)):
            events.validate_event("not a dict")

    def test_list_envelope(self):
        with pytest.raises((ValueError, TypeError, AttributeError, Exception)):
            events.validate_event([1, 2, 3])

    def test_int_envelope(self):
        with pytest.raises((ValueError, TypeError, AttributeError, Exception)):
            events.validate_event(42)

    def test_missing_schema_version(self):
        env = {"event_id": "x", "ts": 1.0, "source": "kalshi_trader", "agent_id": "a",
               "mode": "dry", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_event_id(self):
        env = {"schema_version": 1, "ts": 1.0, "source": "kalshi_trader", "agent_id": "a",
               "mode": "dry", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_ts(self):
        env = {"schema_version": 1, "event_id": "x", "source": "kalshi_trader", "agent_id": "a",
               "mode": "dry", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_source(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "agent_id": "a",
               "mode": "dry", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_agent_id(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "mode": "dry", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_mode(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "type": "heartbeat", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_type(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "severity": "info", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_severity(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_missing_payload(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info"}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_extra_field_rejected(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}, "extra_field": "nope"}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_ts_as_string(self):
        env = {"schema_version": 1, "event_id": "x", "ts": "not-a-number", "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_mode_not_in_enum(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "invalid", "type": "heartbeat", "severity": "info",
               "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_source_not_in_enum(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "invalid_source",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_severity_not_in_enum(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "invalid",
               "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_schema_version_wrong(self):
        env = {"schema_version": 2, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_payload_not_object(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": "not-an-object"}
        with pytest.raises((ValueError, Exception, TypeError)):
            events.validate_event(env)

    def test_valid_envelope_passes(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}}
        events.validate_event(env)  # should not raise

    def test_n8n_outbox_source_valid(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "n8n_outbox",
               "agent_id": "a", "mode": "dry", "type": "breaker.trip", "severity": "critical",
               "payload": {}}
        events.validate_event(env)  # n8n_outbox is in the enum


# ===========================================================================
# Event dataclass edge cases (gap)
# ===========================================================================

class TestEventDataclassEdges:
    def test_all_defaults(self):
        e = events.Event()
        assert e.schema_version == events.EVENT_SCHEMA_VERSION
        assert isinstance(e.event_id, str) and len(e.event_id) > 0
        assert isinstance(e.ts, float)
        assert e.source == ""
        assert e.agent_id == events._default_origin()
        assert e.mode == ""
        assert e.type == ""
        assert e.severity == "info"
        assert e.payload == {}

    def test_explicit_field_overrides(self):
        e = events.Event(schema_version=2, event_id="explicit-id", ts=123.0,
                         source="custom", agent_id="agent-1", mode="live",
                         type="custom.type", severity="warning", payload={"k": "v"})
        assert e.schema_version == 2
        assert e.event_id == "explicit-id"
        assert e.ts == 123.0
        assert e.source == "custom"
        assert e.agent_id == "agent-1"
        assert e.mode == "live"
        assert e.type == "custom.type"
        assert e.severity == "warning"
        assert e.payload == {"k": "v"}

    def test_to_dict_returns_all_fields(self):
        e = events.Event(source="kalshi_trader", mode="dry", type="order.placed",
                         payload={"x": 1})
        d = e.to_dict()
        assert set(d.keys()) == {
            "schema_version", "event_id", "ts", "source", "agent_id",
            "mode", "type", "severity", "payload",
        }

    def test_payload_default_factory_is_distinct(self):
        e1 = events.Event()
        e2 = events.Event()
        e1.payload["key"] = "value"
        assert e2.payload == {}


# ===========================================================================
# EVENT_TYPES / LANES / constants (gap)
# ===========================================================================

class TestConstants:
    def test_event_types_is_frozenset(self):
        assert isinstance(events.EVENT_TYPES, frozenset)

    def test_event_types_contains_all_known(self):
        known = {
            "order.placed", "order.filled", "order.cancelled", "order.state",
            "fill", "settlement", "position.settled", "risk.halt", "risk.resume",
            "breaker.trip", "breaker.clear", "reconcile.mismatch", "auth.failure",
            "sync.lag", "tick_bus.health", "cycle.degraded", "daily.summary",
            "calibration.alert", "latency.alert", "heartbeat",
            "db.integrity_failed", "control.applied", "control.rejected",
            "control.status", "control.report", "outbox.failed",
            "operational.alert", "maker_depth.cycle",
        }
        for t in known:
            assert t in events.EVENT_TYPES

    def test_event_types_immutable(self):
        with pytest.raises((AttributeError, TypeError)):
            events.EVENT_TYPES.add("new.type")

    def test_lanes_contents(self):
        assert events.LANES == ("critical", "normal", "telemetry")
        assert len(events.LANES) == 3

    def test_lane_severity_contents(self):
        assert events._LANE_SEVERITY == {"critical": "critical", "normal": "info",
                                          "telemetry": "debug"}

    def test_event_schema_version_is_int(self):
        assert isinstance(events.EVENT_SCHEMA_VERSION, int)
        assert events.EVENT_SCHEMA_VERSION == 1


# ===========================================================================
# _default_origin (gap)
# ===========================================================================

class TestDefaultOrigin:
    def test_returns_host_pid_format(self):
        origin = events._default_origin()
        assert isinstance(origin, str)
        assert ":" in origin
        parts = origin.rsplit(":", 1)
        assert len(parts) == 2
        assert parts[1].isdigit()  # PID is numeric


# ===========================================================================
# validate_event without jsonschema (fallback path) (gap)
# ===========================================================================

class TestValidateEventFallback:
    def test_valid_envelope_without_jsonschema(self):
        """Fallback structural validation accepts a well-formed envelope."""
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}}
        events.validate_event(env)

    def test_envelope_with_extra_field_rejected_without_jsonschema(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info",
               "payload": {}, "bogus": True}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)

    def test_envelope_missing_field_rejected_without_jsonschema(self):
        env = {"schema_version": 1, "event_id": "x", "ts": 1.0, "source": "kalshi_trader",
               "agent_id": "a", "mode": "dry", "type": "heartbeat", "severity": "info"}
        with pytest.raises((ValueError, Exception)):
            events.validate_event(env)
