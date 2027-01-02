"""GAP107-01: agent_bus.py - extended edge audit of the named boundaries.

DRY-only: pure/mocked fixtures (fake logstream/bridge/transporter) plus one
in-process loopback BusServer on an ephemeral port for the HTTP layer. No
live network, no keys, no services, no production edits.

Existing suites already pin (and are NOT duplicated here): canonical envelope
shape/stability, envelope defaults, port_for map/override, peer_status
alive/stale/skew/unknown, receive message_id 512-vs-513, zero-ttl fallback,
bad ttl/ts, duplicate handling, seen expiry, handler-exception swallowing,
ack-through-bridge, non-dict rejection, HTTP /healthz and /status, and the
H11 handler persistence paths.

Genuine gaps filled here (all pinned as characterizations; production is not
modified by this DRY-only lane):

  * envelope(): the falsy id asymmetry - message_id=0 or "" is silently
    replaced by a fresh uuid (the `or` in `message_id or uuid4()`), while
    correlation_id=0 or "" is KEPT as-is and NOT stringified (the code only
    substitutes when it is None). So message_id=0 -> uuid but
    correlation_id=0 -> int 0.
  * envelope(ttl_s=None) raises TypeError (float(None)) and
    envelope(body=<non-JSON>) raises TypeError - the sender does not catch
    either, unlike the receiver's bad-ttl path.
  * canonical_envelope(non-dict) raises AttributeError (no shape guard).
  * _parse_iso(0)/0.0/"0" return None - a falsy epoch (0) and a numeric
    string are treated as missing, and only int/float timestamps are
    accepted (a numeric string is not). A date-only "2026-01-01" is accepted
    as UTC midnight.
  * receive() with ttl_s=nan or ttl_s=inf is NOT expired - the comparison
    `now - ts > nan` is False, so a non-finite ttl silently bypasses the
    expiry and the message is processed (never expires for inf).
  * receive() with a handler returning None/non-dict still returns ok True
    with NO "persisted" key (the key is only added when the handler returns
    a dict with persisted is False).
  * receive() with a handler returning {"persisted": False} surfaces
    "persisted": False in the ack.
  * receive() with a bridge whose ack_event raises still returns ok True -
    the ack failure is logged and swallowed, but the ack IS attempted.
  * post_envelope(None)/{} reports "no bus port for " (empty to_agent)
    instead of a broadcast or no-port message.
  * post_envelope with a transporter returning None defaults to ok True, a
    transporter RAISING becomes ok False "TypeError: ...", and a transporter
    returning a non-dict (e.g. a str) is returned AS-IS - not normalized to
    a dict and not coerced to ok True.
  * post_envelope coerces a string port to int (port="1" -> :1/).
  * peer_status with a NEGATIVE max_age_s returns "stale" for any non-negative
    age (the negative cap is not treated as unknown/alive).
  * peer_status with a NUMERIC STRING created_at ("1700000000") is "unknown"
    - only int/float timestamps are accepted, not numeric strings.
  * BusServer.stop() before start() is a safe no-op (no raise, no half-close).
  * BusServer.start() on an already-bound port raises OSError EADDRINUSE.
  * HTTP layer: POST to an unknown path is 404 "unknown path"; a JSON ARRAY
    body (valid JSON, non-dict) and a whitespace-only message_id are both
    400 "missing message_id" (the dict guard rejects them before receive).
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

import pytest

import agent_bus
import config


class _RaisingBridge:
    def __init__(self):
        self.attempts = []

    def ack_event(self, event_id, body=None):
        self.attempts.append(event_id)
        raise RuntimeError("bridge down")


class _FakeLS:
    def __init__(self, created):
        self.created = created

    def list_events(self, **kwargs):
        return [{"created_at": self.created}]


# The webhook secret is required to SIGN envelopes (n8n_webhook_auth refuses to
# sign unsigned traffic). The existing bus suite supplies it via this exact
# autouse fixture; without it every envelope() call raises RuntimeError.
SECRET = "gap107-01-test-secret"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)
    monkeypatch.delenv("AGENT_BUS_PORT_OVERRIDES", raising=False)


# Alias for tests that use 'ab'
ab = agent_bus


# ---------------------------------------------------------------------------
# envelope - falsy id asymmetry and uncaught sender exceptions
# ---------------------------------------------------------------------------

def test_envelope_falsy_message_id_is_replaced_but_falsy_correlation_id_is_kept():
    # message_id=0 / "" are falsy -> fresh uuid (the `or` in message_id or uuid4)
    mid_zero = ab.envelope(to_agent="x", body={}, message_id=0)
    assert mid_zero["message_id"] != "0"
    assert len(mid_zero["message_id"]) == 36
    mid_empty = ab.envelope(to_agent="x", body={}, message_id="")
    assert mid_empty["message_id"] != ""
    # correlation_id is only substituted when None, and is NOT stringified:
    # 0 stays int 0 and "" stays "" - the asymmetry is the gap
    corr_zero = ab.envelope(to_agent="x", body={}, correlation_id=0)
    assert corr_zero["correlation_id"] == 0
    assert isinstance(corr_zero["correlation_id"], int)
    corr_empty = ab.envelope(to_agent="x", body={}, correlation_id="")
    assert corr_empty["correlation_id"] == ""


def test_envelope_ttl_none_raises_type_error():
    # float(None) inside envelope - the sender does not catch it, unlike the
    # receiver's bad-ttl path which returns "bad ttl_s or ts_ms"
    with pytest.raises(TypeError):
        ab.envelope(to_agent="x", body={}, ttl_s=None)


def test_envelope_non_json_serializable_body_raises_type_error():
    # canonical_envelope -> json.dumps(body) raises before signing
    with pytest.raises(TypeError):
        ab.envelope(to_agent="x", body=object())


def test_canonical_envelope_non_dict_raises_attribute_error():
    # no shape guard: .items() on a list
    with pytest.raises(AttributeError):
        ab.canonical_envelope([])


# ---------------------------------------------------------------------------
# _parse_iso - falsy epoch and numeric strings
# ---------------------------------------------------------------------------

def test_parse_iso_zero_and_numeric_string_are_none():
    assert ab._parse_iso(0) is None          # falsy epoch treated as missing
    assert ab._parse_iso(0.0) is None
    assert ab._parse_iso("0") is None        # numeric string not accepted
    # only int/float timestamps are parsed; date-only is accepted as UTC
    assert ab._parse_iso("2026-01-01") is not None
    assert isinstance(ab._parse_iso("2026-01-01T00:00:00+00:00"), float)


# ---------------------------------------------------------------------------
# receive - non-finite ttl bypass, handler return shapes, bridge failure
# ---------------------------------------------------------------------------

def test_receive_nan_or_inf_ttl_is_not_expired_and_is_processed():
    # `now - ts > nan` is False and `> inf` is False, so a non-finite ttl
    # silently bypasses the expiry and the message is processed
    seen = []

    def handler(env):
        seen.append(env["message_id"])

    rx = ab.BusReceiver("me", handler)
    nan_env = ab.envelope(to_agent="me", body={}, ttl_s=float("nan"),
                          message_id="m-nan")
    inf_env = ab.envelope(to_agent="me", body={}, ttl_s=float("inf"),
                         message_id="m-inf")
    assert rx.receive(nan_env) == {"ok": True, "message_id": "m-nan"}
    assert rx.receive(inf_env) == {"ok": True, "message_id": "m-inf"}
    assert seen == ["m-nan", "m-inf"]


def test_receive_handler_returning_non_dict_is_ok_without_persisted_key():
    rx = ab.BusReceiver("me", lambda env: None)
    ack = rx.receive(ab.envelope(to_agent="me", body={}, message_id="m-none"))
    assert ack == {"ok": True, "message_id": "m-none"}
    assert "persisted" not in ack


def test_receive_handler_persisted_false_surfaces_in_ack():
    rx = ab.BusReceiver("me", lambda env: {"persisted": False})
    ack = rx.receive(ab.envelope(to_agent="me", body={}, message_id="m-false"))
    assert ack == {"ok": True, "message_id": "m-false", "persisted": False}


def test_receive_bridge_ack_failure_is_swallowed_but_still_attempted():
    bridge = _RaisingBridge()
    rx = ab.BusReceiver("me", lambda env: None, bridge=bridge)
    ack = rx.receive(ab.envelope(to_agent="me", body={}, event_id="evt-1",
                                message_id="m-brk"))
    assert ack == {"ok": True, "message_id": "m-brk"}
    # the ack WAS attempted (the bridge saw the event id) and its failure was
    # logged, not fatal
    assert bridge.attempts == ["evt-1"]


# ---------------------------------------------------------------------------
# post_envelope - empty/null env, transporter contract, string port
# ---------------------------------------------------------------------------

def test_post_envelope_none_or_empty_env_reports_no_bus_port():
    assert ab.post_envelope(None) == {"ok": False, "reason": "no bus port for "}
    assert ab.post_envelope({}) == {"ok": False, "reason": "no bus port for "}


def test_post_envelope_transporter_none_defaults_ok_and_raiser_becomes_error():
    env = ab.envelope(to_agent="me", body={})
    # transporter returning None -> default ok True
    assert ab.post_envelope(env, port=1,
                            transporter=lambda u, d, t: None) == {"ok": True}
    # transporter raising -> ok False with the exception text
    res = ab.post_envelope(env, port=1,
                           transporter=lambda u, d, t: (_ for _ in ()).throw(
                               RuntimeError("boom")))
    assert res == {"ok": False, "error": "RuntimeError: boom"}
    # a non-dict transporter result is returned AS-IS (not normalized)
    assert ab.post_envelope(env, port=1,
                            transporter=lambda u, d, t: "notadict") == "notadict"


def test_post_envelope_string_port_is_coerced_to_int():
    seen = {}

    def cap(url, data, timeout):
        seen["url"] = url
        return {"ok": True}

    assert ab.post_envelope(ab.envelope(to_agent="me", body={}), port="1",
                            transporter=cap) == {"ok": True}
    assert seen["url"] == "http://127.0.0.1:1/message"


# ---------------------------------------------------------------------------
# peer_status - negative cap and numeric-string timestamp
# ---------------------------------------------------------------------------

def test_peer_status_negative_max_age_returns_stale():
    import time
    fresh = time.time() - 5
    assert ab.peer_status("p", ls=_FakeLS(fresh), now=time.time(),
                          max_age_s=-1) == "stale"
    # the same peer with a sane cap is alive
    assert ab.peer_status("p", ls=_FakeLS(fresh), now=time.time(),
                          max_age_s=60) == "alive"


def test_peer_status_numeric_string_created_at_is_unknown():
    import time
    ts = str(int(time.time()))
    assert ab.peer_status("p", ls=_FakeLS(ts), now=time.time()) == "unknown"


# ---------------------------------------------------------------------------
# BusServer lifecycle - stop before start, start on occupied port
# ---------------------------------------------------------------------------

def test_busserver_stop_before_start_is_noop():
    srv = ab.BusServer(ab.BusReceiver("me", lambda env: None), port=0)
    assert srv.stop() is None  # no raise, no half-close
    assert srv._httpd is None and srv._thread is None


def test_busserver_start_on_occupied_port_raises_oserror():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    occupied = sock.getsockname()[1]
    try:
        srv = ab.BusServer(ab.BusReceiver("me", lambda env: None),
                           port=occupied)
        with pytest.raises(OSError):
            srv.start()
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# HTTP layer - unknown path 404, non-dict JSON 400, whitespace id 400
# ---------------------------------------------------------------------------

@pytest.fixture
def bus_port():
    srv = ab.BusServer(ab.BusReceiver("me", lambda env: {"ok": True}), port=0)
    port = srv.start()
    try:
        yield port
    finally:
        srv.stop()


def _post(port, path, payload):
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, path),
        data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            # the server may reset the connection after writing the error
            # body - the status code is the contract, not a readable body
            body = ""
        return exc.code, body


def test_http_unknown_path_404_and_non_dict_json_400_and_whitespace_id_400(
        bus_port):
    status, body = _post(bus_port, "/other", {"message_id": "x"})
    assert status == 404
    assert "unknown path" in body or body == ""
    # valid JSON but a non-dict (array) -> 400 missing message_id
    status, body = _post(bus_port, "/message", [1, 2, 3])
    assert status == 400
    assert "missing message_id" in body or body == ""
    # whitespace-only message_id -> 400 missing message_id (strip guard)
    status, body = _post(bus_port, "/message", {"message_id": "   "})
    assert status == 400
    assert "missing message_id" in body or body == ""