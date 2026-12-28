"""Test for process_identity.py — who holds a given file path, port, or unit.

These tests exercise the tool against REAL processes running on this host,
verifying that the reported PID's cmdline actually matches the claimed process.
A test that only asserts its own fixture is a false pass (this class has bitten
this repo four times this wake).
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _run_identity(args, sudo=False):
    """Run process_identity.py and return (stdout, stderr, returncode)."""
    cmd = [sys.executable, "tools/process_identity.py"] + args
    if sudo:
        cmd = ["sudo", "-E"] + cmd
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    return result.stdout.strip(), result.stderr.strip(), result.returncode


@pytest.mark.realprocess
def test_identity_by_port_n8n():
    """--port 5678 should find the n8n node process and report correct cmdline."""
    stdout, stderr, rc = _run_identity(["--port", "5678"])
    assert rc == 0, f"Expected exit 0, got {rc}. stderr: {stderr}"
    assert "port: 5678" in stdout, f"Expected 'port: 5678' in output, got: {stdout}"
    # The n8n process cmdline should contain 'node /usr/bin/n8n start'
    assert 'cmdline:"node /usr/bin/n8n start"' in stdout, (
        f"Expected n8n cmdline in output, got: {stdout}"
    )


@pytest.mark.realprocess
def test_identity_by_path_kalshi_dry_db():
    """--path <kalshi dry db> should find trader.py process and report correct cmdline."""
    stdout, stderr, rc = _run_identity(["--path", "/var/lib/hydrogenbot/kalshi_local_dry.db"], sudo=True)
    assert rc == 0, f"Expected exit 0, got {rc}. stderr: {stderr}"
    assert "path: /var/lib/hydrogenbot/kalshi_local_dry.db" in stdout, (
        f"Expected path in output, got: {stdout}"
    )
    # The trader process cmdline should contain the trader.py invocation
    expected = f'cmdline:"{REPO}/.venv/bin/python {REPO}/trader.py'
    assert expected in stdout, (
        f"Expected trader.py cmdline in output, got: {stdout}"
    )


@pytest.mark.realprocess
def test_identity_by_path_poly_us_dry_db():
    """--path <poly us dry db> should find poly_us_trader.py process and report correct cmdline."""
    stdout, stderr, rc = _run_identity(["--path", "/var/lib/hydrogenbot/poly_us_local_dry.db"], sudo=True)
    assert rc == 0, f"Expected exit 0, got {rc}. stderr: {stderr}"
    assert "path: /var/lib/hydrogenbot/poly_us_local_dry.db" in stdout, (
        f"Expected path in output, got: {stdout}"
    )
    # The poly trader process cmdline should contain the poly_us_trader.py invocation
    expected = f'cmdline:"{REPO}/.venv/bin/python {REPO}/poly_us_trader.py'
    assert expected in stdout, (
        f"Expected poly_us_trader.py cmdline in output, got: {stdout}"
    )


def test_identity_by_path_nonexistent():
    """--path <nonexistent> should exit 1 with an explicit message."""
    stdout, stderr, rc = _run_identity(["--path", "/nonexistent/path-xyz123"])
    assert rc == 1, f"Expected exit 1, got {rc}"
    # Must print nothing to stdout (only stderr message) when NOT using sudo
    # (the "no process holds" message goes to stderr)
    assert "No process holds path" in stderr, (
        f"Expected 'No process holds path' in stderr, got: {stderr}"
    )