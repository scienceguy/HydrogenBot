"""Tests for FLOW_CALIBRATION entry-window relaxation (shadow-first, YES-only).

Covers the single isolated knob added to config.py/signals.py:
FLOW_CALIBRATION_ENABLED / FLOW_ENTRY_WINDOW_RELAXED_MIN.

Safety gates (stale spot, Kelly<=0, locked/crossed book, risk cap) are
untouched by this change and remain fail-closed; these tests pin the timing
gate behavior only.
"""

import config  # noqa: E402
import signals  # noqa: E402


def _set(enabled: bool, relaxed_min: float = 5.0):
    config.FLOW_CALIBRATION_ENABLED = enabled
    config.FLOW_ENTRY_WINDOW_RELAXED_MIN = relaxed_min


def test_default_disabled():
    """FLOW_CALIBRATION_ENABLED defaults to False (shadow-first)."""
    assert config.FLOW_CALIBRATION_ENABLED is False


def test_yes_relaxed_admitted_when_enabled():
    """YES relaxed window admits minutes_in 6.0 only when enabled."""
    _set(True, 5.0)
    assert signals._entry_window_ok(6.0, side="yes") is True
    assert signals._entry_window_ok(5.0, side="yes") is True  # floor inclusive
    assert signals._entry_window_ok(7.9, side="yes") is True


def test_no_relaxed_blocked_even_when_enabled():
    """NO side never relaxes even when enabled (negative-EV slice preserved)."""
    _set(True, 5.0)
    assert signals._entry_window_ok(6.0, side="no") is False
    assert signals._entry_window_ok(7.9, side="no") is False


def test_disabled_preserves_original_start_both_sides():
    """Disabled: original 8.0 start for both YES and NO."""
    _set(False, 5.0)
    assert signals._entry_window_ok(6.0, side="yes") is False
    assert signals._entry_window_ok(7.9, side="yes") is False
    assert signals._entry_window_ok(6.0, side="no") is False
    assert signals._entry_window_ok(7.9, side="no") is False


def test_below_relaxed_floor_blocked():
    """minutes_in 4.0 (below relaxed 5.0 floor) stays blocked."""
    _set(True, 5.0)
    assert signals._entry_window_ok(4.0, side="yes") is False


def test_after_end_window_blocked():
    """minutes_in 15.0 (after 14.5 end) stays blocked."""
    _set(True, 5.0)
    assert signals._entry_window_ok(15.0, side="yes") is False


def test_within_original_window_passes():
    """minutes_in 10.0 (inside 8.0-14.5) passes regardless of flag/side."""
    _set(True, 5.0)
    assert signals._entry_window_ok(10.0, side="yes") is True
    assert signals._entry_window_ok(10.0, side="no") is True
    _set(False, 5.0)
    assert signals._entry_window_ok(10.0, side="yes") is True
    assert signals._entry_window_ok(10.0, side="no") is True


def test_hedge_no_never_relaxes():
    """Hedge path passes side='no'; relaxation never fires."""
    _set(True, 5.0)
    assert signals._entry_window_ok(6.0, side="no") is False
