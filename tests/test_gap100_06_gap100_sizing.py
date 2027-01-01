#!/usr/bin/env python3
"""GAP100-06: Unit tests for sizing.py (extended audit).

Covers the public data/symbol surface:
  * VenueBalance, VenueExposureSnapshot, ExposureReservation shapes/defaults
  * SizingConstraints defaults (config-derived + literal knobs)
  * SizingInputs defaults (per-instance dict, no shared mutable default)
  * shared_exposure_cap_dollars: fit/exceed, existing exposure, pending and
    confirmed reservations (with the confirmed_at > snapshot source_ts rule),
    malformed reservations fail closed, stale/future/missing/invalid snapshots
    fail closed, multi-venue equity sums, asset case/whitespace, invalid
    mode/cap/now/max_age/new inputs, reservations=None
  * calculate_sizing edges: zero portfolio and missing depth short-circuit

Pure/mocked fixtures (dataclasses + dicts); no network/keys/services.
DRY-only, ASCII, compile-clean.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sizing  # noqa: E402
from sizing import (  # noqa: E402
    ExposureReservation,
    SizingConstraints,
    SizingInputs,
    VenueBalance,
    VenueExposureSnapshot,
    shared_exposure_cap_dollars,
)
import config  # noqa: E402


def _snap(venue, mode, ts, cash, exposure, exposures):
    return VenueExposureSnapshot(
        venue=venue, mode=mode, source_ts=ts, cash=cash,
        exposure=exposure, exposures=dict(exposures),
    )


def _cap(asset="BTC", new=100.0, snapshots=None, reservations=(), mode="dry",
         cap_pct=0.20, now=1000.0, max_age=5.0):
    return shared_exposure_cap_dollars(
        asset, new, snapshots if snapshots is not None else {}, reservations,
        mode=mode, correlated_cap_pct=cap_pct, now=now,
        max_snapshot_age_seconds=max_age,
    )


def _kalshi(ts=1000.0, cash=1000.0, exposure=0.0, btc=0.0, mode="dry"):
    return _snap("kalshi", mode, ts, cash, exposure, {"BTC": btc})


# --- dataclasses -----------------------------------------------------------


def test_venue_balance_fields():
    b = VenueBalance("kalshi", 100.0, 20.0, 120.0, 123.0)
    assert (b.venue, b.cash, b.exposure, b.total, b.timestamp) == (
        "kalshi", 100.0, 20.0, 120.0, 123.0)


def test_venue_exposure_snapshot_fields():
    s = VenueExposureSnapshot(
        "polymarket_us", "live", 5.0, 7.0, 8.0, {"BTC": 1.0})
    assert (s.venue, s.mode, s.source_ts, s.cash, s.exposure) == (
        "polymarket_us", "live", 5.0, 7.0, 8.0)
    assert s.exposures == {"BTC": 1.0}


def test_exposure_reservation_defaults():
    r = ExposureReservation("kalshi", "dry", "BTC", 50.0, "pending")
    assert (r.venue, r.mode, r.asset, r.dollars, r.status) == (
        "kalshi", "dry", "BTC", 50.0, "pending")
    assert r.confirmed_at is None


def test_sizing_constraints_defaults():
    c = SizingConstraints()
    assert c.kelly_fraction == config.KELLY_FRACTION
    assert c.min_ev_edge_cents == config.MIN_EV_EDGE_PCT * 100
    assert c.cash_floor_pct == config.CASH_FLOOR_PCT
    assert c.min_cash_absolute == config.MIN_CASH_ABSOLUTE
    assert c.exposure_ceiling_pct == config.EXPOSURE_CEILING_PCT
    assert c.per_trade_pct == config.PER_TRADE_PCT
    assert c.max_trade_dollars == config.MAX_TRADE_DOLLARS
    assert c.max_trade_risk_dollars == config.MAX_TRADE_RISK_DOLLARS
    assert c.micro_balance_threshold == config.BOOTSTRAP_BALANCE_THRESHOLD
    assert c.micro_max_fraction == config.BOOTSTRAP_MAX_FRACTION
    assert c.micro_enabled == config.BOOTSTRAP_ENABLED
    # literal knobs
    assert c.depth_cap_fraction == 0.10
    assert c.impact_coefficient == 0.001
    assert c.correlated_exposure_pct == 0.20


def test_sizing_inputs_defaults():
    i = SizingInputs()
    assert i.kalshi_balance is None and i.polymarket_balance is None
    assert i.win_prob == 0.0
    assert i.entry_price_cents == 0
    assert i.side == "yes"
    assert i.series == "" and i.ticker == ""
    assert i.depth_at_price == 0.0
    assert i.current_exposure_by_asset == {}
    assert i.resting_orders_value == 0.0
    assert i.paper is False
    assert i.aggressive_fill is None
    assert i.asset == ""


def test_sizing_inputs_default_dict_is_per_instance():
    a = SizingInputs()
    b = SizingInputs()
    assert a.current_exposure_by_asset is not b.current_exposure_by_asset
    a.current_exposure_by_asset["BTC"] = 1.0
    assert b.current_exposure_by_asset == {}


# --- shared_exposure_cap_dollars: basics -----------------------------------


def test_cap_allows_new_dollars_within_remaining():
    assert _cap(snapshots={"kalshi": _kalshi(cash=1000.0)}, new=150.0) == 150.0


def test_cap_returns_zero_when_exceeding():
    assert _cap(snapshots={"kalshi": _kalshi(cash=1000.0)}, new=250.0) == 0.0


def test_cap_accounts_for_existing_asset_exposure():
    # equity = cash + total exposure = 1500; cap 20% = 300; used BTC 150
    s = _kalshi(cash=1000.0, exposure=500.0, btc=150.0)
    assert _cap(snapshots={"kalshi": s}, new=150.0) == 150.0
    assert _cap(snapshots={"kalshi": s}, new=151.0) == 0.0


def test_cap_uses_total_exposure_in_equity():
    s = _kalshi(cash=100.0, exposure=900.0, btc=0.0)
    assert _cap(snapshots={"kalshi": s}, new=200.0) == 200.0


def test_cap_pct_one_allows_full_equity():
    s = _kalshi(cash=1000.0)
    assert _cap(snapshots={"kalshi": s}, new=1000.0, cap_pct=1.0) == 1000.0


def test_cap_pct_zero_blocks_everything():
    s = _kalshi(cash=1000.0)
    assert _cap(snapshots={"kalshi": s}, new=5.0, cap_pct=0.0) == 0.0


def test_two_venues_sum_equity():
    snaps = {
        "kalshi": _snap("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
        "polymarket_us": _snap("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
    }
    assert _cap(snapshots=snaps, new=400.0) == 400.0
    assert _cap(snapshots=snaps, new=401.0) == 0.0


def test_two_venues_used_sums():
    snaps = {
        "kalshi": _snap("kalshi", "dry", 1000.0, 1000.0, 0.0, {"BTC": 50.0}),
        "polymarket_us": _snap("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 70.0}),
    }
    # equity 2000 * 0.2 = 400; used 120 -> remaining 280
    assert _cap(snapshots=snaps, new=280.0) == 280.0
    assert _cap(snapshots=snaps, new=281.0) == 0.0


def test_asset_strip_and_upper_match():
    s = _kalshi(cash=1000.0, btc=0.0)
    assert _cap(asset="  btc  ", snapshots={"kalshi": s}, new=100.0) == 100.0


# --- reservations ----------------------------------------------------------


def test_pending_reservation_counts_as_used():
    s = _kalshi(cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "BTC", 150.0, "pending")
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 50.0
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=51.0) == 0.0


def test_pending_reservation_other_asset_ignored():
    s = _kalshi(cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "ETH", 999.0, "pending")
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=200.0) == 200.0


def test_confirmed_newer_than_snapshot_counts():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", 1001.0)
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 50.0
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=51.0) == 0.0


def test_confirmed_equal_or_older_snapshot_ignored():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r_eq = ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", 1000.0)
    r_old = ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", 999.0)
    assert _cap(snapshots={"kalshi": s}, reservations=[r_eq], new=200.0) == 200.0
    assert _cap(snapshots={"kalshi": s}, reservations=[r_old], new=200.0) == 200.0


def test_confirmed_missing_timestamp_fails_closed():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "BTC", 150.0, "confirmed", None)
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 0.0


def test_unknown_reservation_status_fails_closed():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "BTC", 150.0, "bogus", 1001.0)
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 0.0


def test_reservation_venue_without_snapshot_ignored():
    snaps = {"polymarket_us": _snap("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0})}
    r = ExposureReservation("kalshi", "dry", "BTC", 999.0, "pending")
    assert _cap(snapshots=snaps, reservations=[r], new=200.0) == 200.0


def test_reservation_mode_mismatch_ignored():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "live", "BTC", 999.0, "pending")
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=200.0) == 200.0


def test_reservation_asset_case_insensitive():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", "btc", 150.0, "pending")
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 50.0


def test_reservation_non_string_asset_fails_closed():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    r = ExposureReservation("kalshi", "dry", 123, 150.0, "pending")
    assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 0.0


def test_reservation_invalid_dollars_fails_closed():
    s = _kalshi(ts=1000.0, cash=1000.0, btc=0.0)
    for bad in (-1.0, None, True, "x"):
        r = ExposureReservation("kalshi", "dry", "BTC", bad, "pending")
        assert _cap(snapshots={"kalshi": s}, reservations=[r], new=50.0) == 0.0, bad


def test_reservations_none_is_fine():
    s = _kalshi(cash=1000.0)
    assert _cap(snapshots={"kalshi": s}, reservations=None, new=100.0) == 100.0


# --- snapshot validity -----------------------------------------------------


def test_no_usable_snapshots_fails_closed():
    assert _cap(snapshots={}, new=100.0) == 0.0


def test_stale_snapshot_fails_closed():
    s = _kalshi(ts=1000.0 - 10.0, cash=1000.0)
    assert _cap(snapshots={"kalshi": s}, new=100.0, max_age=5.0) == 0.0


def test_future_snapshot_fails_closed():
    s = _kalshi(ts=1000.0 + 1.0, cash=1000.0)
    assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0


def test_snapshot_missing_asset_key_skips_venue():
    s = _snap("kalshi", "dry", 1000.0, 1000.0, 0.0, {"ETH": 0.0})
    assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0


def test_snapshot_mode_mismatch_skips_venue():
    s = _snap("kalshi", "live", 1000.0, 1000.0, 0.0, {"BTC": 0.0})
    assert _cap(snapshots={"kalshi": s}, new=100.0, mode="dry") == 0.0


def test_snapshot_venue_key_mismatch_skips_venue():
    s = _snap("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0})
    assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0


def test_invalid_snapshot_values_skip_venue():
    for bad in (-1.0, float("nan"), float("inf"), True):
        s = _kalshi(ts=1000.0, cash=bad, btc=0.0)
        assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0, bad


def test_one_invalid_one_valid_venue_uses_valid():
    snaps = {
        "kalshi": _kalshi(ts=1000.0, cash=-1.0, btc=0.0),
        "polymarket_us": _snap("polymarket_us", "dry", 1000.0, 1000.0, 0.0, {"BTC": 0.0}),
    }
    # kalshi invalid -> skipped; poly equity 1000 -> cap 200
    assert _cap(snapshots=snaps, new=200.0) == 200.0


def test_snapshot_non_dict_exposures_unusable():
    s = VenueExposureSnapshot("kalshi", "dry", 1000.0, 1000.0, 0.0, None)
    assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0


def test_snapshot_missing_attribute_unusable():
    import types
    s = types.SimpleNamespace(venue="kalshi", mode="dry", source_ts=1000.0,
                             cash=1000.0, exposure=0.0)
    assert _cap(snapshots={"kalshi": s}, new=100.0) == 0.0


# --- invalid scalar inputs --------------------------------------------------


def test_invalid_asset_mode_cap_now_max_age_fail_closed():
    s = _kalshi(cash=1000.0)
    snaps = {"kalshi": s}
    assert _cap(snapshots=snaps, new=100.0, asset="") == 0.0
    assert _cap(snapshots=snaps, new=100.0, asset=123) == 0.0
    assert _cap(snapshots=snaps, new=100.0, mode="backtest") == 0.0
    assert _cap(snapshots=snaps, new=100.0, cap_pct=1.5) == 0.0
    assert _cap(snapshots=snaps, new=100.0, cap_pct=-0.1) == 0.0
    assert _cap(snapshots=snaps, new=100.0, now=-1.0) == 0.0
    assert _cap(snapshots=snaps, new=100.0, now=True) == 0.0
    assert _cap(snapshots=snaps, new=100.0, max_age=-1.0) == 0.0
    assert _cap(snapshots=snaps, new=-5.0) == 0.0


# --- calculate_sizing edges -------------------------------------------------


def test_zero_portfolio_short_circuits():
    r = sizing.calculate_sizing(SizingInputs(
        kalshi_balance=VenueBalance("kalshi", 0.0, 0.0, 0.0, 0.0),
        win_prob=0.9, entry_price_cents=50, depth_at_price=100))
    assert r.size_dollars == 0.0 and r.size_contracts == 0
    assert r.constraints_binding == ["zero_portfolio"]
    assert any("Zero or negative portfolio" in w for w in r.warnings)


def test_missing_depth_short_circuits():
    r = sizing.calculate_sizing(SizingInputs(
        kalshi_balance=VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0),
        win_prob=0.99, entry_price_cents=50, depth_at_price=0))
    assert r.size_dollars == 0.0 and r.size_contracts == 0
    assert "depth" in r.constraints_binding
    assert any("No executable depth" in w for w in r.warnings)
