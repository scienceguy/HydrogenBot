"""Unit tests for scripts/redstone_probe.py (DRY, mocked network, no keys/services).

The probe only reports reachability and never sends credentials, but its main()
path performs real DNS/TLS I/O, so every network-touching boundary is mocked:
w.dns_report / w.tls_report (via monkeypatch) and w.redstone_feed._env /
resolve_key for target discovery. No test opens a socket or reads a real key.

Pinned behaviors:
  * _split_url: adds https when no scheme, ws/wss -> 443, explicit port honored,
    non-numeric port falls back to 443, empty path -> "", surrounding whitespace
    stripped.
  * verdict: DEGRADED (dns: ...) short-circuits before tcp/tls; DEGRADED (tcp:
    ...) when TCP fails; DEGRADED (tls: ...) when TLS fails; USABLE when all
    good. DNS failure never consults tcp/tls.
  * probe: builds the full row (scheme/host/port/key_configured/dns/tls/verdict);
    skips tls_report entirely when DNS fails (tcp_connect_ms None, tls not ok).
  * dns_report: resolves via socket.getaddrinfo, sorts+dedups addresses, reports
    gaierror as "DNS: <reason>" with a timing (mocked, no real DNS).
  * configured_targets: env targets in a fixed order with key_configured from the
    resolved key; only the four documented env slots; falls back to DEFAULT_TARGETS
    with a " DEFAULT (no env configured)" suffix and key False when nothing is set.
  * main: --json prints a JSON array with the full row schema and exit 0; text
    prints per-target blocks and "N/M endpoints usable"; --host appends
    "cli-host" rows (key False) with port 443 default or explicit; the resolved
    key VALUE is never printed (only the key_configured boolean).
"""

import json
import socket
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import redstone_probe as w  # noqa: E402


# ---------------------------------------------------------------- _split_url


def test_split_url_defaults_https_and_path():
    assert w._split_url("api.example.com/x") == ("https", "api.example.com", 443, "/x")


def test_split_url_ws_default_port_443():
    assert w._split_url("wss://gw.example.com/ws") == ("wss", "gw.example.com", 443, "/ws")


def test_split_url_explicit_port_and_empty_path():
    assert w._split_url("https://api.example.com:8443") == ("https", "api.example.com", 8443, "")
    assert w._split_url("ws://host:9000/socket") == ("ws", "host", 9000, "/socket")


def test_split_url_invalid_port_falls_back_to_443():
    assert w._split_url("https://host:abc/p") == ("https", "host", 443, "/p")


def test_split_url_strips_surrounding_whitespace():
    assert w._split_url("  https://host/p  ") == ("https", "host", 443, "/p")


# -------------------------------------------------------------------- verdict


def _dns_ok():
    return {"resolves": True, "addresses": ["10.0.0.1"], "error": "", "dns_ms": 1.0}


def test_verdict_dns_failure_short_circuits_before_tcp():
    tls = {"tcp_ok": False, "tcp_error": "should not matter"}
    assert w.verdict({"resolves": False, "addresses": [], "error": "DNS: nxdomain",
                     "dns_ms": 1.0}, tls) == "DEGRADED (dns: DNS: nxdomain)"


def test_verdict_tcp_failure():
    tls = {"tcp_ok": False, "tcp_error": "ConnectionRefusedError: refused",
           "tls_ok": False, "tls_error": ""}
    assert w.verdict(_dns_ok(), tls) == "DEGRADED (tcp: ConnectionRefusedError: refused)"


def test_verdict_tls_failure():
    tls = {"tcp_ok": True, "tcp_ms": 1.0, "tls_ok": False,
           "tls_error": "SSLError: bad cert"}
    assert w.verdict(_dns_ok(), tls) == "DEGRADED (tls: SSLError: bad cert)"


def test_verdict_usable():
    tls = {"tcp_ok": True, "tcp_ms": 1.0, "tls_ok": True, "tls_ms": 2.0,
           "tls_cipher": "AES128"}
    assert w.verdict(_dns_ok(), tls) == "USABLE"


# ---------------------------------------------------------------------- probe


def test_dns_report_sorts_dedups_and_times(monkeypatch):
    def fake_gai(host, port, proto):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.2", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.2", 0)),
        ]

    monkeypatch.setattr(w.socket, "getaddrinfo", fake_gai)
    report = w.dns_report("some.example.com")
    assert report["resolves"] is True
    assert report["addresses"] == ["10.0.0.1", "10.0.0.2"]  # sorted, deduped
    assert report["error"] == ""
    assert isinstance(report["dns_ms"], float)


def test_dns_report_gaierror_reports_reason(monkeypatch):
    def fake_gai(host, port, proto):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(w.socket, "getaddrinfo", fake_gai)
    report = w.dns_report("nope.example.com")
    assert report["resolves"] is False
    assert report["addresses"] == []
    assert report["error"].startswith("DNS: ")
    assert isinstance(report["dns_ms"], float)


def test_probe_skips_tls_when_dns_fails(monkeypatch):
    def boom(host, port):
        raise AssertionError("tls_report must not run when DNS fails")

    monkeypatch.setattr(w, "dns_report", lambda host: {
        "resolves": False, "addresses": [], "error": "DNS: nxdomain", "dns_ms": 0.5})
    monkeypatch.setattr(w, "tls_report", boom)
    row = w.probe("lbl", "https://bad.example.com/p", False)
    assert row["label"] == "lbl"
    assert row["url"] == "https://bad.example.com/p"
    assert (row["scheme"], row["host"], row["port"]) == ("https", "bad.example.com", 443)
    assert row["key_configured"] is False
    assert row["dns_resolves"] is False
    assert row["dns_addresses"] == []
    assert row["tcp_connect_ms"] is None
    assert row["tls_handshake_ok"] is False
    assert row["tls_error"] == ""
    assert row["verdict"] == "DEGRADED (dns: DNS: nxdomain)"


def test_probe_full_row(monkeypatch):
    monkeypatch.setattr(w, "dns_report", lambda host: {
        "resolves": True,
        "addresses": ["10.0.0.1", "10.0.0.2"],  # dns_report sorts/dedups; probe passes through
        "error": "",
        "dns_ms": 1.5,
    })
    monkeypatch.setattr(w, "tls_report", lambda host, port: {
        "tcp_ok": True, "tcp_ms": 2.0, "tls_ok": True, "tls_ms": 3.0,
        "tls_cipher": "AES128", "tls_error": "",
    })
    row = w.probe("lbl", "wss://gw.example.com:9443/ws", True)
    assert (row["scheme"], row["host"], row["port"]) == ("wss", "gw.example.com", 9443)
    assert row["key_configured"] is True
    assert row["dns_addresses"] == ["10.0.0.1", "10.0.0.2"]
    assert row["dns_ms"] == 1.5
    assert row["tcp_connect_ms"] == 2.0
    assert row["tls_handshake_ok"] is True
    assert row["tls_error"] == ""
    assert row["verdict"] == "USABLE"


# ------------------------------------------------------------- configured_targets


def _patch_feed(monkeypatch, env_map, keys):
    monkeypatch.setattr(w.redstone_feed, "_env", lambda name: env_map.get(name, ""))
    monkeypatch.setattr(
        w.redstone_feed, "resolve_key",
        lambda default, api_key_env, key_file: keys.get(api_key_env, ""))


def test_configured_targets_all_env_slots(monkeypatch):
    rf = w.redstone_feed
    _patch_feed(
        monkeypatch,
        {
            rf.ENV_PRIMARY_GATEWAY_URL: "https://p.example.com/v1",
            rf.ENV_FALLBACK_GATEWAY_URL: "https://f.example.com/v1",
            rf.ENV_WS_URL: "wss://p.example.com/ws",
            rf.ENV_FALLBACK_WS_URL: "wss://f.example.com/ws",
        },
        {rf.ENV_PRIMARY_API_KEY: "k1", rf.ENV_FALLBACK_API_KEY: "k2"},
    )
    assert w.configured_targets() == [
        ("primary-gateway (env)", "https://p.example.com/v1", True),
        ("fallback-gateway (env)", "https://f.example.com/v1", True),
        ("primary-ws (env)", "wss://p.example.com/ws", True),
        ("fallback-ws (env)", "wss://f.example.com/ws", True),
    ]


def test_configured_targets_defaults_when_nothing_set(monkeypatch):
    _patch_feed(monkeypatch, {}, {})
    assert w.configured_targets() == [
        (label + " DEFAULT (no env configured)", url, False)
        for label, url, _ in w.DEFAULT_TARGETS
    ]


def test_configured_targets_partial_only_primary(monkeypatch):
    rf = w.redstone_feed
    _patch_feed(
        monkeypatch,
        {rf.ENV_PRIMARY_GATEWAY_URL: "https://only.example.com/v1"},
        {rf.ENV_PRIMARY_API_KEY: "k"},
    )
    assert w.configured_targets() == [
        ("primary-gateway (env)", "https://only.example.com/v1", True)
    ]


# ---------------------------------------------------------------------- main


MAIN_TARGETS = [
    ("good (env)", "https://good.example.com/v1/prices", True),
    ("bad (env)", "https://bad.example.com/v1/prices", False),
    ("tcphost (env)", "https://tcp.example.com/v1/prices", False),
    ("tlshost (env)", "https://tls.example.com/v1/prices", False),
]


def _patch_main_network(monkeypatch, targets):
    monkeypatch.setattr(w, "configured_targets", lambda: list(targets))

    def fake_dns(host):
        if host == "bad.example.com":
            return {"resolves": False, "addresses": [], "error": "DNS: nxdomain",
                    "dns_ms": 0.5}
        return {"resolves": True, "addresses": ["10.0.0.1"], "error": "", "dns_ms": 1.0}

    def fake_tls(host, port):
        if host == "tcp.example.com":
            # tcp_ms None on failure so the text tcp line prints FAIL (not "ok")
            return {"tcp_ok": False, "tcp_ms": None,
                    "tcp_error": "ConnectionRefusedError: refused",
                    "tls_ok": False, "tls_error": ""}
        if host == "tls.example.com":
            return {"tcp_ok": True, "tcp_ms": 2.0, "tls_ok": False,
                    "tls_error": "SSLError: bad cert", "tls_cipher": ""}
        return {"tcp_ok": True, "tcp_ms": 2.0, "tls_ok": True, "tls_ms": 3.0,
                "tls_cipher": "AES128", "tls_error": ""}

    monkeypatch.setattr(w, "dns_report", fake_dns)
    monkeypatch.setattr(w, "tls_report", fake_tls)


def test_main_json_output_schema_and_verdicts(monkeypatch, capsys):
    _patch_main_network(monkeypatch, MAIN_TARGETS)
    monkeypatch.setattr(sys, "argv", ["redstone_probe.py", "--json"])
    assert w.main() == 0
    rows = json.loads(capsys.readouterr().out)
    assert isinstance(rows, list) and len(rows) == 4
    assert [r["verdict"] for r in rows] == [
        "USABLE",
        "DEGRADED (dns: DNS: nxdomain)",
        "DEGRADED (tcp: ConnectionRefusedError: refused)",
        "DEGRADED (tls: SSLError: bad cert)",
    ]
    assert rows[0]["key_configured"] is True
    assert rows[1]["key_configured"] is False
    assert (rows[0]["host"], rows[0]["port"], rows[0]["scheme"]) == (
        "good.example.com", 443, "https")
    assert set(rows[0]) >= {
        "label", "url", "scheme", "host", "port", "key_configured",
        "dns_resolves", "dns_addresses", "dns_ms", "tcp_connect_ms",
        "tls_handshake_ok", "tls_error", "verdict",
    }


def test_main_text_output_summary_and_blocks(monkeypatch, capsys):
    _patch_main_network(monkeypatch, MAIN_TARGETS)
    monkeypatch.setattr(sys, "argv", ["redstone_probe.py"])
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "RedStone reachability probe" in out
    assert "[good (env)]" in out and "[bad (env)]" in out
    assert "VERDICT       : USABLE" in out
    assert "VERDICT       : DEGRADED (dns: DNS: nxdomain)" in out
    assert "VERDICT       : DEGRADED (tcp: ConnectionRefusedError: refused)" in out
    assert "VERDICT       : DEGRADED (tls: SSLError: bad cert)" in out
    assert "key configured: True" in out
    assert "key configured: False" in out
    assert "1/4 endpoints usable from this host" in out
    assert "4/4 endpoints usable" not in out


def test_main_host_extra_appended_with_default_port(monkeypatch, capsys):
    _patch_main_network(monkeypatch, [("good (env)", "https://good.example.com/v1", False)])
    monkeypatch.setattr(sys, "argv", [
        "redstone_probe.py", "--json",
        "--host", "extra.example.com:9443",
        "--host", "noport.example.com",
    ])
    assert w.main() == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 3
    assert rows[1]["label"] == "cli-host"
    assert (rows[1]["host"], rows[1]["port"]) == ("extra.example.com", 9443)
    assert rows[2]["label"] == "cli-host"
    assert (rows[2]["host"], rows[2]["port"]) == ("noport.example.com", 443)
    assert all(r["key_configured"] is False for r in rows)


def test_main_never_prints_key_values(monkeypatch, capsys):
    rf = w.redstone_feed
    _patch_feed(
        monkeypatch,
        {rf.ENV_PRIMARY_GATEWAY_URL: "https://good.example.com/v1"},
        {rf.ENV_PRIMARY_API_KEY: "SECRET123"},
    )
    monkeypatch.setattr(w, "dns_report", lambda host: {
        "resolves": True, "addresses": ["10.0.0.1"], "error": "", "dns_ms": 1.0})
    monkeypatch.setattr(w, "tls_report", lambda host, port: {
        "tcp_ok": True, "tcp_ms": 1.0, "tls_ok": True, "tls_ms": 2.0,
        "tls_cipher": "AES", "tls_error": "",
    })
    monkeypatch.setattr(sys, "argv", ["redstone_probe.py", "--json"])
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "SECRET123" not in out
    assert '"key_configured": true' in out