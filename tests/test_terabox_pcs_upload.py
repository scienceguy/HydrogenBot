"""Tests for scripts/terabox_pcs_upload.py -- the direct Terabox PCS upload.

Everything here is offline: urllib.request.urlopen is replaced by a fake
transport that talks JSON from the URLs the module builds, so no socket is
ever opened. Cookie/JsToken fetching is stubbed the same way.

Pinned here (the three defects fixed on the first real ship):
  a) precreate block_list carries ONE placeholder MD5 PER 4MB CHUNK
     (a single placeholder makes a multi-chunk create return errno 2).
  b) /api/create must carry isdir=0&rtype=1 as QUERY params.
  c) an existing remote path is never trusted: upload goes to a unique temp
     path and is swapped in by delete+rename.
Plus:
  d) path normalization: the archive layout has no leading slash and every
     PCS path is absolute.
  e) retry classifier: transient network drops retry, server errno does not.
  f) _cleanup_stale_temps keeps the in-flight temp (basename vs full path).
  g) block_md5 is md5(json.dumps(chunk_md5s)), not a file digest.
  h) verify_remote byte-compares downloaded bytes against the local file.
"""
import hashlib
import importlib.util
import io
import json
import os
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "terabox_pcs_upload.py"

CHUNK_SIZE = 4 * 1024 * 1024
PLACEHOLDER_MD5 = "5910a591dd8fc18c32a8f3df4fdc1761"


def load_module():
    spec = importlib.util.spec_from_file_location(
        "terabox_pcs_upload_under_test", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


class FakeTransport:
    """Routes by URL substring. Behaviour is fully scripted per test.

    `files` is a tiny model of the drive (path -> size) that serves /api/list
    and applies the filemanager delete/rename operations, so the swap checks
    (delete CONFIRMED absent, rename CONFIRMED placed) are exercised against a
    stateful listing. `delete_lies` maps a path to how many of
    its deletes answer errno 0 WITHOUT removing the file - the real 20261205_065311
    failure, where the rename then collided and ondup=newcopy parked the new
    generation under a timestamped name. `list_error` simulates an unreadable listing."""

    def __init__(self):
        self.requests = []          # (url, headers, body-bytes-or-None)
        self.files = {}             # path -> size, the drive model
        self.delete_lies = {}    # path -> remaining deletes that answer errno 0
                                  # and remove nothing
        self.list_error = None      # if set, /api/list raises this
        self.precreate = {"errno": 0, "uploadid": "uid-1", "return_type": 1}
        self.create = {"errno": 0, "md5": "srv-block-md5"}
        self.filemanager = {"errno": 0}
        self.superfile2 = {"md5": "chunk-echo"}
        self.superfile2_raises = 0   # raise a transient drop this many times
        self.drop_message = "Remote end closed connection without response"
        self.download = b"remote-bytes"
        self.download_raises = 0     # transient download drops to serve first
        self.html = (
            "junk`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D"
            "%3Bfn%28%22" + "A" * 128 + "%22%29`junk"
            " window.jsToken = \"222C9F67EB6D17D9B2DD6DA09A96E0E20ECCD017\""
        )

    # -- the drive model ------------------------------------------------
    @staticmethod
    def _newcopy(path):
        """Terabox's ondup=newcopy name: "_<yyyymmdd_hhmmss>" before the last
        extension (book_continuous.zst -> book_continuous_20261205_065311.zst)."""
        stem, dot, ext = path.rpartition(".")
        if not dot:
            stem, ext = path, ""
        return "%s_20261205_065311%s" % (stem, "." + ext if ext else "")

    def _opera(self, url, body):
        import urllib.parse
        form = {k: v[0] for k, v in
                urllib.parse.parse_qs((body or b"").decode()).items()}
        items = json.loads(form.get("filelist") or "[]")
        if "opera=delete" in url:
            for it in items:
                path = it if isinstance(it, str) else it.get("path")
                if self.delete_lies.get(path, 0) > 0:
                    self.delete_lies[path] -= 1
                    continue                 # errno 0, nothing removed
                self.files.pop(path, None)
        elif "opera=rename" in url:
            it = items[0]
            src, dest_dir, newname = (it["path"], it["dest"], it["newname"])
            dest = dest_dir.rstrip("/") + "/" + newname
            if dest in self.files:
                # the observed collision behaviour: the renamed object parks
                # under a timestamped name, the target is untouched
                dest = self._newcopy(dest)
            size = self.files.pop(src, 0)
            self.files[dest] = size
        return FakeResponse(json.dumps(self.filemanager).encode())

    def _listing(self, url):
        import urllib.parse
        qs = urllib.parse.urlparse(url).query
        directory = urllib.parse.unquote(
            urllib.parse.parse_qs(qs).get("dir", ["/"])[0])
        if self.list_error is not None:
            raise self.list_error
        out = [{"path": p, "size": s} for p, s in self.files.items()
               if p.rsplit("/", 1)[0] == directory.rstrip("/")]
        return FakeResponse(json.dumps({"list": out}).encode())

    def __call__(self, req, timeout=None):
        url = req.full_url
        body = req.data
        self.requests.append((url, dict(req.headers), body))
        if "/api/list" in url:
            return self._listing(url)
        if "method=locateupload" in url:
            return FakeResponse(json.dumps(
                {"errno": 0, "host": "d.terabox.com"}).encode())
        if "/api/precreate" in url:
            form = _parse_form(body)
            self.files[form["path"]] = int(form["size"])
            return FakeResponse(json.dumps(self.precreate).encode())
        if "superfile2" in url:
            if self.superfile2_raises > 0:
                self.superfile2_raises -= 1
                raise OSError(self.drop_message)
            if self.superfile2 is None:
                return FakeResponse(b"<html>cdn echo</html>")
            return FakeResponse(json.dumps(self.superfile2).encode())
        if "/api/create" in url:
            return FakeResponse(json.dumps(self.create).encode())
        if "opera=" in url:
            return self._opera(url, body)
        if "method=download" in url:
            if self.download_raises > 0:
                self.download_raises -= 1
                raise OSError(self.drop_message)
            return FakeResponse(self.download)
        # NOTE: req.get_method(), not req.method - the attribute does not
        # exist on this urllib's Request until get_method() is called.
        if req.get_method() == "GET":
            return FakeResponse(self.html.encode())
        raise AssertionError("fake transport got unhandled URL: %s" % url)

    def post(self, url):
        """The parsed form body of the (single) request to this URL."""
        for u, _h, b in self.requests:
            if url in u:
                return _parse_form(b)
        raise AssertionError("no request to %s" % url)

    def urls(self):
        return [u for u, _h, _b in self.requests]


def _parse_form(body):
    if body is None:
        return {}
    import urllib.parse
    return {k: v[0] for k, v in
            urllib.parse.parse_qs(body.decode()).items()}


@pytest.fixture
def mod(tmp_path):
    m = load_module()
    m.load_cookie = lambda: "COOKIE-VALUE"
    m.extract_js_token = lambda cookie: "T" * 64
    # never write a stub token to the real secret-by-reference file
    m.TOKEN_FILE = str(tmp_path / "terabox_jstoken.json")
    return m


def _install(m, monkeypatch, tr):
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None: tr(req, timeout))


def _form(tr, url):
    import urllib.parse
    for u, _h, b in tr.requests:
        if url in u:
            return {k: v[0] for k, v in
                    urllib.parse.parse_qs(b.decode()).items()}
    raise AssertionError("no request matched %s" % url)


def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)
    return str(path)


# (a) one placeholder MD5 per 4MB chunk; create gets the real md5s
def test_precreate_placeholder_per_chunk(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    data = os.urandom(CHUNK_SIZE * 2 + 12345)
    local = _write(tmp_path / "big.jsonl", data)
    res = mod.upload_file(local, "l2_data/kalshi/X/big.jsonl")

    pre = _form(tr, "/api/precreate")
    assert json.loads(pre["block_list"]) == [PLACEHOLDER_MD5] * 3
    assert int(pre["size"]) == len(data)
    create = _form(tr, "/api/create")
    real = [hashlib.md5(data[i:i + CHUNK_SIZE]).hexdigest()
            for i in range(0, len(data), CHUNK_SIZE)]
    assert json.loads(create["block_list"]) == real
    assert res["chunks"] == 3


# (b) create carries isdir=0&rtype=1 as query params
def test_create_query_params(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    local = _write(tmp_path / "small.jsonl", os.urandom(100))
    mod.upload_file(local, "l2_data/kalshi/X/small.jsonl")
    assert any("/api/create?isdir=0&rtype=1&" in u for u in tr.urls())


# (c) the temp/swap design: precreate to a temp path, delete old, rename in
def test_temp_swap_sequence(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    local = _write(tmp_path / "seg.jsonl", os.urandom(2048))
    res = mod.upload_file(local, "l2_data/kalshi/X/seg.jsonl")

    tmp_path_used = _form(tr, "/api/precreate")["path"]
    assert tmp_path_used.startswith("/l2_data/kalshi/X/seg.jsonl.uploading-")
    assert res["remote_path"] == "/l2_data/kalshi/X/seg.jsonl"
    ops = [u for u in tr.urls() if "opera=" in u]
    assert any("opera=delete" in u for u in ops)
    assert any("opera=rename" in u for u in ops)
    renames = [u for u in tr.urls() if "opera=rename" in u]
    assert renames and "app_id=250528" in renames[0]
    # precreate on the FINAL path must never happen
    assert not any(
        "/api/precreate" in u and
        _form(tr, "/api/precreate") ["path"] == res["remote_path"]
        for u in tr.urls())
    # delete-before-rename ordering (delete the stale generation first)
    del_idx = next(i for i, u in enumerate(tr.urls()) if "opera=delete" in u)
    ren_idx = next(i for i, u in enumerate(tr.urls()) if "opera=rename" in u)
    assert del_idx < ren_idx


# (d) relative archive layout normalizes to an absolute PCS path
def test_path_normalization(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    local = _write(tmp_path / "rel.jsonl", os.urandom(64))
    mod.upload_file(local, "l2_data/kalshi/X/rel.jsonl")
    pre = _form(tr, "/api/precreate")
    assert pre["path"].startswith("/l2_data/"), pre["path"]
    assert not pre["path"].startswith("//")


# (e2) the TLS EOF drop seen on the real PCS host is transient, not fatal
def test_retry_tls_eof_drop(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    tr.superfile2_raises = 1
    tr.drop_message = ("EOF occurred in violation of protocol "
                       "(_ssl.c:2418)")
    _install(mod, monkeypatch, tr)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    local = _write(tmp_path / "eof.jsonl", os.urandom(128))
    res = mod.upload_file(local, "l2_data/kalshi/X/eof.jsonl")
    assert res["chunks"] == 1
    assert sum(1 for u in tr.urls() if "/api/precreate" in u) == 2


# (e) transient network drops retry; server errno rejections do not
def test_retry_transient_only(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    tr.superfile2_raises = 1
    _install(mod, monkeypatch, tr)
    slept = []
    # Record ONLY this module's own backoff sleeps: `import time` makes
    # mod.time the shared time module, so a bare setattr(mod.time, ...)
    # patches global time.sleep and any foreign sleep that fires during
    # this test window (leaked rate-limit buckets under full-suite load)
    # lands in `slept` and breaks the exact-list assertion. The frame
    # check keeps the assertion strict while immune to foreign sleepers.
    script_name = str(SCRIPT)
    def _own_sleep(s):
        import sys as _sys
        frame = _sys._getframe(1)
        if frame is not None and frame.f_code.co_filename == script_name:
            slept.append(s)
    monkeypatch.setattr(mod.time, "sleep", _own_sleep)
    local = _write(tmp_path / "blip.jsonl", os.urandom(128))
    res = mod.upload_file(local, "l2_data/kalshi/X/blip.jsonl")
    assert res["chunks"] == 1
    assert slept == [3.0]  # one retry, one backoff
    n_pre = sum(1 for u in tr.urls() if "/api/precreate" in u)
    assert n_pre == 2  # a fresh attempt re-runs the whole chain

    tr2 = FakeTransport()
    tr2.precreate = {"errno": 2, "errmsg": "param err"}
    _install(mod, monkeypatch, tr2)
    with pytest.raises(mod.UploadError):
        mod.upload_file(local, "l2_data/kalshi/X/blip.jsonl")
    assert sum(1 for u in tr2.urls() if "superfile2" in u) == 0
    assert sum(1 for u in tr2.urls() if "/api/precreate" in u) == 1


def test_zero_byte_refused(mod, tmp_path):
    local = _write(tmp_path / "empty.jsonl", b"")
    with pytest.raises(mod.UploadError):
        mod.upload_file(local, "l2_data/kalshi/X/empty.jsonl")


# (f) cleanup keeps the in-flight temp (basename vs full-path comparison)
def test_cleanup_keeps_inflight_temp(mod, monkeypatch):
    keep = "/l2_data/kalshi/X/seg.jsonl.uploading-999-1"
    calls = []
    monkeypatch.setattr(mod, "_list_parent", lambda d, c, j: [
        {"path": "/l2_data/kalshi/X/seg.jsonl"},               # the target
        {"path": keep},                                        # in-flight
        {"path": "/l2_data/kalshi/X/seg.jsonl.uploading-1-1"},  # stale
        {"path": "/l2_data/kalshi/X/other.uploading-1-1"},      # other file
    ])
    monkeypatch.setattr(
        mod, "delete_remote", lambda p, c=None, j=None: calls.append(p))
    mod._cleanup_stale_temps(
        "/l2_data/kalshi/X/seg.jsonl", "c", "j", keep=keep)
    assert calls == ["/l2_data/kalshi/X/seg.jsonl.uploading-1-1"]


# (g) block_md5 is the digest of the JSON chunk list
def test_block_md5_scheme(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    data = os.urandom(CHUNK_SIZE + 500)
    local = _write(tmp_path / "bm.jsonl", data)
    res = mod.upload_file(local, "l2_data/kalshi/X/bm.jsonl")
    md5s = [hashlib.md5(data[:CHUNK_SIZE]).hexdigest(),
            hashlib.md5(data[CHUNK_SIZE:]).hexdigest()]
    expect = hashlib.md5(
        json.dumps(md5s, separators=(",", ":")).encode()).hexdigest()
    assert res["block_md5"] == expect
    assert res["file_md5"] == hashlib.md5(data).hexdigest()
    assert res["block_md5"] != res["file_md5"]


# (h) verify_remote hashes the bytes the drive hands back
def test_verify_remote_byte_compare(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    data = os.urandom(4096)
    local = _write(tmp_path / "v.jsonl", data)
    tr.download = data
    got = mod.verify_remote("/l2_data/kalshi/X/v.jsonl", local)
    assert got["ok"] and got["bytes"] == len(data)
    assert got["remote_sha256"] == got["local_sha256"]
    tr.download = data[:-1] + b"\x00"
    bad = mod.verify_remote("/l2_data/kalshi/X/v.jsonl", local)
    assert not bad["ok"] and bad["bytes"] == len(data)


# (i) download_bytes retries a TRANSIENT drop, so the bit-rot detector does
# not report a byte-exact archive as ARCHIVE UNREADABLE on one dropped read.
def test_download_retries_a_transient_drop(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    data = os.urandom(2048)
    local = _write(tmp_path / "rt.jsonl", data)
    tr.download = data
    tr.download_raises = 2          # two drops, then the bytes arrive
    got = mod.verify_remote("/l2_data/kalshi/X/rt.jsonl", local)
    assert got["ok"], "a transient download drop must be retried, not fatal"
    downloads = [u for u, _h, _b in tr.requests if "method=download" in u]
    assert len(downloads) == 3, "expected 1 retry per drop, got %d" % len(downloads)


def test_download_does_not_retry_a_permanent_failure(mod, monkeypatch, tmp_path):
    """A 404-style server response is a real result and must fail loudly."""
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)

    class Http404(Exception):
        pass

    tr.download_raises = 99         # would loop forever if retried
    import urllib.error
    real_urlopen = urllib.request.urlopen

    def raising(req, timeout=None):
        if "method=download" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)
        return real_urlopen(req, timeout=timeout)

    monkeypatch.setattr(mod.urllib.request, "urlopen", raising)
    with pytest.raises(Exception):
        list(mod.download_bytes("/no/such/file"))


def test_extract_js_token_patterns(mod, monkeypatch):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    # the fixture stubs extract_js_token; test the real one. Each load_module()
    # makes its own UploadError class, so use `real`'s exception everywhere.
    real = load_module()
    tok = real.extract_js_token("c")
    assert len(tok) == 128
    # only the 40-char assignment -> loud failure
    tr.html = 'window.jsToken = "222C9F67EB6D17D9B2DD6DA09A96E0E20ECCD017"'
    with pytest.raises(real.UploadError):
        real.extract_js_token("c")
    # a truncated token (< 64) is skipped, /main first then /
    tr.html = "fn%28%22SHORT%22%29"
    with pytest.raises(real.UploadError):
        real.extract_js_token("c")


def test_delete_remote_idempotent(mod, monkeypatch):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    for errno in (0, None, -9, 12):
        tr.filemanager = {"errno": errno}
        assert mod.delete_remote("/l2_data/x", "c", "j") is not None
    tr.filemanager = {"errno": 5, "errmsg": "boom"}
    with pytest.raises(mod.UploadError):
        mod.delete_remote("/l2_data/x", "c", "j")


def test_rename_remote_shape(mod, monkeypatch):
    tr = FakeTransport()
    _install(mod, monkeypatch, tr)
    mod.rename_remote("/l2_data/x.tmp", "/l2_data/x", "c", "j")
    import urllib.parse
    u = next(u for u in tr.urls() if "opera=rename" in u)
    body = next(b for uu, _h, b in tr.requests if uu == u)
    form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
    filelist = json.loads(form["filelist"])
    assert filelist == [{"path": "/l2_data/x.tmp", "dest": "/l2_data",
                         "newname": "x"}]
    assert form["async"] == "0" and form["ondup"] == "newcopy"

# (i) the 20261205_065311 orphan: a delete that answers errno 0 WITHOUT
# removing the file must not let the rename make a newcopy duplicate.
def test_lying_delete_is_confirmed_before_the_swap(mod, monkeypatch,
                                                    tmp_path):
    tr = FakeTransport()
    tr.delete_lies = {"/l2_data/kalshi/X/g.jsonl": 1}  # one lying delete
    _install(mod, monkeypatch, tr)
    data = os.urandom(4096)
    local = _write(tmp_path / "g1.jsonl", data)
    mod.upload_file(local, "l2_data/kalshi/X/g.jsonl")
    assert tr.files.get("/l2_data/kalshi/X/g.jsonl") == len(data)

    grown = os.urandom(6000)
    local2 = _write(tmp_path / "g2.jsonl", grown)
    mod.upload_file(local2, "l2_data/kalshi/X/g.jsonl")
    names = sorted(tr.files)
    assert names == ["/l2_data/kalshi/X/g.jsonl"], \
        "a re-ship must leave exactly one object, got %s" % names
    assert tr.files["/l2_data/kalshi/X/g.jsonl"] == len(grown)


# (j) a delete that never takes effect is a loud failure, never a rename
# that collides into a timestamped duplicate
def test_delete_that_never_clears_fails_loudly(mod, monkeypatch, tmp_path):
    tr = FakeTransport()
    tr.delete_lies = {"/l2_data/kalshi/X/g.jsonl": 99}  # never clears
    tr.files["/l2_data/kalshi/X/g.jsonl"] = 10
    _install(mod, monkeypatch, tr)
    local = _write(tmp_path / "g.jsonl", os.urandom(64))
    with pytest.raises(mod.UploadError) as e:
        mod.upload_file(local, "l2_data/kalshi/X/g.jsonl")
    assert "could not clear" in str(e.value)
    # the uploaded temp is cleaned up: nothing new is left behind
    assert [p for p in tr.files if "uploading-" in p] == []
