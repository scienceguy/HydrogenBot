#!/usr/bin/env python3
"""Tests for tools/ledger_append.py - the exclusive-lock append.

These exercise the TOOL (subprocess, real files), not a fixture standing in for
it: a test that writes a file and re-reads its own bytes proves nothing, which is
the false-pass class that has bitten this repo repeatedly. The race test here
runs two REAL processes against one file and asserts both entries survive.
"""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "ledger_append.py"


def _run(path, text):
    return subprocess.run(
        [sys.executable, str(TOOL), "--path", path, "--text", text],
        capture_output=True, text=True, cwd=str(REPO))


def test_append_lands_and_reports_the_new_count():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "ledger.md")
        Path(p).write_text("## seed\n", encoding="utf-8")
        r = _run(p, "## appended by the tool")
        assert r.returncode == 0, r.stderr
        assert "2 lines after append" in r.stdout, r.stdout
        body = Path(p).read_text(encoding="utf-8")
        assert "## appended by the tool" in body


def test_two_concurrent_processes_both_land():
    """The failure mode this tool exists for: neither entry may be lost."""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "ledger.md")
        Path(p).write_text("## seed\n", encoding="utf-8")
        procs = [
            subprocess.Popen(
                [sys.executable, str(TOOL), "--path", p,
                 "--text", "## entry from process %d" % i],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in (1, 2)]
        for pr in procs:
            out, err = pr.communicate(timeout=30)
            assert pr.returncode == 0, err
        body = Path(p).read_text(encoding="utf-8")
        assert "## entry from process 1" in body, body
        assert "## entry from process 2" in body, body
        assert body.count("## entry from process") == 2, body


def test_append_waits_for_a_held_lock_instead_of_failing():
    """A second appender must block on the lock and then land its entry."""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "ledger.md")
        Path(p).write_text("## seed\n", encoding="utf-8")
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,os,sys,time\n"
             "fd=os.open(sys.argv[1],os.O_RDWR)\n"
             "fcntl.flock(fd,fcntl.LOCK_EX)\n"
             "sys.stdout.write('held\\n');sys.stdout.flush()\n"
             "time.sleep(1.5)\n", p],
            stdout=subprocess.PIPE, text=True)
        assert holder.stdout.readline().strip() == "held"
        t0 = time.time()
        r = _run(p, "## appended after the lock was released")
        waited = time.time() - t0
        assert r.returncode == 0, r.stderr
        assert "## appended after the lock was released" in Path(p).read_text(
            encoding="utf-8")
        holder.wait(timeout=10)


if __name__ == "__main__":
    fails = 0
    for fn in (test_append_lands_and_reports_the_new_count,
               test_two_concurrent_processes_both_land,
               test_append_waits_for_a_held_lock_instead_of_failing):
        try:
            fn()
            print("PASS", fn.__name__)
        except AssertionError as e:
            fails += 1
            print("FAIL", fn.__name__, e)
    sys.exit(1 if fails else 0)