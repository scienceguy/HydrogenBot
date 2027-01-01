"""Tests for scripts/growth_rate_alarm.py (GAP59-09).

Verifies growth_rate_alarm: core logic, boundaries, malformed/empty input,
pure/mocked fixtures.
Target scope: scripts/growth_rate_alarm.py.

Pure fixtures, no live network/keys/services.
"""
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch, mock_open, MagicMock

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import growth_rate_alarm as gra


# ---------------------------------------------------------------------------
# Fixtures / constants
# ---------------------------------------------------------------------------

SAMPLE_INTERVAL_S = gra.SAMPLE_INTERVAL_S
MIN_GROWTH_RATE_MB_MIN = gra.MIN_GROWTH_RATE_MB_MIN
MIN_SUSTAINED_MIN = gra.MIN_SUSTAINED_MIN
WINDOW_SAMPLES = gra.WINDOW_SAMPLES


# ---------------------------------------------------------------------------
# get_plane_size_mb tests
# ---------------------------------------------------------------------------

class TestGetPlaneSizeMb:
    def test_nonexistent_dir_returns_zero(self, tmp_path, monkeypatch):
        # os.walk on a missing dir yields nothing (no OSError), so total = 0
        missing = tmp_path / "does_not_exist"
        monkeypatch.setattr(gra, "RECORDER_DIR", str(missing))
        assert gra.get_plane_size_mb() == 0.0

    def test_empty_dir_returns_zero(self, tmp_path, monkeypatch):
        d = tmp_path / "empty_dir"
        d.mkdir()
        monkeypatch.setattr(gra, "RECORDER_DIR", str(d))
        assert gra.get_plane_size_mb() == 0.0

    def test_returns_size_in_mb(self, tmp_path, monkeypatch):
        d = tmp_path / "recorder_dir"
        d.mkdir()
        (d / "a.txt").write_bytes(b"x" * 1024 * 1024)   # 1 MB
        (d / "b.txt").write_bytes(b"y" * 2 * 1024 * 1024)  # 2 MB
        monkeypatch.setattr(gra, "RECORDER_DIR", str(d))
        result = gra.get_plane_size_mb()
        assert abs(result - 3.0) < 0.01

    def test_returns_total_of_all_files(self, tmp_path, monkeypatch):
        d = tmp_path / "recorder_dir"
        d.mkdir()
        (d / "a.txt").write_bytes(b"x" * 1048576)   # 1 MiB
        monkeypatch.setattr(gra, "RECORDER_DIR", str(d))
        result = gra.get_plane_size_mb()
        assert abs(result - 1.0) < 0.01

    def test_recursive_walk(self, tmp_path, monkeypatch):
        d = tmp_path / "recorder_dir"
        sub = d / "sub"
        sub.mkdir(parents=True)
        (d / "top.txt").write_bytes(b"x" * 1024 * 1024)
        (sub / "deep.txt").write_bytes(b"y" * 1024 * 1024)
        monkeypatch.setattr(gra, "RECORDER_DIR", str(d))
        result = gra.get_plane_size_mb()
        assert abs(result - 2.0) < 0.01


# ---------------------------------------------------------------------------
# sample_plane_sizes tests
# ---------------------------------------------------------------------------

class TestSamplePlaneSizes:
    def test_returns_n_samples(self, monkeypatch):
        sizes = [1.0, 2.0, 3.0]
        call_count = [0]
        def fake_get_size():
            call_count[0] += 1
            return sizes[call_count[0] - 1]
        monkeypatch.setattr(gra, "get_plane_size_mb", fake_get_size)
        slept = []
        monkeypatch.setattr(gra.time, "sleep", lambda s: slept.append(s))
        result = gra.sample_plane_sizes(3)
        assert result == sizes
        assert call_count[0] == 3
        assert slept == [30.0, 30.0]  # sleep between, not after last

    def test_single_sample_no_sleep(self, monkeypatch):
        monkeypatch.setattr(gra, "get_plane_size_mb", lambda: 5.0)
        slept = []
        monkeypatch.setattr(gra.time, "sleep", lambda s: slept.append(s))
        result = gra.sample_plane_sizes(1)
        assert result == [5.0]
        assert slept == []

    def test_none_values_propagate(self, monkeypatch):
        sizes = [1.0, None, 3.0]
        call_count = [0]
        def fake_get_size():
            call_count[0] += 1
            return sizes[call_count[0] - 1]
        monkeypatch.setattr(gra, "get_plane_size_mb", fake_get_size)
        monkeypatch.setattr(gra.time, "sleep", lambda s: None)
        result = gra.sample_plane_sizes(3)
        assert result == sizes


# ---------------------------------------------------------------------------
# calculate_growth_rates tests
# ---------------------------------------------------------------------------

class TestCalculateGrowthRates:
    def test_empty_returns_empty(self):
        assert gra.calculate_growth_rates([]) == []

    def test_single_returns_empty(self):
        assert gra.calculate_growth_rates([5.0]) == []

    def test_two_samples_one_rate(self):
        # delta = 1.0 MB over 30s = 2.0 MB/min
        rates = gra.calculate_growth_rates([10.0, 11.0])
        assert rates == [2.0]

    def test_multiple_rates(self):
        rates = gra.calculate_growth_rates([10.0, 11.0, 13.0, 13.0])
        assert rates == [2.0, 4.0, 0.0]

    def test_none_in_middle(self):
        rates = gra.calculate_growth_rates([10.0, None, 13.0])
        assert rates == [None, None]

    def test_none_at_start(self):
        rates = gra.calculate_growth_rates([None, 10.0, 11.0])
        assert rates == [None, 2.0]

    def test_negative_rate(self):
        rates = gra.calculate_growth_rates([10.0, 9.0])
        assert rates == [-2.0]


# ---------------------------------------------------------------------------
# moving_average_rates tests
# ---------------------------------------------------------------------------

class TestMovingAverageRates:
    def test_empty_returns_none(self):
        assert gra.moving_average_rates([], 4) is None

    def test_single_valid_returns_none(self):
        assert gra.moving_average_rates([5.0], 4) is None

    def test_all_none_returns_none(self):
        assert gra.moving_average_rates([None, None, None], 4) is None

    def test_two_valid_averages(self):
        assert gra.moving_average_rates([4.0, 6.0], 4) == 5.0

    def test_window_clamps_to_available(self):
        rates = [None, 4.0, 6.0, 8.0]
        assert gra.moving_average_rates(rates, 4) == 6.0

    def test_uses_last_window_only(self):
        rates = [1.0, 2.0, 3.0, 100.0, 200.0]
        assert gra.moving_average_rates(rates, 2) == 150.0

    def test_filters_none_in_window(self):
        rates = [None, None, 10.0, 20.0]
        assert gra.moving_average_rates(rates, 4) == 15.0


# ---------------------------------------------------------------------------
# classify_phase tests
# ---------------------------------------------------------------------------

class TestClassifyPhase:
    def test_avg_none_unknown(self):
        phase, action, alarm = gra.classify_phase(None, 0, 0)
        assert phase == "UNKNOWN"
        assert action == "cannot compute"
        assert alarm is False

    def test_negative_rate_reaping(self):
        phase, action, alarm = gra.classify_phase(-5.0, 0, 0)
        assert phase == "REAPING"
        assert action == "export reaping - plane shrinking"
        assert alarm is False

    def test_zero_rate_recording(self):
        phase, action, alarm = gra.classify_phase(0.0, 0, 0)
        assert phase == "RECORDING"
        assert "0.0 MB/min" in action
        assert alarm is False

    def test_positive_below_threshold_recording(self):
        phase, action, alarm = gra.classify_phase(5.0, 0, 0)
        assert phase == "RECORDING"
        assert "5.0 MB/min" in action
        assert alarm is False

    def test_rate_at_threshold_not_freeze_when_unsustained(self):
        phase, action, alarm = gra.classify_phase(10.0, 3, 5)
        assert phase == "RECORDING (transient)"
        assert alarm is False

    def test_rate_above_threshold_sustained_freeze(self):
        min_samples = max(2, int(MIN_SUSTAINED_MIN * 60 / SAMPLE_INTERVAL_S))
        phase, action, alarm = gra.classify_phase(15.0, min_samples, min_samples)
        assert phase == "FREEZE"
        assert alarm is True
        assert "freeze detected" in action

    def test_rate_above_threshold_just_below_min_samples(self):
        min_samples = max(2, int(MIN_SUSTAINED_MIN * 60 / SAMPLE_INTERVAL_S))
        phase, action, alarm = gra.classify_phase(15.0, min_samples - 1, min_samples)
        assert phase == "RECORDING (transient)"
        assert alarm is False

    def test_min_samples_is_ten(self):
        min_samples = max(2, int(MIN_SUSTAINED_MIN * 60 / SAMPLE_INTERVAL_S))
        assert min_samples == 10

    def test_high_rate_no_alarm_when_unsustained(self):
        phase, action, alarm = gra.classify_phase(100.0, 5, 10)
        assert phase == "RECORDING (transient)"
        assert alarm is False


# ---------------------------------------------------------------------------
# constants tests
# ---------------------------------------------------------------------------

class TestConstants:
    def test_min_growth_rate(self):
        assert MIN_GROWTH_RATE_MB_MIN == 10.0

    def test_min_sustained_min(self):
        assert MIN_SUSTAINED_MIN == 5

    def test_sample_interval(self):
        assert SAMPLE_INTERVAL_S == 30

    def test_window_samples(self):
        assert WINDOW_SAMPLES == 4


# ---------------------------------------------------------------------------
# main tests (mocked)
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_reaping_no_alarm(self, monkeypatch, capsys):
        sizes = [100.0, 99.0, 98.0, 97.0, 96.0]
        call_count = [0]
        def fake_get_size():
            call_count[0] += 1
            return sizes[min(call_count[0] - 1, 4)]
        monkeypatch.setattr(gra, "get_plane_size_mb", fake_get_size)
        monkeypatch.setattr(gra.time, "sleep", lambda s: None)
        monkeypatch.setattr(os.path, "exists", lambda p: False)
        gra.main()
        captured = capsys.readouterr()
        assert "Phase:" in captured.err

    def test_main_freeze_writes_flag(self, monkeypatch, tmp_path):
        sizes = [100.0 + i * 15 for i in range(12)]
        call_count = [0]
        def fake_get_size():
            call_count[0] += 1
            return sizes[min(call_count[0] - 1, 11)]
        monkeypatch.setattr(gra, "get_plane_size_mb", fake_get_size)
        monkeypatch.setattr(gra.time, "sleep", lambda s: None)

        flag_file = tmp_path / ".hydrogenbot_growth_alerted"
        original_exists = os.path.exists
        def fake_exists(p):
            if p == "/tmp/.hydrogenbot_growth_alerted":
                return flag_file.exists()
            return original_exists(p)
        monkeypatch.setattr(os.path, "exists", fake_exists)

        written = []
        original_open = open
        def fake_open(file, mode='r', *args, **kwargs):
            if file == "/tmp/.hydrogenbot_growth_alerted" and 'w' in mode:
                written.append(file)
                return original_open(flag_file, mode, *args, **kwargs)
            return original_open(file, mode, *args, **kwargs)
        monkeypatch.setattr("builtins.open", fake_open)

        gra.main()
        assert len(written) >= 1

    def test_main_prints_summary(self, monkeypatch, capsys):
        sizes = [100.0, 101.0, 102.0, 103.0, 104.0]
        call_count = [0]
        def fake_get_size():
            call_count[0] += 1
            return sizes[min(call_count[0] - 1, 4)]
        monkeypatch.setattr(gra, "get_plane_size_mb", fake_get_size)
        monkeypatch.setattr(gra.time, "sleep", lambda s: None)
        monkeypatch.setattr(os.path, "exists", lambda p: False)
        gra.main()
        captured = capsys.readouterr()
        err = captured.err
        assert "Phase:" in err
        assert "Average growth rate:" in err
        assert "Action:" in err


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
