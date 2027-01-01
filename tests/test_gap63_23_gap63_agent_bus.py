#!/usr/bin/env python3
"""GAP63-23: Unit tests for agent_bus.py - push bus, envelopes, ports, presence.

Covers the public symbols that no other test referenced yet (canonical_envelope,
port_for) plus the receive/presence/transport core with pure and mocked fixtures:

  * canonical_envelope: drops signature, compact separators, keeps key order,
    ensure_ascii=False, never mutates the input, stable, empty/signature-only.
  * envelope: defaults, shapes (32-hex nonce, int ts_ms, float ttl_s), custom
    fields, optional event_id, default unique ids, signature verifies over the
    canonical bytes and covers ts/nonce/body; ttl coerced to float.
  * port_for: built-in map, unknown -> None, JSON overrides (valid/invalid
    JSON/non-int/None/0), empty env -> built-in.
  * peer_status/_parse_iso: alive/stale/unknown, boundary at max_age, clock
    skew (future) -> unknown, numeric/naive/ISO-Z timestamps, empty or
    unparsable created_at, logstream raising, and the exact query kwargs.
  * BusReceiver.receive: non-dict, missing/invalid/too-long message_id,
    not-addressed (and "*"), tampered signature rejected + logged, expired ->
    dead_letter, zero ttl, bad ttl/ts, duplicate processed once (handler and
    ack once), seen entries expire after the replay TTL, handler exception
    swallowed, bridge ack on event_id (and bridge failure swallowed),
    persisted=False surfaced, received/dead_letters trimming, stats.
  * post_envelope: broadcast rejected without a transport, unknown target with
    no port, injectable transporter (URL/data/timeout, pass-through, None ->
    ok, exception reported), env port override used, and the default HTTP path
    with an unparsable response.
  * one loopback HTTP integration (127.0.0.1:0) for /healthz, /status, 404s
    and invalid JSON bodies - no external network, no live services.

DRY-only, ASCII, compile-clean. No live keys, no network beyond loopback.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest

import agent_bus
import agent_identity
import config
import n8n_webhook_auth

SECRET = "gap63-23-test-secret"
CODING = agent_identity.CODING_AGENT
KALSHI = agent_identity.KALSHI_TRADER
POLY = agent_identity.POLY_TRADER


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    monkeypatch.delenv("AGENT_BUS_PORT_OVERRIDES", raising=False)


class Recorder:
    def __init__(self, result=None, raises=None):
        self.calls = []
        self.result = result
        self.raises = raises

    def __call__(self, env):
        self.calls.append(env)
        if self.raises is not None:
            raise self.raises
        return self.result


class FakeBridge:
    def __init__(self, raises=None):
        self.acks = []
        self.raises = raises

    def ack_event(self, event_id, body=""):
        self.acks.append((event_id, body))
        if self.raises is not None:
            raise self.raises


class FakeLS:
    def __init__(self, events=None, raises=None):
        self.events = list(events or [])
        self.raises = raises
        self.calls = []

    def list_events(self, **kwargs):
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return list(self.events)


def _iso(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc) \
        .isoformat().replace("+00:00", "Z")


def _raw_env(ts_ms, ttl_s=60.0, message_id="m-raw", nonce="0" * 32,
             to_agent=KALSHI, extra=None):
    """Envelope bytes signed over the given fields (for malformed-value cases)."""
    env = {
        "message_id": message_id,
        "correlation_id": "corr-raw",
        "from_agent": CODING,
        "to_agent": to_agent,
        "type": "task.request",
        "topic": "gap63-23",
        "ttl_s": ttl_s,
        "body": "raw",
        "ts_ms": ts_ms,
        "nonce": nonce,
    }
    if extra:
        env.update(extra)
    env["signature"] = n8n_webhook_auth.sign_body(
        env["ts_ms"], env["nonce"], agent_bus.canonical_envelope(env))
    return env


# ---------------------------------------------------------------------------
# canonical_envelope
# ---------------------------------------------------------------------------

def test_canonical_envelope_drops_signature_compact_and_keeps_order():
    env = {
        "message_id": "m1",
        "correlation_id": "c1",
        "from_agent": CODING,
        "to_agent": KALSHI,
        "type": "task.request",
        "topic": "t",
        "ttl_s": 60.0,
        "body": {"b": 1},
        "ts_ms": 123,
        "nonce": "n",
        "signature": "deadbeef",
    }
    expected = json.dumps(
        {k: v for k, v in env.items() if k != "signature"},
        separators=(",", ":"), ensure_ascii=False,
    )
    assert agent_bus.canonical_envelope(env) == expected
    assert "signature" not in agent_bus.canonical_envelope(env)
    # compact separators: no spaces after ':' or ','
    assert ": " not in agent_bus.canonical_envelope(env)
    assert ", " not in agent_bus.canonical_envelope(env)
    # key order preserved (first key is message_id, last is body)
    canon = agent_bus.canonical_envelope(env)
    assert canon.startswith('{"message_id":"m1"')
    # key order preserved: exactly the input order minus signature
    assert list(json.loads(canon)) == [
        "message_id", "correlation_id", "from_agent", "to_agent", "type",
        "topic", "ttl_s", "body", "ts_ms", "nonce",
    ]


def test_canonical_envelope_keeps_non_ascii_literal():
    env = {"body": {"u": "h\u00e9llo \u2603"}, "message_id": "m"}
    canon = agent_bus.canonical_envelope(env)
    assert "h\u00e9llo \u2603" in canon
    assert "\\u00e9" not in canon and "\\u2603" not in canon


def test_canonical_envelope_does_not_mutate_input():
    env = {"message_id": "m", "body": "x", "signature": "s"}
    snapshot = json.dumps(env, sort_keys=True)
    agent_bus.canonical_envelope(env)
    assert json.dumps(env, sort_keys=True) == snapshot
    assert env["signature"] == "s"


def test_canonical_envelope_empty_and_signature_only():
    assert agent_bus.canonical_envelope({}) == "{}"
    assert agent_bus.canonical_envelope({"signature": "s"}) == "{}"


def test_canonical_envelope_stable_across_calls():
    env = agent_bus.envelope(to_agent=KALSHI, body={"a": [1, 2]}, now_ms=1000)
    first = agent_bus.canonical_envelope(env)
    assert agent_bus.canonical_envelope(env) == first
    assert agent_bus.canonical_envelope(dict(env)) == first


# ---------------------------------------------------------------------------
# envelope()
# ---------------------------------------------------------------------------

def test_envelope_defaults_and_shapes(monkeypatch):
    env = agent_bus.envelope(to_agent=KALSHI, body={"a": 1}, now_ms=None)
    assert env["message_id"]
    assert env["correlation_id"]
    assert env["from_agent"] == CODING
    assert env["to_agent"] == KALSHI
    assert env["type"] == "task.request"
    assert env["topic"] == "kalshi-superbot"
    assert env["ttl_s"] == 60.0
    assert isinstance(env["ttl_s"], float)
    assert env["body"] == {"a": 1}
    assert isinstance(env["ts_ms"], int)
    assert isinstance(env["ts_ms"], int)
    assert len(env["nonce"]) == 32
    int(env["nonce"], 16)  # hex
    assert env["signature"] and len(env["signature"]) == 64
    assert "event_id" not in env


def test_envelope_signature_verifies_and_covers_body(monkeypatch):
    env = agent_bus.envelope(to_agent=KALSHI, body={"a": 1}, now_ms=None)
    ok, reason = n8n_webhook_auth.verify_request(
        env["ts_ms"], env["nonce"],
        agent_bus.canonical_envelope(env), env["signature"],
        now_ms=env["ts_ms"],
    )
    assert ok is True, reason
    # tampering with the body invalidates the signature
    tampered = dict(env, body={"a": 2})
    ok2, _ = n8n_webhook_auth.verify_request(
        tampered["ts_ms"], tampered["nonce"],
        agent_bus.canonical_envelope(tampered), tampered["signature"],
        now_ms=env["ts_ms"],
    )
    assert ok2 is False
    # and a stale timestamp is outside the window
    ok3, _ = n8n_webhook_auth.verify_request(
        env["ts_ms"], env["nonce"],
        agent_bus.canonical_envelope(env), env["signature"],
        now_ms=env["ts_ms"] + 120_000,
    )
    assert ok3 is False


def test_envelope_custom_fields_and_event_id(monkeypatch):
    env = agent_bus.envelope(
        to_agent=POLY, from_agent=KALSHI, type="finding", topic="gap63",
        correlation_id="corr-fixed", message_id="msg-fixed", body={"x": 1},
        event_id="evt-fixed", ttl_s=5, now_ms=1700000000000,
    )
    assert env["to_agent"] == POLY
    assert env["from_agent"] == KALSHI
    assert env["type"] == "finding"
    assert env["topic"] == "gap63"
    assert env["correlation_id"] == "corr-fixed"
    assert env["message_id"] == "msg-fixed"
    assert env["event_id"] == "evt-fixed"
    assert env["ttl_s"] == 5.0
    assert env["ts_ms"] == 1700000000000
    assert env["nonce"] != "0" * 32


def test_envelope_omits_event_id_when_absent_or_empty():
    base = agent_bus.envelope(to_agent=KALSHI, body="x", now_ms=None)
    assert "event_id" not in base
    empty = agent_bus.envelope(to_agent=KALSHI, body="x", event_id="",
                              now_ms=None)
    assert "event_id" not in empty


def test_envelope_default_ids_are_distinct(monkeypatch):
    a = agent_bus.envelope(to_agent=KALSHI, body="same", now_ms=None)
    b = agent_bus.envelope(to_agent=KALSHI, body="same", now_ms=None)
    assert a["message_id"] != b["message_id"]
    assert a["correlation_id"] != b["correlation_id"]
    assert a["nonce"] != b["nonce"]


def test_envelope_ttl_is_coerced_to_float():
    env = agent_bus.envelope(to_agent=KALSHI, body="x", ttl_s="7",
                            now_ms=None)
    assert env["ttl_s"] == 7.0
    assert isinstance(env["ttl_s"], float)


# ---------------------------------------------------------------------------
# port_for / _port_overrides
# ---------------------------------------------------------------------------

def test_port_for_builtin_map():
    assert agent_bus.port_for(CODING) == 41700
    assert agent_bus.port_for(KALSHI) == 41701
    assert agent_bus.port_for(POLY) == 41702
    assert agent_bus.BUS_PORTS == {
        CODING: 41700, KALSHI: 41701, POLY: 41702,
    }


def test_port_for_unknown_identity_returns_none():
    assert agent_bus.port_for("ubuntu:service:no_such_agent") is None


def test_port_for_env_override_wins(monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES",
                       json.dumps({KALSHI: 49999, CODING: 49998}))
    assert agent_bus.port_for(KALSHI) == 49999
    assert agent_bus.port_for(CODING) == 49998
    assert agent_bus.port_for(POLY) == 41702  # untouched stays built-in


def test_port_for_invalid_json_falls_back_to_builtin(monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES", "{not json")
    assert agent_bus.port_for(KALSHI) == 41701


def test_port_for_overrides_skip_non_integer_values(monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES", json.dumps(
        {KALSHI: "not-a-port", CODING: None, POLY: 0, "weird": [1, 2]}))
    assert agent_bus.port_for(KALSHI) == 41701  # non-int ignored
    assert agent_bus.port_for(CODING) == 41700  # None ignored
    assert agent_bus.port_for(POLY) == 0        # int 0 is kept as-is
    assert agent_bus.port_for("weird") is None  # unmapped


def test_port_for_empty_overrides_env_falls_back(monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES", "")
    assert agent_bus.port_for(KALSHI) == 41701


# ---------------------------------------------------------------------------
# peer_status / _parse_iso
# ---------------------------------------------------------------------------

def _event(created_at):
    return {"created_at": created_at, "type": "agent-heartbeat"}


def test_peer_status_alive_stale_and_boundary():
    now = 1_700_000_000.0
    ls = FakeLS([_event(_iso(int((now - 30) * 1000)))])
    assert agent_bus.peer_status(KALSHI, ls=ls, now=now) == "alive"

    ls_stale = FakeLS([_event(_iso(int((now - 61) * 1000)))])
    assert agent_bus.peer_status(KALSHI, ls=ls_stale, now=now) == "stale"

    # exactly at max_age_s is still alive (0 <= age <= max_age_s)
    ls_edge = FakeLS([_event(_iso(int((now - 60) * 1000)))])
    assert agent_bus.peer_status(KALSHI, ls=ls_edge, now=now) == "alive"


def test_peer_status_uses_newest_heartbeat_first():
    now = 1_700_000_000.0
    # list_events returns newest first; a fresh beat beats an old one
    ls = FakeLS([
        _event(_iso(int((now - 5) * 1000))),
        _event(_iso(int((now - 500) * 1000))),
    ])
    assert agent_bus.peer_status(KALSHI, ls=ls, now=now) == "alive"


def test_peer_status_unknown_for_empty_events():
    assert agent_bus.peer_status(KALSHI, ls=FakeLS([]),
                                now=1_700_000_000.0) == "unknown"


@pytest.mark.parametrize("created", [None, "", "not-a-date", "123", 0])
def test_peer_status_unknown_for_unparsable_created_at(created):
    now = 1_700_000_000.0
    ls = FakeLS([_event(created)])
    assert agent_bus.peer_status(KALSHI, ls=ls, now=now) == "unknown"


def test_peer_status_numeric_created_at_and_naive_iso():
    now = 1_700_000_000.0
    # numeric created_at is SECONDS (not ms)
    ls_num = FakeLS([_event(now - 10)])
    assert agent_bus.peer_status(KALSHI, ls=ls_num, now=now) == "alive"
    # naive ISO is treated as UTC
    naive = datetime.fromtimestamp(now - 20, tz=timezone.utc) \
        .replace(tzinfo=None).isoformat()
    ls_naive = FakeLS([_event(naive)])
    assert agent_bus.peer_status(KALSHI, ls=ls_naive, now=now) == "alive"


def test_peer_status_clock_skew_is_unknown():
    now = 1_700_000_000.0
    ls = FakeLS([_event(_iso(int((now + 5) * 1000)))])
    assert agent_bus.peer_status(KALSHI, ls=ls, now=now) == "unknown"


def test_peer_status_unknown_when_logstream_raises():
    ls = FakeLS(raises=RuntimeError("db down"))
    assert agent_bus.peer_status(KALSHI, ls=ls,
                                now=1_700_000_000.0) == "unknown"


def test_peer_status_queries_logstream_with_expected_kwargs():
    now = 1_700_000_000.0
    ls = FakeLS([_event(_iso(int((now - 1) * 1000)))])
    agent_bus.peer_status(KALSHI, ls=ls, now=now, max_age_s=120)
    assert ls.calls == [{
        "topic": "agent-heartbeat",
        "from_agent": KALSHI,
        "order": "desc",
        "limit": 1,
    }]


def test_peer_alive_matches_peer_status():
    now = 1_700_000_000.0
    assert agent_bus.peer_alive(
        KALSHI, ls=FakeLS([_event(_iso(int((now - 1) * 1000)))]), now=now
    ) is True
    assert agent_bus.peer_alive(
        KALSHI, ls=FakeLS([_event(_iso(int((now - 90) * 1000)))]), now=now
    ) is False


# ---------------------------------------------------------------------------
# BusReceiver.receive - input validation
# ---------------------------------------------------------------------------

def test_receive_non_dict_rejected():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    assert rx.receive("not-a-dict") == {
        "ok": False, "reason": "envelope must be a JSON object",
    }
    assert rx.receive(None) == {
        "ok": False, "reason": "envelope must be a JSON object",
    }
    assert rec.calls == []


@pytest.mark.parametrize("mid", [None, "", 123, ["m"]])
def test_receive_missing_or_invalid_message_id(mid):
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    # envelope() coerces a non-empty message_id to str, so the guard cases are
    # installed after signing; the guard runs before verification, so the
    # tampered field is still rejected as "missing or invalid".
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    env["message_id"] = mid
    assert rx.receive(env) == {
        "ok": False, "reason": "missing or invalid message_id",
    }
    assert rec.calls == []


def test_receive_message_id_too_long_boundary():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    ok_env = agent_bus.envelope(to_agent=KALSHI, body="x",
                               message_id="a" * 512,
                               now_ms=None)
    assert rx.receive(ok_env) == {"ok": True, "message_id": "a" * 512}
    too_long = agent_bus.envelope(to_agent=KALSHI, body="x",
                                 message_id="b" * 513,
                                 now_ms=None)
    assert rx.receive(too_long) == {
        "ok": False, "reason": "message_id too long",
    }


def test_receive_not_addressed_to_me_and_wildcard():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    other = agent_bus.envelope(to_agent=POLY, body="x",
                              now_ms=None)
    assert rx.receive(other) == {
        "ok": False, "reason": "not addressed to me", "to_agent": POLY,
    }
    assert rec.calls == []
    wildcard = agent_bus.envelope(to_agent="*", body="x",
                                 now_ms=None)
    assert rx.receive(wildcard)["ok"] is True
    assert len(rec.calls) == 1


def test_receive_tampered_signature_rejected_and_logged():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    tampered = dict(env, signature="0" * 64)
    resp = rx.receive(tampered)
    assert resp["ok"] is False
    assert resp["reason"].startswith("verify: ")
    assert rec.calls == []
    assert len(rx.rejected) == 1
    assert rx.rejected[0]["message_id"] == env["message_id"]


def test_receive_expired_envelope_goes_to_dead_letters():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    # ttl_s=10 with a 30s-old timestamp: inside the 60s HMAC window but past
    # the envelope TTL, so the receiver dead-letters it (the reachable path,
    # since ttl_s >= 60 would also fail the freshness check first).
    env = agent_bus.envelope(to_agent=KALSHI, body="x", ttl_s=10,
                            now_ms=int(time.time() * 1000) - 30_000)
    resp = rx.receive(env)
    assert resp == {"ok": False, "reason": "expired", "dead_letter": True}
    assert rec.calls == []
    assert len(rx.dead_letters) == 1
    assert rx.dead_letters[0]["message_id"] == env["message_id"]


def test_receive_zero_ttl_falls_back_to_default_ttl():
    # ttl_s=0 is falsy, so the receiver substitutes DEFAULT_TTL_S (60s): a
    # fresh envelope is accepted rather than expired. Pinned current behavior.
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x", ttl_s=0,
                            now_ms=int(time.time() * 1000))
    resp = rx.receive(env)
    assert resp == {"ok": True, "message_id": env["message_id"]}
    assert len(rec.calls) == 1


def test_receive_tiny_ttl_expires_past_its_ttl():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x", ttl_s=0.001,
                            now_ms=int(time.time() * 1000) - 2_000)
    resp = rx.receive(env)
    assert resp == {"ok": False, "reason": "expired", "dead_letter": True}
    assert rec.calls == []


def test_receive_bad_ttl_or_ts_returns_bad_ttl_or_ts(monkeypatch):
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    # ttl_s is not numeric: signature valid, float() raises inside the guard.
    bad_ttl = _raw_env(int(time.time() * 1000), ttl_s="not-a-number")
    assert rx.receive(bad_ttl) == {
        "ok": False, "reason": "bad ttl_s or ts_ms",
    }
    # ts_ms is not an integer: verification is stubbed valid so the parse
    # branch is reached deterministically (sign_body requires an int ts).
    env = _raw_env(int(time.time() * 1000))
    env["ts_ms"] = "not-a-timestamp"
    monkeypatch.setattr(agent_bus.n8n_webhook_auth, "verify_request",
                        lambda *a, **k: (True, ""))
    assert rx.receive(env) == {
        "ok": False, "reason": "bad ttl_s or ts_ms",
    }


# ---------------------------------------------------------------------------
# BusReceiver.receive - dedupe, handler, acks, stats
# ---------------------------------------------------------------------------

def test_receive_duplicate_message_id_processed_once():
    rec = Recorder()
    bridge = FakeBridge()
    rx = agent_bus.BusReceiver(KALSHI, rec, bridge=bridge)
    env = agent_bus.envelope(to_agent=KALSHI, body="once", event_id="evt-1",
                            now_ms=None)
    first = rx.receive(env)
    second = rx.receive(env)
    assert first == {"ok": True, "message_id": env["message_id"]}
    assert second == {"ok": True, "duplicate": True,
                     "message_id": env["message_id"]}
    assert len(rec.calls) == 1
    assert len(bridge.acks) == 1  # the duplicate neither re-runs nor re-acks
    assert rx.stats()["seen"] == 1


def test_receive_seen_entries_expire_after_replay_ttl(monkeypatch):
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="rotate", ttl_s=3600)
    clock = [env["ts_ms"]]
    rx.now_ms = lambda: clock[0]
    # A replay 61s later is outside the 60s HMAC window, so verification is
    # stubbed valid to isolate the message_id TTL expiry; the dedupe itself
    # is covered by test_receive_duplicate_message_id_processed_once.
    monkeypatch.setattr(agent_bus.n8n_webhook_auth, "verify_request",
                        lambda *a, **k: (True, ""))
    assert rx.receive(env)["ok"] is True
    clock[0] += 61_000  # past MESSAGE_ID_TTL_MS, still inside ttl_s
    again = rx.receive(env)
    assert again["ok"] is True
    assert "duplicate" not in again
    assert len(rec.calls) == 2


def test_receive_handler_exception_is_swallowed():
    rec = Recorder(raises=RuntimeError("handler boom"))
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    resp = rx.receive(env)
    assert resp == {"ok": True, "message_id": env["message_id"]}
    assert len(rx.received) == 1


def test_receive_acks_bridge_when_event_id_present():
    rec = Recorder()
    bridge = FakeBridge()
    rx = agent_bus.BusReceiver(KALSHI, rec, bridge=bridge)
    env = agent_bus.envelope(to_agent=KALSHI, body="x", event_id="evt-9",
                            now_ms=None)
    assert rx.receive(env)["ok"] is True
    assert bridge.acks == [("evt-9", f"received by {KALSHI}")]


def test_receive_does_not_ack_without_event_id():
    rec = Recorder()
    bridge = FakeBridge()
    rx = agent_bus.BusReceiver(KALSHI, rec, bridge=bridge)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    assert rx.receive(env)["ok"] is True
    assert bridge.acks == []


def test_receive_bridge_failure_is_swallowed():
    rec = Recorder()
    bridge = FakeBridge(raises=RuntimeError("ack down"))
    rx = agent_bus.BusReceiver(KALSHI, rec, bridge=bridge)
    env = agent_bus.envelope(to_agent=KALSHI, body="x", event_id="evt-2",
                            now_ms=None)
    resp = rx.receive(env)
    assert resp == {"ok": True, "message_id": env["message_id"]}
    assert len(rx.received) == 1


def test_receive_persisted_false_is_surfaced():
    rec = Recorder(result={"persisted": False})
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    assert rx.receive(env) == {
        "ok": True, "message_id": env["message_id"], "persisted": False,
    }


def test_receive_handler_none_has_no_persisted_key():
    rec = Recorder(result=None)
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    resp = rx.receive(env)
    assert resp == {"ok": True, "message_id": env["message_id"]}
    assert "persisted" not in resp


def test_receive_trims_received_to_max():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    for i in range(agent_bus.MAX_RECEIVED + 6):
        env = agent_bus.envelope(to_agent=KALSHI, body=f"m{i}",
                                message_id=f"m{i}",
                                now_ms=None)
        assert rx.receive(env)["ok"] is True
    assert len(rx.received) == agent_bus.MAX_RECEIVED
    assert rx.stats()["received"] == agent_bus.MAX_RECEIVED


def test_receive_trims_dead_letters_to_max():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    base = int(time.time() * 1000) - 30_000
    for i in range(agent_bus.MAX_DEAD_LETTERS + 6):
        env = _raw_env(base + i, ttl_s=10,
                       message_id=f"old{i}")
        assert rx.receive(env)["dead_letter"] is True
    assert len(rx.dead_letters) == agent_bus.MAX_DEAD_LETTERS


def test_receive_stats_counts():
    rec = Recorder()
    rx = agent_bus.BusReceiver(KALSHI, rec)
    env = agent_bus.envelope(to_agent=KALSHI, body="x",
                            now_ms=None)
    rx.receive(env)
    bad = _raw_env(int(time.time() * 1000) - 30_000, ttl_s=10,
                   message_id="dead")
    rx.receive(bad)
    stats = rx.stats()
    assert stats == {
        "identity": KALSHI,
        "received": 1,
        "rejected": 0,
        "dead_letters": 1,
        "seen": 1,
    }


# ---------------------------------------------------------------------------
# post_envelope
# ---------------------------------------------------------------------------

def test_post_envelope_broadcast_is_rejected_without_transport():
    calls = []

    def transporter(url, data, timeout):
        calls.append((url, data, timeout))
        return {"ok": True}

    resp = agent_bus.post_envelope(
        {"to_agent": "*"}, transporter=transporter, timeout=0.5)
    assert resp == {"ok": False, "reason": "broadcast: no push target"}
    assert calls == []


def test_post_envelope_unknown_target_has_no_port():
    calls = []

    def transporter(url, data, timeout):
        calls.append(url)
        return {"ok": True}

    resp = agent_bus.post_envelope(
        {"to_agent": "ubuntu:service:no_such_agent"},
        transporter=transporter, timeout=0.5,
    )
    assert resp == {"ok": False,
                    "reason": "no bus port for ubuntu:service:no_such_agent"}
    assert calls == []


def test_post_envelope_uses_transporter_with_url_and_bytes():
    seen = {}

    def transporter(url, data, timeout):
        seen["url"] = url
        seen["data"] = data
        seen["timeout"] = timeout
        return {"ok": True, "message_id": "m"}

    env = agent_bus.envelope(to_agent=KALSHI, body="push",
                            now_ms=None)
    resp = agent_bus.post_envelope(env, port=41701, transporter=transporter,
                                  timeout=0.75)
    assert resp == {"ok": True, "message_id": "m"}
    assert seen["url"] == "http://127.0.0.1:41701/message"
    assert seen["data"] == json.dumps(
        env, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert seen["timeout"] == 0.75


def test_post_envelope_transporter_none_result_means_ok():
    resp = agent_bus.post_envelope(
        {"to_agent": KALSHI, "message_id": "m"}, port=41701,
        transporter=lambda url, data, timeout: None, timeout=0.5,
    )
    assert resp == {"ok": True}


def test_post_envelope_transporter_exception_is_reported():
    def boom(url, data, timeout):
        raise RuntimeError("transport down")

    resp = agent_bus.post_envelope(
        {"to_agent": KALSHI, "message_id": "m"}, port=41701,
        transporter=boom, timeout=0.5,
    )
    assert resp == {"ok": False, "error": "RuntimeError: transport down"}


def test_post_envelope_uses_env_port_override_when_port_none(monkeypatch):
    monkeypatch.setenv("AGENT_BUS_PORT_OVERRIDES", json.dumps({KALSHI: 49999}))
    seen = {}

    def transporter(url, data, timeout):
        seen["url"] = url
        return {"ok": True}

    resp = agent_bus.post_envelope(
        {"to_agent": KALSHI, "message_id": "m"},
        transporter=transporter, timeout=0.5,
    )
    assert resp["ok"] is True
    assert seen["url"] == "http://127.0.0.1:49999/message"


def test_post_envelope_default_http_unparsable_response(monkeypatch):
    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        return _Resp(b"x" * 300)

    monkeypatch.setattr(agent_bus._urlrequest, "urlopen", fake_urlopen)
    resp = agent_bus.post_envelope(
        {"to_agent": KALSHI, "message_id": "m"}, port=41701, timeout=0.5,
    )
    assert resp["ok"] is True
    assert resp["unparsed_response"] == "x" * 200
    assert captured["url"] == "http://127.0.0.1:41701/message"
    assert captured["timeout"] == 0.5


# ---------------------------------------------------------------------------
# BusServer HTTP surface (loopback only, ephemeral port)
# ---------------------------------------------------------------------------

def test_bus_server_http_health_status_and_errors(monkeypatch):
    rec = Recorder()
    server = agent_bus.BusServer(
        agent_bus.BusReceiver(KALSHI, rec), port=0)
    port = server.start()
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"ok": True}

        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/status", timeout=2) as resp:
            assert resp.status == 200
            status = json.loads(resp.read())
            assert status["identity"] == KALSHI
            assert status["received"] == 0

        # unknown path -> 404
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/nope", timeout=2)
        assert exc.value.code == 404

        # invalid JSON -> 400 invalid JSON
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/message", data=b"not json",
            method="POST", headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=2)
        assert exc.value.code == 400
        assert json.loads(exc.value.read())["reason"] == "invalid JSON"

        # JSON array (not an object) -> 400 missing message_id
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/message",
            data=b"[1,2]", method="POST",
            headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=2)
        assert exc.value.code == 400
        assert json.loads(exc.value.read())["reason"] == "missing message_id"

        # valid envelope over HTTP reaches the handler
        env = agent_bus.envelope(to_agent=KALSHI, body="http push",
                                now_ms=None)
        resp = agent_bus.post_envelope(env, port=port, timeout=2)
        assert resp["ok"] is True
        assert len(rec.calls) == 1
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/status", timeout=2) as resp:
            assert json.loads(resp.read())["received"] == 1
    finally:
        server.stop()


def test_bus_server_stop_is_idempotent():
    server = agent_bus.BusServer(
        agent_bus.BusReceiver(KALSHI, Recorder()), port=0)
    server.start()
    server.stop()
    server.stop()  # second stop must not raise
    assert server._httpd is None and server._thread is None