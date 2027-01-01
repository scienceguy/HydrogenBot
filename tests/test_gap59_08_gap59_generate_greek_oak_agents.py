#!/usr/bin/env python3
"""GAP59-08: Unit tests for scripts/generate_greek_oak_agents.py.

Tests cover:
  * GREEK_AGENTS: 24 Greek letter names in correct order
  * Module constants: REPO_ROOT, AGENTS_DIR, WORKTREES_BASE, SCHEDULER_CTL
  * Template constants: COPILOT_CLI_PREFIX, GITHUB_MCP_PREFIX, OAK_PRIMARY_MODEL
  * OAK_CHAIN_IDS: 8 provider chain IDs
  * KAPPA_TEMPLATE: kappa-specific agent markdown content
  * GAMMA_TEMPLATE: gamma-specific agent markdown content
  * OAK_WORKER_TEMPLATE: standard OAK worker agent markdown content
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import generate_greek_oak_agents as gga  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_greek_agents_count(self):
        """GREEK_AGENTS has 24 Greek letter names."""
        assert len(gga.GREEK_AGENTS) == 24

    def test_greek_agents_order(self):
        """GREEK_AGENTS are in correct alphabetical order."""
        expected = [
            "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
            "eta", "theta", "iota", "kappa", "lambda", "mu",
            "nu", "xi", "omicron", "pi", "rho", "sigma",
            "tau", "upsilon", "phi", "chi", "psi", "omega",
        ]
        assert gga.GREEK_AGENTS == expected

    def test_repo_root(self):
        """REPO_ROOT is /opt/HydrogenBot."""
        assert gga.REPO_ROOT == Path("/opt/HydrogenBot")

    def test_agents_dir(self):
        """AGENTS_DIR is /opt/HydrogenBot/.opencode/agents."""
        assert gga.AGENTS_DIR == Path("/opt/HydrogenBot/.opencode/agents")

    def test_worktrees_base(self):
        """WORKTREES_BASE is /tmp/hb-worktrees."""
        assert gga.WORKTREES_BASE == Path("/tmp/hb-worktrees")

    def test_scheduler_ctl(self):
        """SCHEDULER_CTL points to greek_slot_scheduler.py."""
        assert gga.SCHEDULER_CTL == "/opt/HydrogenBot/scheduler/greek_slot_scheduler.py"

    def test_copilot_cli_prefix(self):
        """COPILOT_CLI_PREFIX is 'copilot-cli'."""
        assert gga.COPILOT_CLI_PREFIX == "copilot-cli"

    def test_github_mcp_prefix(self):
        """GITHUB_MCP_PREFIX is 'github'."""
        assert gga.GITHUB_MCP_PREFIX == "github"

    def test_oak_primary_model(self):
        """OAK_PRIMARY_MODEL is github-copilot/claude-sonnet-4.6."""
        assert gga.OAK_PRIMARY_MODEL == "github-copilot/claude-sonnet-4.6"

    def test_oak_chain_ids_count(self):
        """OAK_CHAIN_IDS has 7 provider chain IDs."""
        assert len(gga.OAK_CHAIN_IDS) == 7
        assert "github-copilot-primary" in gga.OAK_CHAIN_IDS
        assert "nvidia-kimi-k31-pro" in gga.OAK_CHAIN_IDS
        assert "glm-53-flash" in gga.OAK_CHAIN_IDS
        assert "kilo-auto-free" in gga.OAK_CHAIN_IDS
        assert "openrouter-free" in gga.OAK_CHAIN_IDS
        assert "copilot-cli-local" in gga.OAK_CHAIN_IDS
        assert "github-mcp-async" in gga.OAK_CHAIN_IDS


# --- Test class: KAPPA_TEMPLATE -------------------------------------------

class TestKappaTemplate:
    """KAPPA_TEMPLATE: kappa-specific agent markdown content."""

    def test_kappa_template_has_name(self):
        """KAPPA_TEMPLATE mentions Kappa."""
        assert "Kappa" in gga.KAPPA_TEMPLATE

    def test_kappa_template_has_copilot_cli(self):
        """KAPPA_TEMPLATE references copilot-cli."""
        assert "copilot-cli" in gga.KAPPA_TEMPLATE

    def test_kappa_template_has_provider_policy(self):
        """KAPPA_TEMPLATE has MONO_PROVIDER_LOCKED policy."""
        assert "MONO_PROVIDER_LOCKED" in gga.KAPPA_TEMPLATE

    def test_kappa_template_has_oak_false(self):
        """KAPPA_TEMPLATE has oak_tier2_failover: false."""
        assert "oak_tier2_failover: false" in gga.KAPPA_TEMPLATE


# --- Test class: GAMMA_TEMPLATE -------------------------------------------

class TestGammaTemplate:
    """GAMMA_TEMPLATE: gamma-specific agent markdown content."""

    def test_gamma_template_has_name(self):
        """GAMMA_TEMPLATE mentions Gamma."""
        assert "Gamma" in gga.GAMMA_TEMPLATE

    def test_gamma_template_has_provider_policy(self):
        """GAMMA_TEMPLATE has MONO_PROVIDER_LOCKED policy."""
        assert "MONO_PROVIDER_LOCKED" in gga.GAMMA_TEMPLATE

    def test_gamma_template_has_oak_false(self):
        """GAMMA_TEMPLATE has oak_tier2_failover: false."""
        assert "oak_tier2_failover: false" in gga.GAMMA_TEMPLATE


# --- Test class: OAK_WORKER_TEMPLATE --------------------------------------

class TestOakWorkerTemplate:
    """OAK_WORKER_TEMPLATE: standard OAK worker agent markdown content."""

    def test_oak_worker_template_has_greek_placeholder(self):
        """OAK_WORKER_TEMPLATE has {greek} placeholder."""
        assert "{greek}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_greek_title_placeholder(self):
        """OAK_WORKER_TEMPLATE has {greek_title} placeholder."""
        assert "{greek_title}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_model_placeholder(self):
        """OAK_WORKER_TEMPLATE has {model} placeholder."""
        assert "{model}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_oak_chain_json_placeholder(self):
        """OAK_WORKER_TEMPLATE has {oak_chain_json} placeholder."""
        assert "{oak_chain_json}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_worktree_path_placeholder(self):
        """OAK_WORKER_TEMPLATE has {worktree_path} placeholder."""
        assert "{worktree_path}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_copilot_cli_prefix_placeholder(self):
        """OAK_WORKER_TEMPLATE has {copilot_cli_prefix} placeholder."""
        assert "{copilot_cli_prefix}" in gga.OAK_WORKER_TEMPLATE

    def test_oak_worker_template_has_github_mcp_prefix_placeholder(self):
        """OAK_WORKER_TEMPLATE has {github_mcp_prefix} placeholder."""
        assert "{github_mcp_prefix}" in gga.OAK_WORKER_TEMPLATE