#!/usr/bin/env python3
"""GAP63-03: unit tests for the sampling/transport layer of
scripts/bench_region_latency.py.

Covers the public symbols GAP58-03 left unreferenced: sample_ws,
sample_endpoint, default_sampler, detect_region, run_ssh_peer and
measure_inter_node. All six are async, and pytest-asyncio is not installed
here, so every test is a plain sync function that drives the coroutine with
asyncio.run().

No live network, keys or services: aiohttp/urllib/ssh/UDP are replaced with
fakes or monkeypatched. DRY-only, read-only.
"""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, "/opt/HydrogenBot")
sys.path.insert(0, "/opt/HydrogenBot/scripts")

import bench_region_latency as bl  # noqa: E402


def _drive(coro):
    """Run one coroutine to completion (no pytest-asyncio in this env)."""
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _FakeWSMsgType:
    PONG = "pong"
    TEXT = "text"
    CLOSED = "closed"
    ERROR = "error"


class _FakeMsg:
    def __init__(self, kind, data=""):
        self.type = kind
        self.data = data


class _FakeWS:
    """One step per ping; each step holds the messages to return until PONG.

    Step: {"ping": "ok"|"fail", "msgs": [(kind, payload), ...]} where kind is
    "pong" | "text" | "closed" | "hang". A failing ping consumes the step and
    raises, mirroring a dead connection; the code counts it and continues.
    """

    def __init__(self, steps):
        self.steps = list(steps)
        self.i = 0
        self.pings = 0

    def _step(self):
        if self.i >= len(self.steps):
            raise ConnectionError("ws closed")
        return self.steps[self.i]

    async def ping(self):
        self.pings += 1
        step = self._step()
        if step.get("ping") == "fail":
            self.i += 1  # the step is spent; the connection is dead
            raise ConnectionError("ping refused")
        return None

    async def receive(self):
        step = self._step()
        msgs = step.setdefault("msgs", [])
        if not msgs:
            raise ConnectionError("ws closed")
        kind, payload = msgs.pop(0)
        if kind == "pong":
            self.i += 1  # one step == one ping/pong round trip
            return _FakeMsg("pong")
        if kind == "text":
            return _FakeMsg("text", payload)
        if kind == "closed":
            raise ConnectionError("ws closed")
        if kind == "hang":
            await asyncio.sleep(30)
        raise ConnectionError("ws closed")


class _FakeCM:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, ws, connector=None, timeout=None):
        self._ws = ws
        self._connector = connector
        self._timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def ws_connect(self, url, **kwargs):
        assert url == "wss://example.invalid/ws"
        self._url = url
        self._kwargs = kwargs
        return _FakeCM(self._ws)


class _FakeConnector:
    def __init__(self, limit=None, socket_factory=None):
        self.limit = limit
        self.socket_factory = socket_factory


class _FakeTimeout:
    def __init__(self, total=None):
        self.total = total


def _install_aiohttp(monkeypatch, ws):
    fake = types.SimpleNamespace(
        TCPConnector=_FakeConnector,
        ClientTimeout=_FakeTimeout,
        ClientSession=lambda connector=None, timeout=None: _FakeSession(
            ws, connector=connector, timeout=timeout),
        WSMsgType=_FakeWSMsgType,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake)


def _spec(key="kalshi_ws", kind="ws"):
    return bl.EndpointSpec(key, "Fake WS", kind, "wss://example.invalid/ws", None)


# ---------------------------------------------------------------------------
# sample_ws
# ---------------------------------------------------------------------------

class TestSampleWs:
    def test_pongs_measured_and_unsolicited_frames_counted(self, monkeypatch):
        ws = _FakeWS([
            {"ping": "ok", "msgs": [("pong", None)]},                  # warmup
            {"ping": "ok", "msgs": [("text", "hello"), ("pong", None)]},
            {"ping": "ok", "msgs": [("pong", None)]},                  # sample
        ])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=1, samples=2, gap_s=0,
                                  wait_s=1.0))

        assert res["reachable"] is True
        assert res["negotiated"] == "ws"
        assert res["unsolicited_frames"] == 1
        assert res["errors"] == 0
        assert len(res["samples"]) == 2
        assert all(isinstance(x, float) and x >= 0.0 for x in res["samples"])
        assert res["status_counts"] == {}
        assert res["reason"] is None

    def test_ping_failure_on_first_sample_is_unreachable(self, monkeypatch):
        ws = _FakeWS([{"ping": "fail", "msgs": []}])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=0, samples=1, gap_s=0,
                                  wait_s=1.0))

        assert res["reachable"] is False
        assert res["reason"] == "ws ping failed: ping refused"
        assert res["samples"] == []
        assert res["errors"] == 1
        assert ws.pings == 1

    def test_ping_failure_after_samples_is_recorded_not_fatal(self, monkeypatch):
        ws = _FakeWS([
            {"ping": "ok", "msgs": [("pong", None)]},                  # warmup
            {"ping": "ok", "msgs": [("pong", None)]},                  # sample 1
            {"ping": "fail", "msgs": []},                              # sample 2
            {"ping": "ok", "msgs": [("pong", None)]},                  # sample 3
        ])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=1, samples=3, gap_s=0,
                                  wait_s=1.0))

        assert res["reachable"] is True
        assert res["errors"] == 1
        assert len(res["samples"]) == 2

    def test_warmup_ping_failure_does_not_abort_the_run(self, monkeypatch):
        # A failed warmup ping is recorded and skipped; the sample phase still
        # produces a reachable result.
        ws = _FakeWS([
            {"ping": "fail", "msgs": []},                  # warmup
            {"ping": "ok", "msgs": [("pong", None)]},       # sample
        ])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=1, samples=1, gap_s=0,
                                  wait_s=1.0))

        assert res["reachable"] is True
        assert res["errors"] == 1
        assert len(res["samples"]) == 1

    def test_timeout_before_first_pong_is_unreachable(self, monkeypatch):
        ws = _FakeWS([{"ping": "ok", "msgs": [("hang", None)]}])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=0, samples=1, gap_s=0,
                                  wait_s=0.05))

        assert res["reachable"] is False
        assert res["reason"] == "no pong within 0.05s"
        assert res["errors"] == 1
        assert ws.pings == 1

    def test_closed_connection_without_samples_is_unreachable(self, monkeypatch):
        ws = _FakeWS([{"ping": "ok", "msgs": [("closed", None)]}])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(), warmup=0, samples=1, gap_s=0,
                                  wait_s=1.0))

        assert res["reachable"] is False
        assert res["reason"] == "ConnectionError: ws closed"
        assert res["samples"] == []

    def test_unsupported_ws_kind_is_not_dispatched_here(self, monkeypatch):
        # sample_ws is only called for kind != "rest"; the dispatch test pins
        # that sample_endpoint routes by spec.kind, not by url scheme.
        ws = _FakeWS([{"ping": "ok", "msgs": [("pong", None)]}])
        _install_aiohttp(monkeypatch, ws)
        res = _drive(bl.sample_ws(_spec(kind="ws"), warmup=0, samples=1,
                                  gap_s=0, wait_s=1.0))
        assert res["reachable"] is True
        assert len(res["samples"]) == 1


# ---------------------------------------------------------------------------
# sample_endpoint / default_sampler dispatch
# ---------------------------------------------------------------------------

class TestSampleEndpointAndDefaultSampler:
    def test_sample_endpoint_routes_rest(self, monkeypatch):
        calls = []

        def fake_rest(spec, warmup, samples):
            calls.append(("rest", spec.key, warmup, samples))
            return {"reachable": True, "samples": [1.0]}

        async def fake_ws(spec, warmup, samples):
            calls.append(("ws", spec.key, warmup, samples))
            return {"reachable": False, "reason": "ws fake"}

        monkeypatch.setattr(bl, "sample_rest", fake_rest)
        monkeypatch.setattr(bl, "sample_ws", fake_ws)

        rest = bl.EndpointSpec("kalshi_rest", "K", "rest", "https://x", "kalshi")
        ws = bl.EndpointSpec("kalshi_ws", "W", "ws", "wss://x", None)

        rest_out = _drive(bl.sample_endpoint(rest, 3, 4))
        ws_out = _drive(bl.sample_endpoint(ws, 3, 4))
        assert rest_out == {"reachable": True, "samples": [1.0]}
        assert ws_out == {"reachable": False, "reason": "ws fake"}
        assert calls == [("rest", "kalshi_rest", 3, 4),
                         ("ws", "kalshi_ws", 3, 4)]

    def test_default_sampler_passes_through(self, monkeypatch):
        calls = []

        async def fake(spec, warmup, samples):
            calls.append((spec.key, warmup, samples))
            return {"reachable": True, "samples": [2.0]}

        monkeypatch.setattr(bl, "sample_endpoint", fake)
        out = _drive(bl.default_sampler(_spec(), 7, 9))

        assert out == {"reachable": True, "samples": [2.0]}
        assert calls == [("kalshi_ws", 7, 9)]

    def test_default_sampler_fail_open_on_exception(self, monkeypatch):
        async def boom(spec, warmup, samples):
            raise ValueError("boom")

        monkeypatch.setattr(bl, "sample_endpoint", boom)
        out = _drive(bl.default_sampler(_spec(), 1, 2))

        assert out["reachable"] is False
        assert out["reason"] == "ValueError: boom"
        assert out["errors"] == 1
        assert out["samples"] == []
        assert out["negotiated"] is None

    def test_default_sampler_does_not_swallow_base_exceptions(self, monkeypatch):
        # Only Exception is caught; BaseException must propagate untouched.
        async def boom(spec, warmup, samples):
            raise KeyboardInterrupt

        monkeypatch.setattr(bl, "sample_endpoint", boom)
        with pytest.raises(KeyboardInterrupt):
            _drive(bl.default_sampler(_spec(), 0, 0))


# ---------------------------------------------------------------------------
# detect_region (sync)
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        if isinstance(self._payload, (dict, list)):
            return json.dumps(self._payload).encode()
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_urlopen(payload=None, exc=None):
    def _urlopen(url, timeout=None):
        assert url == "http://169.254.169.254/opc/v1/instance/"
        assert timeout == 3.0
        if exc is not None:
            raise exc
        return _FakeResponse(payload)

    return _urlopen


class TestDetectRegion:
    def test_oci_metadata_maps_ashburn(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(
            urllib.request, "urlopen",
            _fake_urlopen({"canonicalRegionName": "us-ashburn-1",
                           "availabilityDomain": "AD-1"}))
        assert bl.detect_region({}) == (
            "ASHBURN", "us-ashburn-1", "AD-1", "oci-metadata")

    def test_oci_metadata_unmapped_returns_unknown(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(
            urllib.request, "urlopen",
            _fake_urlopen({"canonicalRegionName": "us-lima-1",
                           "availabilityDomain": "AD-9"}))
        assert bl.detect_region({}) == (
            "UNKNOWN", "us-lima-1", "AD-9", "oci-metadata-unmapped")

    def test_oci_metadata_missing_keys(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen({}))
        label, canonical, ad, source = bl.detect_region({})
        assert label == "UNKNOWN"
        assert canonical == ""
        assert ad == ""
        assert source == "oci-metadata-unmapped"

    def test_oci_metadata_unavailable_reason(self, monkeypatch):
        import urllib.request

        monkeypatch.setattr(urllib.request, "urlopen",
                            _fake_urlopen(exc=OSError("no metadata route")))
        assert bl.detect_region({}) == (
            "UNKNOWN", "", "",
            "oci-metadata-unavailable: OSError")

    def test_detect_region_ignores_env(self, monkeypatch):
        # Region detection is metadata-only; env vars cannot override it.
        import urllib.request

        monkeypatch.setattr(
            urllib.request, "urlopen",
            _fake_urlopen({"canonicalRegionName": "us-phoenix-1",
                           "availabilityDomain": "AD-2"}))
        assert bl.detect_region({"BENCH_REGION": "USEAST_COLO"}) == (
            "PHX", "us-phoenix-1", "AD-2", "oci-metadata")


# ---------------------------------------------------------------------------
# run_ssh_peer
# ---------------------------------------------------------------------------

def _peer_node():
    """A plausible remote report: cls 30.7, feed 29.95."""
    return {
        "region_label": "PHX",
        "endpoints": {
            "kalshi_rest": {"p95_ms": 30.0},
            "polymarket_us_rest": {"p95_ms": 32.0},
            "binance_us_rest": {"p95_ms": 25.0},
            "redstone_ws": {"p95_ms": 40.0},
        },
    }


class TestRunSshPeer:
    def test_run_ssh_peer_attaches_target_and_recomputes_cls(self, monkeypatch):
        calls = []

        async def fake_ssh(argv_tail, timeout=600.0):
            calls.append((argv_tail, timeout))
            return _peer_node()

        monkeypatch.setattr(bl, "_ssh_json", fake_ssh)

        node = _drive(bl.run_ssh_peer("PHX", "opc@10.0.0.12", samples=5,
                                      warmup=2))

        assert node["region_label"] == "PHX"
        assert node["ssh_target"] == "opc@10.0.0.12"
        assert node["cls_ms"] == pytest.approx(30.7, abs=1e-9)
        assert node["feed_rtt_p95_ms"] == pytest.approx(29.95, abs=1e-9)
        assert "benchmark_error" not in node
        # the helper gets the remote mode flags and the sample counts
        assert calls[0][0][0] == "opc@10.0.0.12"
        assert calls[0][0][1:] == ["python3", "-", "--region-name", "PHX",
                                  "--samples", "5", "--warmup", "2",
                                  "--json-only"]
        assert calls[0][1] == 600.0

    def test_run_ssh_peer_error_path(self, monkeypatch):
        async def fake_ssh(argv_tail, timeout=600.0):
            return {"error": "ssh timeout"}

        monkeypatch.setattr(bl, "_ssh_json", fake_ssh)

        node = _drive(bl.run_ssh_peer("PHX", "opc@10.0.0.12", samples=5,
                                      warmup=2))

        assert node == {
            "region_label": "PHX",
            "benchmark_error": "ssh timeout",
            "ssh_target": "opc@10.0.0.12",
            "endpoints": {},
        }

    def test_run_ssh_peer_missing_region_label_is_error_path(self, monkeypatch):
        async def fake_ssh(argv_tail, timeout=600.0):
            return {}

        monkeypatch.setattr(bl, "_ssh_json", fake_ssh)

        node = _drive(bl.run_ssh_peer("USEAST_COLO", "opc@10.0.0.13",
                                      samples=1, warmup=0))

        assert node["region_label"] == "USEAST_COLO"
        assert node["benchmark_error"] is None
        assert node["endpoints"] == {}
        assert "ssh_target" in node


# ---------------------------------------------------------------------------
# measure_inter_node
# ---------------------------------------------------------------------------

class _Proc:
    def __init__(self, target):
        self.target = target
        self.killed = False

    def kill(self):
        self.killed = True


TARGETS = {"ASHBURN": "opc@10.0.0.11",
           "PHX": "opc@10.0.0.12",
           "USEAST_COLO": "opc@10.0.0.13"}


def _patch_inter_node(monkeypatch, *, ssh_result=None, udp_result=None,
                      fail_exec_for=None):
    procs = []

    async def fake_exec(*args, **kwargs):
        target = args[1]
        if fail_exec_for and target in fail_exec_for:
            raise RuntimeError("echo refused")
        proc = _Proc(target)
        procs.append(proc)
        return proc

    async def fast_sleep(_seconds):
        return None

    async def fake_udp_probe(host, port, samples, wait_s=1.0):
        if udp_result is None:
            return {"reachable": True, "count": samples, "p50_ms": 1.0,
                    "p95_ms": 2.0, "p99_ms": 3.0}
        return udp_result

    async def fake_ssh(argv_tail, timeout=600.0):
        if ssh_result is None:
            return {"reachable": True, "count": 3, "p50_ms": 4.0,
                    "p95_ms": 5.0, "p99_ms": 6.0}
        return ssh_result

    monkeypatch.setattr(bl.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(bl.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(bl, "udp_probe", fake_udp_probe)
    monkeypatch.setattr(bl, "_ssh_json", fake_ssh)
    return procs


class TestMeasureInterNode:
    def test_local_pair_uses_udp_probe(self, monkeypatch):
        procs = _patch_inter_node(monkeypatch)
        udp_calls = []

        async def recorder(host, port, samples, wait_s=1.0):
            udp_calls.append((host, port, samples, wait_s))
            return {"reachable": True, "count": samples, "p50_ms": 1.0,
                    "p95_ms": 2.0, "p99_ms": 3.0}

        monkeypatch.setattr(bl, "udp_probe", recorder)
        matrix = _drive(bl.measure_inter_node(TARGETS, 5, local_label="ASHBURN"))

        entry = matrix["ASHBURN<->PHX"]
        assert entry["reachable"] is True
        assert entry["probe_runner"] == "local"
        assert entry["method"] == "udp echo round trip"
        assert entry["count"] == 5
        # ASHBURN is local, so both of its pairs are probed from here.
        assert udp_calls == [
            ("10.0.0.12", bl.UDP_ECHO_PORT, 5, 1.0),
            ("10.0.0.13", bl.UDP_ECHO_PORT, 5, 1.0),
        ]
        assert matrix["ASHBURN<->USEAST_COLO"]["probe_runner"] == "local"
        assert matrix["PHX<->USEAST_COLO"]["probe_runner"] == TARGETS["PHX"]

    def test_peer_pair_uses_ssh_json_from_the_other_end(self, monkeypatch):
        _patch_inter_node(monkeypatch)
        ssh_calls = []

        async def recorder(argv_tail, timeout=600.0):
            ssh_calls.append(argv_tail)
            return {"reachable": True, "count": 3, "p50_ms": 4.0,
                    "p95_ms": 5.0, "p99_ms": 6.0}

        monkeypatch.setattr(bl, "_ssh_json", recorder)
        matrix = _drive(bl.measure_inter_node(TARGETS, 7,
                                             local_label="USEAST_COLO"))

        assert len(ssh_calls) == 1
        argv = ssh_calls[0]
        assert argv[:2] == ["ssh", TARGETS["ASHBURN"]]
        assert argv[2:6] == ["python3", "-", "--udp-probe", "--host"]
        assert argv[6:9] == ["10.0.0.12", "--port", str(bl.UDP_ECHO_PORT)]
        assert argv[9:] == ["--samples", "7"]
        assert matrix["ASHBURN<->PHX"]["probe_runner"] == TARGETS["ASHBURN"]

    def test_no_udp_replies_is_recorded_unreachable(self, monkeypatch):
        _patch_inter_node(monkeypatch, udp_result={"reachable": False,
                                                   "count": 0, "p50_ms": None,
                                                   "p95_ms": None,
                                                   "p99_ms": None})
        matrix = _drive(bl.measure_inter_node(TARGETS, 4,
                                             local_label="ASHBURN"))

        entry = matrix["ASHBURN<->PHX"]
        assert entry["reachable"] is False
        assert entry["reason"] == "no UDP echo replies"
        assert entry["count"] == 0
        assert entry["p50_ms"] is None and entry["p95_ms"] is None
        assert entry["p99_ms"] is None
        assert entry["probe_runner"] == "local"

    def test_ssh_error_text_is_not_forwarded(self, monkeypatch):
        # Pinned quirk: a failed ssh probe collapses to "no UDP echo replies"
        # and the ssh error string is dropped. A later reader must not mistake
        # this for a measured RTT.
        _patch_inter_node(monkeypatch, ssh_result={"error": "ssh: connect timed out",
                                                   "count": 0})
        matrix = _drive(bl.measure_inter_node(TARGETS, 3,
                                             local_label="USEAST_COLO"))
        entry = matrix["ASHBURN<->PHX"]
        assert entry["reachable"] is False
        assert entry["reason"] == "no UDP echo replies"
        assert "ssh" not in entry["reason"]

    def test_ssh_exception_is_recorded_with_type(self, monkeypatch):
        _patch_inter_node(monkeypatch)

        async def boom(argv_tail, timeout=600.0):
            raise RuntimeError("ssh: connection refused")

        monkeypatch.setattr(bl, "_ssh_json", boom)
        matrix = _drive(bl.measure_inter_node(TARGETS, 3,
                                             local_label="USEAST_COLO"))

        entry = matrix["ASHBURN<->PHX"]
        assert entry["reachable"] is False
        assert entry["reason"] == "RuntimeError: ssh: connection refused"
        assert entry["count"] == 0
        assert entry["p50_ms"] is None

    def test_echo_start_failure_is_recorded_unreachable(self, monkeypatch):
        _patch_inter_node(monkeypatch, fail_exec_for={"opc@10.0.0.11"})
        matrix = _drive(bl.measure_inter_node(TARGETS, 3,
                                             local_label="USEAST_COLO"))

        entry = matrix["ASHBURN<->PHX"]
        assert entry["reachable"] is False
        assert entry["reason"] == "RuntimeError: echo refused"
        assert entry["count"] == 0

    def test_single_label_produces_empty_matrix(self, monkeypatch):
        procs = _patch_inter_node(monkeypatch)
        matrix = _drive(bl.measure_inter_node({"ASHBURN": TARGETS["ASHBURN"]},
                                             3, local_label="ASHBURN"))
        assert matrix == {}
        assert procs == []

    @pytest.mark.xfail(
        strict=True,
        reason=("PRODUCTION GAP (measured): measure_inter_node keys "
                "echo_procs by the SSH target but tests membership by the "
                "node label, so it starts one echo server per PAIR (6 for "
                "3 targets) and leaks the overwritten ones. Contract is "
                "one echo per target, all killed. Repro: 3 targets -> "
                "6 create_subprocess_exec calls; fix is to key and check "
                "by the same value."))
    def test_echo_lifecycle_one_server_per_target_all_killed(self, monkeypatch):
        # Contract: one UDP echo server per target, reused across pairs, and
        # every started server killed on the way out. measure_inter_node keys
        # echo_procs by the SSH target but tests it by label, so it currently
        # spawns one echo per PAIR (6 for 3 targets) and leaks the overwritten
        # ones. This test pins the correct contract; the strict xfail records
        # the production gap without hiding the assertion.
        procs = _patch_inter_node(monkeypatch)
        matrix = _drive(bl.measure_inter_node(TARGETS, 3,
                                             local_label="USEAST_COLO"))
        assert len(procs) == 3, f"expected one echo per target, got {len(procs)}"
        assert all(p.killed for p in procs), "echo servers not all killed"
        assert len(matrix) == 3