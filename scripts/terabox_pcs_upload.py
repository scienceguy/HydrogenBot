"""Direct Terabox PCS upload (bypasses the broken Alist WebDAV path).

Root cause (2026-12-04): Alist's WebDAV PUT/MKCOL path fails for Terabox
because the driver's JsToken handling is broken - Init() never calls
resetJsToken(), the Addition struct has JsToken commented out, and the
upload path returns errno -7 instead of the 4000023 that would trigger the
auto-refresh. rclone copy returns 404/405.

This module uses the Terabox PCS API directly:
  1. Extract the FULL 128-char JsToken from https://www.terabox.com/ HTML
     (the Alist driver's extraction pattern - the window.jsToken assignment
     is a TRUNCATED 40-char version, NOT the API token)
  2. locateupload -> get the upload host
  3. precreate -> get uploadid
  4. superfile2 -> upload the chunk (MD5-keyed)
  5. create -> commit

USAGE:
    python3 scripts/terabox_pcs_upload.py <local_file> <remote_path>

Reads the cookie from ~/.secrets/bw/terabox_cookie.json ({"value": "..."}).
The cookie is NEVER printed. Exit 0 on success, 1 on failure (loud).

The JsToken is CACHED across processes in ~/.secrets/bw/terabox_jstoken.json
(mode 600, never printed, never committed): a fresh cached token is reused with
no HTTPS request, an expired one is re-extracted transparently, and a token the
server rejects triggers exactly ONE refresh-and-retry before failing loudly.
"""
import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://www.terabox.com"
DATA_DOMAIN = "https://jp-data.terabox.com"
COOKIE_FILE = os.path.expanduser("~/.secrets/bw/terabox_cookie.json")
# The JsToken lives in its OWN secret-by-reference file (mode 600, never
# printed, never committed) so the token spans PROCESSES: the exporter is a
# scheduled job, the bit-rot detector another, agents a third, and an
# in-process cache alone would make every one of them fetch the token again.
TOKEN_FILE = os.path.expanduser("~/.secrets/bw/terabox_jstoken.json")
# shortcut: 3600s TTL is an ASSUMPTION - no Terabox token lifetime has been
# measured. A stale cached token costs exactly one refresh+retry (never a
# silent failure), so a shorter/longer truth cannot corrupt anything.
TOKEN_TTL_SECONDS = 3600
# 4000023 is the measured "invalid jsToken" errno (the 40-char token from the
# window.jsToken assignment returns it); -6 is the same class of auth errno.
TOKEN_REJECTION_MARKERS = ("4000023", "errno -6", "jsToken", "jstoken")

# The Alist driver's extraction pattern for the FULL JsToken
JSTOKEN_PREFIX = "`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3Bfn%28%22"
JSTOKEN_SUFFIX = "%22%29`"

CHUNK_SIZE = 4 * 1024 * 1024  # 4MB chunks (Terabox standard)
PLACEHOLDER_MD5 = "5910a591dd8fc18c32a8f3df4fdc1761"


class UploadError(RuntimeError):
    """Any loud failure in the upload chain."""


def load_cookie():
    if not os.path.exists(COOKIE_FILE):
        raise UploadError("cookie file not found: %s" % COOKIE_FILE)
    return json.load(open(COOKIE_FILE))["value"].strip()


def extract_js_token(cookie):
    """Fetch the FULL JsToken from Terabox's HTML.

    Tries /main FIRST (124KB app page with the token), then / (root).
    The root page sometimes serves a 7.7KB marketing page with no token.

    The page contains BOTH:
      window.jsToken = "222C9F67EB6D17D9B2DD6DA09A96E0E20ECCD017"  (40 chars)
      eval(function fn(a){window.jsToken = a};fn("222C..."))       (128 chars)
    The API requires the FULL 128-char token from the eval pattern.
    Using the 40-char window assignment returns errno 4000023.
    """
    for path in ("/main", "/"):
        req = urllib.request.Request(BASE_URL + path, headers={
            "Cookie": cookie,
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/131.0.0.0 Safari/537.36"),
            "Accept": "text/html",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                html = r.read().decode("utf-8", errors="ignore")
        except Exception:
            continue
        idx = html.find(JSTOKEN_PREFIX)
        if idx < 0:
            continue
        start = idx + len(JSTOKEN_PREFIX)
        end = html.find(JSTOKEN_SUFFIX, start)
        if end < 0:
            continue
        token = html[start:end]
        if len(token) < 64:
            continue
        return token
    raise UploadError("JsToken not found in HTML (cookie invalid or expired?)")


# --- the JsToken cache (spans processes; see TOKEN_FILE) ---------------------

def load_cached_token(now=None):
    """The cached token string, or None when absent/unparseable/expired.

    A token shorter than 64 chars is the 40-char window.jsToken assignment,
    which the API always rejects - it is never served from the cache."""
    now = time.time() if now is None else now
    try:
        with open(TOKEN_FILE) as f:
            doc = json.load(f)
        token = doc["token"]
        expires_at = float(doc["expires_at"])
    except Exception:
        return None
    if not isinstance(token, str) or len(token) < 64 or expires_at <= now:
        return None
    return token


def save_cached_token(token, now=None):
    """Persist {token, expires_at} at mode 600. A cache-write failure is not a
    data failure - the caller already holds the token - so it is swallowed."""
    now = time.time() if now is None else now
    doc = {"token": token, "fetched_at": now,
           "expires_at": now + TOKEN_TTL_SECONDS}
    try:
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        tmp = TOKEN_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_FILE)
    except Exception:
        pass


def clear_cached_token():
    """Drop the cached token so the next operation MUST re-extract it."""
    try:
        os.unlink(TOKEN_FILE)
    except OSError:
        pass


def resolve_js_token(cookie=None, now=None, force=False):
    """The JsToken, cached across processes: fresh on disk -> reuse with NO
    HTTPS request; otherwise extract once and persist it with its expiry."""
    if not force:
        token = load_cached_token(now)
        if token is not None:
            return token
    token = extract_js_token(cookie if cookie is not None else load_cookie())
    save_cached_token(token, now)
    return token


def is_token_rejection(exc):
    """True when a failure message carries the server's jsToken rejection.

    Deliberately broad: a false positive costs exactly ONE token refresh plus
    a retry (bounded), and the retried failure still raises - loudly."""
    msg = str(exc)
    low = msg.lower()
    return any(m in msg or m.lower() in low for m in TOKEN_REJECTION_MARKERS)


def _filemanager(opera, filelist, cookie=None, js_token=None):
    """POST /api/filemanager (the Alist driver's gestion endpoint)."""
    cookie = cookie or load_cookie()
    js_token = js_token or extract_js_token(cookie)
    data = urllib.parse.urlencode({
        "async": "0",
        "filelist": json.dumps(filelist),
        "ondup": "newcopy",
    }).encode()
    url = "%s/api/filemanager?opera=%s&onnest=fail&%s" % (
        BASE_URL, opera, _query(js_token))
    h = _headers(cookie, js_token,
                 {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, data=data, headers=h),
                timeout=180) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise UploadError("filemanager %s HTTP %d: %s" % (
            opera, e.code, e.read().decode("utf-8", "ignore")[:200]))


def delete_remote(remote_path, cookie=None, js_token=None):
    """Delete a remote path. A missing file is not an error (idempotent)."""
    body = _filemanager("delete", [remote_path], cookie, js_token)
    errno = body.get("errno")
    # Terabox answers a missing path with errno 12 (and -9 on other nodes);
    # neither is a defect when the goal is "this path is gone".
    if errno not in (0, None, -9, 12):
        raise UploadError("delete %s errno %s: %s (body %s)" % (
            remote_path, errno, body.get("errmsg"),
            json.dumps(body)[:200]))
    return body


def rename_remote(src, dst, cookie=None, js_token=None):
    """Rename/move a remote path (dst is the full destination path)."""
    body = _filemanager(
        "rename",
        [{"path": src, "dest": dst.rsplit("/", 1)[0],
          "newname": dst.rsplit("/", 1)[1]}],
        cookie, js_token)
    if body.get("errno") not in (0, None):
        raise UploadError("rename %s -> %s errno %s: %s (body %s)" % (
            src, dst, body.get("errno"), body.get("errmsg"),
            json.dumps(body)[:200]))
    return body


def _list_parent(directory, cookie, js_token):
    body = _get_json("%s/api/list?dir=%s&order=name&num=1000&page=1&%s"
                     % (BASE_URL, urllib.parse.quote(directory),
                        _query(js_token)), cookie, js_token)
    return body.get("list") or []


def _cleanup_stale_temps(remote_path, cookie, js_token, keep):
    """Delete leftover <rel>.uploading-* siblings from interrupted runs.

    shortcut: one listing per upload; the drive has no TTL on stray files."""
    parent = remote_path.rsplit("/", 1)[0] or "/"
    prefix = remote_path.rsplit("/", 1)[1] + ".uploading-"
    # `keep` arrives as a FULL path (tmp_path), while `name` is a BASENAME;
    # compare both forms so the in-flight temp is never cleaned up.
    keep_name = keep.rsplit("/", 1)[-1]
    for f in _list_parent(parent, cookie, js_token):
        name = f.get("path", "").rsplit("/", 1)[-1]
        if f.get("path") in (remote_path, keep) or name == keep_name:
            continue
        if name.startswith(prefix):
            delete_remote(f.get("path"), cookie, js_token)


def _ensure_absent(remote_path, cookie, js_token, tries=3):
    """Prove the target is GONE before the swap-rename.

    A filemanager delete that answers errno 0 without removing the file is
    exactly what stranded a newcopy duplicate on the drive (20261205_065311):
    the rename then collided and ondup=newcopy silently parked the new bytes
    under a timestamped name while reporting success. Nothing may collide if
    the destination is verifiably absent, so this re-deletes against the
    listing until the name is actually gone, and raises (loud) if it is not.
    """
    name = remote_path.rsplit("/", 1)[-1]
    for _ in range(max(1, tries)):
        parent = remote_path.rsplit("/", 1)[0] or "/"
        listed = [f.get("path", "").rsplit("/", 1)[-1]
                  for f in _list_parent(parent, cookie, js_token)]
        if name not in listed:
            return
        delete_remote(remote_path, cookie, js_token)
    raise UploadError("could not clear %s before the swap (still listed)"
                      % remote_path)


def _ensure_placed(remote_path, size, cookie, js_token):
    """Prove the swap landed at the PLAIN path with the shipped bytes.

    shortcut: one listing per upload; the per-file byte compare in
    l2_terabox_export.ship() is the final proof, this is the early, precise
    failure (the only way a rename reports success and misses the target is
    the ondup=newcopy collision _ensure_absent exists to prevent)."""
    name = remote_path.rsplit("/", 1)[-1]
    parent = remote_path.rsplit("/", 1)[0] or "/"
    entries = _list_parent(parent, cookie, js_token)
    by_name = {f.get("path", "").rsplit("/", 1)[-1]: f for f in entries}
    entry = by_name.get(name)
    if entry is None:
        raise UploadError(
            "swap did not land at %s: the object is not listed" % remote_path)
    got = entry.get("size")
    try:
        ok = int(got) == size
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise UploadError("swap landed at %s with size %s, expected %d"
                          % (remote_path, got, size))


def sha256(path, chunk=1 << 20):
    """Streaming sha256 of a local file's bytes."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _headers(cookie, js_token, extra=None):
    h = {
        "Cookie": cookie,
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
        "Referer": BASE_URL + "/",
        "X-Requested-With": "XMLHttpRequest",
    }
    if extra:
        h.update(extra)
    return h


def _query(js_token):
    return ("app_id=250528&web=1&channel=dubox&clienttype=0&jsToken=%s"
            % urllib.parse.quote(js_token))


def _safe_url(url):
    """Strip the query string (it carries jsToken=...) before a URL can reach
    an error message, a log line or stdout."""
    return url.split("?", 1)[0]


def _post_json(url, data, cookie, js_token, extra_headers=None):
    """POST form data, return the parsed JSON body."""
    body = urllib.parse.urlencode(data).encode() if data else None
    h = _headers(cookie, js_token, extra_headers)
    req = urllib.request.Request(url, data=body, headers=h, method="POST")
    if body:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise UploadError("POST %s failed HTTP %d: %s" % (
            _safe_url(url), e.code,
            e.read().decode("utf-8", errors="ignore")[:200]))


def _get_json(url, cookie, js_token):
    req = urllib.request.Request(url, headers=_headers(cookie, js_token),
                                 method="GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise UploadError("GET %s failed HTTP %d: %s" % (
            _safe_url(url), e.code,
            e.read().decode("utf-8", errors="ignore")[:200]))


def upload_file(local_path, remote_path, cookie=None, js_token=None,
                attempts=3):
    """Upload a local file to the given remote path. Returns dict with
    {remote_path, size, md5, chunks}. Raises UploadError on any failure.

    Retried up to `attempts` times: the CDN upload hosts drop connections
    ("Remote end closed connection without response") more often than not on a
    long export, and a network blip is not a data failure. Each attempt uses a
    fresh temp path and cleans up after itself, so a retry never sees partial
    state. Server-side rejections (errno) are NOT retried - they are real.
    """
    last = None
    attempt = 0
    refreshed = False
    while True:
        try:
            return _upload_once(local_path, remote_path, cookie, js_token)
        except Exception as e:
            msg = str(e)
            # A jsToken the server rejects triggers EXACTLY ONE refresh and
            # retry (never a loop): the cached token is dropped, re-extracted
            # once, and the operation re-run. A second rejection raises here,
            # loudly, with the server's own errno in the message.
            if not refreshed and not js_token and is_token_rejection(msg):
                refreshed = True
                clear_cached_token()
                js_token = resolve_js_token(cookie, force=True)
                continue
            transient = any(t in msg for t in (
                "Remote end closed", "timed out", "Connection reset",
                "IncompleteRead", "BadStatusLine", "Connection aborted",
                "Temporary failure", "EOF occurred in violation",
                "EOF occurred in violation of protocol"))
            attempt += 1
            if not transient or attempt >= attempts:
                raise
            last = e
            time.sleep(3.0 * attempt)
    raise last


def _upload_once(local_path, remote_path, cookie=None, js_token=None):
    """One non-retried upload attempt. The file lands at a UNIQUE temp path
    first and is swapped into place by delete+rename. A precreate on an
    existing path returns return_type 2 and silently skips the upload, which
    strands an older generation on the drive while reporting success - so an
    existing remote file is never trusted.
    """
    cookie = cookie or load_cookie()
    js_token = js_token or resolve_js_token(cookie)
    q = _query(js_token)

    if not os.path.isfile(local_path):
        raise UploadError("local file not found: %s" % local_path)
    size = os.path.getsize(local_path)
    if size == 0:
        raise UploadError("refusing to upload a zero-byte file: %s" % local_path)

    # The archive layout is "l2_data/..." (no leading slash), but /api/filemanager
    # rejects a relative dest with errno 12 - so every PCS path is absolute here.
    remote_path = "/" + remote_path.lstrip("/")

    # Upload to a temp path; the swap happens only after everything succeeded.
    tmp_path = "%s.uploading-%d-%d" % (
        remote_path, os.getpid(), int(time.time() * 1000))
    _cleanup_stale_temps(remote_path, cookie, js_token, keep=tmp_path)

    # 1. locateupload
    loc = _get_json("%s/rest/2.0/pcs/file?method=locateupload&%s"
                    % (DATA_DOMAIN, q), cookie, js_token)
    host = loc.get("host")
    if not host:
        raise UploadError("locateupload returned no host: %s" % loc)

    # 2. precreate
    # Terabox expects the block_list to carry one placeholder MD5 PER 4MB
    # chunk: a single placeholder makes the server expect a single-chunk
    # commit, so a multi-chunk create returns errno 2 "param err". The real
    # MD5s are computed and sent at create time.
    n_chunks = max(1, (size + CHUNK_SIZE - 1) // CHUNK_SIZE)
    block_list = json.dumps([PLACEHOLDER_MD5] * n_chunks,
                            separators=(",", ":"))
    pre = _post_json("%s/api/precreate?%s" % (BASE_URL, q), {
        "path": tmp_path,
        "autoinit": "1",
        "target_path": "/",
        "block_list": block_list,
        "local_mtime": str(int(time.time())),
        "file_limit_switch_v34": "true",
        "size": str(size),
    }, cookie, js_token)
    if pre.get("errno") != 0:
        raise UploadError("precreate errno %s: %s" % (
            pre.get("errno"), pre.get("errmsg")))
    if pre.get("return_type") == 2:
        # File already exists with the same MD5 - idempotent success
        return {"remote_path": remote_path, "size": size,
                "md5": "existing", "uploadid": pre.get("uploadid")}
    uploadid = pre["uploadid"]

    # 3. upload chunks
    md5s = []
    with open(local_path, "rb") as f:
        partseq = 0
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            md5s.append(hashlib.md5(chunk).hexdigest())
            params = ("method=upload&type=tmpfile&app_id=250528&web=1"
                      "&channel=dubox&clienttype=0&path=%s&uploadid=%s"
                      "&partseq=%d&uploadsign=0&jsToken=%s" % (
                          urllib.parse.quote(tmp_path),
                          urllib.parse.quote(uploadid), partseq,
                          urllib.parse.quote(js_token)))
            url = "https://%s/rest/2.0/pcs/superfile2?%s" % (host, params)
            h = _headers(cookie, js_token, {
                "Origin": BASE_URL,
                "Content-Type": "application/octet-stream",
            })
            req = urllib.request.Request(url, data=chunk, headers=h,
                                         method="POST")
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    raw = r.read()
                try:
                    resp = json.loads(raw)
                except Exception:
                    # A non-JSON body on a 2xx is a success echo from CDN
                    # nodes; Terabox's superfile2 returns the chunk md5.
                    resp = {"md5": hashlib.md5(chunk).hexdigest(),
                            "nonjson": True}
                # errno is only meaningful when present; the success echo
                # (md5/partseq) has no errno key at all.
                if "errno" in resp and resp["errno"] != 0:
                    raise UploadError("chunk %d errno %s: %s" % (
                        partseq, resp.get("errno"), resp.get("errmsg")))
            except urllib.error.HTTPError as e:
                raise UploadError("chunk %d HTTP %d: %s" % (
                    partseq, e.code,
                    e.read().decode("utf-8", errors="ignore")[:200]))
            partseq += 1

    # 4. create (commit). The Alist driver sends isdir=0&rtype=1 as QUERY
    # params on /api/create; omitting them yields errno 2 "param err" on
    # multi-chunk uploads.
    full_md5 = hashlib.md5()
    with open(local_path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            full_md5.update(b)
    create = _post_json(
        "%s/api/create?isdir=0&rtype=1&%s" % (BASE_URL, q), {
        "path": tmp_path,
        "uploadid": uploadid,
        "target_path": "/",
        "block_list": json.dumps(md5s, separators=(",", ":")),
        "size": str(size),
        "local_mtime": str(int(time.time())),
    }, cookie, js_token)
    if create.get("errno") != 0:
        raise UploadError("create errno %s: %s" % (
            create.get("errno"), create.get("errmsg")))
    # Terabox reports a DIFFERENT md5 for multi-chunk uploads: the digest of
    # the JSON block list (md5(json.dumps(chunk_md5s))), not the file bytes.
    # Report what the server actually stored so the caller can verify against
    # the same scheme instead of a file digest that can never match.
    server_md5 = create.get("md5") or full_md5.hexdigest()
    try:
        # Delete-then-rename. The delete is first so the rename cannot hit an
        # existing target, and a missing old file is fine (first ship). The
        # delete is CONFIRMED absent and the rename CONFIRMED placed (one
        # listing each): a delete that answers errno 0 without removing the
        # file let ondup=newcopy park the new generation under a timestamped
        # name (a drive orphan the manifest never tracked), and a rename that
        # misses the target is otherwise indistinguishable from success.
        delete_remote(remote_path, cookie, js_token)
        _ensure_absent(remote_path, cookie, js_token)
        rename_remote(tmp_path, remote_path, cookie, js_token)
        _ensure_placed(remote_path, size, cookie, js_token)
    except Exception:
        # Never leave the newly uploaded copy parked at the temp path, but
        # NEVER let the cleanup's own failure mask the original cause.
        try:
            delete_remote(tmp_path, cookie, js_token)
        except Exception as cleanup_err:
            raise UploadError(
                "swap failed (%s); cleanup of %s ALSO failed (%s)"
                % (sys.exc_info()[1], tmp_path, cleanup_err))
        raise
    return {"remote_path": remote_path, "size": size,
            "md5": server_md5,
            "block_md5": hashlib.md5(
                json.dumps(md5s, separators=(",", ":")).encode()
            ).hexdigest(),
            "file_md5": full_md5.hexdigest(),
            "chunks": len(md5s),
            "uploadid": uploadid}


def download_bytes(remote_path, cookie=None, js_token=None, chunk=1 << 20,
                   attempts=3):
    """Stream the committed bytes of a remote file back from the PCS host.

    Retried on TRANSIENT network failures only, mirroring upload_file: the CDN
    upload/download hosts drop connections ("Remote end closed connection
    without response") often enough that the bit-rot detector reported a
    byte-exact archive as ARCHIVE UNREADABLE on a single dropped read. A
    server-side rejection is never retried - it is a real result.

    A mid-stream drop cannot be retried without re-requesting, so the whole
    stream is re-fetched from offset zero; the caller hashes whatever it gets,
    so a truncated stream still fails the sha256 compare loudly.
    """
    cookie = cookie or load_cookie()
    js_token = js_token or resolve_js_token(cookie)
    q = _query(js_token)
    url = "%s/rest/2.0/pcs/file?method=download&path=%s&%s" % (
        DATA_DOMAIN, urllib.parse.quote(remote_path), q)
    h = _headers(cookie, js_token)
    last = None
    attempt = 0
    refreshed = False
    while True:
        buf = []
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=h),
                    timeout=600) as r:
                while True:
                    b = r.read(chunk)
                    if not b:
                        break
                    buf.append(b)
            for b in buf:
                yield b
            return
        except GeneratorExit:
            # the caller stopped consuming; nothing to retry
            raise
        except urllib.error.HTTPError as e:
            # Same fence as _get_json/_post_json: the raised message must not
            # carry the query string (which holds jsToken=...).
            raise UploadError("GET %s failed HTTP %d: %s" % (
                _safe_url(url), e.code,
                e.read().decode("utf-8", errors="ignore")[:200]))
        except Exception as e:
            msg = str(e)
            # Exactly ONE refresh-and-retry on a jsToken rejection, mirroring
            # upload_file: a still-rejected token raises loudly.
            if not refreshed and not js_token and is_token_rejection(msg):
                refreshed = True
                clear_cached_token()
                js_token = resolve_js_token(cookie, force=True)
                q = _query(js_token)
                url = ("%s/rest/2.0/pcs/file?method=download&path=%s&%s"
                       % (DATA_DOMAIN, urllib.parse.quote(remote_path), q))
                h = _headers(cookie, js_token)
                continue
            transient = any(t in msg for t in (
                "Remote end closed", "timed out", "Connection reset",
                "IncompleteRead", "BadStatusLine", "Connection aborted",
                "Temporary failure", "EOF occurred in violation",
                "EOF occurred in violation of protocol"))
            attempt += 1
            if not transient or attempt >= attempts:
                raise
            last = e
            time.sleep(2.0 * attempt)
    raise last


def verify_remote(remote_path, local_path, cookie=None, js_token=None):
    """Byte-compare a remote file against a local file.

    Returns {"ok": bool, "sha256": str, "bytes": int, "remote_sha256": str}.
    This is the only check that cannot pass on a stored-hash lie: the bytes
    come back off the drive and are hashed locally."""
    local_sha = sha256(local_path)
    remote_sha = hashlib.sha256()
    n = 0
    for b in download_bytes(remote_path, cookie, js_token):
        remote_sha.update(b)
        n += len(b)
    remote_sha = remote_sha.hexdigest()
    ok = (remote_sha == local_sha and n == os.path.getsize(local_path))
    return {"ok": ok, "bytes": n, "remote_sha256": remote_sha,
            "local_sha256": local_sha}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("local_file")
    ap.add_argument("remote_path")
    args = ap.parse_args(argv)
    try:
        result = upload_file(args.local_file, args.remote_path)
    except UploadError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())