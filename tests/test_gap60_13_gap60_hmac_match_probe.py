#!/usr/bin/env python3
"""Gap60-13 audit: scripts/hmac_match_probe.py n8n credential MATCH probe.

Pure/mocked fixtures; no real secret is read or printed, no network is hit.
DRY-only: every test patches the secret path, the clock, and
urllib.request.urlopen.

Contracts under test (verified against the shipped script at repo root):

  1. read_secret_by_reference(): FileNotFoundError when N8N_SECRET_FILE does
     not exist (message "secret file not found: <path> (operator must create
     it)"); otherwise opens "rb" and returns .read().strip() (bytes). A
     PermissionError propagates (main() maps it to exit 1). An empty file
     yields b"".
  2. n8n_key_authenticates(key, nonce, timestamp): ONE read-only GET to
     N8N_BASE_URL.rstrip("/") + "/api/v1/workflows?limit=1" with headers
     X-N8N-API-KEY (key decoded utf-8 surrogateescape), X-N8N-Probe-Nonce,
     X-N8N-Probe-Timestamp, timeout=10. Returns PASS only on HTTP 200;
     HTTP 401/403 -> FAIL; any other HTTPError status and any other exception
     (URLError, generic) -> ERROR.
  3. main(): NO parameters (reads sys.argv via ap.parse_args() with no argv -
     pinned gap); REQUIRED --operator-ack; optional --nonce/--timestamp.
     Missing secret file -> stderr "ERROR: <FileNotFoundError msg>", exit 1,
     no network call. PermissionError -> stderr
     "ERROR: cannot read secret file (PermissionError)", exit 1, no network.
     Defaults: nonce "pm_probe_<int(time.time()*1000)>", timestamp
     str(int(time.time())). Prints "<verdict> <timestamp>" to stdout, returns
     None (exit 0). The key is never printed; stderr carries a status class
     only.
  4. Gaps pinned: main() takes no argv parameter (process-argv CLI), and a
     non-200 non-401/403 status is ERROR, not PASS (the self-HMAC false-pass
     trap the docstring warns about).

If a contract is not testable or the file does not carry it, the exact gap is
reported by a failing assertion -- not silently weakened.
"""
from __future__ import annotations

import os
import sys
import types
import urllib.error
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import hmac_match_probe as hmp  # noqa: E402


SENTINEL = b"SENTINEL-KEY-DO-NOT-PRINT-9f3a"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, behavior):
    """Replace urlopen; behavior(req) -> response or raises. Returns capture."""
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        return behavior(req)

    monkeypatch.setattr(hmp.urllib.request, "urlopen", fake_urlopen)
    return captured


def _run_main(monkeypatch, argv):
    """Call the argv-less main() with a patched sys.argv (pinned gap)."""
    monkeypatch.setattr(sys, "argv", ["hmac_match_probe.py", *argv])
    return hmp.main()


def _patch_secret(monkeypatch, tmp_path, data=SENTINEL):
    p = tmp_path / "n8n_api_key"
    p.write_bytes(data)
    monkeypatch.setattr(hmp, "N8N_SECRET_FILE", str(p))
    return p


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

def test_secret_path_is_dot_secrets_n8n_api_key():
    assert hmp.N8N_SECRET_FILE == os.path.expanduser("~/.secrets/n8n_api_key")


def test_base_url_default_or_env():
    assert hmp.N8N_BASE_URL == os.environ.get(
        "N8N_BASE_URL", "http://127.0.0.1:5678",
    )


# ---------------------------------------------------------------------------
# read_secret_by_reference
# ---------------------------------------------------------------------------

def test_read_secret_strips_whitespace_and_newlines(tmp_path, monkeypatch):
    p = _patch_secret(monkeypatch, tmp_path, b"  my-key-value  \n\t")
    assert hmp.read_secret_by_reference() == b"my-key-value"
    assert p.exists()


def test_read_secret_empty_file_returns_empty_bytes(tmp_path, monkeypatch):
    _patch_secret(monkeypatch, tmp_path, b"")
    assert hmp.read_secret_by_reference() == b""


def test_read_secret_missing_file_raises_with_path(tmp_path, monkeypatch):
    monkeypatch.setattr(hmp, "N8N_SECRET_FILE", str(tmp_path / "nope"))
    with pytest.raises(FileNotFoundError) as exc:
        hmp.read_secret_by_reference()
    msg = str(exc.value)
    assert "secret file not found" in msg
    assert str(tmp_path / "nope") in msg
    assert "operator must create it" in msg


def test_read_secret_permission_error_propagates(tmp_path, monkeypatch):
    p = _patch_secret(monkeypatch, tmp_path, SENTINEL)

    def boom(path, *args, **kwargs):
        if str(path) == str(p):
            raise PermissionError("denied")
        raise AssertionError("unexpected open: %r" % (path,))

    monkeypatch.setattr("builtins.open", boom)
    with pytest.raises(PermissionError):
        hmp.read_secret_by_reference()


# ---------------------------------------------------------------------------
# n8n_key_authenticates
# ---------------------------------------------------------------------------

def test_pass_on_http_200(monkeypatch):
    captured = _patch_urlopen(monkeypatch, lambda req: _Resp(200))
    assert hmp.n8n_key_authenticates(b"KEY", "nonce-1", "12345") == "PASS"
    assert captured["timeout"] == 10


@pytest.mark.parametrize("status", [201, 204, 404, 500])
def test_error_on_non_200_status(monkeypatch, status):
    _patch_urlopen(monkeypatch, lambda req: _Resp(status))
    assert hmp.n8n_key_authenticates(b"KEY", "n", "t") == "ERROR"


@pytest.mark.parametrize("code", [401, 403])
def test_fail_on_401_or_403(monkeypatch, code):
    def behavior(req):
        raise urllib.error.HTTPError("url", code, "denied", None, None)

    _patch_urlopen(monkeypatch, behavior)
    assert hmp.n8n_key_authenticates(b"KEY", "n", "t") == "FAIL"


@pytest.mark.parametrize("code", [500, 502, 404])
def test_error_on_other_http_error_status(monkeypatch, code):
    def behavior(req):
        raise urllib.error.HTTPError("url", code, "boom", None, None)

    _patch_urlopen(monkeypatch, behavior)
    assert hmp.n8n_key_authenticates(b"KEY", "n", "t") == "ERROR"


def test_error_on_url_error(monkeypatch):
    def behavior(req):
        raise urllib.error.URLError("connection refused")

    _patch_urlopen(monkeypatch, behavior)
    assert hmp.n8n_key_authenticates(b"KEY", "n", "t") == "ERROR"


def test_error_on_generic_exception(monkeypatch):
    def behavior(req):
        raise RuntimeError("unexpected")

    _patch_urlopen(monkeypatch, behavior)
    assert hmp.n8n_key_authenticates(b"KEY", "n", "t") == "ERROR"


def test_request_shape_url_method_headers_timeout(monkeypatch):
    captured = _patch_urlopen(monkeypatch, lambda req: _Resp(200))
    monkeypatch.setattr(hmp, "N8N_BASE_URL", "http://n8n.example.test/")

    hmp.n8n_key_authenticates(b"SECRET", "nonce-abc", "1700000000")

    req = captured["req"]
    assert req.full_url == "http://n8n.example.test/api/v1/workflows?limit=1"
    assert req.get_method() == "GET"
    assert req.headers["X-n8n-api-key"] == "SECRET"
    assert req.headers["X-n8n-probe-nonce"] == "nonce-abc"
    assert req.headers["X-n8n-probe-timestamp"] == "1700000000"
    assert captured["timeout"] == 10


def test_key_bytes_decoded_surrogateescape(monkeypatch):
    captured = _patch_urlopen(monkeypatch, lambda req: _Resp(200))
    hmp.n8n_key_authenticates(b"\xffKEY", "n", "t")
    header = captured["req"].headers["X-n8n-api-key"]
    assert header == b"\xffKEY".decode("utf-8", "surrogateescape")
    assert "\udcff" in header


def test_trailing_base_url_slash_stripped(monkeypatch):
    captured = _patch_urlopen(monkeypatch, lambda req: _Resp(200))
    monkeypatch.setattr(hmp, "N8N_BASE_URL", "http://h:1/")
    hmp.n8n_key_authenticates(b"K", "n", "t")
    assert captured["req"].full_url == "http://h:1/api/v1/workflows?limit=1"


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def test_main_requires_operator_ack(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["--nonce", "n", "--timestamp", "t"])
    assert exc.value.code == 2
    assert "--operator-ack" in capsys.readouterr().err


def test_main_pass_prints_verdict_and_timestamp(monkeypatch, capsys):
    monkeypatch.setattr(
        hmp, "read_secret_by_reference", lambda: b"SECRET-KEY",
    )
    calls = []
    monkeypatch.setattr(
        hmp, "n8n_key_authenticates",
        lambda key, nonce, timestamp: calls.append((key, nonce, timestamp))
        or "PASS",
    )

    assert _run_main(
        monkeypatch, ["--operator-ack", "--nonce", "n1", "--timestamp", "T1"],
    ) is None
    out = capsys.readouterr().out
    assert out == "PASS T1\n"
    assert calls == [(b"SECRET-KEY", "n1", "T1")]


def test_main_defaults_nonce_and_timestamp_from_clock(monkeypatch, capsys):
    monkeypatch.setattr(hmp, "read_secret_by_reference", lambda: b"K")
    seen = {}

    def fake_auth(key, nonce, timestamp):
        seen["nonce"] = nonce
        seen["timestamp"] = timestamp
        return "PASS"

    monkeypatch.setattr(hmp, "n8n_key_authenticates", fake_auth)
    fixed_ms = 1700000000123
    fixed_s = 1700000000
    monkeypatch.setattr(
        hmp, "time",
        types.SimpleNamespace(
            time=lambda: fixed_ms / 1000.0,
        ),
    )

    _run_main(monkeypatch, ["--operator-ack"])
    out = capsys.readouterr().out
    assert out == "PASS %d\n" % fixed_s
    assert seen["nonce"] == "pm_probe_%d" % fixed_ms
    assert seen["timestamp"] == str(fixed_s)


def test_main_secret_missing_exits_1_without_network(monkeypatch, capsys):
    def missing():
        raise FileNotFoundError(
            "secret file not found: /x (operator must create it)",
        )

    monkeypatch.setattr(hmp, "read_secret_by_reference", missing)
    called = []
    monkeypatch.setattr(
        hmp, "n8n_key_authenticates",
        lambda *a: called.append(a) or "PASS",
    )

    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["--operator-ack"])
    assert exc.value.code == 1
    assert called == []
    err = capsys.readouterr().err
    assert err.startswith("ERROR:")
    assert "secret file not found" in err
    assert "PASS" not in err and "FAIL" not in err


def test_main_permission_error_exits_1(monkeypatch, capsys):
    def denied():
        raise PermissionError("denied")

    monkeypatch.setattr(hmp, "read_secret_by_reference", denied)
    called = []
    monkeypatch.setattr(
        hmp, "n8n_key_authenticates",
        lambda *a: called.append(a) or "PASS",
    )

    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, ["--operator-ack"])
    assert exc.value.code == 1
    assert called == []
    err = capsys.readouterr().err
    assert err == "ERROR: cannot read secret file (PermissionError)\n"


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "ERROR"])
def test_main_prints_verdict_verbatim(monkeypatch, capsys, verdict):
    monkeypatch.setattr(hmp, "N8N_SECRET_FILE", "/nonexistent")
    monkeypatch.setattr(hmp, "read_secret_by_reference", lambda: b"K")
    monkeypatch.setattr(hmp, "n8n_key_authenticates", lambda *a: verdict)

    _run_main(monkeypatch, ["--operator-ack", "--nonce", "n", "--timestamp", "T"])
    assert capsys.readouterr().out == "%s T\n" % verdict


def test_main_never_prints_the_secret(monkeypatch, capsys):
    """The key is read by reference and never printed, logged, or written."""
    monkeypatch.setattr(hmp, "N8N_SECRET_FILE", "/nonexistent")
    monkeypatch.setattr(hmp, "read_secret_by_reference", lambda: SENTINEL)
    monkeypatch.setattr(hmp, "n8n_key_authenticates", lambda *a: "FAIL")

    _run_main(monkeypatch, ["--operator-ack"])
    out = capsys.readouterr()
    assert SENTINEL.decode() not in out.out
    assert SENTINEL.decode() not in out.err


def test_main_takes_no_positional_args_pinned_gap():
    """Gap pinned: main() has no parameters and calls parse_args() with no
    argv, so it is a process-argv CLI, not an argv-taking function."""
    import inspect

    assert list(inspect.signature(hmp.main).parameters) == []
    with pytest.raises(TypeError):
        hmp.main(["--operator-ack"])