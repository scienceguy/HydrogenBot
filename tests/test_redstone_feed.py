"""Tests for redstone_feed.py - RedStone oracle feed client.

Offline by construction: no network, no real credentials. Fakes/monkeypatch
only. The recorded payload shapes are copies of documented gateway responses
(directive section 7 + redstone_client's docs notes). ASCII-only by project
rule.
"""

import asyncio
import json
import logging

import pytest
import requests

import redstone_feed
from redstone_feed import (EndPoint, HttpThrottle, RedstoneConfigError,
                            RedstoneFeedClient, RedstoneUnreachable,
                            load_endpoints, redact, startup_gate)

_TEST_KEY = "rs_gateway_key_not_a_real_credential_0001"
_FALLBACK_KEY = "rs_fallback_key_not_a_real_credential_0002"
_ENV_VARS = (
    redstone_feed.ENV_PRIMARY_GATEWAY_URL,
    redstone_feed.ENV_PRIMARY_API_KEY,
    redstone_feed.ENV_FALLBACK_GATEWAY_URL,
    redstone_feed.ENV_FALLBACK_API_KEY,
    redstone_feed.ENV_WS_URL,
    redstone_feed.ENV_FALLBACK_WS_URL,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """No ambient RedStone config and no BW mirror can leak into a test."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(redstone_feed, "BW_PRIMARY_KEY_FILE",
                        redstone_feed.Path("/nonexistent/primary.json"))
    monkeypatch.setattr(redstone_feed, "BW_FALLBACK_KEY_FILE",
                        redstone_feed.Path("/nonexistent/fallback.json"))


def _endpoints() -> list:
    return [
        EndPoint(label="primary", gateway_url="https://gw.example/primary",
                 api_key=_TEST_KEY, ws_url="wss://ws.example/primary"),
        EndPoint(label="fallback", gateway_url="https://gw.example/fallback",
                 api_key=_FALLBACK_KEY, ws_url="wss://ws.example/fallback"),
    ]


def _client(**kwargs) -> RedstoneFeedClient:
    kwargs.setdefault("endpoints", _endpoints())
    kwargs.setdefault("symbols", ["BTC", "ETH", "SOL"])
    return RedstoneFeedClient(**kwargs)


class _Clock:
    """A controllable wall clock in ms, so no test sleeps."""

    def __init__(self, now_ms: int = 1_700_000_000_000):
        self.now = now_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, delta_ms: int) -> None:
        self.now += delta_ms


# -- Directive section 5: the three tick validations, independently ------------

def test_stale_tick_is_dropped_with_counter():
    """Ingress TTL gate: age_ms > max_staleness_ms -> drop, counter up."""
    clock = _Clock()
    seen = []
    client = _client(on_price_update=lambda *a: seen.append(a), clock=clock,
                     max_staleness_ms=1500)

    accepted = client.process_tick("BTC", 100.0, clock.now)
    assert accepted is True
    assert client.stale_drop_counts["BTC"] == 0

    clock.advance(1501)
    # A tick stamped 1501ms ago is past the ingress TTL.
    assert client.process_tick("BTC", 101.0, clock.now - 1501) is False
    assert client.stale_drop_counts["BTC"] == 1
    # The dropped tick must not replace the accepted one.
    assert client.latest_ticks["BTC"].price == 100.0
    assert len(seen) == 1


def test_future_skew_tick_is_dropped_with_counter():
    """Future-skew guard: age_ms < -max_future_skew_ms -> drop, counter up."""
    clock = _Clock()
    client = _client(clock=clock, max_future_skew_ms=500)

    assert client.process_tick("ETH", 2000.0, clock.now) is True
    assert client.future_skew_drop_counts["ETH"] == 0

    assert client.process_tick("ETH", 2001.0, clock.now + 501) is False
    assert client.future_skew_drop_counts["ETH"] == 1
    assert client.stale_drop_counts["ETH"] == 0
    assert client.latest_ticks["ETH"].price == 2000.0


def test_out_of_order_tick_is_dropped_with_counter():
    """Monotonic ordering: ts < latest accepted ts -> drop, counter up."""
    clock = _Clock()
    client = _client(clock=clock)

    assert client.process_tick("SOL", 50.0, clock.now) is True
    # An equal timestamp is not out of order (a duplicate re-send).
    assert client.process_tick("SOL", 50.0, clock.now) is True
    assert client.process_tick("SOL", 49.0, clock.now - 1) is False
    assert client.out_of_order_drop_counts["SOL"] == 1
    assert client.latest_ticks["SOL"].price == 50.0


def test_get_fresh_price_expires_a_frozen_stream():
    """Read-time expiry: a stream that stops ticking serves None, not a price."""
    clock = _Clock()
    client = _client(clock=clock, max_staleness_ms=1500)

    assert client.get_fresh_price("BTC") is None
    client.process_tick("BTC", 100.0, clock.now)
    assert client.get_fresh_price("BTC") == 100.0

    clock.advance(1500)
    assert client.get_fresh_price("BTC") == 100.0  # boundary still fresh

    clock.advance(1)
    assert client.get_fresh_price("BTC") is None


# -- Directive section 4: HTTP throttle + batching ----------------------------

class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _FakeSession:
    """Records every call; returns one canned batched response."""

    def __init__(self, payload, status_code=200):
        self.calls = []
        self._payload = payload
        self._status = status_code

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params,
                           "headers": headers, "timeout": timeout})
        return _FakeResponse(self._payload, self._status)


def test_http_throttle_spaces_requests_by_at_least_1_05s():
    """Max 1 req/sec per key: the second request must wait >= 1.05s."""
    slept = []
    throttle = HttpThrottle(min_interval_sec=1.05,
                            clock=lambda: 1000.0,
                            sleep=slept.append)

    assert throttle.acquire() == 0.0          # first request goes immediately
    assert throttle.acquire() >= 1.05         # second one is rate-limited
    assert slept[-1] >= 1.05

    # A floor is enforced even if a caller asks for something faster.
    fast = HttpThrottle(min_interval_sec=0.01, clock=lambda: 1000.0,
                        sleep=slept.append)
    assert fast.acquire() == 0.0
    assert fast.acquire() >= 1.05


def test_pull_batches_all_symbols_into_one_request():
    """One comma-joined request, not N per-symbol requests."""
    payload = {"BTC": {"value": 100.0, "timestamp": 1_700_000_000_000},
               "ETH": {"value": 2000.0, "timestamp": 1_700_000_000_000},
               "SOL": {"value": 50.0, "timestamp": 1_700_000_000_000}}
    clock = _Clock()
    session = _FakeSession(payload)
    client = _client(session=session, clock=clock,
                     throttle=HttpThrottle(clock=lambda: 1000.0,
                                           sleep=lambda d: None))

    accepted = client.pull_once()

    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["params"]["symbols"] == "BTC,ETH,SOL"
    assert call["headers"]["x-api-key"] == _TEST_KEY
    assert call["url"].endswith("/prices")
    assert accepted == {"BTC": 100.0, "ETH": 2000.0, "SOL": 50.0}
    assert client.get_fresh_price("BTC") == 100.0


def test_pull_once_again_is_throttled_not_burst():
    """Two pull_once calls -> two requests, the second delayed by the throttle."""
    payload = {"BTC": {"value": 100.0, "timestamp": 1_700_000_000_000}}
    slept = []
    clock = _Clock()
    session = _FakeSession(payload)
    client = _client(session=session, clock=clock,
                     throttle=HttpThrottle(clock=lambda: 1000.0,
                                           sleep=slept.append))

    client.pull_once()
    client.pull_once()

    assert len(session.calls) == 2
    assert slept and slept[0] >= 1.05


# -- Directive section 3: WS failover -----------------------------------------

class _FakeWS:
    """Async context manager + async iterator over canned frames."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for frame in self.frames:
            yield frame


class _ConnectFactory:
    """Fake websockets.connect: fail the first N handshakes, then stream."""

    def __init__(self, frames=(), failures=0, error=None):
        self.frames = list(frames)
        self.failures = failures
        self.error = error or ConnectionError("handshake refused")
        self.calls = []
        self.connections = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url,
                           "headers": kwargs.get("additional_headers")})
        if self.failures > 0:
            self.failures -= 1
            raise self.error
        ws = _FakeWS(self.frames)
        self.connections.append(ws)
        return ws


_VALID_FRAME = ('{"type":"price","dataPackageId":"BTC","value":100.0,'
                '"timestamp":1700000000000}')


async def _no_sleep(_delay):
    """Awaitable no-op stand-in for asyncio.sleep in the backoff tests."""
    return None


def test_ws_rotates_to_fallback_after_three_handshake_failures():
    """3 consecutive handshake failures -> fallback; 2 -> still primary."""
    delays = []

    async def record_sleep(delay):
        delays.append(delay)

    # Two failures: no rotation, both attempts on the primary.
    factory = _ConnectFactory(failures=99, error=ConnectionError("tls killed"))
    two = _client(connect=factory, async_sleep=record_sleep)
    asyncio.run(two.run_ws(max_attempts=2))
    assert two.active_endpoint.label == "primary"
    assert [c["url"] for c in factory.calls] == ["wss://ws.example/primary"] * 2

    # Three failures in a row: rotation happens on the third, not before.
    factory = _ConnectFactory(failures=99, error=ConnectionError("tls killed"))
    three = _client(connect=factory, async_sleep=record_sleep)
    delays.clear()
    asyncio.run(three.run_ws(max_attempts=3))
    assert [c["url"] for c in factory.calls] == ["wss://ws.example/primary"] * 3
    assert three.active_endpoint.label == "fallback"

    # Exponential backoff with jitter: 100ms base (0.2 at the first failure),
    # doubling per consecutive failure, capped at 5s + jitter.
    assert delays[0] >= 0.2
    assert delays[1] >= 0.4 and delays[1] > delays[0]
    assert all(d <= 5.15 for d in delays)

    # The NEXT attempt uses the fallback endpoint.
    asyncio.run(three.run_ws(max_attempts=1))
    assert factory.calls[-1]["url"] == "wss://ws.example/fallback"
    # The x-api-key travels in the WS upgrade handshake headers.
    assert factory.calls[0]["headers"]["x-api-key"] == _TEST_KEY


def test_ws_does_not_rotate_without_a_fallback():
    """A rotation request with one endpoint logs and stays put."""
    endpoints = [EndPoint(label="primary",
                          gateway_url="https://gw.example/primary",
                          api_key=_TEST_KEY, ws_url="wss://ws.example/primary")]
    factory = _ConnectFactory(failures=99, error=ConnectionError("nope"))
    client = RedstoneFeedClient(symbols=["BTC"], endpoints=endpoints,
                                connect=factory, async_sleep=_no_sleep)
    asyncio.run(client.run_ws(max_attempts=4))
    assert client.active_endpoint.label == "primary"
    assert len(factory.calls) == 4


def test_ws_sends_one_batched_subscribe_and_parses_frames():
    """One outbound message carrying every symbol, then ticks are validated."""
    seen = []
    factory = _ConnectFactory(frames=[_VALID_FRAME])
    clock = _Clock()
    client = _client(connect=factory, on_price_update=lambda *a: seen.append(a),
                     clock=clock)
    asyncio.run(client.run_ws())

    assert len(factory.connections) == 1
    sent = factory.connections[0].sent
    assert len(sent) == 1
    payload = json.loads(sent[0])
    assert payload["op"] == "subscribe"
    assert [i["feedId"] for i in payload["items"]] == ["BTC", "ETH", "SOL"]
    assert client.get_fresh_price("BTC") == 100.0
    assert seen[0][0] == "BTC"


def test_ws_ignores_malformed_frames_without_dying():
    """A bad frame is dropped; the loop keeps reading the next one."""
    frames = [
        "{ not json",
        "[]",
        '{"data": "not-a-map"}',
        '{"data": {"BTC": "not-an-object"}}',
        '{"data": {"BTC": {"value": "not-a-number"}}}',
        _VALID_FRAME,
        '{"type":"other","dataPackageId":"BTC","value":999.0}',
    ]
    factory = _ConnectFactory(frames=frames)
    clock = _Clock()
    client = _client(connect=factory, clock=clock)
    asyncio.run(client.run_ws())

    assert client.get_fresh_price("BTC") == 100.0
    assert client.stats()["tracked_symbols"] == 1


def test_ws_requires_a_url_for_the_active_endpoint():
    """Missing REDSTONE_WS_URL names the variable instead of a bare traceback."""
    endpoints = [EndPoint(label="primary",
                          gateway_url="https://gw.example/primary",
                          api_key=_TEST_KEY)]
    client = RedstoneFeedClient(symbols=["BTC"], endpoints=endpoints)
    with pytest.raises(RedstoneConfigError) as exc:
        asyncio.run(client.run_ws())
    assert redstone_feed.ENV_WS_URL in str(exc.value)
    assert _TEST_KEY not in str(exc.value)


# -- Directive section 2: startup validation gate ------------------------------

def test_startup_gate_authenticated_when_both_vars_are_set(monkeypatch):
    monkeypatch.setenv(redstone_feed.ENV_PRIMARY_GATEWAY_URL,
                       "https://gw.example/primary")
    monkeypatch.setenv(redstone_feed.ENV_PRIMARY_API_KEY, _TEST_KEY)
    monkeypatch.setenv(redstone_feed.ENV_FALLBACK_GATEWAY_URL,
                       "https://gw.example/fallback")
    monkeypatch.setenv(redstone_feed.ENV_FALLBACK_API_KEY, _FALLBACK_KEY)
    monkeypatch.setenv(redstone_feed.ENV_WS_URL, "wss://ws.example/primary")
    monkeypatch.setenv(redstone_feed.ENV_FALLBACK_WS_URL, "wss://ws.example/fb")

    plan = startup_gate()
    assert plan.mode == "authenticated"
    assert plan.authenticated and not plan.degraded
    assert [ep.label for ep in plan.endpoints] == ["primary", "fallback"]
    assert plan.endpoints[1].ws_url == "wss://ws.example/fb"
    assert len(load_endpoints()) == 2


def test_startup_gate_fails_fast_and_names_the_missing_variable(monkeypatch):
    """Fail-fast is the default: the error names every missing variable."""
    with pytest.raises(RedstoneConfigError) as exc:
        startup_gate()
    message = str(exc.value)
    assert redstone_feed.ENV_PRIMARY_API_KEY in message
    assert redstone_feed.ENV_PRIMARY_GATEWAY_URL in message
    assert _TEST_KEY not in message


def test_startup_gate_degrades_explicitly_and_names_the_missing_variable(
        monkeypatch, caplog):
    """The degrade path is a recorded WARNING, never a silent fallback."""
    caplog.set_level(logging.WARNING, logger="redstone_feed")
    plan = startup_gate(fail_fast=False)

    assert plan.mode == "degraded"
    assert plan.degraded and not plan.authenticated
    assert set(plan.missing) == {redstone_feed.ENV_PRIMARY_API_KEY,
                                 redstone_feed.ENV_PRIMARY_GATEWAY_URL}
    for name in plan.missing:
        assert name in plan.degrade_reason
        assert name in caplog.text
    assert plan.endpoints == ()


def test_startup_gate_disabled_when_auth_is_not_required(monkeypatch):
    assert startup_gate(require_auth=False).mode == "disabled"
    # A fallback pair alone is not a feed: no primary, no endpoints.
    monkeypatch.setenv(redstone_feed.ENV_FALLBACK_GATEWAY_URL,
                       "https://gw.example/fallback")
    monkeypatch.setenv(redstone_feed.ENV_FALLBACK_API_KEY, _FALLBACK_KEY)
    assert load_endpoints() == []


def test_redact_masks_every_known_key_in_a_string():
    text = ("GET https://gw.example/prices failed after sending x-api-key: "
            + _TEST_KEY + " and " + _FALLBACK_KEY)
    scrubbed = redact(text, (_TEST_KEY, _FALLBACK_KEY))
    assert _TEST_KEY not in scrubbed
    assert _FALLBACK_KEY not in scrubbed
    assert scrubbed.count(redstone_feed._MASK) == 2


# -- Directive section 6: secret hygiene --------------------------------------

def test_no_log_line_can_contain_the_api_key(monkeypatch, caplog):
    """Every failure path, with the key planted in the errors themselves."""
    caplog.set_level(logging.DEBUG, logger="redstone_feed")
    monkeypatch.setenv(redstone_feed.ENV_PRIMARY_API_KEY, _TEST_KEY)
    monkeypatch.setenv(redstone_feed.ENV_PRIMARY_GATEWAY_URL,
                       "https://gw.example/primary")

    # 1. HTTP transport failure whose message echoes the key.
    class _BoomSession:
        def get(self, url, params=None, headers=None, timeout=None):
            raise requests.ConnectionError(
                "handshake died with x-api-key: " + _TEST_KEY)

    client = _client(session=_BoomSession(),
                     throttle=HttpThrottle(clock=lambda: 1000.0,
                                           sleep=lambda d: None))
    with pytest.raises(RedstoneUnreachable):
        client.pull_once()

    # 2. HTTP non-200 on both endpoints.
    class _StatusSession:
        def get(self, url, params=None, headers=None, timeout=None):
            return _FakeResponse({"error": "nope"}, status_code=503)

    failing = _client(session=_StatusSession(),
                      throttle=HttpThrottle(clock=lambda: 1000.0,
                                            sleep=lambda d: None))
    with pytest.raises(RedstoneUnreachable):
        failing.pull_once()

    # 3. WS handshake failure whose message echoes the key.
    factory = _ConnectFactory(failures=99,
                             error=OSError("tls killed for key " + _TEST_KEY))
    ws_client = _client(connect=factory, async_sleep=_no_sleep)
    asyncio.run(ws_client.run_ws(max_attempts=2))

    # 4. Malformed frames and the WS config error path.
    ws_client.handle_ws_message("{ not json")
    bad = RedstoneFeedClient(
        symbols=["BTC"],
        endpoints=[EndPoint("primary", "https://gw.example/primary", _TEST_KEY)])
    with pytest.raises(RedstoneConfigError):
        asyncio.run(bad.run_ws())

    assert _TEST_KEY not in caplog.text
    assert _FALLBACK_KEY not in caplog.text
    assert redstone_feed._MASK in caplog.text


def test_pull_fails_over_to_the_fallback_endpoint_on_http_5xx(caplog):
    """HTTP 5xx on the primary -> the same request is retried on the fallback."""
    caplog.set_level(logging.WARNING, logger="redstone_feed")
    calls = []

    class _StatusSession:
        def get(self, url, params=None, headers=None, timeout=None):
            calls.append(url)
            return _FakeResponse({"error": "busy"}, status_code=503)

    client = _client(session=_StatusSession(),
                     throttle=HttpThrottle(clock=lambda: 1000.0,
                                           sleep=lambda d: None))
    with pytest.raises(RedstoneUnreachable):
        client.pull_once()
    assert calls == ["https://gw.example/primary/prices",
                     "https://gw.example/fallback/prices"]
    assert "primary endpoint" in caplog.text
    assert "fallback endpoint" in caplog.text


def test_repeated_unreachable_reason_logs_once_and_counts(caplog):
    """ONE clear warning per distinct reason; repeats are counted, not re-logged."""
    caplog.set_level(logging.WARNING, logger="redstone_feed")

    class _DeadSession:
        def get(self, url, params=None, headers=None, timeout=None):
            raise requests.ConnectionError("dns failure")

    client = _client(session=_DeadSession(),
                     throttle=HttpThrottle(clock=lambda: 1000.0,
                                           sleep=lambda d: None))
    for _ in range(3):
        with pytest.raises(RedstoneUnreachable):
            client.pull_once()

    assert client.stats()["unreachable_events"] == 6  # 2 endpoints x 3 pulls
    reasons = client.unreachable_reasons
    assert len(reasons) == 2  # one per endpoint label
    assert all(count == 3 for count in reasons.values())
    assert caplog.text.count("gateway unreachable") == 2  # one per reason