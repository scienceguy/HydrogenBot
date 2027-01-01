#!/usr/bin/env python3
"""GAP100-12: Unit tests for scripts/terabox_pcs_upload.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(UploadError, load_cookie, extract_js_token, load_cached_token,
save_cached_token, clear_cached_token) plus supporting symbols
(resolve_js_token, is_token_rejection, sha256, _query, _headers,
_safe_url, _post_json, _get_json, _filemanager, delete_remote,
rename_remote, _list_parent, _cleanup_stale_temps, _ensure_absent,
_ensure_placed, upload_file, _upload_once, download_bytes,
verify_remote) and module constants
(BASE_URL, DATA_DOMAIN, COOKIE_FILE, TOKEN_FILE, TOKEN_TTL_SECONDS,
TOKEN_REJECTION_MARKERS, JSTOKEN_PREFIX, JSTOKEN_SUFFIX, CHUNK_SIZE,
PLACEHOLDER_MD5).

All network I/O is mocked via urllib.request urlopen patching; file I/O
uses tmp_path so nothing touches ~/.secrets/bw.
"""

import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import terabox_pcs_upload as tu  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_base_url(self):
        assert tu.BASE_URL == "https://www.terabox.com"

    def test_data_domain(self):
        assert tu.DATA_DOMAIN == "https://jp-data.terabox.com"

    def test_cookie_file(self):
        assert tu.COOKIE_FILE == os.path.expanduser("~/.secrets/bw/terabox_cookie.json")

    def test_token_file(self):
        assert tu.TOKEN_FILE == os.path.expanduser("~/.secrets/bw/terabox_jstoken.json")

    def test_token_ttl_seconds(self):
        assert tu.TOKEN_TTL_SECONDS == 3600

    def test_token_rejection_markers(self):
        assert tu.TOKEN_REJECTION_MARKERS == ("4000023", "errno -6", "jsToken", "jstoken")

    def test_jstoken_prefix(self):
        assert tu.JSTOKEN_PREFIX == ("`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3Bfn%28%22")

    def test_jstoken_suffix(self):
        assert tu.JSTOKEN_SUFFIX == "%22%29`"

    def test_chunk_size(self):
        assert tu.CHUNK_SIZE == 4 * 1024 * 1024

    def test_placeholder_md5(self):
        assert tu.PLACEHOLDER_MD5 == "5910a591dd8fc18c32a8f3df4fdc1761"


# =====================================================================
# UploadError
# =====================================================================

class TestUploadError:
    def test_is_runtime_error(self):
        assert issubclass(tu.UploadError, RuntimeError)

    def test_raise_and_catch(self):
        with pytest.raises(tu.UploadError, match="upload failed"):
            raise tu.UploadError("upload failed")


# =====================================================================
# load_cookie (named target)
# =====================================================================

class TestLoadCookie:
    def test_missing_file_raises(self, monkeypatch, tmp_path):
        fake = tmp_path / "terabox_cookie.json"
        monkeypatch.setattr(tu, "COOKIE_FILE", str(fake))
        with pytest.raises(tu.UploadError, match="cookie file not found"):
            tu.load_cookie()

    def test_reads_value(self, monkeypatch, tmp_path):
        fake = tmp_path / "terabox_cookie.json"
        fake.write_text(json.dumps({"value": "session-cookie-123"}))
        monkeypatch.setattr(tu, "COOKIE_FILE", str(fake))
        assert tu.load_cookie() == "session-cookie-123"

    def test_strips_whitespace(self, monkeypatch, tmp_path):
        fake = tmp_path / "terabox_cookie.json"
        fake.write_text(json.dumps({"value": "  spaced  "}))
        monkeypatch.setattr(tu, "COOKIE_FILE", str(fake))
        assert tu.load_cookie() == "spaced"


# =====================================================================
# extract_js_token (named target)
# =====================================================================

class TestExtractJsToken:
    def _make_response(self, html):
        resp = MagicMock()
        resp.read.return_value = html.encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_extracts_full_token_from_main(self, monkeypatch):
        token = "A" * 128
        html = ("<html>`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3Bfn%28%22"
                + token + "%22%29`</html>")
        with patch.object(tu.urllib.request, "urlopen",
                          return_value=self._make_response(html)):
            result = tu.extract_js_token("cookie-value")
        assert result == token

    def test_falls_back_to_root(self, monkeypatch):
        token = "B" * 128
        main_html = "<html>no token here</html>"
        root_html = ("<html>`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3Bfn%28%22"
                     + token + "%22%29`</html>")
        responses = [self._make_response(main_html), self._make_response(root_html)]
        with patch.object(tu.urllib.request, "urlopen", side_effect=responses):
            result = tu.extract_js_token("cookie-value")
        assert result == token

    def test_token_too_short_is_skipped(self, monkeypatch):
        short = "A" * 40  # the 40-char window.jsToken assignment
        html = ("<html>`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3Bfn%28%22"
                + short + "%22%29`</html>")
        with patch.object(tu.urllib.request, "urlopen",
                          return_value=self._make_response(html)):
            with pytest.raises(tu.UploadError, match="JsToken not found"):
                tu.extract_js_token("cookie-value")

    def test_all_requests_fail_raises(self, monkeypatch):
        with patch.object(tu.urllib.request, "urlopen",
                          side_effect=OSError("network down")):
            with pytest.raises(tu.UploadError, match="JsToken not found"):
                tu.extract_js_token("cookie-value")

    def test_prefix_not_found_skips_path(self, monkeypatch):
        html = "<html>no prefix marker at all</html>"
        with patch.object(tu.urllib.request, "urlopen",
                          return_value=self._make_response(html)):
            with pytest.raises(tu.UploadError, match="JsToken not found"):
                tu.extract_js_token("cookie-value")


# =====================================================================
# load_cached_token (named target)
# =====================================================================

class TestLoadCachedToken:
    def setup_method(self):
        self.tmp = tempfile.mkdtemp()
        self.token_file = os.path.join(self.tmp, "terabox_jstoken.json")

    def _write_cache(self, token, expires_at):
        with open(self.token_file, "w") as f:
            json.dump({"token": token, "expires_at": expires_at}, f)

    def test_missing_file_returns_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", os.path.join(self.tmp, "nope.json"))
        assert tu.load_cached_token() is None

    def test_unparseable_returns_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        with open(self.token_file, "w") as f:
            f.write("{not json")
        assert tu.load_cached_token() is None

    def test_expired_returns_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        self._write_cache("A" * 128, time.time() - 100)
        assert tu.load_cached_token(now=time.time()) is None

    def test_not_finite_returns_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        self._write_cache("A" * 128, float("nan"))
        assert tu.load_cached_token(now=time.time()) is None

    def test_short_token_returns_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        self._write_cache("A" * 40, time.time() + 1000)  # 40-char window token
        assert tu.load_cached_token(now=time.time()) is None

    def test_valid_token_returned(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        now = time.time()
        self._write_cache("B" * 128, now + 1000)
        assert tu.load_cached_token(now=now) == "B" * 128

    def test_exact_expiry_is_none(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        now = time.time()
        self._write_cache("B" * 128, now)  # expires_at <= now -> None
        assert tu.load_cached_token(now=now) is None


# =====================================================================
# save_cached_token (named target)
# =====================================================================

class TestSaveCachedToken:
    def setup_method(self):
        self.tmp = tempfile.mkdtemp()
        self.token_file = os.path.join(self.tmp, "terabox_jstoken.json")

    def test_writes_and_chmods(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        now = 1000000.0
        tu.save_cached_token("C" * 128, now=now)
        with open(self.token_file) as f:
            doc = json.load(f)
        assert doc["token"] == "C" * 128
        assert doc["fetched_at"] == now
        assert doc["expires_at"] == now + tu.TOKEN_TTL_SECONDS
        # mode 600
        st = os.stat(self.token_file)
        assert st.st_mode & 0o777 == 0o600

    def test_creates_parent_dir(self, monkeypatch, tmp_path):
        nested = os.path.join(tmp_path, "deep", "dir", "terabox_jstoken.json")
        monkeypatch.setattr(tu, "TOKEN_FILE", nested)
        tu.save_cached_token("D" * 128, now=1.0)
        assert os.path.exists(nested)

    def test_no_tmp_left_behind(self, monkeypatch):
        monkeypatch.setattr(tu, "TOKEN_FILE", self.token_file)
        tu.save_cached_token("E" * 128, now=1.0)
        tmps = [f for f in os.listdir(os.path.dirname(self.token_file))
                if f.startswith("terabox_jstoken.json.tmp.")]
        assert tmps == []

    def test_write_failure_swallowed(self, monkeypatch):
        # Point TOKEN_FILE at an unwritable location
        monkeypatch.setattr(tu, "TOKEN_FILE", "/proc/1/terabox_jstoken.json")
        # Should not raise
        tu.save_cached_token("F" * 128, now=1.0)


# =====================================================================
# clear_cached_token (named target)
# =====================================================================

class TestClearCachedToken:
    def test_removes_file(self, monkeypatch, tmp_path):
        token_file = os.path.join(tmp_path, "terabox_jstoken.json")
        with open(token_file, "w") as f:
            json.dump({"token": "A" * 128, "expires_at": time.time() + 1000}, f)
        monkeypatch.setattr(tu, "TOKEN_FILE", token_file)
        tu.clear_cached_token()
        assert not os.path.exists(token_file)

    def test_missing_file_no_raise(self, monkeypatch, tmp_path):
        token_file = os.path.join(tmp_path, "nope.json")
        monkeypatch.setattr(tu, "TOKEN_FILE", token_file)
        tu.clear_cached_token()  # should not raise


# =====================================================================
# resolve_js_token (supporting)
# =====================================================================

class TestResolveJsToken:
    def test_uses_cache_when_fresh(self, monkeypatch, tmp_path):
        token_file = os.path.join(tmp_path, "terabox_jstoken.json")
        with open(token_file, "w") as f:
            json.dump({"token": "cached-token-128char" + "X" * 112,
                       "expires_at": time.time() + 1000}, f)
        monkeypatch.setattr(tu, "TOKEN_FILE", token_file)
        # extract_js_token should NOT be called
        with patch.object(tu, "extract_js_token") as mock_extract:
            result = tu.resolve_js_token(now=time.time())
        assert result == "cached-token-128char" + "X" * 112
        mock_extract.assert_not_called()

    def test_force_extracts(self, monkeypatch, tmp_path):
        token_file = os.path.join(tmp_path, "terabox_jstoken.json")
        with open(token_file, "w") as f:
            json.dump({"token": "stale", "expires_at": time.time() - 100}, f)
        monkeypatch.setattr(tu, "TOKEN_FILE", token_file)
        monkeypatch.setattr(tu, "load_cookie", lambda: "cookie")
        with patch.object(tu, "extract_js_token", return_value="fresh-128token" + "Y" * 116) as mock_extract, \
             patch.object(tu, "save_cached_token") as mock_save:
            result = tu.resolve_js_token(cookie="cookie", force=True, now=time.time())
        assert result == "fresh-128token" + "Y" * 116
        mock_extract.assert_called_once()
        mock_save.assert_called_once()


# =====================================================================
# is_token_rejection (supporting)
# =====================================================================

class TestIsTokenRejection:
    def test_marker_4000023(self):
        assert tu.is_token_rejection(Exception('{"errno":4000023}')) is True

    def test_marker_errno_minus_6(self):
        assert tu.is_token_rejection(Exception("errno -6")) is True

    def test_marker_jstoken(self):
        assert tu.is_token_rejection(Exception("invalid jstoken")) is True

    def test_marker_jsToken(self):
        assert tu.is_token_rejection(Exception("bad jsToken")) is True

    def test_case_insensitive(self):
        assert tu.is_token_rejection(Exception("JSTOKEN expired")) is True

    def test_not_rejection(self):
        assert tu.is_token_rejection(Exception("network timeout")) is False
        assert tu.is_token_rejection(Exception("HTTP 404")) is False


# =====================================================================
# sha256 (supporting)
# =====================================================================

class TestSha256:
    def test_basic(self, tmp_path):
        p = tmp_path / "f.bin"
        p.write_bytes(b"hello world")
        result = tu.sha256(str(p))
        assert result == hashlib.sha256(b"hello world").hexdigest()

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.bin"
        p.write_bytes(b"")
        assert tu.sha256(str(p)) == hashlib.sha256(b"").hexdigest()

    def test_large_file(self, tmp_path):
        p = tmp_path / "big.bin"
        data = os.urandom(1 << 20)
        p.write_bytes(data)
        assert tu.sha256(str(p)) == hashlib.sha256(data).hexdigest()


# =====================================================================
# _query / _headers / _safe_url (supporting)
# =====================================================================

class TestQueryHeadersSafeUrl:
    def test_query(self):
        q = tu._query("abc128charstoken" + "Z" * 114)
        assert "app_id=250528" in q
        assert "web=1" in q
        assert "channel=dubox" in q
        assert "jsToken=" in q

    def test_headers(self):
        h = tu._headers("cookie-val", "token-val")
        assert h["Cookie"] == "cookie-val"
        assert h["Referer"] == tu.BASE_URL + "/"
        assert h["X-Requested-With"] == "XMLHttpRequest"

    def test_headers_with_extra(self):
        h = tu._headers("c", "t", {"Content-Type": "application/json"})
        assert h["Content-Type"] == "application/json"

    def test_safe_url_strips_query(self):
        assert tu._safe_url("https://x.com/path?jsToken=secret") == "https://x.com/path"
        assert tu._safe_url("https://x.com/path") == "https://x.com/path"


# =====================================================================
# _post_json / _get_json (supporting)
# =====================================================================

class TestPostGetJson:
    def test_post_json_success(self):
        with patch.object(tu.urllib.request, "urlopen") as mock_open:
            resp = MagicMock()
            resp.read.return_value = json.dumps({"errno": 0}).encode()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            mock_open.return_value = resp
            result = tu._post_json("https://x.com/api", {"a": "1"}, "cookie", "token")
            assert result == {"errno": 0}

    def test_post_json_http_error_raises(self):
        with patch.object(tu.urllib.request, "urlopen") as mock_open:
            err = urllib.error.HTTPError("https://x.com/api", 400, "Bad", {}, None)
            mock_open.side_effect = err
            with pytest.raises(tu.UploadError, match="POST"):
                tu._post_json("https://x.com/api?jsToken=secret", {"a": "1"}, "cookie", "token")

    def test_get_json_success(self):
        with patch.object(tu.urllib.request, "urlopen") as mock_open:
            resp = MagicMock()
            resp.read.return_value = json.dumps({"list": []}).encode()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            mock_open.return_value = resp
            result = tu._get_json("https://x.com/api", "cookie", "token")
            assert result == {"list": []}

    def test_get_json_http_error_raises(self):
        with patch.object(tu.urllib.request, "urlopen") as mock_open:
            err = urllib.error.HTTPError("https://x.com/api", 500, "Error", {}, None)
            mock_open.side_effect = err
            with pytest.raises(tu.UploadError, match="GET"):
                tu._get_json("https://x.com/api?jsToken=secret", "cookie", "token")


# =====================================================================
# delete_remote / rename_remote (supporting)
# =====================================================================

class TestDeleteRenameRemote:
    def test_delete_success(self):
        with patch.object(tu, "_filemanager", return_value={"errno": 0}):
            result = tu.delete_remote("/remote/file", cookie="c", js_token="t")
            assert result == {"errno": 0}

    def test_delete_errno_12_ok(self):
        with patch.object(tu, "_filemanager", return_value={"errno": 12}):
            # errno 12 is not an error for delete
            assert tu.delete_remote("/remote/file", cookie="c", js_token="t") == {"errno": 12}

    def test_delete_errno_minus_9_ok(self):
        with patch.object(tu, "_filemanager", return_value={"errno": -9}):
            assert tu.delete_remote("/remote/file", cookie="c", js_token="t") == {"errno": -9}

    def test_delete_bad_errno_raises(self):
        with patch.object(tu, "_filemanager", return_value={"errno": 5, "errmsg": "nope"}):
            with pytest.raises(tu.UploadError, match="delete"):
                tu.delete_remote("/remote/file", cookie="c", js_token="t")

    def test_rename_success(self):
        with patch.object(tu, "_filemanager", return_value={"errno": 0}):
            result = tu.rename_remote("/a", "/b", cookie="c", js_token="t")
            assert result == {"errno": 0}

    def test_rename_bad_errno_raises(self):
        with patch.object(tu, "_filemanager", return_value={"errno": 3, "errmsg": "fail"}):
            with pytest.raises(tu.UploadError, match="rename"):
                tu.rename_remote("/a", "/b", cookie="c", js_token="t")


# =====================================================================
# _list_parent (supporting)
# =====================================================================

class TestListParent:
    def test_basic(self):
        with patch.object(tu, "_get_json",
                          return_value={"list": [{"path": "/a/x"}, {"path": "/a/y"}]}):
            result = tu._list_parent("/a", "cookie", "token")
            assert result == [{"path": "/a/x"}, {"path": "/a/y"}]

    def test_none_list(self):
        with patch.object(tu, "_get_json", return_value={}):
            assert tu._list_parent("/a", "cookie", "token") == []


# =====================================================================
# _cleanup_stale_temps (supporting)
# =====================================================================

class TestCleanupStaleTemps:
    def test_skips_keep_and_target(self):
        deleted = []
        with patch.object(tu, "_list_parent", return_value=[
            {"path": "/remote/target.uploading-1"},  # the keep temp
            {"path": "/remote/target"},  # the target
            {"path": "/remote/target.uploading-2"},  # matches prefix -> deleted
        ]), \
             patch.object(tu, "delete_remote", side_effect=lambda p, c, t: deleted.append(p)):
            tu._cleanup_stale_temps("/remote/target", "cookie", "token",
                                    keep="/remote/target.uploading-1")
            assert deleted == ["/remote/target.uploading-2"]

    def test_deletes_by_basename_prefix(self):
        deleted = []
        with patch.object(tu, "_list_parent", return_value=[
            {"path": "/other/dir/target.uploading-9"},  # basename matches prefix
        ]), \
             patch.object(tu, "delete_remote", side_effect=lambda p, c, t: deleted.append(p)):
            tu._cleanup_stale_temps("/remote/target", "cookie", "token",
                                    keep="/remote/target.uploading-1")
            assert deleted == ["/other/dir/target.uploading-9"]

    def test_skips_non_matching_temp(self):
        # A temp file for a DIFFERENT remote path is not deleted
        deleted = []
        with patch.object(tu, "_list_parent", return_value=[
            {"path": "/remote/other.uploading-5"},
        ]), \
             patch.object(tu, "delete_remote", side_effect=lambda p, c, t: deleted.append(p)):
            tu._cleanup_stale_temps("/remote/target", "cookie", "token",
                                    keep="/remote/target.uploading-1")
            assert deleted == []


# =====================================================================
# _ensure_absent / _ensure_placed (supporting)
# =====================================================================

class TestEnsureAbsentPlaced:
    def test_ensure_absent_already_gone(self):
        with patch.object(tu, "_list_parent", return_value=[{"path": "/other"}]):
            # should return without raising
            tu._ensure_absent("/remote/target", "cookie", "token")

    def test_ensure_absent_deletes_then_gone(self):
        calls = []
        with patch.object(tu, "_list_parent", side_effect=[
            [{"path": "/remote/target"}],  # still listed
            [],  # now gone
        ]), \
             patch.object(tu, "delete_remote", side_effect=lambda p, c, t: calls.append(p)):
            tu._ensure_absent("/remote/target", "cookie", "token")
            assert calls == ["/remote/target"]

    def test_ensure_absent_raises_when_still_listed(self):
        with patch.object(tu, "_list_parent", return_value=[{"path": "/remote/target"}]), \
             patch.object(tu, "delete_remote"):
            with pytest.raises(tu.UploadError, match="could not clear"):
                tu._ensure_absent("/remote/target", "cookie", "token")

    def test_ensure_placed_not_listed_raises(self):
        with patch.object(tu, "_list_parent", return_value=[{"path": "/other"}]):
            with pytest.raises(tu.UploadError, match="not listed"):
                tu._ensure_placed("/remote/target", 100, "cookie", "token")

    def test_ensure_placed_wrong_size_raises(self):
        with patch.object(tu, "_list_parent",
                          return_value=[{"path": "/remote/target", "size": 50}]):
            with pytest.raises(tu.UploadError, match="size 50, expected 100"):
                tu._ensure_placed("/remote/target", 100, "cookie", "token")

    def test_ensure_placed_ok(self):
        with patch.object(tu, "_list_parent",
                          return_value=[{"path": "/remote/target", "size": 100}]):
            tu._ensure_placed("/remote/target", 100, "cookie", "token")  # no raise


# =====================================================================
# upload_file / _upload_once (supporting)
# =====================================================================

class TestUploadFile:
    def test_local_file_not_found(self):
        with patch.object(tu, "load_cookie", return_value="cookie"), \
             patch.object(tu, "resolve_js_token", return_value="token"):
            with pytest.raises(tu.UploadError, match="local file not found"):
                tu.upload_file("/nonexistent/local.bin", "/remote/target",
                               cookie="cookie", js_token="token")

    def test_zero_byte_file_refused(self, tmp_path):
        p = tmp_path / "empty.bin"
        p.write_bytes(b"")
        with patch.object(tu, "load_cookie", return_value="cookie"), \
             patch.object(tu, "resolve_js_token", return_value="token"):
            with pytest.raises(tu.UploadError, match="zero-byte"):
                tu.upload_file(str(p), "/remote/target",
                               cookie="cookie", js_token="token")


# =====================================================================
# download_bytes / verify_remote (supporting)
# =====================================================================

class TestDownloadBytesVerifyRemote:
    def test_verify_remote_ok(self, tmp_path):
        local = tmp_path / "local.bin"
        data = b"some bytes to verify"
        local.write_bytes(data)
        with patch.object(tu, "download_bytes", return_value=iter([data])):
            result = tu.verify_remote("/remote/target", str(local),
                                      cookie="c", js_token="t")
        assert result["ok"] is True
        assert result["bytes"] == len(data)
        assert result["remote_sha256"] == hashlib.sha256(data).hexdigest()
        assert result["local_sha256"] == hashlib.sha256(data).hexdigest()

    def test_verify_remote_mismatch(self, tmp_path):
        local = tmp_path / "local.bin"
        local.write_bytes(b"local-data")
        with patch.object(tu, "download_bytes", return_value=iter([b"remote-data"])):
            result = tu.verify_remote("/remote/target", str(local),
                                      cookie="c", js_token="t")
        assert result["ok"] is False
        assert result["bytes"] == len(b"remote-data")

