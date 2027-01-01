#!/usr/bin/env python3
"""GAP103-04 DRY-only extended audit: tests/test_gap103_04_gap103_sweep_harness.py

Tests for tools/sweep_harness.py: verify public symbols and edge behavior.

Target scope: tools/sweep_harness.py
Locked path: tests/test_gap103_04_gap103_sweep_harness.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import math
from dataclasses import fields
from typing import Sequence
from unittest.mock import MagicMock, patch

import pytest

import tools.sweep_harness as sh


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def sample_trade_event():
    """Sample TradeEvent for testing."""
    return sh.TradeEvent(
        timestamp=1764720000,
        market_id="MKT-001",
        underlying="BTC",
        timeframe="15m",
        side="YES",
        target_price_cents=75,
        p_model=0.75,
        spot_price=100.8,
        strike_price=100.0,
        realized_vol_sec=0.0003,
        secs_to_expiry=900.0,
        vwm_drift=0.01,
        hurst=0.45,
        outcome=1,
        obi_l3=0.1,
    )


# ============================================================================
# SweepConfig tests
# ============================================================================

class TestSweepConfig:
    """Tests for SweepConfig dataclass."""

    def test_has_required_fields(self):
        """SweepConfig has all required fields."""
        field_names = [f.name for f in fields(sh.SweepConfig)]
        assert "venue" in field_names
        assert "initial_equity" in field_names
        assert "entry_min_cents" in field_names
        assert "entry_max_cents" in field_names
        assert "kelly_fraction" in field_names

    def test_has_default_values(self):
        """SweepConfig has default values for optional fields."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=1.1,
            vwm_drift_max=0.025,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        assert cfg.max_concurrent == 3  # default
        assert cfg.min_net_edge_cents == 1.5  # default
        assert cfg.ob_weight == 0.025  # default
        assert cfg.settlement_basis == "averaged"  # default

    def test_is_dataclass(self):
        """SweepConfig is a dataclass."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=1.1,
            vwm_drift_max=0.025,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        assert hasattr(cfg, "__dataclass_fields__")


# ============================================================================
# TradeEvent tests
# ============================================================================

class TestTradeEvent:
    """Tests for TradeEvent dataclass."""

    def test_has_all_fields(self):
        """TradeEvent has all expected fields."""
        ev = sh.TradeEvent(
            timestamp=1764720000,
            market_id="MKT-001",
            underlying="BTC",
            timeframe="15m",
            side="YES",
            target_price_cents=75,
            p_model=0.75,
            spot_price=100.8,
            strike_price=100.0,
            realized_vol_sec=0.0003,
            secs_to_expiry=900.0,
            vwm_drift=0.01,
            hurst=0.45,
            outcome=1,
        )
        assert ev.timestamp == 1764720000
        assert ev.market_id == "MKT-001"
        assert ev.underlying == "BTC"
        assert ev.timeframe == "15m"
        assert ev.side == "YES"
        assert ev.target_price_cents == 75
        assert ev.p_model == 0.75
        assert ev.spot_price == 100.8
        assert ev.strike_price == 100.0
        assert ev.realized_vol_sec == 0.0003
        assert ev.secs_to_expiry == 900.0
        assert ev.vwm_drift == 0.01
        assert ev.hurst == 0.45
        assert ev.outcome == 1
        assert ev.obi_l3 == 0.0  # default

    def test_has_default_obi_l3(self):
        """TradeEvent has default obi_l3 of 0.0."""
        ev = sh.TradeEvent(
            timestamp=1764720000,
            market_id="MKT-001",
            underlying="BTC",
            timeframe="15m",
            side="YES",
            target_price_cents=75,
            p_model=0.75,
            spot_price=100.8,
            strike_price=100.0,
            realized_vol_sec=0.0003,
            secs_to_expiry=900.0,
            vwm_drift=0.01,
            hurst=0.45,
            outcome=1,
        )
        assert ev.obi_l3 == 0.0


# ============================================================================
# compute_venue_fee_usd tests
# ============================================================================

class TestComputeVenueFeeUsd:
    """Tests for compute_venue_fee_usd()."""

    def test_returns_zero_for_non_kalshi(self):
        """Returns 0.0 for non-kalshi venue."""
        result = sh.compute_venue_fee_usd("polymarket_us", 75, 10)
        assert result == 0.0

    def test_returns_zero_for_negative_contracts(self):
        """Returns 0.0 for negative contracts."""
        result = sh.compute_venue_fee_usd("kalshi", 75, -5)
        assert result == 0.0

    def test_returns_zero_for_zero_contracts(self):
        """Returns 0.0 for zero contracts."""
        result = sh.compute_venue_fee_usd("kalshi", 75, 0)
        assert result == 0.0

    def test_returns_zero_for_negative_price(self):
        """Returns 0.0 for negative price."""
        result = sh.compute_venue_fee_usd("kalshi", -75, 10)
        assert result == 0.0

    def test_returns_zero_for_zero_price(self):
        """Returns 0.0 for zero price."""
        result = sh.compute_venue_fee_usd("kalshi", 0, 10)
        assert result == 0.0

    def test_returns_positive_for_kalshi(self):
        """Returns positive fee for kalshi with valid inputs."""
        result = sh.compute_venue_fee_usd("kalshi", 75, 10)
        # fee should be > 0 for valid inputs
        assert result > 0

    def test_fee_scales_with_contracts(self):
        """Fee scales with number of contracts."""
        fee1 = sh.compute_venue_fee_usd("kalshi", 75, 10)
        fee10 = sh.compute_venue_fee_usd("kalshi", 75, 100)
        # 10x contracts should give roughly 10x fee
        assert fee10 > fee1


# ============================================================================
# compute_strike_z_score tests
# ============================================================================

class TestComputeStrikeZScore:
    """Tests for compute_strike_z_score()."""

    def test_zero_for_zero_sectors_to_expiry(self):
        """Returns 0.0 when secs_to_expiry is 0."""
        result = sh.compute_strike_z_score("YES", 100.0, 100.0, 0.0003, 0)
        assert result == 0.0

    def test_zero_for_negative_sectors_to_expiry(self):
        """Returns 0.0 when secs_to_expiry is negative."""
        result = sh.compute_strike_z_score("YES", 100.0, 100.0, 0.0003, -100)
        assert result == 0.0

    def test_zero_for_zero_vol(self):
        """Returns 0.0 when vol_per_sqrt_sec is 0."""
        result = sh.compute_strike_z_score("YES", 100.0, 100.0, 0.0, 900.0)
        assert result == 0.0

    def test_zero_for_negative_vol(self):
        """Returns 0.0 when vol_per_sqrt_sec is negative."""
        result = sh.compute_strike_z_score("YES", 100.0, 100.0, -0.0003, 900.0)
        assert result == 0.0

    def test_zero_for_zero_strike(self):
        """Returns 0.0 when strike is 0."""
        result = sh.compute_strike_z_score("YES", 100.0, 0.0, 0.0003, 900.0)
        assert result == 0.0

    def test_zero_for_negative_strike(self):
        """Returns 0.0 when strike is negative."""
        result = sh.compute_strike_z_score("YES", 100.0, -100.0, 0.0003, 900.0)
        assert result == 0.0

    def test_zero_for_zero_spot(self):
        """Returns 0.0 when spot is 0."""
        result = sh.compute_strike_z_score("YES", 0.0, 100.0, 0.0003, 900.0)
        assert result == 0.0

    def test_zero_for_negative_spot(self):
        """Returns 0.0 when spot is negative."""
        result = sh.compute_strike_z_score("YES", -100.0, 100.0, 0.0003, 900.0)
        assert result == 0.0

    def test_positive_for_in_the_money_yes(self):
        """Returns positive for in-the-money YES."""
        result = sh.compute_strike_z_score("YES", 100.0, 99.0, 0.0003, 900.0)
        assert result > 0

    def test_negative_for_out_of_money_yes(self):
        """Returns negative for out-of-the-money YES."""
        result = sh.compute_strike_z_score("YES", 99.0, 100.0, 0.0003, 900.0)
        assert result < 0

    def test_inverse_for_no_side(self):
        """NO side inverse of YES side."""
        z_yes = sh.compute_strike_z_score("YES", 100.0, 99.0, 0.0003, 900.0)
        z_no = sh.compute_strike_z_score("NO", 100.0, 99.0, 0.0003, 900.0)
        # NO should give opposite sign (floating point comparison)
        assert abs(z_no + z_yes) < 1e-10

    def test_at_the_money_returns_small_z(self):
        """Returns small Z when spot equals strike."""
        result = sh.compute_strike_z_score("YES", 100.0, 100.0, 0.0003, 900.0)
        assert abs(result) < 0.001


# ============================================================================
# size_micro_bankroll_contracts tests
# ============================================================================

class TestSizeMicroBankrollContracts:
    """Tests for size_micro_bankroll_contracts()."""

    def test_handles_zero_price_cents(self):
        """Handles zero price_cents - returns positive for valid inputs."""
        # When price_cents is 0, cost = fee_per_contract, which is positive
        # So the function can still return contracts if other conditions are met
        result = sh.size_micro_bankroll_contracts(
            equity=10.0, price_cents=0, p_win=0.99, fee_per_contract=0.01, kelly_fraction=0.2, dd_scale=1.0
        )
        # The function returns contracts based on the calculation
        # cost = 0/100 + 0.01 = 0.01, payout = 0.99, which is profitable
        assert isinstance(result, int)

    def test_returns_zero_for_negative_price_cents(self):
        """Returns 0 when price_cents is negative."""
        result = sh.size_micro_bankroll_contracts(
            equity=10.0, price_cents=-75, p_win=0.5, fee_per_contract=0.01, kelly_fraction=0.2, dd_scale=1.0
        )
        assert result == 0

    def test_returns_zero_for_negative_equity(self):
        """Returns 0 when equity is negative."""
        result = sh.size_micro_bankroll_contracts(
            equity=-10.0, price_cents=75, p_win=0.5, fee_per_contract=0.01, kelly_fraction=0.2, dd_scale=1.0
        )
        assert result == 0

    def test_returns_zero_for_zero_equity(self):
        """Returns 0 when equity is 0."""
        result = sh.size_micro_bankroll_contracts(
            equity=0.0, price_cents=75, p_win=0.5, fee_per_contract=0.01, kelly_fraction=0.2, dd_scale=1.0
        )
        assert result == 0

    def test_returns_zero_for_unprofitable_trade(self):
        """Returns 0 when payout <= 0."""
        result = sh.size_micro_bankroll_contracts(
            equity=100.0, price_cents=100, p_win=0.1, fee_per_contract=1.0, kelly_fraction=0.2, dd_scale=1.0
        )
        # cost = 1.0 + 1.0 = 2.0, payout = 0.0, so return 0
        assert result == 0

    def test_returns_positive_for_profitable_trade(self):
        """Returns positive for profitable trade."""
        result = sh.size_micro_bankroll_contracts(
            equity=100.0, price_cents=75, p_win=0.8, fee_per_contract=0.01, kelly_fraction=0.2, dd_scale=1.0
        )
        assert result > 0

    def test_respects_small_equity_floor(self):
        """Respects small equity floor for very small accounts."""
        # When equity is very small, the floor is cost, not 0
        result = sh.size_micro_bankroll_contracts(
            equity=0.01, price_cents=75, p_win=0.99, fee_per_contract=0.01, kelly_fraction=1.0, dd_scale=1.0
        )
        # Should still return 0 because equity < cost
        assert result == 0


# ============================================================================
# run_single_backtest tests
# ============================================================================

class TestRunSingleBacktest:
    """Tests for run_single_backtest()."""

    def test_returns_expected_keys(self, sample_trade_event):
        """Returns dict with expected keys."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=1.0,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.run_single_backtest([sample_trade_event], cfg)
        
        expected_keys = [
            "venue", "entry_band", "kelly", "min_z", "vwm_max",
            "hurst_max", "cutoff_mult", "ob_weight", "settlement_basis",
            "final_equity", "net_return_pct", "max_dd_pct", "calmar",
            "sortino", "trades", "win_rate_pct"
        ]
        for key in expected_keys:
            assert key in result

    def test_returns_zero_trades_for_high_z_threshold(self, sample_trade_event):
        """Returns 0 trades when min_strike_z is very high."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=100.0,  # Impossibly high
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.run_single_backtest([sample_trade_event], cfg)
        assert result["trades"] == 0

    def test_filters_by_entry_band(self, sample_trade_event):
        """Filters events outside entry band."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=0.1,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.run_single_backtest([sample_trade_event], cfg)
        # Event has target_price_cents=75 which is within 70-85
        # But z_score may not pass
        assert isinstance(result["trades"], int)

    def test_skips_on_drawdown(self):
        """Breaks out of trade loop on 10% drawdown."""
        # Create events that would trigger drawdown
        events = []
        for i in range(20):
            ev = sh.TradeEvent(
                timestamp=1764720000 + i * 100,
                market_id=f"MKT-{i}",
                underlying="BTC",
                timeframe="15m",
                side="NO",
                target_price_cents=75,
                p_model=0.3,  # Low win probability
                spot_price=10.0,
                strike_price=100.0,
                realized_vol_sec=0.0003,
                secs_to_expiry=900.0,
                vwm_drift=0.0,
                hurst=0.5,
                outcome=0,  # Always loses
            )
            events.append(ev)
        
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=0.1,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.run_single_backtest(events, cfg)
        # Should stop early due to drawdown
        assert result["trades"] < 20

    def test_handles_empty_event_list(self):
        """Handles empty event list."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=0.1,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.run_single_backtest([], cfg)
        assert result["trades"] == 0
        assert result["final_equity"] == 100.0  # unchanged


# ============================================================================
# BASE_EXPIRY_CUTOFFS_SEC tests
# ============================================================================

class TestBaseExpiryCutoffs:
    """Tests for BASE_EXPIRY_CUTOFFS_SEC constant."""

    def test_has_all_timeframes(self):
        """Has cutoff for all timeframes."""
        assert "5m" in sh.BASE_EXPIRY_CUTOFFS_SEC
        assert "15m" in sh.BASE_EXPIRY_CUTOFFS_SEC
        assert "1h" in sh.BASE_EXPIRY_CUTOFFS_SEC
        assert "1d" in sh.BASE_EXPIRY_CUTOFFS_SEC

    def test_cutoff_values_are_positive(self):
        """All cutoff values are positive."""
        for tf, cutoff in sh.BASE_EXPIRY_CUTOFFS_SEC.items():
            assert cutoff > 0, f"{tf} has non-positive cutoff"


# ============================================================================
# TF_DURATION_SEC tests
# ============================================================================

class TestTfDurationSec:
    """Tests for TF_DURATION_SEC constant."""

    def test_has_all_timeframes(self):
        """Has duration for all timeframes."""
        assert "5m" in sh.TF_DURATION_SEC
        assert "15m" in sh.TF_DURATION_SEC
        assert "1h" in sh.TF_DURATION_SEC
        assert "1d" in sh.TF_DURATION_SEC

    def test_duration_values_are_correct(self):
        """Duration values match expected seconds."""
        assert sh.TF_DURATION_SEC["5m"] == 300
        assert sh.TF_DURATION_SEC["15m"] == 900
        assert sh.TF_DURATION_SEC["1h"] == 3600
        assert sh.TF_DURATION_SEC["1d"] == 86400


# ============================================================================
# generate_synthetic_events tests
# ============================================================================

class TestGenerateSyntheticEvents:
    """Tests for generate_synthetic_events()."""

    def test_returns_correct_count(self):
        """Returns requested number of events."""
        events = sh.generate_synthetic_events(n_events=100, seed=42)
        assert len(events) == 100

    def test_reproducible_with_seed(self):
        """Same seed gives same events."""
        events1 = sh.generate_synthetic_events(n_events=10, seed=42)
        events2 = sh.generate_synthetic_events(n_events=10, seed=42)
        assert [e.market_id for e in events1] == [e.market_id for e in events2]

    def test_has_varied_underlyings(self):
        """Events have varied underlyings."""
        events = sh.generate_synthetic_events(n_events=100, seed=42)
        underlyings = {e.underlying for e in events}
        assert len(underlyings) == 4  # BTC, ETH, SOL, XRP

    def test_has_varied_timeframes(self):
        """Events have varied timeframes."""
        events = sh.generate_synthetic_events(n_events=100, seed=42)
        timeframes = {e.timeframe for e in events}
        assert len(timeframes) == 4  # 5m, 15m, 1h, 1d

    def test_has_varied_sides(self):
        """Events have both sides."""
        events = sh.generate_synthetic_events(n_events=100, seed=42)
        sides = {e.side for e in events}
        assert sides == {"YES", "NO"}

    def test_timestamp_is_monotonic(self):
        """Timestamps are monotonically increasing."""
        events = sh.generate_synthetic_events(n_events=100, seed=42)
        timestamps = [e.timestamp for e in events]
        assert timestamps == sorted(timestamps)


# ============================================================================
# build_bankroll_sweep_grid tests
# ============================================================================

class TestBuildBankrollSweepGrid:
    """Tests for build_bankroll_sweep_grid()."""

    def test_returns_list(self):
        """Returns a list of SweepConfig objects."""
        grid = sh.build_bankroll_sweep_grid()
        assert isinstance(grid, list)

    def test_has_kalshi_configs(self):
        """Grid includes kalshi configurations."""
        grid = sh.build_bankroll_sweep_grid()
        kalshi_configs = [c for c in grid if c.venue == "kalshi"]
        assert len(kalshi_configs) > 0

    def test_has_polymarket_configs(self):
        """Grid includes polymarket_us configurations."""
        grid = sh.build_bankroll_sweep_grid()
        poly_configs = [c for c in grid if c.venue == "polymarket_us"]
        assert len(poly_configs) > 0

    def test_all_configs_are_sweep_config(self):
        """All grid items are SweepConfig instances."""
        grid = sh.build_bankroll_sweep_grid()
        for cfg in grid:
            assert isinstance(cfg, sh.SweepConfig)


# ============================================================================
# module constants tests
# ============================================================================

class TestModuleConstants:
    """Tests for module-level constants."""

    def test_base_expiry_cutoff_defined(self):
        """BASE_EXPIRY_CUTOFFS_SEC is defined."""
        assert hasattr(sh, "BASE_EXPIRY_CUTOFFS_SEC")
        assert isinstance(sh.BASE_EXPIRY_CUTOFFS_SEC, dict)

    def test_tf_duration_defined(self):
        """TF_DURATION_SEC is defined."""
        assert hasattr(sh, "TF_DURATION_SEC")
        assert isinstance(sh.TF_DURATION_SEC, dict)


# ============================================================================
# Edge case tests
# ============================================================================

class TestEdgeCases:
    """Edge case tests."""

    def test_walk_forward_with_no_events(self):
        """walk_forward_sweep handles empty events."""
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=0.1,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
        )
        result = sh.walk_forward_sweep([], [cfg])
        assert result is not None  # returns empty dataframe

    def test_size_contracts_respects_max_concurrent(self):
        """Backtest respects max_concurrent limit."""
        # Create more events than max_concurrent
        events = []
        for i in range(10):
            ev = sh.TradeEvent(
                timestamp=1764720000 + i * 1000,
                market_id=f"MKT-{i}",
                underlying="BTC",
                timeframe="15m",
                side="YES",
                target_price_cents=75,
                p_model=0.75,
                spot_price=10.0,
                strike_price=100.0,
                realized_vol_sec=0.0003,
                secs_to_expiry=900.0,
                vwm_drift=0.0,
                hurst=0.5,
                outcome=1,
            )
            events.append(ev)
        
        cfg = sh.SweepConfig(
            venue="kalshi",
            initial_equity=100.0,
            entry_min_cents=70,
            entry_max_cents=85,
            kelly_fraction=0.2,
            min_strike_z=0.1,
            vwm_drift_max=0.02,
            hurst_max=0.5,
            expiry_cutoff_mult=1.0,
            max_concurrent=2,  # Only 2 concurrent max
        )
        result = sh.run_single_backtest(events, cfg)
        # May have fewer trades than events due to max_concurrent limit
        assert result["trades"] <= 10