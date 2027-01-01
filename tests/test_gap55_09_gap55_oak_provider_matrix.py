#!/usr/bin/env python3
"""DRY-only unit tests for tools/oak_provider_matrix.py (GAP55-09).

Covers all public symbols and edge behavior with pure/mocked fixtures.
No live network, keys, services, or production source edits.
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch, mock_open, MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tools.oak_provider_matrix as mod


class TestGreeksList:
    """Tests for GREEKS constant."""

    def test_has_24_agents(self):
        """Test GREEKS has exactly 24 agents."""
        assert len(mod.GREEKS) == 24

    def test_contains_all_expected_agents(self):
        """Test GREEKS contains all expected Greek letters in order."""
        expected = [
            "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
            "eta", "theta", "iota", "kappa", "lambda", "mu",
            "nu", "xi", "omicron", "pi", "rho", "sigma",
            "tau", "upsilon", "phi", "chi", "psi", "omega",
        ]
        assert mod.GREEKS == expected

    def test_no_duplicates(self):
        """Test GREEKS has no duplicate entries."""
        assert len(mod.GREEKS) == len(set(mod.GREEKS))

    def test_all_lowercase(self):
        """Test all Greek names are lowercase."""
        assert all(name.islower() for name in mod.GREEKS)

    def test_chi_in_greeks_but_not_in_provider_matrix(self):
        """Test chi is in GREEKS but missing from PROVIDER_MATRIX (known gap)."""
        assert "chi" in mod.GREEKS
        assert "chi" not in mod.PROVIDER_MATRIX


class TestProviderMatrix:
    """Tests for PROVIDER_MATRIX constant."""

    def test_has_23_agents(self):
        """Test PROVIDER_MATRIX has 23 agents (chi is missing - known gap)."""
        assert len(mod.PROVIDER_MATRIX) == 23

    def test_kappa_is_mono_provider_copilot_cli(self):
        """Test kappa is mono-provider with copilot-cli."""
        cfg = mod.PROVIDER_MATRIX["kappa"]
        assert cfg[0] == "copilot-cli"
        assert cfg[1] == ["bash", "read", "write", "edit"]
        assert "Local Repo Steward" in cfg[2]

    def test_gamma_is_mono_provider_github(self):
        """Test gamma is mono-provider with github."""
        cfg = mod.PROVIDER_MATRIX["gamma"]
        assert cfg[0] == "github"
        assert cfg[1] == ["bash", "read"]
        assert "Remote Repo Steward" in cfg[2]

    def test_remaining_21_are_dual_providers(self):
        """Test remaining 21 agents are dual-provider (23 total - kappa - gamma = 21)."""
        dual_agents = [k for k, v in mod.PROVIDER_MATRIX.items() if k not in ("kappa", "gamma")]
        assert len(dual_agents) == 21
        for agent in dual_agents:
            cfg = mod.PROVIDER_MATRIX[agent]
            assert cfg[0] == "dual"
            assert cfg[1] == ["bash", "read", "write", "edit"]
            assert "dual-provider routing kappa/gamma" in cfg[2]

    def test_all_agents_have_valid_config(self):
        """Test all agents have valid 3-tuple config."""
        for agent, cfg in mod.PROVIDER_MATRIX.items():
            assert isinstance(cfg, tuple), f"{agent}: config not a tuple"
            assert len(cfg) == 3, f"{agent}: config not 3-tuple"
            assert cfg[0] in ("copilot-cli", "github", "dual"), f"{agent}: invalid provider"
            assert isinstance(cfg[1], list), f"{agent}: tools not a list"
            assert isinstance(cfg[2], str), f"{agent}: role not a string"
            assert len(cfg[2]) > 0, f"{agent}: empty role"


class TestMatrixJson:
    """Tests for matrix_json function."""

    def test_returns_dict(self):
        """Test matrix_json returns a dict."""
        result = mod.matrix_json()
        assert isinstance(result, dict)

    def test_has_required_keys(self):
        """Test result has all required top-level keys."""
        result = mod.matrix_json()
        required_keys = ["matrix_version", "total_agents", "mono_providers",
                         "dual_providers", "greek_order", "notes"]
        for key in required_keys:
            assert key in result, f"Missing key: {key}"

    def test_matrix_version(self):
        """Test matrix_version is correct."""
        result = mod.matrix_json()
        assert result["matrix_version"] == "2026-12-13"

    def test_total_agents(self):
        """Test total_agents is 24 (GREEKS count)."""
        result = mod.matrix_json()
        assert result["total_agents"] == 24

    def test_mono_providers_structure(self):
        """Test mono_providers has kappa and gamma."""
        result = mod.matrix_json()
        mono = result["mono_providers"]
        assert "kappa" in mono
        assert "gamma" in mono
        assert "eta" not in mono  # dual provider should not be here

    def test_kappa_mono_provider_details(self):
        """Test kappa mono provider details."""
        result = mod.matrix_json()
        kappa = result["mono_providers"]["kappa"]
        assert kappa["default_provider"] == "copilot-cli"
        assert kappa["tools"] == ["bash", "read", "write", "edit"]
        assert kappa["role"] == "Copilot CLI mono-provider & Local Repo Steward"
        assert kappa["github_"] is False

    def test_gamma_mono_provider_details(self):
        """Test gamma mono provider details."""
        result = mod.matrix_json()
        gamma = result["mono_providers"]["gamma"]
        assert gamma["default_provider"] == "github"
        assert gamma["tools"] == ["bash", "read"]
        assert gamma["role"] == "GitHub MCP mono-provider & Remote Repo Steward"
        assert gamma["github_"] is True

    def test_dual_providers_has_21_agents(self):
        """Test dual_providers has 21 agents (chi missing from PROVIDER_MATRIX)."""
        result = mod.matrix_json()
        dual = result["dual_providers"]
        assert len(dual) == 21
        assert "kappa" not in dual
        assert "gamma" not in dual
        assert "eta" in dual

    def test_dual_provider_structure(self):
        """Test each dual provider has correct structure."""
        result = mod.matrix_json()
        for agent, cfg in result["dual_providers"].items():
            assert cfg["default_provider"] == "dual"
            assert cfg["tools"] == ["bash", "read", "write", "edit"]
            assert "dual-provider routing kappa/gamma" in cfg["role"]

    def test_greek_order_matches_greeks(self):
        """Test greek_order matches GREEKS list (24 agents)."""
        result = mod.matrix_json()
        assert result["greek_order"] == mod.GREEKS

    def test_notes_are_present(self):
        """Test notes list is present and non-empty."""
        result = mod.matrix_json()
        notes = result["notes"]
        assert isinstance(notes, list)
        assert len(notes) > 0
        assert any("24 persistent" in n for n in notes)
        assert any("MAX_ACTIVE_SLOTS=24" in n for n in notes)

    def test_json_serializable(self):
        """Test result is JSON serializable."""
        result = mod.matrix_json()
        # Should not raise
        json_str = json.dumps(result)
        assert len(json_str) > 0


class TestPerAgent:
    """Tests for per_agent function."""

    def test_kappa_returns_correct_config(self):
        """Test per_agent returns correct config for kappa."""
        result = mod.per_agent("kappa")
        assert result is not None
        assert result["agent"] == "kappa"
        assert result["default_provider"] == "copilot-cli"
        assert result["tools"] == ["bash", "read", "write", "edit"]
        assert result["github_enabled"] is False
        assert result["copilotcli_enabled"] is True

    def test_gamma_returns_correct_config(self):
        """Test per_agent returns correct config for gamma."""
        result = mod.per_agent("gamma")
        assert result is not None
        assert result["agent"] == "gamma"
        assert result["default_provider"] == "github"
        assert result["tools"] == ["bash", "read"]
        assert result["github_enabled"] is True
        assert result["copilotcli_enabled"] is False

    def test_eta_returns_correct_config(self):
        """Test per_agent returns correct config for eta (dual)."""
        result = mod.per_agent("eta")
        assert result is not None
        assert result["agent"] == "eta"
        assert result["default_provider"] == "dual"
        assert result["tools"] == ["bash", "read", "write", "edit"]
        assert result["github_enabled"] is False  # not mono github
        assert result["copilotcli_enabled"] is True  # dual includes copilot-cli

    def test_omega_returns_correct_config(self):
        """Test per_agent returns correct config for omega (dual)."""
        result = mod.per_agent("omega")
        assert result is not None
        assert result["agent"] == "omega"
        assert result["default_provider"] == "dual"
        assert result["github_enabled"] is False
        assert result["copilotcli_enabled"] is True

    def test_all_23_agents_in_matrix_return_config(self):
        """Test all 23 agents in PROVIDER_MATRIX return non-None config."""
        for agent in mod.PROVIDER_MATRIX:
            result = mod.per_agent(agent)
            assert result is not None, f"per_agent({agent}) returned None"
            assert result["agent"] == agent

    def test_chi_returns_none(self):
        """Test chi returns None (not in PROVIDER_MATRIX - known gap)."""
        result = mod.per_agent("chi")
        assert result is None

    def test_unknown_agent_returns_none(self):
        """Test unknown agent returns None."""
        result = mod.per_agent("unknown")
        assert result is None

    def test_case_sensitivity(self):
        """Test agent names are case sensitive."""
        result = mod.per_agent("KAPPA")
        assert result is None
        result = mod.per_agent("Gamma")
        assert result is None


class TestVerifyAgentMarkdown:
    """Tests for verify_agent_markdown function."""

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_missing_file_returns_error(self, mock_read, mock_exists):
        """Test missing markdown file returns error."""
        mock_exists.return_value = False
        errors = mod.verify_agent_markdown("eta")
        assert len(errors) == 1
        assert "MISSING" in errors[0]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_unknown_agent_returns_error(self, mock_read, mock_exists):
        """Test unknown agent returns error."""
        mock_exists.return_value = True
        mock_read.return_value = ""
        errors = mod.verify_agent_markdown("unknown")
        assert len(errors) == 1
        assert "NO CONFIG" in errors[0]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_kappa_with_valid_markdown(self, mock_read, mock_exists):
        """Test kappa with valid markdown passes."""
        mock_exists.return_value = True
        mock_read.return_value = """
# kappa
Tools: `bash`, `read`, `write`, `edit`
Provider: `copilot-cli`
"""
        errors = mod.verify_agent_markdown("kappa")
        assert errors == []

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_kappa_with_github_pattern_fails(self, mock_read, mock_exists):
        """Test kappa with github_* pattern fails."""
        mock_exists.return_value = True
        mock_read.return_value = """
# kappa
Tools: `bash`, `read`, `write`, `edit`, `github_tool`
Provider: `copilot-cli`
"""
        errors = mod.verify_agent_markdown("kappa")
        assert len(errors) == 1
        assert "github_* patterns found" in errors[0]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_gamma_with_valid_markdown(self, mock_read, mock_exists):
        """Test gamma with valid markdown passes."""
        mock_exists.return_value = True
        mock_read.return_value = """
# gamma
Tools: `bash`, `read`
Provider: `github`
"""
        errors = mod.verify_agent_markdown("gamma")
        assert errors == []

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_gamma_with_copilot_cli_pattern_fails(self, mock_read, mock_exists):
        """Test gamma with copilot-cli_* pattern fails."""
        mock_exists.return_value = True
        mock_read.return_value = """
# gamma
Tools: `bash`, `read`, `copilot-cli`
Provider: `github`
"""
        errors = mod.verify_agent_markdown("gamma")
        assert len(errors) == 1
        assert "copilot-cli_* patterns found" in errors[0]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_dual_agent_with_valid_markdown(self, mock_read, mock_exists):
        """Test dual agent with valid markdown passes."""
        mock_exists.return_value = True
        mock_read.return_value = """
# eta
Tools: `bash`, `read`, `write`, `edit`
Provider: dual-provider routing
"""
        errors = mod.verify_agent_markdown("eta")
        assert errors == []

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_dual_agent_with_github_pattern_fails(self, mock_read, mock_exists):
        """Test dual agent with github_* pattern fails (only gamma allowed)."""
        mock_exists.return_value = True
        mock_read.return_value = """
# eta
Tools: `bash`, `read`, `write`, `edit`, `github_tool`
Provider: dual-provider routing
"""
        errors = mod.verify_agent_markdown("eta")
        # Dual agents cannot have github_* patterns (only gamma)
        assert len(errors) == 1
        assert "github_* patterns found but agent is not gamma-designated" in errors[0]

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_dual_agent_with_copilot_cli_pattern_passes(self, mock_read, mock_exists):
        """Test dual agent with copilot-cli pattern passes (dual/kappa allowed)."""
        mock_exists.return_value = True
        mock_read.return_value = """
# eta
Tools: `bash`, `read`, `write`, `edit`, `copilot-cli`
Provider: dual-provider routing
"""
        errors = mod.verify_agent_markdown("eta")
        # Dual agents can have copilot-cli patterns
        assert errors == []

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_gamma_with_copilot_cli_tool_fails(self, mock_read, mock_exists):
        """Test gamma with `copilot-cli` tool fails (not permitted for gamma)."""
        mock_exists.return_value = True
        mock_read.return_value = """
# gamma
Tools: `bash`, `read`, `copilot-cli`
Provider: `github`
"""
        errors = mod.verify_agent_markdown("gamma")
        # copilot-cli pattern triggers the forbidden pattern check
        assert any("copilot-cli_* patterns found but agent is not kappa/dual-designated" in e for e in errors)

    @patch("pathlib.Path.exists")
    @patch("pathlib.Path.read_text")
    def test_kappa_with_github_tool_allowed(self, mock_read, mock_exists):
        """Test kappa with `github` tool is allowed (kappa has copilotcli_ok=True)."""
        mock_exists.return_value = True
        mock_read.return_value = """
# kappa
Tools: `bash`, `read`, `write`, `edit`, `github`
Provider: `copilot-cli`
"""
        errors = mod.verify_agent_markdown("kappa")
        # kappa has copilotcli_enabled=True, so github tool is allowed
        # Note: regex looks for github_ (with underscore), not bare github
        assert errors == []


class TestMain:
    """Tests for main function (CLI entry point)."""

    @patch("sys.stdout")
    @patch("tools.oak_provider_matrix.matrix_json")
    def test_main_calls_matrix_json_and_prints(self, mock_matrix_json, mock_stdout):
        """Test main calls matrix_json and prints JSON."""
        mock_matrix_json.return_value = {"test": "data"}
        mod.main()
        mock_matrix_json.assert_called_once()
        # Should have printed JSON
        mock_stdout.write.assert_called()


class TestEdgeCases:
    """Edge case tests."""

    def test_repo_root_path_exists(self):
        """Test REPO_ROOT points to correct location."""
        expected = Path(__file__).resolve().parents[1]  # repo root is /opt/HydrogenBot
        assert mod.REPO_ROOT == expected

    def test_agents_md_path(self):
        """Test AGENTS_MD path."""
        expected = mod.REPO_ROOT / "AGENTS.md"
        assert mod.AGENTS_MD == expected

    def test_output_path(self):
        """Test OUTPUT_PATH points to psi.md."""
        expected = mod.REPO_ROOT / ".opencode" / "agents" / "psi.md"
        assert mod.OUTPUT_PATH == expected

    def test_all_dual_agents_have_same_tools(self):
        """Test all dual agents have the same tool set."""
        dual_agents = [k for k in mod.PROVIDER_MATRIX if k not in ("kappa", "gamma")]
        expected_tools = ["bash", "read", "write", "edit"]
        for agent in dual_agents:
            assert mod.PROVIDER_MATRIX[agent][1] == expected_tools

    def test_kappa_and_gamma_are_not_dual(self):
        """Test kappa and gamma are not in dual providers."""
        dual_agents = set(k for k, v in mod.PROVIDER_MATRIX.items() if v[0] == "dual")
        assert "kappa" not in dual_agents
        assert "gamma" not in dual_agents

    def test_dual_count_is_21(self):
        """Test exactly 21 dual providers (23 total - kappa - gamma = 21)."""
        dual_count = sum(1 for v in mod.PROVIDER_MATRIX.values() if v[0] == "dual")
        assert dual_count == 21

    def test_per_agent_copilotcli_enabled_for_dual(self):
        """Test copilotcli_enabled is True for dual agents."""
        for agent in mod.PROVIDER_MATRIX:
            if agent not in ("kappa", "gamma"):
                result = mod.per_agent(agent)
                assert result is not None, f"per_agent({agent}) returned None"
                assert result["copilotcli_enabled"] is True, f"{agent} should have copilotcli_enabled=True"

    def test_per_agent_github_enabled_only_for_gamma(self):
        """Test github_enabled is True only for gamma."""
        for agent in mod.PROVIDER_MATRIX:
            result = mod.per_agent(agent)
            assert result is not None, f"per_agent({agent}) returned None"
            if agent == "gamma":
                assert result["github_enabled"] is True
            else:
                assert result["github_enabled"] is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])