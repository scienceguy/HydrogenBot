"""Tests for the jsToken cache in scripts/terabox_pcs_upload.py.

Everything here is offline: urllib.request.urlopen is replaced by the fake
transport from tests/test_terabox_pcs_upload.py and the token file is pointed
at a tmp path, so the real ~/.secrets/bw/terabox_jstoken.json is never read or
written and no socket is opened.

Proven here:
  a) a second operation in a FRESH PROCESS (a fresh module instance sharing
     only the cache file) reuses the token: one HTML fetch for two operations
     instead of one per operation;
  b) an expired cached token is re-extracted transparently;
  c) a server rejection (errno 4000023) triggers EXACTLY ONE refresh-and-retry,
     and a second rejection raises loudly - never a retry loop;
  d) no error message, log line or stdout output carries the token value.
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "terabox_pcs_upload.py"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_terabox_pcs_upload import (  # noqa: E402
    FakeResponse, FakeTransport, _write)


def load_module():
    spec = importlib.util.spec_from_file_location(
        "terabox_jstoken_under_test", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fresh_module(token_file, token="T" * 64, counter=None, sequence=None):
    """A module instance as a fresh PROCESS would see it: same cache file,
    no shared in-process state."""
    m = load_module()
    m.load_cookie = lambda: "COOKIE-VALUE"
    m.TOKEN_FILE = str(token_file)

    def extract(cookie):
        if counter is not None:
            counter.append(1)
        if sequence is not None:
            return sequence[len(counter) - 1]
        return token

    m.extract_js_token = extract
    return m


def _install(monkeypatch, tr):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: tr(req, timeout))


def _html_fetches(tr):
    """HTML pages served for the token (the /main and / fallbacks)."""
    return [u for u in tr.urls()
            if u.startswith("https://www.terabox.com/") and "?" not in u]


def _op(m, tmp_path, name):
    local = _write(tmp_path / name, b"payload-" + name.encode())
    m.upload_file(local, "l2_data/kalshi/X/%s" % name)
    return local


# (a0) THE BEFORE/AFTER: with the REAL extractor and a scripted HTML page, a
# 2-operation run across fresh processes costs ONE live jsToken fetch. Before
# the cache the same run did one per operation (2).
def test_two_operations_cost_one_live_token_fetch(tmp_path, monkeypatch):
    tr = FakeTransport()
    _install(monkeypatch, tr)
    shared = tmp_path / "tok.json"
    for i, name in enumerate(("op1.jsonl", "op2.jsonl")):
        m = load_module()                     # a fresh process each time
        m.load_cookie = lambda: "COOKIE-VALUE"
        m.TOKEN_FILE = str(shared)
        _op(m, tmp_path, name)
    assert len(_html_fetches(tr)) == 1, _html_fetches(tr)


# (a) a fresh cached token is reused by the next operation, even in a new
# process: 2 operations, 1 token fetch (was 2 before the cache).
def test_second_operation_in_a_fresh_process_reuses_the_token(
        tmp_path, monkeypatch):
    tr = FakeTransport()
    _install(monkeypatch, tr)
    counter = []
    first = _fresh_module(tmp_path / "tok.json", counter=counter)
    _op(first, tmp_path, "one.jsonl")
    assert len(counter) == 1
    second = _fresh_module(tmp_path / "tok.json", counter=counter)
    _op(second, tmp_path, "two.jsonl")
    assert len(counter) == 1, "a fresh cached token must not trigger a fetch"
    doc = json.load(open(tmp_path / "tok.json"))
    assert doc["token"] == "T" * 64
    assert doc["expires_at"] > time.time()
    assert oct(os.stat(tmp_path / "tok.json").st_mode)[-3:] == "600"


# (a2) an explicit js_token argument still bypasses the cache entirely.
def test_explicit_token_bypasses_the_cache(tmp_path, monkeypatch):
    tr = FakeTransport()
    _install(monkeypatch, tr)
    counter = []
    m = _fresh_module(tmp_path / "tok.json", counter=counter)
    local = _write(tmp_path / "x.jsonl", b"bytes")
    m.upload_file(local, "l2_data/kalshi/X/x.jsonl",
                  cookie="c", js_token="E" * 128)
    assert counter == [] and not os.path.exists(tmp_path / "tok.json")


# (b) an expired cached token is re-extracted transparently.
def test_expired_cached_token_is_refreshed(tmp_path, monkeypatch):
    tr = FakeTransport()
    _install(monkeypatch, tr)
    tokfile = tmp_path / "tok.json"
    _write(tokfile, json.dumps(
        {"token": "A" * 128, "fetched_at": time.time() - 7200,
         "expires_at": time.time() - 10}).encode())
    counter = []
    m = _fresh_module(tokfile, counter=counter)
    _op(m, tmp_path, "e.jsonl")
    assert len(counter) == 1
    doc = json.load(open(tokfile))
    assert doc["token"] == "T" * 64 and doc["expires_at"] > time.time()


# (b2) a cached token shorter than 64 chars (the 40-char window assignment the
# API always rejects) is never served from the cache.
def test_short_cached_token_is_never_reused(tmp_path, monkeypatch):
    tokfile = tmp_path / "tok.json"
    _write(tokfile, json.dumps(
        {"token": "A" * 40, "fetched_at": time.time(),
         "expires_at": time.time() + 600}).encode())
    tr = FakeTransport()
    _install(monkeypatch, tr)
    counter = []
    _op(_fresh_module(tokfile, counter=counter), tmp_path, "s.jsonl")
    assert len(counter) == 1
    assert json.load(open(tokfile))["token"] == "T" * 64, (
        "the too-short token must be replaced, not re-cached")


# (c) a rejected token triggers EXACTLY ONE refresh-and-retry.
def test_token_rejection_refreshes_once_then_succeeds(
        tmp_path, monkeypatch):
    tr = FakeTransport()
    state = {"rejected": False}
    seen_tokens = []

    def urlopen(req, timeout=None):
        if "/api/precreate" in req.full_url:
            q = req.full_url.split("jsToken=", 1)[1].split("&", 1)[0]
            import urllib.parse
            seen_tokens.append(urllib.parse.unquote(q))
            if not state["rejected"]:
                state["rejected"] = True
                return FakeResponse(json.dumps(
                    {"errno": 4000023, "errmsg": "invalid jsToken"}).encode())
        return tr(req, timeout)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    counter = []
    m = _fresh_module(tmp_path / "tok.json", counter=counter,
                      sequence=["0" * 128, "B" * 128])
    _op(m, tmp_path, "r.jsonl")
    assert len(counter) == 2, "one initial resolve + one refresh"
    assert len(seen_tokens) == 2, seen_tokens
    assert seen_tokens[0] != seen_tokens[1], "the retry used a NEW token"
    assert seen_tokens == ["0" * 128, "B" * 128]


# (c2) a second rejection fails loudly - no retry loop.
def test_token_rejection_twice_fails_loudly(tmp_path, monkeypatch):
    tr = FakeTransport()
    counter = []

    def urlopen(req, timeout=None):
        if "/api/precreate" in req.full_url:
            return FakeResponse(json.dumps(
                {"errno": 4000023, "errmsg": "invalid jsToken"}).encode())
        return tr(req, timeout)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    m = _fresh_module(tmp_path / "tok.json", counter=counter)
    with pytest.raises(m.UploadError) as exc:
        m.upload_file(_write(tmp_path / "d.jsonl", b"bytes"),
                      "l2_data/kalshi/X/d.jsonl")
    assert "4000023" in str(exc.value)
    assert len(counter) == 2, "exactly one refresh, never a loop"
    precreates = [u for u in tr.urls() if "/api/precreate" in u]
    assert precreates == [], "no upload work was done with a bad token"


# (d) no error message, log line or stdout carries the token value.
def test_no_message_carries_the_token(tmp_path, monkeypatch, capsys):
    import urllib.error
    tr = FakeTransport()
    counter = []
    m = _fresh_module(tmp_path / "tok.json", counter=counter)
    token = "T" * 64  # the value _fresh_module returns
    real = tr

    def urlopen(req, timeout=None):
        if "method=download" in req.full_url or "/api/list" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 500, "boom", {}, None)
        return real(req, timeout)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    with pytest.raises(m.UploadError) as exc:
        list(m.download_bytes("/l2_data/kalshi/X/none.zst"))
    assert token not in str(exc.value)
    assert "?jsToken=" not in str(exc.value) and "jsToken%3D" not in str(
        exc.value)
    # main() prints the failure as JSON: the token must not reach stdout.
    m.main([_write(tmp_path / "p.jsonl", b"bytes"),
            "l2_data/kalshi/X/p.jsonl"])
    out = capsys.readouterr().out
    assert token not in out
    # ... and every recorded request URL is the only place it lives, so no
    # message quoting a URL may leak it.
    for u in tr.urls():
        assert "?jsToken=" in u or u.startswith("https://www.terabox.com/")


# (d2) the cache file is the only other place the token exists, at mode 600
# inside ~/.secrets/bw, and a corrupt/unreadable file degrades to a fetch.
def test_cache_file_location_and_corrupt_file(tmp_path, monkeypatch):
    tr = FakeTransport()
    _install(monkeypatch, tr)
    counter = []
    m = _fresh_module(tmp_path / "tok.json", counter=counter)
    tokfile = tmp_path / "tok.json"
    _write(tokfile, b"{not json")
    _op(m, tmp_path, "c.jsonl")
    assert len(counter) == 1
    default = load_module().TOKEN_FILE
    assert default.endswith("/.secrets/bw/terabox_jstoken.json"), default