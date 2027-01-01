#!/usr/bin/env python3
"""Single shared-lock pytest runner: fair bounded wait + duplicate-run dedupe.

Usage:
    python3 scripts/run_locked_pytest.py [--timeout SEC] [--ttl SEC] <pytest args...>

- Identical invocations (same test-file content hashes + non-path args) that
  passed within --ttl reuse the cached output instead of re-running.
- A per-key lock serializes identical runs so a second waiter reads the cache.
- The shared pytest lock is taken in arrival order via ticket files under
  /tmp/opencode/hydrogenbot-pytest-queue/; the wait is bounded by --timeout.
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

LOCK_PATH = Path("/tmp/opencode/hydrogenbot-pytest.lock")
QUEUE_DIR = Path("/tmp/opencode/hydrogenbot-pytest-queue")
COUNTER_PATH = QUEUE_DIR / ".counter"
CACHE_DIR = Path("/tmp/opencode/hydrogenbot-pytest-cache")
FILELOCK_DIR = Path("/tmp/opencode/hydrogenbot-pytest-filelocks")


def _try_acquire(fd: int, deadline: float) -> bool:
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.time() >= deadline:
                return False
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


def _next_ticket() -> Path:
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    with open(COUNTER_PATH, "a+", encoding="utf-8") as cf:
        fcntl.flock(cf.fileno(), fcntl.LOCK_EX)
        cf.seek(0)
        raw = cf.read().strip()
        n = int(raw) if raw.isdigit() else 0
        n += 1
        cf.seek(0)
        cf.truncate()
        cf.write(str(n))
        cf.flush()
        os.fsync(cf.fileno())
        fcntl.flock(cf.fileno(), fcntl.LOCK_UN)
    ticket = QUEUE_DIR / ("%08d.ticket" % n)
    ticket.write_text(str(os.getpid()), encoding="utf-8")
    return ticket


def _prune_dead() -> None:
    for p in list(QUEUE_DIR.glob("*.ticket")):
        try:
            pid = int(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                p.unlink()
            except OSError:
                pass
        except OSError:
            pass


def _wait_turn(ticket: Path, deadline: float) -> bool:
    while True:
        _prune_dead()
        names = sorted(p.name for p in QUEUE_DIR.glob("*.ticket"))
        if not names or names[0] == ticket.name:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.2)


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
    try:
        if not _try_acquire(fkey.fileno(), deadline):
            print("LOCK_TIMEOUT: per-file lock wait expired after %ss" % ns.timeout, file=sys.stderr)
            return 75
        doc = _read_cache(cache_path, ns.ttl)
        if doc is not None and int(doc.get("rc", 1)) == 0:
            sys.stdout.write(doc.get("output", ""))
            return 0

        ticket = _next_ticket()
        try:
            if not _wait_turn(ticket, deadline):
                print("LOCK_TIMEOUT: shared queue wait expired after %ss" % ns.timeout, file=sys.stderr)
                return 75
            gl = open(LOCK_PATH, "a+", encoding="utf-8")
            try:
                if not _try_acquire(gl.fileno(), deadline):
                    print("LOCK_TIMEOUT: shared pytest lock wait expired after %ss" % ns.timeout, file=sys.stderr)
                    return 75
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
                fcntl.flock(gl.fileno(), fcntl.LOCK_UN)
                gl.close()
        finally:
            try:
                ticket.unlink()
            except OSError:
                pass
    finally:
        fcntl.flock(fkey.fileno(), fcntl.LOCK_UN)
        fkey.close()


if __name__ == "__main__":
    sys.exit(main())
