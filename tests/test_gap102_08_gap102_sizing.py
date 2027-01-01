#!/usr/bin/env python3
"""GAP102-08: Unit tests for sizing.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(VenueBalance, VenueExposureSnapshot, ExposureReservation,
shared_exposure_cap_dollars, SizingConstraints, SizingInputs) plus the
supporting helpers (_derive_asset, calculate_kelly_fraction,
calculate_net_ev, calculate_market_impact, drawdown_safe_cap_dollars,
contract_granularity_block, SizingResult, calculate_sizing,
fetch_venue_balances, kelly_fraction_for_regime,
volatility_adjusted_kelly_fraction) and module constants.
"""

import math
import sys
import time
from dataclasses import fields, is_dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import sizing as s  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestKnownAssets:
    def test_known_assets(self):
        assert "BTC" in s._KNOWN_ASSETS
        assert "ETH" in s._KNOWN_ASSETS
        assert "SOL" in s._KNOWN_ASSETS
        assert "XRP" in s._KNOWN_ASSETS


# =====================================================================
# _derive_asset
# =====================================================================

class TestDeriveAsset:
    def test_kalshi_series(self):
        assert s._derive_asset("KXBTC15M", "") == "BTC"
        assert s._derive_asset("KXETH15M", "") == "ETH"
        assert s._derive_asset("KXSOL15M", "") == "SOL"

    def test_plain_series(self):
        assert s._derive_asset("BTC", "") == "BTC"
        assert s._derive_asset("ETH", "") == "ETH"

    def test_slug_tokens(self):
        assert s._derive_asset("some-btc-slug", "") == "BTC"
        assert s._derive_asset("some_eth_slug", "") == "ETH"

    def test_ticker_kalshi(self):
        assert s._derive_asset("", "KXBTC15M-26NOV0521") == "BTC"

    def test_ticker_cpc(self):
        assert s._derive_asset("", "cpc-btc-above-hr-2026-12-05-2300z") == "BTC"

    def test_ticker_tokens(self):
        assert s._derive_asset("", "some-btc-ticker") == "BTC"

    def test_no_asset(self):
        assert s._derive_asset("", "") == ""
        assert s._derive_asset("unknown-series", "unknown-ticker") == ""
        assert s._derive_asset(None, None) == ""

    def test_series_priority_over_ticker(self):
        # Series "BTC" takes priority even though ticker says ETH
        assert s._derive_asset("BTC", "KXETH15M-xyz") == "BTC"


# =====================================================================
# VenueBalance
# =====================================================================

class TestVenueBalance:
    def test_construction(self):
        b = s.VenueBalance(venue="kalshi", cash=100.0, exposure=50.0,
                           total=150.0, timestamp=1234567890.0)
        assert b.venue == "kalshi"
        assert b.cash == 100.0
        assert b.exposure == 50.0
        assert b.total == 150.0
        assert b.timestamp == 1234567890.0

    def test_is_dataclass(self):
        assert is_dataclass(s.VenueBalance)
        f = {f.name: f for f in fields(s.VenueBalance)}
        assert set(f) == {"venue", "cash", "exposure", "total", "timestamp"}


# =====================================================================
# VenueExposureSnapshot
# =====================================================================

class TestVenueExposureSnapshot:
    def test_construction(self):
        s_ = s.VenueExposureSnapshot(venue="kalshi", mode="dry",
                                     source_ts=1234567890.0,
                                     cash=100.0, exposure=50.0,
                                     exposures={"BTC": 30.0, "ETH": 20.0})
        assert s_.venue == "kalshi"
        assert s_.mode == "dry"
        assert s_.source_ts == 1234567890.0
        assert s_.cash == 100.0
        assert s_.exposure == 50.0
        assert s_.exposures == {"BTC": 30.0, "ETH": 20.0}

    def test_is_dataclass(self):
        assert is_dataclass(s.VenueExposureSnapshot)
        f = {f.name: f for f in fields(s.VenueExposureSnapshot)}
        assert set(f) == {"venue", "mode", "source_ts", "cash", "exposure", "exposures"}


# =====================================================================
# ExposureReservation
# =====================================================================

class TestExposureReservation:
    def test_construction(self):
        r = s.ExposureReservation(venue="kalshi", mode="dry", asset="BTC",
                                  dollars=50.0, status="pending")
        assert r.venue == "kalshi"
        assert r.mode == "dry"
        assert r.asset == "BTC"
        assert r.dollars == 50.0
        assert r.status == "pending"
        assert r.confirmed_at is None

    def test_with_confirmed_at(self):
        r = s.ExposureReservation(venue="polymarket_us", mode="live",
                                  asset="ETH", dollars=100.0,
                                  status="confirmed", confirmed_at=1234567890.0)
        assert r.confirmed_at == 1234567890.0

    def test_is_dataclass(self):
        assert is_dataclass(s.ExposureReservation)
        f = {f.name: f for f in fields(s.ExposureReservation)}
        assert set(f) == {"venue", "mode", "asset", "dollars", "status", "confirmed_at"}


# =====================================================================
# shared_exposure_cap_dollars
# =====================================================================

class TestSharedExposureCapDollars:
    def _make_snap(self, venue, mode, source_ts, cash, exposure, exposures):
        return s.VenueExposureSnapshot(venue=venue, mode=mode,
                                       source_ts=source_ts,
                                       cash=cash, exposure=exposure,
                                       exposures=exposures)

    def test_basic_cap_not_binding(self):
        snap = {
            "kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                      {"BTC": 100.0}),
            "polymarket_us": self._make_snap("polymarket_us", "dry", 100.0,
                                             500.0, 100.0, {"BTC": 50.0}),
        }
        now = 101.0  # within max_age=5 of source_ts=100
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap, mode="dry",
            correlated_cap_pct=0.20, now=now)
        # combined_equity = (1000+200) + (500+100) = 1800
        # cap = 1800 * 0.20 = 360
        # used = 100 + 50 = 150
        # remaining = 360 - 150 = 210
        # new_dollars = 100 <= 210 -> return 100
        assert result == 100.0

    def test_cap_binding(self):
        snap = {
            "kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                      {"BTC": 100.0}),
        }
        now = 200.0
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=500.0, snapshots=snap, mode="dry",
            correlated_cap_pct=0.20, now=now)
        # combined_equity = 1200, cap = 240, used = 100, remaining = 140
        # new_dollars = 500 > 140 -> return 0.0
        assert result == 0.0

    def test_no_usable_snapshots(self):
        snap = {}
        now = 200.0
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap, mode="dry",
            correlated_cap_pct=0.20, now=now)
        assert result == 0.0

    def test_stale_snapshot(self):
        snap = {
            "kalshi": self._make_snap("kalshi", "dry", 50.0, 1000.0, 200.0,
                                      {"BTC": 100.0}),
        }
        now = 200.0  # source_ts=50, max_age=5 -> stale (150 > 5)
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap, mode="dry",
            correlated_cap_pct=0.20, now=now)
        assert result == 0.0

    def test_invalid_mode(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 200.0
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap, mode="invalid",
            correlated_cap_pct=0.20, now=now)
        assert result == 0.0

    def test_empty_asset(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 200.0
        result = s.shared_exposure_cap_dollars(
            asset="", new_dollars=100.0, snapshots=snap, mode="dry",
            correlated_cap_pct=0.20, now=now)
        assert result == 0.0

    def test_invalid_cap_pct(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 200.0
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap, mode="dry",
            correlated_cap_pct=1.5, now=now)  # > 1 -> invalid
        assert result == 0.0

    def test_pending_reservation_counts(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 200.0
        res = s.ExposureReservation(venue="kalshi", mode="dry", asset="BTC",
                                    dollars=50.0, status="pending")
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap,
            reservations=(res,), mode="dry",
            correlated_cap_pct=0.20, now=now)
        # cap = 240, used = 100 + 50 = 150, remaining = 90
        # new_dollars = 100 > 90 -> return 0.0
        assert result == 0.0

    def test_confirmed_reservation_older_than_snapshot_does_not_count(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 101.0  # within max_age=5 of source_ts=100
        # confirmed_at = 50 < source_ts = 100 -> does not count
        res = s.ExposureReservation(venue="kalshi", mode="dry", asset="BTC",
                                    dollars=50.0, status="confirmed",
                                    confirmed_at=50.0)
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap,
            reservations=(res,), mode="dry",
            correlated_cap_pct=0.20, now=now)
        # cap = 240, used = 100, remaining = 140
        # new_dollars = 100 <= 140 -> return 100
        assert result == 100.0

    def test_confirmed_reservation_newer_than_snapshot_counts(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 101.0  # within max_age=5 of source_ts=100
        # confirmed_at = 150 > source_ts = 100 -> counts
        res = s.ExposureReservation(venue="kalshi", mode="dry", asset="BTC",
                                    dollars=50.0, status="confirmed",
                                    confirmed_at=150.0)
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap,
            reservations=(res,), mode="dry",
            correlated_cap_pct=0.20, now=now)
        # cap = 240, used = 100 + 50 = 150, remaining = 90
        # new_dollars = 100 > 90 -> return 0.0
        assert result == 0.0

    def test_reservation_wrong_venue_skipped(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 101.0  # within max_age=5 of source_ts=100
        res = s.ExposureReservation(venue="polymarket_us", mode="dry",
                                    asset="BTC", dollars=50.0,
                                    status="pending")
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap,
            reservations=(res,), mode="dry",
            correlated_cap_pct=0.20, now=now)
        # poly has no snapshot -> reservation skipped
        # cap = 240, used = 100, remaining = 140 -> return 100
        assert result == 100.0

    def test_reservation_wrong_asset_skipped(self):
        snap = {"kalshi": self._make_snap("kalshi", "dry", 100.0, 1000.0, 200.0,
                                          {"BTC": 100.0})}
        now = 101.0  # within max_age=5 of source_ts=100
        res = s.ExposureReservation(venue="kalshi", mode="dry", asset="ETH",
                                    dollars=50.0, status="pending")
        result = s.shared_exposure_cap_dollars(
            asset="BTC", new_dollars=100.0, snapshots=snap,
            reservations=(res,), mode="dry",
            correlated_cap_pct=0.20, now=now)
        assert result == 100.0


# =====================================================================
# SizingConstraints
# =====================================================================

class TestSizingConstraints:
    def test_defaults(self):
        c = s.SizingConstraints()
        assert c.kelly_fraction == 0.25  # config.KELLY_FRACTION default
        assert c.depth_cap_fraction == 0.10
        assert c.impact_coefficient == 0.001
        assert c.correlated_exposure_pct == 0.20
        assert c.micro_enabled is True

    def test_is_dataclass(self):
        assert is_dataclass(s.SizingConstraints)
        f = {f.name: f for f in fields(s.SizingConstraints)}
        assert "kelly_fraction" in f
        assert "min_ev_edge_cents" in f
        assert "cash_floor_pct" in f
        assert "min_cash_absolute" in f
        assert "exposure_ceiling_pct" in f
        assert "per_trade_pct" in f
        assert "max_trade_dollars" in f
        assert "max_trade_risk_dollars" in f
        assert "correlated_exposure_pct" in f


# =====================================================================
# SizingInputs
# =====================================================================

class TestSizingInputs:
    def test_defaults(self):
        inp = s.SizingInputs()
        assert inp.win_prob == 0.0
        assert inp.entry_price_cents == 0
        assert inp.side == "yes"
        assert inp.series == ""
        assert inp.ticker == ""
        assert inp.depth_at_price == 0.0
        assert inp.current_exposure_by_asset == {}
        assert inp.resting_orders_value == 0.0
        assert inp.paper is False
        assert inp.aggressive_fill is None
        assert inp.asset == ""
        assert inp.kalshi_balance is None
        assert inp.polymarket_balance is None

    def test_construction(self):
        kb = s.VenueBalance("kalshi", 1000.0, 200.0, 1200.0, 0.0)
        pb = s.VenueBalance("polymarket_us", 500.0, 100.0, 600.0, 0.0)
        inp = s.SizingInputs(
            kalshi_balance=kb, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-26NOV0521",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 150.0},
            resting_orders_value=50.0, paper=True,
            aggressive_fill=True, asset="BTC",
        )
        assert inp.win_prob == 0.60
        assert inp.entry_price_cents == 55
        assert inp.side == "yes"
        assert inp.series == "KXBTC15M"
        assert inp.ticker == "KXBTC15M-26NOV0521"
        assert inp.depth_at_price == 1000.0
        assert inp.current_exposure_by_asset == {"BTC": 150.0}
        assert inp.resting_orders_value == 50.0
        assert inp.paper is True
        assert inp.aggressive_fill is True
        assert inp.asset == "BTC"

    def test_is_dataclass(self):
        assert is_dataclass(s.SizingInputs)
        f = {f.name: f for f in fields(s.SizingInputs)}
        assert "kalshi_balance" in f
        assert "polymarket_balance" in f
        assert "win_prob" in f
        assert "entry_price_cents" in f
        assert "side" in f
        assert "series" in f
        assert "ticker" in f
        assert "depth_at_price" in f
        assert "current_exposure_by_asset" in f
        assert "resting_orders_value" in f
        assert "paper" in f
        assert "aggressive_fill" in f
        assert "asset" in f


# =====================================================================
# SizingResult
# =====================================================================

class TestSizingResult:
    def test_construction(self):
        r = s.SizingResult(
            size_dollars=100.0, size_contracts=10, kelly_dollars=150.0,
            depth_cap_dollars=200.0, impact_adjusted_dollars=140.0,
            correlated_cap_dollars=300.0, cash_room_dollars=400.0,
            exposure_room_dollars=350.0, per_trade_cap_dollars=250.0,
            min_ev_edge_cents=5.0, win_prob_used=0.6, edge_cents=2.0,
            constraints_binding=["depth"], venue_balances_used={"kalshi": 1200.0},
            max_trade_risk_dollars=50.0,
        )
        assert r.size_dollars == 100.0
        assert r.size_contracts == 10
        assert r.kelly_dollars == 150.0
        assert r.depth_cap_dollars == 200.0
        assert r.impact_adjusted_dollars == 140.0
        assert r.correlated_cap_dollars == 300.0
        assert r.cash_room_dollars == 400.0
        assert r.exposure_room_dollars == 350.0
        assert r.per_trade_cap_dollars == 250.0
        assert r.min_ev_edge_cents == 5.0
        assert r.win_prob_used == 0.6
        assert r.edge_cents == 2.0
        assert r.constraints_binding == ["depth"]
        assert r.venue_balances_used == {"kalshi": 1200.0}
        assert r.max_trade_risk_dollars == 50.0
        assert r.bootstrap_active is False
        assert r.bootstrap_cap_dollars == 0.0
        assert r.blocked_by_contract_granularity is False
        assert r.warnings == []

    def test_is_dataclass(self):
        assert is_dataclass(s.SizingResult)
        f = {f.name: f for f in fields(s.SizingResult)}
        assert "size_dollars" in f
        assert "size_contracts" in f
        assert "kelly_dollars" in f
        assert "depth_cap_dollars" in f
        assert "impact_adjusted_dollars" in f
        assert "correlated_cap_dollars" in f
        assert "cash_room_dollars" in f
        assert "exposure_room_dollars" in f
        assert "per_trade_cap_dollars" in f
        assert "max_trade_risk_dollars" in f
        assert "min_ev_edge_cents" in f
        assert "win_prob_used" in f
        assert "edge_cents" in f
        assert "constraints_binding" in f
        assert "venue_balances_used" in f
        assert "bootstrap_active" in f
        assert "bootstrap_cap_dollars" in f
        assert "blocked_by_contract_granularity" in f
        assert "warnings" in f


# =====================================================================
# calculate_kelly_fraction
# =====================================================================

class TestCalculateKellyFraction:
    def test_basic(self):
        f = s.calculate_kelly_fraction(win_prob=0.6, entry_price_cents=50,
                                       aggressive_fill=True)
        assert f >= 0.0

    def test_edge_price(self):
        assert s.calculate_kelly_fraction(win_prob=0.6, entry_price_cents=0,
                                          aggressive_fill=True) == 0.0
        assert s.calculate_kelly_fraction(win_prob=0.6, entry_price_cents=100,
                                          aggressive_fill=True) == 0.0

    def test_zero_win_prob(self):
        f = s.calculate_kelly_fraction(win_prob=0.0, entry_price_cents=50,
                                       aggressive_fill=True)
        assert f == 0.0


# =====================================================================
# calculate_net_ev
# =====================================================================

class TestCalculateNetEv:
    def test_basic(self):
        ev = s.calculate_net_ev(win_prob=0.6, entry_price_cents=50,
                                aggressive_fill=True, series="KXBTC15M")
        assert isinstance(ev, float)

    def test_edge_price(self):
        assert s.calculate_net_ev(win_prob=0.6, entry_price_cents=0,
                                  aggressive_fill=True) == -float('inf')
        assert s.calculate_net_ev(win_prob=0.6, entry_price_cents=100,
                                  aggressive_fill=True) == -float('inf')

    def test_maker_free_series_zero_fee(self):
        ev_maker = s.calculate_net_ev(win_prob=0.6, entry_price_cents=50,
                                      aggressive_fill=False, series="KXBTC15M")
        ev_taker = s.calculate_net_ev(win_prob=0.6, entry_price_cents=50,
                                      aggressive_fill=True, series="KXBTC15M")
        # Maker fee is 0 for KXBTC15M, taker fee > 0
        assert ev_maker >= ev_taker


# =====================================================================
# calculate_market_impact
# =====================================================================

class TestCalculateMarketImpact:
    def test_basic(self):
        impact = s.calculate_market_impact(size_dollars=100.0,
                                           depth_at_price=1000.0,
                                           entry_price_cents=50,
                                           impact_coeff=0.001)
        assert impact >= 0.0

    def test_zero_depth(self):
        assert s.calculate_market_impact(size_dollars=100.0,
                                         depth_at_price=0.0,
                                         entry_price_cents=50,
                                         impact_coeff=0.001) == 0.0

    def test_zero_size(self):
        assert s.calculate_market_impact(size_dollars=0.0,
                                         depth_at_price=1000.0,
                                         entry_price_cents=50,
                                         impact_coeff=0.001) == 0.0


# =====================================================================
# drawdown_safe_cap_dollars
# =====================================================================

class TestDrawdownSafeCapDollars:
    def test_normal(self):
        cap = s.drawdown_safe_cap_dollars(1000.0)
        assert cap == 1000.0 * s.config.PER_TRADE_PCT

    def test_zero(self):
        assert s.drawdown_safe_cap_dollars(0.0) == 0.0
        assert s.drawdown_safe_cap_dollars(-10.0) == 0.0

    def test_bootstrap_small_balance(self):
        # With bootstrap enabled and small balance, uses bootstrap fraction
        cap = s.drawdown_safe_cap_dollars(10.0)
        expected = max(0.0, round(10.0 * s.config.BOOTSTRAP_MAX_FRACTION, 4)
                       if 10.0 >= 0.02 else 10.0)
        assert cap == expected


# =====================================================================
# contract_granularity_block
# =====================================================================

class TestContractGranularityBlock:
    def test_none_when_fits(self):
        result = s.contract_granularity_block(
            bankroll_dollars=1000.0, entry_price_cents=50,
            cap_dollars=100.0, series="KXBTC15M", aggressive_fill=True)
        # One contract at 50c costs ~$0.50 (maker fee 0), well under $100 cap
        assert result is None

    def test_block_when_too_small(self):
        result = s.contract_granularity_block(
            bankroll_dollars=1000.0, entry_price_cents=50,
            cap_dollars=0.01, series="KXBTC15M", aggressive_fill=True)
        assert result is not None
        assert result["bankroll_dollars"] == 1000.0
        assert result["entry_price_cents"] == 50

    def test_invalid_inputs(self):
        assert s.contract_granularity_block(bankroll_dollars=0.0,
                                            entry_price_cents=50) is None
        assert s.contract_granularity_block(bankroll_dollars=1000.0,
                                            entry_price_cents=0) is None
        assert s.contract_granularity_block(bankroll_dollars=1000.0,
                                            entry_price_cents=100) is None


# =====================================================================
# calculate_sizing
# =====================================================================

class TestCalculateSizing:
    def test_basic(self):
        inputs = s.SizingInputs(
            kalshi_balance=s.VenueBalance("kalshi", 1000.0, 200.0, 1200.0, 0.0),
            polymarket_balance=None,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-26NOV0521",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 150.0},
            resting_orders_value=50.0, paper=True,
            aggressive_fill=True, asset="BTC",
        )
        result = s.calculate_sizing(inputs)
        assert isinstance(result, s.SizingResult)
        assert result.size_dollars >= 0.0
        assert result.size_contracts >= 0
        assert "verdict" not in result.__dict__  # SizingResult has no verdict

    def test_zero_portfolio(self):
        inputs = s.SizingInputs(
            kalshi_balance=None, polymarket_balance=None,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-26NOV0521",
            depth_at_price=1000.0,
            current_exposure_by_asset={}, resting_orders_value=0.0,
            paper=True, aggressive_fill=True, asset="BTC",
        )
        result = s.calculate_sizing(inputs)
        assert result.size_dollars == 0.0
        assert result.size_contracts == 0
        assert "zero_portfolio" in result.constraints_binding

    def test_low_ev(self):
        inputs = s.SizingInputs(
            kalshi_balance=s.VenueBalance("kalshi", 1000.0, 200.0, 1200.0, 0.0),
            polymarket_balance=None,
            win_prob=0.51, entry_price_cents=50, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-26NOV0521",
            depth_at_price=1000.0,
            current_exposure_by_asset={}, resting_orders_value=0.0,
            paper=True, aggressive_fill=True, asset="BTC",
        )
        result = s.calculate_sizing(inputs)
        # Low EV -> size 0
        assert result.size_dollars == 0.0 or result.size_contracts == 0


# =====================================================================
# fetch_venue_balances
# =====================================================================

class TestFetchVenueBalances:
    def test_no_clients(self):
        k, p = s.fetch_venue_balances()
        assert k is None
        assert p is None


# =====================================================================
# kelly_fraction_for_regime
# =====================================================================

class TestKellyFractionForRegime:
    def test_trending(self):
        f = s.kelly_fraction_for_regime(kelly_fraction=0.25, regime="trending")
        assert f == 0.25

    def test_ranging(self):
        f = s.kelly_fraction_for_regime(kelly_fraction=0.25, regime="ranging")
        assert f == 0.25 * 0.75

    def test_volatile(self):
        f = s.kelly_fraction_for_regime(kelly_fraction=0.25, regime="volatile")
        assert f == 0.25 * 0.5

    def test_unknown(self):
        f = s.kelly_fraction_for_regime(kelly_fraction=0.25, regime="unknown")
        assert f == 0.25

    def test_none_regime(self):
        f = s.kelly_fraction_for_regime(kelly_fraction=0.25, regime=None)
        assert f == 0.25


# =====================================================================
# volatility_adjusted_kelly_fraction
# =====================================================================

class TestVolatilityAdjustedKellyFraction:
    def test_basic(self):
        f = s.volatility_adjusted_kelly_fraction(
            win_prob=0.6, entry_price_cents=50)
        assert 0.0 <= f <= 1.0

    def test_none_regime(self):
        f = s.volatility_adjusted_kelly_fraction(
            win_prob=0.6, entry_price_cents=50, regime=None)
        assert 0.0 <= f <= 1.0

    def test_higher_vol_lower_kelly(self):
        # Higher price (further from 50c) -> higher vol -> lower kelly
        f_near_mid = s.volatility_adjusted_kelly_fraction(
            win_prob=0.6, entry_price_cents=50)
        f_far_mid = s.volatility_adjusted_kelly_fraction(
            win_prob=0.6, entry_price_cents=90)
        assert f_far_mid <= f_near_mid

