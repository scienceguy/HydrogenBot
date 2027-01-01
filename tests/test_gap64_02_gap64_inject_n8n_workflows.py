"""Unit tests for inject_n8n_workflows.py (DRY, mocked clients/tmp dirs).

Focus (per dispatch): make_header_auth_credential and get_workflows. Plus the
pure builders/helpers the installer is built from: make_workflow (default /
ack_only / signed_command / settlement_processor branches), _load_json_workflows
(N3 JSON upsert with credential-id injection), _upsert_workflow (create-or-update
by name) and _prune_removed_workflows (managed-name filter, failure tolerance).

No network, keys, or services: N8nClient is never constructed; fake clients and
tmp dirs are used. The tool is loaded from the repo root via importlib.

Pinned gaps (current behavior, not waivered):
  * make_header_auth_credential("") yields an empty-valued credential; the
    builder validates nothing, main() guards the secret before calling it.
  * get_workflows() returns the module-level _WORKFLOWS_TEMPLATE object and the
    Trade supabase values are captured at IMPORT time, although the docstring
    says "evaluated at call time" - a docstring/behavior mismatch, pinned.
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


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "inject_n8n_workflows_gap64_02", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inj = _load_tool()


# ---------------------------------------------------------------- constants


def test_constants_routes_and_port():
    assert inj.CREDENTIAL_NAME == "SuperBot Webhook Auth"
    assert inj.HEADER_NAME == "X-Superbot-Key"
    assert inj.BRIDGE_PORT == os.environ.get("SUPERBOT_JOB_BRIDGE_PORT", "18712")
    assert inj.BRIDGE_ROUTES == {
        "superbot-backtest": "backtest",
        "superbot-collect": "collect",
        "superbot-coordinate": "coordinate",
        "superbot-control": "command",
    }


# ------------------------------------------------- make_header_auth_credential


def test_make_header_auth_credential_shape():
    assert inj.make_header_auth_credential("sekrit") == {
        "name": "SuperBot Webhook Auth",
        "type": "n8n-nodes-base.httpHeaderAuth",
        "data": {"name": "X-Superbot-Key", "value": "sekrit"},
    }


def test_make_header_auth_credential_empty_secret_boundary():
    # The builder validates nothing; main() guards the secret before calling it.
    cred = inj.make_header_auth_credential("")
    assert cred["data"]["value"] == ""
    assert cred["type"] == "n8n-nodes-base.httpHeaderAuth"


def test_make_header_auth_credential_distinct_secrets_same_shape():
    a = inj.make_header_auth_credential("a")
    b = inj.make_header_auth_credential("b")
    assert a["data"]["value"] == "a"
    assert b["data"]["value"] == "b"
    assert a["name"] == b["name"] == inj.CREDENTIAL_NAME
    assert a["type"] == b["type"] == "n8n-nodes-base.httpHeaderAuth"


# ------------------------------------------------------------ get_workflows


def test_get_workflows_five_definitions_and_types():
    wfs = inj.get_workflows()
    assert len(wfs) == 5
    by_path = {w["webhook_path"]: w for w in wfs}
    assert set(by_path) == {
        "superbot-backtest", "superbot-collect", "superbot-trade",
        "superbot-monitor", "superbot-coordinate",
    }
    assert all(w["node_name"] == w["name"] for w in wfs)
    assert by_path["superbot-trade"]["workflow_type"] == "settlement_processor"
    assert by_path["superbot-monitor"]["workflow_type"] == "ack_only"
    assert by_path["superbot-coordinate"]["workflow_type"] == "signed_command"
    # default python_script: no workflow_type key
    assert "workflow_type" not in by_path["superbot-backtest"]
    assert "workflow_type" not in by_path["superbot-collect"]


def test_get_workflows_trade_supabase_captured_at_import(monkeypatch):
    # _WORKFLOWS_TEMPLATE is built at import with os.environ.get(...), so the
    # Trade values freeze at import even though get_workflows()'s docstring
    # claims "evaluated at call time". Prove it by changing the env after the
    # module was imported: get_workflows() must not pick up the new values.
    trade = {w["webhook_path"]: w for w in inj.get_workflows()}["superbot-trade"]
    frozen_url, frozen_key = trade["supabase_url"], trade["supabase_key"]
    monkeypatch.setenv("SUPABASE_URL", "https://dynamic.example/sb")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "dynamic_key")
    again = {w["webhook_path"]: w for w in inj.get_workflows()}["superbot-trade"]
    assert (again["supabase_url"], again["supabase_key"]) == (frozen_url, frozen_key)
    # get_workflows() returns the template object itself (not a copy).
    assert inj.get_workflows() is inj._WORKFLOWS_TEMPLATE


def test_get_workflows_returns_template_and_lazy_attribute():
    assert inj.get_workflows() is inj._WORKFLOWS_TEMPLATE
    assert inj.WORKFLOWS is inj.get_workflows()  # module __getattr__ lazy path


def test_get_workflows_unknown_attribute_raises():
    with pytest.raises(AttributeError) as ei:
        inj.does_not_exist
    assert str(ei.value) == (
        "module 'inject_n8n_workflows' has no attribute 'does_not_exist'")


# ------------------------------------------------------------ make_workflow


def test_make_workflow_default_python_script_nodes():
    w = inj.make_workflow("N", "superbot-backtest", "N", credential_id="cid")
    assert [n["name"] for n in w["nodes"]] == [
        "N", "Run Job", "Respond to Webhook"]
    webhook = w["nodes"][0]
    assert webhook["parameters"]["httpMethod"] == "POST"
    assert webhook["parameters"]["path"] == "superbot-backtest"
    assert webhook["parameters"]["authentication"] == "headerAuth"
    assert webhook["credentials"] == {"httpHeaderAuth": {
        "id": "cid", "name": inj.CREDENTIAL_NAME}}
    bridge = w["nodes"][1]
    assert bridge["parameters"]["url"] == (
        f"http://127.0.0.1:{inj.BRIDGE_PORT}/backtest")
    assert bridge["parameters"]["jsonBody"] == "={{ JSON.stringify($json.body) }}"
    assert w["nodes"][2]["parameters"]["responseCode"] == "200"
    assert w["active"] is True
    assert w["settings"] == {} and w["staticData"] is None and w["pinData"] == {}


@pytest.mark.parametrize("path,outer", [
    ("superbot-backtest", True),
    ("superbot-collect", True),
    ("superbot-coordinate", False),
    ("superbot-control", False),
])
def test_make_workflow_outer_hmac_only_for_backtest_collect(path, outer):
    w = inj.make_workflow("N", path, "N", credential_id="cid")
    bridge = w["nodes"][1]
    assert bridge["parameters"]["url"] == (
        f"http://127.0.0.1:{inj.BRIDGE_PORT}/{inj.BRIDGE_ROUTES[path]}")
    names = [h["name"] for h in
             bridge["parameters"]["headerParameters"]["parameters"]]
    assert names[0] == "Content-Type"
    assert ("X-Superbot-Timestamp" in names) is outer
    expected_body = ("={{ JSON.stringify($json.body) }}" if outer
                     else "={{ JSON.stringify($json) }}")
    assert bridge["parameters"]["jsonBody"] == expected_body


def test_make_workflow_ack_only_has_no_bridge():
    w = inj.make_workflow("N", "superbot-monitor", "N",
                          workflow_type="ack_only", credential_id="cid")
    assert [n["name"] for n in w["nodes"]] == [
        "N", "Respond to Webhook"]
    assert w["nodes"][1]["parameters"]["responseBody"] == (
        "={{ {ok: true, received: $json.body} }}")
    assert w["connections"] == {"N": {"main": [[
        {"node": "Respond to Webhook", "type": "main", "index": 0}]]}}


def test_make_workflow_signed_command_verifies_before_bridge():
    w = inj.make_workflow("N", "superbot-coordinate", "N",
                          workflow_type="signed_command", credential_id="cid")
    assert [n["name"] for n in w["nodes"]] == [
        "N", "Verify Signature", "Run Job", "Respond to Webhook"]
    js = w["nodes"][1]["parameters"]["jsCode"]
    assert "replayed nonce" in js
    assert "timingSafeEqual" in js
    assert "stale timestamp" in js
    assert w["nodes"][2]["parameters"]["url"] == (
        f"http://127.0.0.1:{inj.BRIDGE_PORT}/coordinate")
    # coordinate is not an outer-HMAC route: the bridge forwards plain $json
    assert [h["name"] for h in w["nodes"][2]["parameters"]
            ["headerParameters"]["parameters"]] == ["Content-Type"]
    assert w["nodes"][2]["parameters"]["jsonBody"] == "={{ JSON.stringify($json) }}"
    # N -> Verify Signature -> Run Job -> Respond to Webhook; Respond is
    # terminal (not a source key). Set equality: key insertion order in the
    # builder's connections dict is an implementation detail, not the contract.
    assert set(w["connections"]) == {"N", "Verify Signature", "Run Job"}
    assert w["connections"]["N"]["main"][0][0]["node"] == "Verify Signature"
    assert w["connections"]["Verify Signature"]["main"][0][0]["node"] == "Run Job"
    assert w["connections"]["Run Job"]["main"][0][0]["node"] == "Respond to Webhook"


def test_make_workflow_settlement_processor_patches_orders():
    w = inj.make_workflow(
        "N", "superbot-trade", "N", workflow_type="settlement_processor",
        credential_id="cid", supabase_url="https://x.supabase.co/",
        supabase_key="key")
    assert [n["name"] for n in w["nodes"]] == [
        "N", "Update Order Settlement", "Respond to Webhook"]
    http = w["nodes"][1]
    assert http["parameters"]["method"] == "PATCH"
    # trailing slash stripped from the supabase base
    assert http["parameters"]["url"] == (
        "={{ 'https://x.supabase.co/rest/v1/orders?order_id=eq.'"
        " + $json.body.order_id }}")
    hdrs = {h["name"]: h["value"]
            for h in http["parameters"]["headerParameters"]["parameters"]}
    assert hdrs == {
        "apikey": "key",
        "Authorization": "Bearer key",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }
    # only the settlement facts the public table can hold
    assert http["parameters"]["jsonBody"] == (
        "={{ JSON.stringify({ status: $json.body.status,"
        " pnl_dollars: $json.body.pnl_dollars }) }}")
    assert w["connections"]["N"]["main"][0][0]["node"] == "Update Order Settlement"
    assert (w["connections"]["Update Order Settlement"]["main"][0][0]["node"]
            == "Respond to Webhook")


def test_make_workflow_settlement_strips_slashes_and_empty_base_boundary():
    w = inj.make_workflow(
        "N", "superbot-trade", "N", workflow_type="settlement_processor",
        credential_id="cid", supabase_url="https://x.supabase.co///",
        supabase_key="k")
    assert w["nodes"][1]["parameters"]["url"].startswith(
        "={{ 'https://x.supabase.co/rest/v1/orders")
    assert "//rest/v1" not in w["nodes"][1]["parameters"]["url"]
    empty = inj.make_workflow(
        "N", "superbot-trade", "N", workflow_type="settlement_processor",
        credential_id="cid", supabase_url="", supabase_key="")
    # builder does not validate; main() skips this workflow instead
    assert empty["nodes"][1]["parameters"]["url"] == (
        "={{ '/rest/v1/orders?order_id=eq.' + $json.body.order_id }}")


# ------------------------------------------------------------ helpers


def test_load_json_workflows_injects_credential_id_and_skips_non_json(
        tmp_path, monkeypatch):
    d = tmp_path / "wf"
    d.mkdir()
    (d / "a.json").write_text(json.dumps({
        "name": "A",
        "nodes": [{"credentials": {"httpHeaderAuth": {"name": "X"}}}]}))
    (d / "b.txt").write_text("ignore me")
    monkeypatch.setattr(inj, "WORKFLOWS_JSON_DIR", str(d))
    out = inj._load_json_workflows("cid")
    assert len(out) == 1
    assert out[0]["name"] == "A"
    assert out[0]["nodes"][0]["credentials"]["httpHeaderAuth"] == {
        "name": "X", "id": "cid"}
    monkeypatch.setattr(inj, "WORKFLOWS_JSON_DIR", str(d / "missing"))
    assert inj._load_json_workflows("cid") == []


class _FakeClient:
    def __init__(self, existing):
        self.existing = existing
        self.deleted = []

    def list_workflows(self, limit=250):
        return {"data": self.existing}

    def delete_workflow(self, workflow_id):
        self.deleted.append(workflow_id)


def test_prune_removed_workflows_deletes_only_managed_stale():
    fc = _FakeClient([
        {"id": "1", "name": "SuperBot Old"},
        {"id": "2", "name": "HydrogenBot Gone"},
        {"id": "3", "name": "Other Keep"},
        {"id": "4", "name": "SuperBot Keep"},
    ])
    inj._prune_removed_workflows(fc, {"SuperBot Keep"})
    assert fc.deleted == ["1", "2"]


def test_prune_removed_workflows_tolerates_list_and_delete_failures():
    class BadList:
        def list_workflows(self, limit=250):
            raise RuntimeError("boom")

    inj._prune_removed_workflows(BadList(), set())  # no raise

    class BadDelete(_FakeClient):
        def delete_workflow(self, workflow_id):
            raise RuntimeError("nope")

    inj._prune_removed_workflows(
        BadDelete([{"id": "9", "name": "SuperBot X"}]), set())  # no raise


class _UpsertClient:
    def __init__(self, existing):
        self.existing = existing
        self.creates = []
        self.updates = []
        self.active = []

    def get_workflow_by_name(self, name):
        return self.existing

    def create_workflow(self, definition):
        self.creates.append(definition)
        return {"id": "new"}

    def update_workflow(self, workflow_id, definition):
        self.updates.append((workflow_id, definition))

    def ensure_workflow_active(self, workflow_id):
        self.active.append(workflow_id)


def test_upsert_workflow_creates_when_absent():
    fc = _UpsertClient(None)
    inj._upsert_workflow(fc, {"name": "X"})
    assert len(fc.creates) == 1
    assert fc.updates == []
    assert fc.active == ["new"]


def test_upsert_workflow_updates_when_present():
    fc = _UpsertClient({"id": "42"})
    inj._upsert_workflow(fc, {"name": "X"})
    assert fc.creates == []
    assert fc.updates == [("42", {"name": "X"})]
    assert fc.active == ["42"]