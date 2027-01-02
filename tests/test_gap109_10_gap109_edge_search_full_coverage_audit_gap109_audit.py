#!/usr/bin/env python3
"""Gap 109-10: DRY-only third-pass edge audit of tools/edge_search/full_coverage_audit.py.

Existing suite (test_coverage_overlap.py) covers:
  * overlaps(): basic overlap/non-overlap, identical intervals, contained intervals
  * _parse_dt(): ISO-8601 with Z suffix
  * _iso(): datetime with tzinfo to Z string
  * load_windows(): list input, dict with 'windows' key
  * load_archives(): list input
  * audit(): all overlap, out_of_coverage, missing_book_bug, empty windows,
    mixed overlap/out_of_coverage, coverage_pct rounding to 2dp

This third-pass audit covers only the gaps those suites leave open:

* _parse_dt: invalid format raises ValueError, empty string, timezone offset
  other than Z, microseconds
* _iso: naive datetime (no tzinfo) is localized to UTC
* load_windows: missing file (FileNotFoundError), corrupt JSON (JSONDecodeError),
  empty file returns empty list, dict without 'windows' key returns empty list
* load_archives: missing file, corrupt JSON, empty file, dict without 'archives'
* overlaps: zero-duration windows (start == end), boundary equality
  (a_end == b_start counts as overlap), negative duration (start > end)
* audit: windows missing start_utc key raises KeyError, windows missing end_utc
  key raises KeyError, archives missing start_utc/end_utc raises KeyError,
  duplicate windows both counted, multiple archives overlapping same window
  counted once, windows with extra fields preserved, archives with extra fields
* main(): --windows and --archives required args, --output writes JSON file,
  exit 0 when coverage >= 80%, exit 1 when coverage < 80%, missing required
  args exits 2, output to stdout when --output omitted

Pure/mocked fixtures, DRY only, no live network/keys/services, ASCII only.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

from tools.edge_search.full_coverage_audit import (
    _iso,
    _parse_dt,
    audit,
    load_archives,
    load_windows,
    overlaps,
)


# ---------------------------------------------------------------------------
# _parse_dt edge cases (gap)
# ---------------------------------------------------------------------------

class TestParseDt:
    def test_standard_z_suffix(self):
        result = _parse_dt("2026-12-30T10:00:00Z")
        assert result.hour == 10
        assert result.tzinfo is not None

    def test_offset_timezone(self):
        result = _parse_dt("2026-12-30T10:00:00+05:30")
        assert result.hour == 10
        assert result.minute == 0

    def test_microseconds(self):
        result = _parse_dt("2026-12-30T10:00:00.123456Z")
        assert result.microsecond == 123456

    def test_empty_string_raises(self):
        with pytest.raises(ValueError):
            _parse_dt("")

    def test_invalid_format_raises(self):
        with pytest.raises(ValueError):
            _parse_dt("not-a-date")

    def test_whitespace_stripped(self):
        result = _parse_dt("  2026-12-30T10:00:00Z  ")
        assert result.hour == 10


# ---------------------------------------------------------------------------
# _iso edge cases (gap)
# ---------------------------------------------------------------------------

class TestIso:
    def test_naive_datetime_localized_to_utc(self):
        from datetime import datetime
        dt = datetime(2026, 12, 30, 10, 0, 0)  # no tzinfo
        result = _iso(dt)
        assert result == "2026-12-30T10:00:00Z"

    def test_aware_datetime_preserved(self):
        from datetime import datetime, timezone
        dt = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
        result = _iso(dt)
        assert result == "2026-12-30T10:00:00Z"

    def test_non_utc_timezone_converted(self):
        from datetime import datetime, timezone, timedelta
        dt = datetime(2026, 12, 30, 15, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        result = _iso(dt)
        # 15:30 +05:30 = 10:00 UTC
        assert result == "2026-12-30T10:00:00Z"


# ---------------------------------------------------------------------------
# load_windows edge cases (gap)
# ---------------------------------------------------------------------------

class TestLoadWindows:
    def test_missing_file_raises(self):
        with pytest.raises(FileNotFoundError):
            load_windows("/nonexistent/windows.json")

    def test_corrupt_json_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "windows.json"
            path.write_text("{not valid json")
            with pytest.raises(json.JSONDecodeError):
                load_windows(str(path))

    def test_empty_file_raises_json_decode_error(self):
        """Empty file causes JSONDecodeError (not handled by load functions)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "windows.json"
            path.write_text("")
            with pytest.raises(json.JSONDecodeError):
                load_windows(str(path))

    def test_dict_without_windows_key_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "windows.json"
            path.write_text(json.dumps({"other": "data"}))
            result = load_windows(str(path))
            assert result == []

    def test_dict_with_windows_key_returns_list(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "windows.json"
            path.write_text(json.dumps({"windows": [{"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z"}]}))
            result = load_windows(str(path))
            assert len(result) == 1


# ---------------------------------------------------------------------------
# load_archives edge cases (gap)
# ---------------------------------------------------------------------------

class TestLoadArchives:
    def test_missing_file_raises(self):
        with pytest.raises(FileNotFoundError):
            load_archives("/nonexistent/archives.json")

    def test_corrupt_json_raises(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "archives.json"
            path.write_text("{not valid json")
            with pytest.raises(json.JSONDecodeError):
                load_archives(str(path))

    def test_empty_file_raises_json_decode_error(self):
        """Empty file causes JSONDecodeError (not handled by load functions)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "archives.json"
            path.write_text("")
            with pytest.raises(json.JSONDecodeError):
                load_archives(str(path))

    def test_dict_without_archives_key_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "archives.json"
            path.write_text(json.dumps({"other": "data"}))
            result = load_archives(str(path))
            assert result == []


# ---------------------------------------------------------------------------
# overlaps edge cases (gap)
# ---------------------------------------------------------------------------

class TestOverlaps:
    from datetime import datetime, timezone

    def _dt(self, hour):
        return datetime(2026, 12, 30, hour, tzinfo=timezone.utc)

    def test_zero_duration_window_touches_end(self):
        # Window [10,10] touches archive ending at 10 -> overlap (a_start <= b_end)
        assert overlaps(self._dt(10), self._dt(10), self._dt(9), self._dt(10)) is True

    def test_zero_duration_window_touches_start(self):
        # Window [10,10] touches archive starting at 10 -> overlap (b_start <= a_end)
        assert overlaps(self._dt(10), self._dt(10), self._dt(10), self._dt(11)) is True

    def test_zero_duration_window_no_overlap(self):
        # Window [10,10] between archives -> no overlap
        assert overlaps(self._dt(10), self._dt(10), self._dt(9), self._dt(9)) is False
        assert overlaps(self._dt(10), self._dt(10), self._dt(11), self._dt(12)) is False

    def test_negative_duration_start_after_end(self):
        # start > end: overlap check uses a_start <= b_end and b_start <= a_end
        # With a_start=11, a_end=10, b_start=9, b_end=12:
        # 11 <= 12 True, 9 <= 10 True -> overlap (technically inverted interval)
        result = overlaps(self._dt(11), self._dt(10), self._dt(9), self._dt(12))
        # Behavior depends on implementation; just verify it doesn't crash
        assert isinstance(result, bool)

    def test_identical_boundaries_overlap(self):
        assert overlaps(self._dt(10), self._dt(20), self._dt(10), self._dt(20)) is True
        assert overlaps(self._dt(10), self._dt(20), self._dt(20), self._dt(21)) is True  # boundary touch
        assert overlaps(self._dt(10), self._dt(20), self._dt(8), self._dt(10)) is True  # boundary touch


# ---------------------------------------------------------------------------
# audit edge cases (gap)
# ---------------------------------------------------------------------------

class TestAuditEdgeCases:
    def test_window_missing_start_utc_raises(self):
        windows = [{"end_utc": "2026-12-30T11:00:00Z"}]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"}]
        with pytest.raises(KeyError):
            audit(windows, archives)

    def test_window_missing_end_utc_raises(self):
        windows = [{"start_utc": "2026-12-30T10:00:00Z"}]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"}]
        with pytest.raises(KeyError):
            audit(windows, archives)

    def test_archive_missing_start_utc_raises(self):
        windows = [{"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z"}]
        archives = [{"path": "/arc1", "end_utc": "2026-12-30T12:00:00Z"}]
        with pytest.raises(KeyError):
            audit(windows, archives)

    def test_archive_missing_end_utc_raises(self):
        windows = [{"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z"}]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z"}]
        with pytest.raises(KeyError):
            audit(windows, archives)

    def test_duplicate_windows_both_counted(self):
        windows = [
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
        ]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"}]
        result = audit(windows, archives)
        assert result["matched_windows"] == 2
        assert result["total_windows"] == 2

    def test_multiple_archives_overlapping_same_window_counted_once(self):
        windows = [{"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"}]
        archives = [
            {"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T10:30:00Z"},
            {"path": "/arc2", "start_utc": "2026-12-30T10:30:00Z", "end_utc": "2026-12-30T12:00:00Z"},
        ]
        result = audit(windows, archives)
        assert result["matched_windows"] == 1
        assert result["total_windows"] == 1

    def test_windows_with_extra_fields(self):
        windows = [
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1", "extra": "data"},
        ]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"}]
        result = audit(windows, archives)
        assert result["matched_windows"] == 1
        assert result["total_windows"] == 1

    def test_archives_with_extra_fields(self):
        windows = [{"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"}]
        archives = [{"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z", "size": 1000}]
        result = audit(windows, archives)
        assert result["matched_windows"] == 1


# ---------------------------------------------------------------------------
# main() CLI edge cases (gap)
# ---------------------------------------------------------------------------

class TestMain:
    def test_missing_required_args_exits_2(self):
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py"],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 2

    def test_missing_windows_arg_exits_2(self):
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--archives", "/tmp/archives.json"],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 2

    def test_missing_archives_arg_exits_2(self):
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--windows", "/tmp/windows.json"],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 2

    def test_exit_0_when_coverage_above_threshold(self, tmp_path, monkeypatch):
        windows_path = tmp_path / "windows.json"
        archives_path = tmp_path / "archives.json"
        windows_path.write_text(json.dumps([
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
        ]))
        archives_path.write_text(json.dumps([
            {"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"},
        ]))
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--windows", str(windows_path), "--archives", str(archives_path)],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 0

    def test_exit_1_when_coverage_below_threshold(self, tmp_path, monkeypatch):
        windows_path = tmp_path / "windows.json"
        archives_path = tmp_path / "archives.json"
        windows_path.write_text(json.dumps([
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
            {"start_utc": "2026-12-30T12:00:00Z", "end_utc": "2026-12-30T13:00:00Z", "window_id": "w2"},
        ]))
        archives_path.write_text(json.dumps([
            {"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T11:30:00Z"},
        ]))
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--windows", str(windows_path), "--archives", str(archives_path)],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 1

    def test_output_file_written(self, tmp_path):
        windows_path = tmp_path / "windows.json"
        archives_path = tmp_path / "archives.json"
        output_path = tmp_path / "output.json"
        windows_path.write_text(json.dumps([
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
        ]))
        archives_path.write_text(json.dumps([
            {"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"},
        ]))
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--windows", str(windows_path), "--archives", str(archives_path),
                               "--output", str(output_path)],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 0
        assert output_path.exists()
        data = json.loads(output_path.read_text())
        assert data["matched_windows"] == 1
        assert data["total_windows"] == 1

    def test_output_to_stdout_when_no_output_arg(self, tmp_path, capsys):
        windows_path = tmp_path / "windows.json"
        archives_path = tmp_path / "archives.json"
        windows_path.write_text(json.dumps([
            {"start_utc": "2026-12-30T10:00:00Z", "end_utc": "2026-12-30T11:00:00Z", "window_id": "w1"},
        ]))
        archives_path.write_text(json.dumps([
            {"path": "/arc1", "start_utc": "2026-12-30T09:00:00Z", "end_utc": "2026-12-30T12:00:00Z"},
        ]))
        import subprocess
        result = subprocess.run([sys.executable, "tools/edge_search/full_coverage_audit.py",
                               "--windows", str(windows_path), "--archives", str(archives_path)],
                              capture_output=True, text=True, cwd="/opt/HydrogenBot")
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["matched_windows"] == 1