#!/usr/bin/env python3
"""GAP109-15: DRY-only edge audit for tools/polymarket_endpoint_latency.py.

Covers uncovered gaps identified from existing test suite test_polymarket_us_latency.py:

Gaps filled by this audit:
- _percentile_nearest_rank: empty list, all None values, single value, large sample
- _load: empty file, malformed JSON lines, missing 'ts' key, whitespace only
- _latency_by_path: missing 'method'/'path' (uses '?'), negative latency_ms, non-numeric latency
- main: empty ledger file, large latency values (>10000ms), mixed success/error rows
- slow_500/slow_1000 thresholds: boundary testing at exactly 500ms and 1000ms

All tests are DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path("/opt/HydrogenBot")
TARGET_SCRIPT = REPO_ROOT / "tools" / "polymarket_endpoint_latency.py"


def _load_module():
    """Load polymarket_endpoint_latency module from file."""
    spec = importlib.util.spec_from_file_location("polymarket_endpoint_latency", TARGET_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ==============================================================================
# _percentile_nearest_rank edge cases
# ==============================================================================

def test_percentile_empty_list():
    """_percentile_nearest_rank returns None for empty list."""
    mod = _load_module()
    result = mod._percentile_nearest_rank([], 0.95)
    assert result is None


def test_percentile_none_values_filtered():
    """_percentile_nearest_rank should filter out None values."""
    mod = _load_module()
    result = mod._percentile_nearest_rank([None, None, None], 0.95)
    assert result is None


def test_percentile_mixed_none_and_values():
    """_percentile_nearest_rank should handle mixed None and values."""
    mod = _load_module()
    # After filtering None, values = [100, 200, 300]
    result = mod._percentile_nearest_rank([None, 100, None, 200, 300, None], 0.95)
    # 3 values, ceil(0.95*3)-1 = 2 -> 300
    assert result == 300


def test_percentile_single_value():
    """_percentile_nearest_rank should work with single value."""
    mod = _load_module()
    result = mod._percentile_nearest_rank([500], 0.95)
    assert result == 500


def test_percentile_zero_percentile():
    """_percentile_nearest_rank with q=0 should return first value."""
    mod = _load_module()
    result = mod._percentile_nearest_rank([100, 200, 300], 0.0)
    # ceil(0*3)-1 = 0 -> first index -> 100
    assert result == 100


def test_percentile_large_sample():
    """_percentile_nearest_rank should handle large sample correctly."""
    mod = _load_module()
    values = list(range(1, 1001))  # 1000 values
    result = mod._percentile_nearest_rank(values, 0.95)
    # ceil(0.95*1000)-1 = 949 -> value at index 949 is 950
    assert result == 950


def test_percentile_p50_median():
    """_percentile_nearest_rank with q=0.50 gives median-like value."""
    mod = _load_module()
    values = [1, 2, 3, 4, 5]
    result = mod._percentile_nearest_rank(values, 0.50)
    # ceil(0.5*5)-1 = 2 -> index 2 -> 3
    assert result == 3


# ==============================================================================
# _load edge cases
# ==============================================================================

def test_load_empty_file():
    """_load should return empty list for empty file."""
    mod = _load_module()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        f.write('')
        f.flush()
        name = f.name
    try:
        result = mod._load(name)
        assert result == []
    finally:
        os.unlink(name)


def test_load_whitespace_only():
    """_load should skip whitespace-only lines."""
    mod = _load_module()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        f.write('\n\n  \n\t\n')
        f.flush()
        name = f.name
    try:
        result = mod._load(name)
        assert result == []
    finally:
        os.unlink(name)


def test_load_malformed_json_line():
    """_load should skip invalid JSON lines."""
    mod = _load_module()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        f.write('{"valid": true}\n')
        f.write('not json at all\n')
        f.write('{"also_valid": false}\n')
        f.flush()
        name = f.name
    try:
        result = mod._load(name)
        assert len(result) == 2
        assert result[0]["valid"] is True
        assert result[1]["also_valid"] is False
    finally:
        os.unlink(name)


def test_load_missing_ts_key():
    """_load should handle rows without 'ts' key."""
    mod = _load_module()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        f.write('{"method": "GET", "path": "/test"}\n')
        f.flush()
        name = f.name
    try:
        result = mod._load(name)
        assert len(result) == 1
        # Rows without ts get ts=0.0 from the key function
    finally:
        os.unlink(name)


def test_load_mixed_valid_invalid():
    """_load should handle mix of valid and invalid rows."""
    mod = _load_module()
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        f.write('{"ts": 100.0, "method": "GET", "path": "/a"}\n')
        f.write('invalid json\n')
        f.write('  \n')  # whitespace
        f.write('{"ts": 200.0, "method": "POST", "path": "/b"}\n')
        f.flush()
        name = f.name
    try:
        result = mod._load(name)
        assert len(result) == 2
    finally:
        os.unlink(name)


# ==============================================================================
# _latency_by_path edge cases
# ==============================================================================

def test_latency_by_path_missing_keys():
    """_latency_by_path should use '?' for missing method/path."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "latency_ms": 100.0},  # no method/path
        {"ts": 2.0, "method": "GET", "latency_ms": 200.0},  # no path
        {"ts": 3.0, "path": "/test", "latency_ms": 300.0},  # no method
    ]
    result = mod._latency_by_path(rows)
    # First row gets "? ?"
    assert "? ?" in result
    # Rows without latency_ms don't add to latencies pool
    assert len(result["? ?"]["latencies"]) == 1


def test_latency_by_path_negative_latency():
    """_latency_by_path should ignore negative latency values."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": -50.0},  # negative
        {"ts": 2.0, "method": "GET", "path": "/a", "latency_ms": 100.0},  # positive
    ]
    result = mod._latency_by_path(rows)
    # Negative values filtered out
    assert len(result["GET /a"]["latencies"]) == 1
    assert result["GET /a"]["latencies"][0] == 100.0


def test_latency_by_path_non_numeric_latency():
    """_latency_by_path should handle non-numeric latency_ms."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": "not a number"},
        {"ts": 2.0, "method": "GET", "path": "/a", "latency_ms": 100.0},
    ]
    result = mod._latency_by_path(rows)
    assert len(result["GET /a"]["latencies"]) == 1


def test_latency_by_path_slow_500_boundary():
    """_latency_by_path should count >500ms correctly at boundary."""
    mod = _load_module()
    # Exactly 500ms should NOT count as slow
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": 500.0},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /a"]["slow_500"] == 0

    # Just over 500ms should count
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": 500.001},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /a"]["slow_500"] == 1


def test_latency_by_path_slow_1000_boundary():
    """_latency_by_path should count >1000ms correctly at boundary."""
    mod = _load_module()
    # Exactly 1000ms should NOT count as slow
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": 1000.0},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /a"]["slow_1000"] == 0

    # Just over 1000ms should count
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/a", "latency_ms": 1000.001},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /a"]["slow_1000"] == 1


# ==============================================================================
# main CLI edge cases
# ==============================================================================

def test_main_empty_ledger_file(tmp_path):
    """main should return 1 for empty ledger file."""
    ledger = tmp_path / "empty.jsonl"
    ledger.write_text('')
    result = subprocess.run(
        ['python3', str(TARGET_SCRIPT), str(ledger)],
        capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "NO ROWS" in result.stdout


def test_main_large_latency_values(tmp_path):
    """main should handle latency values > 10000ms."""
    ledger = tmp_path / "latency.jsonl"
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/test", "authenticated": False,
         "outcome": "success", "status_code": None, "error_type": None, "latency_ms": 15000.0},
        {"ts": 2.0, "method": "GET", "path": "/test", "authenticated": False,
         "outcome": "success", "status_code": None, "error_type": None, "latency_ms": 20000.0},
    ]
    with open(ledger, 'w') as f:
        for row in rows:
            f.write(json.dumps(row) + '\n')
    result = subprocess.run(
        ['python3', str(TARGET_SCRIPT), str(ledger)],
        capture_output=True, text=True
    )
    assert result.returncode == 0
    # Should show slow_500=2, slow_1000=2
    assert "slow_500=2" in result.stdout
    assert "slow_1000=2" in result.stdout


def test_main_mixed_outcomes(tmp_path):
    """main should handle mix of success and error rows correctly."""
    ledger = tmp_path / "latency.jsonl"
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/test", "authenticated": False,
         "outcome": "success", "status_code": None, "error_type": None, "latency_ms": 100.0},
        {"ts": 2.0, "method": "GET", "path": "/test", "authenticated": False,
         "outcome": "error", "status_code": 500, "error_type": "ServerError", "latency_ms": 200.0},
        {"ts": 3.0, "method": "POST", "path": "/create", "authenticated": True,
         "outcome": "success", "status_code": 200, "error_type": None, "latency_ms": 300.0},
    ]
    with open(ledger, 'w') as f:
        for row in rows:
            f.write(json.dumps(row) + '\n')
    result = subprocess.run(
        ['python3', str(TARGET_SCRIPT), str(ledger)],
        capture_output=True, text=True
    )
    assert result.returncode == 0
    # Check counts
    assert "errors=1" in result.stdout
    # GET /test has 2 rows, POST /create has 1
    lines = result.stdout.split('\n')


# ==============================================================================
# _latency_by_path additional edge cases
# ==============================================================================

def test_latency_by_path_empty_rows():
    """_latency_by_path should return default structure for empty input."""
    mod = _load_module()
    result = mod._latency_by_path([])
    assert result == {}


def test_latency_by_path_all_errors():
    """_latency_by_path should handle rows with all errors."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/fail", "outcome": "error",
         "status_code": 500, "latency_ms": 100.0},
        {"ts": 2.0, "method": "GET", "path": "/fail", "outcome": "error",
         "status_code": 503, "latency_ms": 200.0},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /fail"]["errors"] == 2
    assert result["GET /fail"]["n"] == 2
    assert len(result["GET /fail"]["latencies"]) == 2


# ==============================================================================
# 429 counting
# ==============================================================================

def test_latency_by_path_429_counting():
    """_latency_by_path should count 429 status codes correctly."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/test", "status_code": 429, "latency_ms": 50.0},
        {"ts": 2.0, "method": "GET", "path": "/test", "status_code": 429, "latency_ms": 100.0},
        {"ts": 3.0, "method": "GET", "path": "/test", "status_code": 200, "latency_ms": 150.0},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /test"]["n429"] == 2
    assert result["GET /test"]["n"] == 3


def test_latency_by_path_untimed_zero_latency():
    """_latency_by_path should count zero latency as untimed (cache hit)."""
    mod = _load_module()
    rows = [
        {"ts": 1.0, "method": "GET", "path": "/test", "latency_ms": 0.0},  # cache hit
        {"ts": 2.0, "method": "GET", "path": "/test", "latency_ms": 100.0},
    ]
    result = mod._latency_by_path(rows)
    assert result["GET /test"]["untimed"] == 1
    assert result["GET /test"]["n"] == 2


# ==============================================================================
# script structure validation
# ==============================================================================

def test_script_guarded_under_if_main():
    """main() is only called under if __name__ == '__main__' (no top-level exec)."""
    src = TARGET_SCRIPT.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__"' in src
    # main() should NOT be called at module top level (no bare main() outside if block)
    lines = src.splitlines()
    in_if_main = False
    main_calls_outside = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == 'if __name__ == "__main__":':
            in_if_main = True
        elif stripped == "main()" and not in_if_main:
            main_calls_outside.append(i)
    # main() should only appear inside if __name__ block
    assert len(main_calls_outside) == 0, (
        f"main() called at top level on lines: {main_calls_outside}"
    )


# ==============================================================================
# ASCII Compliance
# ==============================================================================

def test_file_ascii_only():
    """Test file should contain only ASCII characters."""
    with open(__file__, 'rb') as f:
        content = f.read()
    try:
        content.decode('ascii')
    except UnicodeDecodeError:
        pytest.fail("Test file contains non-ASCII characters")


# Run via: .venv/bin/python -m pytest tests/test_gap109_15_gap109_polymarket_endpoint_latency_gap109_audit.py -q
# Expected: all tests pass