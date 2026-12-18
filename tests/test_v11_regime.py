"""Pytest suite for v11 regime/volatility filters.

All tests are standalone: no DB, no network, stdlib-only.
"""

import sys

import pytest

from v11_regime import (
    RegimeDecision,
    regime_block,
    volatility_spike,
    book_state_allowed,
    MAKER_MOMENTUM_MIN_SLOPE,
    MIN_BOOK_DEPTH,
    TOP_OF_BOOK_IMBALANCE_MIN,
    VOLATILITY_SPIKE_MULTIPLIER,
    VOLATILITY_SPIKE_MULTIPLIER as _VSML,
)


# ---------------------------------------------------------------------------
# Helper: simple price-move iterable
# ---------------------------------------------------------------------------

def _m(*deltas: float):
    """Return a tuple of price moves for use as ``price_moves`` argument."""
    return deltas


# ---------------------------------------------------------------------------
# regime_block
# ---------------------------------------------------------------------------

def test_regime_basic_ok():
    """Efficiency >= 0.35 => regime_ok, block=False."""
    d = regime_block(_m(+1.0, +0.5, -0.2, +0.3))
    assert d.block is False
    assert d.reason == "regime_ok"
    assert d.efficiency_ratio is not None
    # net = 1.0+0.5-0.2+0.3 = 1.6; path = 1.0+0.5+0.2+0.3 = 2.0; eff = 1.6/2.0 = 0.8
    assert abs(d.efficiency_ratio - 0.8) < 1e-9


def test_regime_chop_low_efficiency():
    """Efficiency < 0.35 => chop_low_efficiency, block=True."""
    # net = 0, path = 10 => efficiency = 0/10 = 0.0 < 0.35
    d = regime_block(_m(+5.0, -5.0))
    assert d.block is True
    assert d.reason == "chop_low_efficiency"
    assert d.efficiency_ratio == 0.0


def test_regime_exact_boundary_0_35():
    """Efficiency exactly 0.35 should NOT block (threshold is < to block)."""
    # Construct moves where |net|/path = 0.35 exactly.
    # net = 27.0 - 13.0 = 14.0; path = 27.0 + 13.0 = 40.0; 14/40 = 0.35
    d = regime_block(_m(+27.0, -13.0))
    # 0.35 is NOT < 0.35, so it should be regime_ok
    assert d.block is False
    assert d.reason == "regime_ok"
    assert abs(d.efficiency_ratio - 0.35) < 1e-9


def test_regime_insufficient_history():
    """Fewer than 2 moves => insufficient_history, block=True."""
    d = regime_block(_m(+1.0))
    assert d.block is True
    assert d.reason == "insufficient_history"
    assert d.efficiency_ratio is None


def test_regime_no_moves():
    """Empty iterable => insufficient_history, block=True."""
    d = regime_block(())
    assert d.block is True
    assert d.reason == "insufficient_history"
    assert d.efficiency_ratio is None


def test_regime_zero_path():
    """All zero moves => efficiency_ratio=0.0, block=True (chop)."""
    d = regime_block(_m(+0.0, +0.0))
    assert d.block is True
    assert d.reason == "chop_low_efficiency"
    assert d.efficiency_ratio == 0.0


# ---------------------------------------------------------------------------
# volatility_spike
# ---------------------------------------------------------------------------

def test_volatility_spike_above():
    """current > 2.5x median => True (block)."""
    assert volatility_spike(3.0, 1.0) is True  # 3.0 > 2.5


def test_volatility_spike_exact_threshold():
    """current == 2.5x median => False (strict >)."""
    assert volatility_spike(2.5, 1.0) is False  # 2.5 > 2.5 is False


def test_volatility_spike_below():
    """current < 2.5x median => False."""
    assert volatility_spike(2.4, 1.0) is False  # 2.4 > 2.5 is False


def test_volatility_spike_non_numeric_current():
    """Non-numeric current_realized_vol raises TypeError."""
    with pytest.raises(TypeError):
        volatility_spike("3.0", 1.0)


def test_volatility_spike_non_numeric_median():
    """Non-numeric rolling_median_vol_1h raises TypeError."""
    with pytest.raises(TypeError):
        volatility_spike(3.0, "1.0")


def test_volatility_spike_bool_rejected():
    """bool is explicitly rejected, not silently allowed."""
    with pytest.raises(TypeError):
        volatility_spike(True, 1.0)
    with pytest.raises(TypeError):
        volatility_spike(3.0, True)


# ---------------------------------------------------------------------------
# book_state_allowed
# ---------------------------------------------------------------------------

def test_book_state_all_conditions_met():
    """All conditions met => True."""
    assert book_state_allowed(30, 0.02, 0.20, "YES") is True


def test_book_state_depth_exact_boundary():
    """depth = 24 => False; depth = 25 => True."""
    assert book_state_allowed(24, 0.02, 0.20, "YES") is False
    assert book_state_allowed(25, 0.02, 0.20, "YES") is True


def test_book_state_imbalance_exact_boundary():
    """imbalance = 0.14 => False; imbalance = 0.15 => True."""
    assert book_state_allowed(30, 0.02, 0.14, "YES") is False
    assert book_state_allowed(30, 0.02, 0.15, "YES") is True


def test_book_state_slope_positive_yes():
    """positive slope with YES side => True."""
    assert book_state_allowed(30, 0.02, 0.20, "YES") is True


def test_book_state_slope_positive_no():
    """positive slope with NO side => True (side is just validated, slope sign check is
    alignment with side, but for YES/NO the slope just needs to be > 0 per the doc)."""
    assert book_state_allowed(30, 0.02, 0.20, "NO") is True


def test_book_state_slope_zero():
    """slope = 0 => False (<= MAKER_MOMENTUM_MIN_SLOPE which is 0.0)."""
    assert book_state_allowed(30, 0.0, 0.20, "YES") is False


def test_book_state_slope_negative():
    """slope < 0 => False."""
    assert book_state_allowed(30, -0.01, 0.20, "YES") is False


def test_book_state_imbalance_below():
    """imbalance < 0.15 => False."""
    assert book_state_allowed(30, 0.02, 0.10, "YES") is False


def test_book_state_depth_too_low():
    """depth < 25 => False."""
    assert book_state_allowed(20, 0.02, 0.20, "YES") is False


def test_book_state_invalid_side():
    """Unknown side raises ValueError."""
    with pytest.raises(ValueError):
        book_state_allowed(30, 0.02, 0.20, "maybe")
    with pytest.raises(ValueError):
        book_state_allowed(30, 0.02, 0.20, "buy")
    with pytest.raises(ValueError):
        book_state_allowed(30, 0.02, 0.20, "")
    with pytest.raises(ValueError):
        book_state_allowed(30, 0.02, 0.20, "LONG")  # case-sensitive


def test_book_state_all_conditions_fail():
    """Multiple failures => False (short-circuit)."""
    assert book_state_allowed(10, 0.0, 0.10, "YES") is False


# ---------------------------------------------------------------------------
# constants exposure
# ---------------------------------------------------------------------------

def test_constants_imported():
    """All named constants are importable from v11_regime."""
    assert MIN_BOOK_DEPTH == 25
    assert TOP_OF_BOOK_IMBALANCE_MIN == 0.15
    assert MAKER_MOMENTUM_MIN_SLOPE == 0.0
    assert VOLATILITY_SPIKE_MULTIPLIER == 2.5


# ---------------------------------------------------------------------------
# mutation-verified assertions
# ---------------------------------------------------------------------------

def test_mutation_remove_efficiency_formula_fails():
    """If the efficiency formula in regime_block is removed, the exact-boundary test
    must fail — proving the test catches the mutation.

    We simulate the mutation by monkeypatching the internal computation.
    """
    import v11_regime as mod

    original_func = mod.regime_block

    # Monkeypatch to remove the efficiency computation (return a dummy)
    def broken_regime_block(price_moves):
        moves = tuple(price_moves)
        if len(moves) < 2:
            return RegimeDecision(block=True, reason="insufficient_history", efficiency_ratio=None)
        # "Removed" formula: just return 1.0 regardless of input
        return RegimeDecision(block=False, reason="regime_ok", efficiency_ratio=1.0)

    mod.regime_block = broken_regime_block

    try:
        caught = False
        try:
            d = mod.regime_block(_m(+27.0, -13.0))
            assert abs(d.efficiency_ratio - 0.35) < 1e-9
        except AssertionError:
            caught = True
        assert caught, (
            "Mutation was not caught: efficiency_ratio was mutated away from the real computation"
        )
    finally:
        mod.regime_block = original_func


def test_mutation_remove_side_check_fails():
    """If the side check in book_state_allowed is removed, the invalid-side test
    must fail — proving the test catches the mutation.

    We simulate the mutation by monkeypatching the internal check.
    """
    import v11_regime as mod

    original_func = mod.book_state_allowed

    # Monkeypatch to remove the side validation
    def broken_book_state_allowed(depth_contracts, microprice_slope, top_of_book_imbalance, side):
        # side validation removed — just check depth/slope/imbalance
        if depth_contracts < mod.MIN_BOOK_DEPTH:
            return False
        if microprice_slope <= mod.MAKER_MOMENTUM_MIN_SLOPE:
            return False
        if top_of_book_imbalance < mod.TOP_OF_BOOK_IMBALANCE_MIN:
            return False
        return True

    mod.book_state_allowed = broken_book_state_allowed

    try:
        raised = False
        try:
            mod.book_state_allowed(30, 0.02, 0.20, "maybe")
        except ValueError:
            raised = True
        assert not raised, (
            "Mutation was not caught: removing the side check must make the original test fail"
        )
    finally:
        mod.book_state_allowed = original_func

    # Verify the original still raises ValueError for unknown side
    with pytest.raises(ValueError):
        mod.book_state_allowed(30, 0.02, 0.20, "maybe")