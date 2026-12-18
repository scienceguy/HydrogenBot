"""v11 circuit-breaker and feed/watchdog state machine.

Pure, side-effect-free, importable without configuration side effects. All
decision functions return decisions (dataclasses/bools/strings); none place
orders, touch venue/risk/sizing code paths, or call wall-clock time. Timestamps
are monotonic-safe and only used for the loss-streak pause clock.

Stable reason strings:
    normal                  drawdown above the -3% half-size threshold
    half_size               drawdown at/below -3%, above -6%
    arbitrage_only          drawdown at/below -6%, above -10%
    hard_halt               drawdown at/below -10%
    stale_feed              a feed age exceeds its max age
    unknown_feed_age        a feed age is None / non-numeric / negative (refused)
"""

from dataclasses import dataclass, replace
import time

STEWARD_MAX_AGE_MINUTES = 15
STEWARD_MAX_AGE_MS = STEWARD_MAX_AGE_MINUTES * 60 * 1000  # 900000 ms
LOSS_STREAK_PAUSE_MINUTES = 15
LOSS_STREAK_PAUSE_MS = LOSS_STREAK_PAUSE_MINUTES * 60 * 1000

DRAWDOWN_HALF_SIZE_PCT = -3.0
DRAWDOWN_ARBITRAGE_ONLY_PCT = -6.0
DRAWDOWN_HARD_HALT_PCT = -10.0

REASON_NORMAL = "normal"
REASON_HALF_SIZE = "half_size"
REASON_ARBITRAGE_ONLY = "arbitrage_only"
REASON_HARD_HALT = "hard_halt"
REASON_STALE_FEED = "stale_feed"
REASON_UNKNOWN_FEED_AGE = "unknown_feed_age"


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _monotonic_ms():
    return time.monotonic() * 1000.0


@dataclass(frozen=True)
class RiskAction:
    size_multiplier: float
    allow_directional: bool
    arbitrage_only: bool
    halt: bool
    reason: str


@dataclass(frozen=True)
class V11RiskState:
    equity_start_day: float = 0.0
    equity_current: float = 0.0
    consecutive_losses: int = 0
    halted_reason: str = None
    loss_streak_pause_until: float = None
    tier: str = "normal"


@dataclass(frozen=True)
class FeedWatchdogState:
    stale: bool
    safe_cancel: bool
    stale_reasons: tuple
    max_age_ms: float


def risk_action_from_drawdown_pct(drawdown_pct):
    """Return the RiskAction for a drawdown percentage.

    Boundaries belong to the stronger protection: exactly -3% is half-size,
    exactly -6% is arbitrage-only, exactly -10% is a hard halt. Size multiplier
    is 1.0 (normal), 0.5 (half-size and arbitrage-only), 0.0 (hard halt).
    Arbitrage-only keeps full arbitrage size but disables directional trading.
    """
    if not _is_number(drawdown_pct):
        raise TypeError("drawdown_pct must be numeric, got %s" % type(drawdown_pct).__name__)
    dd = float(drawdown_pct)

    if dd <= DRAWDOWN_HARD_HALT_PCT:
        return RiskAction(0.0, False, False, True, REASON_HARD_HALT)
    if dd <= DRAWDOWN_ARBITRAGE_ONLY_PCT:
        return RiskAction(0.5, False, True, False, REASON_ARBITRAGE_ONLY)
    if dd <= DRAWDOWN_HALF_SIZE_PCT:
        return RiskAction(0.5, True, False, False, REASON_HALF_SIZE)
    return RiskAction(1.0, True, False, False, REASON_NORMAL)


def update_after_trade(state, pnl_dollars, won, now_ms=None):
    """Return a new V11RiskState after a trade; never mutates `state`.

    A winning trade resets the loss streak and clears the pause. A losing
    trade increments the streak; three consecutive losses sets a 15-minute
    pause (refreshed on each further loss while the streak is >= 3).
    """
    if not isinstance(state, V11RiskState):
        raise TypeError("state must be a V11RiskState")
    if not _is_number(pnl_dollars):
        raise TypeError("pnl_dollars must be numeric, got %s" % type(pnl_dollars).__name__)
    if not isinstance(won, bool):
        raise TypeError("won must be a bool, got %s" % type(won).__name__)

    pnl = float(pnl_dollars)
    new_equity = state.equity_current + pnl

    if won:
        consecutive_losses = 0
        pause_until = None
    else:
        consecutive_losses = state.consecutive_losses + 1
        if consecutive_losses >= 3:
            clock = now_ms if now_ms is not None else _monotonic_ms()
            pause_until = clock + LOSS_STREAK_PAUSE_MS
        else:
            pause_until = state.loss_streak_pause_until

    return replace(
        state,
        equity_current=new_equity,
        consecutive_losses=consecutive_losses,
        loss_streak_pause_until=pause_until,
    )


def feed_age_allowed_ms(age_ms):
    """True if age_ms is a known, non-negative age within the steward max age.

    Unknown/None/non-numeric/negative ages are refused (False).
    """
    if not _is_number(age_ms):
        return False
    if age_ms < 0:
        return False
    return age_ms <= STEWARD_MAX_AGE_MS


def watchdog_state_from_feeds(feed_ages_ms, max_age_ms=250.0):
    """Assess feed freshness.

    feed_ages_ms: dict {feed_name: age_ms} or an iterable of ages (indexed).
    max_age_ms: per-feed staleness threshold in ms (default 250).

    Returns FeedWatchdogState(stale, safe_cancel, stale_reasons, max_age_ms).
    safe_cancel is True when any feed is stale or unknown (cancel resting
    orders because prices cannot be trusted).
    """
    if isinstance(feed_ages_ms, dict):
        items = list(feed_ages_ms.items())
    else:
        items = [(str(i), age) for i, age in enumerate(feed_ages_ms)]

    reasons = []
    stale = False
    for name, age in items:
        if not _is_number(age) or age < 0:
            reasons.append("%s:%s" % (REASON_UNKNOWN_FEED_AGE, name))
            stale = True
        elif age > float(max_age_ms):
            reasons.append("%s:%s" % (REASON_STALE_FEED, name))
            stale = True

    return FeedWatchdogState(
        stale=stale,
        safe_cancel=stale,
        stale_reasons=tuple(reasons),
        max_age_ms=float(max_age_ms),
    )


def watchdog_state_from_ages(feed_age_ms, steward_age_minutes=STEWARD_MAX_AGE_MINUTES):
    """Assess a single feed age against the steward max age (minutes).

    Convenience wrapper around watchdog_state_from_feeds using the steward
    threshold converted to milliseconds.
    """
    threshold_ms = float(steward_age_minutes) * 60.0 * 1000.0
    return watchdog_state_from_feeds({"feed": feed_age_ms}, max_age_ms=threshold_ms)
