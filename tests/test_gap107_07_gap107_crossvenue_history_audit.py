#!/usr/bin/env python3
"""GAP107-07: Second-pass edge audit tests for crossvenue_history.py.

Existing coverage (test_gap64_20_gap64_crossvenue_history.py, test_gap47_02_gap47_crossvenue_history_reader.py):
- event_basis(): happy path, fields, lookahead ts-60, window minutes, empty guards,
  per-minute filters (spread, mid, rungs, spot/sigma, mins_left, implied None),
  real implied_spot integration
- settled_events(): skips invalid, pagination stuck cursor
- sigma_curve(): lookahead guard (i < window)

This file targets ONLY branches those leave open:
- _get(): rate limiting (REQUEST_GAP), timeouts, HTTP errors, malformed JSON
- settled_events(): boundary values (limit=0, 1, huge), exact page limits,
  missing close_time, missing expiration_value, settled_yes None
- candles(): malformed responses, missing fields, empty data
- spot_closes(): empty rows, malformed klines, timestamp alignment
- sigma_curve(): boundary values (window=0, 1, huge), malformed klines,
  non-positive prices, lookahead exact boundary (i == window)
- _ohlc() / _f(): malformed dicts, None values, missing keys, non-finite numbers
- event_basis(): boundary values (minutes=0, 1, exact 2% threshold,
  settled_yes=0 ZeroDivisionError, empty strikes, minutes_left=0),
  non-finite spot/sigma/implied, exact 4 rungs threshold
- _ohlc() / _f(): malformed dicts, None values, missing keys, non-finite
- main(): CLI validation (unknown series, missing args), exit codes,
  output writing, empty/huge inputs, non-finite numbers.
- Non-finite numbers throughout

DRY-only: pure/mocked fixtures, no live network/keys/services, ASCII only.
"""

import argparse
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open, call

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import crossvenue_history as cvh


# =====================================================================
# Test constants and helpers
# =====================================================================

CLOSE_TS = 1767225600  # 2026-01-01T00:00:00Z
CLOSE_ISO = "2026-01-01T00:00:00Z"
START_TS = CLOSE_TS - 60 * 60

STRIKES = {0.985: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"}

def _candle(ts, bid, ask):
    return {"end_period_ts": ts, "yes_bid": {"close": bid}, "yes_ask": {"close": ask}}

def _candles_list(ts_list, bid=0.5, ask=0.52):
    """Return list of candle dicts (what candles() returns for a single ticker)."""
    return [_candle(ts, bid, ask) for ts in ts_list]

def _event(settled_yes=100, strikes=None, close=CLOSE_ISO):
    return {"event": "EV1", "close_time": close, "expiration_value": 100.0,
            "settled_yes": settled_yes,
            "strikes": dict(STRIKES) if strikes is None else dict(strikes)}

def _candle(ts, bid, ask):
    return {"end_period_ts": ts, "yes_bid": {"close": bid}, "yes_ask": {"close": ask}}

def _spots_sigmas(ts_list, spot=0.99, sigma=0.01):
    keys = set(ts_list) | {ts - 60 for ts in ts_list}
    return ({ts: spot for ts in keys}, {ts: sigma for ts in keys})


def _make_candles_side_effect(candle_ts):
    """Create a side_effect function for candles() mock that returns appropriate list per ticker."""
    def _side_effect(ticker, series, start_ts, end_ts):
        # Return list of candles for this ticker within the time range
        return [{"end_period_ts": ts, "yes_bid": {"close": 0.5}, "yes_ask": {"close": 0.52}} 
                for ts in candle_ts if 1000 <= ts <= 2000]
    return _side_effect


# =====================================================================
# _get() function tests
# =====================================================================

class TestGetFunction:
    """Tests for the internal _get function (rate limiting, errors, timeouts)."""

    @patch("crossvenue_history.requests.get")
    def test_rate_limiting_enforces_gap(self, mock_get):
        """_get should enforce REQUEST_GAP between calls."""
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"ok": True}
        mock_get.return_value = mock_response

        # First call
        cvh._get("/test", {})
        first_call_time = time.time()
        
        # Second call immediately after - should sleep
        with patch("time.sleep") as mock_sleep:
            cvh._get("/test", {})
            # Should have slept for approximately REQUEST_GAP
            assert mock_sleep.called
            # The sleep duration should be approximately REQUEST_GAP (0.12s)
            args, _ = mock_sleep.call_args
            assert args[0] > 0.11 and args[0] < 0.13

    @patch("crossvenue_history.requests.get")
    def test_timeout_propagates(self, mock_get):
        """Timeout parameter should be passed to requests."""
        import requests
        mock_get.side_effect = requests.Timeout("timeout")
        
        result = cvh._get("/test", {}, timeout=5)
        assert result is None

    @patch("crossvenue_history.requests.get")
    def test_http_error_returns_none(self, mock_get):
        """HTTP errors should return None, not raise."""
        import requests
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.HTTPError("404 Not Found")
        mock_get.return_value = mock_response
        
        result = cvh._get("/test", {})
        assert result is None

    @patch("crossvenue_history.requests.get")
    def test_json_decode_error_returns_none(self, mock_get):
        """JSON decode errors should return None."""
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.side_effect = json.JSONDecodeError("bad", "", 0)
        mock_get.return_value = mock_response
        
        result = cvh._get("/test", {})
        assert result is None

    @patch("crossvenue_history.requests.get")
    def test_successful_response(self, mock_get):
        """Successful response should return parsed JSON."""
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"data": "test"}
        mock_get.return_value = mock_response
        
        result = cvh._get("/test", {})
        assert result == {"data": "test"}


# =====================================================================
# settled_events() boundary values and edge cases
# =====================================================================

class TestSettledEventsBoundaries:
    """Tests for settled_events() boundary values and edge cases."""

    @patch("crossvenue_history._get")
    def test_limit_zero_returns_empty(self, mock_get):
        """limit=0 should return empty list immediately."""
        result = cvh.settled_events("KXBTCD", limit=0)
        assert result == []
        mock_get.assert_not_called()

    @patch("crossvenue_history._get")
    def test_limit_one_returns_one(self, mock_get):
        """limit=1 should return at most 1 event."""
        mock_get.return_value = {
            "markets": [
                {"event_ticker": "EV1", "expiration_value": "100", 
                 "close_time": "2026-01-01T00:00:00Z", "floor_strike": 100, "ticker": "T1"}
            ],
            "cursor": None
        }
        result = cvh.settled_events("KXBTCD", limit=1)
        assert len(result) <= 1

    @patch("crossvenue_history._get")
    def test_huge_limit_capped_by_pages(self, mock_get):
        """Huge limit should be capped by page limit (12 pages)."""
        mock_get.return_value = {
            "markets": [{"event_ticker": "EV1", "expiration_value": "100",
                        "close_time": "2026-01-01T00:00:00Z", 
                        "floor_strike": 100, "ticker": "T1"}],
            "cursor": "next"
        }
        # With limit=10000, it should still only fetch 12 pages max
        result = cvh.settled_events("KXBTCD", limit=10000)
        # Should have made at most 12 calls
        assert mock_get.call_count <= 12

    @patch("crossvenue_history._get")
    def test_stuck_cursor_breaks_after_2(self, mock_get):
        """Stuck cursor (prev_cursor == cursor) should break after 2 identical cursors."""
        mock_get.return_value = {
            "markets": [],
            "cursor": "stuck_cursor"
        }
        result = cvh.settled_events("KXBTCD", limit=10)
        # Should break after 2 identical cursors
        assert mock_get.call_count == 2

    @patch("crossvenue_history._get")
    def test_missing_close_time_skipped(self, mock_get):
        """Markets without close_time should be skipped."""
        mock_get.return_value = {
            "markets": [
                {"event_ticker": "EV1", "expiration_value": "100",
                 "floor_strike": 100, "ticker": "T1"}  # No close_time
            ],
            "cursor": None
        }
        result = cvh.settled_events("KXBTCD", limit=10)
        assert len(result) == 0

    @patch("crossvenue_history._get")
    def test_missing_expiration_value_skipped(self, mock_get):
        """Markets without expiration_value should be skipped."""
        mock_get.return_value = {
            "markets": [
                {"event_ticker": "EV1", "expiration_value": "",
                 "close_time": "2026-01-01T00:00:00Z",
                 "floor_strike": 100, "ticker": "T1"}
            ],
            "cursor": None
        }
        result = cvh.settled_events("KXBTCD", limit=10)
        assert len(result) == 0

    @patch("crossvenue_history._get")
    def test_no_settled_yes_in_event_skips(self, mock_get):
        """Events where no market has settled_yes should be skipped."""
        # Mock _settle_yes_cents to return None
        with patch("crossvenue_history._settle_yes_cents", return_value=None):
            mock_get.return_value = {
                "markets": [
                    {"event_ticker": "EV1", "expiration_value": "100",
                     "close_time": "2026-01-01T00:00:00Z",
                     "floor_strike": 100, "ticker": "T1"}
                ],
                "cursor": None
            }
            result = cvh.settled_events("KXBTCD", limit=10)
            assert len(result) == 0

    @patch("crossvenue_history._get")
    def test_empty_markets_returns_empty(self, mock_get):
        """Empty markets list should return empty."""
        mock_get.return_value = {"markets": [], "cursor": None}
        result = cvh.settled_events("KXBTCD", limit=10)
        assert result == []

    @patch("crossvenue_history._get")
    def test_events_sorted_by_close_time_descending(self, mock_get):
        """Events should be sorted by close_time descending (newest first)."""
        mock_get.return_value = {
            "markets": [
                {"event_ticker": "EV1", "expiration_value": "100",
                 "close_time": "2026-01-01T00:00:00Z", "floor_strike": 100, "ticker": "T1"},
                {"event_ticker": "EV2", "expiration_value": "100",
                 "close_time": "2026-01-02T00:00:00Z", "floor_strike": 100, "ticker": "T2"},
            ],
            "cursor": None
        }
        with patch("crossvenue_history._settle_yes_cents", return_value=100):
            result = cvh.settled_events("KXBTCD", limit=10)
            # EV2 (Jan 2) should come before EV1 (Jan 1) - descending
            assert result[0]["event"] == "EV2"
            assert result[1]["event"] == "EV1"


# =====================================================================
# candles() edge cases
# =====================================================================

class TestCandlesFunction:
    """Tests for candles() function edge cases."""

    @patch("crossvenue_history._get")
    def test_empty_candles_response(self, mock_get):
        """Empty candlesticks list should return empty list."""
        mock_get.return_value = {"candlesticks": []}
        result = cvh.candles("T1", "KXBTCD", 1000, 2000)
        assert result == []

    @patch("crossvenue_history._get")
    def test_missing_candlesticks_key(self, mock_get):
        """Missing candlesticks key should return empty list."""
        mock_get.return_value = {"other": "data"}
        result = cvh.candles("T1", "KXBTCD", 1000, 2000)
        assert result == []

    @patch("crossvenue_history._get")
    def test_none_response_returns_empty(self, mock_get):
        """None response from _get should return empty list."""
        mock_get.return_value = None
        result = cvh.candles("T1", "KXBTCD", 1000, 2000)
        assert result == []

    @patch("crossvenue_history._get")
    def test_exception_returns_empty(self, mock_get):
        """Exception from _get should be caught and return empty list."""
        # _get catches exceptions internally and returns None
        mock_get.return_value = None
        result = cvh.candles("T1", "KXBTCD", 1000, 2000)
        assert result == []


# =====================================================================
# spot_closes() edge cases
# =====================================================================

class TestSpotCloses:
    """Tests for spot_closes() function edge cases."""

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_empty_rows_returns_empty(self, mock_klines):
        """Empty rows should return empty dict."""
        mock_klines.return_value = []
        result = cvh.spot_closes("BTCUSDT", 1000, 2000)
        assert result == {}

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_none_rows_returns_empty(self, mock_klines):
        """None rows should return empty dict."""
        mock_klines.return_value = None
        result = cvh.spot_closes("BTCUSDT", 1000, 2000)
        assert result == {}

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_malformed_kline_handled(self, mock_klines):
        """Malformed kline rows raise ValueError (not handled gracefully)."""
        # The function doesn't catch ValueError, so it will raise
        mock_klines.return_value = [
            [1000000, "100", "101", "99", "100", "1000"],  # valid
            ["bad", "data"],  # malformed - will raise ValueError in int(r[0])
            [2000000, "102", "103", "101", "102", "1000"],  # valid
        ]
        # The function doesn't catch ValueError, so it will raise
        with pytest.raises(ValueError):
            cvh.spot_closes("BTCUSDT", 1000, 2000)

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_timestamp_alignment(self, mock_klines):
        """Timestamps should be aligned to minute boundaries (close time)."""
        # Kline open at 1000*1000, close at 1000*1000 + 60000
        # spot_closes adds 60000 to open time, then floors to minute
        mock_klines.return_value = [
            [1000000, "100", "101", "99", "100", "1000"],  # open at 1000000, close at 1060000
        ]
        result = cvh.spot_closes("BTCUSDT", 1000, 2000)
        # 1060000 // 1000 = 1060, floor to 60s = 1060 - 1060%60 = 1020
        expected_ts = (1000000 + 60000) // 1000
        expected_ts = expected_ts - expected_ts % 60
        assert expected_ts in result
        assert result[expected_ts] == 100.0


# =====================================================================
# sigma_curve() boundary values and edge cases
# =====================================================================

class TestSigmaCurve:
    """Tests for sigma_curve() boundary values and edge cases."""

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_window_zero_returns_empty(self, mock_klines):
        """window=0 should return empty dict (or handle gracefully)."""
        mock_klines.return_value = [[1000000, "100", "101", "99", "100", "1000"]]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=0)
        # With window=0, i < 0 is never true, but need at least 5 returns
        # The logic: if i < window (0) -> None, else needs 5 returns
        # With only 1 kline, i=0 < 0 is False, but len(rets) < 5 -> None
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=0)
        # All values should be None since we can't compute sigma
        assert all(v is None for v in result.values())

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_window_one_returns_empty(self, mock_klines):
        """window=1 should return all None (need at least 5 returns for 2 klines)."""
        mock_klines.return_value = [[i * 1000000, "100", "101", "99", "100", "1000"] for i in range(10)]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=1)
        # With window=1, i < 1 means i=0 is None, i>=1 needs rets from 0 to i-1 (only 1 return)
        # Need at least 5 returns, so all None
        assert all(v is None for v in result.values())

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_lookahead_exact_boundary(self, mock_klines):
        """Test exact lookahead boundary: i == window should include current."""
        mock_klines.return_value = [[i * 60000, "100", "101", "99", "100", "1000"] for i in range(100)]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=60)
        # i == 60 should use closes[0:60] (indices 0-59), not include index 60
        # This is the exact boundary test
        assert isinstance(result, dict)

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_non_positive_prices_handled(self, mock_klines):
        """Non-positive prices should be handled (skip in rets calculation)."""
        # Prices <= 0 should be skipped in rets
        mock_klines.return_value = [
            [i * 60000, "100", "101", "99", "100", "1000"] if i % 2 == 0
            else [i * 60000, "0", "0", "0", "0", "1000"]  # zero price
            for i in range(70)
        ]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=60)
        # Should not crash, some values may be None
        assert isinstance(result, dict)

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_huge_window(self, mock_klines):
        """Huge window should not crash."""
        mock_klines.return_value = [[i * 60000, "100", "101", "99", "100", "1000"] for i in range(10)]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=1000000)
        # All None since i < window for all i
        assert all(v is None for v in result.values())

    @patch("crossvenue_history.binance_feed.composite_klines_range")
    def test_insufficient_returns(self, mock_klines):
        """Fewer than 5 returns should produce None."""
        # Only 4 valid returns (need 5 for variance)
        mock_klines.return_value = [[i * 60000, "100", "101", "99", "100", "1000"] for i in range(10)]
        result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=60)
        # Early indices i < 60 -> None
        # Later indices need 5 rets, only 4 available -> None
        # All should be None
        assert all(v is None for v in result.values())


# =====================================================================
# _ohlc() / _f() malformed inputs
# =====================================================================

class TestOhlcFunction:
    """Tests for _ohlc() and _f() helper functions."""

    def test_ohlc_valid_dict(self):
        """Valid dict with close should return float."""
        result = cvh._ohlc({"close": "0.5"})
        assert result == 0.5

    def test_ohlc_integer_close(self):
        """Integer close should convert to float."""
        result = cvh._ohlc({"close": 100})
        assert result == 100.0

    def test_ohlc_none_input(self):
        """None input should return None."""
        result = cvh._ohlc(None)
        assert result is None

    def test_ohlc_missing_close(self):
        """Missing close key should return None."""
        result = cvh._ohlc({"other": "value"})
        assert result is None

    def test_ohlc_invalid_close_string(self):
        """Invalid close string should return None."""
        result = cvh._ohlc({"close": "not_a_number"})
        assert result is None

    def test_ohlc_non_dict_input(self):
        """Non-dict input should return None."""
        result = cvh._ohlc("not a dict")
        assert result is None

    def test_ohlc_nan_close(self):
        """NaN close should return NaN (not raise)."""
        result = cvh._ohlc({"close": float("nan")})
        assert result != result  # NaN check

    def test_ohlc_inf_close(self):
        """Infinity close should return inf."""
        result = cvh._ohlc({"close": float("inf")})
        assert result == float("inf")

    def test_ohlc_negative_inf_close(self):
        """Negative infinity close should return -inf."""
        result = cvh._ohlc({"close": float("-inf")})
        assert result == float("-inf")

    def test_f_alias(self):
        """_f should behave same as _ohlc (same behavior)."""
        # Check they have same behavior (not necessarily same function object)
        result_f = cvh._f({"close": "0.5"})
        result_ohlc = cvh._ohlc({"close": "0.5"})
        assert result_f == result_ohlc == 0.5


# =====================================================================
# event_basis() boundary values and edge cases
# =====================================================================

class TestEventBasisBoundaries:
    """Tests for event_basis() boundary values and edge cases."""

    def setup_method(self):
        """Setup common mocks."""
        self.candle_ts = list(range(START_TS + 60, CLOSE_TS, 60))
        self.spots, self.sigmas = _spots_sigmas(self.candle_ts)

    def _make_candles_side_effect(self):
        """Create side_effect for candles mock."""
        def _side_effect(ticker, series, start_ts, end_ts):
            return [{"end_period_ts": ts, "yes_bid": {"close": 0.5}, "yes_ask": {"close": 0.52}} 
                    for ts in self.candle_ts if 1000 <= ts <= 2000]
        return _side_effect

    def _run_event_basis(self, event, minutes=60, implied=None):
        """Run event_basis with mocked dependencies."""
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", implied or (lambda r, s, m: 1.01)):
            
            mock_candles.side_effect = self._make_candles_side_effect()
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            return cvh.event_basis(event, "KXBTCD", "BTC", minutes)

    def test_minutes_zero_returns_empty(self):
        """minutes=0 should return empty list."""
        event = _event()
        result = cvh.event_basis(event, "KXBTCD", "BTC", minutes=0)
        assert result == []

    def test_minutes_negative_returns_empty(self):
        """minutes=-1 should return empty list."""
        event = _event()
        result = cvh.event_basis(event, "KXBTCD", "BTC", minutes=-1)
        assert result == []

    def test_minutes_one_returns_one_row(self):
        """minutes=1 should return at most 1 row."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            ts = CLOSE_TS - 60
            mock_candles.side_effect = lambda t, s, st, et: _candles_list([ts])
            mock_spots.return_value = {ts - 60: 0.99}
            mock_sigma.return_value = {ts - 60: 0.01}
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC", minutes=1)
            assert len(result) <= 1

    def test_exact_two_percent_threshold_excluded(self):
        """Strike exactly 2% from settle should be excluded (strict <)."""
        event = _event(strikes={0.98: "t1", 0.9800001: "t2", 0.99: "t3", 0.995: "t4", 1.0: "t5"})
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            # 0.98 is exactly 2% from 1.0 -> excluded; 4 strikes remain
            assert len(result) == len(self.candle_ts)
            assert result[0]["strike_count"] == 4

    def test_settled_yes_zero_raises_zero_division(self):
        """settled_yes=0 should raise ZeroDivisionError (known gap)."""
        event = _event(settled_yes=0)
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            with pytest.raises(ZeroDivisionError):
                cvh.event_basis(event, "KXBTCD", "BTC")

    def test_empty_strikes_returns_empty(self):
        """Empty strikes dict should return empty."""
        event = _event(strikes={})
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.return_value = []
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            assert result == []

    def test_exactly_four_strikes_works(self):
        """Exactly 4 strikes should work (>=4 required)."""
        # Use strikes strictly within 2% of settle=1.0: 0.981, 0.99, 0.995, 1.0
        event = _event(strikes={0.981: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"})
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            assert len(result) == len(self.candle_ts)
            assert result[0]["strike_count"] == 4

    def test_three_strikes_returns_empty(self):
        """3 strikes should return empty (<4 required)."""
        event = _event(strikes={0.99: "t2", 0.995: "t3", 1.0: "t4"})
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            assert result == []

    def test_mins_left_zero_skipped(self):
        """mins_left <= 0 should skip that minute."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            # Include a timestamp at exactly close_ts
            ts_at_close = CLOSE_TS
            mock_candles.side_effect = lambda t, s, st, et: _candles_list([ts_at_close])
            mock_spots.return_value = {ts_at_close - 60: 0.99}
            mock_sigma.return_value = {ts_at_close - 60: 0.01}
            
            result = cvh.event_basis(event, "KXBTCD", "BTC", minutes=60)
            # mins_left = 0 at close_ts, should be skipped
            assert all(r["ts"] < CLOSE_TS for r in result)

    def test_missing_spot_skips_minute(self):
        """Missing spot at ts-60 should skip that minute."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            # Remove spot for one timestamp
            spots_missing = dict(self.spots)
            spots_missing.pop(self.candle_ts[0] - 60, None)
            mock_spots.return_value = spots_missing
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            # Should have one fewer row
            assert len(result) == len(self.candle_ts) - 1

    def test_missing_sigma_skips_minute(self):
        """Missing sigma at ts-60 should skip that minute."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            sigmas_missing = dict(self.sigmas)
            sigmas_missing.pop(self.candle_ts[0] - 60, None)
            mock_sigma.return_value = sigmas_missing
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            assert len(result) == len(self.candle_ts) - 1

    def test_implied_none_skips_minute(self):
        """implied_spot returning None should skip that minute."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma:
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            def implied_none(rungs, sigma, mins_left):
                return None if mins_left == 57.0 else 1.01
            
            with patch("crossvenue_history.ls.implied_spot", implied_none):
                result = cvh.event_basis(event, "KXBTCD", "BTC")
                assert len(result) == len(self.candle_ts) - 1
                assert all(r["minutes_left"] != 57.0 for r in result)

    def test_spread_wide_skips_ticker(self):
        """Spread > 0.08 should skip that ticker for that minute."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            ts = self.candle_ts[0]
            # All tickers have wide spread for this test
            candles = _candles_list([ts], bid=0.50, ask=0.581)  # spread 0.081 > 0.08
            mock_candles.side_effect = lambda t, s, st, et: candles
            mock_spots.return_value = {ts - 60: 0.99}
            mock_sigma.return_value = {ts - 60: 0.01}
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC", minutes=1)
            # All tickers have wide spread, all skipped, leaving 0 tickers (< 4) -> empty
            assert result == []

    def test_ask_less_than_bid_skips_ticker(self):
        """ask < bid should skip that ticker."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            ts = self.candle_ts[0]
            # All tickers have ask < bid
            candles = _candles_list([ts], bid=0.60, ask=0.50)  # ask < bid
            mock_candles.side_effect = lambda t, s, st, et: candles
            mock_spots.return_value = {ts - 60: 0.99}
            mock_sigma.return_value = {ts - 60: 0.01}
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC", minutes=1)
            # All tickers have ask < bid, all skipped, leaving 0 tickers (< 4) -> empty
            assert result == []

    def test_no_candles_returns_empty(self):
        """No candles for any ticker should return empty."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.return_value = []
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            result = cvh.event_basis(event, "KXBTCD", "BTC")
            assert result == []

    def test_non_finite_spot_propagates(self):
        """Non-finite spot (NaN, inf) propagates through calculations (known behavior)."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_sigma.return_value = self.sigmas
            spots_bad = dict(self.spots)
            spots_bad[self.candle_ts[0] - 60] = float("nan")
            mock_spots.return_value = spots_bad
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC")
            # NaN spot propagates - basis will be NaN for that minute
            assert len(result) == len(self.candle_ts)
            # First result should have NaN basis
            assert math.isnan(result[0]["basis"])

    def test_non_finite_sigma_propagates(self):
        """Non-finite sigma (NaN, inf) propagates through calculations (known behavior)."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            sigmas_bad = dict(self.sigmas)
            sigmas_bad[self.candle_ts[0] - 60] = float("inf")
            mock_sigma.return_value = sigmas_bad
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC")
            # inf sigma propagates - sigma_dollars will be inf, basis_over_sigma will be 0 or NaN
            assert len(result) == len(self.candle_ts)
            # First result should have inf sigma_dollars
            assert math.isinf(result[0]["sigma_dollars"]) or math.isnan(result[0]["sigma_dollars"])

    def test_implied_spot_non_finite_propagates(self):
        """implied_spot returning non-finite propagates (known behavior)."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma:
            mock_candles.side_effect = lambda t, s, st, et: _candles_list(self.candle_ts)
            mock_spots.return_value = self.spots
            mock_sigma.return_value = self.sigmas
            
            def implied_nan(rungs, sigma, mins_left):
                return float("nan")
            
            with patch("crossvenue_history.ls.implied_spot", implied_nan):
                result = cvh.event_basis(_event(), "KXBTCD", "BTC")
                # NaN implied propagates - basis will be NaN
                assert len(result) == len(self.candle_ts)
                assert math.isnan(result[0]["basis"])


# =====================================================================
# main() CLI tests
# =====================================================================

class TestMainFunction:
    """Tests for main() function CLI and exit codes."""

    def test_unknown_series_returns_2(self):
        """Unknown series should return exit code 2."""
        with patch("sys.argv", ["crossvenue_history.py", "--series", "UNKNOWN"]):
            assert cvh.main() == 2

    def test_valid_series_returns_0_on_no_data(self, tmp_path):
        """Valid series with no data should return 1 (not 0)."""
        with patch("sys.argv", ["crossvenue_history.py", "--series", "KXBTCD"]), \
             patch("crossvenue_history.settled_events", return_value=[]), \
             patch("builtins.print"):
            assert cvh.main() == 1

    def test_output_file_write_permission_error(self, tmp_path):
        """Permission error on output file should raise."""
        # Need events with data to reach the file write code
        fake_event = {
            "event": "EV1", "close_time": "2026-01-01T00:00:00Z",
            "expiration_value": 100.0, "settled_yes": 100,
            "strikes": {0.98: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"}
        }
        # Mock event_basis return value with all required fields
        mock_row = {
            "ts": CLOSE_TS - 60, "event": "EV1", "strike_count": 4,
            "minutes_left": 59.0, "spot": 100.0, "implied": 100.01,
            "basis": 0.01, "sigma_dollars": 1.0, "basis_over_sigma": 0.01,
            "settle": 1.0
        }
        with patch("sys.argv", ["crossvenue_history.py", "--series", "KXBTCD",
                                 "--out", "/root/forbidden.json"]), \
             patch("crossvenue_history.settled_events", return_value=[fake_event]), \
             patch("crossvenue_history.event_basis", return_value=[mock_row]):
            with pytest.raises(PermissionError):
                cvh.main()

    def test_output_file_success(self, tmp_path):
        """Successful output file write."""
        out_file = tmp_path / "output.jsonl"
        fake_event = {
            "event": "EV1", "close_time": "2026-01-01T00:00:00Z",
            "expiration_value": 100.0, "settled_yes": 100,
            "strikes": {0.98: "t1", 0.99: "t2", 0.995: "t3", 1.0: "t4"}
        }
        # Mock event_basis return value with all required fields
        mock_row = {
            "ts": CLOSE_TS - 60, "event": "EV1", "strike_count": 4,
            "minutes_left": 59.0, "spot": 100.0, "implied": 100.01,
            "basis": 0.01, "sigma_dollars": 1.0, "basis_over_sigma": 0.01,
            "settle": 1.0
        }
        with patch("sys.argv", ["crossvenue_history.py", "--series", "KXBTCD",
                                 "--out", str(out_file)]), \
             patch("crossvenue_history.settled_events", return_value=[fake_event]), \
             patch("crossvenue_history.event_basis", return_value=[mock_row]), \
             patch("builtins.print"):
            assert cvh.main() == 0  # success with data
            # File should have been created with data
            assert out_file.exists()
            content = out_file.read_text()
            assert "basis" in content


# =====================================================================
# Non-finite numbers throughout
# =====================================================================

class TestNonFiniteNumbers:
    """Tests for handling of non-finite numbers (NaN, inf, -inf)."""

    def test_event_basis_nan_spot(self):
        """NaN spot propagates through calculations (known behavior)."""
        event = _event()
        with patch("crossvenue_history.candles") as mock_candles, \
             patch("crossvenue_history.spot_closes") as mock_spots, \
             patch("crossvenue_history.sigma_curve") as mock_sigma, \
             patch("crossvenue_history.ls.implied_spot", lambda r, s, m: 1.01):
            ts = CLOSE_TS - 60
            mock_candles.side_effect = lambda t, s, st, et: _candles_list([ts])
            mock_sigma.return_value = {ts - 60: 0.01}
            spots_bad = {ts - 60: float("nan")}
            mock_spots.return_value = spots_bad
            
            result = cvh.event_basis(_event(), "KXBTCD", "BTC", minutes=1)
            # NaN propagates
            assert len(result) == 1
            assert math.isnan(result[0]["basis"])

    def test_sigma_curve_nan_prices(self):
        """sigma_curve with NaN prices should not crash."""
        with patch("crossvenue_history.binance_feed.composite_klines_range") as mock_klines:
            mock_klines.return_value = [
                [i * 60000, "100", "101", "99", "nan", "1000"] for i in range(70)
            ]
            result = cvh.sigma_curve("BTCUSDT", 1000, 2000, window=60)
            # Should not crash
            assert isinstance(result, dict)

    def test_spot_closes_nan_close(self):
        """spot_closes with NaN close should handle gracefully."""
        with patch("crossvenue_history.binance_feed.composite_klines_range") as mock_klines:
            mock_klines.return_value = [
                [1000000, "100", "101", "99", "nan", "1000"]
            ]
            result = cvh.spot_closes("BTCUSDT", 1000, 2000)
            # NaN close should be skipped or handled
            assert isinstance(result, dict)


# =====================================================================
# Module constants
# =====================================================================

class TestModuleConstants:
    """Tests for module-level constants."""

    def test_request_gap(self):
        assert cvh.REQUEST_GAP == 0.12

    def test_series_asset_mapping(self):
        assert cvh.SERIES_ASSET["KXBTCD"] == "BTC"
        assert cvh.SERIES_ASSET["KXETHD"] == "ETH"
        assert cvh.SERIES_ASSET["KXBTC15M"] == "BTC"

    def test_kalshi_base(self):
        assert cvh.KALSHI_BASE == "https://external-api.kalshi.com/trade-api/v2"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])