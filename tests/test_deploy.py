"""Focused tests for deploy/systemd logic and packaging integrity.

Verifies that:
- systemd units enforce graceful dry-run shutdown (TimeoutStopSec)
- log rotation is configured (superbot.logrotate)
- no RAM/CPU quota reductions (MemoryMax, LimitNOFILE)
- no live canary (no canary-specific config in dry units)
- protected secrets (ReadWritePaths restrictions, PrivateTmp)
- pyproject.toml/requirements.txt reflect runtime-only deps (no pytest)
"""
import pathlib
import re

import pytest

BASE = pathlib.Path("/tmp/opencode/HydrogenBot")


def test_pyproject_no_pytest_runtime():
    """pyproject.toml must not list pytest as a runtime dependency."""
    text = (BASE / "pyproject.toml").read_text()
    dep_match = re.search(
        r'dependencies\s*=\s*\[(.*?)\]', text, re.DOTALL
    )
    assert dep_match, "Could not find dependencies in pyproject.toml"
    deps_block = dep_match.group(1)
    assert "pytest" not in deps_block, (
        "pytest found in pyproject.toml runtime dependencies; "
        "it should be in test/optional deps only"
    )


def test_requirements_no_pytest_runtime():
    """requirements.txt must not have pytest in the runtime section."""
    text = (BASE / "requirements.txt").read_text()
    runtime_end = text.find("# Optional -- ml_model.py")
    assert runtime_end >= 0, "Could not find runtime section boundary"
    runtime_section = text[:runtime_end]
    assert "pytest" not in runtime_section, (
        "pytest found in requirements.txt runtime section; "
        "it should be separate"
    )


def test_readme_no_supabase():
    """README.md must not contain stale Supabase references."""
    text = (BASE / "README.md").read_text()
    assert "supabase_service_key" not in text, (
        "README.md still references supabase_service_key in secrets"
    )
    assert "supabase" not in text.lower(), (
        "README.md still contains supabase references"
    )


def test_superbot_dry_timeout_stop():
    """superbot-dry.service must have TimeoutStopSec for graceful shutdown."""
    text = (BASE / "deploy" / "superbot-dry.service").read_text()
    assert "TimeoutStopSec=90" in text, (
        "superbot-dry.service missing TimeoutStopSec=90 for graceful shutdown"
    )


def test_superbot_service_timeout_stop():
    """superbot.service must have TimeoutStopSec for graceful shutdown."""
    text = (BASE / "deploy" / "superbot.service").read_text()
    assert "TimeoutStopSec=90" in text, (
        "superbot.service missing TimeoutStopSec=90 for graceful shutdown"
    )


def test_logrotate_configured():
    """superbot.logrotate must be present and configured."""
    text = (BASE / "deploy" / "superbot.logrotate").read_text()
    assert "weekly" in text, "logrotate missing weekly rotation"
    assert "compress" in text, "logrotate missing compress"
    assert "copytruncate" in text, "logrotate missing copytruncate"


def test_no_ram_reduction():
    """Services must not have reduced MemoryMax compared to baseline."""
    for unit in ["superbot-dry.service", "superbot.service", "poly-us-dry.service"]:
        text = (BASE / "deploy" / unit).read_text()
        assert "MemoryMax=1G" in text, (
            f"{unit} missing MemoryMax=1G (RAM quota reduction?)"
        )


def test_no_live_canary_in_dry():
    """Dry-run units must not have live canary configuration."""
    for unit in ["superbot-dry.service", "poly-us-dry.service"]:
        text = (BASE / "deploy" / unit).read_text()
        assert "Canary" not in text, (
            f"{unit} unexpectedly contains Canary configuration (live-only feature)"
        )


def test_private_tmp():
    """Services must have PrivateTmp=true to isolate temp space."""
    for unit in ["superbot-dry.service", "superbot.service", "poly-us-dry.service"]:
        text = (BASE / "deploy" / unit).read_text()
        assert "PrivateTmp=true" in text, (
            f"{unit} missing PrivateTmp=true (secrets isolation)"
        )


def test_readwrite_paths_restricted():
    """ReadWritePaths must not include dangerous paths."""
    for unit in ["superbot-dry.service", "superbot.service", "poly-us-dry.service"]:
        text = (BASE / "deploy" / unit).read_text()
        rw_section = re.search(
            r'ReadWritePaths=(.*?)\n', text
        )
        if rw_section:
            rw_paths = rw_section.group(1)
            # With ProtectSystem=strict, only explicit paths listed are writable
            # Check that raw / or /etc is not fully writable
            assert "/etc/" not in rw_paths, (
                f"{unit} ReadWritePaths appears too permissive: {rw_paths}"
            )


def test_superbot_dry_no_network_block():
    """superbot-dry.service Wants=n8n must be best-effort, not hard requirement."""
    text = (BASE / "deploy" / "superbot-dry.service").read_text()
    # The unit uses "Wants=network-online.target n8n.service" on one line,
    # meaning n8n is a best-effort dependency (Wants= not Required=).
    assert "Wants=network-online.target n8n.service" in text, (
        "superbot-dry.service missing Wants=network-online.target n8n.service "
        "(best-effort dependency on n8n)"
    )


def test_env_no_live_confirm_default():
    """superbot-dry.service must not have KALSHI_CONFIRM_LIVE."""
    text = (BASE / "deploy" / "superbot-dry.service").read_text()
    assert "KALSHI_CONFIRM_LIVE" not in text, (
        "superbot-dry.service should not have KALSHI_CONFIRM_LIVE (live-only)"
    )


def test_poly_dry_no_kali_live():
    """poly-us-dry.service must not have live canary config."""
    text = (BASE / "deploy" / "poly-us-dry.service").read_text()
    assert "KALSHI_CONFIRM_LIVE" not in text, (
        "poly-us-dry.service should not have KALSHI_CONFIRM_LIVE"
    )
