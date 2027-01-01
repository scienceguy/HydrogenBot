"""GAP64-21: unit tests for gates.sweep_caches - the public symbol not yet
referenced by any test.

sweep_caches(max_age_seconds=3600.0) walks the three gate caches
(_spot_cache, _atr_cache, _sigma_cache), whose values are
(last_good_ts, last_attempt_ts, value), and removes every entry whose value is
None AND whose last_good_ts is older than max_age_seconds. Entries with a valid
value are kept even when old; None entries with a recent last_good_ts (a recent
failure after a recent success) are kept. Returns the total number removed.

Covers: removal across all three caches + counting, keeping valid/old and
recent/None entries, the exact-vs-just-over max_age boundary, the default
max_age, never-succeeded (last_good 0) entries, and that the age is measured
against last_good_ts (v[0]) rather than the None value alone.

DRY only: pure cache manipulation, no network/keys/services. The caches are
snapshotted and restored so the tests do not leak state.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import gates  # noqa: E402  repo-root module; import has no network side effect

NOW = 1_800_000_000.0
STALE = NOW - 10_000.0        # older than any default max_age
FRESH = NOW - 10.0            # recent
ONE_HOUR = 3600.0


def _entry(last_good, last_attempt, value):
    return (last_good, last_attempt, value)


def _put(cache, key, entry):
    cache[key] = entry


@pytest.fixture
def isolated_caches(monkeypatch):
    names = ("_spot_cache", "_atr_cache", "_sigma_cache")
    snapshot = {n: getattr(gates, n).copy() for n in names}
    for n in names:
        getattr(gates, n).clear()
    monkeypatch.setattr(gates, "time", type("_T", (), {"time": staticmethod(lambda: NOW)}))

    def _teardown():
        for n in names:
            getattr(gates, n).clear()
            getattr(gates, n).update(snapshot[n])

    yield
    _teardown()


def _sweep(max_age_seconds=None):
    if max_age_seconds is None:
        return gates.sweep_caches()
    return gates.sweep_caches(max_age_seconds=max_age_seconds)


def test_sweep_caches_removes_stale_none_entries_in_all_three_caches_and_counts(
        isolated_caches):
    _put(gates._spot_cache, "s", _entry(STALE, STALE, None))
    _put(gates._atr_cache, "a", _entry(STALE, STALE, None))
    _put(gates._sigma_cache, "q", _entry(STALE, STALE, None))
    removed = _sweep()
    assert removed == 3
    assert gates._spot_cache == {} and gates._atr_cache == {} and gates._sigma_cache == {}


def test_sweep_caches_keeps_valid_entries_even_when_old(isolated_caches):
    _put(gates._spot_cache, "old_valid", _entry(STALE, STALE, 123.0))
    _put(gates._atr_cache, "old_valid2", _entry(STALE, STALE, -4.5))
    assert _sweep() == 0
    assert gates._spot_cache["old_valid"] == _entry(STALE, STALE, 123.0)
    assert gates._atr_cache["old_valid2"] == _entry(STALE, STALE, -4.5)


def test_sweep_caches_keeps_recent_none_entries(isolated_caches):
    _put(gates._spot_cache, "recent_none", _entry(FRESH, FRESH, None))
    assert _sweep() == 0
    assert "recent_none" in gates._spot_cache


def test_sweep_caches_boundary_exact_kept_just_over_removed(isolated_caches):
    _put(gates._spot_cache, "exact", _entry(NOW - ONE_HOUR, NOW - ONE_HOUR, None))
    _put(gates._atr_cache, "over", _entry(NOW - ONE_HOUR - 1.0, NOW - ONE_HOUR - 1.0, None))
    assert _sweep(max_age_seconds=ONE_HOUR) == 1
    assert "exact" in gates._spot_cache            # not older than max_age -> kept
    assert "over" not in gates._atr_cache           # older than max_age -> removed


def test_sweep_caches_returns_zero_when_nothing_stale(isolated_caches):
    _put(gates._spot_cache, "fresh", _entry(FRESH, FRESH, None))
    _put(gates._atr_cache, "valid", _entry(STALE, STALE, 1.0))
    assert _sweep() == 0


def test_sweep_caches_uses_default_max_age_seconds(isolated_caches):
    _put(gates._spot_cache, "very_old", _entry(NOW - 5000.0, NOW - 5000.0, None))
    _put(gates._atr_cache, "moderate", _entry(NOW - 1000.0, NOW - 1000.0, None))
    assert _sweep() == 1                            # default 3600
    assert "very_old" not in gates._spot_cache
    assert "moderate" in gates._atr_cache


def test_sweep_caches_uses_last_good_ts_and_removes_never_succeeded(isolated_caches):
    # never succeeded (last_good 0) and None -> stale -> removed
    _put(gates._sigma_cache, "never_ok", _entry(0.0, NOW, None))
    # None value but a recent last_good (recent failure after recent success)
    # -> kept: the age is measured on last_good_ts (v[0]), not the value.
    _put(gates._spot_cache, "recent_good", _entry(FRESH, NOW - 1000.0, None))
    assert _sweep() == 1
    assert "never_ok" not in gates._sigma_cache
    assert "recent_good" in gates._spot_cache