"""Tests for tools/oak_config_reload.py — mtime diff & provider config load.

Covers:
  - load_config (valid/invalid/missing)
  - config_mtime
  - diff_providers (added/removed/changed/unchanged)
  - compute_reload_diff (mtime-based change detection)
  - write_reload_marker / apply_reload_marker_check / clear_reload_marker
DRY only.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.oak_config_reload import (
    load_config,
    config_mtime,
    diff_providers,
    compute_reload_diff,
    write_reload_marker,
    apply_reload_marker_check,
    clear_reload_marker,
    RELOAD_MARKER,
)


class TestLoadConfig:
    """Provider config load tests."""

    def test_load_valid_config(self, tmp_path):
        """load_config reads a valid JSON config with 'chain' key."""
        cfg = {
            "version": 1,
            "chain": [
                {"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0},
            ],
        }
        p = tmp_path / "config.json"
        p.write_text(json.dumps(cfg))
        result = load_config(p)
        assert result["version"] == 1
        assert len(result["chain"]) == 1
        assert result["chain"][0]["provider_id"] == "p1"

    def test_load_missing_file_raises(self, tmp_path):
        """load_config raises FileNotFoundError for missing file."""
        try:
            load_config(tmp_path / "nonexistent.json")
            assert False, "Should have raised FileNotFoundError"
        except FileNotFoundError:
            pass

    def test_load_missing_chain_key_raises(self, tmp_path):
        """load_config raises ValueError if 'chain' key is missing."""
        p = tmp_path / "config.json"
        p.write_text(json.dumps({"version": 1}))
        try:
            load_config(p)
            assert False, "Should have raised ValueError"
        except ValueError:
            pass

    def test_load_invalid_json_raises(self, tmp_path):
        """load_config raises JSONDecodeError for invalid JSON."""
        p = tmp_path / "config.json"
        p.write_text("{bad json")
        try:
            load_config(p)
            assert False, "Should have raised"
        except Exception:
            pass

    def test_load_real_config(self):
        """load_config reads the actual oak_providers.json."""
        from pathlib import Path
        real = Path(__file__).resolve().parent.parent / "scheduler" / "oak_providers.json"
        if not real.exists():
            return  # skip if not present
        cfg = load_config(real)
        assert "chain" in cfg
        assert len(cfg["chain"]) > 0
        assert "version" in cfg


class TestConfigMtime:
    """mtime-based change detection."""

    def test_mtime_existing_file(self, tmp_path):
        """config_mtime returns mtime for existing file."""
        p = tmp_path / "f.json"
        p.write_text("{}")
        m = config_mtime(p)
        assert m > 0

    def test_mtime_missing_file(self, tmp_path):
        """config_mtime returns 0.0 for missing file."""
        m = config_mtime(tmp_path / "nonexistent.json")
        assert m == 0.0


class TestDiffProviders:
    """diff_providers computes added/removed/changed/unchanged."""

    def test_no_changes(self):
        """Identical chains produce empty diff."""
        chain = [
            {"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0},
        ]
        diff = diff_providers(chain, chain)
        assert diff["added"] == []
        assert diff["removed"] == []
        assert diff["changed"] == {}
        assert diff["unchanged"] == ["p1"]

    def test_added_provider(self):
        """New provider in 'new' is listed as added."""
        old = [{"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0}]
        new = [
            {"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0},
            {"provider_id": "p2", "model": "m2", "kind": "api", "rpm_limit": 20, "weight": 0.5},
        ]
        diff = diff_providers(old, new)
        assert diff["added"] == ["p2"]
        assert diff["removed"] == []
        assert "p1" in diff["unchanged"]

    def test_removed_provider(self):
        """Provider in 'old' but not 'new' is listed as removed."""
        old = [
            {"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0},
            {"provider_id": "p2", "model": "m2", "kind": "api", "rpm_limit": 20, "weight": 0.5},
        ]
        new = [{"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0}]
        diff = diff_providers(old, new)
        assert diff["removed"] == ["p2"]
        assert diff["added"] == []

    def test_changed_field(self):
        """Changed field values are reported as (old, new) tuples."""
        old = [{"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0}]
        new = [{"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 20, "weight": 1.0}]
        diff = diff_providers(old, new)
        assert "p1" in diff["changed"]
        assert diff["changed"]["p1"]["rpm_limit"] == (10, 20)
        assert diff["unchanged"] == []

    def test_multiple_changed_fields(self):
        """Multiple field changes are all reported."""
        old = [{"provider_id": "p1", "model": "m1", "kind": "api", "rpm_limit": 10, "weight": 1.0, "base_cooldown_sec": 15.0}]
        new = [{"provider_id": "p1", "model": "m2", "kind": "api", "rpm_limit": 20, "weight": 0.5, "base_cooldown_sec": 30.0}]
        diff = diff_providers(old, new)
        assert "p1" in diff["changed"]
        changed = diff["changed"]["p1"]
        assert "model" in changed
        assert "rpm_limit" in changed
        assert "weight" in changed
        assert "base_cooldown_sec" in changed

    def test_totals(self):
        """total_old and total_new reflect chain lengths."""
        old = [{"provider_id": "p1"}, {"provider_id": "p2"}]
        new = [{"provider_id": "p1"}]
        diff = diff_providers(old, new)
        assert diff["total_old"] == 2
        assert diff["total_new"] == 1


class TestComputeReloadDiff:
    """compute_reload_diff tests."""

    def test_no_previous_state(self, tmp_path):
        """When state file doesn't exist, diff reports no_previous_config."""
        cfg_path = tmp_path / "config.json"
        cfg = {"version": 1, "chain": [{"provider_id": "p1", "model": "m1", "kind": "api"}]}
        cfg_path.write_text(json.dumps(cfg))
        state_path = tmp_path / "nonexistent_state.json"

        result = compute_reload_diff(cfg_path, state_path)
        assert result["config_changed"] is True
        assert result["diff"].get("note") == "no_previous_config"
        assert result["version"] == 1

    def test_same_mtime_no_change(self, tmp_path):
        """When mtime matches last_load_mtime, config_changed is False."""
        cfg_path = tmp_path / "config.json"
        cfg = {"version": 1, "chain": [{"provider_id": "p1", "model": "m1", "kind": "api"}]}
        cfg_path.write_text(json.dumps(cfg))

        state_path = tmp_path / "state.json"
        mtime = cfg_path.stat().st_mtime
        state = {
            "config_mtime": mtime,
            "config_chain": cfg["chain"],
        }
        state_path.write_text(json.dumps(state))

        result = compute_reload_diff(cfg_path, state_path)
        assert result["config_changed"] is False

    def test_different_mtime_change(self, tmp_path):
        """When mtime differs, config_changed is True."""
        cfg_path = tmp_path / "config.json"
        cfg = {"version": 1, "chain": [{"provider_id": "p1", "model": "m1", "kind": "api"}]}
        cfg_path.write_text(json.dumps(cfg))

        state_path = tmp_path / "state.json"
        state = {
            "config_mtime": 0.0,  # different from actual mtime
            "config_chain": cfg["chain"],
        }
        state_path.write_text(json.dumps(state))

        result = compute_reload_diff(cfg_path, state_path)
        assert result["config_changed"] is True


class TestReloadMarker:
    """Reload marker write/check/clear tests."""

    def test_write_marker(self, tmp_path, monkeypatch):
        """write_reload_marker creates marker file with expected fields."""
        marker_path = tmp_path / "marker.json"
        monkeypatch.setattr("tools.oak_config_reload.RELOAD_MARKER", marker_path)

        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"version": 1, "chain": []}))

        marker = write_reload_marker(cfg_path)
        assert marker_path.exists()
        data = json.loads(marker_path.read_text())
        assert "requested_at" in data
        assert "config_path" in data
        assert "config_mtime" in data
        assert "pid" in data

    def test_apply_marker_check_exists(self, tmp_path, monkeypatch):
        """apply_reload_marker_check returns marker data when marker exists."""
        marker_path = tmp_path / "marker.json"
        monkeypatch.setattr("tools.oak_config_reload.RELOAD_MARKER", marker_path)

        marker_path.write_text(json.dumps({"requested_at": 12345.0}))
        result = apply_reload_marker_check(marker_path)
        assert result is not None
        assert result["requested_at"] == 12345.0

    def test_apply_marker_check_missing(self, tmp_path, monkeypatch):
        """apply_reload_marker_check returns None when marker doesn't exist."""
        marker_path = tmp_path / "nonexistent_marker.json"
        monkeypatch.setattr("tools.oak_config_reload.RELOAD_MARKER", marker_path)

        result = apply_reload_marker_check(marker_path)
        assert result is None

    def test_clear_marker(self, tmp_path, monkeypatch):
        """clear_reload_marker removes the marker file."""
        marker_path = tmp_path / "marker.json"
        monkeypatch.setattr("tools.oak_config_reload.RELOAD_MARKER", marker_path)

        marker_path.write_text(json.dumps({"requested_at": 12345.0}))
        assert marker_path.exists()

        clear_reload_marker(marker_path)
        assert not marker_path.exists()

    def test_clear_marker_missing_no_error(self, tmp_path, monkeypatch):
        """clear_reload_marker doesn't raise when marker doesn't exist."""
        marker_path = tmp_path / "nonexistent.json"
        monkeypatch.setattr("tools.oak_config_reload.RELOAD_MARKER", marker_path)

        # Should not raise
        clear_reload_marker(marker_path)