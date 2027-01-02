#!/usr/bin/env python3
"""Gap100-16 audit: redstone_feed.py seams not yet referenced by tests.

Named focus (per task): mask_secret, resolve_key, EndPoint,
RedstoneConfigError, RedstoneUnreachable. Adjacent uncovered seams:
load_endpoints edge mapping, startup_gate single-missing boundaries,
HttpThrottle clamp/return contracts, RedstoneFeedClient construction and
_backoff_seconds, _note_unreachable redaction, _rotate_endpoint wrap,
stats/stop, start_pull_loop/start_ws_loop return contracts, pull_loop
bounds, _send_batched_subscribe cap, composite_fallback import failure.

Pure fixtures: monkeypatched env, tmp_path, fake session/clock/connect.
No network, no real Bitwarden mirrors (module BW paths are redirected to
tmp), no production edits. Existing tests (test_redstone_feed.py and
test_gap47_10_gap47_redstone_feed_parse.py) already cover the tick layers,
_ingest_http_payload, handle_ws_message, pull_once happy/failover and the
load_endpoints/startup_gate happy paths; this file pins the edges they miss.
"""
from __future__ import annotations

import asyncio
import builtins
import json
import logging
import os
import sys
import types
from dataclasses import FrozenInstanceError

import pytest

import redstone_feed as rf

_REDSTONE_ENV = (
    rf.ENV_PRIMARY_GATEWAY_URL,
    rf.ENV_PRIMARY_API_KEY,
    rf.ENV_FALLBACK_GATEWAY_URL,
    rf.ENV_FALLBACK_API_KEY,
    rf.ENV_WS_URL,
    rf.ENV_FALLBACK_WS_URL,
)


@pytest.fixture(autouse=True)
def _clean_redstone_env(monkeypatch, tmp_path):
    """Isolate env and never read the host's real Bitwarden mirrors."""
    for name in _REDSTONE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rf, "BW_PRIMARY_KEY_FILE", tmp_path / "no-primary.json")
    monkeypatch.setattr(rf, "BW_FALLBACK_KEY_FILE", tmp_path / "no-fallback.json")


def _endpoint(label="primary", url="https://gw.example", key="k-1234567890",
              ws=""):
    return rf.EndPoint(label=label, gateway_url=url, api_key=key, ws_url=ws)


def _client(endpoints=None, **kw):
    kw.setdefault("clock", lambda: 1_700_000_000_000)
    return rf.RedstoneFeedClient(endpoints=endpoints if endpoints is not None
                                else [_endpoint()], **kw)


# ---------------------------------------------------------------------------
# mask_secret / redact
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("sk-live-abcdef123456", "***REDACTED***"),
    ("x", "***REDACTED***"),
    ("   ", "[unset]"),
    ("", "[unset]"),
])
def test_mask_secret_full_redaction_or_unset(value, expected):
    assert rf.mask_secret(value) == expected


def test_mask_secret_never_reveals_any_part():
    secret = "sk-live-abcdef123456"
    masked = rf.mask_secret(secret)
    assert secret not in masked
    assert masked == rf._MASK
    assert len(masked) == len(rf._MASK)


def test_redact_skips_short_secrets_and_empty_text():
    # secrets shorter than 4 chars are not replaced (their accidental
    # substitution would be noisier than useful); "" is a no-op
    assert rf.redact("token=abc", ("abc",)) == "token=abc"
    assert rf.redact("nothing here", ()) == "nothing here"
    assert rf.redact("has k-1234567890 inside",
                    ("k-1234567890",)) == "has " + rf._MASK + " inside"


# ---------------------------------------------------------------------------
# resolve_key: config -> env -> BW mirror -> ""
# ---------------------------------------------------------------------------

def test_resolve_key_precedence_and_stripping(tmp_path, monkeypatch):
    bw = tmp_path / "mirror.json"
    bw.write_text(json.dumps({"value": "from-mirror"}))
    bw.chmod(0o600)
    # config knob wins, stripped
    assert rf.resolve_key("  from-config  ", rf.ENV_PRIMARY_API_KEY, bw) == "from-config"
    # empty config falls through to env
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "from-env")
    assert rf.resolve_key("", rf.ENV_PRIMARY_API_KEY, bw) == "from-env"
    # both empty fall through to the BW mirror
    monkeypatch.delenv(rf.ENV_PRIMARY_API_KEY, raising=False)
    assert rf.resolve_key("", rf.ENV_PRIMARY_API_KEY, bw) == "from-mirror"
    # nothing anywhere
    assert rf.resolve_key("", rf.ENV_PRIMARY_API_KEY,
                         tmp_path / "absent.json") == ""


def test_resolve_key_whitespace_only_config_returns_empty(tmp_path, monkeypatch):
    """Quirk pinned: a whitespace-only config value is truthy, so resolve_key
    returns "" immediately and never falls through to env or the mirror."""
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "from-env")
    assert rf.resolve_key("   ", rf.ENV_PRIMARY_API_KEY,
                         tmp_path / "absent.json") == ""


def test_resolve_key_mirror_invalid_or_insecure_is_empty(tmp_path, caplog):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert rf.resolve_key("", rf.ENV_PRIMARY_API_KEY, bad) == ""

    insecure = tmp_path / "insecure.json"
    insecure.write_text(json.dumps({"value": "leaked-value"}))
    insecure.chmod(0o644)
    assert rf.resolve_key("", rf.ENV_PRIMARY_API_KEY, insecure) == ""
    assert any("insecure" in rec.message.lower() for rec in caplog.records)


# ---------------------------------------------------------------------------
# EndPoint dataclass semantics
# ---------------------------------------------------------------------------

def test_endpoint_is_frozen_hashable_default_ws_and_equality():
    ep = rf.EndPoint("primary", "https://gw.example", "k-1234567890")
    assert ep.ws_url == ""
    with pytest.raises(FrozenInstanceError):
        ep.api_key = "other"
    dup = rf.EndPoint("primary", "https://gw.example", "k-1234567890")
    assert ep == dup
    assert hash(ep) == hash(dup)
    assert {ep: "value"}[ep] == "value"


def test_redstone_error_types_are_distinct_runtime_errors():
    assert issubclass(rf.RedstoneConfigError, RuntimeError)
    assert issubclass(rf.RedstoneUnreachable, RuntimeError)
    assert not issubclass(rf.RedstoneConfigError, rf.RedstoneUnreachable)
    assert str(rf.RedstoneConfigError("missing X")) == "missing X"
    assert str(rf.RedstoneUnreachable("all failed")) == "all failed"


# ---------------------------------------------------------------------------
# load_endpoints edges: both values required, fallback never standalone,
# url slash stripping, ws precedence, BW key source
# ---------------------------------------------------------------------------

def test_load_endpoints_requires_both_primary_values(monkeypatch):
    monkeypatch.setenv(rf.ENV_PRIMARY_GATEWAY_URL, "https://gw.example")
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "key-1234567890")
    monkeypatch.setenv(rf.ENV_FALLBACK_GATEWAY_URL, "https://fb.example")
    monkeypatch.setenv(rf.ENV_FALLBACK_API_KEY, "fbkey-1234567890")

    # url only: no primary pair -> []
    monkeypatch.delenv(rf.ENV_PRIMARY_API_KEY, raising=False)
    assert rf.load_endpoints() == []

    # key only: still []
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "key-1234567890")
    monkeypatch.delenv(rf.ENV_PRIMARY_GATEWAY_URL)
    assert rf.load_endpoints() == []

    # fallback without a primary is never a standalone feed
    monkeypatch.setenv(rf.ENV_PRIMARY_GATEWAY_URL, "https://gw.example")
    monkeypatch.delenv(rf.ENV_FALLBACK_API_KEY)
    assert [e.label for e in rf.load_endpoints()] == ["primary"]


def test_load_endpoints_strips_trailing_slash_and_falls_back_ws(monkeypatch):
    monkeypatch.setenv(rf.ENV_PRIMARY_GATEWAY_URL, "https://gw.example/")
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "key-1234567890")
    monkeypatch.setenv(rf.ENV_WS_URL, "wss://gw.example/ws")
    monkeypatch.setenv(rf.ENV_FALLBACK_GATEWAY_URL, "https://fb.example///")
    monkeypatch.setenv(rf.ENV_FALLBACK_API_KEY, "fbkey-1234567890")
    monkeypatch.delenv(rf.ENV_FALLBACK_WS_URL, raising=False)

    eps = rf.load_endpoints()
    assert [e.label for e in eps] == ["primary", "fallback"]
    assert eps[0].gateway_url == "https://gw.example"
    assert eps[1].gateway_url == "https://fb.example"
    # fallback ws inherits the primary ws when REDSTONE_FALLBACK_WS_URL is unset
    assert eps[1].ws_url == "wss://gw.example/ws"

    monkeypatch.setenv(rf.ENV_FALLBACK_WS_URL, "wss://fb.example/ws")
    assert rf.load_endpoints()[1].ws_url == "wss://fb.example/ws"


def test_load_endpoints_reads_key_from_bitwarden_mirror(tmp_path, monkeypatch):
    primary_bw = tmp_path / "primary.json"
    primary_bw.write_text(json.dumps({"value": "mirror-key-1234567890"}))
    primary_bw.chmod(0o600)
    monkeypatch.setattr(rf, "BW_PRIMARY_KEY_FILE", primary_bw)
    monkeypatch.setenv(rf.ENV_PRIMARY_GATEWAY_URL, "https://gw.example")
    monkeypatch.delenv(rf.ENV_PRIMARY_API_KEY, raising=False)

    eps = rf.load_endpoints()
    assert len(eps) == 1
    assert eps[0].api_key == "mirror-key-1234567890"


# ---------------------------------------------------------------------------
# startup_gate: each missing variable named separately
# ---------------------------------------------------------------------------

def test_startup_gate_degraded_names_only_the_missing_variable(monkeypatch, caplog):
    monkeypatch.setenv(rf.ENV_PRIMARY_GATEWAY_URL, "https://gw.example")
    with caplog.at_level(logging.WARNING):
        plan = rf.startup_gate(require_auth=True, fail_fast=False,
                              env=dict(os.environ))
    assert plan.mode == "degraded"
    assert plan.missing == (rf.ENV_PRIMARY_API_KEY,)
    assert plan.fallback_anchor == "coinbase"
    assert "COINBASE" in plan.degrade_reason
    assert any("RedStone feed DEGRADED" in r.getMessage() for r in caplog.records)

    # now only the key is set: the URL is the missing name
    monkeypatch.delenv(rf.ENV_PRIMARY_GATEWAY_URL)
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "key-1234567890")
    plan2 = rf.startup_gate(require_auth=True, fail_fast=False,
                           env=dict(os.environ))
    assert plan2.missing == (rf.ENV_PRIMARY_GATEWAY_URL,)


def test_startup_gate_fail_fast_names_only_the_missing_variable(monkeypatch):
    monkeypatch.setenv(rf.ENV_PRIMARY_API_KEY, "key-1234567890")
    with pytest.raises(rf.RedstoneConfigError) as exc:
        rf.startup_gate(require_auth=True, fail_fast=True,
                        env=dict(os.environ))
    msg = str(exc.value)
    # only the missing variable (URL) is named, not the present key
    assert rf.ENV_PRIMARY_GATEWAY_URL in msg
    assert rf.ENV_PRIMARY_API_KEY not in msg


def test_feed_plan_defaults_and_flags():
    plan = rf.FeedPlan(mode="authenticated")
    assert plan.missing == ()
    assert plan.endpoints == ()
    assert plan.degrade_reason == ""
    assert plan.fallback_anchor == ""
    assert plan.authenticated and not plan.degraded

    degraded = rf.FeedPlan(mode="degraded")
    assert degraded.degraded and not degraded.authenticated

    disabled = rf.FeedPlan(mode="disabled")
    assert not disabled.authenticated and not disabled.degraded


# ---------------------------------------------------------------------------
# HttpThrottle: clamp and delay contract
# ---------------------------------------------------------------------------

def test_http_throttle_clamps_min_interval_and_reports_delays():
    now = [0.0]
    sleeps = []
    t = rf.HttpThrottle(min_interval_sec=0.01, clock=lambda: now[0],
                        sleep=sleeps.append)
    assert t.min_interval_sec == rf.HTTP_MIN_INTERVAL_SEC
    assert t.wait_time() == 0.0                 # first request is free
    assert t.wait_time() == rf.HTTP_MIN_INTERVAL_SEC  # reserves the next slot
    assert sleeps == []                         # wait_time never sleeps
    now[0] = 100.0
    assert t.wait_time() == 0.0


def test_http_throttle_acquire_sleeps_the_delay_and_returns_it():
    now = [0.0]
    sleeps = []
    t = rf.HttpThrottle(clock=lambda: now[0], sleep=sleeps.append)
    assert t.acquire() == 0.0
    assert sleeps == []
    assert t.acquire() == rf.HTTP_MIN_INTERVAL_SEC
    assert sleeps == [rf.HTTP_MIN_INTERVAL_SEC]
    now[0] = 1000.0
    assert t.acquire() == 0.0
    assert sleeps == [rf.HTTP_MIN_INTERVAL_SEC]


# ---------------------------------------------------------------------------
# RedstoneFeedClient construction / backoff / rotation / stats / stop
# ---------------------------------------------------------------------------

def test_client_construction_defaults_symbol_uppercasing_and_empty_endpoints():
    c = rf.RedstoneFeedClient(symbols=["btc", " eth "], clock=lambda: 0)
    # upper() only: surrounding spaces are not stripped (quirk pinned)
    assert c.symbols == ["BTC", " ETH "]
    assert c.max_staleness_ms == rf.DEFAULT_MAX_STALENESS_MS
    assert c.max_future_skew_ms == rf.DEFAULT_MAX_FUTURE_SKEW_MS
    assert c._connect is None
    assert c._backoff_base_sec == rf.BACKOFF_BASE_SEC
    assert c._backoff_cap_sec == rf.BACKOFF_CAP_SEC
    assert c.latest_ticks == {}
    assert c.unreachable_reasons == {}
    # an empty symbol list is falsy and falls back to the default universe
    assert rf.RedstoneFeedClient(symbols=[], clock=lambda: 0).symbols == \
        list(rf.DEFAULT_SYMBOLS)

    empty = rf.RedstoneFeedClient(endpoints=[], clock=lambda: 0)
    with pytest.raises(rf.RedstoneConfigError) as exc:
        _ = empty.active_endpoint
    assert rf.ENV_PRIMARY_GATEWAY_URL in str(exc.value)
    assert rf.ENV_PRIMARY_API_KEY in str(exc.value)


def test_backoff_seconds_formula_cap_and_jitter_window(monkeypatch):
    monkeypatch.setattr(rf.random, "uniform", lambda a, b: 0.0)
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0,
                              backoff_base_sec=0.1, backoff_cap_sec=5.0)
    assert c._backoff_seconds(0) == pytest.approx(0.1)
    assert c._backoff_seconds(1) == pytest.approx(0.2)
    assert c._backoff_seconds(5) == pytest.approx(3.2)     # 0.1 * 2**5
    assert c._backoff_seconds(6) == pytest.approx(5.0)     # capped
    assert c._backoff_seconds(100) == pytest.approx(5.0)   # min(failures, 6)

    monkeypatch.setattr(rf.random, "uniform", lambda a, b: b)
    assert c._backoff_seconds(1) == pytest.approx(0.2 + rf.BACKOFF_JITTER_SEC)

    small = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0,
                                 backoff_base_sec=0.1, backoff_cap_sec=0.05)
    assert small._backoff_seconds(6) == pytest.approx(0.05 + rf.BACKOFF_JITTER_SEC)


def test_rotate_endpoint_wraps_and_warns_without_fallback(caplog):
    eps = [_endpoint("primary", "https://a"), _endpoint("fallback", "https://b"),
           _endpoint("third", "https://c")]
    c = rf.RedstoneFeedClient(endpoints=eps, clock=lambda: 0)
    assert c.active_endpoint.label == "primary"
    c._rotate_endpoint()
    assert c.active_endpoint.label == "fallback"
    c._rotate_endpoint()
    assert c.active_endpoint.label == "third"
    c._rotate_endpoint()
    assert c.active_endpoint.label == "primary"

    single = rf.RedstoneFeedClient(endpoints=[eps[0]], clock=lambda: 0)
    with caplog.at_level(logging.WARNING):
        single._rotate_endpoint()
    assert single.active_endpoint.label == "primary"
    assert any("no fallback" in r.getMessage() for r in caplog.records)


def test_note_unreachable_counts_per_reason_and_redacts(caplog):
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(key="primary-secret-1234")],
                             clock=lambda: 0)
    with caplog.at_level(logging.WARNING):
        c._note_unreachable("failed with primary-secret-1234")
        c._note_unreachable("failed with primary-secret-1234")
        c._note_unreachable("gateway down")
    assert c.unreachable_reasons["failed with " + rf._MASK] == 2
    assert c.unreachable_reasons["gateway down"] == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2        # one log per distinct reason
    assert all("primary-secret-1234" not in r.getMessage() for r in warnings)


def test_stats_aggregates_counters_and_stop_halts_the_loop():
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0)
    c.stale_drop_counts["BTC"] = 2
    c.future_skew_drop_counts["ETH"] = 1
    c.out_of_order_drop_counts["SOL"] = 3
    c.unreachable_reasons["x"] = 4
    c.latest_ticks["BTC"] = rf.TickState(1.0, 0, 0)
    assert c.stats() == {
        "stale_drops": 2,
        "future_skew_drops": 1,
        "out_of_order_drops": 3,
        "unreachable_events": 4,
        "tracked_symbols": 1,
    }
    c._running = True
    c.stop()
    assert c._running is False


def test_active_endpoint_ws_configured_true_and_false():
    on = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="wss://gw/ws")],
                              clock=lambda: 0)
    off = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="")], clock=lambda: 0)
    none = rf.RedstoneFeedClient(endpoints=[], clock=lambda: 0)
    assert on.active_endpoint_ws_configured() is True
    assert off.active_endpoint_ws_configured() is False
    assert none.active_endpoint_ws_configured() is False


# ---------------------------------------------------------------------------
# start_pull_loop / pull_loop bounds
# ---------------------------------------------------------------------------

def test_start_pull_loop_returns_none_without_endpoints(caplog):
    c = rf.RedstoneFeedClient(endpoints=[], clock=lambda: 0)
    with caplog.at_level(logging.WARNING):
        assert c.start_pull_loop() is None
    assert c.unreachable_reasons   # recorded, not silent


def test_start_pull_loop_spawns_daemon_thread_that_stops_after_one_iteration():
    calls = {"n": 0}
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0)

    def fake_pull():
        calls["n"] += 1
        c.stop()          # stop after the first iteration
        return {}

    c.pull_once = fake_pull
    t = c.start_pull_loop()
    assert t is not None
    assert t.daemon is True
    assert t.name == "redstone-pull"
    t.join(timeout=5)
    assert not t.is_alive()
    assert calls["n"] == 1


def test_pull_loop_honours_max_iterations_and_propagates_config_error():
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0)
    seen = []

    def pull_ok():
        seen.append(1)
        return {}

    c.pull_once = pull_ok
    c.pull_loop(max_iterations=3)
    assert len(seen) == 3

    def pull_config_error():
        raise rf.RedstoneConfigError("no endpoint configured")

    c.pull_once = pull_config_error
    with pytest.raises(rf.RedstoneConfigError):
        c.pull_loop(max_iterations=1)


# ---------------------------------------------------------------------------
# start_ws_loop return contract and run_ws contracts (async)
# ---------------------------------------------------------------------------

class _FakeWS:
    def __init__(self, frames=()):
        self.frames = list(frames)
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for frame in self.frames:
            yield frame


def _connect_factory(ws, log=None):
    def connect(url, **kwargs):
        if log is not None:
            log.append((url, kwargs))
        return ws

    return connect


class _FailingCM:
    def __init__(self, exc):
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *exc_info):
        return False


def _failing_connect(calls, exc):
    def connect(url, **kwargs):
        calls.append(url)
        return _FailingCM(exc)

    return connect


def test_start_ws_loop_returns_none_without_ws_url(caplog):
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="")], clock=lambda: 0)
    with caplog.at_level(logging.WARNING):
        assert c.start_ws_loop() is None
    assert c.unreachable_reasons


def test_start_ws_loop_spawns_daemon_thread_that_connects_and_finishes():
    frames = ['{"type":"price","dataPackageId":"BTC","value":42.0,'
             '"timestamp":1700000000000}']
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="wss://gw.example/ws")],
                             clock=lambda: 1_700_000_000_000)
    c._connect = _connect_factory(_FakeWS(frames))
    t = c.start_ws_loop()
    assert t is not None
    assert t.daemon is True
    assert t.name == "redstone-ws"
    t.join(timeout=5)
    assert not t.is_alive()
    assert c.get_fresh_price("BTC") == 42.0


def test_run_ws_sends_one_batched_subscribe_and_returns_when_stream_ends():
    ws = _FakeWS(['{"type":"price","dataPackageId":"BTC","value":1.0,'
                 '"timestamp":1700000000000}'])
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="wss://gw/ws")],
                             clock=lambda: 1_700_000_000_000)
    c._connect = _connect_factory(ws)
    asyncio.run(c.run_ws())
    assert len(ws.sent) == 1
    payload = json.loads(ws.sent[0])
    assert payload["op"] == "subscribe"
    assert [i["feedId"] for i in payload["items"]] == c.symbols
    assert all(i["dataServiceId"] == "redstone-primary-prod"
               for i in payload["items"])


def test_subscribe_is_capped_at_ws_max_items_per_subscribe():
    many = [f"SYM{i}" for i in range(rf.WS_MAX_ITEMS_PER_SUBSCRIBE + 10)]
    ws = _FakeWS()
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="wss://gw/ws")],
                             symbols=many, clock=lambda: 0)
    c._connect = _connect_factory(ws)
    asyncio.run(c.run_ws())
    items = json.loads(ws.sent[0])["items"]
    assert len(items) == rf.WS_MAX_ITEMS_PER_SUBSCRIBE
    assert items[0]["feedId"] == "SYM0"
    assert items[-1]["feedId"] == f"SYM{rf.WS_MAX_ITEMS_PER_SUBSCRIBE - 1}"


def test_run_ws_requires_ws_url_on_the_active_endpoint():
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="")], clock=lambda: 0)
    with pytest.raises(rf.RedstoneConfigError) as exc:
        asyncio.run(c.run_ws())
    assert rf.ENV_WS_URL in str(exc.value)


def test_run_ws_gives_up_after_max_attempts_with_backoff():
    calls = []
    sleeps = []
    c = rf.RedstoneFeedClient(endpoints=[_endpoint(ws="wss://gw/ws")],
                             clock=lambda: 0)
    c._connect = _failing_connect(calls, RuntimeError("handshake refused"))
    async def _sleep(delay):
        sleeps.append(delay)
    c._async_sleep = _sleep
    asyncio.run(c.run_ws(max_attempts=2))
    assert calls == ["wss://gw/ws", "wss://gw/ws"]
    # no sleep after the final attempt: the loop returns before backing off
    assert len(sleeps) == 1
    assert sleeps[0] > 0


def test_run_ws_rotates_to_fallback_after_three_failures():
    calls = []
    c = rf.RedstoneFeedClient(
        endpoints=[_endpoint(ws="wss://primary/ws"),
                   _endpoint(label="fallback", ws="wss://fallback/ws")],
        clock=lambda: 0)
    c._connect = _failing_connect(calls, RuntimeError("handshake refused"))
    async def _sleep(delay):
        return None
    c._async_sleep = _sleep
    asyncio.run(c.run_ws(max_attempts=4))
    # rotation happens on the 3rd consecutive failure, before attempt 4
    assert calls == ["wss://primary/ws"] * 3 + ["wss://fallback/ws"]


# ---------------------------------------------------------------------------
# composite_fallback import failure and pull_once empty-accepted edge
# ---------------------------------------------------------------------------

def test_composite_fallback_uses_binance_feed_when_importable(monkeypatch):
    fake = types.SimpleNamespace(
        composite_price=lambda symbol: 123.5 if symbol == "BTC" else None)
    monkeypatch.setitem(sys.modules, "binance_feed", fake)
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0)
    assert c.composite_fallback("BTC") == 123.5
    assert c.composite_fallback("ETH") is None


def test_composite_fallback_returns_none_when_import_fails(monkeypatch, caplog):
    monkeypatch.delitem(sys.modules, "binance_feed", raising=False)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "binance_feed":
            raise ImportError("no binance_feed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    c = rf.RedstoneFeedClient(endpoints=[_endpoint()], clock=lambda: 0)
    with caplog.at_level(logging.ERROR):
        assert c.composite_fallback() is None
    assert any("composite fallback import failed" in r.getMessage()
               for r in caplog.records)


def test_pull_once_returns_empty_dict_when_no_price_is_valid():
    class Resp:
        status_code = 200

        def json(self):
            return {"BTC": {"value": "not-a-number", "timestamp": 0}}

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Resp()

    session = Session()
    c = rf.RedstoneFeedClient(
        endpoints=[_endpoint()], clock=lambda: 1_700_000_000_000,
        session=session,
        throttle=rf.HttpThrottle(clock=lambda: 0.0, sleep=lambda d: None))
    assert c.pull_once() == {}
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://gw.example/prices"
    # the default request sends every DEFAULT_SYMBOLS entry, BTC included
    assert kwargs["params"]["symbols"] == ",".join(rf.DEFAULT_SYMBOLS)
    assert kwargs["headers"]["x-api-key"] == "k-1234567890"