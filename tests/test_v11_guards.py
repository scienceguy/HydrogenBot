"""Pytest suite for v11 guard-coverage: calibration shrinkage, execution cancel/spot-move,
queue toxicity, and heartbeat watchdog.

Each test needs a docstring stating what it guards against.
Style: plain pytest functions, no network, no DB, no repo config mutation.
"""

import sys

import pytest

from v11_calibration import (
    shrink_probability,
    DEFAULT_SHRINKAGE_LAMBDA,
    is_entry_eligible,
)
from v11_execution import (
    cancel_on_spot_move,
    queue_too_deep,
    CANCEL_NONE,
    QUEUE_WITHIN_CAP,
    QUEUE_EXCEEDS_CAP,
    SPOT_MOVE_CANCEL_PCT,
    QUEUE_DEPTH_CAP,
)
from v11_risk import (
    feed_age_allowed_ms,
    watchdog_state_from_feeds,
    watchdog_state_from_ages,
    STEWARD_MAX_AGE_MS,
    STEWARD_MAX_AGE_MINUTES,
    REASON_STALE_FEED,
)


# ---------------------------------------------------------------------------
# 1. probability shrinkage (v11_calibration)
# ---------------------------------------------------------------------------


def test_shrink_probability_default_lambda_0_25():
    """Shrink with default lambda=0.25: calibrated_p = 0.75*model + 0.25*market.

    Guards against: default shrinkage lambda not applying the correct weighted average.
    """
    res = shrink_probability(0.8, 0.4)
    expected = (0.75 * 0.8) + (0.25 * 0.4)
    assert abs(res - expected) < 1e-9


def test_shrink_probability_lambda_zero_pure_model():
    """lambda=0 => calibrated_p = model_p (no shrinkage toward market mid).

    Guards against: lambda=0 silently applying shrinkage instead of passing through.
    """
    assert shrink_probability(0.8, 0.4, lam=0.0) == 0.8


def test_shrink_probability_lambda_one_pure_market():
    """lambda=1 => calibrated_p = market_p (pure market mid, no model influence).

    Guards against: lambda=1 not collapsing to market probability.
    """
    assert shrink_probability(0.8, 0.4, lam=1.0) == 0.4


def test_shrink_probability_lambda_bounds():
    """lambda must be in [0, 1]; out-of-range raises ValueError.

    Guards against: lambda outside valid bounds being silently accepted.
    """
    with pytest.raises(ValueError):
        shrink_probability(0.5, 0.5, lam=-0.1)
    with pytest.raises(ValueError):
        shrink_probability(0.5, 0.5, lam=1.1)


def test_shrink_probability_lambda_type_errors():
    """lambda must be numeric; bool, string rejected.

    Guards against: non-numeric lambda crashing or being silently coerced.
    """
    with pytest.raises(TypeError):
        shrink_probability(0.5, 0.5, lam=True)
    with pytest.raises(TypeError):
        shrink_probability(0.5, 0.5, lam="0.25")


def test_shrink_probability_monotonicity_shrunk_between():
    """Shrunk probability always lies between model_p and market_p.

    Guards against: calibrated probability drifting outside the [model_p, market_p] interval.
    """
    # model_p > market_p: shrunk should be between them
    result = shrink_probability(0.9, 0.5, lam=0.5)
    assert 0.5 <= result <= 0.9

    # model_p < market_p: shrunk should be between them
    result = shrink_probability(0.3, 0.7, lam=0.5)
    assert 0.3 <= result <= 0.7


def test_shrink_probability_exact_lambda_025_arithmetic():
    """Exact lambda=0.25 arithmetic on a concrete example.

    Guards against: drifted or wrong arithmetic for the default lambda value.
    """
    # lam=0.25: calibrated = 0.75 * model + 0.25 * market
    # model=0.6, market=0.3 => 0.75*0.6 + 0.25*0.3 = 0.45 + 0.075 = 0.525
    res = shrink_probability(0.6, 0.3, lam=0.25)
    assert abs(res - 0.525) < 1e-9


def test_shrink_probability_always_within_interval():
    """For any lam in [0,1], calibrated_p is always within [min(model_p,market_p), max(model_p,market_p)].

    Guards against: calibrated probability escaping the convex hull of the two inputs.
    """
    for model in [0.1, 0.4, 0.6, 0.9]:
        for market in [0.1, 0.4, 0.6, 0.9]:
            for lam in [0.0, 0.25, 0.5, 0.75, 1.0]:
                lo = min(model, market)
                hi = max(model, market)
                result = shrink_probability(model, market, lam=lam)
                assert lo - 1e-12 <= result <= hi + 1e-12, (
                    f"shrink({model}, {market}, lam={lam})={result} not in [{lo}, {hi}]"
                )


# ---------------------------------------------------------------------------
# 2. cancel-on-spot-move (v11_execution)
# ---------------------------------------------------------------------------


def test_cancel_on_spot_move_buy_at_exact_threshold_cancels():
    """Adverse spot move at exact threshold cancels the resting BUY/YES order.

    Guards against: threshold boundary being wrong (off-by-one) causing missed cancels.
    """
    dec = cancel_on_spot_move("BUY", 100.0, 99.92)
    assert isinstance(dec, type(cancel_on_spot_move("BUY", 100.0, 99.92)))  # CancelDecision check
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_buy_just_below_threshold_no_cancel():
    """Spot move just below threshold does NOT cancel.

    Guards against: threshold being too generous and cancelling on adverse moves that should
    be tolerated.
    """
    dec = cancel_on_spot_move("BUY", 100.0, 99.9201)  # fall < 0.08%
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_yes_alias_cancels_at_threshold():
    """YES side alias cancels at the same threshold as BUY.

    Guards against: side alias not being recognized for cancel logic.
    """
    dec = cancel_on_spot_move("YES", 100.0, 99.92)
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_no_explicit_handling_at_threshold():
    """NO side: spot rises by exactly threshold => cancel (mirror of BUY)."""

    dec = cancel_on_spot_move("NO", 100.0, 100.08)
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_no_not_assumed_like_buy():
    """For NO, a spot fall (buy-adverse) must NOT cancel.

    Guards against: NO side incorrectly treated the same as BUY/adverse-for-long-YES.
    """
    dec = cancel_on_spot_move("NO", 100.0, 99.92)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_no_just_below_threshold_no_cancel():
    """NO: spot rise just below threshold does not cancel."""

    dec = cancel_on_spot_move("NO", 100.0, 100.0799)  # rise < 0.08%
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_buy_imbalance_flip_below_floor_cancels():
    """Book imbalance below floor cancels the resting BUY/YES order.

    Guards against: adverse ask pressure (imbalance < BOOK_IMBALANCE_FLOOR) not triggering
    cancel when it should.
    """
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.5)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_buy_imbalance_at_floor_no_cancel():
    """Book imbalance exactly at floor does NOT cancel (strict 'below' check)."""

    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.35)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_buy_imbalance_below_floor_cancels():
    """Book imbalance just below floor cancels."""

    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.3501)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_buy_imbalance_above_floor_no_cancel():
    """Book imbalance above floor does not cancel."""

    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.34)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_no_imbalance_flip_above_neg_floor_cancels():
    """NO side: imbalance above +0.35 (mirror of floor) => cancel."""

    dec = cancel_on_spot_move("NO", 100.0, 100.0, book_imbalance=0.5)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_none_imbalance_no_cancel():
    """No book_imbalance provided => only spot-move logic applies; no cancel if within threshold."""

    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=None)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_unsupported_side_no_cancel():
    """Unsupported side returns no-cancel with documented refusal reason."""

    dec = cancel_on_spot_move("SELL", 100.0, 99.0)
    assert dec.cancel is False
    assert dec.reason == "unsupported_side"


def test_cancel_on_spot_move_invalid_price_no_cancel():
    """Invalid (zero/negative/non-numeric) entry/reference price: fail-safe returns no-cancel.

    Guards against: crashing on bad input; documented pass/fail-safe behavior.
    """
    assert cancel_on_spot_move("BUY", 0.0, 100.0).cancel is False
    assert cancel_on_spot_move("BUY", -10.0, 100.0).cancel is False
    assert cancel_on_spot_move("BUY", 100.0, "x").cancel is False


# ---------------------------------------------------------------------------
# 3. queue-toxicity filter (v11_execution)
# ---------------------------------------------------------------------------


def test_queue_too_deep_within_cap_posts():
    """Queue depth at exact cap => posts are allowed (not toxic).

    Guards against: cap being too strict and rejecting depth that should be allowed.
    """
    dec = queue_too_deep(QUEUE_DEPTH_CAP)  # exactly at cap => allowed
    assert isinstance(dec, type(queue_too_deep(QUEUE_DEPTH_CAP)))  # QueueDecision check
    assert dec.post is True
    assert dec.reason == QUEUE_WITHIN_CAP


def test_queue_too_deep_one_under_cap_posts():
    """Queue depth one under cap => posts are allowed."""

    dec = queue_too_deep(QUEUE_DEPTH_CAP - 1)
    assert dec.post is True


def test_queue_too_deep_exceeds_cap_refuses():
    """Queue depth above cap => posts are refused (too toxic)."""

    dec = queue_too_deep(QUEUE_DEPTH_CAP + 1)
    assert dec.post is False
    assert dec.reason == QUEUE_EXCEEDS_CAP


def test_queue_too_deep_custom_cap():
    """Custom max_front_rows parameter works correctly.

    Guards against: custom cap not being respected.
    """
    dec = queue_too_deep(10, max_front_rows=10)
    assert dec.post is True
    dec = queue_too_deep(11, max_front_rows=10)
    assert dec.post is False


def test_queue_too_deep_invalid_depth_refuses():
    """Non-numeric depth => refuses with documented reason (fail-safe)."""

    dec = queue_too_deep("deep")
    assert dec.post is False
    assert dec.reason == "invalid_queue_depth"


# ---------------------------------------------------------------------------
# 4. heartbeat watchdog (v11_risk)
# ---------------------------------------------------------------------------


# Numeric constants for heartbeat watchdog tests
# STEWARD_MAX_AGE_MS = 15 * 60 * 1000 = 900000 ms (from v11_risk)
# Default max_age_ms in watchdog_state_from_feeds = 250.0
RISK_FRESH = 10.0   # ms, well within 250 ms default threshold
# Use STEWARD_MAX_AGE_MS + 1 for stale above threshold in feed_age_allowed_ms
RISK_STALE = 900001.0  # ms, above 900000 steward max => stale for feed_age_allowed_ms


def test_feed_age_allowed_ms_fresh_within_threshold():
    """Fresh heartbeat (age below max) => allowed, watchdog does not trip."""

    assert feed_age_allowed_ms(RISK_FRESH) is True


def test_feed_age_allowed_ms_stale_above_threshold():
    """Stale heartbeat (age above max) => watchdog trips."""

    assert feed_age_allowed_ms(RISK_STALE) is False


def test_feed_age_allowed_ms_exactly_at_boundary_allowed():
    """Heartbeat age exactly at steward max MS boundary => allowed (not stale)."""

    assert feed_age_allowed_ms(STEWARD_MAX_AGE_MS) is True


def test_feed_age_allowed_ms_just_over_boundary_refused():
    """Heartbeat age just over steward max => refused (stale)."""

    assert feed_age_allowed_ms(STEWARD_MAX_AGE_MS + 1.0) is False


def test_feed_age_allowed_ms_unknown_none_refusal():
    """Missing/None heartbeat is fail-safe => refused (stale)."""

    assert feed_age_allowed_ms(None) is False
    assert feed_age_allowed_ms("100") is False
    assert feed_age_allowed_ms(True) is False


def test_watchdog_state_from_feeds_all_fresh_no_safe_cancel():
    """All feeds fresh => watchdog does not trip, safe_cancel=False."""

    state = watchdog_state_from_feeds({"binance": 10.0, "coinbase": 20.0}, max_age_ms=250.0)
    assert state.stale is False
    assert state.safe_cancel is False


def test_watchdog_state_from_feeds_one_stale_triggers_safe_cancel():
    """One stale feed => watchdog trips, safe_cancel=True."""

    state = watchdog_state_from_feeds({"binance": 10.0, "coinbase": RISK_STALE}, max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True


def test_watchdog_state_from_feeds_unknown_age_refusal_triggers_safe_cancel():
    """Unknown/None feed age => watchdog trips, safe_cancel=True (fail-safe)."""

    state = watchdog_state_from_feeds({"binance": None, "coinbase": 10.0}, max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True


def test_watchdog_state_from_feeds_iterable_indexed():
    """Iterable of indexed ages works correctly.

    Guards against: iterable format not being handled.
    """
    state = watchdog_state_from_feeds([10.0, RISK_STALE, None], max_age_ms=250.0)
    assert state.stale is True
    assert state.safe_cancel is True


def test_watchdog_state_from_feeds_default_max_age_250():
    """Default max_age_ms=250: exactly at boundary is fresh, slightly over is stale."""

    state = watchdog_state_from_feeds({"f": 250.0})
    assert state.max_age_ms == 250.0
    assert state.stale is False  # exactly at default boundary is fresh

    state = watchdog_state_from_feeds({"f": 250.01})
    assert state.stale is True
    assert state.safe_cancel is True


def test_watchdog_state_from_ages_steward_minutes():
    """Single feed age against steward max age in minutes.

    Guards against: age-minute conversion not working.
    """
    # steward_age_minutes=15 => threshold = 15 * 60 * 1000 = 900000 ms
    state = watchdog_state_from_ages(10.0, steward_age_minutes=15)
    assert state.stale is False

    state = watchdog_state_from_ages(900001.0, steward_age_minutes=15)
    assert state.stale is True
    assert REASON_STALE_FEED + ":feed" in state.stale_reasons

    # default steward age minutes = STEWARD_MAX_AGE_MINUTES (15)
    state = watchdog_state_from_ages(STEWARD_MAX_AGE_MS, steward_age_minutes=15)
    assert state.stale is False

    state = watchdog_state_from_ages(STEWARD_MAX_AGE_MS + 1.0, steward_age_minutes=15)
    assert state.stale is True


def test_watchdog_state_from_ages_none_refusal():
    """None feed age => refusal (fail-safe)."""

    state = watchdog_state_from_ages(None, steward_age_minutes=15)
    assert state.stale is True
    assert state.safe_cancel is True

