#!/usr/bin/env python3
"""Unit tests for tools/oak_config_reload.py (GAP103-13).

Covers load_config, config_mtime, diff_providers, compute_reload_diff,
write_reload_marker, apply_reload_marker_check, clear_reload_marker.
DRY only: pure/mocked fixtures, no live network/keys/services.
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import oak_config_reload as ocr


# ---------------------------------------------------------------------------
# load_config
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_load_config_valid(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 2, "chain": [{"provider_id": "a"}]}))
        raw = ocr.load_config(cfg)
        assert raw["version"] == 2
        assert raw["chain"] == [{"provider_id": "a"}]

    def test_load_config_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ocr.load_config(tmp_path / "does_not_exist.json")

    def test_load_config_missing_chain_key(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 1}))
        with pytest.raises(ValueError, match="missing 'chain' key"):
            ocr.load_config(cfg)


# ---------------------------------------------------------------------------
# config_mtime
# ---------------------------------------------------------------------------

class TestConfigMtime:
    def test_config_mtime_existing(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text("{}")
        mtime = ocr.config_mtime(cfg)
        assert mtime == cfg.stat().st_mtime

    def test_config_mtime_missing(self, tmp_path):
        assert ocr.config_mtime(tmp_path / "nope.json") == 0.0


# ---------------------------------------------------------------------------
# diff_providers
# ---------------------------------------------------------------------------

class TestDiffProviders:
    _provider = lambda self, pid, **kw: {"provider_id": pid, **kw}

    def test_diff_providers_added_removed_and_changed(self):
        old = [self._provider("a", weight=10), self._provider("b", weight=20)]
        new = [self._provider("a", weight=10), self._provider("c", weight=30)]
        diff = ocr.diff_providers(old, new)
        assert diff["added"] == ["c"]
        assert diff["removed"] == ["b"]
        assert diff["unchanged"] == ["a"]
        assert diff["total_old"] == 2
        assert diff["total_new"] == 2

    def test_diff_providers_changed_field(self):
        old = [self._provider("a", weight=10, rpm_limit=100)]
        new = [self._provider("a", weight=99, rpm_limit=100)]
        diff = ocr.diff_providers(old, new)
        assert "a" in diff["changed"]
        assert diff["changed"]["a"]["weight"] == (10, 99)
        assert "rpm_limit" not in diff["changed"]["a"]

    def test_diff_providers_no_changes(self):
        p = [self._provider("a", weight=10)]
        diff = ocr.diff_providers(p, p)
        assert diff["added"] == []
        assert diff["removed"] == []
        assert diff["changed"] == {}
        assert diff["unchanged"] == ["a"]

    def test_diff_providers_both_empty(self):
        diff = ocr.diff_providers([], [])
        assert diff["added"] == []
        assert diff["removed"] == []
        assert diff["changed"] == {}
        assert diff["unchanged"] == []

    def test_diff_providers_missing_provider_id_key(self):
        # provider_id missing -> KeyError is expected (buggy input)
        with pytest.raises(KeyError):
            ocr.diff_providers([{"weight": 1}], [{"weight": 2}])


# ---------------------------------------------------------------------------
# compute_reload_diff
# ---------------------------------------------------------------------------

class TestComputeReloadDiff:
    def setup_method(self):
        self.tmp = Path("/tmp/oak_test_state")
        self.tmp.mkdir(exist_ok=True)

    def test_compute_reload_diff_no_previous_config(self, tmp_path, monkeypatch):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 1, "chain": [{"provider_id": "a"}]}))
        state = tmp_path / "state.json"  # does not exist
        with patch.object(ocr, "DEFAULT_CONFIG_PATH", cfg), patch.object(
            ocr, "DEFAULT_STATE_PATH", state
        ):
            result = ocr.compute_reload_diff(cfg, state)
        assert result["config_changed"] is True
        assert result["diff"] == {"note": "no_previous_config"}
        assert result["version"] == 1

    def test_compute_reload_diff_config_unchanged(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 1, "chain": [{"provider_id": "a"}]}))
        state = tmp_path / "state.json"
        state.write_text(
            json.dumps({"config_mtime": cfg.stat().st_mtime, "config_chain": [{"provider_id": "a"}]})
        )
        result = ocr.compute_reload_diff(cfg, state)
        assert result["config_changed"] is False
        assert result["diff"]["added"] == []
        assert result["diff"]["unchanged"] == ["a"]

    def test_compute_reload_diff_config_changed(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 1, "chain": [{"provider_id": "a"}]}))
        state = tmp_path / "state.json"
        state.write_text(json.dumps({"config_mtime": 0.0, "config_chain": []}))
        result = ocr.compute_reload_diff(cfg, state)
        assert result["config_changed"] is True

    def test_compute_reload_diff_sidecar_fallback(self, tmp_path):
        cfg = tmp_path / "oak.json"
        cfg.write_text(json.dumps({"version": 1, "chain": [{"provider_id": "a", "weight": 5}]}))
        state = tmp_path / "state.json"
        state.write_text(json.dumps({"config_mtime": 0.0, "config_chain": []}))
        sidecar = tmp_path / "state.config.json"
        sidecar.write_text(json.dumps({"chain": [{"provider_id": "a", "weight": 5}]}))
        result = ocr.compute_reload_diff(cfg, state)
        assert result["diff"]["added"] == []  # same provider as sidecar
        assert result["diff"]["unchanged"] == ["a"]


# ---------------------------------------------------------------------------
# write_reload_marker
# ---------------------------------------------------------------------------

class TestWriteReloadMarker:
    def test_write_reload_marker_content(self, tmp_path, monkeypatch):
        marker = tmp_path / "reload_request.json"
        monkeypatch.setattr(ocr, "RELOAD_MARKER", marker)
        cfg = tmp_path / "oak.json"
        cfg.write_text("{}")
        returned = ocr.write_reload_marker(cfg)
        assert returned == marker
        assert marker.exists()
        data = json.loads(marker.read_text())
        assert "requested_at" in data
        assert data["config_path"] == str(cfg)
        assert data["config_mtime"] == cfg.stat().st_mtime
        assert data["pid"] == __import__("os").getpid()


# ---------------------------------------------------------------------------
# apply_reload_marker_check
# ---------------------------------------------------------------------------

class TestApplyReloadMarkerCheck:
    def test_apply_reload_marker_check_none_when_missing(self, tmp_path):
        missing = tmp_path / "no_marker.json"
        assert ocr.apply_reload_marker_check(missing) is None

    def test_apply_reload_marker_check_valid(self, tmp_path, monkeypatch):
        marker = tmp_path / "reload.json"
        marker.write_text(json.dumps({"requested_at": 123.0, "pid": 1}))
        monkeypatch.setattr(ocr, "RELOAD_MARKER", marker)
        result = ocr.apply_reload_marker_check(marker)
        assert result == {"requested_at": 123.0, "pid": 1}

    def test_apply_reload_marker_check_malformed(self, tmp_path, monkeypatch):
        marker = tmp_path / "reload.json"
        marker.write_text("{not json}")
        monkeypatch.setattr(ocr, "RELOAD_MARKER", marker)
        assert ocr.apply_reload_marker_check(marker) is None


# ---------------------------------------------------------------------------
# clear_reload_marker
# ---------------------------------------------------------------------------

class TestClearReloadMarker:
    def test_clear_reload_marker_removes_file(self, tmp_path, monkeypatch):
        marker = tmp_path / "reload.json"
        marker.write_text("{}")
        monkeypatch.setattr(ocr, "RELOAD_MARKER", marker)
        ocr.clear_reload_marker(marker)
        assert not marker.exists()

    def test_clear_reload_marker_missing_ok(self, tmp_path, monkeypatch):
        missing = tmp_path / "nope.json"
        monkeypatch.setattr(ocr, "RELOAD_MARKER", missing)
        ocr.clear_reload_marker(missing)  # should not raise