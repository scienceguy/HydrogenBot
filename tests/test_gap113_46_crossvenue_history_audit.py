#!/usr/bin/env python3
"""GAP113-46: crossvenue_history.py open-edge audit (DRY, test-only).

Prior coverage: test_gap107_07_gap107_crossvenue_history_audit.py (939 lines)
and test_gap47_02_gap47_crossvenue_history_reader.py cover _get, settled_events
boundaries, candles, spot_closes, sigma_curve guards, _ohlc, event_basis
boundaries and main basics. This file pins only what those leave open:

- settled_events: multi-page pagination merged before the limit slice;
  settlement taken from any market in the event; invalid floor_strike skipped;
  expiration_value from the FIRST market; a non-numeric expiration raises
  ValueError (the filter only skips None/"", not unconvertible text).
- candles: a null "candlesticks" key yields None, not [] (current behavior).
- spot_closes: duplicate close timestamps overwrite (last wins); a short row
  raises IndexError.
- sigma_curve: i == window computes once the window holds 6 closes (5 returns);
  a zero close inside the window drops it below 5 returns -> None, while a zero
  outside the window slice does not; a non-numeric close raises ValueError.
- event_basis: sigma_dollars == 0 (spot 0) gives basis_over_sigma None.
- main: --events 0 passes limit 0 and exits 1; a single row suppresses the
  stdev line and writes JSONL; --minutes is forwarded; an empty basis writes
  no output file and exits 1.

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import json
import math
import sys

import pytest
from unittest.mock import Mock, patch

sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue_history as cvh

BASE_MS = 1767225600000
BASE_S = BASE_MS // 1000


def _market(event, iso, expiration="100", floor=100, ticker=None):
    return {"event_ticker": event, "expiration_value": expiration,
            "close_time": iso, "floor_strike": floor,
            "ticker": ticker or (event + "T")}


def _kline_row(index, close=None):
    if close is None:
        close = 100 + index * 0.001
    return [BASE_MS + index * 60000, "100", "101", "99", str(close), "1000"]


def _minute_key(ms):
    sec = ms // 1000
    return sec - sec % 60


def _sample_stdev(close_values):
    rets = [math.log(b / a) for a, b in zip(close_values, close_values[1:])]
    mean = sum(rets) / len(rets)
    return (sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5


# ------------------------------------------------------------------ settled_events


def test_settled_events_pagination_merges_pages_then_slices_limit():
    """Page 2's events are merged before the limit slice, and a null cursor ends the walk."""
    pages = {
        None: {"markets": [_market("EV1", "2026-01-01T00:00:00Z"),
                           _market("EV2", "2026-01-02T00:00:00Z")],
               "cursor": "c1"},
        "c1": {"markets": [_market("EV3", "2026-01-03T00:00:00Z")],
               "cursor": None},
    }
    cursors = []

    def fake_get(path, params, timeout=25):
        cursors.append(params.get("cursor"))
        return pages.get(params.get("cursor"))

    with patch("crossvenue_history._get", side_effect=fake_get), \
            patch("crossvenue_history._settle_yes_cents", return_value=100):
        result = cvh.settled_events("KXBTCD", limit=2)

    assert [e["event"] for e in result] == ["EV3", "EV2"]
    assert cursors == [None, "c1"]


def test_settled_events_settlement_from_any_market_skips_invalid_floor_and_uses_first_expiration():
    """Settlement comes from any market with it, invalid floor_strike values are skipped,
    and expiration_value comes from the first market of the event."""
    markets = [
        _market("EV1", "2026-01-01T00:00:00Z", expiration="100",
                floor="bad", ticker="Tbad"),
        _market("EV1", "2026-01-01T00:00:00Z", expiration="100",
                floor=100.0, ticker="T100"),
        _market("EV1", "2026-01-01T00:00:00Z", expiration="100",
                floor=None, ticker="TNone"),
    ]

    def settle_yes(ticker):
        return None if ticker in ("Tbad", "TNone") else 100

    with patch("crossvenue_history._get",
               return_value={"markets": markets, "cursor": None}), \
            patch("crossvenue_history._settle_yes_cents", side_effect=settle_yes):
        result = cvh.settled_events("KXBTCD", limit=5)

    assert len(result) == 1
    event = result[0]
    assert event["strikes"] == {100.0: "T100"}
    assert event["settled_yes"] == 100
    assert event["expiration_value"] == 100.0
    assert event["close_time"] == "2026-01-01T00:00:00Z"


def test_settled_events_non_numeric_expiration_value_raises_value_error():
    """The skip filter only drops None/"" so "abc" reaches float() and raises."""
    markets = [_market("EVX", "2026-01-01T00:00:00Z", expiration="abc")]
    with patch("crossvenue_history._get",
               return_value={"markets": markets, "cursor": None}), \
            patch("crossvenue_history._settle_yes_cents", return_value=100):
        with pytest.raises(ValueError):
            cvh.settled_events("KXBTCD", limit=5)


# ---------------------------------------------------------------------- candles


def test_candles_null_candlesticks_key_returns_none_current_behavior():
    """Current behavior: a null "candlesticks" key yields None, not []."""
    with patch("crossvenue_history._get",
               return_value={"candlesticks": None}):
        assert cvh.candles("T1", "KXBTCD", 1, 2) is None


# ------------------------------------------------------------------- spot_closes


def test_spot_closes_duplicate_close_timestamp_last_wins():
    """Two klines with the same close key collapse to one entry, last close wins."""
    rows = [[BASE_MS, "100", "101", "99", "100", "1"],
            [BASE_MS, "102", "103", "101", "105", "1"]]
    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=rows):
        result = cvh.spot_closes("BTCUSDT", BASE_S, BASE_S + 1000)

    key = _minute_key(BASE_MS + 60000)
    assert key in result
    assert result[key] == 105.0
    assert len(result) == 1


def test_spot_closes_short_row_raises_index_error():
    """A row that stops before the close column raises IndexError (no guard)."""
    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=[[BASE_MS, "100"]]):
        with pytest.raises(IndexError):
            cvh.spot_closes("BTCUSDT", BASE_S, BASE_S + 1000)


# ------------------------------------------------------------------- sigma_curve


def test_sigma_curve_i_equal_window_computes_with_exactly_five_returns():
    """i == window is the first computed index: 6 closes give exactly 5 returns."""
    rows = [_kline_row(i) for i in range(8)]
    closes = [100 + i * 0.001 for i in range(8)]

    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=rows):
        result = cvh.sigma_curve(
            "BTCUSDT", BASE_S, (BASE_MS + 8 * 60000) // 1000, window=6)

    key6 = _minute_key(BASE_MS + 7 * 60000)
    key7 = _minute_key(BASE_MS + 8 * 60000)
    assert result[key6] == pytest.approx(
        _sample_stdev(closes[0:6]), rel=1e-12, abs=0.0)
    assert result[key7] == pytest.approx(
        _sample_stdev(closes[1:7]), rel=1e-12, abs=0.0)


def test_sigma_curve_zero_close_inside_window_drops_below_five_returns_outside_does_not():
    """A zero close inside the i=window window gives < 5 returns (None); outside it
    the slice still has 6 closes and computes."""
    rows = [_kline_row(i) for i in range(8)]
    closes = [100 + i * 0.001 for i in range(8)]
    expected = _sample_stdev(closes[1:7])

    inside = [list(r) for r in rows]
    inside[3][4] = "0"
    outside = [list(r) for r in rows]
    outside[0][4] = "0"

    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=inside):
        result_inside = cvh.sigma_curve(
            "BTCUSDT", BASE_S, (BASE_MS + 8 * 60000) // 1000, window=6)
    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=outside):
        result_outside = cvh.sigma_curve(
            "BTCUSDT", BASE_S, (BASE_MS + 8 * 60000) // 1000, window=6)

    key7 = _minute_key(BASE_MS + 8 * 60000)
    assert result_inside.get(key7) is None
    assert result_outside.get(key7) == pytest.approx(expected, rel=1e-12, abs=0.0)


def test_sigma_curve_non_numeric_close_raises_value_error():
    """sigma_curve float()s the close with no guard, so a bad close propagates."""
    rows = [_kline_row(i) for i in range(8)]
    rows[0][4] = "abc"
    with patch("crossvenue_history.binance_feed.composite_klines_range",
               return_value=rows):
        with pytest.raises(ValueError):
            cvh.sigma_curve(
                "BTCUSDT", BASE_S, (BASE_MS + 8 * 60000) // 1000, window=6)


# ----------------------------------------------------------------- event_basis


def test_event_basis_zero_sigma_dollars_gives_none_basis_over_sigma():
    """spot 0 makes sigma_dollars 0, so basis_over_sigma is None instead of div-by-zero."""
    ts = 1767225540
    event = {"event": "EV1", "close_time": "2026-01-01T00:00:00Z",
             "expiration_value": 100.0, "settled_yes": 100,
             "strikes": {0.981: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"}}

    def candles_side(ticker, series, start_ts, end_ts):
        return [{"end_period_ts": ts, "yes_bid": {"close": 0.5},
                "yes_ask": {"close": 0.52}} for _ in event["strikes"]]

    with patch("crossvenue_history.candles", side_effect=candles_side), \
            patch("crossvenue_history.spot_closes",
                  return_value={ts - 60: 0.0}), \
            patch("crossvenue_history.sigma_curve",
                  return_value={ts - 60: 0.01}), \
            patch("crossvenue_history.ls.implied_spot",
                  lambda rungs, sigma, mins_left: 1.01):
        result = cvh.event_basis(event, "KXBTCD", "BTC")

    assert len(result) == 1
    assert result[0]["sigma_dollars"] == 0.0
    assert result[0]["basis_over_sigma"] is None


# ------------------------------------------------------------------------- main


def test_main_events_zero_passes_limit_zero_and_exits_1(monkeypatch, capsys):
    """--events 0 becomes limit 0, which yields no rows and exit 1."""
    settled = Mock(return_value=[])
    monkeypatch.setattr(
        sys, "argv",
        ["crossvenue_history.py", "--series", "KXBTCD", "--events", "0"])
    with patch("crossvenue_history.settled_events", settled):
        rc = cvh.main()

    out = capsys.readouterr().out
    assert rc == 1
    assert settled.call_args.kwargs["limit"] == 0
    assert "no data" in out


def test_main_single_row_suppresses_stdev_and_writes_jsonl_and_forwards_minutes(
        monkeypatch, tmp_path, capsys):
    """One row prints no stdev line, writes one JSONL row, and forwards --minutes."""
    out_path = tmp_path / "basis.jsonl"
    event = {"event": "EV1", "expiration_value": 100.0}
    row = {"ts": 1767225540, "event": "EV1", "strike_count": 4,
           "minutes_left": 1.0, "spot": 100.0, "implied": 100.01,
           "basis": 0.01, "sigma_dollars": 1.0, "basis_over_sigma": 0.01,
           "settle": 1.0}
    settled = Mock(return_value=[event])
    basis = Mock(return_value=[row])
    monkeypatch.setattr(
        sys, "argv",
        ["crossvenue_history.py", "--series", "KXBTCD",
         "--minutes", "5", "--out", str(out_path)])

    with patch("crossvenue_history.settled_events", settled), \
            patch("crossvenue_history.event_basis", basis):
        rc = cvh.main()

    out = capsys.readouterr().out
    assert rc == 0
    # The per-basis stdev line is suppressed for one row; the over-sigma line
    # also contains the word "stdev" with a single space, so match its indent.
    assert "stdev   " not in out
    assert "--basis-dollars 0.01" in out
    assert out_path.exists()
    lines = out_path.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == row
    basis.assert_called_once_with(event, "KXBTCD", "BTC", 5)
    assert settled.call_args.kwargs["limit"] == 24


def test_main_empty_basis_exits_1_and_writes_no_output_file(
        monkeypatch, tmp_path, capsys):
    """An event with no usable observations yields exit 1 and no output file."""
    out_path = tmp_path / "should_not_exist.jsonl"
    event = {"event": "EV1", "expiration_value": 100.0}
    monkeypatch.setattr(
        sys, "argv",
        ["crossvenue_history.py", "--series", "KXBTCD",
         "--out", str(out_path)])

    with patch("crossvenue_history.settled_events",
               Mock(return_value=[event])), \
            patch("crossvenue_history.event_basis", Mock(return_value=[])):
        rc = cvh.main()

    out = capsys.readouterr().out
    assert rc == 1
    assert "no usable observations" in out
    assert "no data" in out
    assert not out_path.exists()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
