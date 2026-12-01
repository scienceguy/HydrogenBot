"""Tests for inject_n8n_workflows.py — workflow JSON construction only.

make_workflow() is pure; no n8n server is touched here. The installer's
end-to-end behaviour (idempotent create/update, headerAuth on every webhook,
refusal without a secret, no SQLite anywhere) lives in
test_n1_webhook_auth.py against a fake REST server.
"""
import json
from pathlib import Path

import pytest

import inject_n8n_workflows as inj


def test_python_script_workflow_shape():
    wf = inj.make_workflow(
        "HydrogenBot Backtest", "superbot-backtest", "HydrogenBot Backtest",
        "python_script", python_script="/tmp/backtest.py", python_args="--quick",
        credential_id="cred-1")
    types = [n["type"] for n in wf["nodes"]]
    assert "n8n-nodes-base.webhook" in types
    # H5: no shell — the job runs through the loopback bridge
    assert "n8n-nodes-base.executeCommand" not in types
    assert "n8n-nodes-base.httpRequest" in types
    assert "n8n-nodes-base.code" not in types
    assert "n8n-nodes-base.respondToWebhook" in types
    bridge = next(n for n in wf["nodes"] if n["name"] == "Run Job")
    assert bridge["parameters"]["url"].endswith("/backtest")
    assert bridge["parameters"]["method"] == "POST"
    conns = wf["connections"]
    assert set(conns) == {"HydrogenBot Backtest", "Run Job"}
    # targets must be node NAMES, not ids (n8n resolves by name)
    assert conns["HydrogenBot Backtest"]["main"][0][0]["node"] == "Run Job"
    assert conns["Run Job"]["main"][0][0]["node"] == "Respond to Webhook"
    # the webhook node carries the headerAuth credential and the path
    webhook = wf["nodes"][0]
    assert webhook["parameters"]["path"] == "superbot-backtest"
    assert webhook["parameters"]["authentication"] == "headerAuth"
    assert webhook["credentials"]["httpHeaderAuth"]["id"] == "cred-1"


@pytest.mark.parametrize("filename,slug", [
    ("superbot-backtest.json", "superbot-backtest"),
    ("superbot-data-collect.json", "superbot-collect"),
    ("superbot-control.json", "superbot-control"),
    ("superbot-coordinate.json", "superbot-coordinate"),
])
def test_installed_bridge_composition_matches_builder(filename, slug):
    root = Path(inj.__file__).resolve().parent
    workflow = json.loads((root / "n8n" / "workflows" / filename).read_text())
    installed = next(node for node in workflow["nodes"]
                     if node.get("id") == "node_bridge")
    expected = inj._bridge_node(slug)["parameters"]
    for key in ("method", "url", "sendHeaders", "headerParameters",
                "sendBody", "specifyBody", "jsonBody"):
        assert installed["parameters"][key] == expected[key]


def test_backtest_bridge_forwards_signed_bytes_and_headers():
    node = inj._bridge_node("superbot-backtest")
    params = node["parameters"]
    headers = {p["name"]: p["value"]
               for p in params["headerParameters"]["parameters"]}
    assert params["jsonBody"] == "={{ JSON.stringify($json.body) }}"
    assert headers["X-Superbot-Timestamp"] == (
        "={{ $json.headers['x-superbot-timestamp'] }}")
    assert headers["X-Superbot-Nonce"] == "={{ $json.headers['x-superbot-nonce'] }}"
    assert headers["X-Superbot-Signature"] == (
        "={{ $json.headers['x-superbot-signature'] }}")


def test_settlement_workflow_uses_http_request():
    wf = inj.make_workflow(
        "HydrogenBot Trade", "superbot-trade", "HydrogenBot Trade",
        "settlement_processor", credential_id="cred-1",
        supabase_url="https://example.supabase.co", supabase_key="service-key")
    types = [n["type"] for n in wf["nodes"]]
    assert "n8n-nodes-base.httpRequest" in types
    assert "n8n-nodes-base.code" not in types
    assert wf["nodes"][0]["parameters"]["path"] == "superbot-trade"


def test_monitor_workflow_is_ack_only_no_subprocess():
    # A monitor ping must never spawn trader.py — that would run a second
    # cycle able to place orders once DRY_RUN is false.
    wf = inj.make_workflow(
        "HydrogenBot Monitor", "superbot-monitor", "HydrogenBot Monitor",
        "ack_only", credential_id="cred-1")
    types = [n["type"] for n in wf["nodes"]]
    assert "n8n-nodes-base.executeCommand" not in types
    assert "n8n-nodes-base.webhook" in types
    assert "n8n-nodes-base.respondToWebhook" in types


def test_coordinate_workflow_verifies_before_any_side_effect():
    wf = inj.make_workflow(
        "HydrogenBot Coordinate", "superbot-coordinate", "HydrogenBot Coordinate",
        "signed_command", python_script="/opt/superbot/n8n_coordination.py",
        python_args="", credential_id="cred-1")
    names = [n["name"] for n in wf["nodes"]]
    assert names == ["HydrogenBot Coordinate", "Verify Signature",
                     "Run Job", "Respond to Webhook"]
    verify = wf["nodes"][1]
    assert verify["type"] == "n8n-nodes-base.code"
    assert "createHmac" in verify["parameters"]["jsCode"]
    # H5: the side effect is an HTTP call to the loopback bridge, not a shell
    assert wf["nodes"][2]["parameters"]["url"].endswith("/coordinate")
    # no path from the webhook to the side effect that skips the HMAC check
    assert wf["connections"]["HydrogenBot Coordinate"]["main"][0][0]["node"] == "Verify Signature"
    assert wf["connections"]["Verify Signature"]["main"][0][0]["node"] == "Run Job"


def test_every_configured_workflow_builds():
    for spec in inj.WORKFLOWS:
        kwargs = {"workflow_type": spec.get("workflow_type", "python_script")}
        if spec.get("script"):
            kwargs["python_script"] = spec["script"]
            kwargs["python_args"] = spec.get("args", "")
        if spec.get("workflow_type") == "settlement_processor":
            kwargs["supabase_url"] = spec.get("supabase_url", "")
            kwargs["supabase_key"] = spec.get("supabase_key", "")
        wf = inj.make_workflow(
            spec["name"], spec["webhook_path"], spec["node_name"],
            credential_id="cred-1", **kwargs)
        assert wf["nodes"][0]["parameters"]["path"] == spec["webhook_path"]
        # every webhook node is headerAuth-gated with the shared credential
        for node in wf["nodes"]:
            if node["type"] == "n8n-nodes-base.webhook":
                assert node["parameters"]["authentication"] == "headerAuth"
            # H5: no workflow may carry the shell node
            assert node["type"] != "n8n-nodes-base.executeCommand"


def test_all_workflow_display_names_are_hydrogenbot_and_connected():
    for spec in inj.WORKFLOWS:
        assert spec["name"].startswith("HydrogenBot ")
        assert spec["node_name"].startswith("HydrogenBot ")

    root = Path(inj.__file__).resolve().parent / "n8n" / "workflows"
    for path in root.glob("*.json"):
        workflow = json.loads(path.read_text())
        assert workflow["name"].startswith("HydrogenBot "), path.name
        node_names = {node["name"] for node in workflow["nodes"]}
        for source, outputs in workflow.get("connections", {}).items():
            assert source in node_names, path.name
            for group in outputs.get("main", []):
                for target in group:
                    assert target["node"] in node_names, path.name


def test_workflow_payload_json_round_trips():
    wf = inj.make_workflow(
        "HydrogenBot Monitor", "superbot-monitor", "HydrogenBot Monitor",
        "ack_only", credential_id="cred-1")
    json.dumps(wf)  # REST installer POSTs JSON; it must serialize
