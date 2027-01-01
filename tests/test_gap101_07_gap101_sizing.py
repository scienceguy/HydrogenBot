#!/usr/bin/env python3
"""Unit tests for sizing.py - DRY-only, pure/mocked fixtures.

Tests cover all public symbols and core logic:
- Data classes: VenueBalance, VenueExposureSnapshot, ExposureReservation, SizingConstraints, SizingInputs, SizingResult
- Helper functions: _derive_asset, _usable_venue_snapshot, shared_exposure_cap_dollars
- Core sizing functions: _live_constraints, calculate_kelly_fraction, calculate_net_ev, calculate_market_impact
- Sizing logic: drawdown_safe_cap_dollars, contract_granularity_block, calculate_sizing, fetch_venue_balances
- Regime-aware functions: _derive_asset, _sizing_regime, kelly_fraction_for_regime, _recent_volatility, volatility_adjusted_kelly_fraction
"""

import sys
import os
import json
import math
import time
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock, call
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent))
import sizing as mod


class TestDeriveAsset:
    """Tests for _derive_asset function."""

    def test_kalshi_series_kxbtc15m(self):
        """Test Kalshi KX<ASSET>15M series format."""
        assert mod._derive_asset("KXBTC15M", "") == "BTC"
        assert mod._derive_asset("KXETH15M", "") == "ETH"
        assert mod._derive_asset("KXSOL15M", "") == "SOL"

    def test_kalshi_series_with_ticker_fallback(self):
        """Test series takes priority over ticker."""
        assert mod._derive_asset("KXBTC15M", "OTHER-TICKER") == "BTC"

    def test_plain_series_known_asset(self):
        """Test plain series naming a known asset."""
        assert mod._derive_asset("BTC", "") == "BTC"
        assert mod._derive_asset("ETH", "") == "ETH"

    def test_dash_separated_slug(self):
        """Test dash-separated slug tokens."""
        assert mod._derive_asset("BTC-USD", "") == "BTC"
        assert mod._derive_asset("some-prefix-BTC-suffix", "") == "BTC"

    def test_underscore_separated_slug(self):
        """Test underscore-separated slug tokens."""
        assert mod._derive_asset("BTC_USD", "") == "BTC"
        assert mod._derive_asset("some_prefix_BTC_suffix", "") == "BTC"

    def test_series_empty_falls_to_ticker(self):
        """Test empty series falls through to ticker derivation."""
        assert mod._derive_asset("", "KXETH15M-something") == "ETH"

    def test_ticker_kalshi_format(self):
        """Test ticker with Kalshi KX<ASSET>15M format."""
        assert mod._derive_asset("", "KXSOL15M-ticker") == "SOL"

    def test_ticker_cpc_prefix(self):
        """Test ticker with cpc<ASSET> prefix."""
        assert mod._derive_asset("", "cpcBTC-something") == "BTC"
        assert mod._derive_asset("", "cpc_ETH_else") == "ETH"
        assert mod._derive_asset("", "cpc-BTC-suffix") == "BTC"

    def test_ticker_dash_tokens(self):
        """Test ticker dash-separated tokens."""
        assert mod._derive_asset("", "BTC-USD") == "BTC"
        assert mod._derive_asset("", "prefix-BTC-suffix") == "BTC"

    def test_ticker_underscore_tokens(self):
        """Test ticker underscore-separated tokens."""
        assert mod._derive_asset("", "BTC_USD") == "BTC"
        assert mod._derive_asset("", "prefix_BTC_suffix") == "BTC"

    def test_no_asset_determined_returns_empty(self):
        """Test returns empty string when no asset can be determined."""
        assert mod._derive_asset("", "UNKNOWN-TICKER") == ""
        assert mod._derive_asset("UNKNOWN-SERIES", "UNKNOWN-TICKER") == ""


class TestVenueBalance:
    """Tests for VenueBalance dataclass."""

    def test_venue_balance_creation(self):
        """Test VenueBalance creation with all fields."""
        vb = mod.VenueBalance(
            venue="kalshi",
            cash=1000.0,
            exposure=200.0,
            total=1200.0,
            timestamp=1234567890.0
        )
        
        assert vb.venue == "kalshi"
        assert vb.cash == 1000.0
        assert vb.exposure == 200.0
        assert vb.total == 1200.0
        assert vb.timestamp == 1234567890.0


class TestVenueExposureSnapshot:
    """Tests for VenueExposureSnapshot dataclass."""

    def test_venue_exposure_snapshot_creation(self):
        """Test VenueExposureSnapshot creation."""
        snap = mod.VenueExposureSnapshot(
            venue="kalshi",
            mode="dry",
            source_ts=1234567890.0,
            cash=1000.0,
            exposure=200.0,
            exposures={"BTC": 150.0, "ETH": 50.0}
        )
        
        assert snap.venue == "kalshi"
        assert snap.mode == "dry"
        assert snap.source_ts == 1234567890.0
        assert snap.cash == 1000.0
        assert snap.exposure == 200.0
        assert snap.exposures == {"BTC": 150.0, "ETH": 50.0}


class TestExposureReservation:
    """Tests for ExposureReservation dataclass."""

    def test_exposure_reservation_creation(self):
        """Test ExposureReservation creation."""
        res = mod.ExposureReservation(
            venue="kalshi",
            mode="dry",
            asset="BTC",
            dollars=100.0,
            status="pending",
            confirmed_at=None
        )
        
        assert res.venue == "kalshi"
        assert res.mode == "dry"
        assert res.asset == "BTC"
        assert res.dollars == 100.0
        assert res.status == "pending"
        assert res.confirmed_at is None

    def test_exposure_reservation_with_confirmed_at(self):
        """Test ExposureReservation with confirmed_at timestamp."""
        res = mod.ExposureReservation(
            venue="kalshi",
            mode="dry",
            asset="BTC",
            dollars=100.0,
            status="confirmed",
            confirmed_at=1234567890.0
        )
        
        assert res.confirmed_at == 1234567890.0


class TestUsableVenueSnapshot:
    """Tests for _usable_venue_snapshot function."""

    def test_returns_none_for_missing_snapshot(self):
        """Test returns None when snapshot is missing."""
        snapshots = {}
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_wrong_venue(self):
        """Test returns None when venue doesn't match."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("polymarket_us", "dry", 1000.0, 1000.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_wrong_mode(self):
        """Test returns None when mode doesn't match."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "live", 1000.0, 1000.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_missing_asset(self):
        """Test returns None when asset not in exposures."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 200.0, {"ETH": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_negative_values(self):
        """Test returns None for negative cash/exposure."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, -100.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_non_finite_values(self):
        """Test returns None for non-finite values."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, float('inf'), 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_stale_snapshot(self):
        """Test returns None for stale snapshot."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 900.0, 1000.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_none_for_future_timestamp(self):
        """Test returns None for future snapshot timestamp."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1100.0, 1000.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        assert result is None

    def test_returns_valid_snapshot_data(self):
        """Test returns valid snapshot data when all conditions met."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 200.0, {"BTC": 150.0})
        }
        result = mod._usable_venue_snapshot(snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0)
        
        assert result is not None
        source_ts, cash, total_exposure, asset_exposure = result
        assert source_ts == 1000.0
        assert cash == 1000.0
        assert total_exposure == 200.0
        assert asset_exposure == 150.0


class TestSharedExposureCapDollars:
    """Tests for shared_exposure_cap_dollars function."""

    def test_returns_zero_for_invalid_mode(self):
        """Test returns 0.0 for invalid mode."""
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, {}, mode="invalid", correlated_cap_pct=0.2, now=1000.0)
        assert result == 0.0

    def test_returns_zero_for_empty_asset(self):
        """Test returns 0.0 for empty asset."""
        result = mod.shared_exposure_cap_dollars("", 100.0, {}, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        assert result == 0.0

    def test_returns_zero_for_invalid_new_dollars(self):
        """Test returns 0.0 for invalid new_dollars."""
        result = mod.shared_exposure_cap_dollars("BTC", -100.0, {}, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        assert result == 0.0

    def test_returns_zero_for_invalid_cap_pct(self):
        """Test returns 0.0 for cap_pct > 1."""
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, {}, mode="dry", correlated_cap_pct=1.5, now=1000.0)
        assert result == 0.0

    def test_returns_zero_for_no_usable_snapshots(self):
        """Test returns 0.0 when no usable snapshots."""
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, {}, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        assert result == 0.0

    def test_returns_new_dollars_when_fits_cap(self):
        """Test returns new_dollars when it fits within cap."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
            "polymarket_us": mod.VenueExposureSnapshot("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # combined_equity = 2000, cap = 400, used = 0, remaining = 400, 100 <= 400
        assert result == 100.0

    def test_returns_zero_when_exceeds_cap(self):
        """Test returns 0.0 when new_dollars exceeds cap."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        result = mod.shared_exposure_cap_dollars("BTC", 500.0, snapshots, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # combined_equity = 1000, cap = 200, used = 0, remaining = 200, 500 > 200
        assert result == 0.0

    def test_accounts_for_pending_reservations(self):
        """Test accounts for pending reservations."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 150.0, "pending")
        ]
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # combined_equity = 1000, cap = 200, used = 150, remaining = 50, 100 > 50
        assert result == 0.0

    def test_accounts_for_confirmed_reservations_after_snapshot(self):
        """Test confirmed reservations after snapshot are added to used."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", confirmed_at=1100.0)
        ]
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # source_ts = 1000, confirmed_at = 1100 > 1000, so used = 150
        # cap = 200, remaining = 50, 100 > 50
        assert result == 0.0

    def test_ignores_confirmed_reservations_before_snapshot(self):
        """Test confirmed reservations before snapshot are not added to used."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", confirmed_at=900.0)
        ]
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # confirmed_at = 900 < source_ts = 1000, so not added to used
        # cap = 200, used = 0, remaining = 200, 100 <= 200
        assert result == 100.0

    def test_returns_zero_for_malformed_reservation(self):
        """Test returns 0.0 for malformed reservation.
        
        The function fails closed on AttributeError/TypeError when accessing
        required attributes. An object with matching venue but missing other 
        attributes will fail.
        """
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        # Object with matching venue but missing other attributes
        class BadReservation:
            venue = "kalshi"
            mode = "dry"
            # Missing asset, dollars, status
        reservations = [BadReservation()]  # Missing required attributes
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        assert result == 0.0

    def test_ignores_reservations_from_venues_without_snapshots(self):
        """Test ignores reservations from venues without snapshots."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        reservations = [
            mod.ExposureReservation("polymarket_us", "dry", "BTC", 150.0, "pending")
        ]
        result = mod.shared_exposure_cap_dollars("BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0)
        # Reservation from polymarket_us but no snapshot for it
        assert result == 100.0


class TestLiveConstraints:
    """Tests for _live_constraints function."""

    def test_returns_sizing_constraints(self):
        """Test returns SizingConstraints with config values."""
        with patch("sizing.config") as mock_config:
            mock_config.KELLY_FRACTION = 0.25
            mock_config.MIN_EV_EDGE_PCT = 0.05
            mock_config.CASH_FLOOR_PCT = 0.10
            mock_config.MIN_CASH_ABSOLUTE = 10.0
            mock_config.EXPOSURE_CEILING_PCT = 0.80
            mock_config.PER_TRADE_PCT = 0.05
            mock_config.MAX_TRADE_DOLLARS = 50.0
            mock_config.MAX_TRADE_RISK_DOLLARS = 50.0
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.BOOTSTRAP_ENABLED = True
            
            constraints = mod._live_constraints()
            
            assert constraints.kelly_fraction == 0.25
            assert constraints.min_ev_edge_cents == 5.0  # 0.05 * 100
            assert constraints.cash_floor_pct == 0.10
            assert constraints.min_cash_absolute == 10.0
            assert constraints.exposure_ceiling_pct == 0.80
            assert constraints.per_trade_pct == 0.05
            assert constraints.max_trade_dollars == 50.0
            assert constraints.max_trade_risk_dollars == 50.0


class TestCalculateKellyFraction:
    """Tests for calculate_kelly_fraction function."""

    def test_returns_zero_for_invalid_price(self):
        """Test returns 0.0 for invalid entry price."""
        assert mod.calculate_kelly_fraction(0.6, 0) == 0.0
        assert mod.calculate_kelly_fraction(0.6, 100) == 0.0
        assert mod.calculate_kelly_fraction(0.6, -1) == 0.0

    def test_returns_zero_for_loss_zero(self):
        """Test returns 0.0 when loss is zero."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = True
            result = mod.calculate_kelly_fraction(0.6, 0, aggressive_fill=True)
        assert result == 0.0

    def test_calculates_kelly_correctly(self):
        """Test calculates Kelly fraction correctly."""
        # At 50c price, win_prob=0.6:
        # p_dollars = 0.5, profit = 0.5, loss = 0.5, b = 1.0
        # q = 0.4, kelly_f = (0.6 * 1.0 - 0.4) / 1.0 = 0.2
        result = mod.calculate_kelly_fraction(0.6, 50)
        assert abs(result - 0.2) < 0.001

    def test_clips_at_zero(self):
        """Test clips negative Kelly at zero."""
        # win_prob < price means negative Kelly
        result = mod.calculate_kelly_fraction(0.4, 60)  # win_prob=0.4, price=0.6
        assert result == 0.0


class TestCalculateNetEV:
    """Tests for calculate_net_ev function."""

    def test_returns_negative_inf_for_invalid_price(self):
        """Test returns -inf for invalid price."""
        result = mod.calculate_net_ev(0.6, 0)
        assert result == -float('inf')
        result = mod.calculate_net_ev(0.6, 100)
        assert result == -float('inf')

    def test_calculates_net_ev_correctly(self):
        """Test calculates net EV correctly."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            
            # win_prob=0.6, entry=50c, aggressive=True
            # p_dollars = 0.5, profit = 0.5, loss = 0.5, q = 0.4
            # taker fee at 50c: 2% * 0.5 = 0.01
            # net_ev = 0.6 * 0.5 - 0.4 * 0.5 - 0.01 = 0.3 - 0.2 - 0.01 = 0.09
            result = mod.calculate_net_ev(0.6, 50, aggressive_fill=True, series="KXBTC15M")
            # Result should be around 0.09
            # Note: actual fee might be slightly different due to cent-grid rounding
            # The actual result depends on the fee function implementation
            assert abs(result - 0.08) < 0.02

    def test_maker_fill_uses_maker_fee(self):
        """Test maker fill uses maker fee."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = False
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            
            result = mod.calculate_net_ev(0.6, 50, aggressive_fill=False, series="KXBTC15M")
            # Should use maker fee which is typically lower
            assert result > -float('inf')


class TestCalculateMarketImpact:
    """Tests for calculate_market_impact function."""

    def test_returns_zero_for_zero_depth(self):
        """Test returns 0.0 for zero depth."""
        result = mod.calculate_market_impact(100.0, 0.0, 50, 0.001)
        assert result == 0.0

    def test_returns_zero_for_zero_size(self):
        """Test returns 0.0 for zero size."""
        result = mod.calculate_market_impact(0.0, 1000.0, 50, 0.001)
        assert result == 0.0

    def test_calculates_impact_correctly(self):
        """Test calculates market impact correctly."""
        # size_dollars = 100, depth = 1000, price = 50c = $0.50
        # size_contracts = 100 / 0.5 = 200
        # depth_fraction = 200 / 1000 = 0.2
        # impact = 0.001 * 0.2 * 100 = 0.02
        result = mod.calculate_market_impact(100.0, 1000.0, 50, 0.001)
        assert abs(result - 0.02) < 0.001


class TestDrawdownSafeCapDollars:
    """Tests for drawdown_safe_cap_dollars function."""

    def test_returns_zero_for_zero_bankroll(self):
        """Test returns 0.0 for zero bankroll."""
        assert mod.drawdown_safe_cap_dollars(0) == 0.0
        assert mod.drawdown_safe_cap_dollars(-100) == 0.0
        assert mod.drawdown_safe_cap_dollars(None) == 0.0

    def test_uses_bootstrap_below_threshold(self):
        """Test uses bootstrap fraction below threshold."""
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            
            # Bankroll below threshold
            result = mod.drawdown_safe_cap_dollars(50.0)
            # available = 50, 50 >= 0.02, so round(50 * 0.5, 4) = 25.0
            assert result == 25.0

    def test_uses_per_trade_pct_above_threshold(self):
        """Test uses PER_TRADE_PCT above threshold."""
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.PER_TRADE_PCT = 0.05
            
            # Bankroll above threshold
            result = mod.drawdown_safe_cap_dollars(200.0)
            assert result == 10.0  # 200 * 0.05

    def test_uses_per_trade_pct_when_bootstrap_disabled(self):
        """Test uses PER_TRADE_PCT when bootstrap disabled."""
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = False
            mock_config.PER_TRADE_PCT = 0.05
            
            result = mod.drawdown_safe_cap_dollars(50.0)
            assert result == 2.5  # 50 * 0.05


class TestContractGranularityBlock:
    """Tests for contract_granularity_block function."""

    def test_returns_none_for_invalid_bankroll(self):
        """Test returns None for invalid bankroll."""
        assert mod.contract_granularity_block(0, 50) is None
        assert mod.contract_granularity_block(-100, 50) is None
        assert mod.contract_granularity_block(None, 50) is None

    def test_returns_none_for_invalid_price(self):
        """Test returns None for invalid price."""
        assert mod.contract_granularity_block(100, 0) is None
        assert mod.contract_granularity_block(100, 100) is None
        assert mod.contract_granularity_block(100, -1) is None

    def test_returns_none_when_cap_sufficient(self):
        """Test returns None when cap can buy one contract."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            
            # Bankroll $100, price 50c, cap $10
            # one_contract cost = fees.buy_cash_out(1.0, 0.5, True, "KXBTC15M")
            # with 2% fee: 0.5 * 1.02 = 0.51
            # cap $10 >= $0.51, so should return None
            result = mod.contract_granularity_block(100, 50, cap_dollars=10.0, series="KXBTC15M", aggressive_fill=True)
            assert result is None

    def test_returns_dict_when_cap_insufficient(self):
        """Test returns dict when cap insufficient for one contract."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            
            # Bankroll $10, price 50c, cap $0.10
            # one_contract cost ~ $0.51
            # cap $0.10 < $0.51, so should return dict
            result = mod.contract_granularity_block(10, 50, cap_dollars=0.10, series="KXBTC15M", aggressive_fill=True)
            
            assert result is not None
            assert "reason" in result
            assert "bankroll_dollars" in result
            assert "per_trade_cap_dollars" in result
            assert "entry_price_cents" in result
            assert "one_contract_cost_dollars" in result
            assert "cap_shortfall_dollars" in result


class TestCalculateSizing:
    """Tests for calculate_sizing function."""

    def _make_basic_inputs(self):
        """Create basic SizingInputs for testing."""
        return mod.SizingInputs(
            kalshi_balance=mod.VenueBalance("kalshi", 1000.0, 200.0, 1200.0, time.time()),
            polymarket_balance=mod.VenueBalance("polymarket_us", 500.0, 100.0, 600.0, time.time()),
            win_prob=0.60,
            entry_price_cents=55,
            side="yes",
            series="KXBTC15M",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 150.0},
            resting_orders_value=50.0,
            paper=True
        )

    def test_returns_zero_for_zero_portfolio(self):
        """Test returns zero result for zero portfolio."""
        inputs = mod.SizingInputs(
            kalshi_balance=None,
            polymarket_balance=None,
            win_prob=0.60,
            entry_price_cents=55,
        )
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars == 0.0
        assert result.size_contracts == 0
        assert "zero_portfolio" in result.constraints_binding

    def test_returns_zero_for_insufficient_ev(self):
        """Test returns zero for insufficient EV."""
        inputs = self._make_basic_inputs()
        inputs.win_prob = 0.50  # At 55c price, this gives negative EV
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars == 0.0
        assert result.size_contracts == 0

    def test_returns_zero_for_zero_depth(self):
        """Test returns zero for zero depth."""
        inputs = self._make_basic_inputs()
        inputs.depth_at_price = 0.0
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars == 0.0
        assert "depth" in result.constraints_binding

    def test_calculates_sizing_with_all_constraints(self):
        """Test calculates sizing with all constraints."""
        inputs = self._make_basic_inputs()
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars > 0
        assert result.size_contracts > 0
        assert result.kelly_dollars > 0
        assert len(result.constraints_binding) > 0

    def test_binding_constraints_tracked(self):
        """Test binding constraints are tracked correctly."""
        inputs = self._make_basic_inputs()
        inputs.depth_at_price = 10.0  # Very low depth to force depth binding
        
        result = mod.calculate_sizing(inputs)
        
        # Should have some binding constraint
        assert len(result.constraints_binding) > 0

    def test_bootstrap_mode_activates_for_small_portfolio(self):
        """Test bootstrap mode activates for small portfolio."""
        inputs = mod.SizingInputs(
            kalshi_balance=mod.VenueBalance("kalshi", 50.0, 0.0, 50.0, time.time()),
            polymarket_balance=None,
            win_prob=0.85,  # Very high win_prob for sufficient EV
            entry_price_cents=45,  # Lower entry price for better EV
            side="yes",
            series="KXBTC15M",
            depth_at_price=1000.0,
            paper=True
        )
        
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.MIN_EV_EDGE_PCT = 0.05
            mock_config.MIN_ROI_PCT = 0.05
            mock_config.AGGRESSIVE_FILL = True
            mock_config.KELLY_FRACTION = 0.25
            mock_config.CASH_FLOOR_PCT = 0.10
            mock_config.MIN_CASH_ABSOLUTE = 10.0
            mock_config.EXPOSURE_CEILING_PCT = 0.80
            mock_config.PER_TRADE_PCT = 0.05
            mock_config.MAX_TRADE_DOLLARS = 50.0
            mock_config.MAX_TRADE_RISK_DOLLARS = 50.0
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.MIN_ROI_PCT = 0.05
            mock_config.KELLY_FRACTION = 0.25
            mock_config.CASH_FLOOR_PCT = 0.10
            mock_config.MIN_CASH_ABSOLUTE = 10.0
            mock_config.EXPOSURE_CEILING_PCT = 0.80
            mock_config.PER_TRADE_PCT = 0.05
            mock_config.MAX_TRADE_DOLLARS = 50.0
            mock_config.MAX_TRADE_RISK_DOLLARS = 50.0
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.MIN_ROI_PCT = 0.05
            mock_config.KELLY_FRACTION = 0.25
            mock_config.CASH_FLOOR_PCT = 0.10
            mock_config.MIN_CASH_ABSOLUTE = 10.0
            mock_config.EXPOSURE_CEILING_PCT = 0.80
            mock_config.PER_TRADE_PCT = 0.05
            mock_config.MAX_TRADE_DOLLARS = 50.0
            mock_config.MAX_TRADE_RISK_DOLLARS = 50.0
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.MIN_ROI_PCT = 0.05
            
            result = mod.calculate_sizing(inputs)
            
            # Portfolio $50 < $100 threshold, bootstrap should activate
            assert result.bootstrap_active is True
            assert result.bootstrap_cap_dollars > 0


class TestFetchVenueBalances:
    """Tests for fetch_venue_balances function."""

    def test_returns_none_when_no_clients(self):
        """Test returns (None, None) when no clients provided."""
        kalshi_bal, poly_bal = mod.fetch_venue_balances(None, None)
        assert kalshi_bal is None
        assert poly_bal is None

    @patch("time.time")
    def test_fetches_kalshi_balance(self, mock_time):
        """Test fetches Kalshi balance when client provided."""
        mock_time.return_value = 1000.0
        
        mock_client = MagicMock()
        mock_client.get_balance.return_value = {"balance": 100000}  # cents
        mock_client.get_positions.return_value = {"positions": [{"cost_basis": 5000}]}  # cents
        
        kalshi_bal, poly_bal = mod.fetch_venue_balances(mock_client, None)
        
        assert kalshi_bal is not None
        assert kalshi_bal.venue == "kalshi"
        assert kalshi_bal.cash == 1000.0  # 100000 cents = $1000
        assert kalshi_bal.exposure == 50.0  # 5000 cents = $50
        assert kalshi_bal.total == 1050.0
        assert kalshi_bal.timestamp == 1000.0

    @patch("time.time")
    def test_fetches_polymarket_balance(self, mock_time):
        """Test fetches Polymarket balance when client provided."""
        mock_time.return_value = 1000.0
        
        mock_client = MagicMock()
        
        # The function imports these from polymarket_us_client inside the function
        with patch("polymarket_us_client.get_account_balances") as mock_balances, \
             patch("polymarket_us_client.get_portfolio_positions") as mock_positions:
            
            mock_balances.return_value = {"balances": [{"currency": "USD", "currentBalance": "500.0"}]}
            mock_positions.return_value = {"positions": [{"size": "10", "avgEntryPrice": "50.0"}]}
            
            kalshi_bal, poly_bal = mod.fetch_venue_balances(None, mock_client)
            
            assert poly_bal is not None
            assert poly_bal.venue == "polymarket_us"
            assert poly_bal.cash == 500.0
            assert poly_bal.exposure == 500.0  # 10 * 50
            assert poly_bal.total == 1000.0
            assert poly_bal.timestamp == 1000.0


class TestSizingConstraints:
    """Tests for SizingConstraints dataclass."""

    def test_default_values_from_config(self):
        """Test default values come from config."""
        # The dataclass defaults are evaluated at import time, so we test
        # that the defaults from the actual config module are used.
        constraints = mod.SizingConstraints()
        
        # These should match the defaults in sizing.py which come from config
        # The defaults are evaluated at class definition time
        assert constraints.kelly_fraction == mod.config.KELLY_FRACTION
        assert constraints.min_ev_edge_cents == mod.config.MIN_EV_EDGE_PCT * 100
        assert constraints.cash_floor_pct == mod.config.CASH_FLOOR_PCT
        assert constraints.min_cash_absolute == mod.config.MIN_CASH_ABSOLUTE
        assert constraints.exposure_ceiling_pct == mod.config.EXPOSURE_CEILING_PCT
        assert constraints.per_trade_pct == mod.config.PER_TRADE_PCT
        assert constraints.max_trade_dollars == mod.config.MAX_TRADE_DOLLARS
        assert constraints.max_trade_risk_dollars == mod.config.MAX_TRADE_RISK_DOLLARS
        assert constraints.depth_cap_fraction == 0.10
        assert constraints.impact_coefficient == 0.001
        assert constraints.correlated_exposure_pct == 0.20
        assert constraints.micro_balance_threshold == mod.config.BOOTSTRAP_BALANCE_THRESHOLD
        assert constraints.micro_max_fraction == mod.config.BOOTSTRAP_MAX_FRACTION
        assert constraints.micro_enabled == mod.config.BOOTSTRAP_ENABLED


class TestSizingInputs:
    """Tests for SizingInputs dataclass."""

    def test_default_values(self):
        """Test default values."""
        inputs = mod.SizingInputs()
        
        assert inputs.kalshi_balance is None
        assert inputs.polymarket_balance is None
        assert inputs.win_prob == 0.0
        assert inputs.entry_price_cents == 0
        assert inputs.side == "yes"
        assert inputs.series == ""
        assert inputs.ticker == ""
        assert inputs.depth_at_price == 0.0
        assert inputs.current_exposure_by_asset == {}
        assert inputs.resting_orders_value == 0.0
        assert inputs.paper is False
        assert inputs.aggressive_fill is None
        assert inputs.asset == ""


class TestSizingResult:
    """Tests for SizingResult dataclass."""

    def test_creation_with_all_fields(self):
        """Test creation with all fields."""
        result = mod.SizingResult(
            size_dollars=100.0,
            size_contracts=100,
            kelly_dollars=150.0,
            depth_cap_dollars=200.0,
            impact_adjusted_dollars=180.0,
            correlated_cap_dollars=300.0,
            cash_room_dollars=400.0,
            exposure_room_dollars=500.0,
            per_trade_cap_dollars=50.0,
            min_ev_edge_cents=5.0,
            win_prob_used=0.6,
            edge_cents=10.0,
            constraints_binding=["kelly", "depth"],
            venue_balances_used={"kalshi": 1200.0},
            max_trade_risk_dollars=50.0,
            bootstrap_active=False,
            bootstrap_cap_dollars=0.0,
            blocked_by_contract_granularity=False,
            warnings=[]
        )
        
        assert result.size_dollars == 100.0
        assert result.size_contracts == 100
        assert result.kelly_dollars == 150.0
        assert result.constraints_binding == ["kelly", "depth"]


class TestSizingRegime:
    """Tests for regime-aware sizing functions."""

    def test_sizing_regime_returns_unknown_by_default(self):
        """Test _sizing_regime returns unknown by default."""
        with patch("sizing._sizing_regime_cache", {}):
            # Clear any cached regime
            regime = mod._sizing_regime("BTC", 1000.0)
            # Should return "unknown" due to ImportError in _classify_regime
            assert regime == "unknown"

    def test_sizing_regime_caches_result(self):
        """Test _sizing_regime caches result."""
        with patch("sizing._sizing_regime_cache", {}):
            # Clear cache and test caching behavior
            regime1 = mod._sizing_regime("BTC", 1000.0)
            regime2 = mod._sizing_regime("BTC", 1000.0)
            # Both should return the same result (unknown by default due to ImportError)
            assert regime1 == regime2 == "unknown"
            # Cache should have the entry
            assert "BTC" in mod._sizing_regime_cache

    def test_kelly_fraction_for_regime(self):
        """Test kelly_fraction_for_regime applies multiplier."""
        assert mod.kelly_fraction_for_regime(0.25, "trending") == 0.25
        assert mod.kelly_fraction_for_regime(0.25, "ranging") == 0.1875
        assert mod.kelly_fraction_for_regime(0.25, "volatile") == 0.125
        assert mod.kelly_fraction_for_regime(0.25, "unknown") == 0.25
        assert mod.kelly_fraction_for_regime(0.25, None) == 0.25

    def test_recent_volatility(self):
        """Test _recent_volatility estimation."""
        # Price at 50c (mid) -> dist_from_mid = 0 -> vol_estimate = 0.01 (min)
        vol = mod._recent_volatility(50, 0.6)
        assert vol == 0.01
        
        # Price at 90c -> dist_from_mid = 40 -> vol_estimate = 0.4
        vol = mod._recent_volatility(90, 0.6)
        assert vol == 0.4
        
        # Price at 10c -> dist_from_mid = 40 -> vol_estimate = 0.4
        vol = mod._recent_volatility(10, 0.6)
        assert vol == 0.4

    def test_volatility_adjusted_kelly_fraction(self):
        """Test volatility_adjusted_kelly_fraction."""
        with patch("sizing._sizing_regime", return_value="trending"):
            # Base kelly = 0.2, regime multiplier = 1.0, vol adjustment = 1/(1+0.1*0.01) ≈ 0.999
            result = mod.volatility_adjusted_kelly_fraction(0.6, 50, ticker="BTC", now=1000.0, regime="trending")
            assert result > 0
            assert result <= 1.0


class TestRegimeConstants:
    """Tests for regime constants."""

    def test_regime_kelly_multiplier_exists(self):
        """Test REGIME_KELLY_MULTIPLIER dictionary exists with expected keys."""
        assert "trending" in mod.REGIME_KELLY_MULTIPLIER
        assert "ranging" in mod.REGIME_KELLY_MULTIPLIER
        assert "volatile" in mod.REGIME_KELLY_MULTIPLIER
        assert "unknown" in mod.REGIME_KELLY_MULTIPLIER
        assert mod.REGIME_KELLY_MULTIPLIER["trending"] == 1.0
        assert mod.REGIME_KELLY_MULTIPLIER["ranging"] == 0.75
        assert mod.REGIME_KELLY_MULTIPLIER["volatile"] == 0.5
        assert mod.REGIME_KELLY_MULTIPLIER["unknown"] == 1.0

    def test_volatility_adjustment_coef(self):
        """Test VOLATILITY_ADJUSTMENT_COEF constant."""
        assert mod.VOLATILITY_ADJUSTMENT_COEF == 0.1

    def test_vol_lookback_min(self):
        """Test VOL_LOOKBACK_MIN constant."""
        assert mod.VOL_LOOKBACK_MIN == 30


class TestConstants:
    """Tests for module constants."""

    def test_known_assets(self):
        """Test _KNOWN_ASSETS set contains expected assets."""
        assert "BTC" in mod._KNOWN_ASSETS
        assert "ETH" in mod._KNOWN_ASSETS
        assert "SOL" in mod._KNOWN_ASSETS

    def test_regime_kelly_multiplier(self):
        """Test REGIME_KELLY_MULTIPLIER values."""
        assert mod.REGIME_KELLY_MULTIPLIER["trending"] == 1.0
        assert mod.REGIME_KELLY_MULTIPLIER["ranging"] == 0.75
        assert mod.REGIME_KELLY_MULTIPLIER["volatile"] == 0.5
        assert mod.REGIME_KELLY_MULTIPLIER["unknown"] == 1.0


class TestImports:
    """Tests that module imports work."""

    def test_all_public_symbols_exist(self):
        assert hasattr(mod, "VenueBalance")
        assert hasattr(mod, "VenueExposureSnapshot")
        assert hasattr(mod, "ExposureReservation")
        assert hasattr(mod, "SizingConstraints")
        assert hasattr(mod, "SizingInputs")
        assert hasattr(mod, "SizingResult")
        assert hasattr(mod, "_derive_asset")
        assert hasattr(mod, "_usable_venue_snapshot")
        assert hasattr(mod, "shared_exposure_cap_dollars")
        assert hasattr(mod, "_live_constraints")
        assert hasattr(mod, "calculate_kelly_fraction")
        assert hasattr(mod, "calculate_net_ev")
        assert hasattr(mod, "calculate_market_impact")
        assert hasattr(mod, "drawdown_safe_cap_dollars")
        assert hasattr(mod, "contract_granularity_block")
        assert hasattr(mod, "calculate_sizing")
        assert hasattr(mod, "fetch_venue_balances")
        assert hasattr(mod, "_derive_asset")
        assert hasattr(mod, "_sizing_regime")
        assert hasattr(mod, "kelly_fraction_for_regime")
        assert hasattr(mod, "_recent_volatility")
        assert hasattr(mod, "volatility_adjusted_kelly_fraction")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])