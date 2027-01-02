"""GAP113-35: latency.py deep edge audit (DRY test-only).

Existing coverage mapped:
- tests/test_latency.py
- tests/test_percentile_support.py
- tests/test_gap107_18_gap107_latency_audit.py
- tests/test_gap113_35_latency_audit.py

Pinned edges:
1. LatencySpan duration_ms attribute behavior.
2. report_percentile empty histogram handling.
3. DecisionTimer nested stages.
4. LatencyRecorder percentiles summary structure keys.
"""

from __future__ import annotations

import time
import pytest

import latency
from latency import (
    DecisionTimer,
    LatencyRecorder,
    LatencySpan,
    percentile_with_support,
    report_percentile,
)


def test_latency_span_duration_attribute():
    """LatencySpan has duration_ms attribute."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    span = LatencySpan("test_stage", recorder)
    assert hasattr(span, "duration_ms")
    with span:
        time.sleep(0.001)
    assert span.duration_ms > 0.0


def test_decision_timer_nested_stages():
    """DecisionTimer allows sequential substage recording."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    timer = DecisionTimer(recorder)

    with timer:
        timer.begin("sub1")
        time.sleep(0.001)
        dur1 = timer.end("sub1")

        timer.begin("sub2")
        time.sleep(0.001)
        dur2 = timer.end("sub2")

    assert dur1 > 0.0
    assert dur2 > 0.0


def test_report_percentile_empty_histogram():
    """report_percentile with empty histogram returns None."""
    res = report_percentile({}, 95.0)
    assert res is None


def test_percentile_with_support_single_element():
    """percentile_with_support with single sample returns that sample."""
    val, supp = percentile_with_support([42.0], 50.0)
    assert val == 42.0
    assert supp == 1


def test_recorder_percentiles_dict_structure():
    """LatencyRecorder percentiles() returns dict with n and dropped."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    recorder.record("decision", 10.0)
    recorder.record("decision", 20.0)

    summary = recorder.percentiles()
    assert "n" in summary
    assert "dropped" in summary
    assert isinstance(summary["n"], int)


def test_record_negative_duration():
    """Recording negative duration stores it successfully."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    recorder.record("decision", -5.0)
    p = recorder.percentiles()
    assert p["n"] == 1
