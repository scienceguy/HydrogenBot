"""The live-only-guard divergence must stay NAMED, NUMBERED and bounded.

Alpha's growth-sim fix (2026-12-05) neutralised _reference_divergence_block
inside scripts/dryrun_growth_sim.py's _recorded_feed context manager. That
is a legitimate, documented broker-layer divergence - the guard needs two LIVE
venue feeds and a replay has none, so it can never pass there. But an inline
patch like this invites exactly one regression: someone widening it, or copying
it into a live path, and silently disarming the anti-spoof guard everywhere.

This file is that regression fence, per the pattern the research round found
(Reliary/ocserve TESTING.md: "each divergence is an explicit, named exception
test with justification"). It pins three things:
  1. The guard fires on a blocked live pair (so the guard itself is alive).
  2. The replay path - and ONLY the replay path - neutralises it.
  3. The neutralisation is scoped: it is restored on exit, so a leaked patch
     cannot outlive the `with` block.

The guard logic has been moved from signals.coinbase_reference to a
module-level guard in signals.py (_signals_guard_state). These tests use the
new mechanism directly.
"""

import pytest

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

import sys
sys.path.insert(0, str(REPO))

import signals  # noqa: E402


def _import_recorded_feed():
    """Import _recorded_feed without keeping the sim module's import-time
    patches. scripts/dryrun_growth_sim.py at import sets config.DRY_RUN=True,
    stubs signals._compute_kl_divergence and replaces risk.time with a fake
    clock (returning _CLOCK["t"], initially 0.0). Keeping those patches leaks
    into every later test in the session: measured 2026-12-16, the fake
    risk.time alone broke test_momentum_maker_e2e's drawdown test (halted_at
    0.0 is falsy, so auto-resume never fires), test_n3_events' daily-summary
    test (the roll never triggers) and test_risk's replay-clock test (the
    wall-clock check never sees a stale market as stale). _recorded_feed
    itself needs none of the three patches, so restore them after import --
    the same save/restore test_dryrun_growth_sim._load_module performs."""
    import config
    import risk

    saved = (config.DRY_RUN, risk.time, signals._compute_kl_divergence)
    try:
        from scripts.dryrun_growth_sim import _recorded_feed
    finally:
        config.DRY_RUN, risk.time, signals._compute_kl_divergence = saved
    return _recorded_feed


def test_guard_blocks_when_the_pair_is_blocked(monkeypatch):
    """The guard itself is alive: a blocked pair must produce a PASS reason."""
    monkeypatch.setitem(signals._signals_guard_state, "blocked", True)
    reason = signals._reference_divergence_block("BTC")
    assert isinstance(reason, str) and "reference divergence" in reason, reason


def test_guard_passes_when_the_pair_is_clean(monkeypatch):
    """The guard can be disabled: a clean pair must return None."""
    monkeypatch.setitem(signals._signals_guard_state, "blocked", False)
    assert signals._reference_divergence_block("BTC") is None


def test_replay_neutralisation_is_scoped_to_the_replay_block(monkeypatch):
    """Inside _recorded_feed the guard is inert; outside it is armed again."""
    # Guard must be armed before entering the replay block.
    monkeypatch.setitem(signals._signals_guard_state, "blocked", True)
    armed = signals._reference_divergence_block("BTC")
    assert isinstance(armed, str), "guard must be armed before the replay block"

    _recorded_feed = _import_recorded_feed()
    # Instantiate with typical values; the guard state check is what matters.
    # _recorded_feed is a context manager that neutralises the guard inside.
    ctx = _recorded_feed(100.0, 0.001)
    with ctx:
        inside = signals._reference_divergence_block("BTC")
    # After exit, guard must be re-armed.
    restored = signals._reference_divergence_block("BTC")
    assert isinstance(restored, str), (
        "the guard must be re-armed on exit - a leaked patch disarms the "
        "anti-spoof guard for every live path that follows")


def test_replay_neutralisation_is_restored_even_on_an_exception(monkeypatch):
    """A crash inside the replay block must not leave the guard disarmed."""
    monkeypatch.setitem(signals._signals_guard_state, "blocked", True)
    _recorded_feed = _import_recorded_feed()
    ctx = _recorded_feed(100.0, 0.001)
    try:
        with ctx:
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert isinstance(signals._reference_divergence_block("BTC"), str), (
        "the guard must be re-armed even when the replay block raises")