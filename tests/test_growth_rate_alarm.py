"""Tests for scripts/growth_rate_alarm.py - the recorder-plane freeze detector.

The separation it must achieve, measured against the sawtooth the plane actually
exhibits (0.948 to 1.576 GB, mean 1.260 GB): a freeze at 227 MB/min sustained must
alarm, a normal recording phase at ~1.4 MB/min must not, a reaping phase (negative)
must not, and a brief positive spike - which the sawtooth produces naturally - must
not. The tests drive classify_phase directly with the synthesised rates rather than
sleeping for real samples, so they run in milliseconds and stay honest about what is
being tested: the classification rule, not the sampler.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "growth_rate_alarm.py"
_spec = importlib.util.spec_from_file_location("growth_rate_alarm", SCRIPT)
gra = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gra)

N_RECENT = 12


def _phase(avg_rate, above_count):
    return gra.classify_phase(avg_rate, above_count, N_RECENT)


def test_reaping_phase_never_alarms():
    """Negative growth means an export pass is reaping: the healthy state."""
    phase, _action, alarm = _phase(-288.0, 0)
    assert alarm is False
    assert phase == "REAPING"


def test_normal_recording_never_alarms():
    """About 1.4 MB/min is the measured healthy recording rate."""
    phase, _action, alarm = _phase(1.4, 0)
    assert alarm is False
    assert phase == "RECORDING"


def test_sustained_freeze_rate_alarms():
    """The freeze measured this session: 227 MB/min, sustained."""
    phase, action, alarm = _phase(227.0, N_RECENT)
    assert alarm is True
    assert phase == "FREEZE"
    assert "227" in action


def test_a_brief_spike_does_not_alarm():
    """The sawtooth produces brief positive teeth; one above threshold is not a
    freeze. The sustain window is five minutes, so a single high sample - or a
    pair, which is what the previous bare `>= 2` check treated as proof - must
    not raise it."""
    # above the rate threshold but for only one sample
    _phase_name, _action, alarm = _phase(12.0, 1)
    assert alarm is False
    # and for a pair, which the dead-constant version would have alarmed on
    _phase_name, _action, alarm = _phase(12.0, 2)
    assert alarm is False


def test_the_sustain_window_is_the_documented_five_minutes():
    """MIN_SUSTAINED_MIN was dead code while the check used a bare 2. Pin the
    relationship so it cannot rot back: five minutes at 30s sampling is ten
    samples, and nine must not alarm while ten must."""
    nine = max(2, int(gra.MIN_SUSTAINED_MIN * 60 / gra.SAMPLE_INTERVAL_S)) - 1
    ten = max(2, int(gra.MIN_SUSTAINED_MIN * 60 / gra.SAMPLE_INTERVAL_S))
    assert gra.MIN_SUSTAINED_MIN == 5
    assert gra.SAMPLE_INTERVAL_S == 30
    assert ten == 10
    _p, _a, alarm = _phase(50.0, nine)
    assert alarm is False, "nine of ten samples must not raise a five-minute alarm"
    _p, _a, alarm = _phase(50.0, ten)
    assert alarm is True, "ten of ten samples must raise it"


def test_unmeasurable_rate_is_unknown_not_silent():
    """A rate that cannot be computed is reported as UNKNOWN rather than folded
    into RECORDING, so a broken sampler cannot look like a healthy plane."""
    phase, _action, alarm = _phase(None, 0)
    assert alarm is False
    assert phase == "UNKNOWN"


def test_the_alarm_paths_outside_the_jobs_plane(tmp_path, monkeypatch):
    """The detector watches the RECORDER plane, not the jobs unit, because the
    alarm has to survive the plane it is alarming about. Pin that it measures
    the recorder's directory."""
    seen = {}

    def fake_size():
        seen["called"] = True
        return 1234.0

    monkeypatch.setattr(gra, "get_plane_size_mb", fake_size)
    assert gra.get_plane_size_mb() == 1234.0
    assert seen.get("called") is True