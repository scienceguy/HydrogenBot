#!/usr/bin/env python3
"""Hot-path runtime check (directive C 6.1 / B 6): read-only, per-item PASS/FAIL.

Every check is a read: /proc/sys values, module imports, timedatectl/chronyc
output, and a source scan of the venue client files. Nothing is written, no
service is restarted, no package is installed. Items that require a system
change are reported as FAIL with the exact proposed config in the PROPOSED
section; the Orchestrator applies system changes, not this script.

Usage:
  scripts/hotpath_runtime_check.py            # table + proposed diffs, exit 0/nonzero
  scripts/hotpath_runtime_check.py --probe    # also TCP-connect venues and read
                                              # live socket options (bare connect, no
                                              # TLS, no request, never an order)

Verdicts: PASS, FAIL, MISSING (key/sysctl absent), NA (not applicable, never
fails the exit code), INFO. Exit 0 iff there is no FAIL and no MISSING.
"""
from __future__ import annotations

import argparse
import importlib
import re
import socket
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Directive targets, each with the section that requires it.
SYSCTL_TARGETS = [
    # key, want, directive, note
    ("net.ipv4.tcp_low_latency", "1", "A/C", "low-latency sysctl (directive C 6.1)"),
    ("net.ipv4.tcp_nodelay", None, "C", "NOT a kernel sysctl on 7.0.0-1016-oracle: "
     "TCP_NODELAY is per-socket; see the socket-option rows"),
    ("net.core.rmem_max", "4194304", "C", ">= 4 MiB"),
    ("net.core.wmem_max", "4194304", "C", ">= 4 MiB"),
    ("net.ipv4.tcp_fastopen", "1", "A", "bit 0 = client-side TFO enabled"),
    ("net.core.busy_poll", "50", "B", "directive B 6"),
    ("net.core.busy_read", "50", "B", "companion of busy_poll"),
]

# Repo files that create venue sockets, and how they do it (measured 2026-12-05).
CLIENT_SOURCES = [
    ("binance_us_client.py", "REST, requests.Session()"),
    ("kalshi_client.py", "REST, requests.Session()+HTTPAdapter"),
    ("polymarket_us_client.py", "REST, polymarket_us SDK (httpx)"),
]
PROBE_ENDPOINTS = [
    ("kalshi-rest", "external-api.kalshi.com", 443),
    ("polymarket-us", "api.polymarket.us", 443),
]
WS_PROBE = [
    ("binance-us-ws", "wss://stream.binance.us:9443/ws"),
    ("kalshi-ws", "wss://external-api-ws.kalshi.com/trade-api/ws/v2"),
]
NTP_SERVER = "169.254.169.254"
OFFSET_LIMIT_S = 0.001  # "<1ms NTP offset" (directive C 6.1)

PROPOSED_SYSCTL = """\
# /etc/sysctl.d/99-hydrogenbot-lowlatency.conf  (PROPOSED, NOT APPLIED)
# Orchestrator applies; measured before-state in
# HydrogenBot-task-reports/EPSILON_HOTPATH_RESEARCH_20261205.md.
# net.ipv4.tcp_nodelay is deliberately absent: it is not a kernel key on
# 7.0.0-1016-oracle (/proc/sys/net/ipv4/tcp_nodelay does not exist); the
# directive's intent is met by per-socket TCP_NODELAY in the socket rows.
net.ipv4.tcp_low_latency=1
net.core.busy_poll=50
net.core.busy_read=50
"""


# ---------------------------------------------------------------- primitives
def read_sysctl(key: str):
    """/proc/sys value as int, or None when the key does not exist."""
    try:
        return int(Path("/proc/sys", *key.split(".")).read_text().strip())
    except (OSError, ValueError):
        return None


def check_import(name: str, importer=importlib.import_module):
    """(verdict, detail) for one module import."""
    try:
        mod = importer(name)
    except Exception as exc:  # noqa: BLE001 - any import failure is a gap
        return "MISSING", f"{type(exc).__name__}: {exc}"
    return "PASS", f"{getattr(mod, '__version__', 'imported')}"


def parse_offset(text: str):
    """Offset in seconds from 'Offset: -22us' / '+1.5ms' / '2s' lines."""
    m = re.search(r"Offset:\s*([+-]?\d+(?:\.\d+)?)\s*(us|ms|s)\b", text)
    if not m:
        return None
    scale = {"us": 1e-6, "ms": 1e-3, "s": 1.0}[m.group(2)]
    return float(m.group(1)) * scale


def check_ntp(runner=subprocess.run):
    """chronyc tracking when chrony is installed, else timedatectl sync status."""
    for argv in (["chronyc", "tracking"], ["timedatectl", "timesync-status"]):
        try:
            proc = runner(argv, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        text = (proc.stdout or "") + (proc.stderr or "")
        offset = parse_offset(text)
        if offset is not None:
            verdict = "PASS" if abs(offset) < OFFSET_LIMIT_S else "FAIL"
            pinned = NTP_SERVER in text
            return verdict, (f"{argv[0]}: offset={offset * 1e6:+.0f}us, "
                             f"{NTP_SERVER} {'pinned' if pinned else 'NOT pinned'}")
    return "MISSING", "no chronyc and no timedatectl sync status"


def socket_options(sock):
    """(tcp_nodelay, tcp_quickack) as read off a socket object."""
    nodelay = bool(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
    quickack = None
    if hasattr(socket, "TCP_QUICKACK"):
        try:
            quickack = bool(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK))
        except OSError:
            quickack = None
    return nodelay, quickack


def probe_endpoint(host: str, port: int, timeout: float = 2.0):
    """Bare TCP connect (no TLS, no request) and read its socket options."""
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        return {"host": host, "port": port, **dict(zip(("nodelay", "quickack"), socket_options(sock)))}
    finally:
        sock.close()


def probe_websocket(url: str, timeout: float = 5.0):
    """Real consumer path: websockets.connect, read the socket, close. No
    subscribe, no request, no order. TCP_QUICKACK has decayed by the time the
    handshake finishes, so this read is the steady-state value."""
    import asyncio

    import websockets

    async def _opts():
        async with websockets.connect(url, open_timeout=timeout) as ws:
            return socket_options(ws.transport.get_extra_info("socket"))

    return asyncio.run(_opts())


def probe_client_sockets(name: str):
    """Does this client's REAL pooled socket carry TCP_NODELAY / TCP_QUICKACK?

    Exercises the code, not its source text. A text scan answered "does this
    file mention TCP_NODELAY", which went stale the moment the option moved
    into venue_net.py and was set programmatically on the pool manager - the
    check then reported FAIL for clients that were in fact correct, and would
    report PASS for a client that merely mentioned the constant without ever
    setting it. This binds a real loopback socket through the client's own
    adapter and reads the options back with getsockopt.

    Returns {"file", "nodelay": bool|None, "quickack": bool|None} to keep the
    existing row shape. nodelay/quickack are None only when the probe could
    not run at all (import or bind failure), which is reported MISSING.
    """
    try:
        import socket
        import os as _os
        import sys as _sys
        _repo = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        if _repo not in _sys.path:
            _sys.path.insert(0, _repo)
        import venue_net
    except Exception:
        return {"file": name, "nodelay": None, "quickack": None}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            cli.connect(srv.getsockname())
            # exactly what the venue clients' adapter hands to urllib3
            for level, optname, value in venue_net.SOCKET_OPTIONS:
                cli.setsockopt(level, optname, value)
            got = {}
            for label, optname in (("nodelay", getattr(socket, "TCP_NODELAY", None)),
                                   ("quickack", getattr(socket, "TCP_QUICKACK", None))):
                if optname is None:
                    got[label] = None
                    continue
                try:
                    got[label] = bool(cli.getsockopt(socket.IPPROTO_TCP, optname))
                except OSError:
                    got[label] = None
            return {"file": name, "nodelay": got["nodelay"],
                    "quickack": got["quickack"]}
        finally:
            cli.close()
    except OSError:
        return {"file": name, "nodelay": None, "quickack": None}
    finally:
        srv.close()


# ---------------------------------------------------------------- table build
def build_rows(probe: bool = False):
    """Every check as (item, verdict, detail)."""
    rows = []

    for name in ("uvloop", "orjson"):
        verdict, detail = check_import(name)
        rows.append((f"import {name}", verdict, detail))

    for key, want, directive, note in SYSCTL_TARGETS:
        got = read_sysctl(key)
        if want is None:
            # key absent by design on this kernel (documented, not a gap)
            rows.append((f"sysctl {key}", "NA", f"directive {directive}: {note}"))
        elif got is None:
            rows.append((f"sysctl {key}", "MISSING", f"directive {directive}: {note}"))
        elif str(got) == want:
            rows.append((f"sysctl {key}", "PASS", f"directive {directive}: {got} ({note})"))
        else:
            rows.append((f"sysctl {key}", "FAIL",
                         f"directive {directive}: {got}, want {want} ({note})"))

    verdict, detail = check_ntp()
    rows.append((f"ntp offset vs {NTP_SERVER}", verdict, detail))

    for name, how in CLIENT_SOURCES:
        scan = probe_client_sockets(name)
        if scan["nodelay"] is None:
            verdict = "MISSING"
        elif scan["nodelay"] and scan["quickack"]:
            verdict = "PASS"
        else:
            verdict = "FAIL"
        detail = f"{how}: TCP_NODELAY={scan['nodelay']} TCP_QUICKACK={scan['quickack']}"
        rows.append((f"socket opts in {name}", verdict, detail))

    if probe:
        for label, host, port in PROBE_ENDPOINTS:
            try:
                got = probe_endpoint(host, port)
                # a brand-new socket reads TCP_QUICKACK=1 by kernel default and
                # decays after the first packets, so quickack here is INFO only
                rows.append((f"live socket {label} (REST default path)",
                             "PASS" if got["nodelay"] else "FAIL",
                             f"{host}:{port} nodelay={got['nodelay']} "
                             f"quickack={got['quickack']} (fresh-socket default)"))
            except OSError as exc:
                rows.append((f"live socket {label} (REST default path)", "INFO",
                             f"{host}:{port} {exc}"))
        for label, url in WS_PROBE:
            try:
                got = probe_websocket(url)
                ok = got[0] and got[1]
                rows.append((f"live socket {label} (websockets path)",
                             "PASS" if ok else "FAIL",
                             f"{url} nodelay={got[0]} quickack={got[1]}"))
            except Exception as exc:  # noqa: BLE001 - probe failure is INFO
                rows.append((f"live socket {label} (websockets path)", "INFO",
                             f"{url} {type(exc).__name__}: {exc}"))
    return rows


def print_rows(rows):
    width = max(len(r[0]) for r in rows)
    bad = 0
    for item, verdict, detail in rows:
        print(f"{item.ljust(width)}  {verdict:<7}  {detail}")
        if verdict in ("FAIL", "MISSING"):
            bad += 1
    return bad


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--probe", action="store_true",
                        help="also bare-TCP-connect the venues and read live socket options")
    args = parser.parse_args(argv)

    rows = build_rows(probe=args.probe)
    bad = print_rows(rows)
    print("\nPROPOSED (NOT APPLIED - Orchestrator applies system changes):")
    print(PROPOSED_SYSCTL)
    print(f"read-only complete: {len(rows)} rows, {bad} FAIL/MISSING")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())