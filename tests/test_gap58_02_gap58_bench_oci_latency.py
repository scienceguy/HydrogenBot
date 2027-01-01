#!/usr/bin/env python3
"""GAP58-02: scripts/bench_oci_latency.py OCI latency benchmark helpers.

Contract covered (pure/mocked fixtures, DRY only, no live network/keys/services):
  * LatencyStats.record/summary: empty -> {"count":0,"errors":n} with NO
    percentile keys; non-empty -> count/errors/min_ms/p50_ms/p95_ms/p99_ms/
    max_ms, all rounded 2. p50 is the median; p95/p99 use indices
    int(0.95*(n-1)) / int(0.99*(n-1)) on the sorted samples, so p95 == p99
    at n=4 and n=20 (quirk pinned) and p50 is not taken from that indexing.
  * SequenceTracker.update: None ignored (not counted, last_seq untouched);
    first seq ok; last+1 ok; jump records (last+1, seq-1) and returns False;
    duplicate/backward returns False and increments out_of_order without
    moving last_seq. run_synthetic_gap_tests is a pure self-test.
  * measure_tcp_tls_handshake (mocked socket/ssl/clock): TCP_NODELAY set,
    default ports 443/80, explicit port honoured, TLS only for https/wss,
    connect errors counted and the loop continues.
  * benchmark_rest_rtt (mocked session/clock): warmup GET not counted, 2xx
    loop iterations recorded with elapsed ms, >=500 and exceptions counted
    as errors.
  * benchmark_ws_ping_and_seq (mocked WS/clock): ping/pong RTT, seq from
    seq/sid/data.seq/msg.seq, non-int seq and bad JSON ignored, CLOSED/ERROR
    counted, ws_connect failure counted, subscribe payload sent.
  * main: [OK]/[BREACH] SLA lines vs --threshold-ms (mocked helpers/aiohttp).

Scope: production read-only (module imported, never edited). No live services.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import socket as _socket
import sys
import types
from pathlib import Path

import aiohttp
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_oci_latency.py"
_spec = importlib.util.spec_from_file_location("bench_oci_latency_gap58_02", _SCRIPT)
bench = importlib.util.module_from_spec(_spec)
sys.modules["bench_oci_latency_gap58_02"] = bench
_spec.loader.exec_module(bench)


# --- fakes ------------------------------------------------------------------


class _Clock:
    """Scripted perf_counter; falls through to `exhausted` when run out."""

    def __init__(self, values=None, step=0.005, exhausted=None):
        self._values = list(values or [])
        self._step = step
        self._exhausted = exhausted
        self._n = 0

    def perf_counter(self):
        self._n += 1
        if self._values:
            return self._values.pop(0)
        if self._exhausted is not None:
            return self._exhausted
        return self._step * self._n


class _FakeRaw:
    def __init__(self, log, fail=False):
        self.log = log
        self.fail = fail
        self.nodelay = None
        self.timeout = None
        self.closed = False

    def setsockopt(self, level, opt, val):
        self.log.append(("setsockopt", level, opt, val))
        self.nodelay = val

    def settimeout(self, t):
        self.timeout = t

    def connect(self, addr):
        if self.fail:
            raise OSError("boom")
        self.log.append(("connect", addr))

    def close(self):
        self.closed = True
        self.log.append("raw_close")


class _FakeTLS:
    def __init__(self, log, raw=None):
        self.log = log
        self.raw = raw
        self.closed = False

    def close(self):
        # real ssl.SSLSocket.close() also closes the underlying socket
        if self.raw is not None:
            self.raw.close()
        self.closed = True
        self.log.append("tls_close")


class _FakeSSLContext:
    def __init__(self, log):
        self.log = log
        self.wrapped = []

    def wrap_socket(self, raw, server_hostname=None):
        self.log.append(("wrap", server_hostname))
        tls = _FakeTLS(self.log, raw)
        self.wrapped.append((raw, server_hostname, tls))
        return tls


class _FakeResp:
    def __init__(self, status=200, payload=b"ok"):
        self.status = status
        self._payload = payload

    async def read(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RestSession:
    """Fake aiohttp session: statuses[0] is the warmup, the rest are loop calls."""

    def __init__(self, loop_statuses, warmup_status=200, boom_at=None):
        self.loop_statuses = list(loop_statuses)
        self.warmup_status = warmup_status
        self.boom_at = boom_at
        self.calls = 0

    def get(self, url):
        self.calls += 1
        if self.calls == 1:
            return _FakeResp(self.warmup_status)
        idx = self.calls - 2
        if self.boom_at is not None and idx == self.boom_at:
            raise OSError("boom")
        status = self.loop_statuses[idx] if idx < len(self.loop_statuses) else 200
        return _FakeResp(status)


class _BoomSession:
    def __init__(self):
        self.calls = 0

    def get(self, url):
        self.calls += 1
        raise OSError("boom")


class _FakeWS:
    def __init__(self, messages, fail_enter=False):
        self.messages = list(messages)
        self.sent = []
        self.pings = 0
        self.fail_enter = fail_enter

    async def send_json(self, payload):
        self.sent.append(payload)

    async def ping(self):
        self.pings += 1

    async def receive(self):
        if self.messages:
            return self.messages.pop(0)
        return types.SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)

    async def __aenter__(self):
        if self.fail_enter:
            raise OSError("ws down")
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeWSConn:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return await self.ws.__aenter__()

    async def __aexit__(self, *exc):
        return await self.ws.__aexit__(*exc)


class _FakeWSSession:
    def __init__(self, ws):
        self.ws = ws
        self.urls = []

    def ws_connect(self, url, **kw):
        self.urls.append(url)
        return _FakeWSConn(self.ws)


def _msg(mtype, data=None):
    return types.SimpleNamespace(type=mtype, data=data)


def _seq_msg(seq, wrapper=None):
    if wrapper == "data":
        payload = json.dumps({"data": {"seq": seq}})
    elif wrapper == "msg":
        payload = json.dumps({"msg": {"seq": seq}})
    else:
        payload = json.dumps({"seq": seq})
    return _msg(aiohttp.WSMsgType.TEXT, payload)


def _patch_time(monkeypatch, clock):
    monkeypatch.setattr(bench, "time", types.SimpleNamespace(perf_counter=clock.perf_counter))


def _patch_socket_env(monkeypatch, log, fail_iter=None):
    sockets = []
    state = {"i": 0}

    def factory(*a, **kw):
        i = state["i"]
        state["i"] += 1
        s = _FakeRaw(log, fail=(fail_iter is not None and i == fail_iter))
        sockets.append(s)
        return s

    fake_socket_mod = types.SimpleNamespace(
        socket=factory,
        AF_INET=_socket.AF_INET,
        SOCK_STREAM=_socket.SOCK_STREAM,
        IPPROTO_TCP=_socket.IPPROTO_TCP,
        TCP_NODELAY=_socket.TCP_NODELAY,
    )
    monkeypatch.setattr(bench, "socket", fake_socket_mod)
    return sockets


# --- LatencyStats -----------------------------------------------------------


class TestLatencyStats:
    def test_summary_empty_returns_count_and_errors_only(self):
        s = bench.LatencyStats("x", errors=3)
        assert s.summary() == {"count": 0, "errors": 3}
        assert "min_ms" not in s.summary()

    def test_record_appends_without_touching_errors(self):
        s = bench.LatencyStats("x")
        s.record(1.0)
        s.record(2.0)
        s.errors = 4
        # n=2: p95/p99 index int(0.95/0.99*(n-1)) = 0, i.e. both collapse to
        # the minimum (see the tiny-n quirk test below).
        assert s.summary() == {
            "count": 2, "errors": 4, "min_ms": 1.0, "p50_ms": 1.5,
            "p95_ms": 1.0, "p99_ms": 1.0, "max_ms": 2.0,
        }

    def test_summary_p95_can_be_below_median_at_tiny_n_quirk(self):
        # KNOWN QUIRK (pinned, not asserted correct): with n=2 the
        # int(0.95*(n-1)) index is 0, so p95 == min < p50. The index method
        # is only meaningful for larger n; nearest-rank would give max.
        s = bench.LatencyStats("x")
        s.record(1.0)
        s.record(2.0)
        summ = s.summary()
        assert summ["p95_ms"] == 1.0
        assert summ["p50_ms"] == 1.5
        assert summ["p95_ms"] < summ["p50_ms"]

    def test_summary_rounds_to_two_decimals(self):
        s = bench.LatencyStats("x")
        s.record(1.23456)
        assert s.summary()["min_ms"] == 1.23

    def test_summary_p50_is_median_not_indexed(self):
        # n=4: median is the mean of the middle two, while p95/p99 use
        # index int(0.95*3)=2 and int(0.99*3)=2 (both 3.0).
        s = bench.LatencyStats("x")
        for v in (1, 2, 3, 4):
            s.record(float(v))
        assert s.summary()["p50_ms"] == 2.5
        assert s.summary()["p95_ms"] == 3.0
        assert s.summary()["p99_ms"] == 3.0
        assert s.summary()["max_ms"] == 4.0

    def test_summary_p95_equals_p99_at_n20_quirk(self):
        # KNOWN QUIRK (pinned, not asserted correct): 0.99*19 = 18.81 -> index
        # 18, same as p95, so p99 hides the tail until n is large enough.
        s = bench.LatencyStats("x")
        for v in range(1, 21):
            s.record(float(v))
        summ = s.summary()
        assert summ["p95_ms"] == 19.0
        assert summ["p99_ms"] == 19.0
        assert summ["max_ms"] == 20.0

    def test_summary_single_sample_all_percentiles_equal(self):
        s = bench.LatencyStats("x")
        s.record(100.0)
        assert s.summary() == {
            "count": 1, "errors": 0, "min_ms": 100.0, "p50_ms": 100.0,
            "p95_ms": 100.0, "p99_ms": 100.0, "max_ms": 100.0,
        }


# --- SequenceTracker --------------------------------------------------------


class TestSequenceTracker:
    def test_update_none_is_ignored(self):
        t = bench.SequenceTracker("T")
        assert t.update(None) is True
        assert t.total_msgs == 0
        assert t.last_seq is None

    def test_first_and_consecutive_are_ok(self):
        t = bench.SequenceTracker("T")
        assert t.update(100) is True
        assert t.update(101) is True
        assert t.update(102) is True
        assert t.last_seq == 102
        assert t.gaps == []
        assert t.out_of_order == 0
        assert t.total_msgs == 3

    def test_gap_records_range_and_returns_false(self):
        t = bench.SequenceTracker("T")
        t.update(5)
        assert t.update(9) is False
        assert t.gaps == [(6, 8)]
        assert t.last_seq == 9

    def test_duplicate_is_out_of_order_not_gap(self):
        t = bench.SequenceTracker("T")
        t.update(10)
        assert t.update(10) is False
        assert t.out_of_order == 1
        assert t.gaps == []
        assert t.last_seq == 10

    def test_backward_is_out_of_order_and_keeps_last_seq(self):
        t = bench.SequenceTracker("T")
        t.update(10)
        t.update(11)
        assert t.update(10) is False  # duplicate/backward, no new gap
        assert t.out_of_order == 1
        assert t.gaps == []
        assert t.last_seq == 11

    def test_run_synthetic_gap_tests_prints_pass(self, capsys):
        bench.run_synthetic_gap_tests()
        out = capsys.readouterr().out
        assert "[PASS] Synthetic WS sequence-gap & out-of-order detection verified." in out


# --- measure_tcp_tls_handshake (mocked) --------------------------------------


class TestMeasureTcpTls:
    def _run(self, monkeypatch, url, iterations=2, fail_iter=None):
        log = []
        clock = _Clock(step=0.005)
        sockets = _patch_socket_env(monkeypatch, log, fail_iter=fail_iter)
        tls_ctx = _FakeSSLContext(log)
        monkeypatch.setattr(bench, "ssl", types.SimpleNamespace(
            create_default_context=lambda: tls_ctx))
        _patch_time(monkeypatch, clock)
        tcp, tls = bench.measure_tcp_tls_handshake(url, iterations=iterations)
        return tcp, tls, log, sockets, tls_ctx

    def test_https_records_tcp_and_tls_on_default_port(self, monkeypatch):
        tcp, tls, log, sockets, tls_ctx = self._run(
            monkeypatch, "https://api.example.com/status", iterations=2)
        assert tcp.name == "api.example.com TCP Connect"
        assert tls.name == "api.example.com TLS Handshake"
        assert tcp.summary()["count"] == 2
        assert tls.summary()["count"] == 2
        assert tcp.summary()["min_ms"] == 5.0
        assert tls.summary()["min_ms"] == 5.0
        assert all(s.nodelay == 1 for s in sockets)
        assert ("connect", ("api.example.com", 443)) in log
        assert ("wrap", "api.example.com") in log
        assert all(t.closed for _, _, t in tls_ctx.wrapped)

    def test_http_skips_tls_and_uses_port_80(self, monkeypatch):
        tcp, tls, log, sockets, tls_ctx = self._run(
            monkeypatch, "http://api.example.com/health", iterations=2)
        assert tcp.summary()["count"] == 2
        assert tls.summary()["count"] == 0
        assert tls_ctx.wrapped == []
        assert not any(entry[0] == "wrap" for entry in log)
        assert ("connect", ("api.example.com", 80)) in log

    def test_explicit_port_is_honoured(self, monkeypatch):
        tcp, tls, log, sockets, tls_ctx = self._run(
            monkeypatch, "https://api.example.com:8443/ws", iterations=1)
        assert ("connect", ("api.example.com", 8443)) in log
        assert tls.summary()["count"] == 1

    def test_connect_error_counts_and_loop_continues(self, monkeypatch):
        # fail_iter=0: the FIRST connect fails, the second must still run.
        tcp, tls, log, sockets, tls_ctx = self._run(
            monkeypatch, "https://api.example.com", iterations=2, fail_iter=0)
        assert tcp.errors == 1
        # the failed connect recorded no sample, but the retry did
        assert tcp.summary()["count"] == 1
        assert tls.summary()["count"] == 1  # only the successful iteration
        assert len(sockets) == 2  # loop kept going after the failure
        assert all(s.closed for s in sockets)


# --- benchmark_rest_rtt (mocked session/clock) --------------------------------


class TestBenchmarkRest:
    def test_records_2xx_and_counts_http_errors(self, monkeypatch):
        clock = _Clock(step=0.01)
        _patch_time(monkeypatch, clock)
        session = _RestSession([200, 500, 200])
        stats = asyncio.run(bench.benchmark_rest_rtt(session, "Kalshi", "http://x", iterations=3))
        assert stats.name == "Kalshi REST RTT"
        assert stats.summary()["count"] == 2
        assert stats.errors == 1
        # raw samples carry unrounded float noise; compare with approx
        assert stats.samples_ms == pytest.approx([10.0, 10.0])
        # warmup (call 1) + 3 loop iterations
        assert session.calls == 4

    def test_all_exceptions_counted_as_errors(self, monkeypatch):
        _patch_time(monkeypatch, _Clock(step=0.01))
        session = _BoomSession()
        stats = asyncio.run(bench.benchmark_rest_rtt(session, "Poly", "http://y", iterations=4))
        assert stats.summary()["count"] == 0
        assert stats.errors == 4
        assert session.calls == 5  # warmup + 4

    def test_5xx_is_an_error_not_a_sample(self, monkeypatch):
        _patch_time(monkeypatch, _Clock(step=0.01))
        session = _RestSession([503, 503])
        stats = asyncio.run(bench.benchmark_rest_rtt(session, "Kalshi", "http://x", iterations=2))
        assert stats.summary()["count"] == 0
        assert stats.errors == 2


# --- benchmark_ws_ping_and_seq (mocked WS/clock) -----------------------------


class TestBenchmarkWs:
    def _run(self, monkeypatch, ws, duration=10.0, clock=None, subscribe=None):
        _patch_time(monkeypatch, clock or _Clock(exhausted=1e9))
        session = _FakeWSSession(ws)
        return asyncio.run(
            bench.benchmark_ws_ping_and_seq(session, "Kalshi", "wss://x/ws", subscribe, duration_sec=duration)
        )

    def test_pong_records_ping_rtt_and_subscribe_sent(self, monkeypatch):
        ws = _FakeWS([_msg(aiohttp.WSMsgType.PONG)])
        clock = _Clock(values=[0.0, 0.001, 0.002, 0.003], exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock,
                                 subscribe={"ping": 1})
        assert ws.sent == [{"ping": 1}]
        assert ws.pings == 1
        assert ping.summary()["count"] == 1
        assert ping.samples_ms == [1.0]  # 0.003 - 0.002
        assert tracker.total_msgs == 0

    def test_text_seq_gap_detected(self, monkeypatch):
        ws = _FakeWS([_seq_msg(100), _seq_msg(103)])
        clock = _Clock(values=[0.0, 0.001, 0.002, 0.003, 0.004], exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock)
        assert tracker.total_msgs == 2
        assert tracker.last_seq == 103
        assert tracker.gaps == [(101, 102)]
        assert ping.summary()["count"] == 0  # no PONGs

    def test_out_of_order_seq_counted(self, monkeypatch):
        ws = _FakeWS([_seq_msg(100), _seq_msg(99)])
        clock = _Clock(values=[0.0, 0.001, 0.002, 0.003, 0.004], exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock)
        assert tracker.total_msgs == 2
        assert tracker.out_of_order == 1
        assert tracker.gaps == []
        assert tracker.last_seq == 100

    def test_non_int_seq_and_bad_json_ignored(self, monkeypatch):
        ws = _FakeWS([
            _msg(aiohttp.WSMsgType.TEXT, '{"seq": "5"}'),  # string -> ignored
            _msg(aiohttp.WSMsgType.TEXT, "not json"),        # bad JSON -> ignored
            _seq_msg(7),
        ])
        clock = _Clock(values=[0.0, 0.001, 0.002, 0.003, 0.004, 0.005, 0.006],
                       exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock)
        assert tracker.total_msgs == 1
        assert tracker.last_seq == 7

    def test_seq_under_data_and_msg_keys(self, monkeypatch):
        ws = _FakeWS([_seq_msg(11, wrapper="data"), _seq_msg(12, wrapper="msg")])
        clock = _Clock(values=[0.0, 0.001, 0.002, 0.003, 0.004, 0.005, 0.006],
                       exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock)
        assert tracker.total_msgs == 2
        assert tracker.last_seq == 12

    def test_closed_message_counts_error_and_breaks(self, monkeypatch):
        ws = _FakeWS([_msg(aiohttp.WSMsgType.CLOSED)])
        clock = _Clock(values=[0.0, 0.001, 0.002], exhausted=1e9)
        ping, tracker = self._run(monkeypatch, ws, clock=clock)
        assert ping.errors == 1
        assert ping.summary()["count"] == 0
        assert ws.pings == 1

    def test_ws_connect_failure_counts_error(self, monkeypatch):
        ws = _FakeWS([], fail_enter=True)
        ping, tracker = self._run(monkeypatch, ws)
        assert ping.errors == 1
        assert ping.summary()["count"] == 0
        assert tracker.total_msgs == 0


# --- main (mocked helpers/aiohttp) -------------------------------------------


class _DummyCM:
    def __init__(self, value=None):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


def _patch_main_helpers(monkeypatch, p95, tcp_p95=None):
    tcp_p95 = p95 if tcp_p95 is None else tcp_p95

    def fake_measure(url, iterations=10):
        return (bench.LatencyStats("h TCP Connect", [float(tcp_p95)] * 20),
                bench.LatencyStats("h TLS Handshake", [float(tcp_p95)] * 20))

    async def fake_rest(session, name, url, iterations=25):
        return bench.LatencyStats(f"{name} REST RTT", [float(p95)] * 20)

    async def fake_ws(session, name, ws_url, subscribe_payload, duration_sec=15.0):
        return (bench.LatencyStats(f"{name} WS Ping RTT", [float(p95)] * 20),
                bench.SequenceTracker(name))

    monkeypatch.setattr(bench, "measure_tcp_tls_handshake", fake_measure)
    monkeypatch.setattr(bench, "benchmark_rest_rtt", fake_rest)
    monkeypatch.setattr(bench, "benchmark_ws_ping_and_seq", fake_ws)
    monkeypatch.setattr(bench.aiohttp, "TCPConnector", lambda **kw: object())
    monkeypatch.setattr(bench.aiohttp, "ClientSession",
                        lambda **kw: _DummyCM(object()))


class TestMain:
    def test_main_prints_ok_when_p95_under_threshold(self, monkeypatch, capsys):
        _patch_main_helpers(monkeypatch, 100.0)
        monkeypatch.setattr(sys, "argv", ["bench_oci_latency.py"])
        assert asyncio.run(bench.main()) is None
        out = capsys.readouterr().out
        assert "[PASS] Synthetic WS sequence-gap" in out
        assert "[OK] Kalshi WS Ping RTT: p95=100.0ms (SLA <= 150.0ms)" in out
        assert "[OK] Kalshi REST RTT: p95=100.0ms (SLA <= 150.0ms)" in out
        assert "BREACH" not in out

    def test_main_prints_breach_when_p95_over_threshold(self, monkeypatch, capsys):
        _patch_main_helpers(monkeypatch, 200.0)
        monkeypatch.setattr(sys, "argv", ["bench_oci_latency.py"])
        assert asyncio.run(bench.main()) is None
        out = capsys.readouterr().out
        assert "[BREACH] Kalshi WS Ping RTT: p95=200.0ms (SLA <= 150.0ms)" in out
        assert "[OK]" not in out

    def test_main_custom_threshold_flips_verdict(self, monkeypatch, capsys):
        _patch_main_helpers(monkeypatch, 100.0)
        monkeypatch.setattr(sys, "argv", ["bench_oci_latency.py", "--threshold-ms", "50"])
        assert asyncio.run(bench.main()) is None
        out = capsys.readouterr().out
        assert "[BREACH] Kalshi WS Ping RTT: p95=100.0ms (SLA <= 50.0ms)" in out
        assert "[OK]" not in out