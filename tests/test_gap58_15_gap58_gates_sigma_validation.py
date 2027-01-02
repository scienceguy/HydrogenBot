"""GAP58-15 audit tests for scripts/gates_sigma_validation.py.

Covers the pure surface the existing sigma_* suites do not touch:

  * true_range(): first row uses high-low; later rows use
    max(high-low, |high-prev_close|, |low-prev_close|); empty/single/flat
    inputs; numeric-string coercion to float.
  * collect() with a MOCKED kline fetch (no live network): window count,
    V1 == (atr/spot)*sqrt(pi/2), V2 == (atr/spot)/1.6, the V1/V2 ratio
    invariant 1.6*sqrt(pi/2), realized == |log close-to-close|, and the
    empty-candles early return (0, [], [], [], []).

The kline fetch is monkeypatched, so no live network, keys, or services are
touched. Production source is not edited. ASCII only.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import gates_sigma_validation as gsv  # noqa: E402


# --- independent helpers (do not call the function under test) ----------------

def _ref_true_range(candles):
    """Independent Wilder-TR reference implementation."""
    trs = []
    prev = None
    for row in candles:
        h, l, c = float(row[2]), float(row[3]), float(row[4])
        tr = (h - l) if prev is None else max(h - l, abs(h - prev), abs(l - prev))
        trs.append(tr)
        prev = c
    return trs


# --- true_range boundaries ----------------------------------------------------

def test_true_range_empty_returns_empty_list():
    assert gsv.true_range([]) == []


def test_true_range_single_candle_uses_high_low():
    assert gsv.true_range([[0, 100, 110, 90, 105]]) == [20.0]


def test_true_range_first_row_ignores_previous_close():
    # first row: high-low only, even if a "previous" gap would be larger
    candles = [[0, 100, 101, 99, 100], [1, 500, 510, 400, 505]]
    trs = gsv.true_range(candles)
    assert trs[0] == 2.0            # 101-99, NOT a gap from anything
    assert trs[1] == max(110, abs(510 - 100), abs(400 - 100))  # 410


def test_true_range_down_gap_uses_previous_close():
    candles = [[0, 100, 101, 99, 100], [1, 90, 92, 85, 87]]
    trs = gsv.true_range(candles)
    # row2: high-low=7, |92-100|=8, |85-100|=15 -> 15
    assert trs[1] == 15.0


def test_true_range_up_gap_uses_previous_close():
    candles = [[0, 100, 101, 99, 100], [1, 108, 112, 107, 110]]
    trs = gsv.true_range(candles)
    # row2: high-low=5, |112-100|=12, |107-100|=7 -> 12
    assert trs[1] == 12.0


def test_true_range_flat_candles_are_zero():
    candles = [[0, 50, 50, 50, 50], [1, 50, 50, 50, 50]]
    assert gsv.true_range(candles) == [0.0, 0.0]


def test_true_range_coerces_numeric_strings():
    candles = [["0", "100", "110", "90", "105"], ["1", "105", "115", "104", "110"]]
    trs = gsv.true_range(candles)
    assert all(isinstance(t, float) for t in trs)
    assert trs[0] == 20.0
    assert trs[1] == max(11, abs(115 - 105), abs(104 - 105))


def test_true_range_matches_reference_on_random_walk():
    candles = [
        [i, 100 + i, 100 + i + 3, 100 + i - 2, 100 + i + 1]
        for i in range(50)
    ]
    assert gsv.true_range(candles) == _ref_true_range(candles)


# --- collect with mocked kline fetch -------------------------------------------

CANDLES = [
    [0, 100, 101, 99, 100],
    [1, 100, 102, 100, 101],
    [2, 101, 103, 101, 102],
    [3, 102, 104, 102, 103],
    [4, 103, 105, 103, 104],
    [5, 104, 106, 104, 105],
    [6, 105, 107, 105, 106],
]


@pytest.fixture
def _mock_fetch(monkeypatch):
    """Replace the live Binance kline fetch with the fixture candles."""
    candles = list(CANDLES)
    monkeypatch.setattr(
        gsv.binance_feed, "_fetch_klines_paginated",
        lambda url, fetcher, start_ms, end_ms, timeout=30: list(candles),
    )


def test_collect_empty_candles_returns_zero_and_empty_lists(_mock_fetch):
    import gates_sigma_validation as m
    m.binance_feed._fetch_klines_paginated = lambda *a, **k: []
    n, v1, v2, realized, spots = m.collect("BTCUSDT", 12, 14)
    assert n == 0
    assert v1 == [] and v2 == [] and realized == [] and spots == []


def test_collect_window_count(_mock_fetch):
    n, _v1, _v2, _r, _s = gsv.collect("BTCUSDT", 12, 2)
    # i ranges over (atr_len+1 .. len-2) inclusive -> len - atr_len - 2
    assert n == len(CANDLES) - 2 - 2  # 3


def test_collect_v1_v2_ratio_invariant(_mock_fetch):
    _n, v1, v2, _r, _s = gsv.collect("BTCUSDT", 12, 2)
    expected = 1.6 * math.sqrt(math.pi / 2)
    for a, b in zip(v1, v2):
        assert a / b == pytest.approx(expected, rel=1e-12)


def test_collect_v1_and_v2_match_independent_atr_computation(_mock_fetch):
    _n, v1, v2, _r, _s = gsv.collect("BTCUSDT", 12, 2)
    trs = _ref_true_range(CANDLES)
    closes = [float(c[4]) for c in CANDLES]
    atr_len = 2
    expected_v1, expected_v2 = [], []
    for i in range(atr_len + 1, len(CANDLES) - 1):
        spot = closes[i]
        window = trs[i - atr_len + 1:i + 1]
        atr = sum(window) / len(window)
        a = atr / spot
        expected_v1.append(a * math.sqrt(math.pi / 2))
        expected_v2.append(a / 1.6)
    assert v1 == pytest.approx(expected_v1, rel=1e-12)
    assert v2 == pytest.approx(expected_v2, rel=1e-12)


def test_collect_realized_matches_log_close_to_close(_mock_fetch):
    _n, _v1, _v2, realized, _s = gsv.collect("BTCUSDT", 12, 2)
    closes = [float(c[4]) for c in CANDLES]
    expected = [abs(math.log(closes[i + 1] / closes[i]))
                for i in range(3, len(CANDLES) - 1)]
    assert realized == pytest.approx(expected, rel=1e-12)


def test_collect_spots_are_the_window_close_prices(_mock_fetch):
    _n, _v1, _v2, _r, spots = gsv.collect("BTCUSDT", 12, 2)
    closes = [float(c[4]) for c in CANDLES]
    assert spots == pytest.approx([closes[3], closes[4], closes[5]])


def test_collect_atr_len_one_uses_single_true_range(_mock_fetch):
    _n, v1, _v2, _r, _s = gsv.collect("BTCUSDT", 12, 1)
    trs = _ref_true_range(CANDLES)
    closes = [float(c[4]) for c in CANDLES]
    expected = [(trs[i] / closes[i]) * math.sqrt(math.pi / 2)
                for i in range(2, len(CANDLES) - 1)]
    assert v1 == pytest.approx(expected, rel=1e-12)