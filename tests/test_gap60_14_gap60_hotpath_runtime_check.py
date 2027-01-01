#!/usr/bin/env python3
"""GAP60-14: scripts/hotpath_runtime_check.py audit (DRY only, pure/mocked fixtures).

The module is a read-only per-item runtime report: /proc/sys reads, module
imports, NTP offset parsing, socket option reads, a source-independent client
socket probe, and a table builder/renderer. Covered here:

  parse_offset      us/ms/s, sign, missing unit/no match -> None, first match
  check_import      injected importer: PASS w/ version, PASS 'imported', MISSING
  read_sysctl       patched Path: int parse, ValueError -> None, OSError -> None,
                    and a real nonexistent key -> None
  check_ntp         injected runner: PASS/FAIL at the 1ms limit (boundary),
                    pinned vs NOT pinned, OSError/timeout fallthrough to
                    timedatectl, both failing -> MISSING
  socket_options    (nodelay, quickack), quickack None on OSError
  probe_endpoint    stubbed socket.create_connection: dict shape + close
  probe_websocket   stubbed websockets.connect async CM: returns socket options
  probe_client_sockets  loopback bind/apply venue_net.SOCKET_OPTIONS/read-back,
                    incl. the None-on-failure shape
  build_rows        sysctl NA/MISSING/PASS/FAIL mapping, ntp row, client socket
                    rows, probe=False excludes live rows, probe=True adds them
                    (stubbed probes)
  print_rows        prints, counts FAIL+MISSING only (NA not counted)
  main              rc0 clean / rc1 with FAIL or MISSING, --probe passthrough,
                    PROPOSED block + summary line

No live network, no keys, no services: the only sockets are loopback in
probe_client_sockets, and probes are stubbed elsewhere.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")
import hotpath_runtime_check as hpr  # noqa: E402

NTP = hpr.NTP_SERVER
LIMIT = hpr.OFFSET_LIMIT_S  # 0.001 s


# ---------------------------------------------------------------- helpers
class _Proc:
    def __init__(self, stdout="", stderr=""):
        self.stdout = stdout
        self.stderr = stderr


def _runner(responses):
    """Fake subprocess.run: keyed by argv[0]; value or exception."""
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        r = responses.get(argv[0])
        if isinstance(r, BaseException):
            raise r
        return r

    run.calls = calls
    return run


class _FakeSock:
    def __init__(self, opts, fail=()):
        self._opts = opts
        self._fail = set(fail)
        self.closed = False

    def getsockopt(self, level, optname):
        if optname in self._fail:
            raise OSError("getsockopt failed")
        return self._opts.get(optname, 0)

    def close(self):
        self.closed = True


def _sock(nodelay=1, quickack=1, fail_quickack=False):
    opts = {socket.TCP_NODELAY: nodelay}
    fail = set()
    if hasattr(socket, "TCP_QUICKACK"):
        opts[socket.TCP_QUICKACK] = quickack
        if fail_quickack:
            fail.add(socket.TCP_QUICKACK)
    return _FakeSock(opts, fail)


class _FakeSocketMod:
    """Stand-in for the socket module: create_connection + the TCP constants."""

    def __init__(self, sock):
        self._sock = sock
        self.IPPROTO_TCP = socket.IPPROTO_TCP
        self.TCP_NODELAY = socket.TCP_NODELAY
        if hasattr(socket, "TCP_QUICKACK"):
            self.TCP_QUICKACK = socket.TCP_QUICKACK

    def create_connection(self, addr, timeout=None):
        self.addr = addr
        self.timeout = timeout
        return self._sock


class _FakeWS:
    def __init__(self, sock):
        self.transport = types.SimpleNamespace(
            get_extra_info=lambda _name: sock)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeWebsockets:
    def __init__(self, sock):
        self._sock = sock
        self.last = {}

    def connect(self, url, open_timeout=None):
        self.last = {"url": url, "open_timeout": open_timeout}
        return _FakeWS(self._sock)


# ---------------------------------------------------------------- parse_offset
class TestParseOffset:
    def test_microseconds_negative(self):
        assert hpr.parse_offset("Offset: -22us") == pytest.approx(-22e-6)

    def test_milliseconds_positive(self):
        assert hpr.parse_offset("Offset: +1.5ms") == pytest.approx(1.5e-3)

    def test_seconds(self):
        assert hpr.parse_offset("Offset: 2s") == 2.0

    def test_zero(self):
        assert hpr.parse_offset("Offset: 0us") == 0.0

    def test_parses_first_of_multiple_lines(self):
        text = "Offset: -5us\nOffset: +9ms\n"
        assert hpr.parse_offset(text) == pytest.approx(-5e-6)

    def test_no_offset_line(self):
        assert hpr.parse_offset("System time slow by 1s") is None

    def test_number_without_unit(self):
        assert hpr.parse_offset("Offset: 5") is None

    def test_offset_with_surrounding_text(self):
        assert hpr.parse_offset("chronyc OK\nOffset: -22us\n...") == -22e-6


# ---------------------------------------------------------------- check_import
class TestCheckImport:
    def test_pass_with_version(self):
        mod = types.SimpleNamespace(__version__="9.9")
        assert hpr.check_import("fake", lambda _n: mod) == ("PASS", "9.9")

    def test_pass_imported_without_version(self):
        assert hpr.check_import("fake", lambda _n: object()) == ("PASS", "imported")

    def test_missing_on_exception(self):
        def boom(_n):
            raise ImportError("no such module")

        verdict, detail = hpr.check_import("fake", boom)
        assert verdict == "MISSING"
        assert detail.startswith("ImportError:")
        assert "no such module" in detail


# ---------------------------------------------------------------- read_sysctl
class TestReadSysctl:
    def test_nonexistent_real_key_returns_none(self):
        # host-independent: this key cannot exist
        assert hpr.read_sysctl("net.ipv4.a_key_that_does_not_exist_zzz") is None

    def test_int_value_via_patched_path(self, monkeypatch):
        class P:
            def __init__(self, *parts):
                self.parts = parts

            def read_text(self):
                return "4194304\n"

        monkeypatch.setattr(hpr, "Path", P)
        assert hpr.read_sysctl("net.core.rmem_max") == 4194304

    def test_non_int_returns_none(self, monkeypatch):
        class P:
            def __init__(self, *parts):
                pass

            def read_text(self):
                return "not-an-int"

        monkeypatch.setattr(hpr, "Path", P)
        assert hpr.read_sysctl("net.core.rmem_max") is None

    def test_oserror_returns_none(self, monkeypatch):
        class P:
            def __init__(self, *parts):
                pass

            def read_text(self):
                raise OSError("permission denied")

        monkeypatch.setattr(hpr, "Path", P)
        assert hpr.read_sysctl("net.core.rmem_max") is None


# ---------------------------------------------------------------- check_ntp
class TestCheckNtp:
    def test_pass_pinned_within_limit(self):
        runner = _runner({"chronyc": _Proc(
            stdout=f"Reference ID: {NTP}\nOffset: -22us\n")})
        verdict, detail = hpr.check_ntp(runner)
        assert verdict == "PASS"
        assert "pinned" in detail
        assert "-22us" in detail

    def test_fail_beyond_limit(self):
        runner = _runner({"chronyc": _Proc(stdout="Offset: 5ms\n")})
        verdict, _ = hpr.check_ntp(runner)
        assert verdict == "FAIL"

    def test_boundary_exactly_one_ms_fails(self):
        runner = _runner({"chronyc": _Proc(stdout="Offset: 1ms\n")})
        assert hpr.check_ntp(runner)[0] == "FAIL"

    def test_boundary_just_under_one_ms_passes(self):
        runner = _runner({"chronyc": _Proc(stdout="Offset: 0.999ms\n")})
        assert hpr.check_ntp(runner)[0] == "PASS"

    def test_not_pinned_reported(self):
        runner = _runner({"chronyc": _Proc(stdout="Offset: -22us\n")})
        verdict, detail = hpr.check_ntp(runner)
        assert verdict == "PASS"
        assert "NOT pinned" in detail

    def test_falls_through_on_oserror(self):
        runner = _runner({
            "chronyc": OSError("not found"),
            "timedatectl": _Proc(stdout="Offset: 0us\n"),
        })
        verdict, detail = hpr.check_ntp(runner)
        assert verdict == "PASS"
        assert runner.calls == [["chronyc", "tracking"],
                               ["timedatectl", "timesync-status"]]

    def test_falls_through_on_timeout(self):
        runner = _runner({
            "chronyc": subprocess.TimeoutExpired("chronyc", 10),
            "timedatectl": _Proc(stdout="Offset: 0us\n"),
        })
        assert hpr.check_ntp(runner)[0] == "PASS"

    def test_falls_through_when_chronyc_has_no_offset(self):
        runner = _runner({
            "chronyc": _Proc(stdout="Status: Chuck\n"),  # no Offset: line
            "timedatectl": _Proc(stdout="Offset: 300us\n"),
        })
        assert hpr.check_ntp(runner)[0] == "PASS"

    def test_both_missing(self):
        runner = _runner({"chronyc": OSError("x"),
                         "timedatectl": OSError("y")})
        verdict, detail = hpr.check_ntp(runner)
        assert verdict == "MISSING"
        assert detail == "no chronyc and no timedatectl sync status"


# ---------------------------------------------------------------- socket_options
class TestSocketOptions:
    def test_both_enabled(self):
        assert hpr.socket_options(_sock(nodelay=1, quickack=1)) == (True, True)

    def test_quickack_disabled(self):
        assert hpr.socket_options(_sock(nodelay=1, quickack=0)) == (True, False)

    def test_quickack_oserror_is_none(self):
        assert hpr.socket_options(_sock(fail_quickack=True)) == (True, None)

    def test_nodelay_disabled(self):
        assert hpr.socket_options(_sock(nodelay=0)) == (False, True)


# ---------------------------------------------------------------- probe_endpoint
class TestProbeEndpoint:
    def test_returns_dict_and_closes(self, monkeypatch):
        sock = _sock(nodelay=1, quickack=1)
        fake_sock_mod = _FakeSocketMod(sock)
        monkeypatch.setattr(hpr, "socket", fake_sock_mod)
        out = hpr.probe_endpoint("example.test", 443, timeout=1.5)
        assert out == {"host": "example.test", "port": 443,
                       "nodelay": True, "quickack": True}
        assert fake_sock_mod.addr == ("example.test", 443)
        assert fake_sock_mod.timeout == 1.5
        assert sock.closed is True


# ---------------------------------------------------------------- probe_websocket
class TestProbeWebsocket:
    def test_returns_socket_options(self, monkeypatch):
        sock = _sock(nodelay=1, quickack=1)
        fake_ws = _FakeWebsockets(sock)
        monkeypatch.setitem(sys.modules, "websockets", fake_ws)
        assert hpr.probe_websocket("wss://example.test/ws", timeout=3.0) == (True, True)
        assert fake_ws.last == {"url": "wss://example.test/ws",
                                "open_timeout": 3.0}

    def test_propagates_failure(self, monkeypatch):
        class Boom:
            def connect(self, *a, **k):
                raise OSError("handshake refused")

        monkeypatch.setitem(sys.modules, "websockets", Boom)
        with pytest.raises(OSError):
            hpr.probe_websocket("wss://example.test/ws")


# ---------------------------------------------------------------- probe_client_sockets
class TestProbeClientSockets:
    def test_applies_venue_net_options_on_loopback(self, monkeypatch):
        import venue_net

        options = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
        if hasattr(socket, "TCP_QUICKACK"):
            options.append((socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1))
        monkeypatch.setattr(venue_net, "SOCKET_OPTIONS", options)

        out = hpr.probe_client_sockets("kalshi_client.py")
        assert out["file"] == "kalshi_client.py"
        assert out["nodelay"] is True
        expected_quickack = True if hasattr(socket, "TCP_QUICKACK") else None
        assert out["quickack"] == expected_quickack

    def test_none_on_import_failure(self, monkeypatch):
        # a repo whose venue_net cannot be imported yields the MISSING shape
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *a, **k):
            if name == "venue_net":
                raise ImportError("blocked")
            return real_import(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        out = hpr.probe_client_sockets("x.py")
        assert out == {"file": "x.py", "nodelay": None, "quickack": None}


# ---------------------------------------------------------------- build_rows
class TestBuildRows:
    def _patch(self, monkeypatch, *, sysctls, ntp=("PASS", "ntp ok"),
               client=None, imports=None):
        imports = imports or {"uvloop": ("PASS", "uvloop x"),
                             "orjson": ("PASS", "orjson x")}
        client = client or {"nodelay": True, "quickack": True}

        monkeypatch.setattr(hpr, "check_import",
                            lambda name: imports.get(name, ("MISSING", "no")))
        monkeypatch.setattr(hpr, "read_sysctl",
                            lambda key: sysctls.get(key))
        monkeypatch.setattr(hpr, "check_ntp", lambda: ntp)
        monkeypatch.setattr(hpr, "probe_client_sockets",
                            lambda name: client)

    def test_sysctl_na_missing_pass_fail(self, monkeypatch):
        sysctls = {
            "net.ipv4.tcp_low_latency": 1,
            "net.ipv4.tcp_nodelay": None,      # want None -> NA regardless
            "net.core.rmem_max": 4194304,       # exact -> PASS
            "net.core.wmem_max": 1024,          # wrong -> FAIL
            "net.ipv4.tcp_fastopen": None,      # absent -> MISSING
            "net.core.busy_poll": 50,
            "net.core.busy_read": 50,
        }
        self._patch(monkeypatch, sysctls=sysctls)
        rows = dict((item, (verdict, detail)) for item, verdict, detail in hpr.build_rows())
        assert rows["sysctl net.ipv4.tcp_nodelay"][0] == "NA"
        assert rows["sysctl net.ipv4.tcp_low_latency"][0] == "PASS"
        assert rows["sysctl net.core.rmem_max"][0] == "PASS"
        assert rows["sysctl net.core.wmem_max"][0] == "FAIL"
        assert "want 4194304" in rows["sysctl net.core.wmem_max"][1]
        assert rows["sysctl net.ipv4.tcp_fastopen"][0] == "MISSING"

    def test_ntp_and_client_rows(self, monkeypatch):
        self._patch(monkeypatch, sysctls={}, ntp=("FAIL", "ntp bad"),
                    client={"nodelay": False, "quickack": None})
        rows = dict((item, (verdict, detail)) for item, verdict, detail in hpr.build_rows())
        assert rows[f"ntp offset vs {NTP}"][0] == "FAIL"
        assert rows["socket opts in kalshi_client.py"][0] == "FAIL"
        assert rows["socket opts in binance_us_client.py"][0] == "FAIL"
        assert rows["socket opts in polymarket_us_client.py"][0] == "FAIL"

    def test_client_missing_when_probe_unavailable(self, monkeypatch):
        self._patch(monkeypatch, sysctls={}, client={"nodelay": None, "quickack": None})
        rows = dict((item, (verdict, detail)) for item, verdict, detail in hpr.build_rows())
        assert rows["socket opts in kalshi_client.py"][0] == "MISSING"

    def test_probe_false_excludes_live_rows(self, monkeypatch):
        self._patch(monkeypatch, sysctls={})
        rows = hpr.build_rows(probe=False)
        assert not any(r[0].startswith("live socket") for r in rows)
        assert len(rows) == 2 + len(hpr.SYSCTL_TARGETS) + 1 + len(hpr.CLIENT_SOURCES)

    def test_probe_true_adds_live_rows(self, monkeypatch):
        self._patch(monkeypatch, sysctls={})
        monkeypatch.setattr(hpr, "probe_endpoint",
                            lambda host, port, timeout=2.0: {"nodelay": True,
                                                            "quickack": True})
        monkeypatch.setattr(hpr, "probe_websocket",
                            lambda url, timeout=5.0: (True, True))
        rows = hpr.build_rows(probe=True)
        live = [r for r in rows if r[0].startswith("live socket")]
        assert len(live) == len(hpr.PROBE_ENDPOINTS) + len(hpr.WS_PROBE)
        assert all(r[1] == "PASS" for r in live)

    def test_probe_endpoint_oserror_is_info(self, monkeypatch):
        self._patch(monkeypatch, sysctls={})

        def boom(host, port, timeout=2.0):
            raise OSError("connection refused")

        monkeypatch.setattr(hpr, "probe_endpoint", boom)
        rows = hpr.build_rows(probe=True)
        rest = [r for r in rows if r[0].startswith("live socket")
                and "(REST default path)" in r[0]]
        assert len(rest) == len(hpr.PROBE_ENDPOINTS)
        assert all(r[1] == "INFO" for r in rest)

    def test_probe_websocket_failure_is_info(self, monkeypatch):
        self._patch(monkeypatch, sysctls={})
        monkeypatch.setattr(hpr, "probe_endpoint",
                            lambda host, port, timeout=2.0: {"nodelay": True,
                                                            "quickack": True})

        def boom(url, timeout=5.0):
            raise RuntimeError("ws down")

        monkeypatch.setattr(hpr, "probe_websocket", boom)
        rows = hpr.build_rows(probe=True)
        ws = [r for r in rows if r[0].startswith("live socket")
              and "(websockets path)" in r[0]]
        assert len(ws) == len(hpr.WS_PROBE)
        assert all(r[1] == "INFO" for r in ws)

    def test_probe_websocket_partial_fails(self, monkeypatch):
        self._patch(monkeypatch, sysctls={})
        monkeypatch.setattr(hpr, "probe_endpoint",
                            lambda host, port, timeout=2.0: {"nodelay": True,
                                                            "quickack": True})
        monkeypatch.setattr(hpr, "probe_websocket",
                            lambda url, timeout=5.0: (True, False))
        rows = hpr.build_rows(probe=True)
        ws = [r for r in rows if r[0].startswith("live socket")
              and "(websockets path)" in r[0]]
        assert all(r[1] == "FAIL" for r in ws)


# ---------------------------------------------------------------- print_rows
class TestPrintRows:
    def test_counts_fail_and_missing_only(self, capsys):
        rows = [("item-a", "PASS", "d"),
                ("item-bb", "FAIL", "d"),
                ("item-ccc", "MISSING", "d"),
                ("item-dddd", "NA", "d"),
                ("item-eeeee", "INFO", "d")]
        bad = hpr.print_rows(rows)
        assert bad == 2
        out = capsys.readouterr().out
        assert "item-a" in out and "PASS" in out
        assert "FAIL" in out and "MISSING" in out
        assert "NA" in out and "INFO" in out

    def test_zero_bad_for_clean_rows(self, capsys):
        assert hpr.print_rows([("x", "PASS", "d"), ("y", "NA", "d")]) == 0
        capsys.readouterr()


# ---------------------------------------------------------------- main
class TestMain:
    def _rows(self, *verdicts):
        return [(f"item-{i}", v, "d") for i, v in enumerate(verdicts)]

    def test_rc0_clean(self, monkeypatch, capsys):
        monkeypatch.setattr(hpr, "build_rows", lambda probe=False: self._rows("PASS", "NA"))
        assert hpr.main([]) == 0
        out = capsys.readouterr().out
        assert "PROPOSED" in out
        assert "read-only complete: 2 rows, 0 FAIL/MISSING" in out

    def test_rc1_on_fail(self, monkeypatch, capsys):
        monkeypatch.setattr(hpr, "build_rows", lambda probe=False: self._rows("PASS", "FAIL"))
        assert hpr.main([]) == 1
        assert "1 FAIL/MISSING" in capsys.readouterr().out

    def test_rc1_on_missing(self, monkeypatch, capsys):
        monkeypatch.setattr(hpr, "build_rows", lambda probe=False: self._rows("MISSING"))
        assert hpr.main([]) == 1
        assert "1 FAIL/MISSING" in capsys.readouterr().out

    def test_probe_flag_passthrough(self, monkeypatch):
        seen = {}

        def fake_build(probe=False):
            seen["probe"] = probe
            return [("x", "PASS", "d")]

        monkeypatch.setattr(hpr, "build_rows", fake_build)
        assert hpr.main(["--probe"]) == 0
        assert seen["probe"] is True

    def test_default_no_probe(self, monkeypatch):
        seen = {}

        def fake_build(probe=False):
            seen["probe"] = probe
            return [("x", "PASS", "d")]

        monkeypatch.setattr(hpr, "build_rows", fake_build)
        assert hpr.main([]) == 0
        assert seen["probe"] is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])