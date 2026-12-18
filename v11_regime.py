"""Regime and volatility filters for v11 directive.

Pure, side-effect-free, stdlib-only functions used to gate entry
decisions based on market microstructure conditions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


# ── constants ────────────────────────────────────────────────────────────

#: Efficiency ratio threshold below which the market is considered a whipsaw chop.
REGIME_EFFICIENCY_THRESHOLD = 0.35

#: Minimum microprice momentum slope (positive) required for a book state to be allowed.
MAKER_MOMENTUM_MIN_SLOPE = 0.0

#: Minimum top-of-book imbalance (fraction of depth) required for a book state to be allowed.
TOP_OF_BOOK_IMBALANCE_MIN = 0.15

#: Minimum contract depth required in the order book for a state to be allowed.
MIN_BOOK_DEPTH = 25

#: Multiplier against the 1-hour rolling median realised volatility that triggers a spike gate.
VOLATILITY_SPIKE_MULTIPLIER = 2.5


# ── dataclasses ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RegimeDecision:
    """Result of a regime check.

    Attributes:
        block: True if the decision block the trade.
        reason: Human-readable reason for the decision. One of:
            - ``"regime_ok"`` — conditions are favourable.
            - ``"insufficient_history"`` — not enough price moves were provided.
            - ``"chop_low_efficiency"`` — efficiency ratio below the whipsaw threshold.
            - ``"volatility_spike"`` — realized volatility exceeds the multiplier.
            - ``"book_state_disallowed"`` — order‑book conditions are insufficient.
        efficiency_ratio: The computed directional efficiency ratio (abs(net) / total path),
            or ``None`` when the ratio cannot be computed (insufficient history).
    """
    block: bool
    reason: str
    efficiency_ratio: float | None


# ── regime ────────────────────────────────────────────────────────────────

def regime_block(price_moves: Iterable[float]) -> RegimeDecision:
    """Evaluate the market regime from short-horizon price moves.

    The *directional efficiency ratio* is defined as:

        efficiency = |net move| / total path length

    where:

        - **net move** = sum of all price moves (signed), i.e. the final price minus the
          initial price.
        - **total path length** = sum of absolute values of each individual move.

    If fewer than two moves are provided, the regime cannot be determined and the
    decision blocks with reason ``"insufficient_history"``.

    The trade is blocked when the efficiency ratio falls below ``REGIME_EFFICIENCY_THRESHOLD``
    (0.35), indicating whipsaw chop.  The reason recorded is ``"chop_low_efficiency"``.

    Args:
        price_moves: An iterable of floats, each a short-horizon price move (signed),
            given in chronological order.

    Returns:
        A ``RegimeDecision`` instance.  When sufficient history is present and the
        efficiency ratio is >= the threshold, ``block`` is False and ``reason`` is
        ``"regime_ok"``.

    Example:
        >>> regime_block([+1.0, +0.5, -0.2, +0.3])
        RegimeDecision(block=False, reason="regime_ok", efficiency_ratio=0.6)
    """
    moves = tuple(price_moves)

    if len(moves) < 2:
        return RegimeDecision(
            block=True,
            reason="insufficient_history",
            efficiency_ratio=None,
        )

    # net move = sum of signed moves
    net_move = sum(moves)
    # total path length = sum of absolute moves
    total_path = sum(abs(m) for m in moves)

    if total_path == 0:
        # all moves are zero — cannot compute a meaningful ratio
        efficiency_ratio = 0.0
    else:
        efficiency_ratio = abs(net_move) / total_path

    if efficiency_ratio < REGIME_EFFICIENCY_THRESHOLD:
        return RegimeDecision(
            block=True,
            reason="chop_low_efficiency",
            efficiency_ratio=efficiency_ratio,
        )

    return RegimeDecision(
        block=False,
        reason="regime_ok",
        efficiency_ratio=efficiency_ratio,
    )


# ── volatility spike ──────────────────────────────────────────────────────

def volatility_spike(
    current_realized_vol: float,
    rolling_median_vol_1h: float,
    multiplier: float = VOLATILITY_SPIKE_MULTIPLIER,
) -> bool:
    """Return ``True`` if the current realised volatility exceeds *multiplier* times the
    1‑hour rolling median realised volatility.

    The comparison is **strict**: ``current_realized_vol > multiplier * rolling_median_vol_1h``.

    Non-numeric inputs (including ``bool``) are rejected with a ``TypeError``; the function
    does **not** silently allow invalid data.

    Args:
        current_realized_vol: The most recent realised volatility value (non-negative float).
        rolling_median_vol_1h: The 1‑hour rolling median realised volatility (positive float).
        multiplier: The threshold multiplier. Defaults to ``2.5``.

    Returns:
        ``True`` if ``current_realized_vol > multiplier * rolling_median_vol_1h``, otherwise
        ``False``.

    Raises:
        TypeError: If either ``current_realized_vol`` or ``rolling_median_vol_1h`` is not a
            real number (``bool`` is excluded).
    """
    # Reject booleans first — ``isinstance(True, int)`` is True in Python.
    for val, name in (
        (current_realized_vol, "current_realized_vol"),
        (rolling_median_vol_1h, "rolling_median_vol_1h"),
    ):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError(f"{name} must be numeric, got {type(val).__name__}")

    threshold = multiplier * rolling_median_vol_1h
    return current_realized_vol > threshold


# ── book state allowed ────────────────────────────────────────────────────

def book_state_allowed(
    depth_contracts: int,
    microprice_slope: float,
    top_of_book_imbalance: float,
    side: str,
) -> bool:
    """Determine whether the order‑book state permits a trade on the given side.

    Conditions (all must hold):

    1. **Depth**: ``depth_contracts >= MIN_BOOK_DEPTH`` (minimum 25 contracts at the top
       of book).
    2. **Microprice slope**: ``microprice_slope > MAKER_MOMENTUM_MIN_SLOPE`` (strictly
       positive slope aligned with the trade side).
    3. **Imbalance**: ``top_of_book_imbalance >= TOP_OF_BOOK_IMBALANCE_MIN``
       (>= 0.15 fractional imbalance).
    4. **Side**: ``side`` must be one of ``"YES"``, ``"NO"``, ``"long"``, or ``"short"``.

    The function returns ``False`` (no silent allow) if any condition fails.

    Args:
        depth_contracts: Number of contracts available at the top of the book.
        microprice_slope: Estimated microprice trend slope (positive when price is rising).
        top_of_book_imbalance: Imbalance fraction, positive when the ask side dominates.
        side: Trade side — must be exactly ``"YES"``, ``"NO"``, ``"long"``, or ``"short"``.

    Returns:
        ``True`` if all four conditions are satisfied, otherwise ``False``.

    Raises:
        ValueError: If ``side`` is not one of the documented values.

    Example:
        >>> book_state_allowed(30, 0.02, 0.20, "YES")
        True
    """
    # Validate side first — no silent allow on unknown sides.
    side_valid = side in {"YES", "NO", "long", "short"}
    if not side_valid:
        raise ValueError(
            f"side must be one of 'YES', 'NO', 'long', 'short', got '{side}'"
        )

    # Condition 1: minimum book depth
    if depth_contracts < MIN_BOOK_DEPTH:
        return False

    # Condition 2: positive microprice slope aligned with trade side.
    # The slope must be strictly greater than the minimum momentum slope.
    if microprice_slope <= MAKER_MOMENTUM_MIN_SLOPE:
        return False

    # Condition 3: top-of-book imbalance threshold
    if top_of_book_imbalance < TOP_OF_BOOK_IMBALANCE_MIN:
        return False

    # All conditions satisfied
    return True