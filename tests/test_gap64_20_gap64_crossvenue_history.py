#!/usr/bin/env python3
"""GAP64-20: crossvenue_history.py - event_basis() audit tests (DRY-only).

event_basis(event, series, asset, minutes=60) inverts the Kalshi strike ladder
per minute and compares the implied spot to the composite Binance close, using
the PREVIOUS minute's spot/sigma (ts-60) to avoid lookahead bias.

All tests are pure/mocked: candles / spot_closes / sigma_curve are patched and
implied_spot is either stubbed (exact arithmetic) or the real pure function.
No network, keys, services or production edits.

Pinned behaviour (all measured, not assumed):
  * [] when close_time is missing or settled_yes is None;
  * [] when fewer than 4 strikes lie within 2% (strictly) of settle;
  * settled_yes=0 (NO-settled event) currently raises ZeroDivisionError in the
    near-strike filter (settle=0.0) - a known gap, pinned as current behaviour;
  * per-minute rows need >=4 valid rungs, bid/ask non-None, ask>=bid,
    ask-bid<=0.08, 0<mid<1, a spot and sigma at ts-60, minutes_left>0 and a
    non-None implied_spot;
  * basis = implied - spot (2dp), basis_over_sigma = basis /
    (spot*sigma*sqrt(minutes_left)) (3dp or None), minutes_left 1dp, prices 2dp;
  * the window is [close - minutes*60, close) and the ts-60 values (not ts)
    drive each row.
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "crossvenue_history.py"
_spec = importlib.util.spec_from_file_location(
    "_gap64_20_crossvenue_history", TOOL_PATH)
c = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(c)  # __name__ != "__main__": no side effects

CLOSE_TS = 1767225600  # 2026-01-01T00:00:00Z
CLOSE_ISO = "2026-01-01T00:00:00Z"
START_TS = CLOSE_TS - 60 * 60  # the default minutes=60 window start
TICKERS = ["t1", "t2", "t3", "t4"]
STRIKES = {0.985: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"}
ROW_KEYS = {"ts", "event", "strike_count", "minutes_left", "spot", "implied",
            "basis", "sigma_dollars", "basis_over_sigma", "settle"}


def _candle(ts, bid, ask):
    return {"end_period_ts": ts, "yes_bid": {"close": bid},
            "yes_ask": {"close": ask}}


def _candles(ts_list, bid=0.5, ask=0.52):
    return {t: [_candle(ts, bid, ask) for ts in ts_list] for t in TICKERS}


def _event(settled_yes=100, strikes=None, close=CLOSE_ISO):
    return {"event": "EV1", "close_time": close, "expiration_value": 100.0,
            "settled_yes": settled_yes,
            "strikes": dict(STRIKES) if strikes is None else dict(strikes)}


def _implied_fixed(rungs, sigma, mins_left):
    return 1.01


@pytest.fixture
def run(monkeypatch):
    def _run(event, candles_by_ticker, spots, sigmas, implied=None, minutes=60):
        def fake_candles(ticker, series, start, end):
            return [x for x in candles_by_ticker.get(ticker, [])
                    if start <= x["end_period_ts"] < end]

        monkeypatch.setattr(c, "candles", fake_candles)
        monkeypatch.setattr(c, "spot_closes",
                            lambda symbol, start, end: spots)
        monkeypatch.setattr(c, "sigma_curve",
                            lambda symbol, start, end: sigmas)
        monkeypatch.setattr(c.ls, "implied_spot",
                            implied if implied is not None else _implied_fixed)
        return c.event_basis(event, "KXBTCD", "BTC", minutes)
    return _run


def _spots_sigmas(ts_list, spot=0.99, sigma=0.01):
    keys = set(ts_list) | {ts - 60 for ts in ts_list}
    return ({ts: spot for ts in keys}, {ts: sigma for ts in keys})


# ---------------------------------------------------------------------------
# happy path: rows, fields, basis arithmetic, lookahead ts-60
# ---------------------------------------------------------------------------
def test_event_basis_basic_rows_and_fields(run):
    candle_ts = list(range(START_TS + 60, CLOSE_TS, 60))  # 59 minutes
    spots, sigmas = _spots_sigmas(candle_ts)
    rows = run(_event(), _candles(candle_ts), spots, sigmas)
    assert len(rows) == len(candle_ts)
    assert [r["ts"] for r in rows] == candle_ts  # sorted ascending, every minute

    r0 = rows[0]
    assert r0["event"] == "EV1"
    assert r0["strike_count"] == 4
    assert r0["settle"] == 1.0
    assert r0["minutes_left"] == round((CLOSE_TS - r0["ts"]) / 60.0, 1)
    assert r0["spot"] == 0.99
    assert r0["implied"] == 1.01
    assert r0["basis"] == 0.02  # round(1.01 - 0.99, 2)
    assert r0["sigma_dollars"] == round(
        0.99 * 0.01 * math.sqrt(r0["minutes_left"]), 2)
    expected_bos = round(
        (1.01 - 0.99) / (0.99 * 0.01 * math.sqrt(r0["minutes_left"])), 3)
    assert r0["basis_over_sigma"] == expected_bos
    for r in rows:
        assert set(r) == ROW_KEYS
        assert r["basis"] == round(1.01 - r["spot"], 2)
        assert r["basis_over_sigma"] == round(
            (1.01 - r["spot"]) / (r["spot"] * 0.01 * math.sqrt(r["minutes_left"])),
            3) or abs(r["basis_over_sigma"] - round(
                (1.01 - r["spot"]) / (r["spot"] * 0.01 * math.sqrt(r["minutes_left"])), 3)) < 1e-9


def test_event_basis_lookahead_uses_ts_minus_60_not_ts(run):
    # Gapped ladder so ts and ts-60 are distinct keys: the row must read the
    # PREVIOUS minute's spot/sigma, never the current minute's.
    gap_ts = list(range(START_TS + 60, CLOSE_TS, 180))
    candles = _candles(gap_ts)
    spots, sigmas = _spots_sigmas(gap_ts)
    baseline = run(_event(), candles, spots, sigmas)
    assert baseline

    # change only the CURRENT minute's values -> rows unchanged
    spots_future = dict(spots)
    for ts in gap_ts:
        spots_future[ts] = 0.50
    sigmas_future = dict(sigmas)
    for ts in gap_ts:
        sigmas_future[ts] = 0.50
    assert run(_event(), candles, spots_future, sigmas_future) == baseline

    # change only the PREVIOUS minute's values -> rows change (spot 0.50)
    spots_past = dict(spots)
    for ts in gap_ts:
        spots_past[ts - 60] = 0.50
    past_rows = run(_event(), candles, spots_past, sigmas)
    assert past_rows
    assert all(r["spot"] == 0.50 for r in past_rows)
    assert past_rows != baseline


def test_event_basis_window_follows_minutes_argument(run):
    # candles cover 90 minutes; minutes=60 -> 60 rows, minutes=30 -> 30 rows,
    # and the 30-minute rows stay inside the shorter window.
    wide = list(range(CLOSE_TS - 90 * 60 + 60, CLOSE_TS, 60))
    candles = _candles(wide)
    spots, sigmas = _spots_sigmas(wide)
    rows60 = run(_event(), candles, spots, sigmas, minutes=60)
    rows30 = run(_event(), candles, spots, sigmas, minutes=30)
    assert len(rows60) == 60
    assert len(rows30) == 30
    assert all(r["ts"] >= CLOSE_TS - 30 * 60 for r in rows30)
    assert {r["ts"] for r in rows30} <= {r["ts"] for r in rows60}


# ---------------------------------------------------------------------------
# empty-input guards
# ---------------------------------------------------------------------------
def test_event_basis_no_close_time_returns_empty(run):
    ev = {"event": "X", "expiration_value": 100.0, "settled_yes": 100,
          "strikes": dict(STRIKES)}
    assert run(ev, {}, {}, {}) == []


def test_event_basis_missing_settled_yes_returns_empty(run):
    ev = {"event": "X", "close_time": CLOSE_ISO, "strikes": dict(STRIKES)}
    assert run(ev, {}, {}, {}) == []


def test_event_basis_near_fewer_than_four_returns_empty(run):
    ev = _event(strikes={0.90: "a", 0.95: "b", 0.99: "c", 1.0: "d"})
    assert run(ev, {}, {}, {}) == []


def test_event_basis_near_boundary_two_pct_exclusive(run):
    # 0.98 is exactly 2% from settle=1.0 -> excluded; 0.9800001 is inside.
    strikes = {0.98: "a", 0.9800001: "b", 0.99: "c", 0.995: "d", 1.0: "e"}
    candles = {tk: [_candle(START_TS + 60, 0.5, 0.52)] for tk in strikes.values()}
    spots, sigmas = _spots_sigmas([START_TS + 60])
    rows = run(_event(strikes=strikes), candles, spots, sigmas)
    assert len(rows) == 1
    assert rows[0]["strike_count"] == 4  # 0.98 excluded, four kept


def test_event_basis_settled_zero_currently_raises_zero_division(run):
    # KNOWN GAP (recorded, not fixed): a NO-settled event (settled_yes=0)
    # makes settle=0.0 and the 2% near filter divides by zero. This pins the
    # current behaviour for the audit record; update if the production fix lands.
    with pytest.raises(ZeroDivisionError):
        run(_event(settled_yes=0), _candles([START_TS + 60]),
            *(_spots_sigmas([START_TS + 60])))


# ---------------------------------------------------------------------------
# per-minute filters: spread/mid bounds, rungs, lookahead inputs, implied None
# ---------------------------------------------------------------------------
def test_event_basis_spread_boundary_008_allowed_0081_skipped(run):
    # Single-minute window (minutes=1) at ts = close-60; only that ts can row.
    ts = CLOSE_TS - 60
    spots, sigmas = _spots_sigmas([ts])
    allowed = run(_event(), _candles([ts], 0.50, 0.58), spots, sigmas, minutes=1)
    assert len(allowed) == 1 and allowed[0]["ts"] == ts  # spread exactly 0.08
    too_wide = run(_event(), _candles([ts], 0.50, 0.581), spots, sigmas, minutes=1)
    assert too_wide == []  # 0.081 > 0.08


def test_event_basis_mid_outside_unit_interval_skipped(run):
    ts = CLOSE_TS - 60
    spots, sigmas = _spots_sigmas([ts])
    # bid 0.99 / ask 1.01 -> mid 1.0 is not < 1 -> skipped for every ticker
    rows = run(_event(), _candles([ts], 0.99, 1.01), spots, sigmas, minutes=1)
    assert rows == []


def test_event_basis_invalid_candles_leave_too_few_rungs(run):
    ts = CLOSE_TS - 60
    spots, sigmas = _spots_sigmas([ts])
    # three valid tickers + one with ask<bid -> 3 rungs at ts -> skipped
    bad = _candles([ts], 0.50, 0.52)
    bad["t4"] = [_candle(ts, 0.90, 0.50)]  # ask < bid
    assert run(_event(), bad, spots, sigmas, minutes=1) == []
    # all four valid -> the row appears
    assert len(run(_event(), _candles([ts]), spots, sigmas, minutes=1)) == 1


def test_event_basis_missing_spot_or_sigma_skips_minute(run):
    ts = CLOSE_TS - 60
    candles = _candles([ts])
    assert run(_event(), candles, {}, {ts: 0.01}, minutes=1) == []  # no spot
    assert run(_event(), candles, {ts: 0.99}, {}, minutes=1) == []   # no sigma


def test_event_basis_mins_left_zero_skipped(run):
    candles = _candles(list(range(START_TS + 60, CLOSE_TS + 60, 60)))
    spots, sigmas = _spots_sigmas(list(range(START_TS, CLOSE_TS + 60, 60)))
    rows = run(_event(), candles, spots, sigmas)
    assert all(r["ts"] < CLOSE_TS for r in rows)  # the close_ts candle is skipped
    assert len(rows) == 59  # start+60 .. close-60


def test_event_basis_implied_none_skips_that_minute(run):
    candle_ts = list(range(START_TS + 60, CLOSE_TS, 60))
    spots, sigmas = _spots_sigmas(candle_ts)

    def implied_some_none(rungs, sigma, mins_left):
        return None if mins_left == 57.0 else 1.01

    rows = run(_event(), _candles(candle_ts), spots, sigmas, implied_some_none)
    assert len(rows) == len(candle_ts) - 1
    assert all(r["minutes_left"] != 57.0 for r in rows)


def test_event_basis_no_candles_returns_empty(run):
    assert run(_event(), {}, {}, {}) == []


# ---------------------------------------------------------------------------
# integration with the real implied_spot (pure, no network)
# ---------------------------------------------------------------------------
def test_event_basis_real_implied_spot_integration(run):
    candle_ts = list(range(START_TS + 60, CLOSE_TS, 60))
    spots, sigmas = _spots_sigmas(candle_ts)
    # Use the real pure inversion (not the exact-arithmetic stub): the ladder is
    # flat at mid 0.51, so the fit lands at the low strike edge, but the row
    # must still carry every field and consistent arithmetic.
    rows = run(_event(), _candles(candle_ts), spots, sigmas,
               implied=c.ls.implied_spot)
    assert len(rows) == len(candle_ts)
    for r in rows:
        assert set(r) == ROW_KEYS
        assert r["strike_count"] == 4
        assert r["sigma_dollars"] > 0
        assert r["basis_over_sigma"] is not None
        assert min(STRIKES) <= r["implied"] <= max(STRIKES)
        assert abs(r["basis"] - round(r["implied"] - r["spot"], 2)) <= 0.011
        assert r["minutes_left"] == round((CLOSE_TS - r["ts"]) / 60.0, 1)