"""Future-facing maker execution and toxicity guards.

Pure, side-effect-free, importable without configuration side effects. These
functions only return decisions (strings or small frozen dataclasses); they
never place orders and never touch venue/risk/sizing code paths.

Stable refusal reasons (documented, never silently allowed):
    unsupported_entry_mode      mode is not "post_only" or "arbitrage"
    no_crossvenue_certain_profit  arbitrage mode but certain profit is None
    crossvenue_profit_below_arb_buffer  profit is not None but <= arb buffer
    invalid_entry_reference_price  reference/current price not usable for spot math
    invalid_book_imbalance      book_imbalance provided but not numeric
    unsupported_side            side is not BUY/YES/NO
    queue_depth_exceeds_cap     depth above the queue cap
    unknown_timeframe           timeframe not present in expiry cutoffs
    missing_expiry_cutoff       timeframe present but cutoff is None
    entry_after_expiry_cutoff   minutes_left at or below the cutoff (hard block)
    invalid_minutes_left        minutes_left not usable
"""

from dataclasses import dataclass

POST_ONLY_DEFAULT = True
SPOT_MOVE_CANCEL_PCT = 0.0008
BOOK_IMBALANCE_FLOOR = -0.35
QUEUE_DEPTH_CAP = 500
# Expiry cutoffs in seconds before expiry, keyed by exact timeframe.
# entry_time_allowed_minutes_left converts to minutes to compare against
# the minutes-left it receives (12s = 0.2min pre-settlement buffer for 15m,
# aligned with ENTRY_WINDOW_END_MIN=14.8 elapsed → 0.2min left).
# 45s = 0.75min, 300s = 5.0min.
EXPIRY_CUTOFFS_SECONDS = {"15m": 12, "5m": 45, "1h": 300}
# Tiny float epsilon so exact-threshold boundaries cancel despite binary
# representation error (e.g. 100.0 - 99.92 = 0.07999... < 0.08).
_FLOAT_EPS = 1e-12

# Required crossvenue certain-profit cushion (cents). Profit must be strictly
# greater than this buffer before an arbitrage taker is permitted.
ARBITRAGE_BUFFER_CENTS = 1.0

# --- entry_order_side_allowed ---
ENTRY_MAKER = "maker"
ENTRY_ARBITRAGE_TAKER = "arbitrage_taker"
REFUSAL_UNKNOWN_MODE = "unsupported_entry_mode"
REFUSAL_NO_CERTAIN_PROFIT = "no_crossvenue_certain_profit"
REFUSAL_PROFIT_BELOW_BUFFER = "crossvenue_profit_below_arb_buffer"

# --- cancel_on_spot_move ---
CANCEL_NONE = "no_cancel"
CANCEL_SPOT_MOVE = "spot_move_exceeds_threshold"
CANCEL_IMBALANCE = "book_imbalance_below_floor"
CANCEL_INVALID_PRICE = "invalid_entry_reference_price"
CANCEL_INVALID_IMBALANCE = "invalid_book_imbalance"
CANCEL_UNSUPPORTED_SIDE = "unsupported_side"

# --- queue_too_deep ---
QUEUE_WITHIN_CAP = "queue_within_cap"
QUEUE_EXCEEDS_CAP = "queue_depth_exceeds_cap"

# --- entry_time_allowed_minutes_left ---
TIME_ALLOWED = "entry_before_expiry_cutoff"
TIME_BLOCKED = "entry_after_expiry_cutoff"
TIME_UNKNOWN = "unknown_timeframe"
TIME_MISSING_CUTOFF = "missing_expiry_cutoff"
TIME_INVALID_MINUTES = "invalid_minutes_left"


@dataclass(frozen=True)
class CancelDecision:
    cancel: bool
    reason: str


@dataclass(frozen=True)
class QueueDecision:
    post: bool
    reason: str


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def entry_order_side_allowed(mode="post_only", crossvenue_certain_profit_cents=None):
    """Decide the entry side/mode for the maker execution guard.

    Returns "maker" for post_only mode. Returns "arbitrage_taker" only when
    mode is "arbitrage" and crossvenue_certain_profit_cents is not None and is
    strictly greater than ARBITRAGE_BUFFER_CENTS. Every other path returns a
    documented, stable refusal reason string (never a silent allowance).

    Refusal reasons:
        unsupported_entry_mode        mode is not "post_only" or "arbitrage"
        no_crossvenue_certain_profit  arbitrage mode but profit is None
        crossvenue_profit_below_arb_buffer  profit <= arb buffer
    """
    if not isinstance(mode, str):
        return REFUSAL_UNKNOWN_MODE

    if mode == "post_only":
        return ENTRY_MAKER

    if mode == "arbitrage":
        if crossvenue_certain_profit_cents is None:
            return REFUSAL_NO_CERTAIN_PROFIT
        if not _is_number(crossvenue_certain_profit_cents):
            raise TypeError(
                "crossvenue_certain_profit_cents must be numeric or None, got %s"
                % type(crossvenue_certain_profit_cents).__name__
            )
        if float(crossvenue_certain_profit_cents) > ARBITRAGE_BUFFER_CENTS:
            return ENTRY_ARBITRAGE_TAKER
        return REFUSAL_PROFIT_BELOW_BUFFER

    return REFUSAL_UNKNOWN_MODE


def cancel_on_spot_move(
    side,
    entry_reference_price,
    current_price,
    spot_move_pct_threshold=SPOT_MOVE_CANCEL_PCT,
    book_imbalance=None,
    imbalance_floor=BOOK_IMBALANCE_FLOOR,
):
    """Decide whether a resting order should cancel on a spot move or book flip.

    A resting BUY/YES cancels when spot falls by >= threshold
    ((entry - current) / entry >= threshold) or when book imbalance flips below
    imbalance_floor (heavy adverse ask pressure). Side NO is handled explicitly
    (mirrored): it cancels when spot rises by >= threshold or when imbalance
    flips above -imbalance_floor. NO is never assumed to behave like BUY.

    Returns CancelDecision(cancel: bool, reason: str).
    """
    side_norm = str(side).upper() if isinstance(side, str) else None

    if not _is_number(entry_reference_price) or entry_reference_price <= 0.0:
        return CancelDecision(False, CANCEL_INVALID_PRICE)
    if not _is_number(current_price):
        return CancelDecision(False, CANCEL_INVALID_PRICE)

    ep = float(entry_reference_price)
    cp = float(current_price)
    thr = float(spot_move_pct_threshold)
    floor = float(imbalance_floor)

    if side_norm in ("BUY", "YES"):
        # Adverse for a resting long-YES/buy: spot falls.
        spot_move_pct = (ep - cp) / ep
        if spot_move_pct >= thr - _FLOAT_EPS:
            return CancelDecision(True, CANCEL_SPOT_MOVE)
        if book_imbalance is not None:
            if not _is_number(book_imbalance):
                return CancelDecision(False, CANCEL_INVALID_IMBALANCE)
            if float(book_imbalance) < floor:
                return CancelDecision(True, CANCEL_IMBALANCE)
        return CancelDecision(False, CANCEL_NONE)

    if side_norm == "NO":
        # Adverse for a resting long-NO: spot rises.
        spot_move_pct = (cp - ep) / ep
        if spot_move_pct >= thr - _FLOAT_EPS:
            return CancelDecision(True, CANCEL_SPOT_MOVE)
        if book_imbalance is not None:
            if not _is_number(book_imbalance):
                return CancelDecision(False, CANCEL_INVALID_IMBALANCE)
            if float(book_imbalance) > -floor:
                return CancelDecision(True, CANCEL_IMBALANCE)
        return CancelDecision(False, CANCEL_NONE)

    return CancelDecision(False, CANCEL_UNSUPPORTED_SIDE)


def queue_too_deep(top_of_book_depth_contracts, max_front_rows=QUEUE_DEPTH_CAP):
    """Decide whether joining the back of the queue is too deep.

    Refuses (post=False) oversized back-of-queue joins when depth exceeds the
    cap. Depth equal to the cap is still allowed (only exceeding is refused).

    Returns QueueDecision(post: bool, reason: str).
    """
    if not _is_number(top_of_book_depth_contracts):
        return QueueDecision(False, "invalid_queue_depth")
    depth = float(top_of_book_depth_contracts)
    cap = float(max_front_rows)
    if depth > cap:
        return QueueDecision(False, QUEUE_EXCEEDS_CAP)
    return QueueDecision(True, QUEUE_WITHIN_CAP)


def entry_time_allowed_minutes_left(
    timeframe,
    minutes_left,
    expiry_cutoffs=EXPIRY_CUTOFFS_SECONDS,
):
    """Hard-block entries after the expiry cutoff for a timeframe.

    Returns (allowed: bool, reason: str). Entries are blocked when minutes_left
    is at or below the cutoff (inside the cutoff window). Missing cutoff values
    return a documented refusal, never a silent allowance.

    Refusals:
        unknown_timeframe   timeframe not present in expiry_cutoffs
        missing_expiry_cutoff   timeframe present but cutoff is None
        invalid_minutes_left   minutes_left not usable
    """
    if not isinstance(timeframe, str):
        raise TypeError("timeframe must be a string, got %s" % type(timeframe).__name__)
    if timeframe not in expiry_cutoffs:
        return (False, TIME_UNKNOWN)
    cutoff = expiry_cutoffs[timeframe]
    if cutoff is None:
        return (False, TIME_MISSING_CUTOFF)
    if not _is_number(minutes_left):
        return (False, TIME_INVALID_MINUTES)
    ml = float(minutes_left)
    # Cutoffs are stored in seconds (EXPIRY_CUTOFFS_SECONDS); convert to
    # minutes so the comparison against minutes_left is dimensionally correct.
    cutoff_min = float(cutoff) / 60.0
    if ml <= cutoff_min:
        return (False, TIME_BLOCKED)
    return (True, TIME_ALLOWED)
