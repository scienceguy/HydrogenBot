"""Security regressions for scripts/job_bridge.py signed POST handling.

These tests prove timestamp freshness, replay protection after an HMAC check,
and body-length rejection without reading a truncated or duplicated body.
"""

import hashlib
import hmac
import os
import sys
import time
from collections import OrderedDict
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import n8n_coordination  # noqa: E402
import job_bridge  # noqa: E402


class FakeHeaders(dict):
    pass


class FakeRequest:
    def __init__(self, headers):
        self.headers = headers


class FakeRFile:
    def __init__(self, payload=b""):
        self.payload = payload
        self.read_count = 0

    def read(self, length):
        self.read_count += 1
        return self.payload[:length]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sign(secret, ts_ms, nonce, body):
    msg = f"{ts_ms}.{nonce}.{body}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


@pytest.fixture
def bridge_secret(monkeypatch):
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET", "test-bridge-secret")
    monkeypatch.delenv("SUPERBOT_JOB_BRIDGE_HMAC_SECRET", raising=False)
    monkeypatch.delenv("SUPERBOT_ALLOW_NO_HMAC", raising=False)


@pytest.fixture(autouse=True)
def isolated_nonce_store(monkeypatch, tmp_path):
    # The nonce store moved from a module-level OrderedDict to a file-backed
    # _NonceStore; point it at a throwaway file so replays cannot leak between tests.
    monkeypatch.setenv("SUPERBOT_NONCE_STORE_FILE", str(tmp_path / "nonces.json"))
    monkeypatch.setattr(job_bridge, "_NONCE_STORE", n8n_coordination._NonceStore())


def test_valid_ms_request_passes(bridge_secret):
    ts_ms = _now_ms()
    nonce = "abcdef0123456789"
    body = "{}"
    sig = _sign("test-bridge-secret", ts_ms, nonce, body)
    req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": sig,
    }))
    assert job_bridge._verify_hmac(req, body.encode()) is True


def test_future_and_stale_timestamps_are_rejected(bridge_secret):
    now = _now_ms()
    for ts_ms in (now - 120_000, now + 120_000):
        nonce = "abcdef0123456789"
        body = "{}"
        sig = _sign("test-bridge-secret", ts_ms, nonce, body)
        req = FakeRequest(FakeHeaders({
            "X-Superbot-Timestamp": str(ts_ms),
            "X-Superbot-Nonce": nonce,
            "X-Superbot-Signature": sig,
        }))
        assert job_bridge._verify_hmac(req, body.encode()) is False


def test_replayed_signed_request_is_rejected(bridge_secret):
    ts_ms = _now_ms()
    nonce = "abcdef0123456789"
    body = "{}"
    sig = _sign("test-bridge-secret", ts_ms, nonce, body)
    req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": sig,
    }))
    assert job_bridge._verify_hmac(req, body.encode()) is True
    # Exact replay: same timestamp, nonce, signature.
    assert job_bridge._verify_hmac(req, body.encode()) is False


def test_bad_signature_does_not_poison_fresh_nonce(bridge_secret):
    ts_ms = _now_ms()
    nonce = "abcdef0123456789"
    body = "{}"
    bad_req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": "0" * 64,
    }))
    assert job_bridge._verify_hmac(bad_req, body.encode()) is False
    good_req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": _sign("test-bridge-secret", ts_ms, nonce, body),
    }))
    assert job_bridge._verify_hmac(good_req, body.encode()) is True


def test_bridge_specific_secret_env_is_supported(monkeypatch):
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("SUPERBOT_JOB_BRIDGE_HMAC_SECRET", "route-secret")
    ts_ms = _now_ms()
    nonce = "abcdef0123456789"
    body = "{}"
    sig = _sign("route-secret", ts_ms, nonce, body)
    req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": sig,
    }))
    assert job_bridge._verify_hmac(req, body.encode()) is True


def test_missing_secret_is_rejected_even_with_legacy_dev_override(monkeypatch):
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("SUPERBOT_JOB_BRIDGE_HMAC_SECRET", raising=False)
    monkeypatch.delenv("SUPERBOT_ALLOW_NO_HMAC", raising=False)
    req = FakeRequest(FakeHeaders({
        "X-Superbot-Timestamp": str(_now_ms()),
        "X-Superbot-Nonce": "abcdef0123456789",
        "X-Superbot-Signature": "0" * 64,
    }))
    assert job_bridge._verify_hmac(req, b"") is False
    # The legacy SUPERBOT_ALLOW_NO_HMAC dev override no longer bypasses
    # authentication: with no secret configured the bridge must fail closed.
    monkeypatch.setenv("SUPERBOT_ALLOW_NO_HMAC", "1")
    assert job_bridge._verify_hmac(req, b"") is False


def _post_request(headers, payload):
    rfile = FakeRFile(payload)

    class FakeHandler:
        pass

    handler = FakeHandler()
    handler.headers = FakeHeaders(headers)
    handler.path = "/command"
    handler.rfile = rfile
    handler.response = None

    def _json(code, data):
        handler.response = (code, data)

    handler._json = _json  # noqa: SLF001 - test double for HTTP helper
    return handler, rfile


def test_post_reads_body_exactly_once_and_rejects_oversize(monkeypatch, bridge_secret):
    monkeypatch.setattr(job_bridge, "run_route", lambda *a, **k: {"ok": True, "result": {}})
    ts_ms = _now_ms()
    nonce = "abcdef0123456789"
    body = "{}"
    sig = _sign("test-bridge-secret", ts_ms, nonce, body)
    handler, rfile = _post_request({
        "Host": f"{job_bridge.HOST}:{job_bridge.PORT}",
        "Content-Length": str(len(body)),
        "X-Superbot-Timestamp": str(ts_ms),
        "X-Superbot-Nonce": nonce,
        "X-Superbot-Signature": sig,
    }, body.encode())
    job_bridge._Handler.do_POST(handler)
    assert handler.response == (200, {"ok": True, "result": {}})
    assert rfile.read_count == 1

    handler, rfile = _post_request({
        "Host": f"{job_bridge.HOST}:{job_bridge.PORT}",
        "Content-Length": str(job_bridge.MAX_BODY_SIZE + 1),
    }, b"{}")
    job_bridge._Handler.do_POST(handler)
    assert handler.response[0] == 413
    assert rfile.read_count == 0

    handler, rfile = _post_request({
        "Host": f"{job_bridge.HOST}:{job_bridge.PORT}",
        "Content-Length": "-1",
    }, b"{}")
    job_bridge._Handler.do_POST(handler)
    assert handler.response[0] == 400
    assert rfile.read_count == 0


# --- Gamma preflight asserts, 2026-12-04 (pinned here, no new file) ----------
# The drift that actually shipped: the /opt bridge defaulted to the dead legacy
# port (guarded by tests/test_job_bridge_port.py) and lacked the J7 fail-closed
# body cap; the live unit masks both with an explicit drop-in. If any assert
# below fails, the mask drifted - do not trust the bridge until it is re-pinned.

REPO_ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SRC = REPO_ROOT / "scripts" / "job_bridge.py"
UNIT_FILE = Path("/etc/systemd/system/hydrogenbot-job-bridge.service")
UNIT_DROPIN = Path(
    "/etc/systemd/system/hydrogenbot-job-bridge.service.d/zz-p1-repoint.conf"
)
OPT_PREFLIGHT = Path("/opt/hydrogenbot-job-bridge/scripts/hydrogenbot_bridge_preflight.py")


def _bridge_src():
    return BRIDGE_SRC.read_text(encoding="utf-8")


def test_bridge_port_defaults_to_18712():
    src = _bridge_src()
    assert 'SUPERBOT_JOB_BRIDGE_PORT", "18712")' in src
    assert job_bridge.PORT == 18712
    assert job_bridge.HOST == "127.0.0.1"


def test_body_cap_is_fail_closed():
    src = _bridge_src()
    assert "str(1 << 20)))  # 1 MiB default" in src
    assert job_bridge.MAX_BODY_SIZE == 1 << 20
    assert "body too large" in src
    assert "self._json(413" in src


def test_repo_has_no_preflight_and_opt_expects_its_own_root():
    assert not list(REPO_ROOT.glob("scripts/*preflight*"))
    src = OPT_PREFLIGHT.read_text(encoding="utf-8")
    assert OPT_PREFLIGHT.is_file()
    assert 'BRIDGE_ROOT = Path("/opt/hydrogenbot-job-bridge")' in src
    assert "job_bridge.BASE_DIR == BRIDGE_ROOT" in src


def test_opt_preflight_still_enforces_the_invariants():
    if not OPT_PREFLIGHT.is_file():
        pytest.skip("the /opt preflight is a deployment fact, not a repo fact")
    src = OPT_PREFLIGHT.read_text(encoding="utf-8")
    assert "job_bridge.PORT == 18712" in src
    assert 'job_bridge.HOST == "127.0.0.1"' in src
    assert "job_bridge.BASE_DIR == BRIDGE_ROOT" in src


def test_live_unit_mask_is_explicit():
    if not (UNIT_FILE.is_file() and UNIT_DROPIN.is_file()):
        pytest.skip("the live unit and its drop-in are deployment facts")
    unit_src = UNIT_FILE.read_text(encoding="utf-8")
    dropin_src = UNIT_DROPIN.read_text(encoding="utf-8")
    assert "SUPERBOT_JOB_BRIDGE_PORT=18712" in unit_src
    assert "\nExecStart=\n" in dropin_src
    assert "/tmp/opencode/HydrogenBot/scripts/job_bridge.py" in dropin_src
    assert "WorkingDirectory=/tmp/opencode/HydrogenBot" in dropin_src
    assert "PrivateTmp=false" in dropin_src
    envfile = Path("/etc/hydrogenbot/job-bridge.env")
    if envfile.exists():
        for line in envfile.read_text(encoding="utf-8").splitlines():
            if line.startswith("SUPERBOT_JOB_BRIDGE_PORT="):
                assert line.strip() == "SUPERBOT_JOB_BRIDGE_PORT=18712"


def test_repo_bridge_does_not_import_the_opt_tree():
    # Comments may mention the legacy /opt paths; only real wiring counts.
    code = "\n".join(
        line for line in _bridge_src().splitlines() if not line.lstrip().startswith("#")
    )
    for banned in ("/opt/hydrogenbot-job-bridge", "/opt/superbot", "sys.path.insert"):
        assert banned not in code, banned