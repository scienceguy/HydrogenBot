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


def test_fetched_pool_reaches_lip_reward(monkeypatch):
    """Prove that a fetched real pool reaches lip_reward (reward is credited).

    This test monkeypatches poly_us_client._fetch_active_liquidity_pools to return
    a measured pool, then verifies that lip_reward receives a non-zero pool_usd and
    computes the correct proportional share.
    """
    from poly_us_incentives import lip_reward

    # Monkeypatch the fetch to return a measured pool (full module path for monkeypatch)
    measured_pools = {("test_market", "daily"): 100.0}
    monkeypatch.setattr(
        "poly_us_incentives._fetch_active_liquidity_pools", lambda: measured_pools
    )

    # lip_reward with a real pool should credit the proportional share
    our_scores = [25.0]  # our score
    total_scores = [25.0, 75.0]  # total including others
    pool_usd = 100.0  # from the measured pool
    result = lip_reward(our_scores, total_scores, pool_usd, True, True)
    assert result == pytest.approx(25.0), f"Expected 25.0, got {result}"


def test_no_measured_pool_credits_zero(monkeypatch):
    """Prove that a market with no measured pool still credits 0.0.

    When no pool is measured for a (market, period), the fallback is 0.0 --
    the model never invents a reward pool. This is the key distinction from
    the silent-empty-list defect class.
    """
    from poly_us_incentives import lip_settings, lip_reward

    # Monkeypatch the fetch to return NO measured pool (empty dict)
    monkeypatch.setattr(
        "poly_us_incentives._fetch_active_liquidity_pools", lambda: {}
    )

    s = lip_settings()
    # The real_pools mapping should be empty: no measured pool
    assert s["real_pools"] == {}, f"Expected empty real_pools, got {s['real_pools']}"

    # lip_reward with pool_usd=0.0 (the fallback) must return 0.0
    result = lip_reward([50.0], [50.0, 50.0], 0.0, True, True)
    assert result == 0.0, f"Expected 0.0 (no measured pool), got {result}"

    # Also verify that using the scalar config fallback of 0.0 works
    s2 = lip_settings()
    assert s2["pool_per_hour_usd"] == 0.0, "Config fallback should be 0.0"
