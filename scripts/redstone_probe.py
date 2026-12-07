#!/usr/bin/env python3
"""RedStone endpoint reachability probe (read-only, no credentials printed).

Reports, for every configured (or defaulted) RedStone endpoint:
  * DNS: does the host resolve, and to what addresses
  * TCP: connect time in ms
  * TLS: handshake ok / fail, and the failure reason
  * verdict: usable / degraded(dns) / degraded(tcp) / degraded(tls) / not set

Usage:
    python3 scripts/redstone_probe.py [--json] [--host HOST ...]

Endpoints come from the same env vars redstone_feed.py reads, so this probe
measures exactly what the feed client would use. When no env var is set the
documented hosts are probed with a clear "DEFAULT (no env configured)" label;
no URL is hardcoded into the feed client itself.

Nothing here authenticates, sends an API key, or prints a key value: the probe
only reports the masked key length per endpoint.
"""

import argparse
import json
import os
import socket
import ssl
import sys
import time

try:
    import redstone_feed
except ImportError:  # run from a checkout root
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import redstone_feed

TCP_TIMEOUT_SEC = 5.0
# Documented hosts, probed only when the operator set no env config.
DEFAULT_TARGETS = [
    ("public-rest (classic)", "https://api.redstone.finance/prices", ""),
    ("authenticated-gateway", "https://api.gateway.redstone.finance/prices", ""),
    ("live-ws (classic)", "wss://gateway.redstone.finance/ws", ""),
]


def _split_url(url: str):
    """(scheme, host, port, path) from an http(s)/ws(s) URL."""
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    scheme, rest = url.split("://", 1)
    hostport, _, path = rest.partition("/")
    path = "/" + path if path else ""
    if scheme.startswith("ws"):
        port = 443
    else:
        port = 443
    if ":" in hostport:
        host, _, raw_port = hostport.partition(":")
        try:
            port = int(raw_port)
        except ValueError:
            port = 443
    else:
        host = hostport
    return scheme, host, port, path


def dns_report(host: str) -> dict:
    """Resolve the host; report every address, or the failure reason."""
    started = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        return {"resolves": False, "addresses": [],
                "error": f"DNS: {exc}", "dns_ms": round(
                    (time.monotonic() - started) * 1000.0, 1)}
    addresses = sorted({info[4][0] for info in infos})
    return {"resolves": True, "addresses": addresses, "error": "",
            "dns_ms": round((time.monotonic() - started) * 1000.0, 1)}


def tls_report(host: str, port: int) -> dict:
    """TCP connect + TLS handshake, with millisecond timings."""
    out = {"tcp_ok": False, "tcp_ms": None, "tls_ok": False, "tls_error": ""}
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=TCP_TIMEOUT_SEC) as sock:
            out["tcp_ok"] = True
            out["tcp_ms"] = round((time.monotonic() - started) * 1000.0, 1)
            tls_started = time.monotonic()
            context = ssl.create_default_context()
            try:
                with context.wrap_socket(sock, server_hostname=host) as tls:
                    out["tls_ok"] = True
                    out["tls_ms"] = round(
                        (time.monotonic() - tls_started) * 1000.0, 1)
                    out["tls_cipher"] = tls.cipher()[0] if tls.cipher() else ""
            except Exception as exc:
                out["tls_error"] = f"{type(exc).__name__}: {exc}"
                out["tls_ms"] = round(
                    (time.monotonic() - tls_started) * 1000.0, 1)
    except Exception as exc:
        out["tcp_error"] = f"{type(exc).__name__}: {exc}"
        out["tcp_ms"] = round((time.monotonic() - started) * 1000.0, 1)
    return out


def verdict(dns: dict, tls: dict) -> str:
    if not dns["resolves"]:
        return "DEGRADED (dns: " + dns["error"] + ")"
    if not tls.get("tcp_ok"):
        return "DEGRADED (tcp: " + tls.get("tcp_error", "connect failed") + ")"
    if not tls.get("tls_ok"):
        return "DEGRADED (tls: " + tls["tls_error"] + ")"
    return "USABLE"


def probe(label: str, url: str, key_present: bool) -> dict:
    scheme, host, port, _path = _split_url(url)
    dns = dns_report(host)
    tls = tls_report(host, port) if dns["resolves"] else {}
    row = {
        "label": label,
        "url": url,
        "scheme": scheme,
        "host": host,
        "port": port,
        "key_configured": key_present,
        "dns_resolves": dns["resolves"],
        "dns_addresses": dns["addresses"],
        "dns_ms": dns["dns_ms"],
        "tcp_connect_ms": tls.get("tcp_ms"),
        "tls_handshake_ok": tls.get("tls_ok", False),
        "tls_error": tls.get("tls_error", ""),
        "verdict": verdict(dns, tls),
    }
    return row


def configured_targets() -> list:
    """(label, url, key_configured) from env, else the documented defaults."""
    targets = []
    primary_url = redstone_feed._env(redstone_feed.ENV_PRIMARY_GATEWAY_URL)
    fallback_url = redstone_feed._env(redstone_feed.ENV_FALLBACK_GATEWAY_URL)
    ws_url = redstone_feed._env(redstone_feed.ENV_WS_URL)
    fallback_ws = redstone_feed._env(redstone_feed.ENV_FALLBACK_WS_URL)
    key = redstone_feed.resolve_key(
        "", redstone_feed.ENV_PRIMARY_API_KEY,
        redstone_feed.BW_PRIMARY_KEY_FILE)
    fallback_key = redstone_feed.resolve_key(
        "", redstone_feed.ENV_FALLBACK_API_KEY,
        redstone_feed.BW_FALLBACK_KEY_FILE)
    if primary_url:
        targets.append(("primary-gateway (env)", primary_url, bool(key)))
    if fallback_url:
        targets.append(("fallback-gateway (env)", fallback_url,
                       bool(fallback_key)))
    if ws_url:
        targets.append(("primary-ws (env)", ws_url, bool(key)))
    if fallback_ws:
        targets.append(("fallback-ws (env)", fallback_ws, bool(fallback_key)))
    if not targets:
        targets = [(label, url, False) for label, url, _ in DEFAULT_TARGETS]
        targets = [(label + " DEFAULT (no env configured)", url, False)
                   for label, url, _ in targets]
    return targets


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable")
    parser.add_argument("--host", action="append", default=[],
                        help="extra host:port to probe (repeatable)")
    args = parser.parse_args()

    targets = configured_targets()
    for host in args.host:
        targets.append(("cli-host", host, False))

    rows = [probe(label, url, key) for label, url, key in targets]

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    print("RedStone reachability probe  (no credentials sent or printed)")
    print("=" * 78)
    for row in rows:
        print(f"[{row['label']}]")
        print(f"  url           : {row['url']}")
        print(f"  dns           : "
              f"{'resolves -> ' + ', '.join(row['dns_addresses']) if row['dns_resolves'] else 'FAILS'}"
              f" ({row['dns_ms']} ms)")
        if row["dns_resolves"]:
            print(f"  tcp {row['port']:<5}     : "
                  f"{'ok' if row['tcp_connect_ms'] is not None else 'FAIL'}"
                  f"{' (' + str(row['tcp_connect_ms']) + ' ms)' if row['tcp_connect_ms'] is not None else ''}")
            print(f"  tls handshake : "
                  f"{'ok' if row['tls_handshake_ok'] else 'FAIL ' + row['tls_error']}")
        print(f"  key configured: {row['key_configured']}")
        print(f"  VERDICT       : {row['verdict']}")
        print("-" * 78)
    usable = [r for r in rows if r["verdict"] == "USABLE"]
    print(f"{len(usable)}/{len(rows)} endpoints usable from this host")
    return 0


if __name__ == "__main__":
    sys.exit(main())