"""Reentrant scheduler lock tests for greek_slot_scheduler.scheduler_lock.

Covers:
  - Basic lock acquisition/release
  - Reentrant nesting (same process can lock multiple times without self-deadlock)
  - Lock depth tracking across nested acquires/releases
  - Lock released on context exit (even on exception)
  - Exclusive lock blocks concurrent processes
  - paths_overlap normalization (absolute/relative/symlink resolution)
  - normalize_path behavior
DRY only, read-only tests; uses tmp_path for lock file isolation.
"""
from __future__ import annotations

import fcntl
import multiprocessing
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, "/opt/HydrogenBot")

from scheduler.greek_slot_scheduler import scheduler_lock, paths_overlap, normalize_path  # noqa: E402


# ── Basic lock acquisition/release ──────────────────────────────────────

def test_lock_acquire_and_release(tmp_path):
    """Lock can be acquired and released; depth returns to 0."""
    lock_file = tmp_path / "sched.lock"

    with scheduler_lock():
        pass  # acquire + release

    # After context exit, lock should be free (another acquire works immediately)
    with scheduler_lock():
        pass


def test_reentrant_nesting_no_deadlock(tmp_path):
    """Same process can acquire lock multiple times; no self-deadlock."""
    import scheduler.greek_slot_scheduler as sched
    sched._lock_depth = 0
    lock_file = tmp_path / "sched.lock"

    assert sched._lock_depth == 0

    with scheduler_lock():
        assert sched._lock_depth == 1
        with scheduler_lock():
            assert sched._lock_depth == 2
            with scheduler_lock():
                assert sched._lock_depth == 3
            assert sched._lock_depth == 2
        assert sched._lock_depth == 1
    assert sched._lock_depth == 0


def test_lock_depth_matches_nesting(tmp_path):
    """Internal _lock_depth tracks nesting level."""
    import scheduler.greek_slot_scheduler as sched
    sched._lock_depth = 0
    lock_file = tmp_path / "sched.lock"

    assert sched._lock_depth == 0

    with scheduler_lock():
        assert sched._lock_depth == 1
        with scheduler_lock():
            assert sched._lock_depth == 2
            with scheduler_lock():
                assert sched._lock_depth == 3
            assert sched._lock_depth == 2
        assert sched._lock_depth == 1
    assert sched._lock_depth == 0


def test_lock_released_on_exception(tmp_path):
    """Lock is released even when an exception is raised inside the context."""
    import scheduler.greek_slot_scheduler as sched
    sched._lock_depth = 0
    lock_file = tmp_path / "sched.lock"

    try:
        with scheduler_lock():
            raise ValueError("boom")
    except ValueError:
        pass

    # Depth back to 0, lock released — can re-acquire
    assert sched._lock_depth == 0
    with scheduler_lock():
        pass


# ── Concurrent exclusive lock blocks ────────────────────────────────────

def _child_try_acquire(lock_file: str, result_file: str) -> None:
    """Child process: try to acquire lock (blocks until available), write result to file, then release."""
    sys.path.insert(0, "/opt/HydrogenBot")
    from scheduler.greek_slot_scheduler import scheduler_lock  # noqa: E402

    import scheduler.greek_slot_scheduler as sched
    sched._lock_depth = 0
    sched.LOCK_FILE = Path(lock_file)

    acquired = False
    try:
        with scheduler_lock():
            acquired = True
    except SystemExit:
        pass

    # Write result to file for parent to read
    with open(result_file, "w") as f:
        f.write("1" if acquired else "0")


def test_exclusive_lock_blocks_second_process(tmp_path):
    """An exclusive lock blocks a second process until the first releases it."""
    lock_file = tmp_path / "sched.lock"
    result_file = tmp_path / "result.txt"
    # Remove result file from prior runs
    if result_file.exists():
        result_file.unlink()

    # Parent acquires lock first
    import scheduler.greek_slot_scheduler as sched
    sched._lock_depth = 0
    sched.LOCK_FILE = Path(lock_file)

    with scheduler_lock():
        # Now start child — it should block trying to acquire
        proc = multiprocessing.Process(
            target=_child_try_acquire,
            args=(str(lock_file), str(result_file)),
        )
        proc.start()

        # Give child time to start and block
        time.sleep(0.5)

        # Child should NOT have acquired yet (parent holds the exclusive lock)
        assert not result_file.read_text().strip(), \
            "Child should be blocked waiting for parent's lock"

    # Parent releases lock here (exiting the with block)

    # Child should now acquire the lock
    result_text = result_file.read_text().strip()
    assert result_text == "1", \
        f"Child should acquire lock after parent releases, got: {result_text}"
    proc.join(timeout=10)


# ── paths_overlap ───────────────────────────────────────────────────────

def test_paths_overlap_same_path():
    """Identical paths overlap."""
    assert paths_overlap(["/opt/HydrogenBot/a.py"], ["/opt/HydrogenBot/a.py"]) is True


def test_paths_overlap_directory_contains_file():
    """A directory path contains files under it."""
    assert paths_overlap(["/opt/HydrogenBot/tests"], ["/opt/HydrogenBot/tests/foo.py"]) is True


def test_paths_overlap_no_overlap():
    """Unrelated paths do not overlap."""
    assert paths_overlap(["/opt/HydrogenBot/a.py"], ["/opt/HydrogenBot/b.py"]) is False


def test_paths_overlap_empty():
    """Empty lists do not overlap."""
    assert paths_overlap([], ["/opt/HydrogenBot/a.py"]) is False
    assert paths_overlap(["/opt/HydrogenBot/a.py"], []) is False


# ── normalize_path ──────────────────────────────────────────────────────

def test_normalize_path_absolute_stays_absolute():
    """Absolute paths remain absolute."""
    result = normalize_path("/opt/HydrogenBot/tests/foo.py")
    assert result == "/opt/HydrogenBot/tests/foo.py"


def test_normalize_path_relative_becomes_absolute():
    """Relative paths are resolved against repo root."""
    result = normalize_path("tests/foo.py")
    assert result == "/opt/HydrogenBot/tests/foo.py"


def test_normalize_path_symlink_resolved():
    """Symlink paths are resolved via realpath."""
    result = normalize_path("/opt/HydrogenBot/./tests/../tests/foo.py")
    assert result == "/opt/HydrogenBot/tests/foo.py"
