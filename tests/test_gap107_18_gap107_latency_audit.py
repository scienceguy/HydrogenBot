#!/usr/bin/env python3
"""GAP107-18 second-pass audit of latency.py: exception paths, state
idempotence, out-of-range/non-finite percentiles, histogram malformed input,
and recorder boundary configs.

latency.py is an in-process library, not a CLI, so it has no process exit
codes; that dimension is N/A here and the file covers exception paths instead.

Already pinned by the existing suites (NOT duplicated here):
  * test_latency.py (23 cases): STAGES order; LatencySpan context record,
    nesting, duration_ms 0.0 before start; record appends, queue-full drops
    and counts, non-blocking; percentiles empty/computed; span disk write and
    default SUPERBOT_DATA_DIR path; stage/all-stage percentiles empty/single/
    known; DecisionTimer substages + tick_to_submit E2E + unknown stage
    generic; budget_breaches slow/quiet; over_budget never raises (value not
    pinned at the boundary); thread safety with 8x100 records.
  * test_percentile_support.py (10) and test_gap46_10 (8): nearest-rank,
    p0 minimum, empty, single, support counts, p clamp -10/200, duplicate
    values, and report_percentile grades normal/provisional/insufficient/
    no_data.

Gaps filled here (each probe-verified against the current source before
writing):

  * record() with a non-numeric duration ("abc" -> ValueError, None ->
    TypeError) raises inside the lock and is neither sampled, queued, nor
    counted as a drop; the recorder stays empty (n=0, dropped=0).
  * An exception inside a LatencySpan still records the stage on __exit__
    (returning False) and propagates; an exception inside a DecisionTimer
    still records tick_to_submit on __exit__ and propagates.
  * DecisionTimer.end() twice for one stage: the second call returns 0.0
    and records nothing (end is idempotent / pops its start).
  * report_percentile() echoes the REQUESTED p (150.0) even though the value
    and support use the clamped percentile (p clamped to 100 -> max);
    the echoed p is not the effective rank.
  * percentile_with_support with p=inf -> max, p=-inf -> min, and p=nan ->
    max (CPython min/max treat nan as not-less, so it clamps to the top);
    support counts match.
  * report_percentile with a negative histogram count: [value] * -1 yields
    no samples, so the negative count contributes zero and the result equals
    the positive-only histogram (value 2.0, support 5, provisional).
  * budget_breaches: p95 exactly equal to the budget is NOT a breach (strict
    >), while 0.001 over is; over_budget: ms == budget is False and
    ms > budget is True, and a non-E2E stage is always False.
  * max_samples=0 discards every sample (n=0) without incrementing dropped
    (retention disabled is not a queue drop); max_queue=0 makes the queue
    unbounded (not zero-capacity), so 100 records with the writer disabled
    drop 0 and keep n=100; recording after close() still counts a sample
    (close does not set a closed flag).
  * A LatencyRecorder constructed with a str log_file fails in the writer
    ('str' has no attribute 'parent'); the tests here always pass a Path, so
    this documents the expected type without asserting the writer failure.

DRY-only, ASCII, no production source edits, pure/mocked fixtures, no live
network, keys, or services.
"""

import pytest

import latency
from latency import (DecisionTimer, LatencyRecorder, LatencySpan,
                    percentile_with_support, report_percentile)


def _recorder(tmp_path, **kwargs):
    kwargs.setdefault("log_file", tmp_path / "latency.jsonl")
    return LatencyRecorder(**kwargs)


# --- record(): malformed duration is an exception, not a silent sample -------

@pytest.mark.parametrize("bad, exc", [("abc", ValueError), (None, TypeError)])
def test_record_non_numeric_duration_raises_and_is_not_counted(tmp_path, bad, exc):
    """A non-numeric duration raises inside record() and leaves the recorder
    empty: not sampled, not queued, not counted as a drop."""
    r = _recorder(tmp_path, max_samples=100)
    with pytest.raises(exc):
        r.record("decision", bad)
    p = r.percentiles()
    assert p["n"] == 0
    assert p["dropped"] == 0
    assert r.stage_stats() == {}


# --- exceptions inside the context managers still record + propagate ---------

def test_span_exception_still_records_and_propagates():
    """__exit__ records the span even when the body raises, and returns False
    so the exception is not suppressed."""
    calls = []
    recorder = LatencyRecorder.__new__(LatencyRecorder)
    recorder.record = lambda stage, ms: calls.append((stage, ms))

    span = LatencySpan("decision", recorder)
    with pytest.raises(RuntimeError, match="boom"):
        with span:
            raise RuntimeError("boom")

    assert len(calls) == 1
    assert calls[0][0] == "decision"
    assert calls[0][1] > 0.0


def test_decision_timer_exception_still_records_e2e_and_propagates():
    """__exit__ records tick_to_submit even when the body raises, and the
    exception propagates (return False)."""
    calls = []
    recorder = LatencyRecorder.__new__(LatencyRecorder)
    recorder.record = lambda stage, ms: calls.append((stage, ms))

    timer = DecisionTimer(recorder)
    with pytest.raises(RuntimeError, match="boom2"):
        with timer:
            timer.begin("signal")
            raise RuntimeError("boom2")

    assert [c[0] for c in calls] == ["tick_to_submit"]
    assert calls[0][1] > 0.0


def test_decision_timer_end_twice_second_is_noop():
    """A second end() for the same stage finds no start: returns 0.0 and
    records nothing (idempotent, no duplicate sample)."""
    calls = []
    recorder = LatencyRecorder.__new__(LatencyRecorder)
    recorder.record = lambda stage, ms: calls.append((stage, ms))

    timer = DecisionTimer(recorder)
    timer.begin("decision")
    first = timer.end("decision")
    count = len(calls)
    second = timer.end("decision")

    assert first > 0.0
    assert second == 0.0
    assert len(calls) == count


# --- report_percentile: out-of-range p echo and malformed counts -------------

def test_report_percentile_echoes_requested_p_but_uses_clamped_value():
    """The report echoes the requested p (150.0) while the value/support come
    from the helper's clamped p (100 -> max). The echoed p is not the
    effective rank; the test pins the current split explicitly."""
    hist = {float(i): 1 for i in range(1, 21)}  # 20 samples, 1..20
    r = report_percentile(hist, 150)

    assert r["p"] == 150.0          # echoed, unclamped
    assert r["value"] == 20.0       # clamped to p=100 -> max
    assert r["support"] == 20
    assert r["grade"] == "normal"


def test_percentile_with_support_infinite_p_bounds_and_nan():
    """Non-finite p: inf clamps to the max, -inf to the min, and nan takes
    the max under CPython min/max semantics (nan is not less than anything)."""
    samples = [1.0, 2.0, 3.0]

    value, support = percentile_with_support(samples, float("inf"))
    assert (value, support) == (3.0, 3)

    value, support = percentile_with_support(samples, float("-inf"))
    assert (value, support) == (1.0, 1)

    # Documented quirk: nan is treated as the top by the min/max clamp.
    value, support = percentile_with_support(samples, float("nan"))
    assert (value, support) == (3.0, 3)


def test_report_percentile_negative_count_contributes_zero():
    """A negative histogram count is [value] * -1 == [], so it contributes no
    samples; the result equals the positive-only histogram (no exception)."""
    r = report_percentile({1.0: -3, 2.0: 5}, 50)
    assert r["value"] == 2.0
    assert r["support"] == 5
    assert r["grade"] == "provisional"

    # Same as dropping the negative key entirely.
    assert report_percentile({2.0: 5}, 50) == r


# --- budget boundaries: equality is not a breach -----------------------------

def test_budget_breaches_exact_equality_is_not_a_breach(monkeypatch, tmp_path):
    """p95 == budget is not a breach (strict >); 0.001 over is."""
    monkeypatch.setattr(latency, "TICK_TO_SUBMIT_P95_MS", 500.0)
    monkeypatch.setattr(latency, "TICK_TO_SUBMIT_P99_MS", 1000.0)

    equal = _recorder(tmp_path, max_samples=1000)
    for _ in range(20):
        equal.record("tick_to_submit", 500.0)
    assert equal.budget_breaches() == []

    over = _recorder(tmp_path, max_samples=1000)
    for _ in range(20):
        over.record("tick_to_submit", 500.001)
    breaches = over.budget_breaches()
    assert len(breaches) == 1
    assert breaches[0]["stage"] == "tick_to_submit"
    assert breaches[0]["p95_ms"] == 500.001
    assert breaches[0]["budget_ms"] == 500.0
    assert breaches[0]["breach"] is True


def test_over_budget_exact_equality_is_not_over(monkeypatch, tmp_path):
    """over_budget uses strict >: ms == budget is False, one ulp over is True,
    and a non-E2E stage is always False."""
    monkeypatch.setattr(latency, "TICK_TO_SUBMIT_P95_MS", 100.0)
    r = _recorder(tmp_path, max_samples=100)

    assert r.over_budget("tick_to_submit", 100.0) is False
    assert r.over_budget("tick_to_submit", 100.001) is True
    assert r.over_budget("other", 100.001) is False


# --- recorder boundary configs ----------------------------------------------

def test_record_after_close_still_counts_sample(tmp_path):
    """close() does not set a closed flag: a later record() still appends a
    sample (n=1) even though the writer has seen the sentinel."""
    r = _recorder(tmp_path, max_samples=100)
    r.close()
    r.record("decision", 5.0)
    assert r.percentiles()["n"] == 1


def test_max_samples_zero_discards_retention_without_drop(tmp_path):
    """max_samples=0 is a retention limit of zero: samples are discarded but
    are not queue drops, so n=0 and dropped=0."""
    r = _recorder(tmp_path, max_samples=0, max_queue=1000)
    for i in range(5):
        r.record("decision", float(i))
    p = r.percentiles()
    assert p["n"] == 0
    assert p["dropped"] == 0


def test_max_queue_zero_is_unbounded_not_zero_capacity(tmp_path):
    """queue.Queue(maxsize=0) means infinite, not zero-capacity: with the
    writer disabled, 100 records drop 0 and keep n=100."""
    r = _recorder(tmp_path, max_queue=0, max_samples=100000)
    r._start_writer = lambda: None  # never drain; the queue itself is unbounded
    for i in range(100):
        r.record("decision", float(i))
    assert r._dropped == 0
    assert r.percentiles()["n"] == 100