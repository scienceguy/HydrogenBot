"""The live-only-guard divergence must stay NAMED, NUMBERED and bounded.

Alpha's growth-sim fix (2026-12-05) neutralised `_reference_divergence_block`
inside `scripts/dryrun_growth_sim.py`'s `_recorded_feed` context manager. That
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
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import signals  # noqa: E402


def _load_growth_sim():
    spec = importlib.util.spec_from_file_location(
        "dryrun_growth_sim_under_test",
        str(REPO / "scripts" / "dryrun_growth_sim.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Verdict:
    def __init__(self, blocked, reason="test", fast=None, reference=None):
        self.blocked = blocked
        self.reason = reason
        self.fast = fast
        self.reference = reference


@pytest.fixture
def guard_pair(monkeypatch):
    """Stub the guard's venue pair, recording whether it was consulted."""
    calls = {"n": 0, "blocked": True}

    def fake(asset):
        calls["n"] += 1
        calls["asset"] = asset
        return _Verdict(calls["blocked"], "reference_missing", 1.0, None)

    monkeypatch.setattr(signals, "coinbase_reference",
                        SimpleNamespace(guard_pair=fake))
    return calls


def test_guard_blocks_when_the_pair_is_blocked(guard_pair):
    """The guard itself is alive: a blocked pair must produce a PASS reason."""
    guard_pair["blocked"] = True
    reason = signals._reference_divergence_block("BTC")
    assert isinstance(reason, str) and "reference divergence" in reason, reason


def test_guard_passes_when_the_pair_is_clean(guard_pair):
    guard_pair["blocked"] = False
    assert signals._reference_divergence_block("BTC") is None


def test_replay_neutralisation_is_scoped_to_the_replay_block(guard_pair):
    """Inside `_recorded_feed` the guard is inert; outside it is armed again.

    This is the fence: if a future edit disarms the guard at module scope, or
    forgets to restore it, this test fails.
    """
    guard_pair["blocked"] = True
    armed = signals._reference_divergence_block("BTC")
    assert isinstance(armed, str), "guard must be armed before the replay block"

    module = _load_growth_sim()
    before = guard_pair["n"]
    with module._recorded_feed(100.0, 0.001):
        inside = signals._reference_divergence_block("BTC")
    after = guard_pair["n"]

    assert inside is None, "the replay path must neutralise the guard"
    assert after == before, (
        "the neutralised guard must not consult the venue pair at all")
    restored = signals._reference_divergence_block("BTC")
    assert isinstance(restored, str), (
        "the guard must be re-armed on exit - a leaked patch disarms the "
        "anti-spoof guard for every live path that follows")
    assert guard_pair["n"] > after, "the re-armed guard must consult the pair"


def test_replay_neutralisation_is_restored_even_on_an_exception(guard_pair):
    """A crash inside the replay block must not leave the guard disarmed."""
    module = _load_growth_sim()
    with pytest.raises(RuntimeError):
        with module._recorded_feed(100.0, 0.001):
            raise RuntimeError("boom")
    assert isinstance(signals._reference_divergence_block("BTC"), str), (
        "the guard must be re-armed even when the replay block raises")
EOF_MARKER = None