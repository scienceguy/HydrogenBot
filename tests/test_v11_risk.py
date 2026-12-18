import sys
import time

import pytest
from v11_risk import (
    DRAWDOWN_ARBITRAGE_ONLY_PCT,
    DRAWDOWN_HALF_SIZE_PCT,
    DRAWDOWN_HARD_HALT_PCT,
    LOSS_STREAK_PAUSE_MS,
    LOSS_STREAK_PAUSE_MINUTES,
    REASON_ARBITRAGE_ONLY,
    REASON_HALF_SIZE,
    REASON_HARD_HALT,
    REASON_NORMAL,
    REASON_STALE_FEED,
    REASON_UNKNOWN_FEED_AGE,
    STEWARD_MAX_AGE_MS,
    STEWARD_MAX_AGE_MINUTES,
    FeedWatchdogState,
    RiskAction,
    V11RiskState,
    feed_age_allowed_ms,
    risk_action_from_drawdown_pct,
    update_after_trade,
    watchdog_state_from_ages,
    watchdog_state_from_feeds,
)

FRESH = 10.0  # ms, well within any threshold
STALE = 500.0  # ms, above the 250 ms watchdog default


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------


def test_constants():
    assert STEWARD_MAX_AGE_MINUTES == 15
    assert STEWARD_MAX_AGE_MS == 15 * 60 * 1000
    assert LOSS_STREAK_PAUSE_MINUTES == 15
    assert LOSS_STREAK_PAUSE_MS == 15 * 60 * 1000
    assert DRAWDOWN_HALF_SIZE_PCT == -3.0
    assert DRAWDOWN_ARBITRAGE_ONLY_PCT == -6.0
    assert DRAWDOWN_HARD_HALT_PCT == -10.0


def test_dataclasses_frozen_and_defaults():
    s = V11RiskState()
    assert s.equity_start_day == 0.0
    assert s.equity_current == 0.0
    assert s.consecutive_losses == 0
    assert s.halted_reason is None
    assert s.loss_streak_pause_until is None
    assert s.tier == "normal"
    with pytest.raises(Exception):
        s.equity_current = 1.0  # frozen

    ra = RiskAction(1.0, True, False, False, "normal")
    assert ra.size_multiplier == 1.0
    with pytest.raises(Exception):
        ra.halt = True  # frozen

    fws = FeedWatchdogState(False, False, (), 250.0)
    assert fws.max_age_ms == 250.0


# ---------------------------------------------------------------------------
# risk_action_from_drawdown_pct : exact boundaries
# ---------------------------------------------------------------------------


def test_drawdown_normal_above_minus_three():
    assert risk_action_from_drawdown_pct(0.0) == RiskAction(1.0, True, False, False, REASON_NORMAL)
    assert risk_action_from_drawdown_pct(-2.9) == RiskAction(1.0, True, False, False, REASON_NORMAL)
    assert risk_action_from_drawdown_pct(-2.999) == RiskAction(1.0, True, False, False, REASON_NORMAL)


def test_drawdown_half_size_at_minus_three_boundary_belongs_to_stronger():
    # exactly -3.0 is half-size (stronger protection)
    ra = risk_action_from_drawdown_pct(-3.0)
    assert ra == RiskAction(0.5, True, False, False, REASON_HALF_SIZE)
    assert ra.size_multiplier == 0.5
    assert ra.allow_directional is True
    assert ra.arbitrage_only is False
    assert ra.halt is False
    assert ra.reason == REASON_HALF_SIZE

    # just above -3.0 is normal; just below is half-size
    assert risk_action_from_drawdown_pct(-2.999999).reason == REASON_NORMAL
    assert risk_action_from_drawdown_pct(-3.000001).reason == REASON_HALF_SIZE


def test_drawdown_arbitrage_only_at_minus_six_boundary_belongs_to_stronger():
    # exactly -6.0 is arbitrage-only (stronger than half-size)
    ra = risk_action_from_drawdown_pct(-6.0)
    assert ra == RiskAction(0.5, False, True, False, REASON_ARBITRAGE_ONLY)
    assert ra.size_multiplier == 0.5
    assert ra.allow_directional is False
    assert ra.arbitrage_only is True
    assert ra.halt is False
    assert ra.reason == REASON_ARBITRAGE_ONLY

    assert risk_action_from_drawdown_pct(-5.999999).reason == REASON_HALF_SIZE
    assert risk_action_from_drawdown_pct(-6.000001).reason == REASON_ARBITRAGE_ONLY


def test_drawdown_hard_halt_at_minus_ten_boundary_belongs_to_stronger():
    # exactly -10.0 is hard halt (stronger than arbitrage-only)
    ra = risk_action_from_drawdown_pct(-10.0)
    assert ra == RiskAction(0.0, False, False, True, REASON_HARD_HALT)
    assert ra.size_multiplier == 0.0
    assert ra.allow_directional is False
    assert ra.arbitrage_only is False
    assert ra.halt is True
    assert ra.reason == REASON_HARD_HALT

    assert risk_action_from_drawdown_pct(-9.999999).reason == REASON_ARBITRAGE_ONLY
    assert risk_action_from_drawdown_pct(-10.000001).reason == REASON_HARD_HALT


def test_drawdown_deeper_than_minus_ten_stays_hard_halt():
    assert risk_action_from_drawdown_pct(-20.0).reason == REASON_HARD_HALT
    assert risk_action_from_drawdown_pct(-100.0).halt is True


def test_drawdown_invalid_input_refused():
    with pytest.raises(TypeError):
        risk_action_from_drawdown_pct(None)
    with pytest.raises(TypeError):
        risk_action_from_drawdown_pct("5")
    with pytest.raises(TypeError):
        risk_action_from_drawdown_pct(True)


# ---------------------------------------------------------------------------
# update_after_trade : streak, pause, immutability
# ---------------------------------------------------------------------------


def test_update_after_trade_win_resets_streak_and_clears_pause():
    paused = V11RiskState(
        equity_current=1000.0,
        consecutive_losses=3,
        loss_streak_pause_until=1_000_000.0,
        tier="normal",
    )
    s = update_after_trade(paused, 10.0, True, now_ms=500.0)
    assert s is not paused
    assert s.consecutive_losses == 0
    assert s.loss_streak_pause_until is None
    assert s.equity_current == 1010.0
    # input untouched
    assert paused.consecutive_losses == 3
    assert paused.loss_streak_pause_until == 1_000_000.0
    assert paused.equity_current == 1000.0


def test_update_after_trade_loss_increments_streak():
    s = V11RiskState(equity_current=1000.0, consecutive_losses=0, tier="normal")
    s1 = update_after_trade(s, -5.0, False, now_ms=100.0)
    assert s1.consecutive_losses == 1
    assert s1.loss_streak_pause_until is None  # not yet 3
    assert s1.equity_current == 995.0
    assert s.consecutive_losses == 0  # input untouched

    s2 = update_after_trade(s1, -5.0, False, now_ms=200.0)
    assert s2.consecutive_losses == 2
    assert s2.loss_streak_pause_until is None


def test_update_after_trade_third_loss_sets_15m_pause():
    s = V11RiskState(equity_current=1000.0, consecutive_losses=0, tier="normal")
    s1 = update_after_trade(s, -1.0, False, now_ms=100.0)
    s2 = update_after_trade(s1, -1.0, False, now_ms=200.0)
    s3 = update_after_trade(s2, -1.0, False, now_ms=300.0)
    assert s3.consecutive_losses == 3
    assert s3.loss_streak_pause_until == 300.0 + LOSS_STREAK_PAUSE_MS
    assert s3.equity_current == 997.0


def test_update_after_trade_pause_refreshes_on_further_losses():
    s = V11RiskState(equity_current=1000.0, consecutive_losses=3, loss_streak_pause_until=100.0, tier="normal")
    s2 = update_after_trade(s, -1.0, False, now_ms=1000.0)
    assert s2.consecutive_losses == 4
    assert s2.loss_streak_pause_until == 1000.0 + LOSS_STREAK_PAUSE_MS  # refreshed


def test_update_after_trade_win_after_pause_clears_pause():
    s = V11RiskState(
        equity_current=1000.0,
        consecutive_losses=3,
        loss_streak_pause_until=1_000_000.0,
        tier="normal",
    )
    s2 = update_after_trade(s, 10.0, True, now_ms=500.0)
    assert s2.consecutive_losses == 0
    assert s2.loss_streak_pause_until is None
    assert s2.equity_current == 1010.0


def test_update_after_trade_preserves_equity_start_day_and_tier_and_halted_reason():
    s = V11RiskState(
        equity_start_day=500.0,
        equity_current=1000.0,
        halted_reason="hard_halt",
        tier="halt",
    )
    s2 = update_after_trade(s, -1.0, False, now_ms=10.0)
    assert s2.equity_start_day == 500.0
    assert s2.halted_reason == "hard_halt"
    assert s2.tier == "halt"


def test_update_after_trade_invalid_inputs_refused():
    s = V11RiskState()
    with pytest.raises(TypeError):
        update_after_trade(s, "5", True)
    with pytest.raises(TypeError):
        update_after_trade(s, 1.0, "yes")
    with pytest.raises(TypeError):
        update_after_trade("notstate", 1.0, True)
    with pytest.raises(TypeError):
        update_after_trade(s, None, True)


# ---------------------------------------------------------------------------
# feed_age_allowed_ms : steward 15-minute max, unknown/None refusal
# ---------------------------------------------------------------------------


def test_feed_age_allowed_ms_steward_threshold():
    assert feed_age_allowed_ms(0.0) is True
    assert feed_age_allowed_ms(FRESH) is True
    assert feed_age_allowed_ms(STEWARD_MAX_AGE_MS) is True  # exactly at boundary allowed
    assert feed_age_allowed_ms(STEWARD_MAX_AGE_MS + 1.0) is False


def test_feed_age_allowed_ms_refuses_unknown_none():
    assert feed_age_allowed_ms(None) is False
    assert feed_age_allowed_ms("100") is False
    assert feed_age_allowed_ms(True) is False
    assert feed_age_allowed_ms([100]) is False
    assert feed_age_allowed_ms(-1.0) is False


# ---------------------------------------------------------------------------
# watchdog_state_from_feeds : stale reasons and safe-cancel
# ---------------------------------------------------------------------------


def test_watchdog_all_fresh_no_safe_cancel():
    state = watchdog_state_from_feeds({"binance": 10.0, "coinbase": 20.0}, max_age_ms=250.0)
    assert state.stale is False
    assert state.safe_cancel is False
    assert state.stale_reasons == ()
    assert state.max_age_ms == 250.0


def test_watchdog_one_stale_feed_triggers_safe_cancel():
    state = watchdog_state_from_feeds({"binance": 10.0, "coinbase": STALE}, max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True
    assert REASON_STALE_FEED + ":coinbase" in state.stale_reasons
    assert all("binance" not in r for r in state.stale_reasons)


def test_watchdog_unknown_age_refusal_triggers_safe_cancel():
    state = watchdog_state_from_feeds({"binance": None, "coinbase": 10.0}, max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True
    assert REASON_UNKNOWN_FEED_AGE + ":binance" in state.stale_reasons


def test_watchdog_iterable_of_ages_indexed():
    state = watchdog_state_from_feeds([10.0, STALE, None], max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True
    assert REASON_STALE_FEED + ":1" in state.stale_reasons
    assert REASON_UNKNOWN_FEED_AGE + ":2" in state.stale_reasons


def test_watchdog_default_max_age_ms_250():
    state = watchdog_state_from_feeds({"f": 250.0})
    assert state.max_age_ms == 250.0
    assert state.stale is False  # exactly at default boundary is fresh

    state = watchdog_state_from_feeds({"f": 250.01})
    assert state.stale is True
    assert state.safe_cancel is True


# ---------------------------------------------------------------------------
# watchdog_state_from_ages : single feed vs steward age minutes
# ---------------------------------------------------------------------------


def test_watchdog_state_from_ages_steward_minutes():
    state = watchdog_state_from_ages(FRESH, steward_age_minutes=15)
    assert state.max_age_ms == STEWARD_MAX_AGE_MS
    assert state.stale is False
    assert state.safe_cancel is False

    state = watchdog_state_from_ages(STEWARD_MAX_AGE_MS + 1.0, steward_age_minutes=15)
    assert state.stale is True
    assert state.safe_cancel is True
    assert REASON_STALE_FEED + ":feed" in state.stale_reasons

    # default steward age minutes = STEWARD_MAX_AGE_MINUTES
    state = watchdog_state_from_ages(STEWARD_MAX_AGE_MS)
    assert state.stale is False
    state = watchdog_state_from_ages(STEWARD_MAX_AGE_MS + 1.0)
    assert state.stale is True


def test_watchdog_state_from_ages_none_refusal():
    state = watchdog_state_from_ages(None, steward_age_minutes=15)
    assert state.stale is True
    assert state.safe_cancel is True
    assert REASON_UNKNOWN_FEED_AGE + ":feed" in state.stale_reasons


# ---------------------------------------------------------------------------
# mutation verification : change behaviour, assertion fails, restore
# ---------------------------------------------------------------------------


def test_mutation_change_minus_three_boundary_then_restore():
    """Change the -3% boundary so -3.0 is treated as normal (weaker), confirm
    the exact-boundary test fails, then restore and confirm it passes."""
    import v11_risk

    orig = v11_risk.risk_action_from_drawdown_pct

    def broken(drawdown_pct):
        # weaker: -3.0 falls through to normal instead of half-size
        if not v11_risk._is_number(drawdown_pct):
            raise TypeError("drawdown_pct must be numeric")
        dd = float(drawdown_pct)
        if dd <= v11_risk.DRAWDOWN_HARD_HALT_PCT:
            return RiskAction(0.0, False, False, True, REASON_HARD_HALT)
        if dd <= v11_risk.DRAWDOWN_ARBITRAGE_ONLY_PCT:
            return RiskAction(0.5, False, True, False, REASON_ARBITRAGE_ONLY)
        if dd < v11_risk.DRAWDOWN_HALF_SIZE_PCT:  # <- changed: strict <, so -3.0 is normal
            return RiskAction(0.5, True, False, False, REASON_HALF_SIZE)
        return RiskAction(1.0, True, False, False, REASON_NORMAL)

    v11_risk.risk_action_from_drawdown_pct = broken
    try:
        with pytest.raises(AssertionError):
            ra = v11_risk.risk_action_from_drawdown_pct(-3.0)
            assert ra.reason == REASON_HALF_SIZE, "boundary -3.0 must be half-size"
    finally:
        v11_risk.risk_action_from_drawdown_pct = orig

    # restored: boundary test passes again
    assert v11_risk.risk_action_from_drawdown_pct(-3.0).reason == REASON_HALF_SIZE


def test_mutation_remove_stale_feed_check_then_restore():
    """Remove the stale-feed (> max_age_ms) check from the watchdog, confirm
    the stale-feed safe-cancel test fails, then restore and confirm it passes."""
    import v11_risk

    orig = v11_risk.watchdog_state_from_feeds

    def broken(feed_ages_ms, max_age_ms=250.0):
        # stale-feed check removed: only unknown ages count as stale
        if isinstance(feed_ages_ms, dict):
            items = list(feed_ages_ms.items())
        else:
            items = [(str(i), age) for i, age in enumerate(feed_ages_ms)]
        reasons = []
        stale = False
        for name, age in items:
            if not v11_risk._is_number(age) or age < 0:
                reasons.append("%s:%s" % (REASON_UNKNOWN_FEED_AGE, name))
                stale = True
        return FeedWatchdogState(stale=stale, safe_cancel=stale, stale_reasons=tuple(reasons), max_age_ms=float(max_age_ms))

    v11_risk.watchdog_state_from_feeds = broken
    try:
        with pytest.raises(AssertionError):
            state = v11_risk.watchdog_state_from_feeds({"binance": STALE}, max_age_ms=250.0)
            assert state.safe_cancel is True, "stale feed must trigger safe cancel"
    finally:
        v11_risk.watchdog_state_from_feeds = orig

    # restored: stale feed triggers safe cancel again
    state = v11_risk.watchdog_state_from_feeds({"binance": STALE}, max_age_ms=250.0)
    assert state.safe_cancel is True
    assert REASON_STALE_FEED + ":binance" in state.stale_reasons


# ---------------------------------------------------------------------------
# no time.time in pure decision functions (static check via source)
# ---------------------------------------------------------------------------


def test_module_does_not_call_time_time_in_decision_functions():
    source = sys.modules["v11_risk"].__file__
    with open(source, "r") as fh:
        text = fh.read()
    # time.time() must not appear; only time.monotonic() (in the non-pure clock default)
    assert "time.time()" not in text
    assert "time.monotonic()" in text
