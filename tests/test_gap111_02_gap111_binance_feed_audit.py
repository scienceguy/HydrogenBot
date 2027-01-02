#!/usr/bin/env python3
"""GAP111-02 edge audit: binance_feed.py (1160 lines).

Existing coverage this pass builds on (all green):
  GAP100-07 / GAP101-08 / GAP102-09 / GAP48-01 / GAP63-24 primary surface
  (WS cache, spot/get_price/price_sources/composite_price, prob_above
  basics incl. nan and zero inputs, sigma_per_minute/composite_sigma
  basics, get_klines_range forward pagination, stream_trades malformed
  frames and reconnect/backoff).
  GAP105-10 second pass (23 tests): _remaining floor, OKX reverse
  pagination (envelope unwrap, prepend, oldest-first, per-page limit),
  OKX stall/no-progress break, unknown base/bar mapping, composite
  None->OKX fallback, sigma exactly 10 vs 9 klines, inf close raising
  ValueError, prob_above huge-sigma/huge-minutes/OTM saturation,
  momentum zero first close and exactly-lookback+1, _yahoo_price unknown
  commodity and cache TTL, _okx_klines/_coinbase_klines conversion.

Gaps this pass FILLS (each pins current behaviour; where the code has no
validation the test records the gap rather than pretending it is safe):

  G1 prob_above infinite inputs: an infinite STRIKE raises ValueError
     (math domain error from log(0)) instead of returning 0.0; infinite
     sigma or minutes_left returns nan (no finite guard); infinite spot
     saturates to 1.0. GAP102-09 pins nan/zero/positive inputs, not inf.
  G2 composite_klines_range with Binance returning an EMPTY LIST ([] rather
     than None) returns [] and never calls the OKX fallback - GAP105-10
     pins the None fallback, not the empty-list case.
  G3 _get_okx_klines_range malformed rows: a row shorter than 6 columns
     raises IndexError and a non-numeric close raises ValueError, both
     escaping the per-page try/except that returns None on fetch errors
     (the conversion happens after the loop).
  G4 momentum_cached sticky None: a failed refresh (momentum_signal ->
     None) is stored with the new timestamp as the age marker, so the NEXT
     call within the TTL returns the cached None without refetching; only
     after the TTL does it retry.
  G5 momentum_signal zero lookback under-samples: lookback_1m=0 needs only
     ONE 1m row (not two) and reports velocity_1m 0.0 / NEUTRAL instead of
     None - the >=2 regression gate is skipped for a zero lookback.
  G6 momentum_signal malformed short row in the 1m series raises IndexError
     (k[4] on a 4-column row); stream_trades skips malformed frames, but
     the klines path has no row-length validation.

Pure/mocked fixtures, no live network/keys/services, ASCII only, no
production edits. Characterization tests for known gaps: if a future change
adds validation, fails closed, or dedupes, update the affected test to the
safe behavior rather than deleting it.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import binance_feed as bf  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_momentum_cache():
    bf._momentum_cache.clear()
    yield
    bf._momentum_cache.clear()


# --- G1: prob_above infinite inputs ---------------------------------------

def test_prob_above_infinite_strike_raises_value_error():
    """Gap: strike=inf is not rejected; log(spot/inf)=log(0) raises ValueError
    from the prob_above body instead of returning 0.0 (below strike)."""
    with pytest.raises(ValueError, match="math domain error"):
        bf.prob_above(100.0, float("inf"), 0.1, 10)


def test_prob_above_infinite_sigma_and_minutes_return_nan():
    """Gap: infinite sigma or minutes_left produce nan (inf/inf -> nan) with
    no isfinite guard; GAP102-09 pins nan only for zero/nan inputs."""
    assert math.isnan(bf.prob_above(100.0, 100.0, float("inf"), 10))
    assert math.isnan(bf.prob_above(100.0, 100.0, 0.1, float("inf")))


def test_prob_above_infinite_spot_saturates_to_one():
    """Characterization: infinite spot is not rejected and saturates to 1.0
    through erf(inf). Recorded as current behavior, not endorsed."""
    assert bf.prob_above(float("inf"), 100.0, 0.1, 10) == 1.0


# --- G2: composite_klines_range empty-list short circuit --------------------

def test_composite_klines_range_binance_empty_list_does_not_fall_back(monkeypatch):
    """Gap: Binance returning [] (empty, not None) short-circuits the fallback,
    so OKX is never consulted and the caller gets an empty list. GAP105-10
    pins the None fallback, not this empty-list case."""
    okx_calls = {"n": 0}

    def okx_fake(*args, **kwargs):
        okx_calls["n"] += 1
        return [[1, 2, 3, 4, 5, 6]]

    monkeypatch.setattr(bf, "get_klines_range", lambda *a, **k: [])
    monkeypatch.setattr(bf, "_get_okx_klines_range", okx_fake)

    out = bf.composite_klines_range("BTCUSDT", 0, 100000)

    assert out == []
    assert okx_calls["n"] == 0


# --- G3: _get_okx_klines_range malformed rows escape the try ----------------

def _okx_response(payload):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    return _Resp()


def test_okx_klines_range_short_row_raises_index_error(monkeypatch):
    """Gap: a 4-column OKX row raises IndexError in the post-loop conversion,
    outside the per-page try/except that returns None on fetch errors."""
    monkeypatch.setattr(
        bf, "_session",
        type("S", (), {"get": lambda self, u, params=None, timeout=None:
                       _okx_response({"data": [[1000, 1, 2, 3]]})})(),
    )
    with pytest.raises(IndexError):
        bf._get_okx_klines_range("BTCUSDT", 0, 10**9, "1m", 5)


def test_okx_klines_range_non_numeric_close_raises_value_error(monkeypatch):
    """Gap: a 6-column row with a non-numeric close raises ValueError in the
    post-loop conversion, not None like a failed fetch."""
    monkeypatch.setattr(
        bf, "_session",
        type("S", (), {"get": lambda self, u, params=None, timeout=None:
                       _okx_response({"data": [[1000, 1, 2, 3, "abc", 5]]})})(),
    )
    with pytest.raises(ValueError):
        bf._get_okx_klines_range("BTCUSDT", 0, 10**9, "1m", 5)


# --- G4: momentum_cached sticky None -----------------------------------------

def test_momentum_cached_none_failure_is_sticky_for_ttl(monkeypatch):
    """Gap: a None refresh is cached with the new timestamp as the age marker,
    so the next call inside the TTL returns the cached None without
    refetching; only after the TTL does it retry."""
    calls = {"n": 0}

    def fake(base):
        calls["n"] += 1
        return None if calls["n"] == 1 else {"n": calls["n"]}

    monkeypatch.setattr(bf, "momentum_signal", fake)

    assert bf.momentum_cached("BTC", ttl=30) is None
    assert calls["n"] == 1
    # Within the TTL the sticky None is served; no second fetch.
    assert bf.momentum_cached("BTC", ttl=30) is None
    assert calls["n"] == 1
    # After the TTL the entry is no longer fresh and a real retry happens.
    bf._momentum_cache["BTC"] = (0.0, 0.0, None)
    assert bf.momentum_cached("BTC", ttl=30) == {"n": 2}
    assert calls["n"] == 2


# --- G5/G6: momentum_signal lookback/row-shape edges ---------------------------

def test_momentum_signal_zero_lookback_under_samples_single_1m_row(monkeypatch):
    """Gap: lookback_1m=0 only needs ONE 1m row (not two), so the >=2
    regression gate is skipped and velocity_1m is 0.0 / NEUTRAL instead of
    None. The normal-lookback minimum is pinned by GAP105-10."""
    def fake_multi(base, interval, limit, timeout=10):
        if interval == "5m":
            return [[1000, 1, 1, 1, 100.0, 1]]
        return [[2000, 1, 1, 1, 101.0, 1]]

    monkeypatch.setattr(bf, "_fetch_klines_multi", fake_multi)

    out = bf.momentum_signal("BTC", 0, 0)

    assert out is not None
    assert out["change_5m"] == 0.0
    assert out["velocity_1m"] == 0.0
    assert out["direction"] == "NEUTRAL"
    assert out["aligned"] is False


def test_momentum_signal_short_1m_row_raises_index_error(monkeypatch):
    """Gap: a 4-column row in the 1m series raises IndexError on k[4] with no
    row-length validation, even though stream_trades skips malformed frames."""
    def fake_multi(base, interval, limit, timeout=10):
        if interval == "5m":
            return [[1000, 1, 1, 1, 100.0, 1], [1100, 1, 1, 1, 101.0, 1]]
        return [[2000, 1, 1, 1, 101.0, 1], [3000, 1, 1, 1]]

    monkeypatch.setattr(bf, "_fetch_klines_multi", fake_multi)

    with pytest.raises(IndexError):
        bf.momentum_signal("BTC", 1, 1)