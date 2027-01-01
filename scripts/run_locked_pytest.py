#!/usr/bin/env python3
"""Sharded-lock pytest runner: bounded wait + duplicate-run dedupe.

Usage:
    python3 scripts/run_locked_pytest.py [--timeout SEC] [--ttl SEC] <pytest args...>

- Identical invocations (same test-file content hashes + non-path args) that
  passed within --ttl reuse the cached output instead of re-running.
- A per-invocation lock serializes identical runs so a second waiter reads the
  cache; different test files do NOT serialize against each other.
- Concurrency is capped by a pool of HBOT_PYTEST_POOL slots (default 24, one
  per Greek lane) under /tmp/opencode/hydrogenbot-pytest-pool/. The wait is
  bounded by --timeout; exit 75 when it expires.
- No retry loops: exit 75 when a bounded wait expires.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

POOL_DIR = Path("/tmp/opencode/hydrogenbot-pytest-pool")
CACHE_DIR = Path("/tmp/opencode/hydrogenbot-pytest-cache")
FILELOCK_DIR = Path("/tmp/opencode/hydrogenbot-pytest-filelocks")


def _pool_size() -> int:
    try:
        return max(1, int(os.environ.get("HBOT_PYTEST_POOL", "24")))
    except ValueError:
        return 24


def _open_pool() -> list:
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    return [open(POOL_DIR / ("slot%02d.lock" % i), "a+", encoding="utf-8")
            for i in range(_pool_size())]


def _try_acquire_pool(pool: list, deadline: float):
    """Acquire one pool slot in arrival order; return the locked file or None."""
    n = len(pool)
    start = os.getpid() % n  # spread contention across lanes
    while True:
        for i in range(n):
            f = pool[(start + i) % n]
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except BlockingIOError:
                continue
        if time.time() >= deadline:
            return None
        time.sleep(0.2)


def _cache_key(args: list[str]) -> str:
    parts = []
    for arg in args:
        p = Path(arg)
        if arg.endswith(".py") and p.is_file():
            parts.append("content:" + hashlib.sha256(p.read_bytes()).hexdigest())
        else:
            parts.append("arg:" + arg)
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:32]


def _read_cache(path: Path, ttl: float):
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if time.time() - float(doc.get("ts", 0.0)) > ttl:
        return None
    return doc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--ttl", type=float, default=1800.0)
    ns, args = ap.parse_known_args(argv if argv is not None else sys.argv[1:])
    if not args:
        print("usage: run_locked_pytest.py [--timeout SEC] [--ttl SEC] <pytest args...>", file=sys.stderr)
        return 2

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    FILELOCK_DIR.mkdir(parents=True, exist_ok=True)
    key = _cache_key(args)
    cache_path = CACHE_DIR / (key + ".json")
    deadline = time.time() + max(1.0, ns.timeout)

    fkey = open(FILELOCK_DIR / (key + ".lock"), "a+", encoding="utf-8")
    pool = _open_pool()
    try:
        if not _try_acquire_pool([fkey], deadline):
            print("LOCK_TIMEOUT: per-file lock wait expired after %ss" % ns.timeout, file=sys.stderr)
            return 75
        doc = _read_cache(cache_path, ns.ttl)
        if doc is not None and int(doc.get("rc", 1)) == 0:
            sys.stdout.write(doc.get("output", ""))
            return 0

        slot = _try_acquire_pool(pool, deadline)
        if slot is None:
            print("LOCK_TIMEOUT: pytest pool wait expired after %ss" % ns.timeout, file=sys.stderr)
            return 75
        try:
            doc = _read_cache(cache_path, ns.ttl)
            if doc is not None and int(doc.get("rc", 1)) == 0:
                sys.stdout.write(doc.get("output", ""))
                return 0
            proc = subprocess.run([sys.executable, "-m", "pytest", *args],
                                  capture_output=True, text=True)
            output = (proc.stdout or "") + (proc.stderr or "")
            sys.stdout.write(output)
            if proc.returncode == 0:
                try:
                    cache_path.write_text(json.dumps(
                        {"ts": time.time(), "rc": 0, "output": output}),
                        encoding="utf-8")
                except OSError:
                    pass
            return proc.returncode
        finally:
            fcntl.flock(slot.fileno(), fcntl.LOCK_UN)
    finally:
        fcntl.flock(fkey.fileno(), fcntl.LOCK_UN)
        fkey.close()
        for f in pool:
            f.close()


if __name__ == "__main__":
    sys.exit(main())
