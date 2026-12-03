"""Tests for poly_us_incentives.py -- LIP scoring and reward math."""
import pytest

import config
from poly_us_incentives import lip_reward, lip_score, lip_settings


def test_score_math():
    """0.30 ** 2 * 1000 = 90."""
    assert lip_score(0.30, 2, 1000) == pytest.approx(90.0)


def test_score_zero_ticks():
    """Best quote: DF ** 0 = 1, so score equals size."""
    assert lip_score(0.30, 0, 1000) == pytest.approx(1000.0)


def test_score_df_one():
    assert lip_score(1.0, 5, 250) == pytest.approx(250.0)


def test_score_invalid_inputs():
    assert lip_score(0.0, 2, 1000) == 0.0  # df <= 0
    assert lip_score(-0.30, 2, 1000) == 0.0  # df <= 0
    assert lip_score(1.5, 2, 1000) == 0.0  # df > 1
    assert lip_score(0.30, -1, 1000) == 0.0  # negative ticks
    assert lip_score(0.30, 2, 0.0) == 0.0  # size <= 0
    assert lip_score(0.30, 2, -5.0) == 0.0  # size <= 0


def test_reward_share():
    """Our 90 of 900 total points from a $1000 pool -> $100."""
    assert lip_reward([90.0], [90.0, 810.0], 1000.0, True) == pytest.approx(100.0)


def test_reward_target_size_gate():
    assert lip_reward([90.0], [90.0, 810.0], 1000.0, False) == 0.0


def test_reward_max_spread_gate():
    assert lip_reward([90.0], [90.0, 810.0], 1000.0, True, max_spread_ok=False) == 0.0


def test_reward_zero_pool():
    assert lip_reward([90.0], [90.0, 810.0], 0.0, True) == 0.0


def test_reward_empty_lists():
    assert lip_reward([], [90.0, 810.0], 1000.0, True) == 0.0
    assert lip_reward([90.0], [], 1000.0, True) == 0.0


def test_settings_defaults(monkeypatch):
    """Absent config knobs fall back to the documented defaults."""
    for name in (
        "POLY_US_LIP_POOL_PER_HOUR_USD",
        "POLY_US_LIP_DISCOUNT_FACTOR",
        "POLY_US_LIP_TARGET_SIZE",
    ):
        monkeypatch.delattr(config, name, raising=False)
    s = lip_settings()
    assert s["pool_per_hour_usd"] == 0.0
    assert s["discount_factor"] == 0.30
    assert s["target_size"] == 0


def test_settings_reads_config(monkeypatch):
    monkeypatch.setattr(config, "POLY_US_LIP_POOL_PER_HOUR_USD", 25.0, raising=False)
    monkeypatch.setattr(config, "POLY_US_LIP_DISCOUNT_FACTOR", 0.5, raising=False)
    monkeypatch.setattr(config, "POLY_US_LIP_TARGET_SIZE", 150, raising=False)
    s = lip_settings()
    assert s["pool_per_hour_usd"] == 25.0
    assert s["discount_factor"] == 0.5
    assert s["target_size"] == 150
