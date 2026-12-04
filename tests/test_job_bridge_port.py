"""J8 - the job-bridge port must agree everywhere it is written down.

Live n8n HydrogenBot workflows POST to 127.0.0.1:18712, the deployed unit
enforces 18712 and its preflight hard-codes 18712. The repo used to default
to 18711, so re-running the injector would have silently repointed all four
live workflows at a port nothing serves. Gamma lane, 2026-12-04.
"""

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PORT = 18712
DEFAULT_RE = re.compile(r'SUPERBOT_JOB_BRIDGE_PORT",\s*"(\d{5})"')
PORT_FILES = ("scripts/job_bridge.py", "inject_n8n_workflows.py")


@pytest.mark.parametrize("rel_path", PORT_FILES)
def test_default_port_matches_the_deployed_bridge(rel_path):
    text = (REPO / rel_path).read_text(encoding="utf-8")
    match = DEFAULT_RE.search(text)
    assert match, f"no SUPERBOT_JOB_BRIDGE_PORT default in {rel_path}"
    assert int(match.group(1)) == PORT


def test_shipped_workflow_urls_use_the_same_port():
    urls = []
    for workflow in sorted((REPO / "n8n" / "workflows").glob("*.json")):
        payload = json.loads(workflow.read_text(encoding="utf-8"))
        nodes = payload.get("nodes", []) if isinstance(payload, dict) else payload
        for node in nodes:
            url = node.get("parameters", {}).get("url") or ""
            urls.extend(
                (workflow.name, int(port))
                for port in re.findall(r"127\.0\.0\.1:(\d{5})", str(url))
            )
    assert urls, "no bridge URLs found - did n8n/workflows move?"
    for name, port in urls:
        assert port == PORT, f"{name} still targets port {port}"


def test_operator_checklist_uses_the_same_port():
    checklist = REPO / "docs" / "OPERATOR_CHECKLIST.md"
    curls = re.findall(r"127\.0\.0\.1:(\d{5})", checklist.read_text(encoding="utf-8"))
    assert curls, "no bridge curl in the operator checklist"
    for port in curls:
        assert int(port) == PORT


def test_deprecated_port_survives_only_in_the_guard():
    """18711 is the legacy superbot port; the unit tests forbid it and nothing
    else in the live-facing tree may still name it."""
    stale = []
    for path in sorted(REPO.rglob("*.py")) + sorted(REPO.rglob("*.json")) \
            + sorted(REPO.rglob("*.md")):
        rel = path.relative_to(REPO)
        if any(part in {".venv", "local_data", "node_modules"} for part in rel.parts):
            continue
        if "egg-info" in rel.parts or path.name in {
                "AGENT_TASKSv17.md", "test_job_bridge_port.py"}:
            continue
        if "18711" in path.read_text(encoding="utf-8", errors="ignore"):
            stale.append(str(rel))
    assert stale == ["tests/test_hydrogenbot_units.py"], stale