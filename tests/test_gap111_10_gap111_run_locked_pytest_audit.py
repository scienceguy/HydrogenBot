#!/usr/bin/env python3
"""GAP111-10: DRY-only third-pass edge audit of scripts/run_locked_pytest.py.

GAP65-19 covered the pure helpers (_pool_size, _cache_key, _read_cache,
_open_pool) and mocked main() paths. This file adds the REAL end-to-end
behavior of the runner as a cache-orchestrating subprocess wrapper, with the
three directory constants patched to an isolated tmp_path so no shared cache
or pool is touched and no other lane can collide:

  1. Usage/exit codes: no args and flags-only both return 2 with usage on
     stderr; non-numeric --ttl/--timeout raise SystemExit(2) from argparse.
  2. Caching is one-way and only on success: a failing test re-executes
     (rc!=0 never written), a preseeded rc!=0 entry is ignored and
     re-executed, and a preseeded rc==0 entry is returned verbatim without
     executing (the counter file is never touched).
  3. TTL boundaries: 0 and negative always expire (re-run); nan never
     expires (hit); the default 1800 keeps a fresh hit.
  4. The cache key is content-based and PATH-INSENSITIVE (identical content
     at two paths -> second hit) and includes non-path args (-q changes the
     key -> both run).
  5. --timeout 0 and negative clamp to a 1s minimum (no 75 for a fast test)
     via max(1.0, timeout).
  6. Error-handling gaps: a cache entry with a non-numeric ts raises an
     UNHANDLED ValueError (no fallback to re-run), and an unknown flag is
     FORWARDED to pytest (parse_known_args) rather than rejected by the
     runner; a nonexistent .py path is treated as a literal arg (not
     content) and pytest's usage error propagates non-zero.

Filled gaps vs GAP65-19: real subprocess execution counts, the rc!=0-not
cached rule, preseeded cache entries, ttl 0/-1/nan boundaries, content
path-insensitivity, non-path args in the key, the --timeout clamp,
unknown-flag forwarding, missing-file passthrough, and the corrupt-ts crash.

DRY-only, ASCII only, compile-clean. Pure/mocked fixtures (the only
subprocess is the real pytest on a temp file). No production edits, no live
services/keys.
"""

from __future__ import annotations

import contextlib
import io
import json
import time
from pathlib import Path

import pytest

import scripts.run_locked_pytest as rlp


def _make_test(counter: Path, fail: bool = False) -> str:
    """A pytest file that appends one line to `counter` per execution."""
    body = "assert False, 'intentional failure'" if fail else "assert True"
    return (
        "import pathlib\n"
        f"def test_x():\n"
        f"    p = pathlib.Path({str(counter)!r})\n"
        f"    with open(p, 'a') as fh:\n"
        f"        fh.write('x\\n')\n"
        f"    {body}\n"
    )


class Runner:
    """Runs rlp.main() with isolated cache/pool/lock dirs under tmp_path."""

    def __init__(self, tmp_path: Path):
        self.base = tmp_path / "rlp"
        for sub in ("cache", "pool", "locks"):
            (self.base / sub).mkdir(parents=True)
        self._old = None

    def __enter__(self):
        self._old = (rlp.POOL_DIR, rlp.CACHE_DIR, rlp.FILELOCK_DIR)
        rlp.POOL_DIR = self.base / "pool"
        rlp.CACHE_DIR = self.base / "cache"
        rlp.FILELOCK_DIR = self.base / "locks"
        return self

    def __exit__(self, *exc):
        rlp.POOL_DIR, rlp.CACHE_DIR, rlp.FILELOCK_DIR = self._old

    def run(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rlp.main(args)
        return rc, out.getvalue(), err.getvalue()

    def key(self, args):
        return rlp._cache_key(args)

    def seed(self, args, doc):
        (self.base / "cache" / (self.key(args) + ".json")).write_text(
            json.dumps(doc)
        )

    def count(self, counter: Path) -> int:
        return len(counter.read_text().splitlines()) if counter.exists() else 0


def _write(tmp_path: Path, name: str, counter: Path, fail: bool = False) -> Path:
    f = tmp_path / name
    f.write_text(_make_test(counter, fail=fail))
    return f


class TestUsageAndExitCodes:
    def test_no_args_prints_usage_and_returns_2(self, tmp_path):
        with Runner(tmp_path) as r:
            rc, out, err = r.run([])
        assert rc == 2
        assert "usage:" in err
        assert out == ""

    def test_flags_only_returns_2(self, tmp_path):
        with Runner(tmp_path) as r:
            rc, out, err = r.run(["--timeout", "600"])
        assert rc == 2
        assert "usage:" in err
        assert out == ""

    @pytest.mark.parametrize("flag", ["--ttl", "--timeout"])
    def test_non_numeric_float_exits_2(self, tmp_path, flag):
        with Runner(tmp_path) as r:
            with pytest.raises(SystemExit) as exc:
                r.run([flag, "abc", "dummy.py"])
        assert exc.value.code == 2


class TestCachingOnSuccessOnly:
    def test_success_second_run_hits_cache_without_reexecuting(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_ok.py", counter)
        with Runner(tmp_path) as r:
            rc1, out1, _ = r.run([str(test)])
            rc2, out2, _ = r.run([str(test)])
        assert rc1 == 0 and rc2 == 0
        assert r.count(counter) == 1          # second run did not execute
        assert out2 == out1                   # cached output returned verbatim

    def test_failure_is_not_cached_reexecutes(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_fail.py", counter, fail=True)
        with Runner(tmp_path) as r:
            rc1, _, _ = r.run([str(test)])
            rc2, _, _ = r.run([str(test)])
        assert rc1 == 1 and rc2 == 1
        assert r.count(counter) == 2          # non-zero result never cached

    def test_preseeded_nonzero_entry_is_ignored_and_reexecutes(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_h.py", counter)
        with Runner(tmp_path) as r:
            r.seed([str(test)], {"ts": time.time(), "rc": 1,
                                 "output": "CACHED FAIL\n"})
            rc, out, _ = r.run([str(test)])
        assert rc == 0
        assert "CACHED FAIL" not in out
        assert r.count(counter) == 1          # re-executed, not served

    def test_preseeded_zero_entry_hit_skips_execution(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_i.py", counter)
        with Runner(tmp_path) as r:
            r.seed([str(test)], {"ts": time.time(), "rc": 0,
                                 "output": "MARKER OUTPUT\n"})
            rc, out, _ = r.run([str(test)])
        assert rc == 0
        assert "MARKER OUTPUT" in out
        assert not counter.exists()           # never executed


class TestTtlBoundaries:
    def test_ttl_zero_always_expires_and_reexecutes(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_t0.py", counter)
        with Runner(tmp_path) as r:
            r.run(["--ttl", "0", str(test)])
            r.run(["--ttl", "0", str(test)])
        assert r.count(counter) == 2

    def test_ttl_negative_always_expires_and_reexecutes(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_tneg.py", counter)
        with Runner(tmp_path) as r:
            r.run(["--ttl", "-1", str(test)])
            r.run(["--ttl", "-1", str(test)])
        assert r.count(counter) == 2

    def test_ttl_nan_never_expires_and_hits_cache(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_tnan.py", counter)
        with Runner(tmp_path) as r:
            r.run(["--ttl", "nan", str(test)])
            r.run(["--ttl", "nan", str(test)])
        assert r.count(counter) == 1          # nan comparison is never > elapsed


class TestCacheKeySemantics:
    def test_identical_content_at_two_paths_second_run_hits(self, tmp_path):
        counter = tmp_path / "c.txt"
        content = _make_test(counter)
        t1 = tmp_path / "test_j1.py"
        t2 = tmp_path / "test_j2.py"
        t1.write_text(content)
        t2.write_text(content)
        with Runner(tmp_path) as r:
            r.run([str(t1)])
            r.run([str(t2)])
        assert r.count(counter) == 1          # key ignores the path

    def test_non_path_arg_changes_the_key(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_k.py", counter)
        with Runner(tmp_path) as r:
            r.run([str(test)])
            r.run(["-q", str(test)])
        assert r.count(counter) == 2          # -q is part of the key


class TestTimeoutClamp:
    @pytest.mark.parametrize("value", ["0", "-5"])
    def test_zero_or_negative_timeout_clamps_to_one_second(self, tmp_path, value):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, f"test_tm{value}.py", counter)
        with Runner(tmp_path) as r:
            rc, _, err = r.run(["--timeout", value, str(test)])
        assert rc == 0
        assert "LOCK_TIMEOUT" not in err
        assert r.count(counter) == 1


class TestErrorHandlingGaps:
    def test_nonexistent_py_path_propagates_pytest_usage_error(self, tmp_path):
        with Runner(tmp_path) as r:
            rc, out, err = r.run([str(tmp_path / "missing.py")])
        combined = out + err
        assert rc != 0
        assert "no files ran" in combined.lower() or "error" in combined.lower()

    def test_unknown_flag_is_forwarded_to_pytest_not_rejected(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_bogus.py", counter)
        with Runner(tmp_path) as r:
            rc, out, err = r.run(["--bogus-flag", str(test)])
        combined = out + err
        assert rc != 0
        assert "unrecognized arguments" in combined.lower()
        assert not counter.exists()           # pytest never ran the test

    def test_non_numeric_cache_ts_raises_unhandled_valueerror(self, tmp_path):
        counter = tmp_path / "c.txt"
        test = _write(tmp_path, "test_ts.py", counter)
        with Runner(tmp_path) as r:
            r.seed([str(test)], {"ts": "abc", "rc": 0, "output": "X\n"})
            with pytest.raises(ValueError):
                r.run([str(test)])
        assert not counter.exists()           # never fell back to running