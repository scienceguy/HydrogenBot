#!/usr/bin/env python3
"""GAP107-16 second-pass audit of grid_latency.py: CLI exit codes, loop
termination boundaries, the --selfcheck entry point, and malformed/non-finite
inputs the two existing suites leave open.

Already pinned by the existing suites (NOT duplicated here):
  * test_gap46_09 (26 cases): taker_fee/fl/cdf_at (interpolation, exact
    endpoints, extrapolation refused, <3 rungs, non-strict-open prices
    0.0/1.0/None dropped, non-increasing clamp, empty input),
    fee_floor_row (yes_ask = 1 - no_ask, per-side net or absent when
    unpriced, row shape), parity_rows (no_pm, unpriced, one_sided, tradeable,
    inside_fee, thin with one offset, coarse with a single unique quoted
    strike).
  * test_gap63_16 (30 cases): kalshi_rungs (first event only, malformed
    market poisoning, ticker-fallback rung dropped - both reported GAPs),
    pm_event_markets (success/empty/transport/parse), append_rows (rows +
    summary, append across calls, empty rows, non-serializable raises), scan
    (summary math, fetch_errors isolation, and the reported no-priced-rungs
    UnboundLocalError GAP).

Gaps filled here (each probe-verified against the current source before
writing):

  * main() exit codes: --once with a healthy cycle -> 0 and one appended
    row + summary; a cycle that raises in scan or in append_rows leaves
    cycles==0 -> 1 and writes nothing; negative --minutes stops after the
    first cycle -> 0; a tiny positive --minutes with a mocked clock stops
    after one cycle -> 0.
  * The --selfcheck CLI entry point: exits 0 and prints "selfcheck OK".
  * cdf_at skips non-finite probabilities (nan/inf/-inf fail 0 < p < 1), so
    a ladder mixing finite and non-finite rungs interpolates on the finite
    subset, and an all-non-finite ladder has <3 usable rungs -> None.
  * fee_floor_row at the exact 0/1 price boundaries: no_ask 0 -> yes_ask
    1.0 and net_yes_c 0.0; no_ask 1 -> net_no_c 0.0. A negative no_ask is
    accepted with no range validation (yes_ask 1.1, formula-consistent net).
  * parity_rows with empty k_rungs and a non-empty p ladder -> ([], "thin").
  * parity_rows with an all-unquoted p ladder -> regime "coarse" (empty
    unique quoted set -> span 0) and every two-sided row
    reference_too_coarse; distinct from the existing quoted single-unique
    strike case.
  * scan with an empty p ladder ([] rather than None) -> no parity rows,
    regime None, pm_rungs 0, and only the fee-floor rows.

DRY-only, ASCII, no production source edits, pure/mocked fixtures, no live
network, keys, or services. The one subprocess test runs the real script with
--selfcheck only (no network path).
"""

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import grid_latency as gl  # noqa: E402


def _k(strike, yes_bid, no_ask, ticker="T"):
    return {"strike": float(strike), "yes_bid": yes_bid, "no_ask": no_ask,
            "yes_ask_size": 7.0, "ticker": ticker}


def _p(strike, yes, quoted=True):
    return {"strike": float(strike), "yes": yes, "quoted": quoted}


def _summary():
    return {"ts": "2027-01-02T00:00:00+00:00",
            "series": {"KXBTCD": {"kalshi_rungs": 1, "pm_rungs": 1}},
            "fetch_errors": 0, "tradeable": 0, "regimes": {}}


@pytest.fixture
def out_dir(tmp_path, monkeypatch):
    d = tmp_path / "grid"
    monkeypatch.setattr(gl, "OUT_DIR", d)
    return d


def _fake_cycle(rows, summary, calls, fail_at="none"):
    def scan():
        calls.append("scan")
        if fail_at == "scan":
            raise RuntimeError("scan down")
        return rows, summary

    def append(rows_, summary_):
        calls.append("append")
        if fail_at == "append":
            raise RuntimeError("append down")
        return gl.OUT_DIR / "unused.jsonl"

    return scan, append


# --- main(): exit codes ----------------------------------------------------

def test_main_once_success_exits_0_and_appends_one_cycle(monkeypatch, out_dir):
    """A healthy --once cycle appends exactly one row + summary and exits 0."""
    calls = []
    real_append = gl.append_rows

    def scan():
        calls.append("scan")
        return [{"kind": "fee_floor", "strike": 1.0}], _summary()

    def append(rows_, summary_):
        calls.append("append")
        return real_append(rows_, summary_)

    monkeypatch.setattr(gl, "scan", scan)
    monkeypatch.setattr(gl, "append_rows", append)
    monkeypatch.setattr(sys, "argv", ["grid_latency.py", "--once"])

    assert gl.main() == 0
    assert calls == ["scan", "append"]
    files = list(out_dir.glob("*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["kind"] == "fee_floor"
    assert json.loads(lines[1])["kind"] == "summary"


def test_main_scan_failure_exits_1_with_zero_cycles(monkeypatch, out_dir):
    """A cycle that raises leaves cycles==0, so --once exits 1 and appends nothing."""
    calls = []
    scan, append = _fake_cycle([], _summary(), calls, fail_at="scan")
    monkeypatch.setattr(gl, "scan", scan)
    monkeypatch.setattr(gl, "append_rows", append)
    monkeypatch.setattr(sys, "argv", ["grid_latency.py", "--once"])

    assert gl.main() == 1
    assert calls == ["scan"]


def test_main_append_failure_exits_1_with_zero_cycles(monkeypatch, out_dir):
    """A write failure after a good scan also leaves cycles==0 -> exit 1."""
    calls = []
    scan, append = _fake_cycle([{"kind": "fee_floor"}], _summary(), calls,
                              fail_at="append")
    monkeypatch.setattr(gl, "scan", scan)
    monkeypatch.setattr(gl, "append_rows", append)
    monkeypatch.setattr(sys, "argv", ["grid_latency.py", "--once"])

    assert gl.main() == 1
    assert calls == ["scan", "append"]
    assert list(out_dir.glob("*.jsonl")) == []


def test_main_negative_minutes_stops_after_one_cycle(monkeypatch, out_dir):
    """--minutes -1 is already expired: one cycle, then the deadline breaks the
    loop; exit 0 (not an argparse error)."""
    calls = []
    scan, append = _fake_cycle([], _summary(), calls)
    monkeypatch.setattr(gl, "scan", scan)
    monkeypatch.setattr(gl, "append_rows", append)
    monkeypatch.setattr(sys, "argv",
                        ["grid_latency.py", "--minutes", "-1", "--interval", "0"])

    assert gl.main() == 0
    assert calls == ["scan", "append"]


def test_main_positive_minutes_stops_after_one_cycle(monkeypatch, out_dir):
    """A tiny window with a mocked clock stops after the first cycle at the
    deadline (exit 0) instead of spinning."""
    calls = []
    scan, append = _fake_cycle([], _summary(), calls)
    monkeypatch.setattr(gl, "scan", scan)
    monkeypatch.setattr(gl, "append_rows", append)
    times = iter([0.0, 61.0])
    monkeypatch.setattr(gl.time, "time", lambda: next(times))
    monkeypatch.setattr(sys, "argv",
                        ["grid_latency.py", "--minutes", "1", "--interval", "30"])

    assert gl.main() == 0
    assert calls == ["scan", "append"]


def test_selfcheck_cli_exits_0_and_prints_ok():
    """The --selfcheck entry point is a real CLI contract: exit 0, sentinel on
    stdout, and it exercises the fee/CDF asserts without any network."""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "grid_latency.py"), "--selfcheck"],
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "selfcheck OK" in proc.stdout


# --- cdf_at: non-finite probabilities ---------------------------------------

def test_cdf_at_skips_non_finite_probabilities():
    """nan/inf/-inf fail 0 < p < 1 and are dropped; the finite subset still
    interpolates. An all-non-finite ladder has <3 usable rungs -> None."""
    mixed = [{"strike": 100.0, "yes": float("nan")},
             {"strike": 110.0, "yes": 0.5},
             {"strike": 120.0, "yes": float("inf")},
             {"strike": 130.0, "yes": 0.1},
             {"strike": 140.0, "yes": 0.05}]
    # usable strikes: 110 (0.5), 130 (0.1), 140 (0.05); 120 is halfway
    assert gl.cdf_at(mixed, 120.0) == pytest.approx(0.3)

    all_nonfinite = [{"strike": 100.0, "yes": float("nan")},
                     {"strike": 110.0, "yes": float("inf")},
                     {"strike": 120.0, "yes": float("-inf")}]
    assert gl.cdf_at(all_nonfinite, 110.0) is None


# --- fee_floor_row: exact 0/1 and out-of-range boundaries --------------------

def test_fee_floor_row_exact_zero_and_one_price_boundaries():
    """At a 0.00 ask the YES net is exactly 0.0; at a 1.00 NO ask the NO net
    is exactly 0.0; the complementary side is 100.0 cents (fee is 0 at 0/1)."""
    row0 = gl.fee_floor_row("X", {"strike": 1.0, "yes_bid": 0.0, "no_ask": 0.0,
                                "yes_ask_size": 1.0, "ticker": "T"})
    assert row0["yes_ask"] == 1.0
    assert row0["net_yes_c"] == 0.0
    assert row0["net_no_c"] == pytest.approx(100.0)

    row1 = gl.fee_floor_row("X", {"strike": 2.0, "yes_bid": 1.0, "no_ask": 1.0,
                                "yes_ask_size": 1.0, "ticker": "T"})
    assert row1["yes_ask"] == 0.0
    assert row1["net_yes_c"] == pytest.approx(100.0)
    assert row1["net_no_c"] == 0.0


def test_fee_floor_row_negative_no_ask_has_no_range_validation():
    """Documented gap: a negative no_ask is not rejected; yes_ask = 1.1 leaves
    [0, 1] and the net is still formula-consistent (no finite/price guard)."""
    row = gl.fee_floor_row("X", {"strike": 3.0, "yes_bid": 0.0, "no_ask": -0.1,
                               "yes_ask_size": 1.0, "ticker": "T"})
    assert row["yes_ask"] == 1.1
    assert row["net_yes_c"] == pytest.approx(
        (1.0 - 1.1 - gl.taker_fee(1.1)) * 100.0, abs=1e-9)
    assert math.isfinite(row["net_yes_c"])


# --- parity_rows: empty / unquoted reference edges ---------------------------

def test_parity_rows_empty_k_rungs_is_thin():
    """An empty Kalshi book with a rich Polymarket ladder yields no rows and a
    thin regime (offsets is empty, so it cannot reach basis/dispersion)."""
    p = [_p(100000, 0.9), _p(100100, 0.8), _p(100200, 0.7)]
    rows, regime = gl.parity_rows("KXBTCD", [], p)
    assert rows == []
    assert regime == "thin"


def test_parity_rows_all_unquoted_reference_is_coarse():
    """An all-unquoted ladder has an empty unique quoted set -> span 0 ->
    coarse, so every two-sided Kalshi row is reference_too_coarse even though
    the interpolated CDF itself is finite. Distinct from the existing quoted
    single-unique-strike coarse case."""
    k = [_k(100000, 0.5, 0.5), _k(100100, 0.5, 0.5), _k(100200, 0.5, 0.5)]
    p = [_p(100000, 0.9, quoted=False), _p(100100, 0.8, quoted=False),
         _p(100200, 0.7, quoted=False)]
    rows, regime = gl.parity_rows("KXBTCD", k, p)
    assert regime == "coarse"
    assert all(r["status"] == "reference_too_coarse" for r in rows)


# --- scan: empty ladder handling ---------------------------------------------

def test_scan_empty_p_ladder_is_treated_as_unavailable(monkeypatch):
    """pm_rungs returning [] (an event with no markets) is falsy, so scan adds
    no parity rows, leaves regime None, records pm_rungs 0, and emits only the
    fee-floor row. It must not raise or invent a regime."""
    monkeypatch.setattr(gl, "SERIES", ("KXBTCD",))
    monkeypatch.setattr(gl, "PM_SLUGS", {"KXBTCD": "slug"})
    monkeypatch.setattr(gl, "kalshi_rungs", lambda s: [_k(100000, 0.40, 0.60)])
    monkeypatch.setattr(gl, "pm_rungs", lambda slug: [])

    rows, summary = gl.scan()
    s = summary["series"]["KXBTCD"]
    assert s["pm_rungs"] == 0
    assert s["regime"] is None
    assert s["tradeable"] == 0
    assert len(rows) == 1 and rows[0]["kind"] == "fee_floor"
    assert summary["tradeable"] == 0
