import pytest

import v11_execution
from v11_execution import (
    ARBITRAGE_BUFFER_CENTS,
    BOOK_IMBALANCE_FLOOR,
    EXPIRY_CUTOFFS_SECONDS,
    POST_ONLY_DEFAULT,
    QUEUE_DEPTH_CAP,
    SPOT_MOVE_CANCEL_PCT,
    CancelDecision,
    QueueDecision,
    cancel_on_spot_move,
    entry_order_side_allowed,
    entry_time_allowed_minutes_left,
    queue_too_deep,
)


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------


def test_constants():
    assert POST_ONLY_DEFAULT is True
    assert SPOT_MOVE_CANCEL_PCT == 0.0008
    assert BOOK_IMBALANCE_FLOOR == -0.35
    assert QUEUE_DEPTH_CAP == 500
    assert ARBITRAGE_BUFFER_CENTS == 1.0
    assert EXPIRY_CUTOFFS_SECONDS == {"15m": 12, "5m": 45, "1h": 300}


# ---------------------------------------------------------------------------
# entry_order_side_allowed
# ---------------------------------------------------------------------------


def test_entry_order_side_allowed_default_post_only_maker():
    assert entry_order_side_allowed() == "maker"
    assert entry_order_side_allowed(mode="post_only") == "maker"


def test_entry_order_side_allowed_arbitrage_only_on_certain_profit():
    # No certain profit => refusal, not an arbitrage_taker.
    assert entry_order_side_allowed(mode="arbitrage", crossvenue_certain_profit_cents=None) == (
        "no_crossvenue_certain_profit"
    )
    # Profit at/below buffer => refusal.
    assert entry_order_side_allowed(
        mode="arbitrage", crossvenue_certain_profit_cents=1.0
    ) == "crossvenue_profit_below_arb_buffer"
    assert entry_order_side_allowed(
        mode="arbitrage", crossvenue_certain_profit_cents=0.5
    ) == "crossvenue_profit_below_arb_buffer"
    # Profit strictly above buffer => arbitrage_taker (deterministic).
    assert entry_order_side_allowed(
        mode="arbitrage", crossvenue_certain_profit_cents=1.0000001
    ) == "arbitrage_taker"
    assert entry_order_side_allowed(mode="arbitrage", crossvenue_certain_profit_cents=5.0) == (
        "arbitrage_taker"
    )


def test_entry_order_side_allowed_unknown_mode_refusal():
    assert entry_order_side_allowed(mode="taker") == "unsupported_entry_mode"
    assert entry_order_side_allowed(mode="") == "unsupported_entry_mode"
    assert entry_order_side_allowed(mode=None) == "unsupported_entry_mode"  # type: ignore[arg-type]


def test_entry_order_side_allowed_invalid_types_raise():
    # Non-string mode is an unsupported mode => stable refusal, not a crash.
    assert entry_order_side_allowed(mode=123) == "unsupported_entry_mode"  # type: ignore[arg-type]
    # Non-numeric, non-None profit is invalid input.
    with pytest.raises(TypeError):
        entry_order_side_allowed(mode="arbitrage", crossvenue_certain_profit_cents="5")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        entry_order_side_allowed(mode="arbitrage", crossvenue_certain_profit_cents=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# cancel_on_spot_move
# ---------------------------------------------------------------------------


def test_cancel_on_spot_move_buy_at_exact_threshold_cancels():
    # Reference 100, current 99.92 => fall of 0.08% == threshold 0.0008 exactly.
    dec = cancel_on_spot_move("BUY", 100.0, 99.92)
    assert isinstance(dec, CancelDecision)
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_buy_just_below_threshold_no_cancel():
    dec = cancel_on_spot_move("BUY", 100.0, 99.9201)  # fall < 0.08%
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_yes_alias_cancels_at_threshold():
    dec = cancel_on_spot_move("YES", 100.0, 99.92)
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_no_explicit_handling_at_threshold():
    # NO: spot rises by exactly threshold => cancel.
    dec = cancel_on_spot_move("NO", 100.0, 100.08)
    assert dec.cancel is True
    assert dec.reason == "spot_move_exceeds_threshold"


def test_cancel_on_spot_move_no_not_assumed_like_buy():
    # For NO, a spot fall (buy-adverse) must NOT cancel.
    dec = cancel_on_spot_move("NO", 100.0, 99.92)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_no_just_below_threshold_no_cancel():
    dec = cancel_on_spot_move("NO", 100.0, 100.0799)  # rise < 0.08%
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_buy_imbalance_flip_below_floor_cancels():
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.5)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_buy_imbalance_at_floor_no_cancel():
    # "below floor" is strict; exactly at the floor does not cancel.
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.35)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_buy_imbalance_below_floor_cancels():
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.3501)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_buy_imbalance_above_floor_no_cancel():
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=-0.34)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_no_imbalance_flip_above_neg_floor_cancels():
    # NO: imbalance above +0.35 (mirror of floor) => cancel.
    dec = cancel_on_spot_move("NO", 100.0, 100.0, book_imbalance=0.5)
    assert dec.cancel is True
    assert dec.reason == "book_imbalance_below_floor"


def test_cancel_on_spot_move_none_imbalance_no_cancel():
    dec = cancel_on_spot_move("BUY", 100.0, 100.0, book_imbalance=None)
    assert dec.cancel is False
    assert dec.reason == "no_cancel"


def test_cancel_on_spot_move_unsupported_side_no_cancel():
    dec = cancel_on_spot_move("SELL", 100.0, 99.0)
    assert dec.cancel is False
    assert dec.reason == "unsupported_side"


def test_cancel_on_spot_move_invalid_price_no_cancel():
    assert cancel_on_spot_move("BUY", 0.0, 100.0).cancel is False
    assert cancel_on_spot_move("BUY", -10.0, 100.0).cancel is False
    assert cancel_on_spot_move("BUY", 100.0, "x").cancel is False


# ---------------------------------------------------------------------------
# queue_too_deep
# ---------------------------------------------------------------------------


def test_queue_too_deep_within_cap_posts():
    dec = queue_too_deep(QUEUE_DEPTH_CAP)  # exactly at cap => allowed
    assert isinstance(dec, QueueDecision)
    assert dec.post is True
    assert dec.reason == "queue_within_cap"

    dec = queue_too_deep(QUEUE_DEPTH_CAP - 1)
    assert dec.post is True


def test_queue_too_deep_exceeds_cap_refuses():
    dec = queue_too_deep(QUEUE_DEPTH_CAP + 1)
    assert dec.post is False
    assert dec.reason == "queue_depth_exceeds_cap"


def test_queue_too_deep_custom_cap():
    dec = queue_too_deep(10, max_front_rows=10)
    assert dec.post is True
    dec = queue_too_deep(11, max_front_rows=10)
    assert dec.post is False


def test_queue_too_deep_invalid_depth_refuses():
    dec = queue_too_deep("deep")
    assert dec.post is False
    assert dec.reason == "invalid_queue_depth"


# ---------------------------------------------------------------------------
# entry_time_allowed_minutes_left
# ---------------------------------------------------------------------------


def test_entry_time_allowed_each_timeframe():
    # 15m cutoff 12s = 0.2 min (aligned with ENTRY_WINDOW_END_MIN=14.8 elapsed -> 0.2 min left): above => allowed, at/below => blocked.
    assert entry_time_allowed_minutes_left("15m", 0.21) == (True, "entry_before_expiry_cutoff")
    assert entry_time_allowed_minutes_left("15m", 0.2) == (False, "entry_after_expiry_cutoff")
    assert entry_time_allowed_minutes_left("15m", 0.19) == (False, "entry_after_expiry_cutoff")

    # 5m cutoff 45s = 0.75 min.
    assert entry_time_allowed_minutes_left("5m", 0.76) == (True, "entry_before_expiry_cutoff")
    assert entry_time_allowed_minutes_left("5m", 0.75) == (False, "entry_after_expiry_cutoff")
    assert entry_time_allowed_minutes_left("5m", 0.74) == (False, "entry_after_expiry_cutoff")

    # 1h cutoff 300s = 5.0 min.
    assert entry_time_allowed_minutes_left("1h", 5.01) == (True, "entry_before_expiry_cutoff")
    assert entry_time_allowed_minutes_left("1h", 5.0) == (False, "entry_after_expiry_cutoff")
    assert entry_time_allowed_minutes_left("1h", 4.99) == (False, "entry_after_expiry_cutoff")


def test_entry_time_allowed_unknown_timeframe_refusal():
    assert entry_time_allowed_minutes_left("30m", 1000) == (False, "unknown_timeframe")
    assert entry_time_allowed_minutes_left("1d", 1000) == (False, "unknown_timeframe")


def test_entry_time_allowed_missing_cutoff_refusal_not_silent_allowance():
    cutoffs = {"15m": 120, "5m": None, "1h": 300}
    assert entry_time_allowed_minutes_left("5m", 1000, expiry_cutoffs=cutoffs) == (
        False,
        "missing_expiry_cutoff",
    )


def test_entry_time_allowed_invalid_minutes_refusal():
    assert entry_time_allowed_minutes_left("15m", "lots") == (False, "invalid_minutes_left")
    assert entry_time_allowed_minutes_left("15m", None) == (False, "invalid_minutes_left")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# mutation verification
# ---------------------------------------------------------------------------


def test_mutation_remove_no_side_handling():
    # Remove NO-side handling (NO falls to unsupported_side, no cancel), then
    # show the NO-threshold assertion fails; restore afterwards.
    orig = v11_execution.cancel_on_spot_move

    def broken(side, entry_reference_price, current_price, **kwargs):
        side_norm = str(side).upper() if isinstance(side, str) else None
        if side_norm in ("BUY", "YES"):
            return orig(side, entry_reference_price, current_price, **kwargs)
        # NO handling removed: never cancel, treat as unsupported.
        return CancelDecision(False, "unsupported_side")

    v11_execution.cancel_on_spot_move = broken
    try:
        with pytest.raises(AssertionError):
            dec = v11_execution.cancel_on_spot_move("NO", 100.0, 100.08)
            assert dec.cancel is True, "mutation: NO at threshold should cancel"
    finally:
        v11_execution.cancel_on_spot_move = orig

    # Restored: NO threshold test passes again (module attr back to original).
    test_cancel_on_spot_move_no_explicit_handling_at_threshold()


def test_mutation_remove_queue_cap():
    # Remove the cap enforcement (always post), then show the cap-refusal
    # assertion fails; restore afterwards.
    orig = v11_execution.queue_too_deep
    v11_execution.queue_too_deep = (
        lambda depth, max_front_rows=QUEUE_DEPTH_CAP: QueueDecision(True, "queue_within_cap")
    )
    try:
        with pytest.raises(AssertionError):
            dec = v11_execution.queue_too_deep(QUEUE_DEPTH_CAP + 1)
            assert dec.post is False, "mutation: over-cap depth should refuse"
    finally:
        v11_execution.queue_too_deep = orig

    # Restored: cap-refusal test passes again.
    test_queue_too_deep_exceeds_cap_refuses()
