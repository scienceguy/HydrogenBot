#!/usr/bin/env python3
"""GAP106-04 edge audit for tools/d4_full_report.py (read-only D4 CLI stub).

EXISTING COVERAGE (not duplicated here):
  tests/test_d4_full_report_cli.py (4) - help available, produces JSON, required
    fields, all 24 agents represented.
  tests/test_d4_report_cli_regression.py (4) - CLI invocation, required fields,
    stdout non-empty, no crash.
  tests/test_d4_cli_gap5.py (3) - --help, bare invocation exit in (0,1,2),
    --json produces a dict (all with cwd=/opt/HydrogenBot).
  tests/test_gap54_06_gap54_d4_full_report.py (12) - exit 0 valid JSON, top-level
    keys, constants 30/24/24/100.0, UTC generated_at, 24 unique Greek agents,
    determinism except timestamp, scorecards carry no metrics, no computed
    metrics, unknown OPTION exits 2, --json accepted same shape, no required
    input args.

GAPS THIS FILE FILLS (the edges those suites never touch):
  1. --json given a value (store_true misuse: "--json true") -> argparse exit 2.
  2. Extra positional argument -> argparse exit 2 (distinct path from the unknown
     OPTION already covered by test_unknown_argument_exits_2).
  3. argparse parse failure fallback: with parse_args patched to raise, main()
     catches Exception, falls back to json=True and still prints valid JSON and
     exits 0 (the defensive path).
  4. sys.path idempotency: importing the module inserts REPO_ROOT and
     tools/edge_search exactly once each (the module-level guard).
  5. cwd independence: running the script by absolute path from /tmp still exits
     0 with the same 24-agent JSON (REPO_ROOT comes from __file__, not cwd).
  6. generated_at freshness: the stamped time is tz-aware UTC and within 30s of
     the wall clock (a stale/placeholder timestamp would fail).

PINNED GAPS: none asserted as correct that are wrong; the tool is a hardcoded
read-only stub with no tape/path input, so there is no data edge to pin.

Scope: production read-only (module imported/subprocess only, never edited).
Pure/mocked fixtures, no live network/keys/services; DRY only.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import tools.d4_full_report as d4


def _run(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(Path(d4.__file__).resolve()), *args],
        capture_output=True, text=True, cwd=cwd)


# --- malformed CLI usage (exit codes) -------------------------------------

def test_json_flag_with_value_exits_2() -> None:
    """store_true does not take a value: '--json true' leaves an unrecognized positional."""
    r = _run("--json", "true")
    assert r.returncode == 2
    assert "unrecognized" in r.stderr.lower()


def test_extra_positional_argument_exits_2():
    """An extra positional is rejected even though no input is required."""
    r = _run("unexpected-positional")
    assert r.returncode == 2


# --- argparse failure fallback (exception path) ---------------------------

def test_parse_args_exception_falls_back_to_json(monkeypatch, capsys):
    """If parse_args raises a non-SystemExit, main falls back to json=True."""
    import argparse

    def boom(self, *a, **k):
        raise RuntimeError("simulated parse failure")

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", boom)
    assert d4.main() == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["scorecards"]) == 24
    assert data["total_slots"] == 24


# --- module import side effects -------------------------------------------

def test_sys_path_guard_is_idempotent_after_reload(monkeypatch):
    """The module-level guard inserts each path once; a reload adds no duplicates."""
    before = (sys.path.count(str(d4.REPO_ROOT)),
              sys.path.count(str(d4.EDGE_SEARCH_DIR)))
    assert before[0] >= 1 and before[1] >= 1
    import importlib
    importlib.reload(d4)
    after = (sys.path.count(str(d4.REPO_ROOT)),
             sys.path.count(str(d4.EDGE_SEARCH_DIR)))
    assert after == before


# --- cwd independence and report freshness --------------------------------

def test_cli_runs_from_unrelated_cwd():
    """Absolute-path invocation from /tmp still produces the 24-agent report."""
    r = _run(cwd="/tmp")
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert len(data["scorecards"]) == 24
    assert data["total_slots"] == 24
    assert {s["agent"] for s in data["scorecards"]} == set(d4.AGENTS)


def test_generated_at_is_fresh_utc():
    """generated_at is tz-aware UTC and within 30s of the wall clock."""
    r = _run()
    assert r.returncode == 0
    stamped = datetime.fromisoformat(json.loads(r.stdout)["generated_at"])
    assert stamped.tzinfo is not None
    assert stamped.utcoffset() == timezone.utc.utcoffset(stamped)
    assert abs((datetime.now(timezone.utc) - stamped).total_seconds()) < 30