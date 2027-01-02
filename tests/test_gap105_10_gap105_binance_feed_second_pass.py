#!/usr/bin/env python3
"""Gap105-10 second-pass audit: binance_feed.py (1115 lines).

Existing suites (test_binance_feed.py, test_binance_feed_ws.py,
test_gap100_07, test_gap101_08, test_gap102_09, test_gap48_01,
test_gap63_24 -- 216 tests total) pin the primary surface, including:
WS cache basics, spot/get_price/price_sources/composite_price fallbacks,
prob_above basics, sigma_per_minute/composite_sigma basics (OKX fallback),
get_klines_range FORWARD pagination (gap63_24), _fetch_klines_multi's
non-crypto guard, and momentum_cached TTL.

This file adds ONLY the gaps those leave open:

  G1 _remaining: the max(1, ...) floor -- a deadline in the past or exactly
     at now still yields 1, never 0/negative; normal case floors to int.
  G2 _get_okx_klines_range / reverse pagination (after-cursor, unwrap the
     data envelope, prepend, oldest-first conversion, per-page limit
     continuation) -- gap63_24 only covers the forward Binance path, so the
     OKX reverse path is open.
  G3 _get_okx_klines_range: unknown base returns None before any request,
     and the interval->OKX bar mapping (1H/4H/1D/unknown->1m).
  G4 reverse pagination stall: a page that does not advance the cursor is
     broken out of instead of looping (OKX's own loop, pinned here; GAP107-STALL2
     fixes the direction-aware guard in the SHARED _fetch_klines_paginated helper
     - see tests/test_gap107_stall_guard_fix.py for the shared-helper walk).
  G5 composite_klines_range: Binance success short-circuits (no OKX call),
     and Binance None falls through to OKX.
  G6 sigma_per_minute boundaries: exactly 10 klines proceeds (>=10 gate),
     9 returns None (<10 gate); and an inf close is NOT filtered -- it reaches
     math.log(0) and raises ValueError (the positivity filter only checks >0,
     unlike composite_price's isfinite filter) -- pinned as that exception.
  G7 prob_above saturation: huge sigma and huge minutes_left at spot==strike
     both saturate to 0.0; far OTM spot saturates to 1.0 within float
     precision (erf saturation is not bit-exact).
  G8 momentum_signal: a zero first 5m close hits the `closes_5m[0] > 0`
     guard and yields change_5m 0.0 / NEUTRAL instead of ZeroDivisionError;
     exactly lookback+1 candles per timeframe is enough (boundary).
  G9 _yahoo_price: an unknown commodity (not in COMMODITY_YAHOO_SYMBOLS)
     returns None before any request; and its _commodity_cache TTL is
     refreshed after expiry (the momentum cache TTL is already covered, this
     one is not).
  G10 _okx_klines / _coinbase_klines direct conversion: newest-first rows are
     reversed and padded to the Binance 12-column shape; empty data -> None;
     Coinbase column order (low/high/open/close/volume) is pinned.

Note on G2 mocks: the production function unwraps the real
{"code":..., "data":[...]} OKX envelope and walks older data with OKX
"after" (fixed in ee56327 after the first audit pass), so the mocks return
that envelope and the multi-page test asserts the intended 102-row/2-request
result. The stall test still pins the no-progress break.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import binance_feed as bf


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _fake_session_pages(pages):
    """pages: dict mapping str(cursor) -> bare list of OKX rows.

    _get_okx_klines_range unwraps the real {"data": [...]} envelope and
    walks older data with OKX 'after', so the mock returns that envelope.
    """
    calls = []

    def get(url, params=None, timeout=None, **kw):
        cursor = str((params or {}).get("after", ""))
        calls.append((url, params))
        payload = pages[cursor] if callable(pages) else pages.get(cursor, [])
        return _FakeResp({"data": payload})

    return get, calls


# ---------------------------------------------------------------------------
# G1 - _remaining floor
# ---------------------------------------------------------------------------

def test_remaining_floors_at_one_past_or_at_deadline(monkeypatch):
    monkeypatch.setattr(bf.time, "monotonic", lambda: 1000.0)
    assert bf._remaining(10, 999.0) == 1          # already past
    assert bf._remaining(10, 1000.0) == 1          # exactly now -> int(0) floored
    assert bf._remaining(10, 1000.5) == 1          # int(0.5) == 0 floored


def test_remaining_floors_seconds_left_to_int(monkeypatch):
    monkeypatch.setattr(bf.time, "monotonic", lambda: 1000.0)
    assert bf._remaining(10, 1002.7) == 2          # floors, does not round up
    assert bf._remaining(10, 1010.0) == 10


# ---------------------------------------------------------------------------
# G2/G3/G4 - OKX reverse pagination via _get_okx_klines_range
# ---------------------------------------------------------------------------

def test_get_okx_klines_range_single_page_newest_first_to_oldest_first(monkeypatch):
    get, calls = _fake_session_pages({
        "10000": [[10000, 10.0, 11.0, 9.0, 10.5, 1.0],
                  [9000, 20.0, 21.0, 19.0, 20.5, 2.0],
                  [8000, 30.0, 31.0, 29.0, 30.5, 3.0]],
    })
    monkeypatch.setattr(bf._session, "get", get)

    out = bf._get_okx_klines_range("BTCUSDT", 1000, 10000, "1m", 5)

    assert out is not None
    # oldest first: ts ascending, and each row converted/padded to 12 cols
    assert [int(k[0]) for k in out] == [8000, 9000, 10000]
    # oldest first: out[0] is the 8000 row, out[-1] is the 10000 row
    assert out[0][0] == 8000
    assert out[0][1:] == [30.0, 31.0, 29.0, 30.5, 3.0] + [0.0] * 6
    assert out[-1][0] == 10000
    assert out[-1][1:] == [10.0, 11.0, 9.0, 10.5, 1.0] + [0.0] * 6
    assert len(out[0]) == 12
    # the after cursor starts at end_ms and the request used it (ee56327: OKX
    # walks older data with 'after', not 'before')
    assert calls[0][1]["after"] == "10000"
    assert calls[0][1]["instId"] == "BTC-USDT"


def test_get_okx_klines_range_multi_page_prepends_in_order(monkeypatch):
    end = 10_000
    page1 = [[ts, 1.0, 2.0, 0.5, 1.5, 1.0]
             for ts in range(end, end - 100, -1)]          # 100 rows, newest-first
    page2 = [[end - 120, 1.0, 2.0, 0.5, 1.5, 1.0],
             [end - 150, 1.0, 2.0, 0.5, 1.5, 1.0]]        # 2 rows, newest-first
    get, calls = _fake_session_pages({
        str(end): page1,
        str(end - 100): page2,
    })
    monkeypatch.setattr(bf._session, "get", get)

    out = bf._get_okx_klines_range("BTCUSDT", 1, end, "1m", 5)

    assert out is not None
    timestamps = [int(k[0]) for k in out]
    assert len(out) == 102
    assert timestamps == sorted(timestamps)                # globally oldest-first
    assert timestamps[0] == end - 150
    assert timestamps[-1] == end
    # two requests: first page full (limit 100) continues, second short stops
    assert len(calls) == 2
    assert calls[0][1]["after"] == str(end)
    assert calls[1][1]["after"] == str(end - 100)


def test_get_okx_klines_range_stalls_when_cursor_does_not_advance(monkeypatch):
    end = 5_000
    # A full page whose oldest bar is end+1: before=end returns data with
    # oldest end+1, so the next cursor (end) is <= previous (end) -> stall.
    stuck = [[ts, 1.0, 2.0, 0.5, 1.5, 1.0] for ts in range(end + 100, end, -1)]
    get, calls = _fake_session_pages({str(end): stuck})
    monkeypatch.setattr(bf._session, "get", get)

    out = bf._get_okx_klines_range("BTCUSDT", 1, end, "1m", 5)

    assert out is not None
    assert len(out) == 100        # partial page returned, not an infinite loop
    assert len(calls) == 1        # stopped on the stall guard


def test_get_okx_klines_range_unknown_base_returns_none_without_request(monkeypatch):
    calls = []

    def get(*a, **kw):
        calls.append((a, kw))
        raise AssertionError("no request should be made for an unmapped base")

    monkeypatch.setattr(bf._session, "get", get)
    assert bf._get_okx_klines_range("EURUSD", 0, 1000) is None
    assert calls == []


def test_get_okx_klines_range_maps_interval_to_okx_bar(monkeypatch):
    seen = {}

    def get(url, params=None, timeout=None, **kw):
        seen["bar"] = (params or {}).get("bar")
        return _FakeResp({"data": [[1000, 1.0, 2.0, 0.5, 1.5, 1.0]]})

    monkeypatch.setattr(bf._session, "get", get)
    for interval, expected in (("1m", "1m"), ("5m", "5m"), ("15m", "15m"),
                              ("1H", "1H"), ("4H", "4H"), ("1D", "1D"),
                              ("7d", "1m")):  # unmapped -> OKX default 1m
        seen.clear()
        bf._get_okx_klines_range("BTCUSDT", 0, 2000, interval, 5)
        assert seen["bar"] == expected, interval


# ---------------------------------------------------------------------------
# G5 - composite_klines_range fallback
# ---------------------------------------------------------------------------

def test_composite_klines_range_prefers_binance_and_skips_okx(monkeypatch):
    binance_rows = [[1, 2.0, 3.0, 1.0, 2.5, 1.0] + [0] * 6]
    monkeypatch.setattr(bf, "get_klines_range", lambda *a, **k: binance_rows)
    okx_calls = []
    monkeypatch.setattr(bf, "_get_okx_klines_range",
                        lambda *a, **k: okx_calls.append(a) or [[9]])
    assert bf.composite_klines_range("BTCUSDT", 0, 100) == binance_rows
    assert okx_calls == []  # Binance succeeded: no OKX request


def test_composite_klines_range_falls_back_to_okx_when_binance_none(monkeypatch):
    okx_rows = [[5, 6.0, 7.0, 4.0, 6.5, 1.0] + [0] * 6]
    monkeypatch.setattr(bf, "get_klines_range", lambda *a, **k: None)
    monkeypatch.setattr(bf, "_get_okx_klines_range", lambda *a, **k: okx_rows)
    assert bf.composite_klines_range("BTCUSDT", 0, 100) == okx_rows


# ---------------------------------------------------------------------------
# G6 - sigma_per_minute boundaries and the unfiltered inf close
# ---------------------------------------------------------------------------

def _klines_with_closes(closes):
    return [[i * 60_000, 1.0, 1.0, 1.0, float(c), 1.0] + [0] * 6
            for i, c in enumerate(closes)]


def test_sigma_per_minute_exactly_ten_klines_proceeds(monkeypatch):
    # 10 closes -> 9 returns, satisfying both the >=10 klines and >=5 rets gates
    monkeypatch.setattr(bf, "get_klines",
                        lambda *a, **k: _klines_with_closes([100 + i for i in range(10)]))
    assert bf.sigma_per_minute("BTCUSDT", 9) is not None


def test_sigma_per_minute_nine_klines_returns_none(monkeypatch):
    monkeypatch.setattr(bf, "get_klines",
                        lambda *a, **k: _klines_with_closes([100 + i for i in range(9)]))
    assert bf.sigma_per_minute("BTCUSDT", 8) is None


def test_sigma_per_minute_inf_close_raises_instead_of_returning(monkeypatch):
    """Pinned gap: the return filter only checks a>0 and b>0, so an inf close
    reaches math.log(0) and raises ValueError; sigma_per_minute has no
    isfinite guard (composite_price filters isfinite but this path does not)."""
    closes = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0,
              108.0, 109.0, float("inf"), 111.0]
    monkeypatch.setattr(bf, "get_klines",
                        lambda *a, **k: _klines_with_closes(closes))
    with pytest.raises(ValueError):
        bf.sigma_per_minute("BTCUSDT", 11)


# ---------------------------------------------------------------------------
# G7 - prob_above saturation
# ---------------------------------------------------------------------------

def test_prob_above_saturates_to_zero_for_huge_sigma():
    # spot == strike: the -0.5*denom^2 term dominates and drives d2 -> -inf
    assert bf.prob_above(100.0, 100.0, 1e6, 60.0) == 0.0


def test_prob_above_saturates_to_zero_for_huge_minutes_at_spot():
    assert bf.prob_above(100.0, 100.0, 0.2, 1e12) == 0.0


def test_prob_above_saturates_to_one_for_far_otm_spot():
    # erf saturates numerically: not bit-exact 1.0, but within float precision
    assert bf.prob_above(1e6, 100.0, 0.2, 60.0) > 0.999999


# ---------------------------------------------------------------------------
# G8 - momentum_signal zero-close guard and lookback boundary
# ---------------------------------------------------------------------------

def test_momentum_signal_zero_first_close_gives_zero_change_not_zero_division(
        monkeypatch):
    rows5 = [[i * 300_000, 1.0, 1.0, 1.0, c, 1.0] + [0] * 6
             for i, c in enumerate([0.0, 20.0, 40.0, 60.0, 80.0, 100.0])]
    rows1 = [[i * 60_000, 1.0, 1.0, 1.0, 100.0 + i, 1.0] + [0] * 6
             for i in range(11)]

    def fake_fetch(base, interval, limit, timeout=10):
        return rows5 if interval == "5m" else rows1

    monkeypatch.setattr(bf, "_fetch_klines_multi", fake_fetch)
    sig = bf.momentum_signal("BTC", lookback_5m=5, lookback_1m=10)

    assert sig is not None
    assert sig["change_5m"] == 0.0      # guarded, not ZeroDivisionError
    assert sig["direction"] == "NEUTRAL"
    assert sig["aligned"] is False


def test_momentum_signal_exactly_lookback_plus_one_is_enough(monkeypatch):
    rows5 = [[i * 300_000, 1.0, 1.0, 1.0, 100.0 + i, 1.0] + [0] * 6
             for i in range(6)]        # lookback_5m + 1
    rows1 = [[i * 60_000, 1.0, 1.0, 1.0, 100.0 + i, 1.0] + [0] * 6
             for i in range(11)]       # lookback_1m + 1

    def fake_fetch(base, interval, limit, timeout=10):
        assert limit == (6 if interval == "5m" else 11)
        return rows5 if interval == "5m" else rows1

    monkeypatch.setattr(bf, "_fetch_klines_multi", fake_fetch)
    sig = bf.momentum_signal("BTC", lookback_5m=5, lookback_1m=10)
    assert sig is not None
    assert sig["timestamp"] == rows1[-1][0] / 1000.0


# ---------------------------------------------------------------------------
# G9 - _yahoo_price unknown symbol and cache TTL
# ---------------------------------------------------------------------------

_YAHOO_OK = {"chart": {"result": [{"meta": {"regularMarketPrice": 123.4}}]}}


def test_yahoo_price_unknown_commodity_returns_none_without_request(monkeypatch):
    calls = []

    def get(*a, **kw):
        calls.append((a, kw))
        raise AssertionError("no request for an unmapped commodity")

    monkeypatch.setattr(bf._session, "get", get)
    assert bf._yahoo_price("NOTACOMMODITY") is None
    assert calls == []


def test_yahoo_price_cache_ttl_hit_then_refetch(monkeypatch):
    bf._commodity_cache.clear()
    monkeypatch.setattr(bf, "COMMODITY_CACHE_TTL_S", 0.05)
    calls = []

    def get(url, **kw):
        calls.append(url)
        return _FakeResp(_YAHOO_OK)

    monkeypatch.setattr(bf._session, "get", get)

    first = bf._yahoo_price("SILVER")
    second = bf._yahoo_price("SILVER")
    assert first == 123.4 and second == 123.4
    assert len(calls) == 1               # within TTL: cached

    import time as _time
    _time.sleep(0.06)                    # beyond the 0.05s TTL
    third = bf._yahoo_price("SILVER")
    assert third == 123.4
    assert len(calls) == 2              # expired: refetched


# ---------------------------------------------------------------------------
# G10 - _okx_klines / _coinbase_klines direct conversion
# ---------------------------------------------------------------------------

def test_okx_klines_reverses_newest_first_and_pads(monkeypatch):
    payload = [[2000, 2.0, 3.0, 1.0, 2.5, 2.0],
               [1000, 1.0, 2.0, 0.5, 1.5, 1.0]]
    monkeypatch.setattr(bf._session, "get",
                        lambda *a, **k: _FakeResp({"data": payload}))
    out = bf._okx_klines("BTC", "1m", 2)
    assert out == [
        [1000, 1.0, 2.0, 0.5, 1.5, 1.0, 0, 0, 0, 0, 0, 0],
        [2000, 2.0, 3.0, 1.0, 2.5, 2.0, 0, 0, 0, 0, 0, 0],
    ]


def test_okx_klines_empty_data_returns_none(monkeypatch):
    monkeypatch.setattr(bf._session, "get",
                        lambda *a, **k: _FakeResp({"data": []}))
    assert bf._okx_klines("BTC", "1m", 2) is None


def test_coinbase_klines_reverses_and_maps_columns(monkeypatch):
    # Coinbase: [ts, low, high, open, close, volume], NEWEST-first
    payload = [[2000, 1.0, 3.0, 2.0, 2.5, 2.0],
               [1000, 0.5, 2.0, 1.0, 1.5, 1.0]]
    monkeypatch.setattr(bf._session, "get",
                        lambda *a, **k: _FakeResp(payload))
    out = bf._coinbase_klines("BTC", 60, 2)
    assert out == [
        [1000000, 1.0, 2.0, 0.5, 1.5, 1.0, 0, 0, 0, 0, 0, 0],
        [2000000, 2.0, 3.0, 1.0, 2.5, 2.0, 0, 0, 0, 0, 0, 0],
    ]


def test_coinbase_klines_empty_data_returns_none(monkeypatch):
    monkeypatch.setattr(bf._session, "get", lambda *a, **k: _FakeResp([]))
    assert bf._coinbase_klines("BTC", 60, 2) is None