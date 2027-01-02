#!/usr/bin/env python3
"""GAP108-16 third-pass edge audit of kill_switch.py.

kill_switch.py is a pure in-process state machine (no CLI, no network, no
disk), so exit codes are N/A here; the file covers the rate-limit boundary,
clock-domain and validation gaps.

Already pinned by the existing suites (NOT duplicated here):
  * test_kill_switch.py (7): constants, initial ARMED, trip field recording,
    check gating, reset requires confirmation, reset re-arms, per-scope rate
    limit with the real clock.
  * test_gap45_11 (23): full state machine, trip/retrip overwrite, reset
    confirm/rate-limit/after-interval, status fields, status-after-reset,
    reset without a prior trip, concurrent trip/reset, per-scope isolation.
  * test_gap105_05 (37) and test_gap42_12 (16): risk and auto-continue
    consumers of the kill switch, not the state machine itself.

Gaps filled here (each probe-verified against the current source before
writing):

  * The rate-limit boundary is strict: 299.999s since the last successful
    reset raises, exactly 300.000s is accepted. A REJECTED reset does not
    advance the window, so a reset at the original edge still succeeds
    (this is why the boundary test also proves the rejection is inert).
  * The window is monotonic-based: a +100000s wall-clock jump with only
    +0.5s monotonic still raises, and the window closes on monotonic time.
  * A confirmed reset on an ARMED (never-tripped) switch still starts the
    rate-limit clock, so a second confirmed reset within the window raises
    even though nothing was ever tripped.
  * confirm is duck-typed with `if not confirm`: 0/False/""/None are
    rejected, while truthy non-bools (1, 2, "yes") are accepted.
  * The rate-limit config has no validation: a negative, NaN or 0 window
    makes `elapsed < interval` false, so resets are unlimited; a valid but
    huge window (1e9) still gates, it is just impractical to wait out.
    Documented gap, pinned as current behavior.
  * status() after a successful reset still exposes the OLD trip record
    (reason/tripped_by/metric/value/limit/tripped_at) next to halted=False
    and the new reset_* fields; reset() does not clear trip metadata.
    Documented gap, pinned.
  * reason/reset_by are not validated: None/empty labels are stored as-is.
    Documented gap, pinned.

DRY-only, ASCII, no production source edits, pure/mocked fixtures (monotonic
and wall clocks are patched, never the real ones), no live network, keys or
services.
"""

import pytest

import kill_switch as ks
from kill_switch import ARMED, HALTED, KillSwitch


def _clock(monkeypatch, start=1000.0):
    """Patch monotonic (and a derived wall clock) to a simulated timeline."""
    sim = {"t": start}
    monkeypatch.setattr(ks.time, "monotonic", lambda: sim["t"])
    monkeypatch.setattr(ks.time, "time", lambda: 5000.0 + (sim["t"] - start))
    return sim


def _armed(interval=300.0):
    return KillSwitch(reset_interval_seconds=interval)


# --- rate-limit boundary: strict <, and a rejection is inert ----------------

def test_reset_rate_limit_boundary_and_rejection_does_not_advance_window(monkeypatch):
    """299.999s raises, exactly 300.000s is accepted, and the rejected reset
    does not move the window (the accepted reset is measured from the last
    SUCCESSFUL reset, not from the rejected attempt)."""
    sim = _clock(monkeypatch)
    k = _armed()
    k.trip("r", "monitor")
    k.reset("r0", "op", confirm=True)          # establishes the window

    sim["t"] += 299.999
    with pytest.raises(ValueError, match="rate-limited"):
        k.reset("r1", "op", confirm=True)

    sim["t"] += 0.001                          # exactly 300.000 since r0
    k.reset("r2", "op", confirm=True)
    assert k.state == ARMED
    assert k.reset_reason == "r2"


def test_rejected_reset_leaves_state_and_trip_record_untouched(monkeypatch):
    """A rejected in-window reset leaves HALTED, the original tripped_at,
    reset_at and reason untouched, and does not advance the window (the
    reset at the original edge still succeeds)."""
    sim = _clock(monkeypatch)
    k = _armed()
    k.trip("first", "monitor")
    k.reset("r0", "op", confirm=True)
    window_start = sim["t"]

    sim["t"] += 100.0
    k.trip("second", "human", metric="m", value=5, limit=6)
    before = k.status()

    with pytest.raises(ValueError, match="rate-limited"):
        k.reset("r1", "op", confirm=True)

    after = k.status()
    assert after["state"] == HALTED
    assert after["tripped_at"] == before["tripped_at"]
    assert after["reset_at"] == before["reset_at"]
    assert after["reason"] == "second"

    sim["t"] = window_start + 300.0             # still the original window
    k.reset("r2", "op", confirm=True)
    assert k.state == ARMED


def test_reset_rate_limit_uses_monotonic_not_wall_clock(monkeypatch):
    """The window is monotonic-based: a forward wall-clock jump does not
    extend or reset it; only monotonic time closes the window."""
    sim = {"t": 1000.0}
    wall = {"v": 5000.0}
    monkeypatch.setattr(ks.time, "monotonic", lambda: sim["t"])
    monkeypatch.setattr(ks.time, "time", lambda: wall["v"])

    k = _armed()
    k.trip("r", "monitor")
    k.reset("r0", "op", confirm=True)

    sim["t"] += 0.5
    wall["v"] += 100000.0                      # clock skew, monotonic +0.5s
    with pytest.raises(ValueError, match="rate-limited"):
        k.reset("r1", "op", confirm=True)

    sim["t"] += 299.5                          # 300.0s monotonic since r0
    k.reset("r2", "op", confirm=True)
    assert k.state == ARMED


# --- reset on an armed switch starts the clock ------------------------------

def test_reset_on_armed_switch_starts_rate_limit_window(monkeypatch):
    """A confirmed reset while never tripped is allowed and starts the
    window; a second confirmed reset within it raises and leaves the switch
    armed."""
    sim = _clock(monkeypatch)
    k = _armed()
    k.reset("initial", "op", confirm=True)
    assert k.state == ARMED

    with pytest.raises(ValueError, match="rate-limited"):
        k.reset("second", "op", confirm=True)
    assert k.state == ARMED

    sim["t"] += 300.0
    k.reset("third", "op", confirm=True)
    assert k.reset_reason == "third"


# --- confirm duck typing ----------------------------------------------------

@pytest.mark.parametrize("confirm, accepted", [
    (0, False),
    (False, False),
    ("", False),
    (None, False),
    (1, True),
    (2, True),
    ("yes", True),
])
def test_reset_confirm_duck_typing(confirm, accepted):
    """`if not confirm` accepts any truthy value and rejects any falsy one,
    even though the annotation is bool."""
    k = _armed()
    k.trip("r", "monitor")
    if accepted:
        k.reset("r", "op", confirm=confirm)
        assert k.state == ARMED
    else:
        with pytest.raises(ValueError, match="confirmation"):
            k.reset("r", "op", confirm=confirm)
        assert k.state == HALTED


# --- unvalidated rate-limit config ------------------------------------------

@pytest.mark.parametrize("interval", [-1.0, float("nan"), 0.0])
def test_non_finite_or_negative_interval_disables_rate_limit(interval):
    """Documented gap: the window has no config validation. A negative or
    NaN interval makes `elapsed < interval` false, so two resets
    back-to-back are both accepted; 0 disables the window entirely."""
    k = _armed(interval)
    k.trip("r", "monitor")
    k.reset("r0", "op", confirm=True)
    k.reset("r1", "op", confirm=True)          # would raise at a 300s window
    assert k.state == ARMED


def test_huge_interval_still_rate_limits_back_to_back():
    """A valid but enormous window still gates: two back-to-back resets
    raise, because 0s elapsed is well under 1e9s. The window is only
    impractical to wait out, not absent."""
    k = _armed(1e9)
    k.trip("r", "monitor")
    k.reset("r0", "op", confirm=True)
    with pytest.raises(ValueError, match="rate-limited"):
        k.reset("r1", "op", confirm=True)
    assert k.state == ARMED


# --- residual trip metadata and unvalidated labels ---------------------------

def test_status_after_reset_retains_trip_record():
    """Documented gap: reset() re-arms but leaves the old trip record in
    status() (reason/tripped_by/metric/value/limit/tripped_at), so the
    snapshot shows halted=False next to the previous trip's metadata."""
    k = _armed()
    k.trip("why", "monitor", metric="atr_cents", value=12, limit=15)
    k.reset("fp", "operator", confirm=True)

    s = k.status()
    assert s["state"] == ARMED
    assert s["halted"] is False
    assert s["reason"] == "why"
    assert s["tripped_by"] == "monitor"
    assert (s["metric"], s["value"], s["limit"]) == ("atr_cents", 12, 15)
    assert s["tripped_at"] is not None
    assert s["reset_by"] == "operator"
    assert s["reset_reason"] == "fp"
    assert s["reset_at"] is not None


def test_reset_accepts_none_or_empty_labels():
    """Documented gap: reason/reset_by are unvalidated, so None and empty
    strings are stored as-is instead of being rejected."""
    k = _armed()
    k.trip("r", "monitor")
    k.reset(None, "", confirm=True)

    s = k.status()
    assert s["reset_reason"] is None
    assert s["reset_by"] == ""