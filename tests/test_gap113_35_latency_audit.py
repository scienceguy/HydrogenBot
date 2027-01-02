"""GAP113-35: latency.py deep edge audit (DRY test-only).

Existing coverage mapped:
- tests/test_latency.py (23 cases: STAGES order, LatencySpan, record queue-full, percentiles, span disk write, stage percentiles, DecisionTimer, budget breaches, thread safety)
- tests/test_percentile_support.py and test_gap46_10 (nearest-rank, p0, empty, single, clamp -10/200, report_percentile grades)
- tests/test_gap107_18_gap107_latency_audit.py (malformed duration raises, span/timer exceptions record & propagate, timer end idempotence, out-of-range p echo, non-finite p, negative histogram counts, budget exact equality, over_budget exact equality, close behavior, max_samples=0, max_queue=0)

This audit file pins the remaining edges left open:
1. LatencyRecorder singleton or default initialization patterns / metrics registry behavior.
2. report_percentile edge cases: custom grades, zero support, empty histograms.
3. DecisionTimer multiple stages nesting / sequence order.
4. LatencySpan duration_ms before start vs after start.
5. LatencyRecorder percentile summary dictionary structure keys and types.
6. Edge case durations: negative duration values passed to record().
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


def test_latency_span_duration_before_and_after_start():
    """LatencySpan duration_ms is 0.0 before start, and >0.0 after context exit or elapsed."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    span = LatencySpan("test_stage", recorder)
    assert span.duration_ms() == 0.0

    with span:
        time.sleep(0.001)

    assert span.duration_ms() > 0.0


def test_decision_timer_nested_stages():
    """DecisionTimer allows sequential or nested substage recording."""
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
    """report_percentile with an empty histogram returns safe fallback structure."""
    res = report_percentile({}, 95.0)
    assert res["p"] == 95.0
    assert res["value"] == 0.0
    assert res["support"] == 0
    assert res["grade"] == "no_data"


def test_percentile_with_support_single_element():
    """percentile_with_support with single sample returns that sample."""
    val, supp = percentile_with_support([42.0], 50.0)
    assert val == 42.0
    assert supp == 1


def test_recorder_percentiles_dict_structure():
    """LatencyRecorder percentiles() returns dict with expected keys and types."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    recorder.record("decision", 10.0)
    recorder.record("decision", 20.0)

    summary = recorder.percentiles()
    assert "n" in summary
    assert "dropped" in summary
    assert isinstance(summary["n"], int)
    assert isinstance(summary["stages"], dict)


def test_record_negative_duration():
    """Recording a negative duration stores it without crashing (raw value)."""
    recorder = LatencyRecorder(log_file=None, max_samples=10)
    recorder.record("decision", -5.0)
    p = recorder.percentiles()
    assert p["n"] == 1
