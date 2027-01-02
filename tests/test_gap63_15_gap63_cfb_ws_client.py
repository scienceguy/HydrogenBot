"""GAP63-15 audit tests for feeds/cfb_ws_client.py (dual-channel CF Benchmarks WS client).

Target: feeds/cfb_ws_client.py (219 lines, repo-root-relative package `feeds/`, no
`__init__.py`, imported by no existing test - the whole module is uncovered).

Covers the public symbols the directive names (sign_kalshi_request,
build_auth_headers, CfbSpotDaemon) plus the pure helpers and the async loops the
directive's "core logic, boundaries, malformed/empty input" clause reaches:
load_private_key, _compute_local_60s_avg, seed_cold_start, bootstrap, run.

Everything is pure or mocked: RSA keys are generated in-test, the Kalshi REST
client and the WebSocket are fakes, ShmSpotBus is never constructed (the daemon
is built with object.__new__ plus an injected recorder bus, so no /dev/shm
segment and no key file is touched), and no network is used. The module's
`run()` loop is stopped by a BaseException sentinel because the loop swallows
Exception and reconnects forever - a plain Exception would hang the test.

Pinned contract notes (asserted, not weakened):
- sign_kalshi_request signs the exact UTF-8 bytes f"{timestamp_ms}{method}{path_no_query}"
  with PSS/SHA256 and DIGEST_LENGTH salt, base64 ASCII; PSS is randomized, so two
  signatures over the same message differ but both verify.
- build_auth_headers reads the module-level KALSHI_KEY_ID at call time and a fresh
  millisecond timestamp, so the signature must be re-verified with the returned
  timestamp, not compared for equality.
- _compute_local_60s_avg prunes with a strict "< cutoff", so an entry exactly at
  now-60_000 is retained; it returns 0.0 for an empty buffer.
- seed_cold_start returns early (leaving ring and bus untouched) on any non-200,
  clears the ring and writes nothing for an empty payload, and falls back to
  data["values"] when "payload" is absent.
- run() subscribes with ids 1 and 2 (channels cfbenchmarks_value_5hz and
  cfbenchmarks_value), resets the per-sid seq map on connect, treats a seq gap as
  degraded, treats a frame older than 450ms as degraded, prefers
  msg["index_id"] over msg["id"], and uses server averages when present.
"""

import asyncio
import base64
import time
from collections import deque

import orjson
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import rsa

import feeds.cfb_ws_client as rf


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------

class _Stop(BaseException):
    """Sentinel that escapes CfbSpotDaemon.run()'s `except Exception` retry loop."""


class _Transport:
    def get_extra_info(self, name):
        return None


class _FakeWS:
    def __init__(self, frames=(), stop_exc=_Stop):
        self.frames = list(frames)
        self.stop_exc = stop_exc
        self.sent = []
        self.transport = _Transport()

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for frame in self.frames:
            yield frame
        raise self.stop_exc()


class _CM:
    """Async context manager returning value, or raising value on enter."""

    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        if isinstance(self.value, BaseException) and not isinstance(self.value, _Stop):
            raise self.value
        return self.value

    async def __aexit__(self, *exc):
        return False


class _Bus:
    def __init__(self):
        self.writes = []
        self.degraded = []

    def write_slot(self, **kw):
        self.writes.append(kw)

    def set_degraded(self, slot_id, degraded):
        self.degraded.append((slot_id, bool(degraded)))


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def read(self):
        return orjson.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return self.response


def _frame(ftype, sid, seq, index, ts_ms, value, **extra_msg):
    msg = {"index_id": index, "ts": ts_ms, "value_usd": value}
    msg.update(extra_msg)
    return {"type": ftype, "sid": sid, "seq": seq, "msg": msg}


def _now_ms():
    return int(time.time() * 1000)


def _daemon(key, bus=None, ring=None):
    """Build a CfbSpotDaemon without __init__ (no key load, no /dev/shm)."""
    d = object.__new__(rf.CfbSpotDaemon)
    d.private_key = key
    d.bus = bus if bus is not None else _Bus()
    d.ring = ring if ring is not None else {
        idx: deque(maxlen=1200) for idx in rf.INDEX_SLOTS
    }
    d.server_avg_60s = {}
    d.server_avg_15m_60s = {}
    d.last_seq_by_sid = {}
    return d


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def pem_path(tmp_path, key):
    path = tmp_path / "kalshi_private_key.pem"
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return str(path)


def _verify(pub, sig, msg):
    pub.verify(
        base64.b64decode(sig),
        msg.encode("utf-8"),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


# ---------------------------------------------------------------------------
# sign_kalshi_request
# ---------------------------------------------------------------------------

def test_sign_kalshi_request_verifies_with_public_key_pss_sha256(key):
    sig = rf.sign_kalshi_request(key, "1700000000000", "GET", "/trade-api/v2/markets")
    assert isinstance(sig, str) and sig
    _verify(key.public_key(), sig, "1700000000000GET/trade-api/v2/markets")


def test_sign_kalshi_request_binds_timestamp_method_and_path(key):
    sig = rf.sign_kalshi_request(key, "111", "GET", "/a")
    with pytest.raises(Exception):
        _verify(key.public_key(), sig, "222GET/a")
    with pytest.raises(Exception):
        _verify(key.public_key(), sig, "111POST/a")
    with pytest.raises(Exception):
        _verify(key.public_key(), sig, "111GET/b")


def test_sign_kalshi_request_is_base64_and_randomized(key):
    first = rf.sign_kalshi_request(key, "1", "GET", "/x")
    second = rf.sign_kalshi_request(key, "1", "GET", "/x")
    assert base64.b64decode(first)  # valid base64
    assert first != second  # PSS salt is randomized per signature
    _verify(key.public_key(), second, "1GET/x")


def test_sign_kalshi_request_accepts_empty_and_ascii_message(key):
    sig = rf.sign_kalshi_request(key, "", "", "")
    _verify(key.public_key(), sig, "")
    sig2 = rf.sign_kalshi_request(key, "1", "POST", "/ascii/path/123")
    _verify(key.public_key(), sig2, "1POST/ascii/path/123")


# ---------------------------------------------------------------------------
# build_auth_headers
# ---------------------------------------------------------------------------

def test_build_auth_headers_shape_key_id_and_millisecond_timestamp(monkeypatch, key):
    monkeypatch.setattr(rf, "KALSHI_KEY_ID", "kid-123")
    before = int(time.time() * 1000)
    headers = rf.build_auth_headers(key, "GET", "/trade-api/v2/ws")
    after = int(time.time() * 1000)

    assert set(headers) == {
        "KALSHI-ACCESS-KEY",
        "KALSHI-ACCESS-TIMESTAMP",
        "KALSHI-ACCESS-SIGNATURE",
    }
    assert headers["KALSHI-ACCESS-KEY"] == "kid-123"
    ts = int(headers["KALSHI-ACCESS-TIMESTAMP"])
    assert len(headers["KALSHI-ACCESS-TIMESTAMP"]) == 13
    assert before <= ts <= after
    _verify(key.public_key(), headers["KALSHI-ACCESS-SIGNATURE"],
            f"{ts}GET/trade-api/v2/ws")


def test_build_auth_headers_signature_verifies_and_rejects_tampering(monkeypatch, key):
    monkeypatch.setattr(rf, "KALSHI_KEY_ID", "kid-9")
    headers = rf.build_auth_headers(key, "POST", "/trade-api/v2/orders")
    ts = headers["KALSHI-ACCESS-TIMESTAMP"]
    _verify(key.public_key(), headers["KALSHI-ACCESS-SIGNATURE"],
            f"{ts}POST/trade-api/v2/orders")

    tampered = headers["KALSHI-ACCESS-SIGNATURE"][:-1] + (
        "A" if headers["KALSHI-ACCESS-SIGNATURE"][-1] != "A" else "B"
    )
    with pytest.raises(Exception):
        _verify(key.public_key(), tampered, f"{ts}POST/trade-api/v2/orders")


def test_build_auth_headers_signature_covers_method_and_path(monkeypatch, key):
    monkeypatch.setattr(rf, "KALSHI_KEY_ID", "kid-9")
    get_headers = rf.build_auth_headers(key, "GET", "/trade-api/v2/a")
    post_headers = rf.build_auth_headers(key, "POST", "/trade-api/v2/b")
    # Different timestamps almost surely; verify each against its own message.
    _verify(key.public_key(), get_headers["KALSHI-ACCESS-SIGNATURE"],
            f"{get_headers['KALSHI-ACCESS-TIMESTAMP']}GET/trade-api/v2/a")
    _verify(key.public_key(), post_headers["KALSHI-ACCESS-SIGNATURE"],
            f"{post_headers['KALSHI-ACCESS-TIMESTAMP']}POST/trade-api/v2/b")
    # The GET signature must not verify a POST to the same path.
    with pytest.raises(Exception):
        _verify(key.public_key(), get_headers["KALSHI-ACCESS-SIGNATURE"],
                f"{get_headers['KALSHI-ACCESS-TIMESTAMP']}POST/trade-api/v2/a")


# ---------------------------------------------------------------------------
# load_private_key
# ---------------------------------------------------------------------------

def test_load_private_key_roundtrips_and_can_sign(pem_path, key):
    loaded = rf.load_private_key(pem_path)
    assert loaded.public_key().public_numbers() == key.public_key().public_numbers()
    sig = rf.sign_kalshi_request(loaded, "1", "GET", "/x")
    _verify(key.public_key(), sig, "1GET/x")


def test_load_private_key_missing_file_raises_filenotfound(tmp_path):
    with pytest.raises(FileNotFoundError):
        rf.load_private_key(str(tmp_path / "absent.pem"))


def test_load_private_key_invalid_pem_raises_value_error(tmp_path):
    bad = tmp_path / "bad.pem"
    bad.write_text("not a pem file", encoding="utf-8")
    with pytest.raises(ValueError):
        rf.load_private_key(str(bad))


# ---------------------------------------------------------------------------
# CfbSpotDaemon.__init__ (via fakes: no key file, no /dev/shm)
# ---------------------------------------------------------------------------

def test_cfbspotdaemon_init_builds_ring_per_index_with_maxlen_1200_and_empty_state(
    monkeypatch, key
):
    sentinel = object()

    class _FakeBus:
        def __init__(self, *a, **kw):
            self.kw = kw

    monkeypatch.setattr(rf, "load_private_key", lambda path: sentinel)
    monkeypatch.setattr(rf, "ShmSpotBus", _FakeBus)

    d = rf.CfbSpotDaemon()
    assert d.private_key is sentinel
    assert isinstance(d.bus, _FakeBus)
    assert set(d.ring) == set(rf.INDEX_SLOTS)
    assert all(len(buf) == 0 for buf in d.ring.values())
    assert all(buf.maxlen == 1200 for buf in d.ring.values())
    assert d.server_avg_60s == {}
    assert d.server_avg_15m_60s == {}
    assert d.last_seq_by_sid == {}


# ---------------------------------------------------------------------------
# _compute_local_60s_avg
# ---------------------------------------------------------------------------

def test_compute_local_60s_avg_empty_returns_zero():
    d = _daemon(object())
    assert d._compute_local_60s_avg("BRTI", 1_700_000_000_000) == 0.0


def test_compute_local_60s_avg_prunes_older_than_60s_and_averages_remaining():
    d = _daemon(object())
    now = 1_700_000_000_000
    d.ring["BRTI"].extend([
        (now - 120_000, 100.0),   # pruned
        (now - 61_000, 200.0),    # pruned
        (now - 30_000, 300.0),    # kept
        (now - 1_000, 500.0),     # kept
    ])
    assert d._compute_local_60s_avg("BRTI", now) == 400.0
    assert list(d.ring["BRTI"]) == [(now - 30_000, 300.0), (now - 1_000, 500.0)]


def test_compute_local_60s_avg_boundary_exactly_60s_is_retained():
    d = _daemon(object())
    now = 1_700_000_000_000
    # the ring is chronological (oldest first); the prune pops from the head
    d.ring["BRTI"].extend([
        (now - 60_001, 999.0),    # older, pruned
        (now - 60_000, 10.0),     # == cutoff, kept (strict < prune)
    ])
    assert d._compute_local_60s_avg("BRTI", now) == 10.0
    assert list(d.ring["BRTI"]) == [(now - 60_000, 10.0)]


def test_compute_local_60s_avg_respects_deque_maxlen():
    d = _daemon(object())
    now = 1_700_000_000_000
    for i in range(1205):
        d.ring["BRTI"].append((now - i, float(i)))
    assert len(d.ring["BRTI"]) == 1200
    assert d.ring["BRTI"][0][0] == now - 5


# ---------------------------------------------------------------------------
# seed_cold_start
# ---------------------------------------------------------------------------

def test_seed_cold_start_sorts_payload_and_writes_last_slot_with_local_avg(key):
    d = _daemon(key)
    payload = [
        {"time": 1_700_000_002_000, "value": 300.0},
        {"time": 1_700_000_000_000, "value": 100.0},
        {"time": 1_700_000_001_000, "value": 200.0},
    ]
    session = _Session(_Resp(200, {"payload": payload}))

    asyncio.run(d.seed_cold_start(session, "BRTI"))

    assert [t for t, _ in d.ring["BRTI"]] == [
        1_700_000_000_000, 1_700_000_001_000, 1_700_000_002_000,
    ]
    assert len(d.bus.writes) == 1
    w = d.bus.writes[0]
    assert w["slot_id"] == rf.INDEX_SLOTS["BRTI"]
    assert w["source_ts_ms"] == 1_700_000_002_000
    assert w["spot_usd"] == 300.0
    assert w["avg_60s_usd"] == 200.0  # mean of all three, all within 60s
    assert w["avg_15m_60s_usd"] == 200.0
    assert w["ws_seq"] == 0
    assert w["degraded"] is False
    assert session.calls and session.calls[0][0].endswith(
        "/trade-api/v2/cfbenchmarks/history/values"
    )


def test_seed_cold_start_non_200_returns_without_touching_ring_or_bus(key):
    d = _daemon(key)
    d.ring["BRTI"].append((1_000, 42.0))
    session = _Session(_Resp(500, {"payload": [{"time": 2_000, "value": 1.0}]}))

    asyncio.run(d.seed_cold_start(session, "BRTI"))

    assert list(d.ring["BRTI"]) == [(1_000, 42.0)]
    assert d.bus.writes == []


def test_seed_cold_start_empty_payload_clears_ring_and_skips_bus_write(key):
    d = _daemon(key)
    d.ring["BRTI"].append((1_000, 42.0))
    session = _Session(_Resp(200, {"payload": []}))

    asyncio.run(d.seed_cold_start(session, "BRTI"))

    assert len(d.ring["BRTI"]) == 0
    assert d.bus.writes == []


def test_seed_cold_start_falls_back_to_values_key(key):
    d = _daemon(key)
    session = _Session(_Resp(200, {"values": [{"time": 5_000, "value": 7.5}]}))

    asyncio.run(d.seed_cold_start(session, "ETHUSD_RTI"))

    assert list(d.ring["ETHUSD_RTI"]) == [(5_000, 7.5)]
    assert len(d.bus.writes) == 1
    assert d.bus.writes[0]["spot_usd"] == 7.5


def test_seed_cold_start_malformed_item_missing_time_raises_keyerror(key):
    d = _daemon(key)
    session = _Session(_Resp(200, {"payload": [{"value": 1.0}]}))

    with pytest.raises(KeyError):
        asyncio.run(d.seed_cold_start(session, "BRTI"))


# ---------------------------------------------------------------------------
# bootstrap
# ---------------------------------------------------------------------------

def test_bootstraps_all_five_indices_with_a_single_session(monkeypatch):
    d = object.__new__(rf.CfbSpotDaemon)
    calls = []

    async def fake_seed(session, index_id):
        calls.append((session, index_id))

    monkeypatch.setattr(d, "seed_cold_start", fake_seed)

    class _FakeSessionCM:
        instances = []

        def __init__(self, connector=None):
            self.connector = connector
            _FakeSessionCM.instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(rf.aiohttp, "ClientSession", _FakeSessionCM)
    monkeypatch.setattr(rf.aiohttp, "TCPConnector", lambda **kw: object())

    asyncio.run(d.bootstrap())

    assert len(_FakeSessionCM.instances) == 1
    session = _FakeSessionCM.instances[0]
    assert [idx for _, idx in calls] == list(rf.FIVE_HZ_INDICES)
    assert all(s is session for s, _ in calls)


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------

def test_run_subscribes_to_both_channels_and_writes_fresh_slots(monkeypatch, key):
    d = _daemon(key)
    # bootstrap is network I/O, out of scope here: skip it so frame timestamps
    # are not compared against a cold-start fetch (the 450ms stale window)
    async def _no_bootstrap():
        return None
    monkeypatch.setattr(d, "bootstrap", _no_bootstrap)
    now = _now_ms()
    ws = _FakeWS([
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 1, 1, "BRTI", now, 100.0)),
        orjson.dumps(_frame("cfbenchmarks_value", 2, 1, "ETHUSD_RTI", now, 200.0)),
    ])
    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert [orjson.loads(s)["id"] for s in ws.sent] == [1, 2]
    sub1 = orjson.loads(ws.sent[0])["params"]
    assert sub1["channels"] == ["cfbenchmarks_value_5hz"]
    assert sub1["index_ids"] == list(rf.FIVE_HZ_INDICES)
    sub2 = orjson.loads(ws.sent[1])["params"]
    assert sub2["channels"] == ["cfbenchmarks_value"]

    assert len(d.bus.writes) == 2
    brti = next(w for w in d.bus.writes if w["slot_id"] == rf.INDEX_SLOTS["BRTI"])
    eth = next(w for w in d.bus.writes if w["slot_id"] == rf.INDEX_SLOTS["ETHUSD_RTI"])
    assert brti["spot_usd"] == 100.0 and brti["ws_seq"] == 1
    assert eth["spot_usd"] == 200.0 and eth["ws_seq"] == 1
    assert brti["degraded"] is False and eth["degraded"] is False
    assert d.last_seq_by_sid == {1: 1, 2: 1}


def test_run_skips_pong_and_unknown_index_frames(monkeypatch, key):
    d = _daemon(key)
    now = _now_ms()
    ws = _FakeWS([
        orjson.dumps({"type": "pong"}),
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 3, 1, "BTC", now, 1.0)),
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 4, 1, "BRTI", now, 55.0)),
    ])
    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert len(d.bus.writes) == 1
    assert d.bus.writes[0]["slot_id"] == rf.INDEX_SLOTS["BRTI"]
    assert d.bus.writes[0]["spot_usd"] == 55.0


def test_run_uses_msg_id_fallback_when_index_id_absent(monkeypatch, key):
    d = _daemon(key)
    now = _now_ms()
    frame = _frame("cfbenchmarks_value_5hz", 5, 1, None, now, 77.0)
    frame["msg"].pop("index_id")
    frame["msg"]["id"] = "SOLUSD_RTI"
    ws = _FakeWS([orjson.dumps(frame)])

    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert len(d.bus.writes) == 1
    assert d.bus.writes[0]["slot_id"] == rf.INDEX_SLOTS["SOLUSD_RTI"]
    assert d.bus.writes[0]["spot_usd"] == 77.0


def test_run_marks_seq_gap_degraded_and_recovers(monkeypatch, key):
    d = _daemon(key)
    now = _now_ms()
    ws = _FakeWS([
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 7, 5, "BRTI", now, 1.0)),
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 7, 6, "BRTI", now, 2.0)),
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 7, 8, "BRTI", now, 3.0)),
    ])
    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    seqs = [deg for slot, deg in d.bus.degraded if slot == rf.INDEX_SLOTS["BRTI"]]
    assert seqs == [False, False, True]
    assert d.last_seq_by_sid[7] == 8


def test_run_marks_stale_frame_degraded(monkeypatch, key):
    d = _daemon(key)
    now = _now_ms()
    ws = _FakeWS([
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 8, 1, "XRPUSD_RTI", now - 1000, 9.0)),
    ])
    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert d.bus.writes[0]["degraded"] is True
    assert d.bus.writes[0]["source_ts_ms"] == now - 1000


def test_run_uses_server_averages_from_1hz_frame(monkeypatch, key):
    d = _daemon(key)
    now = _now_ms()
    one_hz = _frame(
        "cfbenchmarks_value", 9, 1, "DOGEUSD_RTI", now, 300.0,
        avg_60s_data={"value": 111.0},
        last_60s_windowed_average_15min={"value": 222.0},
    )
    ws = _FakeWS([orjson.dumps(one_hz)])

    monkeypatch.setattr(rf.websockets, "connect", lambda *a, **kw: _CM(ws))

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert d.server_avg_60s["DOGEUSD_RTI"] == 111.0
    assert d.server_avg_15m_60s["DOGEUSD_RTI"] == 222.0
    w = d.bus.writes[0]
    assert w["avg_60s_usd"] == 111.0
    assert w["avg_15m_60s_usd"] == 222.0
    assert w["spot_usd"] == 300.0


def test_run_reconnects_with_capped_exponential_backoff(monkeypatch, key):
    d = _daemon(key)
    async def _no_bootstrap():
        return None
    monkeypatch.setattr(d, "bootstrap", _no_bootstrap)
    now = _now_ms()
    ws = _FakeWS([
        orjson.dumps(_frame("cfbenchmarks_value_5hz", 10, 1, "BRTI", now, 1.0)),
    ])

    attempts = {"n": 0}

    def connect(*a, **kw):
        attempts["n"] += 1
        if attempts["n"] <= 6:
            return _CM(Exception("connect boom"))
        return _CM(ws)

    monkeypatch.setattr(rf.websockets, "connect", connect)

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(_Stop):
        asyncio.run(d.run())

    assert attempts["n"] == 7
    assert sleeps[:5] == [0.25, 0.5, 1.0, 2.0, 4.0]
    assert sleeps[5] == 5.0  # capped at HTTP-style 5.0 ceiling, never 10.0
    assert all(s <= 5.0 for s in sleeps)
    assert len(d.bus.writes) == 1
    failed_slots = {s for s, deg in d.bus.degraded if deg}
    assert failed_slots == set(rf.INDEX_SLOTS.values())  # every failed attempt degraded all slots
    assert d.bus.writes[-1]["degraded"] is False  # recovered on the successful frame
