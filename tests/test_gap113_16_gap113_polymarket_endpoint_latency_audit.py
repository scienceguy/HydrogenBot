#!/usr/bin/env python3
"""GAP113-16: DRY-only deep edge audit for tools/polymarket_endpoint_latency.py.

Target scope: tools/polymarket_endpoint_latency.py (141 lines, 3 functions:
_percentile_nearest_rank, _load, _latency_by_path, plus main).

Filled gaps (edges the GAP109-15 audit leaves open; every assertion was
probed against the real module before being pinned):
  * _percentile_nearest_rank q bounds: q == 1.0 returns the max (valid
    boundary), but q slightly above 1 (1.0001, 1.5) raises IndexError -
    there is no upper validation of q, only a max(0, ...) clamp on the low
    side, so negative q silently returns the first value (-0.5, -1.0).
  * _load sort key: a row whose 'ts' is a string mixed with numeric ts
    raises TypeError in the sort (float vs str), and a JSON line that is
    not an object (bare 42) raises AttributeError on r.get in the same
    sort key - one bad row crashes the whole ledger load.
  * _latency_by_path: NaN latency is untimed (not in the pool, n counted);
    bool latency True is treated as 1.0 (bool is a subclass of int).
  * main CLI: an Infinity latency makes the report crash with
    OverflowError at the "%d" % p95 formatting (the percentile value is
    inf, and integer formatting rejects it); a fractional latency prints
    truncated (100.7 -> "100") because p95/p99 use %d; an all-invalid
    JSONL prints NO ROWS and returns 1; a missing ledger file raises an
    unhandled FileNotFoundError traceback (rc 1).
  * _latency_by_path outcome/status strictness: only outcome == "error"
    counts as an error ("timeout" with 500 does not), and status_code
    "429" as a string is not counted as a 429 (int comparison); explicit
    null method/path produce the literal key "None None" instead of "?".
  * endpoint key aliasing: "GET /x" + path "y" and "GET" + path "/x y"
    both produce "GET /x y" and are merged into one row (n=2).

DRY-only: pure fixtures on tmp_path, synthetic ledger rows, no live
network, keys, services, or production edits. ASCII only, compile-clean.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
TARGET_SCRIPT = REPO_ROOT / "tools" / "polymarket_endpoint_latency.py"


def _load_module():
    """Load the target module from its file path (stdlib-only, no imports)."""
    spec = importlib.util.spec_from_file_location(
        "polymarket_endpoint_latency_gap113_16", TARGET_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOD = _load_module()


def _write_jsonl_lines(lines: list) -> str:
    """Write JSONL lines to a temp file and return its path."""
    fd, name = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for line in lines:
            if isinstance(line, str):
                fh.write(line + "\n")
            else:
                fh.write(json.dumps(line) + "\n")
    return name


def _run_main(tmp_path: Path, rows: list) -> subprocess.CompletedProcess:
    """Write rows as JSONL (Infinity allowed by default) and run the CLI."""
    ledger = tmp_path / "ledger.jsonl"
    with open(ledger, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return subprocess.run(
        [sys.executable, str(TARGET_SCRIPT), str(ledger)],
        capture_output=True, text=True)


# --- _percentile_nearest_rank: unvalidated upper q, clamped lower q ---------

def test_percentile_q_above_one_raises_index_error():
    # q == 1.0 is the valid max boundary and works
    assert MOD._percentile_nearest_rank([100, 200, 300], 1.0) == 300
    # q above 1 has no upper validation: ceil(q*n)-1 indexes past the end
    for q in (1.0001, 1.5):
        with pytest.raises(IndexError):
            MOD._percentile_nearest_rank([100, 200, 300], q)


def test_percentile_negative_q_clamped_to_first_value():
    # max(0, ceil(q*n)-1) clamps negative q to index 0: silent but defined
    assert MOD._percentile_nearest_rank([100, 200, 300], -0.5) == 100
    assert MOD._percentile_nearest_rank([100, 200, 300], -1.0) == 100


# --- _load: sort key crashes on non-numeric ts and non-object rows -----------

def test_load_non_numeric_ts_mixed_with_float_raises_type_error():
    # A string ts mixed with a float ts makes the sort key incomparable
    with pytest.raises(TypeError):
        MOD._load(_write_jsonl_lines([
            {"ts": "100", "method": "GET", "path": "/a", "latency_ms": 5.0},
            {"ts": 200.0, "method": "GET", "path": "/b", "latency_ms": 6.0},
        ]))


def test_load_non_object_json_row_raises_attribute_error():
    # A bare JSON number is valid JSON but not an object; the sort key
    # calls r.get on it and crashes the whole load
    with pytest.raises(AttributeError):
        MOD._load(_write_jsonl_lines(["42"]))


def _write_jsonl_lines(lines: list) -> str:
    """Write JSONL lines to a temp file and return its path."""
    import tempfile
    fd, name = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for line in lines:
            if isinstance(line, str):
                fh.write(line + "\n")
            else:
                fh.write(json.dumps(line) + "\n")
    return name


# --- _latency_by_path: NaN/bool latency and strict outcome/status values ------

def test_latency_nan_counts_untimed_not_in_pool():
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": "GET", "path": "/nan",
         "latency_ms": float("nan")},
    ])
    # NaN > 0.0 is False, so it is untimed but still counted in n
    assert st["GET /nan"]["n"] == 1
    assert st["GET /nan"]["untimed"] == 1
    assert st["GET /nan"]["latencies"] == []


def test_latency_bool_true_counts_as_one_millisecond():
    # bool is a subclass of int; True is accepted as 1.0 in the pool
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": "GET", "path": "/bool", "latency_ms": True},
    ])
    assert st["GET /bool"]["latencies"] == [1.0]
    assert st["GET /bool"]["untimed"] == 0


def test_string_status_code_not_counted_as_429():
    # status_code is compared with int 429; a string "429" is not counted
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": "GET", "path": "/s", "status_code": "429",
         "outcome": "error", "latency_ms": 5.0},
    ])
    assert st["GET /s"]["n429"] == 0
    assert st["GET /s"]["errors"] == 1


def test_non_error_outcome_string_not_counted_as_error():
    # Only the exact string "error" increments errors; "timeout" does not
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": "GET", "path": "/t", "outcome": "timeout",
         "status_code": 500, "latency_ms": 5.0},
    ])
    assert st["GET /t"]["errors"] == 0


def test_null_method_path_produces_literal_none_key():
    # .get returns None for an explicit null, so the key is "None None"
    # rather than the missing-key "?" placeholder
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": None, "path": None, "latency_ms": 5.0},
    ])
    assert "None None" in st
    assert "? ?" not in st


# --- main CLI: Infinity overflow, fractional truncation, missing file ---------

def test_main_infinity_latency_crashes_with_overflow_error(tmp_path):
    # p95 becomes inf and "%d" % inf raises OverflowError; the report
    # crashes instead of printing a percentile
    proc = _run_main(tmp_path, [
        {"ts": 1.0, "method": "GET", "path": "/inf",
         "latency_ms": float("inf")},
    ])
    assert proc.returncode != 0
    assert "OverflowError" in proc.stderr


def test_main_fractional_latency_percentile_prints_truncated(tmp_path):
    # p95 is 100.7 but "%d" formats it as 100; the fraction never prints
    proc = _run_main(tmp_path, [
        {"ts": 1.0, "method": "GET", "path": "/frac", "latency_ms": 100.7},
    ])
    assert proc.returncode == 0
    assert "100.7" not in proc.stdout
    table_line = next(l for l in proc.stdout.splitlines() if "/frac" in l and "|" in l)
    # p95 column (second-to-last | field) is the truncated integer
    assert table_line.split("|")[-2].strip() == "100"


def test_main_all_invalid_jsonl_reports_no_rows(tmp_path):
    # Every line malformed -> _load returns [] -> NO ROWS, rc 1
    ledger = tmp_path / "allbad.jsonl"
    ledger.write_text("not json\n{broken\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(TARGET_SCRIPT), str(ledger)],
        capture_output=True, text=True)
    assert proc.returncode == 1
    assert "NO ROWS" in proc.stdout


def test_main_missing_ledger_file_traceback(tmp_path):
    # The CLI does not handle a missing ledger; FileNotFoundError propagates
    proc = subprocess.run(
        [sys.executable, str(TARGET_SCRIPT), str(tmp_path / "nope.jsonl")],
        capture_output=True, text=True)
    assert proc.returncode != 0
    assert "FileNotFoundError" in proc.stderr


# --- _latency_by_path endpoint key aliasing -----------------------------------

def test_endpoint_key_collision_with_spaces_merged():
    # "GET /x" + "y" and "GET" + "/x y" both format to "GET /x y" and merge
    st = MOD._latency_by_path([
        {"ts": 1.0, "method": "GET /x", "path": "y", "latency_ms": 5.0},
        {"ts": 2.0, "method": "GET", "path": "/x y", "latency_ms": 7.0},
    ])
    assert len(st) == 1
    assert st["GET /x y"]["n"] == 2


# --- script structure and ASCII ------------------------------------------------

def test_file_ascii_only():
    with open(__file__, "rb") as fh:
        content = fh.read()
    try:
        content.decode("ascii")
    except UnicodeDecodeError:
        pytest.fail("Test file contains non-ASCII characters")


def test_file_guard_under_if_main():
    src = TARGET_SCRIPT.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__"' in src
    lines = src.splitlines()
    in_if_main = False
    outside = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == 'if __name__ == "__main__":':
            in_if_main = True
        elif stripped == "main()" and not in_if_main:
            outside.append(i)
    assert outside == []