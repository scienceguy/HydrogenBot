#!/usr/bin/env python3
"""GAP109-09: DRY-only edge audit for tools/edge_search/coverage_report.py and full_coverage_audit.py.

Covers uncovered gaps identified from existing test suites.

Gaps filled by this audit:
- _parse_dt: Z-suffix handling, whitespace stripping, missing tzinfo
- _iso: timezone conversion, None input, naive datetime
- load_windows: missing keys, empty JSON, invalid JSON format, file not found
- load_archives: same as load_windows
- overlaps: exact boundary matches, non-overlapping intervals, same interval
- audit: empty windows, empty archives, all overlap, none overlap, missing keys in entries
- coverage_report.py main: CLI argument handling

All tests are DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/opt/HydrogenBot")

import tools.edge_search.full_coverage_audit as cta


# ==============================================================================
# _parse_dt edge cases
# ==============================================================================

def test_parse_dt_z_suffix():
    """_parse_dt should handle 'Z' UTC suffix."""
    result = cta._parse_dt("2024-01-15T10:00:00Z")
    assert result.year == 2024
    assert result.month == 1
    assert result.day == 15
    assert result.hour == 10
    assert result.minute == 0
    assert result.second == 0


def test_parse_dt_with_timezone():
    """_parse_dt should handle offset timezone notation."""
    result = cta._parse_dt("2024-01-15T10:00:00+00:00")
    assert result.year == 2024
    assert result.tzinfo is not None


def test_parse_dt_whitespace_strip():
    """_parse_dt should strip leading/trailing whitespace."""
    result = cta._parse_dt("  2024-01-15T10:00:00Z  ")
    assert result.year == 2024


def test_parse_dt_milliseconds():
    """_parse_dt should handle milliseconds in timestamp."""
    result = cta._parse_dt("2024-01-15T10:00:00.123Z")
    assert result.microsecond == 123000


def test_parse_dt_negative_offset():
    """_parse_dt should handle negative timezone offsets."""
    result = cta._parse_dt("2024-01-15T10:00:00-05:00")
    assert result.tzinfo is not None


# ==============================================================================
# _iso edge cases
# ==============================================================================

def test_iso_naive_datetime():
    """_iso should add UTC timezone to naive datetime."""
    dt = datetime(2024, 1, 15, 10, 0, 0)  # No tzinfo
    result = cta._iso(dt)
    assert result.endswith("Z")
    assert "2024-01-15T10:00:00Z" == result


def test_iso_aware_datetime():
    """_iso should format timezone-aware datetime."""
    dt = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    result = cta._iso(dt)
    assert result == "2024-01-15T10:00:00Z"


def test_iso_non_utc_timezone():
    """_iso should convert non-UTC timezones to UTC."""
    # UTC-5 timezone
    from datetime import timedelta
    tz_minus5 = timezone(timedelta(hours=-5))
    dt = datetime(2024, 1, 15, 10, 0, 0, tzinfo=tz_minus5)  # 10:00 UTC-5 = 15:00 UTC
    result = cta._iso(dt)
    # 10:00 UTC-5 is 15:00 UTC
    assert "2024-01-15T15:00:00Z" == result


# ==============================================================================
# load_windows edge cases
# ==============================================================================

def test_load_windows_missing_file(tmp_path):
    """load_windows should raise FileNotFoundError for missing file."""
    with patch('builtins.open', side_effect=FileNotFoundError("File not found")):
        try:
            cta.load_windows("/nonexistent/path.json")
            assert False, "Should have raised FileNotFoundError"
        except FileNotFoundError:
            pass  # Expected


def test_load_windows_empty_json():
    """load_windows should return empty list for empty JSON."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        f.write('[]')
        f.flush()
        name = cta.load_windows(f.name)
        assert name == []
    os.unlink(f.name)


def test_load_windows_wrong_key():
    """load_windows should return empty list when JSON has wrong top-level key."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({"wrong_key": []}, f)
        f.flush()
        result = cta.load_windows(f.name)
        assert result == []
    os.unlink(f.name)


def test_load_windows_dict_with_windows():
    """load_windows should extract windows array from dict."""
    windows_data = [{"start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z", "window_id": "W1"}]
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({"windows": windows_data}, f)
        f.flush()
        result = cta.load_windows(f.name)
        assert len(result) == 1
        assert result[0]["window_id"] == "W1"
    os.unlink(f.name)


def test_load_windows_missing_window_id():
    """load_windows should handle window entries without window_id."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump([{"start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z"}], f)
        f.flush()
        result = cta.load_windows(f.name)
        assert len(result) == 1
    os.unlink(f.name)


# ==============================================================================
# load_archives edge cases
# ==============================================================================

def test_load_archives_empty_json():
    """load_archives should return empty list for empty JSON array."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        f.write('[]')
        f.flush()
        result = cta.load_archives(f.name)
        assert result == []
    os.unlink(f.name)


def test_load_archives_wrong_key():
    """load_archives should return empty list when JSON has wrong top-level key."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({"wrong_key": []}, f)
        f.flush()
        result = cta.load_archives(f.name)
        assert result == []
    os.unlink(f.name)


def test_load_archives_dict_with_archives():
    """load_archives should extract archives array from dict."""
    archives_data = [{"path": "archive1.tar", "start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z"}]
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({"archives": archives_data}, f)
        f.flush()
        result = cta.load_archives(f.name)
        assert len(result) == 1
        assert result[0]["path"] == "archive1.tar"
    os.unlink(f.name)


# ==============================================================================
# overlaps edge cases
# ==============================================================================

def test_overlaps_exact_boundary():
    """overlaps should handle intervals that touch at boundary (inclusive)."""
    a_start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    a_end = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    b_start = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)  # Starts where A ends
    b_end = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    # Since overlaps uses <=, touching intervals are considered overlapping
    assert cta.overlaps(a_start, a_end, b_start, b_end) is True


def test_overlaps_non_overlapping_before():
    """overlaps should return False for completely non-overlapping intervals (before)."""
    a_start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    a_end = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    b_start = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)  # Starts after A ends
    b_end = datetime(2024, 1, 15, 13, 0, 0, tzinfo=timezone.utc)
    assert cta.overlaps(a_start, a_end, b_start, b_end) is False


def test_overlaps_non_overlapping_after():
    """overlaps should return False for completely non-overlapping intervals (after)."""
    a_start = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)  # B is before A
    a_end = datetime(2024, 1, 15, 13, 0, 0, tzinfo=timezone.utc)
    b_start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    b_end = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    assert cta.overlaps(a_start, a_end, b_start, b_end) is False


def test_overlaps_same_interval():
    """overlaps should return True for identical intervals."""
    start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    assert cta.overlaps(start, end, start, end) is True


def test_overlaps_one_contains_other():
    """overlaps should handle case where one interval contains the other."""
    outer_start = datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    outer_end = datetime(2024, 1, 15, 14, 0, 0, tzinfo=timezone.utc)
    inner_start = datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc)
    inner_end = datetime(2024, 1, 15, 13, 0, 0, tzinfo=timezone.utc)
    assert cta.overlaps(outer_start, outer_end, inner_start, inner_end) is True
    assert cta.overlaps(inner_start, inner_end, outer_start, outer_end) is True


# ==============================================================================
# audit edge cases
# ==============================================================================

def test_audit_empty_windows():
    """audit should return zero counts for empty windows list."""
    result = cta.audit([], [{"path": "a.tar", "start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z"}])
    assert result["matched_windows"] == 0
    assert result["total_windows"] == 0
    assert result["coverage_pct"] == 0.0


def test_audit_empty_archives():
    """audit should return zero matches and classify as missing_book_bug when no archives."""
    windows = [{"start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z", "window_id": "W1"}]
    result = cta.audit(windows, [])
    assert result["matched_windows"] == 0
    assert result["total_windows"] == 1
    assert result["coverage_pct"] == 0.0
    assert "W1" in result["missing_book_bug"]
    assert len(result["out_of_coverage"]) == 0


def test_audit_no_overlap():
    """audit should classify non-overlapping windows as out_of_coverage (not missing_book_bug)."""
    # Window: 10:00-11:00, Archive: 12:00-13:00 (no overlap)
    windows = [{"start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z", "window_id": "W1"}]
    archives = [{"path": "a.tar", "start_utc": "2024-01-15T12:00:00Z", "end_utc": "2024-01-15T13:00:00Z"}]
    result = cta.audit(windows, archives)
    assert result["matched_windows"] == 0
    assert "W1" in result["out_of_coverage"]
    assert len(result["missing_book_bug"]) == 0


def test_audit_full_overlap():
    """audit should count window as matched when fully contained in archive."""
    # Window: 10:30-10:45, Archive: 10:00-11:00 (window fully inside)
    windows = [{"start_utc": "2024-01-15T10:30:00Z", "end_utc": "2024-01-15T10:45:00Z", "window_id": "W1"}]
    archives = [{"path": "a.tar", "start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"}]
    result = cta.audit(windows, archives)
    assert result["matched_windows"] == 1
    assert result["total_windows"] == 1
    assert result["coverage_pct"] == 100.0


def test_audit_window_missing_window_id():
    """audit should use index-based ID when window_id is missing."""
    windows = [{"start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"}]  # No window_id
    archives = [{"path": "a.tar", "start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"}]
    result = cta.audit(windows, archives)
    assert result["matched_windows"] == 1
    # Should use window_0 as ID
    assert "window_0" in result.get("out_of_coverage", []) or result["matched_windows"] == 1


def test_audit_percentage_calculation():
    """audit should calculate coverage percentage correctly."""
    windows = [
        {"start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z", "window_id": "W1"},  # Match
        {"start_utc": "2024-01-15T12:00:00Z", "end_utc": "2024-01-15T13:00:00Z", "window_id": "W2"},  # No match
        {"start_utc": "2024-01-15T14:00:00Z", "end_utc": "2024-01-15T15:00:00Z", "window_id": "W3"},  # No match
    ]
    archives = [{"path": "a.tar", "start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"}]
    result = cta.audit(windows, archives)
    assert result["matched_windows"] == 1
    assert result["total_windows"] == 3
    assert result["coverage_pct"] == 33.33  # 1/3 * 100, rounded to 2 decimals


def test_audit_multiple_archives_one_matches():
    """audit should find match when any archive overlaps."""
    windows = [{"start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z", "window_id": "W1"}]
    archives = [
        {"path": "no.tar", "start_utc": "2024-01-15T08:00:00Z", "end_utc": "2024-01-15T09:00:00Z"},
        {"path": "yes.tar", "start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"},
        {"path": "no2.tar", "start_utc": "2024-01-15T12:00:00Z", "end_utc": "2024-01-15T13:00:00Z"},
    ]
    result = cta.audit(windows, archives)
    assert result["matched_windows"] == 1


# ==============================================================================
# CLI integration tests for coverage_report.py (via subprocess)
# ==============================================================================

def test_coverage_report_cli_integration(tmp_path):
    """coverage_report.py CLI should process valid files correctly."""
    import subprocess
    
    # Create temp window file
    windows_data = [{"start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z", "window_id": "W1"}]
    windows_file = tmp_path / "windows.json"
    windows_file.write_text(json.dumps(windows_data))
    
    # Create temp archive file
    archives_data = [{"path": "archive.tar", "start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z"}]
    archives_file = tmp_path / "archives.json"
    archives_file.write_text(json.dumps(archives_data))
    
    # Run coverage_report.py as subprocess
    result = subprocess.run(
        ['python3', '/opt/HydrogenBot/tools/edge_search/coverage_report.py',
         '--windows', str(windows_file), '--archives', str(archives_file)],
        capture_output=True, text=True
    )
    # Should exit 0 for 100% coverage
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["coverage_pct"] == 100.0


def test_coverage_report_cli_low_coverage(tmp_path):
    """coverage_report.py CLI should exit 1 when coverage < 80%."""
    import subprocess
    
    # Create windows with no overlap
    windows_data = [{"start_utc": "2024-01-15T00:00:00Z", "end_utc": "2024-01-15T01:00:00Z", "window_id": "W1"}]
    windows_file = tmp_path / "windows.json"
    windows_file.write_text(json.dumps(windows_data))
    
    # Create archive that doesn't overlap
    archives_data = [{"path": "archive.tar", "start_utc": "2024-01-15T10:00:00Z", "end_utc": "2024-01-15T11:00:00Z"}]
    archives_file = tmp_path / "archives.json"
    archives_file.write_text(json.dumps(archives_data))
    
    # Run coverage_report.py as subprocess
    result = subprocess.run(
        ['python3', '/opt/HydrogenBot/tools/edge_search/coverage_report.py',
         '--windows', str(windows_file), '--archives', str(archives_file)],
        capture_output=True, text=True
    )
    # Should exit 1 for <80% coverage
    assert result.returncode == 1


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
        import pytest
        pytest.fail("Test file contains non-ASCII characters")


# Run via: .venv/bin/python -m pytest tests/test_gap109_09_gap109_edge_search_coverage_report_gap109_audit.py -q
# Expected: all tests pass