"""Focused tests for platt_scale() and _calibrate_model_prob() in signals.py."""

import math

import config
import signals


def test_platt_identity_at_a1_b0():
    """At a=1.0, b=0.0, platt_scale is identity (within floating point)."""
    for p in [0.01, 0.1, 0.25, 0.5, 0.75, 0.9, 0.99]:
        result = signals.platt_scale(p, a=1.0, b=0.0)
        assert abs(result - p) < 1e-9, f"p={p}: got {result}"


def test_platt_clipping_input_and_output():
    """Input extreme values clipped to [1e-6, 1-1e-6]; output clipped to [0.01, 0.99]."""
    # p=0 should not produce 0 (input clip 1e-6 -> output ~1e-6, then output clip 0.01)
    assert signals.platt_scale(0.0, a=1.0, b=0.0) >= 0.01
    # p=1 should not produce 1
    assert signals.platt_scale(1.0, a=1.0, b=0.0) <= 0.99
    # p slightly below 0.01 still outputs at least 0.01
    assert signals.platt_scale(0.001, a=1.0, b=0.0) >= 0.01
    # p slightly above 0.99 still outputs at most 0.99
    assert signals.platt_scale(0.999, a=1.0, b=0.0) <= 0.99


def test_platt_nan_inf_fallback():
    """NaN/inf inputs fall back to 0.5 (clipped to [0.01,0.99])."""
    assert signals.platt_scale(float("nan"), a=1.0, b=0.0) == 0.5
    assert signals.platt_scale(float("inf"), a=1.0, b=0.0) == 0.5
    assert signals.platt_scale(float("-inf"), a=1.0, b=0.0) == 0.5
    # NaN a or b also fallback
    assert signals.platt_scale(0.5, a=float("nan"), b=0.0) == 0.5
    assert signals.platt_scale(0.5, a=1.0, b=float("inf")) == 0.5


def test_platt_monotonic_for_positive_a():
    """For a>0, platt_scale is monotonically non-decreasing in p."""
    probs = [0.01, 0.1, 0.25, 0.5, 0.75, 0.9, 0.99]
    results = [signals.platt_scale(p, a=2.0, b=0.0) for p in probs]
    for i in range(len(results) - 1):
        assert results[i] <= results[i + 1] + 1e-12, (
            f"not monotonic: {results[i]} > {results[i+1]}"
        )


def test_platt_extreme_z_clamp():
    """Extreme z values are clamped to +-30, preventing overflow."""
    # Very large a should still produce finite output <= 0.99
    r = signals.platt_scale(0.99, a=100.0, b=0.0)
    assert math.isfinite(r)
    assert r <= 0.99
    # Very large negative a should still produce finite output >= 0.01
    r = signals.platt_scale(0.99, a=-100.0, b=0.0)
    assert math.isfinite(r)
    assert r >= 0.01


def test_calibrate_default_off_preserves_claimed(monkeypatch):
    """When PLATT_CALIBRATION_ENABLED=False (default), _calibrate_model_prob returns claimed unchanged."""
    monkeypatch.setattr(config, "PLATT_CALIBRATION_ENABLED", False)
    monkeypatch.setattr(config, "MODEL_PROB_CALIBRATION_ENABLED", False)
    for p in [0.01, 0.3, 0.5, 0.7, 0.99]:
        assert signals._calibrate_model_prob(p) == p


def test_calibrate_enabled_applies_platt_scale(monkeypatch):
    """When PLATT_CALIBRATION_ENABLED=True, _calibrate_model_prob applies platt_scale."""
    monkeypatch.setattr(config, "PLATT_CALIBRATION_ENABLED", True)
    monkeypatch.setattr(config, "PLATT_CALIBRATION_A", 2.0)
    monkeypatch.setattr(config, "PLATT_CALIBRATION_B", 0.0)
    claimed = 0.7
    result = signals._calibrate_model_prob(claimed)
    expected = signals.platt_scale(claimed, a=2.0, b=0.0)
    assert abs(result - expected) < 1e-12


def test_config_knob_names():
    """Config has the expected PLATT_CALIBRATION_* knobs with correct defaults."""
    assert hasattr(config, "PLATT_CALIBRATION_ENABLED")
    assert hasattr(config, "PLATT_CALIBRATION_A")
    assert hasattr(config, "PLATT_CALIBRATION_B")
    assert config.PLATT_CALIBRATION_ENABLED is False
    assert config.PLATT_CALIBRATION_A == 1.0
    assert config.PLATT_CALIBRATION_B == 0.0
    # env var name check
    assert config.PLATT_CALIBRATION_ENABLED == (False)
