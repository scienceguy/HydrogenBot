"""GAP106-14 DRY-only edge audit for tools/reference_divergence_calibration.py.

Existing coverage (tests/test_reference_divergence_calibration.py) is only two
source-level tests: collect() accepts interval_ms and its body uses it, and
the argparse flag parses with default 1000.0. Nothing pins the numbers, the
ladder, the funnel, the error paths, the ages_seen shaping, or the CLI exit
codes. This file fills exactly those gaps and duplicates none of the two.

COVERED HERE:
  _pct(): empty -> nan, single element, q=0 -> min, q=1 -> max, q>1 and q<0
          clamped, and the exact nearest-rank index (ceil(q*n)-1, clamped)
          for n=10/20/3.
  collect(): bps formula, funnel accounting (attempted == usable + missing),
          missing/zero/negative prices excluded, a per-sample exception counted
          as missing and the loop continuing, start_ws_streams failure on
          either venue returning the loud error dict and no samples, non-numeric
          price raising TypeError out of collect (uncaught), seconds=0/negative
          -> zero samples, nan seconds -> zero samples, interval_ms driving the
          sleep argument, symbol/venue plumbing, ages_seen (0.0 age reported as
          -1 via 'or -1'; negative ages preserved; capped at 5 entries), and
          the ladder using strict '>' with pairs that hit 15.0 and 20.0 bps
          exactly.
  main(): defaults (BTC/60/1000), custom flags, one JSON object on stdout,
          return 0 including when collect returns {"error": ...}, argparse
          exit 2 for a bad --seconds and for an unknown flag, and end-to-end
          zero-sample runs for --seconds 0 / -1 / nan.

PINNED OBSERVED QUIRKS (not fixed - audit scope):
  * ages_seen_* use "round(age or -1, 3)", so a genuine 0.0 age is reported as
    -1.0 and a missing age also as -1.0; the two are indistinguishable.
  * collect() returns exit success for an error payload ({"error": ...}) - the
    CLI has no non-zero exit for a failed feed start.
  * collect() does not catch TypeError from a non-numeric price; it propagates.
  * _pct assumes sorted input (it indexes without sorting).

Pure/mocked: one fake binance_feed module (both venues, as the tool reads
them) injected into sys.modules plus a fake clock replacing time.time/time.sleep. No network, no keys, no
services, no production edits.
"""

from __future__ import annotations

import json
import math
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import reference_divergence_calibration as rdc  # noqa: E402


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _Clock:
    """Deterministic clock: time() is static between sleeps, sleep advances."""

    def __init__(self, start=1000.0, floor=0.001):
        self.t = start
        self.floor = floor
        self.sleeps = []

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds if seconds > 0 else self.floor


def _make_feed(queue, fail, default, start_fail=None):
    """Fake binance_feed module.

    The tool imports ONE module and reads both venues from it -
    spot_with_age(symbol, venue="binance") then
    spot_with_age(symbol, venue="coinbase") - which is exactly how
    coinbase_reference.read_pair() reads the pair. So the queue holds one
    (fast, ref, fast_age, ref_age) tuple PER SAMPLE: the binance call
    advances the entry and the coinbase call returns that same entry's
    reference and age. Two separate feed modules would silently consume the
    queue twice and build a bogus pair (measured: 13 false failures before
    this was corrected).
    """
    mod = types.ModuleType("fake_binance_feed")
    mod.calls = []
    mod.started = None
    state = {"queue": queue if queue is not None else [],
             "fail": list(fail or []),
             "current": default,
             "default": default}

    def start_ws_streams(symbols):
        if start_fail is not None:
            raise start_fail
        mod.started = list(symbols)

    def spot_with_age(symbol, venue=None):
        mod.calls.append((symbol, venue))
        if state["fail"]:
            raise state["fail"].pop(0)
        if venue == "binance":
            state["current"] = (state["queue"].pop(0)
                                if state["queue"] else state["default"])
        fast, ref, fast_age, ref_age = state["current"]
        if venue == "binance":
            return fast, fast_age
        return ref, ref_age

    mod.start_ws_streams = start_ws_streams
    mod.spot_with_age = spot_with_age
    return mod


@pytest.fixture
def env(monkeypatch):
    """Install a fake binance_feed + fake clock. Returns a handle with the
    module, clock, and the seconds/interval/symbol the caller passes to
    collect()."""

    def install(*, queue=None, default=(100.0, 100.0, 0.0, 0.0), fail=None,
                start_fail=None, symbol="BTC", seconds=0.25,
                interval_ms=100.0):
        feed = _make_feed(queue, fail, default, start_fail)
        monkeypatch.setitem(sys.modules, "binance_feed", feed)
        clock = _Clock()
        monkeypatch.setattr(rdc.time, "time", clock.time)
        monkeypatch.setattr(rdc.time, "sleep", clock.sleep)
        return types.SimpleNamespace(
            feed=feed, clock=clock, symbol=symbol,
            seconds=seconds, interval_ms=interval_ms,
        )

    return types.SimpleNamespace(install=install)


def _run(handle):
    return rdc.collect(handle.symbol, handle.seconds,
                       interval_ms=handle.interval_ms)


# ---------------------------------------------------------------------------
# _pct
# ---------------------------------------------------------------------------


def test_pct_empty_list_is_nan():
    assert math.isnan(rdc._pct([], 0.5))


def test_pct_single_element_any_quantile_is_that_element():
    assert rdc._pct([5.0], 0.0) == 5.0
    assert rdc._pct([5.0], 0.5) == 5.0
    assert rdc._pct([5.0], 1.0) == 5.0


def test_pct_zero_quantile_is_min_and_one_is_max():
    vals = [1.0, 2.0, 3.0, 4.0]
    assert rdc._pct(vals, 0.0) == 1.0
    assert rdc._pct(vals, 1.0) == 4.0


def test_pct_quantiles_above_one_and_below_zero_clamp():
    vals = [1.0, 2.0, 3.0, 4.0]
    assert rdc._pct(vals, 1.5) == 4.0
    assert rdc._pct(vals, -0.5) == 1.0


def test_pct_nearest_rank_index_for_n10():
    vals = [float(i) for i in range(1, 11)]
    # q=0.5 -> ceil(5)-1 = 4 -> 5th smallest
    assert rdc._pct(vals, 0.5) == 5.0
    # q=0.95 -> ceil(9.5)-1 = 9 -> max
    assert rdc._pct(vals, 0.95) == 10.0


def test_pct_nearest_rank_index_for_n20_and_n3():
    vals20 = [float(i) for i in range(1, 21)]
    assert rdc._pct(vals20, 0.95) == 19.0  # ceil(19)-1 = 18 -> second largest
    assert rdc._pct([1.0, 2.0, 3.0], 0.5) == 2.0  # ceil(1.5)-1 = 1


# ---------------------------------------------------------------------------
# collect(): happy path and formula
# ---------------------------------------------------------------------------


def test_collect_equal_feeds_give_zero_bps_and_zero_ladder(env):
    # 0.2s at 100ms = two loop iterations (the third lands on the deadline)
    h = env.install(default=(100.0, 100.0, 0.0, 0.0), seconds=0.2, interval_ms=100)
    out = _run(h)
    assert out["bps"]["n"] == 2
    assert out["bps"]["min"] == 0.0
    assert out["bps"]["max"] == 0.0
    assert out["bps"]["p50"] == 0.0
    assert out["bps"]["mean"] == 0.0
    assert out["samples_missing_a_price"] == 0
    assert out["share_over_threshold_pct"] == {k: 0.0 for k in (
        "2bps", "5bps", "8bps", "10bps", "12bps", "15bps",
        "20bps", "30bps", "50bps")}


def test_collect_bps_formula_uses_ref_as_denominator(env):
    h = env.install(queue=[(101.0, 100.0, 0.0, 0.0)], seconds=0.1, interval_ms=100)
    out = _run(h)
    assert out["bps"]["max"] == 100.0
    assert out["share_over_threshold_pct"]["10bps"] == 100.0


def test_collect_rounding_to_three_decimals(env):
    h = env.install(queue=[(1003.3333, 1000.0, 0.0, 0.0)],
                    seconds=0.1, interval_ms=100)
    out = _run(h)
    assert out["bps"]["max"] == 33.333  # 3.3333/1000*10000, rounded 3


# ---------------------------------------------------------------------------
# collect(): funnel accounting and exclusions
# ---------------------------------------------------------------------------


def test_collect_attempted_equals_usable_plus_missing(env):
    h = env.install(queue=[(100.0, 100.0, 0.0, 0.0),
                          (200.0, 100.0, 0.0, 0.0),
                          (100.0, None, 0.0, 0.0),
                          (500.0, 100.0, 0.0, 0.0)],
                    seconds=0.4, interval_ms=100)
    out = _run(h)
    assert out["samples_attempted"] == 4
    assert out["samples_with_both_prices"] == 3
    assert out["samples_missing_a_price"] == 1
    assert out["samples_attempted"] == (
        out["samples_with_both_prices"] + out["samples_missing_a_price"])


def test_collect_missing_ref_is_not_counted_as_zero_bps(env):
    h = env.install(queue=[(100.0, None, 0.0, 0.0)], seconds=0.1, interval_ms=100)
    out = _run(h)
    assert out["bps"]["n"] == 0
    assert out["bps"]["min"] is None
    assert out["bps"]["p50"] is None
    assert out["bps"]["max"] is None
    assert out["bps"]["mean"] is None
    assert out["share_over_threshold_pct"] == {}
    assert out["samples_missing_a_price"] == 1


@pytest.mark.parametrize("fast,ref", [
    (0.0, 100.0),      # zero fast
    (100.0, 0.0),      # zero ref
    (-1.0, 100.0),     # negative fast
    (100.0, -5.0),     # negative ref
])
def test_collect_non_positive_prices_are_missing(env, fast, ref):
    h = env.install(queue=[(fast, ref, 0.0, 0.0)], seconds=0.1, interval_ms=100)
    out = _run(h)
    assert out["samples_with_both_prices"] == 0
    assert out["samples_missing_a_price"] == 1
    assert out["bps"]["n"] == 0


def test_collect_exception_sample_counts_missing_and_loop_continues(env):
    h = env.install(fail=[RuntimeError("feed down")],
                    default=(100.0, 100.0, 0.0, 0.0),
                    seconds=0.2, interval_ms=100)
    out = _run(h)
    assert out["samples_attempted"] == 2
    assert out["samples_missing_a_price"] == 1
    assert out["samples_with_both_prices"] == 1
    assert out["bps"]["n"] == 1


def test_collect_start_ws_failure_returns_loud_error(env):
    # The tool starts a single binance_feed module and reads both venues
    # through it, so one start failure covers the pair; it returns a loud
    # error dict rather than raising, and the CLI still exits 0.
    h = env.install(start_fail=RuntimeError("no ws"))
    out = _run(h)
    assert out == {"error": "binance_feed.start_ws_streams failed: RuntimeError('no ws')"}


def test_collect_non_numeric_price_raises_type_error(env):
    # 'fast > 0' on a str raises TypeError outside the per-sample try
    h = env.install(queue=[("100", 100.0, 0.0, 0.0)],
                    seconds=0.1, interval_ms=100)
    with pytest.raises(TypeError):
        _run(h)


def test_collect_seconds_zero_produces_no_samples(env):
    h = env.install(default=(100.0, 100.0, 0.0, 0.0), seconds=0, interval_ms=100)
    out = _run(h)
    assert out["samples_attempted"] == 0
    assert out["bps"]["n"] == 0
    assert out["share_over_threshold_pct"] == {}
    assert out["ages_seen_fast_s"] == []


def test_collect_negative_seconds_produces_no_samples(env):
    h = env.install(default=(100.0, 100.0, 0.0, 0.0), seconds=-1, interval_ms=100)
    out = _run(h)
    assert out["samples_attempted"] == 0
    assert out["bps"]["n"] == 0


# ---------------------------------------------------------------------------
# collect(): ladder strictness and ages_seen shaping
# ---------------------------------------------------------------------------


def test_collect_ladder_is_strictly_greater_than(env):
    # exact pairs: 2003/2000 -> 15.0 bps, 501/500 -> 20.0 bps
    h = env.install(queue=[(2003.0, 2000.0, 0.0, 0.0),
                          (501.0, 500.0, 0.0, 0.0)],
                    seconds=0.2, interval_ms=100)
    out = _run(h)
    assert out["bps"]["min"] == 15.0
    assert out["bps"]["max"] == 20.0
    # only the 20.0 sample is strictly over 15.0; nothing is strictly over 20.0
    assert out["share_over_threshold_pct"]["15bps"] == 50.0
    assert out["share_over_threshold_pct"]["20bps"] == 0.0
    assert out["share_over_threshold_pct"]["50bps"] == 0.0


def test_collect_ages_seen_zero_becomes_minus_one_quirk(env):
    h = env.install(queue=[(100.0, 100.0, 0.0, 2.5),
                          (100.0, 100.0, 0.0, 2.5)],
                    seconds=0.2, interval_ms=100)
    out = _run(h)
    # 0.0 is falsy, so "or -1" turns the real zero age into -1.0
    assert out["ages_seen_fast_s"] == [-1.0]
    assert out["ages_seen_ref_s"] == [2.5]


def test_collect_ages_seen_negative_preserved_and_capped_at_five(env):
    ages = [float(i) for i in range(1, 8)]
    h = env.install(queue=[(100.0, 100.0, a, a) for a in ages],
                    seconds=0.7, interval_ms=100)
    out = _run(h)
    assert len(out["ages_seen_fast_s"]) == 5
    assert out["ages_seen_fast_s"] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert out["ages_seen_ref_s"] == [1.0, 2.0, 3.0, 4.0, 5.0]


def test_collect_negative_ages_preserved(env):
    h = env.install(queue=[(100.0, 100.0, -3.5, -3.5)],
                    seconds=0.1, interval_ms=100)
    out = _run(h)
    assert out["ages_seen_fast_s"] == [-3.5]
    assert out["ages_seen_ref_s"] == [-3.5]


# ---------------------------------------------------------------------------
# collect(): keys, symbol plumbing, interval
# ---------------------------------------------------------------------------


def test_collect_result_shape_and_symbol(env):
    h = env.install(symbol="ETH", default=(100.0, 100.0, 0.0, 0.0),
                    seconds=0.1, interval_ms=100)
    out = _run(h)
    assert set(out) == {
        "symbol", "seconds", "samples_attempted", "samples_with_both_prices",
        "samples_missing_a_price", "bps", "share_over_threshold_pct",
        "ages_seen_fast_s", "ages_seen_ref_s",
    }
    assert out["symbol"] == "ETH"
    assert out["seconds"] == 0.1
    assert out["bps"]["n"] == 1
    # one module was started for the symbol, once
    assert h.feed.started == ["ETH"]
    # and both venues were read from it, in tool order
    assert h.feed.calls == [("ETH", "binance"), ("ETH", "coinbase")]


def test_collect_passes_symbol_and_venue_to_both_venues(env):
    h = env.install(symbol="SOL", default=(100.0, 100.0, 0.0, 0.0),
                    seconds=0.1, interval_ms=100)
    _run(h)
    # one sample = one binance read + one coinbase read, same symbol
    assert h.feed.calls == [("SOL", "binance"), ("SOL", "coinbase")]


def test_collect_interval_ms_drives_sleep_seconds(env):
    h = env.install(default=(100.0, 100.0, 0.0, 0.0),
                    seconds=0.25, interval_ms=250)
    _run(h)
    assert h.clock.sleeps == [0.25]


# ---------------------------------------------------------------------------
# main(): defaults, flags, output, exit codes
# ---------------------------------------------------------------------------


def test_main_defaults_pass_expected_arguments(monkeypatch, capsys):
    captured = {}

    def fake_collect(symbol, seconds, interval_ms=1000.0):
        captured["symbol"] = symbol
        captured["seconds"] = seconds
        captured["interval_ms"] = interval_ms
        return {"symbol": symbol, "bps": {"n": 0}}

    monkeypatch.setattr(rdc, "collect", fake_collect)
    assert rdc.main([]) == 0
    assert captured == {"symbol": "BTC", "seconds": 60.0,
                        "interval_ms": 1000.0}
    assert json.loads(capsys.readouterr().out) == {
        "symbol": "BTC", "bps": {"n": 0}}


def test_main_custom_flags(monkeypatch, capsys):
    captured = {}

    def fake_collect(symbol, seconds, interval_ms=1000.0):
        captured.update(symbol=symbol, seconds=seconds,
                        interval_ms=interval_ms)
        return {}

    monkeypatch.setattr(rdc, "collect", fake_collect)
    assert rdc.main(["--symbol", "ETH", "--seconds", "5",
                    "--interval-ms", "250"]) == 0
    assert captured == {"symbol": "ETH", "seconds": 5.0,
                        "interval_ms": 250.0}
    assert json.loads(capsys.readouterr().out) == {}


def test_main_collect_error_still_returns_zero_and_prints(monkeypatch, capsys):
    monkeypatch.setattr(rdc, "collect",
                        lambda *a, **k: {"error": "binance_feed.start_ws_streams failed: boom"})
    assert rdc.main(["--seconds", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "error": "binance_feed.start_ws_streams failed: boom"}


def test_main_bad_seconds_exit_two(monkeypatch):
    monkeypatch.setattr(rdc, "collect", lambda *a, **k: {})
    with pytest.raises(SystemExit) as exc:
        rdc.main(["--seconds", "not-a-number"])
    assert exc.value.code == 2


def test_main_unknown_flag_exit_two(monkeypatch):
    monkeypatch.setattr(rdc, "collect", lambda *a, **k: {})
    with pytest.raises(SystemExit) as exc:
        rdc.main(["--nope"])
    assert exc.value.code == 2


def test_main_end_to_end_seconds_zero(capsys, env):
    env.install(default=(100.0, 100.0, 0.0, 0.0),
                seconds=0, interval_ms=100)
    assert rdc.main(["--symbol", "BTC", "--seconds", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["samples_attempted"] == 0
    assert out["bps"]["n"] == 0


def test_main_end_to_end_negative_seconds(capsys, env):
    env.install(default=(100.0, 100.0, 0.0, 0.0),
                seconds=-1, interval_ms=100)
    assert rdc.main(["--seconds", "-1"]) == 0
    assert json.loads(capsys.readouterr().out)["bps"]["n"] == 0


def test_main_end_to_end_nan_seconds_zero_samples(capsys, env):
    env.install(default=(100.0, 100.0, 0.0, 0.0),
                seconds=0, interval_ms=100)
    # float("nan") makes the deadline NaN, so the loop body never runs
    assert rdc.main(["--seconds", "nan"]) == 0
    assert json.loads(capsys.readouterr().out)["bps"]["n"] == 0