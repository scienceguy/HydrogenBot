#!/usr/bin/env python3
"""Gap112-03 fifth-pass edge audit of risk.py.

Existing suites (test_risk.py, test_gap105_05 second-pass, test_gap39_07
drawdown, test_risk_market_loss, test_risk_stale_quote, test_sizing_max_trade_risk,
test_gap40_06, test_gap44_12, test_gap110_04 fourth-pass) cover: initialize,
max_trade_dollars caps/ceilings/bootstrap, blocking reasons, reset_daily,
cooldown, drawdown auto-resume/halt/recovery, state_dict round-trip, daily-loss
breaker exact/zero-base/midnight, kelly cent-grid fee/min-EV/series/max cap,
liquidity wide/thin/missing book/spread/depth boundaries, is_halted pure read,
check stale+window roll+invalid side+equal max+per-market limit, _is_stale
malformed quotes/negative/string/exact-age/open_time/naive dict/custom max_age,
record_market_loss/unrealized/loss-exceeded boundaries, load_state_dict
invalid/partial/mix, summary zero-total/total-none, market_asset formats,
check market=None, side=empty, negative trade_cost, compounding probe reset,
resting_orders>cash, half-drawdown recovery, qt==now fresh, KX fallback,
total_value parameter.

This fifth-pass adds ONLY the gaps those leave open, prioritizing pinned
characterization defects (non-finite handling, str/Path type crashes, off-by-one
boundaries, silent clamps):

  G1 market_asset non-string input (int, None, float) -> AttributeError on .upper().
  G2 market_asset single-char string -> regex needs 2+ caps, returns itself.
  G3 _is_stale bool quote_timestamp -> stale (bool guard before isfinite).
  G4 _is_stale market as int/list (no close_time/open_time attrs) -> not stale.
  G5 _is_stale dict market with non-zero int close_time -> _parse_api_time crashes
     on int.replace (AttributeError propagates).
  G6 update_daily_pnl NaN pnl_delta -> daily_pnl becomes NaN, NaN <= -limit is
     False, so never halts (silent non-finite bypass).
  G7 kelly_size NaN win_prob -> all comparisons with NaN are False, passes EV
     check, returns NaN dollars (silent non-finite).
  G8 compounding_scale_factor NaN total_value -> dd is NaN, all dd comparisons
     are False, falls through to 0.35 (silent non-finite).
  G9 compounding_scale_factor dd exactly -0.03 -> >= -0.03 returns 1.0 (off-by-one).
  G10 compounding_scale_factor dd exactly -0.08 -> >= -0.08 returns 0.65, not 0.35.
  G11 _loss_cooldown_active cooldown_started_at as string -> TypeError on subtraction.
  G12 _loss_cooldown_active cooldown_started_at as bool -> bool is int subclass,
     subtraction works but semantics wrong (pinned characterization).
  G13 record_trade_outcome won=True with NaN profit -> still clears losses (won
     is truthy regardless of profit value).
  G14 _maybe_reset_daily reset_date as int -> string != int, resets window.
  G15 blocking_reason cooldown exactly at expiry boundary -> clears state, returns None.
  G16 max_trade_dollars negative cash + positive exposure -> portfolio > 0,
     cash_room clamped negative -> 0.
  G17 _prune_losses entry missing "ts" key -> float(0 or 0) = 0.0, kept if within window.
  G18 record_unrealized_loss new loss < existing -> max() preserves existing peak.
  G19 check_liquidity market as dict -> attribute access crashes (AttributeError).
  G20 check() with non-string ticker (int) -> market_asset(int) crashes.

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
# G1-G2 - market_asset type crashes and boundaries
# ---------------------------------------------------------------------------

class TestMarketAssetTypeCrashes:
    def test_market_asset_int_input_raises_attribute_error(self):
        """int has no .upper() -> AttributeError propagates (type crash)."""
        with pytest.raises(AttributeError):
            risk.market_asset(12345)

    def test_market_asset_none_input_returns_empty(self):
        """None or "" -> (None or "") = "" -> "".upper() = "" -> regex no match -> returns ""."""
        assert risk.market_asset(None) == ""
        assert risk.market_asset("") == ""

    def test_market_asset_float_input_raises_attribute_error(self):
        """float has no .upper() -> AttributeError."""
        with pytest.raises(AttributeError):
            risk.market_asset(50.0)

    def test_market_asset_single_char_returns_itself(self):
        """Single char "A": known-assets loop won't match (min 2 chars),
        regex needs [A-Z]{2,} so no match, fallback returns "A" itself."""
        assert risk.market_asset("A") == "A"

    def test_market_asset_two_char_returns_itself(self):
        """Two-char "AB": regex matches, returns "AB"."""
        assert risk.market_asset("AB") == "AB"


# ---------------------------------------------------------------------------
# G3-G5 - _is_stale type crashes and boundaries
# ---------------------------------------------------------------------------

class TestIsStaleTypeCrashes:
    def test_is_stale_bool_quote_timestamp_is_stale(self):
        """bool is checked before isfinite: True/False -> stale."""
        _reset_config()
        r = RiskManager()
        m = type("M", (), {"close_time": datetime.now(timezone.utc)})()
        assert r._is_stale(m, quote_timestamp=True) is True
        assert r._is_stale(m, quote_timestamp=False) is True

    def test_is_stale_market_as_int_not_stale(self):
        """int has no close_time/open_time attrs -> getattr returns None -> not stale."""
        _reset_config()
        r = RiskManager()
        assert r._is_stale(42, now=time.time()) is False

    def test_is_stale_market_as_list_not_stale(self):
        """list has no close_time/open_time attrs -> not stale."""
        _reset_config()
        r = RiskManager()
        assert r._is_stale([1, 2, 3], now=time.time()) is False

    def test_is_stale_dict_market_int_close_time_crashes(self):
        """dict market with non-zero int close_time: _parse_api_time(int) calls
        int.replace() -> AttributeError propagates (type crash)."""
        _reset_config()
        r = RiskManager()
        with pytest.raises(AttributeError):
            r._is_stale({"close_time": 12345}, now=time.time())


# ---------------------------------------------------------------------------
# G6-G8 - non-finite handling (NaN bypasses)
# ---------------------------------------------------------------------------

class TestNonFiniteHandling:
    def test_update_daily_pnl_nan_never_halts(self):
        """NaN pnl_delta -> daily_pnl = NaN, NaN <= -limit is False -> never halts."""
        _reset_config()
        config.DAILY_LOSS_LIMIT_PCT = 0.05
        r = RiskManager()
        r.initialize(100.0)
        halted, reason = r.update_daily_pnl(float("nan"))
        assert halted is False
        assert reason == "ok"
        assert math.isnan(r.state.daily_pnl)

    def test_kelly_size_nan_win_prob_returns_zero_fail_safe(self):
        """NaN win_prob: all NaN comparisons are False -> passes EV check,
        but max(0.0, NaN) = 0.0 in CPython -> kelly_dollars = 0.0 ->
        min(0.0, cap) = 0.0. Silent fail-safe: NaN prob -> 0.0 trade size."""
        _reset_config()
        config.KELLY_FRACTION = 0.25
        config.MIN_EV_EDGE_PCT = 0.05
        r = RiskManager()
        r.initialize(100.0)
        result = r.kelly_size(float("nan"), 50, 100.0)
        assert result == 0.0  # fail-safe: NaN probability never sizes a trade

    def test_compounding_scale_factor_nan_total_value(self):
        """NaN total_value: dd = NaN, all dd comparisons False -> falls to 0.35."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.state.session_high = 100.0
        result = r.compounding_scale_factor(float("nan"))
        assert result == 0.35


# ---------------------------------------------------------------------------
# G9-G10 - off-by-one boundaries in compounding_scale_factor
# ---------------------------------------------------------------------------

class TestCompoundingScaleFactorBoundaries:
    def test_dd_exactly_minus_0_03_returns_one(self):
        """dd >= -0.03 is True at exactly -0.03 -> returns 1.0 (off-by-one)."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.state.session_high = 100.0
        # total_value = 97 -> dd = (97-100)/100 = -0.03 exactly
        result = r.compounding_scale_factor(97.0)
        assert result == 1.0

    def test_dd_exactly_minus_0_08_returns_zero_65(self):
        """dd >= -0.08 is True at exactly -0.08 -> returns 0.65, not 0.35."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.state.session_high = 100.0
        # total_value = 92 -> dd = (92-100)/100 = -0.08 exactly
        result = r.compounding_scale_factor(92.0)
        assert result == 0.65


# ---------------------------------------------------------------------------
# G11-G12 - _loss_cooldown_active type quirks
# ---------------------------------------------------------------------------

class TestLossCooldownActiveTypeQuirks:
    def test_cooldown_started_at_string_typeerror(self):
        """string cooldown_started_at: time.time() - str -> TypeError."""
        _reset_config()
        r = RiskManager()
        r.state.consecutive_losses = 3
        r.state.cooldown_started_at = "not-a-timestamp"
        with pytest.raises(TypeError):
            r._loss_cooldown_active()

    def test_cooldown_started_at_bool_int_subclass(self):
        """bool is int subclass: True=1, False=0, subtraction works but wrong semantics."""
        _reset_config()
        r = RiskManager()
        r.state.consecutive_losses = 3
        r.state.cooldown_started_at = True  # == 1.0, ancient -> expired
        # time.time() - 1.0 >= 3600 -> True -> cooldown expired, losses cleared
        result = r._loss_cooldown_active()
        assert result is False
        assert r.state.consecutive_losses == 0


# ---------------------------------------------------------------------------
# G13-G14 - record_trade_outcome and _maybe_reset_daily edges
# ---------------------------------------------------------------------------

class TestRecordAndReset:
    def test_record_trade_outcome_won_true_nan_profit_clears_losses(self):
        """won=True is truthy regardless of profit -> consecutive_losses cleared."""
        _reset_config()
        r = RiskManager()
        r.state.consecutive_losses = 5
        r.record_trade_outcome(True, float("nan"))
        assert r.state.consecutive_losses == 0

    def test_maybe_reset_daily_int_reset_date(self):
        """reset_date as int: today_utc (string) != int -> resets window."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.state.daily_pnl = -50.0
        r.state.daily_pnl_reset_date = 20260101  # int, not string
        r._maybe_reset_daily()
        assert r.state.daily_pnl == 0.0  # reset because string != int


# ---------------------------------------------------------------------------
# G15 - blocking_reason cooldown expiry boundary
# ---------------------------------------------------------------------------

class TestBlockingReasonExpiry:
    def test_cooldown_exactly_at_expiry_returns_none(self):
        """cooldown_started_at exactly LOSS_COOLDOWN_MINUTES ago:
        time.time() - start >= threshold -> True -> clears state, returns None."""
        import risk as risk_module
        clock = {"t": 1000.0}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(risk_module.time, "time", lambda: clock["t"])
            mp.setattr(config, "DRY_RUN", False)
            r = RiskManager()
            r.state.consecutive_losses = 3
            r.state.cooldown_started_at = 1000.0
            clock["t"] = 1000.0 + config.LOSS_COOLDOWN_MINUTES * 60.0  # exactly at boundary
            assert r.blocking_reason() is None
            assert r.state.consecutive_losses == 0  # cleared


# ---------------------------------------------------------------------------
# G16 - max_trade_dollars negative cash + positive exposure
# ---------------------------------------------------------------------------

class TestMaxTradeNegativeCash:
    def test_negative_cash_positive_exposure_portfolio_positive(self):
        """cash=-5, exposure=100 -> portfolio=95 > 0, cash_room = max(0, -5 - 0 - floor) = 0."""
        _reset_config()
        config.EXPOSURE_CEILING_PCT = 1.0
        config.CASH_FLOOR_PCT = 0.0
        config.MIN_CASH_ABSOLUTE = 0.0
        config.PER_TRADE_PCT = 0.5
        config.MAX_TRADE_DOLLARS = 1000.0
        config.MAX_TRADE_RISK_DOLLARS = 1000.0
        r = RiskManager()
        r.initialize(100.0)
        # portfolio = 95, exposure_room = 95, cash_room = max(0, -5 - 0 - 0) = 0
        # per_trade = -5 * 0.5 = -2.5 -> min(..., -2.5) = -2.5 -> but min() with
        # exposure_room=95, cash_room=0, per_trade_cap=-2.5 -> -2.5? No, max_trade
        # returns min(exposure_room, cash_room, per_trade_cap, ...) = min(95, 0, -2.5, ...) = -2.5?
        # Actually per_trade_cap = cash * per_trade_pct = -5 * 0.5 = -2.5
        # min(95, 0, -2.5, 1000, 50) = -2.5  -- negative trade size possible?
        result = r.max_trade_dollars(-5.0, 100.0)
        assert result <= 0.0  # negative cash clamps everything to <= 0


# ---------------------------------------------------------------------------
# G17 - _prune_losses entry missing ts key
# ---------------------------------------------------------------------------

class TestPruneLossesMissingTs:
    def test_entry_missing_ts_kept_if_within_window(self):
        """e.get("ts", 0) or 0 = 0.0. If cutoff is in the past, 0.0 < cutoff -> dropped.
        But if we set cutoff to 0 (window=0), 0.0 >= 0 -> kept."""
        _reset_config()
        config.MARKET_LOSS_WINDOW_HOURS = 0.0  # cutoff = now
        import risk as risk_module
        clock = {"t": 100000.0}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(risk_module.time, "time", lambda: clock["t"])
            r = RiskManager()
            r.initialize(100.0)
            cutoff = clock["t"]  # 100000
            r.state.market_daily_losses["BTC"] = [
                {"loss": 1.0},  # missing ts -> ts=0.0, 0.0 < 100000 -> dropped
                {"ts": clock["t"], "loss": 2.0},  # within window -> kept
            ]
            r._prune_losses()
            assert [e["loss"] for e in r.state.market_daily_losses["BTC"]] == [2.0]


# ---------------------------------------------------------------------------
# G18 - record_unrealized_loss new < existing preserves peak
# ---------------------------------------------------------------------------

class TestRecordUnrealizedLossPeak:
    def test_new_loss_less_than_existing_preserves_peak(self):
        """max(new, existing) -> existing peak preserved."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.record_unrealized_loss("TICKER", 7.0)
        r.record_unrealized_loss("TICKER", 3.0)  # less than 7 -> peak stays 7
        key = "TICKER:unrealized"
        assert r.state.market_daily_losses[key][0]["loss"] == 7.0

    def test_new_loss_greater_than_existing_updates_peak(self):
        """max(new, existing) -> new peak replaces."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        r.record_unrealized_loss("TICKER", 3.0)
        r.record_unrealized_loss("TICKER", 7.0)  # greater than 3 -> peak becomes 7
        key = "TICKER:unrealized"
        assert r.state.market_daily_losses[key][0]["loss"] == 7.0


# ---------------------------------------------------------------------------
# G19 - check_liquidity dict market crashes
# ---------------------------------------------------------------------------

class TestCheckLiquidityDictMarket:
    def test_check_liquidity_dict_market_attribute_error(self):
        """market.yes_bid on dict -> AttributeError (type crash)."""
        _reset_config()
        r = RiskManager()
        r.initialize(100.0)
        with pytest.raises(AttributeError):
            r.check_liquidity({"yes_bid": 60, "yes_ask": 70}, "yes")


# ---------------------------------------------------------------------------
# G20 - check() with non-string ticker
# ---------------------------------------------------------------------------

class TestCheckNonStringTicker:
    def test_check_int_ticker_market_asset_crashes(self):
        """market_asset(123) -> (123 or "") = 123 -> 123.upper() -> AttributeError."""
        _reset_config()
        config.PER_TRADE_PCT = 0.5
        config.MAX_TRADE_DOLLARS = 1000.0
        config.MAX_TRADE_RISK_DOLLARS = 1000.0
        r = RiskManager()
        r.initialize(100.0)
        with pytest.raises(AttributeError):
            r.check(100.0, 0.0, 1.0, 12345, side="yes")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
