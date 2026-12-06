"""Tests for scripts/hotpath_runtime_check.py: every check is stubbable so the
logic is verifiable offline (imports, /proc/sys values, NTP offset text, and a
socket that does vs does not set TCP_NODELAY)."""
import importlib.util
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hotpath_runtime_check.py"
_spec = importlib.util.spec_from_file_location("hotpath_runtime_check", SCRIPT)
hrc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hrc)


def test_check_import_present_and_absent():
    verdict, detail = hrc.check_import("json")
    assert verdict == "PASS" and detail  # version string

    def dead(name):
        raise ImportError(f"no module named {name}")

    assert hrc.check_import("uvloop", importer=dead)[0] == "MISSING"


def test_read_sysctl_present_and_missing():
    got = hrc.read_sysctl("net.core.rmem_max")
    assert got is None or got >= 4194304  # real host read or MISSING
    assert hrc.read_sysctl("net.ipv4.tcp_nodelay") is None \
        or isinstance(hrc.read_sysctl("net.ipv4.tcp_nodelay"), int)
    # a key that does not exist under /proc/sys is reported, never raised
    assert hrc.read_sysctl("net.core.no_such_key_xyz") is None


def test_parse_offset_us_and_ms():
    assert hrc.parse_offset("    Offset: -22us") == -22e-6
    assert hrc.parse_offset("Offset: +1.5ms") == 1.5e-3
    assert hrc.parse_offset("no offset here") is None


def test_ntp_below_and_above_1ms():
    good = subprocess.CompletedProcess(["x"], 0, "Offset: -22us", "")
    bad = subprocess.CompletedProcess(["x"], 0, "Offset: +2ms", "")

    def runner_good(argv, **kw):
        return good

    def runner_bad(argv, **kw):
        return bad

    assert hrc.check_ntp(runner=runner_good)[0] == "PASS"
    assert hrc.check_ntp(runner=runner_bad)[0] == "FAIL"


def test_ntp_missing_when_no_source_reports_offset():
    def dead(argv, **kw):
        raise OSError("no such binary")

    assert hrc.check_ntp(runner=dead)[0] == "MISSING"


def test_socket_nodelay_set_vs_unset():
    a = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    b = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        a.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        assert hrc.socket_options(a)[0] is True
        # b never had it set: reads the kernel default (off)
        assert hrc.socket_options(b)[0] is False
    finally:
        a.close()
        b.close()


def test_probe_client_sockets_reads_real_socket_options():
    """The check exercises the code, not its source text.

    This replaces a source-text scan that answered "does this file mention
    TCP_NODELAY" - stale the moment the option moved into venue_net.py (it
    reported FAIL for correct clients, and would have reported PASS for a
    client that merely mentioned the constant without setting it). The probe
    binds a real loopback socket through the clients' own adapter and reads
    the options back with getsockopt.
    """
    for name in ("kalshi_client.py", "binance_us_client.py"):
        got = hrc.probe_client_sockets(name)
        assert got["nodelay"] is True, "%s: TCP_NODELAY not set on the socket" % name
        assert got["quickack"] is True, "%s: TCP_QUICKACK not set" % name

    # a name with no such adapter must still report, never crash
    got = hrc.probe_client_sockets("no_such_client.py")
    assert got["nodelay"] is True or got["nodelay"] is None  # venue_net is global


def test_proposed_conf_omits_the_nonexistent_key():
    # net.ipv4.tcp_nodelay is not a kernel key on 7.0.0-1016-oracle, so the
    # proposed conf must not ASSIGN it (sysctl would error); a comment naming
    # it is fine and deliberate
    assert "net.ipv4.tcp_nodelay=1" not in hrc.PROPOSED_SYSCTL
    assert not any(line.startswith("net.ipv4.tcp_nodelay=")
                   for line in hrc.PROPOSED_SYSCTL.splitlines())
    assert "net.ipv4.tcp_low_latency=1" in hrc.PROPOSED_SYSCTL
    assert "net.core.busy_poll=50" in hrc.PROPOSED_SYSCTL


def test_main_exit_codes_with_stubbed_checks(monkeypatch, capsys):
    monkeypatch.setattr(hrc, "check_import", lambda name, **kw: ("PASS", name))
    # every sysctl reads exactly what its directive wants -> all PASS/NA
    monkeypatch.setattr(
        hrc, "read_sysctl",
        lambda key: next(((int(w) if w is not None else None)
                          for k, w, _, _ in hrc.SYSCTL_TARGETS if k == key), None))
    monkeypatch.setattr(hrc, "check_ntp", lambda **kw: ("PASS", "stub"))
    monkeypatch.setattr(hrc, "probe_client_sockets",
                        lambda path: {"file": Path(path).name, "nodelay": True,
                                      "quickack": True})
    monkeypatch.setattr(sys, "argv", ["hotpath_runtime_check.py"])
    assert hrc.main([]) == 0  # every row PASS/NA (argv passed explicitly)
    out = capsys.readouterr().out
    assert "PROPOSED" in out and "0 FAIL" in out

    monkeypatch.setattr(hrc, "read_sysctl", lambda key: 1 if "busy" in key else 0)
    assert hrc.main([]) == 1
    assert "busy_poll" in capsys.readouterr().out