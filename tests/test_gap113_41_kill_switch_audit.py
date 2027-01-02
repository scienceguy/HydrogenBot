#!/usr/bin/env python3
"""GAP113-41: DRY fourth-pass deep edge audit of kill_switch.py.

kill_switch.py is a pure in-process state machine (no CLI, no network, no
disk), so exit codes are N/A here.

Already pinned by the existing suites (NOT duplicated here):
  * test_kill_switch.py: constants, initial ARMED, trip field recording,
    check gating, reset requires confirmation, reset re-arms, per-scope rate
    limit with the real clock, status field reads.
  * test_gap108_16 (third pass): the strict rate-limit boundary, a rejected
    reset not advancing the window, monotonic vs wall clock, reset on an
    armed switch starting the window, confirm duck typing, negative/NaN/0
    intervals disabling the window, a huge window still gating, status()
    after a reset retaining the old trip record, and None/empty reset labels.
  * test_gap45_11: full state machine, trip/retrip overwrite, reset
    confirm/rate-limit/after-interval, status fields, concurrent trip/reset,
    per-scope isolation, and reset without a prior trip.
  * test_gap105_05 / test_gap42_12: risk and auto-continue consumers.

This pass adds ONLY edges those suites leave open:

* +inf reset_interval_seconds is the one non-finite window that does NOT
  disable the rate limit: the first reset succeeds and every later reset
  raises forever (elapsed < inf is always true). The third pass pins
  negative/NaN/0 (unlimited) and a huge finite window (gated) but not inf.
* status() returns a fresh snapshot with exactly the 12 documented keys, and
  mutating it does not touch the switch (no aliasing).
* trip() does not clear the previous reset_* metadata, mirroring the third
  pass's reset()-keeps-trip: after reset-then-trip the snapshot shows the new
  trip next to the old reset_at/reset_by/reset_reason.
* a rejected (confirm=False) reset happens before the window is opened, so it
  does not start the rate-limit clock; an immediate confirmed reset succeeds.
* trip() validates nothing: None labels and non-numeric metric/value/limit
  are stored as-is (the third pass pins this only for reset labels).
* the rate-limited error message embeds the scope and both durations.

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


def _armed(interval=300.0, scope="default"):
    return KillSwitch(scope=scope, reset_interval_seconds=interval)


# ---------------------------------------------------------------------------
# +inf: the one non-finite window that locks re-arming forever
# ---------------------------------------------------------------------------

class TestPositiveInfInterval:
    def test_positive_inf_interval_permanently_rate_limits(self):
        """Documented gap: +inf makes `elapsed < interval` always true, so the
        first reset succeeds and every later reset raises forever. Unlike the
        third pass's negative/NaN/0 cases (unlimited) and the huge finite case
        (gated but waitable), inf has no escape within the process lifetime."""
        k = KillSwitch(reset_interval_seconds=float("inf"))
        k.trip("r", "monitor")
        k.reset("r0", "op", confirm=True)          # first reset: window opens
        assert k.state == ARMED

        with pytest.raises(ValueError, match="rate-limited"):
            k.reset("r1", "op", confirm=True)      # elapsed < inf, always
        # r0 already re-armed the switch, so the rejected r1 leaves it ARMED
        assert k.state == ARMED


# ---------------------------------------------------------------------------
# status() snapshot shape and isolation
# ---------------------------------------------------------------------------

class TestStatusSnapshot:
    def test_status_returns_fresh_snapshot_with_exact_key_set(self):
        """status() is a fresh dict with exactly the documented 12 keys; with
        no aliasing, mutating it cannot touch the switch."""
        k = KillSwitch(scope="btc-15m")
        k.trip("r", "monitor", metric="m", value=1, limit=2)

        s1 = k.status()
        assert set(s1) == {
            "scope", "state", "halted", "reason", "tripped_by", "metric",
            "value", "limit", "tripped_at", "reset_at", "reset_by",
            "reset_reason",
        }
        assert s1["scope"] == "btc-15m"
        assert s1["state"] == HALTED
        assert s1["halted"] is True
        assert s1["reset_at"] is None and s1["reset_by"] is None
        assert s1["reset_reason"] is None

        s1["reason"] = "tampered"
        s1["state"] = ARMED
        s2 = k.status()
        assert s2 is not s1
        assert s2["reason"] == "r"
        assert s2["state"] == HALTED
        assert s2["halted"] is True


# ---------------------------------------------------------------------------
# trip() leaves the previous reset_* metadata in place
# ---------------------------------------------------------------------------

class TestTripKeepsResetMetadata:
    def test_trip_does_not_clear_previous_reset_metadata(self):
        """Symmetric to the third pass's reset()-keeps-trip: trip() overwrites
        the trip fields but leaves reset_at/reset_by/reset_reason from the
        previous reset, so a HALTED snapshot can show a new trip beside stale
        reset metadata."""
        k = KillSwitch()
        k.trip("first", "monitor")
        k.reset("fp", "operator", confirm=True)
        old_reset_at = k.status()["reset_at"]

        k.trip("second", "human", metric="m", value=3, limit=4)
        s = k.status()
        assert s["state"] == HALTED
        assert s["reason"] == "second"
        assert s["tripped_by"] == "human"
        assert (s["metric"], s["value"], s["limit"]) == ("m", 3, 4)
        # stale reset metadata survives the new trip
        assert s["reset_at"] == old_reset_at
        assert s["reset_by"] == "operator"
        assert s["reset_reason"] == "fp"


# ---------------------------------------------------------------------------
# A rejected confirmation does not start the rate-limit window
# ---------------------------------------------------------------------------

class TestRejectedConfirmationDoesNotStartWindow:
    def test_rejected_confirmation_does_not_start_rate_limit_window(self):
        """reset() checks confirm before opening the window, so a rejected
        (confirm=False) call is inert: the immediate confirmed reset after it
        succeeds, whereas a confirmed first reset would have started the
        300s window."""
        k = KillSwitch()
        k.trip("r", "monitor")
        with pytest.raises(ValueError, match="confirmation"):
            k.reset("nope", "op", confirm=False)
        assert k.state == HALTED

        k.reset("ok", "op", confirm=True)           # would raise if the
        assert k.state == ARMED                     # rejected call started it
        assert k.reset_reason == "ok"


# ---------------------------------------------------------------------------
# trip() validates nothing
# ---------------------------------------------------------------------------

class TestTripUnvalidated:
    def test_trip_accepts_none_labels_without_validation(self):
        """No validation on trip: None reason/tripped_by still HALT the switch
        with a non-None tripped_at (the third pass pins reset labels, not
        trip labels)."""
        k = KillSwitch()
        k.trip(None, None, metric=None, value=None, limit=None)
        s = k.status()
        assert s["state"] == HALTED
        assert s["halted"] is True
        assert s["reason"] is None
        assert s["tripped_by"] is None
        assert s["metric"] is None and s["value"] is None and s["limit"] is None
        assert s["tripped_at"] is not None
        assert k.check() is False

    def test_trip_stores_non_numeric_metric_values_unvalidated(self):
        """metric/value/limit are stored verbatim: a string value and a list
        limit are accepted and returned unchanged."""
        k = KillSwitch()
        k.trip("r", "monitor", metric="m", value="not-a-number", limit=[1, 2])
        s = k.status()
        assert s["reason"] == "r"
        assert s["metric"] == "m"
        assert s["value"] == "not-a-number"
        assert s["limit"] == [1, 2]


# ---------------------------------------------------------------------------
# Rate-limited error message contract
# ---------------------------------------------------------------------------

class TestRateLimitMessage:
    def test_rate_limit_error_message_contains_scope_and_durations(self, monkeypatch):
        """The ValueError message carries the scope and both durations, which
        operators/monitors match on; pin the wording contract."""
        sim = _clock(monkeypatch)
        k = _armed(scope="btc-15m")
        k.trip("r", "monitor")
        k.reset("r0", "op", confirm=True)

        sim["t"] += 100.0
        with pytest.raises(ValueError) as ei:
            k.reset("r1", "op", confirm=True)
        msg = str(ei.value)
        assert "rate-limited" in msg
        assert "btc-15m" in msg
        assert "100s since last reset" in msg
        assert "need 300s" in msg


if __name__ == "__main__":
    pytest.main([__file__, "-v"])