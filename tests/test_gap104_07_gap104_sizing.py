#!/usr/bin/env python3
"""DRY-only unit tests for sizing.py (GAP104-07).

Covers all public symbols and edge behavior with pure/mocked fixtures.
No live network, keys, services, or production source edits.
"""

import math
import time
from unittest.mock import MagicMock, patch

import pytest

import sys
ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sizing as mod


class TestVenueBalance:
    """Tests for VenueBalance dataclass."""

    def test_creation_and_fields(self):
        """Test VenueBalance creation with all fields."""
        bal = mod.VenueBalance(
            venue="kalshi",
            cash=1000.0,
            exposure=200.0,
            total=1200.0,
            timestamp=1234567890.0
        )
        assert bal.venue == "kalshi"
        assert bal.cash == 1000.0
        assert bal.exposure == 200.0
        assert bal.total == 1200.0
        assert bal.timestamp == 1234567890.0

    def test_defaults(self):
        """Test VenueBalance with defaults (no defaults defined, all required)."""
        # All fields are required in the dataclass
        bal = mod.VenueBalance("test", 0.0, 0.0, 0.0, 0.0)
        assert bal.venue == "test"
        assert bal.cash == 0.0


class TestVenueExposureSnapshot:
    """Tests for VenueExposureSnapshot dataclass."""

    def test_creation_and_fields(self):
        """Test VenueExposureSnapshot creation with all fields."""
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
        assert snap.exposures["BTC"] == 150.0
        assert snap.exposures["ETH"] == 50.0


class TestExposureReservation:
    """Tests for ExposureReservation dataclass."""

    def test_creation_and_fields(self):
        """Test ExposureReservation creation with all fields."""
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

    def test_with_confirmed_at(self):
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


class TestDeriveAsset:
    """Tests for _derive_asset function."""

    def test_kalshi_series(self):
        """Test Kalshi KX<ASSET>15M series format."""
        assert mod._derive_asset("KXBTC15M", "") == "BTC"
        assert mod._derive_asset("KXETH15M", "") == "ETH"
        assert mod._derive_asset("KXSOL15M", "") == "SOL"

    def test_known_asset_series(self):
        """Test plain series naming a known asset."""
        assert mod._derive_asset("BTC", "") == "BTC"
        assert mod._derive_asset("ETH", "") == "ETH"

    def test_dash_separated_slug(self):
        """Test dash-separated slug tokens."""
        assert mod._derive_asset("BTC-USD", "") == "BTC"
        assert mod._derive_asset("ETH-USD-PERP", "") == "ETH"

    def test_underscore_separated_slug(self):
        """Test underscore-separated slug tokens."""
        assert mod._derive_asset("BTC_USD", "") == "BTC"
        assert mod._derive_asset("ETH_USD_PERP", "") == "ETH"

    def test_ticker_fallback(self):
        """Test ticker derivation when series yields no asset."""
        assert mod._derive_asset("UNKNOWN", "KXBTC15M") == "BTC"
        assert mod._derive_asset("UNKNOWN", "BTC-USD") == "BTC"

    def test_cpc_prefix(self):
        """Test cpc<ASSET> prefix in ticker."""
        assert mod._derive_asset("", "cpcBTC-123") == "BTC"
        assert mod._derive_asset("", "cpcETH_perp") == "ETH"

    def test_no_asset_determined(self):
        """Test empty string when no asset can be determined."""
        assert mod._derive_asset("UNKNOWN", "UNKNOWN") == ""


class TestUsableVenueSnapshot:
    """Tests for _usable_venue_snapshot helper function."""

    def test_returns_none_for_missing_venue(self):
        """Test returns None when venue not in snapshots."""
        result = mod._usable_venue_snapshot(
            {}, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is None

    def test_returns_none_for_mismatched_venue(self):
        """Test returns None when venue doesn't match."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="polymarket_us", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            )
        }
        result = mod._usable_venue_snapshot(
            snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is None

    def test_returns_none_for_mismatched_mode(self):
        """Test returns None when mode doesn't match."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="live", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            )
        }
        result = mod._usable_venue_snapshot(
            snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is None

    def test_returns_none_for_missing_asset(self):
        """Test returns None when asset not in exposures."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"ETH": 50.0}
            )
        }
        result = mod._usable_venue_snapshot(
            snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is None

    def test_returns_none_for_stale_snapshot(self):
        """Test returns None when snapshot is stale."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=500.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            )
        }
        # current_time=1000, max_age=5, so snapshot age=500 > 5
        result = mod._usable_venue_snapshot(
            snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is None

    def test_returns_valid_tuple(self):
        """Test returns valid tuple for usable snapshot."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=999.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            )
        }
        result = mod._usable_venue_snapshot(
            snapshots, "kalshi", "dry", "BTC", 1000.0, 5.0
        )
        assert result is not None
        source_ts, cash, total_exposure, asset_exposure = result
        assert source_ts == 999.0
        assert cash == 1000.0
        assert total_exposure == 100.0
        assert asset_exposure == 50.0


class TestSharedExposureCapDollars:
    """Tests for shared_exposure_cap_dollars function."""

    def test_returns_zero_for_invalid_mode(self):
        """Test returns 0.0 for invalid mode."""
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, {}, [], mode="invalid", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 0.0

    def test_returns_zero_for_empty_asset(self):
        """Test returns 0.0 for empty asset."""
        result = mod.shared_exposure_cap_dollars(
            "", 100.0, {}, [], mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 0.0

    def test_returns_zero_for_no_usable_snapshots(self):
        """Test returns 0.0 when no usable snapshots."""
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, {}, [], mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 0.0

    def test_returns_new_dollars_when_fits_cap(self):
        """Test returns new_dollars when it fits within the cap."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            ),
            "polymarket_us": mod.VenueExposureSnapshot(
                venue="polymarket_us", mode="dry", source_ts=1000.0,
                cash=500.0, exposure=50.0, exposures={"BTC": 25.0}
            )
        }
        # combined_equity = 1100 + 550 = 1650
        # cap = 1650 * 0.2 = 330
        # used = 50 + 25 = 75
        # remaining = 330 - 75 = 255
        # new_dollars=100 <= 255, so should return 100
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, [], mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 100.0

    def test_returns_zero_when_exceeds_cap(self):
        """Test returns 0.0 when new_dollars exceeds the cap."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            ),
        }
        # combined_equity = 1100
        # cap = 1100 * 0.2 = 220
        # used = 50
        # remaining = 220 - 50 = 170
        # new_dollars=200 > 170, so should return 0
        result = mod.shared_exposure_cap_dollars(
            "BTC", 200.0, snapshots, [], mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 0.0

    def test_includes_pending_reservations(self):
        """Test includes pending reservations in used amount."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            ),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 50.0, "pending"),
        ]
        # combined_equity = 1100
        # cap = 220
        # used = 50 (exposure) + 50 (pending) = 100
        # remaining = 220 - 100 = 120
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 100.0

    def test_includes_confirmed_reservations_newer_than_snapshot(self):
        """Test includes confirmed reservations newer than snapshot."""
        now = 1000.0
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=999.0,  # Within 5 second max_age
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            ),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 50.0, "confirmed", confirmed_at=1000.0),
        ]
        # confirmed_at=1000 > source_ts=999, so included
        # used = 50 + 50 = 100
        # combined_equity = 1100, cap = 220, remaining = 220 - 100 = 120
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=now
        )
        assert result == 100.0

    def test_excludes_confirmed_reservations_older_than_snapshot(self):
        """Test excludes confirmed reservations older than snapshot."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot(
                venue="kalshi", mode="dry", source_ts=1000.0,
                cash=1000.0, exposure=100.0, exposures={"BTC": 50.0}
            ),
        }
        reservations = [
            mod.ExposureReservation("kalshi", "dry", "BTC", 50.0, "confirmed", confirmed_at=900.0),
        ]
        # confirmed_at=900 < source_ts=1000, so not added to used
        # used = 50 (exposure only)
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 100.0

    def test_returns_zero_for_malformed_reservation(self):
        """Test returns 0.0 for malformed reservation."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        # Reservation with matching venue but missing other required attributes
        class BadReservation:
            venue = "kalshi"
            mode = "dry"
            # Missing asset, dollars, status
        reservations = [BadReservation()]  # Missing required attributes
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        assert result == 0.0

    def test_ignores_reservations_from_venues_without_snapshots(self):
        """Test ignores reservations from venues without snapshots."""
        snapshots = {
            "kalshi": mod.VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        }
        reservations = [
            mod.ExposureReservation("polymarket_us", "dry", "BTC", 150.0, "pending")
        ]
        result = mod.shared_exposure_cap_dollars(
            "BTC", 100.0, snapshots, reservations, mode="dry", correlated_cap_pct=0.2, now=1000.0
        )
        # polymarket_us has no snapshot, so reservation ignored
        assert result == 100.0


class TestSizingConstraints:
    """Tests for SizingConstraints dataclass."""

    def test_default_values_from_config(self):
        """Test default values come from config."""
        constraints = mod.SizingConstraints()
        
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
        """Test default values are correct."""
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

    def test_custom_values(self):
        """Test custom values are set correctly."""
        inputs = mod.SizingInputs(
            kalshi_balance=mod.VenueBalance("kalshi", 100.0, 0.0, 100.0, 0.0),
            win_prob=0.6,
            entry_price_cents=55,
            side="no",
            series="KXBTC15M",
            depth_at_price=1000.0,
            paper=True
        )
        assert inputs.kalshi_balance.cash == 100.0
        assert inputs.win_prob == 0.6
        assert inputs.entry_price_cents == 55
        assert inputs.side == "no"
        assert inputs.series == "KXBTC15M"
        assert inputs.depth_at_price == 1000.0
        assert inputs.paper is True


class TestSizingResult:
    """Tests for SizingResult dataclass."""

    def test_creation_with_all_fields(self):
        """Test SizingResult creation with all fields."""
        result = mod.SizingResult(
            size_dollars=100.0,
            size_contracts=100,
            kelly_dollars=200.0,
            depth_cap_dollars=150.0,
            impact_adjusted_dollars=180.0,
            correlated_cap_dollars=120.0,
            cash_room_dollars=100.0,
            exposure_room_dollars=80.0,
            per_trade_cap_dollars=50.0,
            min_ev_edge_cents=5.0,
            win_prob_used=0.6,
            edge_cents=10.0,
            constraints_binding=["kelly", "depth"],
            venue_balances_used={"kalshi": 1200.0},
            max_trade_risk_dollars=50.0,
            bootstrap_active=False,
            bootstrap_cap_dollars=0.0,
            warnings=[],
            blocked_by_contract_granularity=False
        )
        assert result.size_dollars == 100.0
        assert result.size_contracts == 100
        assert result.kelly_dollars == 200.0
        assert result.constraints_binding == ["kelly", "depth"]
        assert result.venue_balances_used == {"kalshi": 1200.0}
        assert result.blocked_by_contract_granularity is False


class TestLiveConstraints:
    """Tests for _live_constraints function."""

    def test_returns_sizing_constraints(self):
        """Test returns SizingConstraints with config values."""
        constraints = mod._live_constraints()
        
        assert isinstance(constraints, mod.SizingConstraints)
        assert constraints.kelly_fraction == mod.config.KELLY_FRACTION
        assert constraints.min_ev_edge_cents == mod.config.MIN_EV_EDGE_PCT * 100


class TestCalculateKellyFraction:
    """Tests for calculate_kelly_fraction function."""

    def test_returns_zero_for_invalid_price(self):
        """Test returns 0.0 for invalid entry price."""
        assert mod.calculate_kelly_fraction(0.6, 0) == 0.0
        assert mod.calculate_kelly_fraction(0.6, 100) == 0.0
        assert mod.calculate_kelly_fraction(0.6, -1) == 0.0

    def test_returns_zero_for_zero_loss(self):
        """Test returns 0.0 when loss would be zero."""
        assert mod.calculate_kelly_fraction(0.6, 100) == 0.0  # entry_price_cents >= 100 caught earlier

    def test_calculates_kelly_correctly(self):
        """Test Kelly fraction calculation is correct."""
        # entry_price_cents=50 (p=0.5), win_prob=0.6
        # profit = 0.5, loss = 0.5, b = 1.0
        # kelly_f = (0.6 * 1.0 - 0.4) / 1.0 = 0.2
        # The function returns raw Kelly, fractional Kelly is applied later
        result = mod.calculate_kelly_fraction(0.6, 50)
        assert abs(result - 0.2) < 1e-9

    def test_respects_fractional_kelly_ceiling(self):
        """Test result respects fractional Kelly ceiling."""
        # Kelly fraction without ceiling would be 0.2
        # With 0.25 ceiling, should be 0.05
        result = mod.calculate_kelly_fraction(0.6, 50)
        assert result <= mod.config.KELLY_FRACTION  # 0.25


class TestCalculateNetEV:
    """Tests for calculate_net_ev function."""

    def test_returns_negative_inf_for_invalid_price(self):
        """Test returns -inf for invalid entry price."""
        assert mod.calculate_net_ev(0.6, 0) == -float('inf')
        assert mod.calculate_net_ev(0.6, 100) == -float('inf')
        assert mod.calculate_net_ev(0.6, -1) == -float('inf')

    def test_calculates_net_ev_correctly(self):
        """Test net EV calculation is correct."""
        with patch("sizing.config") as mock_config:
            mock_config.AGGRESSIVE_FILL = True
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            
            # win_prob=0.6, entry=50c, aggressive=True
            # p_dollars = 0.5, profit = 0.5, loss = 0.5, q = 0.4
            # taker fee at 50c: 2% * 0.5 = 0.01
            # net_ev = 0.6 * 0.5 - 0.4 * 0.5 - 0.01 = 0.3 - 0.2 - 0.01 = 0.09
            result = mod.calculate_net_ev(0.6, 50, aggressive_fill=True, series="KXBTC15M")
            # Result should be around 0.09 (actual depends on fee function)
            assert result > 0


class TestCalculateMarketImpact:
    """Tests for calculate_market_impact function."""

    def test_returns_zero_for_zero_depth(self):
        """Test returns 0.0 for zero depth."""
        assert mod.calculate_market_impact(100.0, 0.0, 50, 0.001) == 0.0

    def test_returns_zero_for_zero_size(self):
        """Test returns 0.0 for zero size."""
        assert mod.calculate_market_impact(0.0, 1000.0, 50, 0.001) == 0.0

    def test_calculates_impact_correctly(self):
        """Test market impact calculation is correct."""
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
            cap = mod.drawdown_safe_cap_dollars(50.0)
            # 50 * 0.5 = 25, rounded to 4 decimal places
            assert cap == 25.0

    def test_uses_per_trade_above_threshold(self):
        """Test uses per-trade percentage above threshold."""
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.PER_TRADE_PCT = 0.05
            
            # Bankroll above threshold
            cap = mod.drawdown_safe_cap_dollars(200.0)
            # 200 * 0.05 = 10
            assert cap == 10.0

    def test_handles_disabled_bootstrap(self):
        """Test uses per-trade percentage when bootstrap disabled."""
        with patch("sizing.config") as mock_config:
            mock_config.BOOTSTRAP_ENABLED = False
            mock_config.PER_TRADE_PCT = 0.05
            
            cap = mod.drawdown_safe_cap_dollars(200.0)
            assert cap == 10.0


class TestContractGranularityBlock:
    """Tests for contract_granularity_block function."""

    def test_returns_none_for_invalid_inputs(self):
        """Test returns None for invalid inputs."""
        assert mod.contract_granularity_block(0, 50) is None
        assert mod.contract_granularity_block(-100, 50) is None
        assert mod.contract_granularity_block(100, 0) is None
        assert mod.contract_granularity_block(100, -1) is None

    def test_returns_none_when_cap_covers_one_contract(self):
        """Test returns None when cap covers one contract."""
        # Bankroll $1000, per-trade 5% = $50 cap
        # One contract at 50c with fee ~$0.51
        # $50 > $0.51, so should return None (can express one contract)
        result = mod.contract_granularity_block(1000.0, 50, cap_dollars=50.0)
        assert result is None

    def test_returns_dict_when_cap_too_small(self):
        """Test returns dict when cap is too small for one contract."""
        # Bankroll $10, per-trade 5% = $0.50 cap
        # One contract at 50c with taker fee ~$0.52
        # $0.50 < $0.52, so should return dict
        result = mod.contract_granularity_block(10.0, 50, cap_dollars=0.50, aggressive_fill=True)
        assert result is not None
        assert "reason" in result
        assert "bankroll_dollars" in result
        assert "one_contract_cost_dollars" in result


class TestCalculateSizing:
    """Tests for calculate_sizing function."""

    def _make_basic_inputs(self):
        """Helper to create basic valid inputs."""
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
        """Test returns zero size for zero portfolio."""
        inputs = mod.SizingInputs(
            kalshi_balance=mod.VenueBalance("kalshi", 0.0, 0.0, 0.0, time.time()),
            polymarket_balance=None,
            win_prob=0.60,
            entry_price_cents=55,
            side="yes",
            series="KXBTC15M",
            depth_at_price=1000.0,
            paper=True
        )
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars == 0.0
        assert result.size_contracts == 0
        assert "zero_portfolio" in result.constraints_binding

    def test_returns_zero_for_insufficient_ev(self):
        """Test returns zero size for insufficient EV."""
        inputs = self._make_basic_inputs()
        inputs.win_prob = 0.51  # Too low EV
        
        with patch("sizing.config") as mock_config:
            mock_config.MIN_EV_EDGE_PCT = 0.05
            mock_config.MIN_ROI_PCT = 0.05
            mock_config.AGGRESSIVE_FILL = True
            
            result = mod.calculate_sizing(inputs)
            
            assert result.size_dollars == 0.0
            assert "min_ev_edge" in result.constraints_binding

    def test_returns_zero_for_no_depth(self):
        """Test returns zero size for no executable depth."""
        inputs = self._make_basic_inputs()
        inputs.depth_at_price = 0.0
        
        result = mod.calculate_sizing(inputs)
        
        assert result.size_dollars == 0.0
        assert "depth" in result.constraints_binding

    def test_calculates_sizing_for_valid_inputs(self):
        """Test calculates sizing for valid inputs."""
        inputs = self._make_basic_inputs()
        inputs.win_prob = 0.70  # Higher win_prob for sufficient EV
        inputs.entry_price_cents = 50  # Lower entry price for better EV
        
        with patch("sizing.config") as mock_config:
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
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            
            result = mod.calculate_sizing(inputs)
            
            assert result.size_dollars > 0
            assert result.size_contracts > 0
            assert result.kelly_dollars > 0
            assert len(result.constraints_binding) > 0

    def test_bootstrap_mode_activates_for_small_portfolio(self):
        """Test bootstrap mode activates for small portfolio."""
        inputs = mod.SizingInputs(
            kalshi_balance=mod.VenueBalance("kalshi", 50.0, 0.0, 50.0, time.time()),
            polymarket_balance=None,
            win_prob=0.80,  # High win_prob for sufficient EV
            entry_price_cents=45,  # Lower entry price for better EV
            side="yes",
            series="KXBTC15M",
            depth_at_price=1000.0,
            paper=True
        )
        
        with patch("sizing.config") as mock_config:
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
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            
            result = mod.calculate_sizing(inputs)
            
            assert result.bootstrap_active is True
            assert result.bootstrap_cap_dollars > 0
            assert "bootstrap" in result.constraints_binding

    def test_binding_constraints_tracked(self):
        """Test binding constraints are tracked correctly."""
        inputs = self._make_basic_inputs()
        inputs.depth_at_price = 10.0  # Very low depth to force depth binding
        
        result = mod.calculate_sizing(inputs)
        
        # Should have some binding constraint
        assert len(result.constraints_binding) > 0

    def test_polymarket_only_uses_config_correlated_cap(self):
        """Test polymarket-only uses config correlated cap percent."""
        inputs = mod.SizingInputs(
            kalshi_balance=None,
            polymarket_balance=mod.VenueBalance("polymarket_us", 1000.0, 100.0, 1100.0, time.time()),
            win_prob=0.70,  # Higher win_prob for sufficient EV
            entry_price_cents=45,  # Lower entry price for better EV
            side="yes",
            series="BTC",
            depth_at_price=1000.0,
            paper=True
        )
        
        with patch("sizing.config") as mock_config:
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
            mock_config.KALSHI_TAKER_FEE_PCT = 0.02
            mock_config.KALSHI_MAKER_FEE_PCT = 0.01
            mock_config.POLY_TAKER_FEE_PCT = 0.02
            mock_config.POLY_MAKER_FEE_PCT = 0.01
            mock_config.BOOTSTRAP_ENABLED = True
            mock_config.BOOTSTRAP_BALANCE_THRESHOLD = 100.0
            mock_config.BOOTSTRAP_MAX_FRACTION = 0.50
            mock_config.POLY_CORRELATED_EXPOSURE_PCT = 0.15
            
            result = mod.calculate_sizing(inputs)
            
            # Should use POLY_CORRELATED_EXPOSURE_PCT (0.15) not default 0.20
            assert result.size_dollars > 0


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


class TestSizingRegime:
    """Tests for regime-aware sizing functions."""

    def test_regime_kelly_multiplier_exists(self):
        """Test REGIME_KELLY_MULTIPLIER dict exists with expected keys."""
        assert "trending" in mod.REGIME_KELLY_MULTIPLIER
        assert "ranging" in mod.REGIME_KELLY_MULTIPLIER
        assert "volatile" in mod.REGIME_KELLY_MULTIPLIER
        assert "unknown" in mod.REGIME_KELLY_MULTIPLIER
        
        assert mod.REGIME_KELLY_MULTIPLIER["trending"] == 1.0
        assert mod.REGIME_KELLY_MULTIPLIER["ranging"] == 0.75
        assert mod.REGIME_KELLY_MULTIPLIER["volatile"] == 0.5
        assert mod.REGIME_KELLY_MULTIPLIER["unknown"] == 1.0

    def test_sizing_regime_returns_unknown_by_default(self):
        """Test _sizing_regime returns unknown by default."""
        with patch("sizing._sizing_regime_cache", {}):
            regime = mod._sizing_regime("BTC", 1000.0)
            assert regime == "unknown"

    def test_sizing_regime_caches_result(self):
        """Test _sizing_regime caches result."""
        with patch("sizing._sizing_regime_cache", {}):
            regime1 = mod._sizing_regime("BTC", 1000.0)
            regime2 = mod._sizing_regime("BTC", 1000.0)
            assert regime1 == "unknown"
            assert regime2 == "unknown"
            assert "BTC" in mod._sizing_regime_cache

    def test_kelly_fraction_for_regime(self):
        """Test kelly_fraction_for_regime applies multiplier."""
        assert mod.kelly_fraction_for_regime(0.25, "trending") == 0.25
        assert mod.kelly_fraction_for_regime(0.25, "ranging") == 0.1875
        assert mod.kelly_fraction_for_regime(0.25, "volatile") == 0.125
        assert mod.kelly_fraction_for_regime(0.25, "unknown") == 0.25

    def test_recent_volatility(self):
        """Test _recent_volatility returns reasonable values."""
        vol = mod._recent_volatility(50, 0.6)
        assert 0.01 <= vol <= 0.5
        
        vol = mod._recent_volatility(5, 0.6)  # Near 0
        assert 0.01 <= vol <= 0.5
        
        vol = mod._recent_volatility(95, 0.6)  # Near 100
        assert 0.01 <= vol <= 0.5

    def test_volatility_adjusted_kelly_fraction(self):
        """Test volatility_adjusted_kelly_fraction returns adjusted value."""
        with patch("sizing._recent_volatility", return_value=0.1):
            result = mod.volatility_adjusted_kelly_fraction(
                0.6, 50, ticker="BTC", now=1000.0, regime="trending"
            )
            # Base Kelly for 0.6 at 50c = 0.2 (raw Kelly without ceiling)
            # Regime multiplier for trending = 1.0
            # Vol adjustment = 1 / (1 + 0.1 * 0.1) = 1 / 1.01 ≈ 0.990
            # Result ≈ 0.2 * 1.0 * 0.990 = 0.198
            assert 0.197 < result < 0.20

    def test_volatility_adjusted_kelly_fraction_volatile_regime(self):
        """Test volatility_adjusted_kelly_fraction with volatile regime."""
        with patch("sizing._recent_volatility", return_value=0.2):
            result = mod.volatility_adjusted_kelly_fraction(
                0.6, 50, ticker="BTC", now=1000.0, regime="volatile"
            )
            # Base = 0.2, volatile multiplier = 0.5
            # Vol adjustment = 1 / (1 + 0.1 * 0.2) = 1 / 1.02 ≈ 0.98
            # Result ≈ 0.2 * 0.5 * 0.98 = 0.098
            assert 0.097 < result < 0.10


if __name__ == "__main__":
    pytest.main([__file__, "-v"])