"""Focused tests for live-only risk floor validation."""
import sys
import pathlib

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import config


def test_live_loose_values_raise(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.50)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.50)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.01)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.1)
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 50.0)
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_conservative_values_pass(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.0018)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.5)
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 0.0018)
    config.validate_live_risk_floors()  # should not raise


def test_dry_run_unaffected(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.50)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.50)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.01)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.1)
    config.validate_live_risk_floors()  # should not raise


def test_live_missing_reference_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DRY_RUN", False)
    # Point __file__ at a temp dir with no reference file.
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_malformed_reference_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DRY_RUN", False)
    ref_dir = tmp_path / "deploy"
    ref_dir.mkdir()
    ref_path = ref_dir / "config-fingerprint.references"
    # Malformed: missing live rows and a bad value.
    ref_path.write_text("live\tPER_TRADE_PCT\tnot-a-number\n")
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_missing_key_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DRY_RUN", False)
    ref_dir = tmp_path / "deploy"
    ref_dir.mkdir()
    ref_path = ref_dir / "config-fingerprint.references"
    # Valid format but missing required keys.
    ref_path.write_text("live\tPER_TRADE_PCT\t0.0018\n")
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_defaults_are_conservative(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    # Even if .env sets 0.50, the function rejects looser-than-reference values.
    # Here we simulate the 0.50 default-fallback scenario by setting values to 0.50.
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.50)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.50)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.5)
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 50.0)
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_nan_max_trade_risk_dollars_raises(monkeypatch):
    """NaN MAX_TRADE_RISK_DOLLARS must be rejected (fail-closed)."""
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.0018)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.5)
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", float("nan"))
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()


def test_live_excessive_max_trade_risk_dollars_raises(monkeypatch):
    """MAX_TRADE_RISK_DOLLARS > 50.0 must be rejected (fail-closed)."""
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0018)
    monkeypatch.setattr(config, "BOOTSTRAP_MAX_FRACTION", 0.0018)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.5)
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 51.0)
    with pytest.raises(ValueError):
        config.validate_live_risk_floors()
