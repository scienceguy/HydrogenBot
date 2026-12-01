"""Execute the generated n8n signature verifier with Node, without n8n."""

import base64
import json
import subprocess
import time
from pathlib import Path

import inject_n8n_workflows
import n8n_webhook_auth
import pytest
import config


@pytest.fixture(autouse=True)
def _secrets(monkeypatch):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", "n4-test-secret",
                        raising=False)
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR",
                       "n4-test-secret-OPERATOR")


def _run_verify(payload, env, static_data=None, static_data_error=False):
    driver = r"""
const fs = require('fs');
const vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = Buffer.from(input.code, 'base64').toString('utf8');
const sd = input.staticData || {};
const context = {
  $json: input.payload,
  $env: input.env || {},
  $getWorkflowStaticData: () => {
    if (input.staticDataError) throw new Error('store unavailable');
    return sd;
  },
  require, Buffer, Date, JSON,
};
try {
  vm.runInNewContext('(function(){' + code + '})()', context);
  console.log(JSON.stringify({ok: true, staticData: sd}));
} catch (e) {
  console.log(JSON.stringify({ok: false, error: e.message, staticData: sd}));
}
"""
    request = {
        "code": base64.b64encode(
            inject_n8n_workflows.VERIFY_JS.encode()).decode(),
        "payload": payload,
        "env": env,
        "staticData": static_data or {},
        "staticDataError": static_data_error,
    }
    proc = subprocess.run(
        ["node", "-e", driver], input=json.dumps(request),
        capture_output=True, text=True, timeout=10, check=True)
    return json.loads(proc.stdout)


def _control_payload(identity="operator"):
    ts = str(int(time.time() * 1000))
    nonce = "identity-check"
    body = {"command": "pause_entries", "agent_id": identity}
    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    return ts, nonce, body, raw


def _valid_control_envelope():
    ts, nonce, body, raw = _control_payload()
    sig = n8n_webhook_auth.sign_body(ts, nonce, raw, identity="operator")
    return ts, nonce, raw, {"body": body, "headers": {
        "x-superbot-timestamp": ts, "x-superbot-nonce": nonce,
        "x-superbot-signature": sig}}


@pytest.mark.parametrize("filename", [
    "superbot-control.json", "superbot-coordinate.json",
    "superbot-critical-alert.json",
])
def test_installed_workflow_uses_exact_shared_verifier(filename):
    root = Path(inject_n8n_workflows.__file__).resolve().parent
    workflow = json.loads((root / "n8n" / "workflows" / filename).read_text())
    verifier = next(node for node in workflow["nodes"]
                    if "seenNonces" in node.get("parameters", {}).get("jsCode", ""))
    assert verifier["parameters"]["jsCode"] == inject_n8n_workflows.VERIFY_JS


def test_verify_js_control_rejects_global_key_identity_spoof():
    ts, nonce, body, raw = _control_payload()
    sig = n8n_webhook_auth.sign_body(ts, nonce, raw)
    payload = {"body": body, "headers": {
        "x-superbot-timestamp": ts, "x-superbot-nonce": nonce,
        "x-superbot-signature": sig}}
    result = _run_verify(payload, {"SUPERBOT_WEBHOOK_SECRET": "n4-test-secret"})
    assert result["ok"] is False
    assert result["staticData"].get("seenNonces", {}) == {}


def test_verify_js_control_accepts_identity_specific_key():
    ts, nonce, body, raw = _control_payload()
    sig = n8n_webhook_auth.sign_body(ts, nonce, raw, identity="operator")
    payload = {"body": body, "headers": {
        "x-superbot-timestamp": ts, "x-superbot-nonce": nonce,
        "x-superbot-signature": sig}}
    result = _run_verify(
        payload, {"SUPERBOT_WEBHOOK_SECRET_OPERATOR": "n4-test-secret-OPERATOR"})
    assert result["ok"] is True


def test_verify_js_bad_signature_does_not_consume_or_evict_nonce():
    _ts, nonce, raw, payload = _valid_control_envelope()
    now = int(time.time() * 1000)
    static_data = {"seenNonces": {f"{i:08x}": now for i in range(4096)}}
    bad_payload = json.loads(json.dumps(payload))
    bad_payload["headers"]["x-superbot-signature"] = "0" * 64
    env = {"SUPERBOT_WEBHOOK_SECRET": "n4-test-secret-OPERATOR",
           "SUPERBOT_WEBHOOK_SECRET_OPERATOR": "n4-test-secret-OPERATOR"}

    bad = _run_verify(bad_payload, env, static_data)
    assert bad["ok"] is False
    assert bad["staticData"] == static_data

    good = _run_verify(payload, env, bad["staticData"])
    assert good["ok"] is True
    assert nonce in good["staticData"]["seenNonces"]
    assert len(good["staticData"]["seenNonces"]) <= 4096


def test_verify_js_prunes_expired_valid_nonces():
    _ts, nonce, _raw, payload = _valid_control_envelope()
    static_data = {"seenNonces": {"old00": 1, "old01": 2}}
    result = _run_verify(
        payload, {"SUPERBOT_WEBHOOK_SECRET": "n4-test-secret-OPERATOR",
                  "SUPERBOT_WEBHOOK_SECRET_OPERATOR": "n4-test-secret-OPERATOR"},
        static_data)
    assert result["ok"] is True
    assert set(result["staticData"]["seenNonces"]) == {nonce}


def test_verify_js_nonce_store_failure_fails_closed():
    _ts, _nonce, _raw, payload = _valid_control_envelope()
    result = _run_verify(
        payload, {"SUPERBOT_WEBHOOK_SECRET": "n4-test-secret-OPERATOR",
                  "SUPERBOT_WEBHOOK_SECRET_OPERATOR": "n4-test-secret-OPERATOR"},
        static_data_error=True)
    assert result["ok"] is False
