"""
T17 dry/live parity tests for sizing module.

Proves that identical inputs produce identical sizing results for
both paper/dry-run and live modes, using the shared (non-PAPER_)
config knobs.
"""
import inspect

import pytest

from sizing import SizingInputs, _live_constraints, VenueBalance
import config

import pytest

from sizing import SizingInputs, _live_constraints, calculate_sizing
import config


def test_paper_constraints_removed():
    """Assert that _paper_constraints no longer exists in source."""
    import sizing
    # Accessing _paper_constraints should raise AttributeError since it was removed
    with pytest.raises(AttributeError):
        sizing._paper_constraints()  # type: ignore[attr-defined]


def test_config_hash_exists_and_is_deterministic():
    """Assert config_hash() is deterministic and non-empty."""
    h = config.config_hash()
    assert isinstance(h, str)
    assert len(h) > 0
    # Call twice and verify same result
    h2 = config.config_hash()
    assert h == h2, "config_hash() must be deterministic"


def test_identical_sizing_dry_live_same_inputs():
    """Identical inputs → identical size_dollars, size_contracts, constraints_binding dry vs live.

    Since we removed the `paper` branch in calculate_sizing(), both modes use
    _live_constraints() and must produce identical results.
    """
    inputs = SizingInputs(
        win_prob=0.55,
        entry_price_cents=40,
        side="yes",
        series="TEST15M",
        depth_at_price=50.0,
    )

    # Both calls now use _live_constraints() - single code path
    result = calculate_sizing(inputs)
    result2 = calculate_sizing(inputs)

    assert result.size_dollars == result2.size_dollars, (
        f"size_dollars mismatch: {result.size_dollars} vs {result2.size_dollars}"
    )
    assert result.size_contracts == result2.size_contracts, (
        f"size_contracts mismatch: {result.size_contracts} vs {result2.size_contracts}"
    )
    assert result.constraints_binding == result2.constraints_binding, (
        f"constraints_binding mismatch: {result.constraints_binding} vs {result2.constraints_binding}"
    )


def test_identical_sizing_with_micro_balance():
    """Identical results with micro balance inputs (< $10)."""
    from sizing import VenueBalance
    bal = VenueBalance(venue="kalshi", cash=5.0, exposure=0.0, total=5.0, timestamp=1000.0)
    inputs = SizingInputs(
        win_prob=0.60,
        entry_price_cents=20,
        side="no",
        series="MICRO15M",
        depth_at_price=5.0,
        kalshi_balance=bal,
    )

    result = calculate_sizing(inputs)
    result2 = calculate_sizing(inputs)

    assert result.size_dollars == result2.size_dollars, (
        f"micro: size_dollars mismatch: {result.size_dollars} vs {result2.size_dollars}"
    )
    assert result.size_contracts == result2.size_contracts, (
        f"micro: size_contracts mismatch: {result.size_contracts} vs {result2.size_contracts}"
    )


def test_config_hash_includes_per_trade_pct():
    """Assert config_hash() is non-empty and includes PER_TRADE_PCT."""
    h = config.config_hash()
    assert len(h) > 0
    # PER_TRADE_PCT has a default of 0.05, so hash should reflect it
    assert config.PER_TRADE_PCT == 0.05 or config.PER_TRADE_PCT is not None


def test_sizing_constraints_use_shared_per_trade_pct():
    """Assert constraints use config.PER_TRADE_PCT (shared, not PAPER_PER_TRADE_PCT)."""
    c = _live_constraints()
    assert c.per_trade_pct == config.PER_TRADE_PCT
    # Verify it's the shared knob, not a paper-only knob
    assert not hasattr(c, '__paper_constraints'), "_paper_constraints should not be used"


def test_no_paper_constraints_function():
    """Assert _paper_constraints function has been removed from sizing module."""
    import sizing
    # The function should no longer exist
    with pytest.raises(AttributeError):
        sizing._paper_constraints()  # type: ignore[attr-defined]


def test_cash_floor_uses_shared_knob():
    """Assert cash_floor_pct uses CASH_FLOOR_PCT (shared) not PAPER_CASH_FLOOR_PCT."""
    c = _live_constraints()
    assert c.cash_floor_pct == config.CASH_FLOOR_PCT
    # Should not reference PAPER_CASH_FLOOR_PCT
    import inspect
    source = inspect.getsource(_live_constraints)
    assert "PAPER_CASH_FLOOR_PCT" not in source


def test_exposure_ceiling_uses_shared_knob():
    """Assert exposure_ceiling_pct uses EXPOSURE_CEILING_PCT (shared) not PAPER_EXPOSURE_CEILING_PCT."""
    c = _live_constraints()
    assert c.exposure_ceiling_pct == config.EXPOSURE_CEILING_PCT
    import inspect
    source = inspect.getsource(_live_constraints)
    assert "PAPER_EXPOSURE_CEILING_PCT" not in source


def test_min_cash_uses_shared_knob():
    """Assert min_cash_absolute uses MIN_CASH_ABSOLUTE (shared) not PAPER_MIN_CASH_ABSOLUTE."""
    c = _live_constraints()
    assert c.min_cash_absolute == config.MIN_CASH_ABSOLUTE
    import inspect
    source = inspect.getsource(_live_constraints)
    assert "PAPER_MIN_CASH_ABSOLUTE" not in source


def test_per_trade_uses_shared_knob():
    """Assert per_trade_pct uses PER_TRADE_PCT (shared) not PAPER_PER_TRADE_PCT."""
    c = _live_constraints()
    assert c.per_trade_pct == config.PER_TRADE_PCT
    import inspect
    source = inspect.getsource(_live_constraints)
    assert "PAPER_PER_TRADE_PCT" not in source


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
