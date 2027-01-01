#!/usr/bin/env python3
"""Fee-schedule correctness checks for Sigma runner and D6 (DRY)."""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, "/opt/HydrogenBot/scripts")
sys.path.insert(0, "/opt/HydrogenBot/tools/edge_search")

from scripts.sigma_parallel_runner import VENUE_PROFILES, taker_fee_fraction, simulate_compounding_curve
from tools.edge_search.d6_cross_venue import (
    POLY_FEE_THETA_C,
    kalshi_taker_fee_dollars,
    poly_fee_dollars,
)


def test_d6_fee_theta_matches_polymarket_us_api_schedule():
    assert POLY_FEE_THETA_C == 0.0695
    assert kalshi_taker_fee_dollars(50) == pytest.approx(0.0175)
    assert poly_fee_dollars(0.50) == pytest.approx(0.017375)


def test_runner_fee_fraction_matches_quadratic_fee_over_stake():
    # fee per contract = r*p*(1-p), stake = p => fraction of stake = r*(1-p)
    assert VENUE_PROFILES["kalshi"]["taker_fee_rate"] == 0.07
    assert VENUE_PROFILES["polymarket_us"]["taker_fee_rate"] == 0.0695
    assert taker_fee_fraction("kalshi", 0.50) == pytest.approx(0.035)
    assert taker_fee_fraction("polymarket_us", 0.50) == pytest.approx(0.03475)
    assert taker_fee_fraction("kalshi", 0.80) == pytest.approx(0.014)


def test_simulate_compounding_curve_applies_venue_fee_to_pnl():
    tiers = [{
        "min_equity_usd": 0, "max_equity_usd": 10_000_000,
        "max_kelly_fraction": 1.0, "max_single_market_exposure_pct": 1.0,
        "max_book_depth_pct": 1.0,
    }]
    results = {}
    for venue in ("kalshi", "polymarket_us"):
        random.seed(0)
        results[venue] = simulate_compounding_curve(
            trade_edges=[0.05], win_probs=[0.99], prices=[0.50],
            kelly_fraction=1.0, venue=venue, tiers=tiers,
        )
    # At 50c: Kalshi cost = 0.07*0.5 + 0.003 = 0.038; PolyUS = 0.0695*0.5 + 0.0025 = 0.03725
    assert results["kalshi"]["terminal_equity"] == pytest.approx(
        10000.0 + 9800.0 * (1.0 - 0.038), abs=0.1)
    assert results["polymarket_us"]["terminal_equity"] == pytest.approx(
        10000.0 + 9800.0 * (1.0 - 0.03725), abs=0.1)
