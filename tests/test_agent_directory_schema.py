"""Agent Directory Schema Tests — config/agent_directory.json schema validation.

Focused dry-run, read-only tests for the agent directory module behavior:
- Schema version / stream / canonical_db / mcp_policy / approval_authority
- Required rooms present
- All 26 agents present (24 Greek + orchestrator + hermes)
- Per-agent fields: slot, wing, provider, mcp_mempalace, role, rooms, session_id
- Greek agent slots 1..24; orchestrator slot 0; hermes slot -1
- Wing matches agent name (for Greek agents)
- Provider policies: kappa=MONO:copilot-cli, gamma=MONO:github-mcp,
  other Greek=OAK_TIER2_FAILOVER_LOOP, orchestrator=OAK_TIER2_FAILOVER_LOOP,
  hermes=SERVER_AGENT
- mcp_mempalace True for all agents
DRY only.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, "/opt/HydrogenBot")

AGENT_DIR = Path("/opt/HydrogenBot/config/agent_directory.json")

GREEK_AGENTS = [
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
    "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "sigma",
    "tau", "upsilon", "phi", "chi", "psi", "omega",
]

REQUIRED_ROOMS = [
    "coordination", "research", "repo-local", "repo-remote",
    "qa-pytest", "infra-ops", "approvals", "incidents",
    "copilot-relay", "broadcast",
]

REQUIRED_AGENT_FIELDS = [
    "slot", "wing", "provider", "mcp_mempalace", "role", "rooms", "session_id",
]


def _load() -> dict:
    with open(AGENT_DIR) as f:
        return json.load(f)


def _agents(data: dict) -> dict:
    return data.get("agents", {})


# ── Schema-level tests ──────────────────────────────────────────────────

def test_schema_version():
    data = _load()
    assert data.get("schema_version") == "1.0", f"schema_version: {data.get('schema_version')}"


def test_stream_field():
    data = _load()
    assert data.get("stream") == "project/hydrogenbot", f"stream: {data.get('stream')}"


def test_canonical_db_field():
    data = _load()
    assert data.get("canonical_db") == "/var/lib/superbot/mempalace/logstream.sqlite3"


def test_mcp_policy():
    data = _load()
    assert data.get("mcp_policy") == "MEMPALACE_ENABLED_FOR_ALL"


def test_approval_authority():
    data = _load()
    assert data.get("approval_authority") == "orchestrator"


def test_required_rooms_present():
    data = _load()
    rooms = data.get("rooms", [])
    for room in REQUIRED_ROOMS:
        assert room in rooms, f"Missing required room: {room}"


# ── Agent count / presence ──────────────────────────────────────────────

def test_all_26_agents_present():
    data = _load()
    agents = _agents(data)
    assert len(agents) == 26, f"Expected 26 agents, got {len(agents)}"


def test_all_greek_agents_present():
    data = _load()
    agents = _agents(data)
    for agent in GREEK_AGENTS:
        assert agent in agents, f"Missing Greek agent: {agent}"


def test_orchestrator_and_hermes_present():
    data = _load()
    agents = _agents(data)
    assert "orchestrator" in agents
    assert "hermes" in agents


# ── Per-agent field tests ───────────────────────────────────────────────

def test_agent_required_fields():
    data = _load()
    agents = _agents(data)
    for name, info in agents.items():
        for field in REQUIRED_AGENT_FIELDS:
            assert field in info, f"{name}: missing field '{field}'"


def test_greek_slot_range():
    data = _load()
    agents = _agents(data)
    for agent in GREEK_AGENTS:
        slot = agents[agent].get("slot")
        assert isinstance(slot, int), f"{agent}: slot is not int"
        assert 1 <= slot <= 24, f"{agent}: slot {slot} out of range 1-24"


def test_orchestrator_slot_zero():
    data = _load()
    agents = _agents(data)
    assert agents["orchestrator"]["slot"] == 0


def test_hermes_slot_minus_one():
    data = _load()
    agents = _agents(data)
    assert agents["hermes"]["slot"] == -1


def test_wing_matches_agent_name():
    data = _load()
    agents = _agents(data)
    for agent in GREEK_AGENTS:
        assert agents[agent]["wing"] == agent, \
            f"{agent}: wing={agents[agent]['wing']} != {agent}"


def test_greek_provider_oak():
    data = _load()
    agents = _agents(data)
    for agent in GREEK_AGENTS:
        if agent in ("kappa", "gamma"):
            continue
        assert agents[agent]["provider"] == "OAK_TIER2_FAILOVER_LOOP", \
            f"{agent}: expected OAK_TIER2_FAILOVER_LOOP, got {agents[agent]['provider']}"


def test_kappa_mono_copilot():
    data = _load()
    agents = _agents(data)
    assert agents["kappa"]["provider"] == "MONO:copilot-cli"


def test_gamma_mono_github():
    data = _load()
    agents = _agents(data)
    assert agents["gamma"]["provider"] == "MONO:github-mcp"


def test_orchestrator_provider_oak():
    data = _load()
    agents = _agents(data)
    assert agents["orchestrator"]["provider"] == "OAK_TIER2_FAILOVER_LOOP"


def test_hermes_provider_server_agent():
    data = _load()
    agents = _agents(data)
    assert agents["hermes"]["provider"] == "SERVER_AGENT"


def test_mcp_mempalace_all_true():
    data = _load()
    agents = _agents(data)
    for name, info in agents.items():
        assert info.get("mcp_mempalace") is True, \
            f"{name}: mcp_mempalace not True"


def test_session_ids_valid():
    data = _load()
    agents = _agents(data)
    for name, info in agents.items():
        assert "session_id" in info, f"{name}: missing session_id"
        assert info["session_id"].startswith("ses_"), \
            f"{name}: invalid session_id: {info['session_id']}"


def test_agent_roles_are_strings():
    data = _load()
    agents = _agents(data)
    for name, info in agents.items():
        assert isinstance(info.get("role"), str), f"{name}: role not a string"


def test_agent_rooms_are_lists():
    data = _load()
    agents = _agents(data)
    for name, info in agents.items():
        assert isinstance(info.get("rooms"), list), f"{name}: rooms not a list"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
