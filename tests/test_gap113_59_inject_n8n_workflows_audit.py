"""GAP113-59: inject_n8n_workflows.py deep-edge audit.

Prior coverage (NOT duplicated): tests/test_gap64_02_gap64_inject_n8n_workflows.py
and tests/test_inject_n8n_workflows.py pin the builders, helpers, constants and
workflow JSON composition. This file pins only edges those left open.

DRY-only: no network/keys/services; N8nClient never constructed; fake clients.
ASCII-only source.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TOOL = ROOT / "inject_n8n_workflows.py"


def _load():
    spec = importlib.util.spec_from_file_location("inject_n8n_workflows_gap113_59", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inj = _load()


def test_bridge_node_unknown_path_raises_keyerror():
    with pytest.raises(KeyError):
        inj._bridge_node("does-not-exist")


def test_ensure_credential_returns_existing_id():
    class C:
        def __init__(self, creds):
            self.creds = creds
            self.created = None

        def _request(self, method, path, params=None, data=None):
            if method == "GET":
                return {"data": self.creds}
            self.created = data
            return {"id": "newcred"}

    c = C([{"name": inj.CREDENTIAL_NAME, "id": "exist-1"}])
    assert inj._ensure_credential(c, "sekrit") == "exist-1"
    assert c.created is None


def test_ensure_credential_creates_when_absent():
    class C:
        def __init__(self):
            self.created = None

        def _request(self, method, path, params=None, data=None):
            if method == "GET":
                return {"data": []}
            self.created = data
            return {"id": "newcred"}

    c = C()
    assert inj._ensure_credential(c, "sekrit") == "newcred"
    assert c.created["data"]["value"] == "sekrit"


def test_load_json_workflows_injects_only_missing_ids():
    import tempfile
    d = Path(tempfile.mkdtemp()) / "wf"
    d.mkdir()
    (d / "x.json").write_text(json.dumps({
        "name": "X",
        "nodes": [{"credentials": {
            "httpHeaderAuth": {"name": "X", "id": "already"},
            "other": {"name": "Y"},  # no id -> inject
            "scalar": "not-a-dict",
        }}],
    }))
    inj.WORKFLOWS_JSON_DIR = str(d)
    out = inj._load_json_workflows("cid")
    creds = out[0]["nodes"][0]["credentials"]
    assert creds["httpHeaderAuth"]["id"] == "already"
    assert creds["other"]["id"] == "cid"
    assert creds["scalar"] == "not-a-dict"


def test_load_json_workflows_missing_dir_returns_empty():
    inj.WORKFLOWS_JSON_DIR = "/no/such/dir/zzz"
    assert inj._load_json_workflows("cid") == []


def test_make_workflow_unknown_type_uses_default_branch():
    w = inj.make_workflow("N", "superbot-backtest", "N", workflow_type="bogus", credential_id="cid")
    assert [n["name"] for n in w["nodes"]] == ["N", "Run Job", "Respond to Webhook"]


def test_make_workflow_settlement_empty_base_produces_leading_slash():
    w = inj.make_workflow("N", "superbot-trade", "N", workflow_type="settlement_processor",
                          credential_id="cid", supabase_url="", supabase_key="")
    assert w["nodes"][1]["parameters"]["url"] == (
        "={{ '/rest/v1/orders?order_id=eq.' + $json.body.order_id }}")


def test_prune_only_managed_prefixes():
    deleted = []

    class C:
        def list_workflows(self, limit=250):
            return {"data": [
                {"id": "1", "name": "SuperBot A"},
                {"id": "2", "name": "HydrogenBot B"},
                {"id": "3", "name": "Unrelated C"},
            ]}

        def delete_workflow(self, wid):
            deleted.append(wid)

    inj._prune_removed_workflows(C(), set())
    assert deleted == ["1", "2"]


def test_main_returns_1_without_api_key(monkeypatch):
    monkeypatch.setattr(inj, "load_api_key", lambda: None)
    assert inj.main() == 1


def test_main_returns_1_without_secret(monkeypatch):
    monkeypatch.setattr(inj, "load_api_key", lambda: "key")
    import types
    fake = types.SimpleNamespace(static_key=lambda: "", preflight_control_secrets=lambda s: (True, ""))
    monkeypatch.setattr(inj, "n8n_webhook_auth", fake)
    monkeypatch.setattr(inj, "control", types.SimpleNamespace(allowed_senders=lambda: []))
    assert inj.main() == 1


def test_main_returns_1_on_preflight_failure(monkeypatch):
    import types
    monkeypatch.setattr(inj, "load_api_key", lambda: "key")
    fake_auth = types.SimpleNamespace(static_key=lambda: "secret", preflight_control_secrets=lambda s: (False, "bad"))
    monkeypatch.setattr(inj, "n8n_webhook_auth", fake_auth)
    monkeypatch.setattr(inj, "control", types.SimpleNamespace(allowed_senders=lambda: []))
    assert inj.main() == 1


def test_verify_js_contains_replay_and_timing_checks():
    assert "replayed nonce" in inj.VERIFY_JS
    assert "timingSafeEqual" in inj.VERIFY_JS
    assert "stale timestamp" in inj.VERIFY_JS
    assert "missing signed fields" in inj.VERIFY_JS


def test_workflows_lazy_attribute():
    assert inj.WORKFLOWS is inj.get_workflows()
    with pytest.raises(AttributeError):
        inj.totally_missing_attr