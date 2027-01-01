#!/usr/bin/env python3
"""GAP65-03: scripts/job_bridge.py - make_server, the public symbol no test
referenced yet.

Contract (from the module source):

make_server(port: int = PORT) -> ThreadingHTTPServer
- Returns a ThreadingHTTPServer (not a plain HTTPServer) bound to (HOST,
  int(port)) with _Handler as the request handler class.
- port is coerced with int(), so a numeric string works; 0 means an
  ephemeral port chosen by the OS.
- Default argument is the module PORT constant (18712, the authoritative
  bridge port); it is evaluated once at definition time.
- The returned server inherits HTTPServer's IPv4 socket, allow_reuse_address
  and ThreadingMixIn's daemon_threads (so it can be closed/restarted without
  lingering non-daemon threads).
- server_close() releases the listening socket.

Fixtures: make_server binds and closes its own socket - the only I/O in this
file. No serve_forever, no HTTP requests, no external network, no keys, no
jobs: the bridge is never asked to run a route.

DRY-only: no production edits, no live services.
"""

from __future__ import annotations

import inspect
import os
import socket
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import job_bridge  # noqa: E402


def _free_port() -> int:
    """Reserve an ephemeral port by binding and closing it (small race, test-only)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((job_bridge.HOST, 0))
        return sock.getsockname()[1]


@pytest.fixture
def server():
    srv = job_bridge.make_server(0)
    try:
        yield srv
    finally:
        srv.server_close()


# ---------------------------------------------------------------------------
# construction / binding
# ---------------------------------------------------------------------------


class TestMakeServerConstruction:
    def test_returns_threading_http_server(self, server):
        assert isinstance(server, ThreadingHTTPServer)

    def test_binds_loopback_host_and_ephemeral_port(self, server):
        host, port = server.server_address
        assert host == job_bridge.HOST == "127.0.0.1"
        assert isinstance(port, int)
        assert port > 0

    def test_explicit_port_is_bound(self):
        port = _free_port()
        srv = job_bridge.make_server(port)
        try:
            assert srv.server_address == (job_bridge.HOST, port)
        finally:
            srv.server_close()

    def test_string_port_is_coerced(self):
        srv = job_bridge.make_server("0")
        try:
            assert isinstance(srv.server_address[1], int)
            assert srv.server_address[1] > 0
        finally:
            srv.server_close()

    def test_request_handler_class_is_handler(self, server):
        assert server.RequestHandlerClass is job_bridge._Handler

    def test_default_argument_is_the_module_port_constant(self):
        default = inspect.signature(job_bridge.make_server).parameters[
            "port"].default
        assert default == job_bridge.PORT
        if "SUPERBOT_JOB_BRIDGE_PORT" not in os.environ:
            assert job_bridge.PORT == 18712  # the authoritative deployed port

    def test_ipv4_and_reuse_address(self, server):
        assert server.address_family == socket.AF_INET
        # HTTPServer sets allow_reuse_address = 1 (an int truthy flag), not True
        assert server.allow_reuse_address == 1

    def test_daemon_threads(self, server):
        assert server.daemon_threads is True

    def test_two_ephemeral_binds_get_distinct_ports(self):
        first = job_bridge.make_server(0)
        second = job_bridge.make_server(0)
        try:
            assert first.server_address[1] != second.server_address[1]
        finally:
            first.server_close()
            second.server_close()

    def test_server_close_releases_the_port(self):
        srv = job_bridge.make_server(0)
        port = srv.server_address[1]
        srv.server_close()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            # If the close did not release the listening socket this bind fails
            probe.bind((job_bridge.HOST, port))
            assert probe.getsockname()[1] == port

    def test_routes_and_semaphores_unaffected(self, server):
        assert sorted(job_bridge.ROUTES) == sorted({
            "command", "coordinate", "backtest", "collect"})
        assert set(job_bridge._route_semaphores) == set(job_bridge.ROUTES)
        assert set(job_bridge._route_locks) == set(job_bridge.ROUTES)


# ---------------------------------------------------------------------------
# port boundaries
# ---------------------------------------------------------------------------


class TestMakeServerPortErrors:
    def test_non_numeric_port_raises_value_error(self):
        with pytest.raises(ValueError):
            job_bridge.make_server("not-a-port")

    @pytest.mark.parametrize("bad_port", [-1, 70000])
    def test_out_of_range_port_raises_overflow_error(self, bad_port):
        # int() accepts any integer, but socket.bind requires 0-65535
        with pytest.raises(OverflowError):
            job_bridge.make_server(bad_port)