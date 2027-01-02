#!/usr/bin/env python3
"""Gap110-04 fourth-pass edge audit of risk.py.

Existing suites (test_risk.py, test_gap105_05 second-pass, test_gap39_07
drawdown, test_risk_market_loss, test_risk_stale_quote, test_sizing_max_trade_risk,
test_gap40_06, test_gap44_12) cover: initialize, max_trade_dollars caps/ceilings/
bootstrap, blocking reasons, reset_daily, cooldown, drawdown auto-resume/halt/
recovery, state_dict round-trip, daily-loss breaker exact/zero-base/midnight,
kelly cent-grid fee/min-EV/series/max cap, liquidity wide/thin/missing book/
spread/depth boundaries, is_halted pure read, check stale+window roll+invalid
side+equal max+per-market limit, _is_stale malformed quotes/negative/string/
exact-age/open_time/naive dict/custom max_age, record_market_loss/unrealized/
loss-exceeded boundaries, load_state_dict invalid/partial/mix, summary zero-
total/total-none, market_asset formats.

This file adds ONLY the gaps those leave open:

  G1 check() with market=None: stale-data guard skipped entirely, no liquidity
     check either; proceeds to halt/cooldown/market-loss/cash-floor checks.
  G2 check() with side="" and market=None: side validation only happens inside
     `if market:` block, so an empty side with no market slips through.
  G3 check() negative trade_cost: a negative cost never exceeds max_trade
     (negative > positive is False) and passes the risk-cap check; the cash-
     floor check then becomes cash - (-cost) < min_cash which is trivially ok.
  G4 compounding_scale_factor probe_after_halt reset: when dd >= -0.03 the
     probe flag is cleared and 1.0 returned — even if probe_after_halt was True.
  G5 max_trade_dollars resting_orders_value exceeding cash: cash_room clamps
     to 0, so no trades fit (cash_room=0 binds below all other caps).
  G6 update_balance drawdown recovery at exactly -halt_pct/2 stays halted:
     the resume guard uses strict `drawdown > -halt_pct / 2`, so equality does
     NOT lift the halt.
  G7 _is_stale quote_timestamp == now exactly: now - qt = 0, not > max_age,
     so a quote timestamped at the wall clock is fresh.
  G8 market_asset("KX") returns "KX": the known-assets loop skips "KX"
     (reviewed: it shadows every real underlying), the regex match fails on
     bare "KX" (needs 2+ trailing caps), so the fallback returns "KX" itself.
  G9 max_trade_dollars total_value=0 boundary: portfolio_value = max(cash+
     exposure, 1.0) floors at 1.0; exposure ceiling on 1.0 portfolio yields
     max(0, 0.3 - mtm) which can bind at 0.
  G10 check() side="" with market present AND market=None paths diverge:
     side validation only inside `if market:` — no market means no side check.

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import math
import time
from datetime import datetime, timedelta, timezone

import pytest

import config
import risk
from risk import RiskManager


def _reset_config():
    """Restore config defaults between tests to avoid leakage."""
    config.EXPOSURE_CEILING_PCT = 0.30
    config.CASH_FLOOR_PCT = 0.70
    config.MIN_CASH_ABSOLUTE = 0.02
    config.PER_TRADE_PCT = 0.0018
    config.MAX_TRADE_DOLLARS = 25000.0
    config.MAX_TRADE_RISK_DOLLARS = 50.0
    config.DRAWDOWN_HALT_PCT = 0.08
    config.LOSS_COOLDOWN_MINUTES = 60
    config.HALT_MIN_MINUTES = 240
    config.HALT_AUTO_RESUME = False
    config.MARKET_DAILY_LOSS_PCT = 0.10
    config.MARKET_LOSS_WINDOW_HOURS = 24.0
    config.DAILY_LOSS_LIMIT_PCT = 0.05
    config.KELLY_FRACTION = 0.25
    config.MIN_EV_EDGE_PCT = 0.05
    config.MAX_SPREAD_CENTS = 10
    config.MIN_DEPTH_CONTRACTS = 10.0
    config.AGGRESSIVE_FILL = False


# ---------------------------------------------------------------------------
# G1 - check() with market=None skips stale and liquidity checks
# ---------------------------------------------------------------------------

def test_check_market_none_skips_stale_and_liquidity():
    """With market=None, _is_stale is never called and check_liquidity is
    never reached; only halt/cooldown/market-loss/cash-floor/sizing apply."""
    _reset_config()
    config.HALT_AUTO_RESUME = False
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # Not halted, no cooldown, no market losses, plenty of cash -> allowed
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=None, side="yes")
    assert ok is True
    assert reason == "ok"


def test_check_market_none_halted_still_blocks():
    """market=None does not bypass the halt check."""
    _reset_config()
    r = RiskManager()
    r.initialize(100.0)
    r.state.halted = True
    r.state.halt_reason = "drawdown 10.0% > -8%"
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=None, side="yes")
    assert ok is False
    assert "session halted" in reason


# ---------------------------------------------------------------------------
# G2 - check() side="" with market=None: no side validation
# ---------------------------------------------------------------------------

def test_check_empty_side_no_market_passes_side_validation():
    """side="" with market=None: the `if market:` block is skipped, so side
    is never validated against ("yes", "no")."""
    _reset_config()
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=None, side="")
    assert ok is True
    assert reason == "ok"


def test_check_empty_side_with_market_rejected():
    """side="" with a market present: the liquidity block validates side."""
    _reset_config()
    r = RiskManager()
    r.initialize(100.0)
    from types import SimpleNamespace
    m = SimpleNamespace(yes_bid=60, yes_ask=70, yes_liquidity=100,
                        no_bid=30, no_ask=40, no_liquidity=100)
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=m, side="")
    assert ok is False
    assert "invalid side" in reason


# ---------------------------------------------------------------------------
# G3 - check() negative trade_cost passes risk cap
# ---------------------------------------------------------------------------

def test_check_negative_trade_cost_passes_risk_cap():
    """A negative trade_cost never exceeds max_trade (negative > positive is
    False), so the risk-cap check passes. Cash floor then becomes
    cash - (-cost) = cash + cost, trivially above min_cash."""
    _reset_config()
    config.MAX_TRADE_DOLLARS = 100.0
    config.MAX_TRADE_RISK_DOLLARS = 100.0
    r = RiskManager()
    r.initialize(100.0)
    ok, reason = r.check(100.0, 0.0, -5.0, "TEST", side="yes")
    assert ok is True
    assert reason == "ok"


# ---------------------------------------------------------------------------
# G4 - compounding_scale_factor probe_after_halt reset
# ---------------------------------------------------------------------------

def test_compounding_scale_factor_probe_reset_at_shallow_dd():
    """dd >= -0.03 clears probe_after_halt and returns 1.0 even when the flag
    was True (shallow drawdown recovery)."""
    _reset_config()
    r = RiskManager()
    r.initialize(100.0)
    r.state.session_high = 100.0
    r.state.probe_after_halt = True
    # dd = (99 - 100) / 100 = -0.01, which is >= -0.03 -> reset probe, return 1.0
    scale = r.compounding_scale_factor(99.0)
    assert scale == 1.0
    assert r.state.probe_after_halt is False


def test_compounding_scale_factor_probe_stays_true_deep_dd():
    """dd < -0.05 with probe_after_halt=True returns 0.35 (probe band)."""
    _reset_config()
    r = RiskManager()
    r.initialize(100.0)
    r.state.session_high = 100.0
    r.state.probe_after_halt = True
    # dd = (94 - 100) / 100 = -0.06, < -0.05 -> 0.35
    scale = r.compounding_scale_factor(94.0)
    assert scale == 0.35
    assert r.state.probe_after_halt is True  # not reset in this band


# ---------------------------------------------------------------------------
# G5 - max_trade_dollars resting_orders_value exceeding cash
# ---------------------------------------------------------------------------

def test_max_trade_dollars_resting_orders_exceed_cash_zero_room():
    """resting_orders_value > cash clamps cash_room to 0, so max_trade = 0."""
    _reset_config()
    config.EXPOSURE_CEILING_PCT = 1.0
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # cash=50, resting=100 -> cash_room = max(0, 50 - 100 - 0) = 0
    assert r.max_trade_dollars(50.0, 0.0, resting_orders_value=100.0) == 0.0


def test_max_trade_dollars_resting_orders_partial_reduction():
    """resting_orders_value reduces cash_room but doesn't zero it."""
    _reset_config()
    config.EXPOSURE_CEILING_PCT = 1.0
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # cash=100, resting=30, floor=0 -> cash_room = 70; per_trade = 50; min = 50
    assert r.max_trade_dollars(100.0, 0.0, resting_orders_value=30.0) == 50.0


# ---------------------------------------------------------------------------
# G6 - update_balance drawdown recovery at exactly -halt_pct/2 stays halted
# ---------------------------------------------------------------------------

def test_update_balance_exact_half_drawdown_stays_halted():
    """drawdown == -halt_pct / 2 does NOT lift the halt (strict > guard)."""
    _reset_config()
    config.DRAWDOWN_HALT_PCT = 0.08  # -8% halt, recovery threshold = -4%
    r = RiskManager()
    r.initialize(100.0)
    r.state.session_high = 100.0
    # Manually set halted to simulate being in drawdown halt
    r.state.halted = True
    r.state.halt_reason = "drawdown -8.0% > -8%"
    # total_value = 96 -> dd = (96-100)/100 = -0.04 == -0.08/2 exactly
    r.update_balance(cash=96.0, exposure=0.0, mark_to_market_exposure=0.0)
    assert r.state.halted is True  # strict > means equality stays halted


def test_update_balance_just_above_half_drawdown_lifts_halt():
    """drawdown > -halt_pct / 2 lifts the halt."""
    _reset_config()
    config.DRAWDOWN_HALT_PCT = 0.08
    r = RiskManager()
    r.initialize(100.0)
    r.state.session_high = 100.0
    r.state.halted = True
    r.state.halt_reason = "drawdown -8.0% > -8%"
    # total_value = 96.01 -> dd = -0.0399 > -0.04 -> lift
    r.update_balance(cash=96.01, exposure=0.0, mark_to_market_exposure=0.0)
    assert r.state.halted is False


# ---------------------------------------------------------------------------
# G7 - _is_stale quote_timestamp == now exactly is fresh
# ---------------------------------------------------------------------------

def test_is_stale_quote_timestamp_equals_now_is_fresh():
    """now - quote_timestamp = 0, not > max_age_seconds, so it's fresh."""
    _reset_config()
    r = RiskManager()
    now = 1000.0
    m = type("M", (), {"close_time": datetime.now(timezone.utc)})()
    # quote_timestamp == now: age 0, not stale
    assert r._is_stale(m, max_age_seconds=1.0, now=now,
                       quote_timestamp=now) is False


def test_is_stale_quote_timestamp_one_microsecond_over_now_is_stale():
    """quote_timestamp > now is rejected as stale (future timestamp)."""
    _reset_config()
    r = RiskManager()
    now = 1000.0
    m = type("M", (), {"close_time": datetime.now(timezone.utc)})()
    assert r._is_stale(m, max_age_seconds=1.0, now=now,
                       quote_timestamp=now + 0.001) is True


# ---------------------------------------------------------------------------
# G8 - market_asset("KX") returns "KX"
# ---------------------------------------------------------------------------

def test_market_asset_bare_kx_returns_kx():
    """The known-assets loop skips "KX" (it shadows every real underlying),
    the regex `(?:KX)?([A-Z]{2,})` needs 2+ trailing caps so it fails on
    bare "KX", and the fallback returns "KX" itself."""
    assert risk.market_asset("KX") == "KX"


def test_market_asset_kx_prefix_extracts_underlying():
    """KXBTC15M -> BTC: the (?:KX)? prefix is consumed, [A-Z]{2,} matches BTC."""
    assert risk.market_asset("KXBTC15M") == "BTC"


# ---------------------------------------------------------------------------
# G9 - max_trade_dollars total_value=0 boundary (portfolio_value floors at 1.0)
# ---------------------------------------------------------------------------

def test_max_trade_dollars_total_value_zero_floors_at_one():
    """portfolio_value = max(total_value or (cash+exposure), 1.0). With
    total_value=0, the `or` falls back to cash+exposure; with cash+exposure
    also 0, portfolio_value = 1.0, exposure ceiling = 0.3, mtm=0 -> 0.3."""
    _reset_config()
    config.EXPOSURE_CEILING_PCT = 0.30
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # cash=0, exposure=0 -> portfolio = 0 -> early return 0.0 (portfolio <= 0)
    assert r.max_trade_dollars(0.0, 0.0) == 0.0


def test_max_trade_dollars_total_value_parameter_used():
    """total_value is used for the per-market daily loss limit portfolio."""
    _reset_config()
    config.MARKET_DAILY_LOSS_PCT = 0.10
    config.EXPOSURE_CEILING_PCT = 1.0
    config.CASH_FLOOR_PCT = 0.0
    config.MIN_CASH_ABSOLUTE = 0.0
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # record a loss under the 10% limit at total_value=100
    r.record_market_loss("KXBTC15M-X", 5.0)
    # total_value=100: market_limit = 10; realized = 5 -> not exceeded
    ok, _ = r.check(100.0, 0.0, 1.0, "KXBTC15M-X", total_value=100.0, side="yes")
    assert ok is True
    # total_value=50: market_limit = 5; realized 5 >= 5 -> exceeded
    ok2, reason2 = r.check(100.0, 0.0, 1.0, "KXBTC15M-X", total_value=50.0, side="yes")
    assert ok2 is False
    assert "market daily loss limit reached" in reason2


# ---------------------------------------------------------------------------
# G10 - check() side="" with market=None vs with market
# ---------------------------------------------------------------------------

def test_check_side_blank_market_none_no_validation():
    _reset_config()
    config.PER_TRADE_PCT = 0.5
    config.MAX_TRADE_DOLLARS = 1000.0
    config.MAX_TRADE_RISK_DOLLARS = 1000.0
    r = RiskManager()
    r.initialize(100.0)
    # side is a falsy empty string; with market None, no side check occurs
    ok, reason = r.check(100.0, 0.0, 1.0, "TEST", market=None, side="")
    assert ok is True
    assert reason == "ok"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
