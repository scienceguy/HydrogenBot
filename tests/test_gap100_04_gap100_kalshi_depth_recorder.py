#!/usr/bin/env python3
"""GAP100-04: DRY-only extended audit tests for scripts/kalshi_depth_recorder.py.

Focus: public symbols tested (via module import):
- now_ms: millisecond timestamp from time.time()
- log: timestamped logging to file/stderr  
- discover: discover open market tickers from Kalshi API
- subscribe_payload: WebSocket subscribe payload structure
- ack_sid: parse subscription ack
- update_payload: update subscription payload
- refresh_diff: compute add/drop between ticker sets
- gap_action: determine reconnect vs resync
- heartbeat_fields: format heartbeat string
- Recorder: class for maintaining depth book state

Target scope: scripts/kalshi_depth_recorder.py
DRY-only, ASCII only, compile-clean. Pure/mocked fixtures. No production edits.
Uses mocks for subprocess, file I/O, websockets, and crypto operations.
"""
from __future__ import annotations

import json
import os
import time
from unittest.mock import MagicMock, patch, mock_open

import pytest

import scripts.kalshi_depth_recorder as kdr


# --- now_ms tests -------------------------------------------------------------
class TestNowMs:
    """now_ms: millisecond timestamp from time.time()."""

    def test_returns_integer(self):
        """now_ms returns an integer."""
        with patch("time.time", return_value=1000.5):
            result = kdr.now_ms()
            assert isinstance(result, int)

    def test_converts_seconds_to_milliseconds(self):
        """now_ms correctly converts seconds to milliseconds."""
        with patch("time.time", return_value=0.0):
            result = kdr.now_ms()
            assert result == 0

        with patch("time.time", return_value=1.5):
            result = kdr.now_ms()
            assert result == 1500

    def test_decimals_truncated(self):
        """now_ms truncates decimal milliseconds."""
        with patch("time.time", return_value=1.23456789):
            result = kdr.now_ms()
            assert result == 1234  # Truncated, not rounded


# --- log tests ---------------------------------------------------------------
class TestLog:
    """log: timestamped logging to file/stderr."""

    def test_writes_to_file(self):
        """log writes to LOG_PATH with timestamp."""
        mock_file = mock_open()
        
        with patch("builtins.open", mock_file):
            with patch.object(kdr, "now_ms", return_value=1000):
                kdr.log("test message")
                # Check that write was called with the expected format
                handle = mock_file()
                # The write should have been called
                assert handle.write.called

    def test_handles_oserror_gracefully(self):
        """log handles OSError without crashing."""
        with patch("builtins.open", side_effect=OSError("disk full")):
            with patch("sys.stderr.write") as mock_stderr:
                # Should not raise
                kdr.log("test message")
                mock_stderr.assert_called()

    def test_writes_timestamp_prefix(self):
        """log writes millisecond timestamp prefix."""
        mock_file = mock_open()
        
        with patch("builtins.open", mock_file):
            with patch.object(kdr, "now_ms", return_value=1234567890):
                kdr.log("message")
                handle = mock_file()
                written = handle.write.call_args[0][0]
                assert written.startswith("1234567890")
                assert "message" in written


# --- discover tests -----------------------------------------------------------
class TestDiscover:
    """discover: discover open market tickers from Kalshi API."""

    def test_returns_sorted_tickers(self):
        """discover returns sorted list of tickers."""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.read.return_value = b'{"markets": [{"ticker": "KXBTC15M"}, {"ticker": "KXETH15M"}]}'
        
        with patch("urllib.request.urlopen", return_value=mock_response):
            result = kdr.discover()
            assert result == ["KXBTC15M", "KXETH15M"]  # Sorted

    def test_returns_empty_list_on_error(self):
        """discover returns empty list on exception."""
        with patch("urllib.request.urlopen", side_effect=Exception("network error")):
            result = kdr.discover()
            assert result == []

    def test_handles_no_markets_key(self):
        """discover handles response without markets key."""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.read.return_value = b'{}'
        
        with patch("urllib.request.urlopen", return_value=mock_response):
            result = kdr.discover()
            assert result == []

    def test_filters_duplicate_tickers(self):
        """discover filters duplicates from response."""
        mock_response = MagicMock()
        mock_response.__enter__ = MagicMock(return_value=mock_response)
        mock_response.__exit__ = MagicMock(return_value=False)
        mock_response.read.return_value = b'{"markets": [{"ticker": "KXBTC15M"}, {"ticker": "KXBTC15M"}]}'
        
        with patch("urllib.request.urlopen", return_value=mock_response):
            result = kdr.discover()
            assert result == ["KXBTC15M"]  # No duplicates


# --- subscribe_payload tests --------------------------------------------------
class TestSubscribePayload:
    """subscribe_payload: WebSocket subscribe payload structure."""

    def test_returns_correct_structure(self):
        """subscribe_payload has correct structure."""
        tickers = ["KXBTC15M", "KXETH15M"]
        result = kdr.subscribe_payload(tickers)
        assert result["id"] == 1
        assert result["cmd"] == "subscribe"
        assert "params" in result
        assert result["params"]["channels"] == ["orderbook_delta", "trade"]
        assert result["params"]["market_tickers"] == sorted(tickers)

    def test_tickers_sorted(self):
        """subscribe_payload sorts tickers."""
        result = kdr.subscribe_payload(["KXETH15M", "KXBTC15M"])
        assert result["params"]["market_tickers"] == ["KXBTC15M", "KXETH15M"]


# --- ack_sid tests ------------------------------------------------------------
class TestAckSid:
    """ack_sid: parse subscription ack."""

    def test_parses_sid_and_channel(self):
        """ack_sid extracts sid and channel from ack."""
        msg = {"sid": 1, "msg": {"channel": "orderbook_delta"}}
        sid, chan = kdr.ack_sid(msg)
        assert sid == 1
        assert chan == "orderbook_delta"

    def test_handles_nested_msg(self):
        """ack_sid handles nested msg structure."""
        msg = {"type": "subscribed", "msg": {"channel": "trade"}}
        sid, chan = kdr.ack_sid(msg)
        assert sid is None
        assert chan == "trade"

    def test_handles_missing_sid(self):
        """ack_sid returns None for missing sid."""
        msg = {"msg": {"channel": "orderbook_delta"}}
        sid, chan = kdr.ack_sid(msg)
        assert sid is None


# --- update_payload tests -----------------------------------------------------
class TestUpdatePayload:
    """update_payload: update subscription payload."""

    def test_returns_correct_structure(self):
        """update_payload has correct structure."""
        result = kdr.update_payload(1, ["KXBTC15M"], "add_markets", req_id=2)
        assert result["id"] == 2
        assert result["cmd"] == "update_subscription"
        assert result["params"]["sids"] == [1]
        assert result["params"]["market_tickers"] == ["KXBTC15M"]
        assert result["params"]["action"] == "add_markets"

    def test_custom_req_id(self):
        """update_payload accepts custom req_id."""
        result = kdr.update_payload(1, [], "delete_markets", req_id=99)
        assert result["id"] == 99


# --- refresh_diff tests -------------------------------------------------------
class TestRefreshDiff:
    """refresh_diff: compute add/drop between ticker sets."""

    def test_returns_addition(self):
        """refresh_diff returns added tickers."""
        current = {"KXBTC15M"}
        fresh = {"KXBTC15M", "KXETH15M"}
        add, drop = kdr.refresh_diff(current, fresh)
        assert add == ["KXETH15M"]
        assert drop == []

    def test_returns_removal(self):
        """refresh_diff returns removed tickers."""
        current = {"KXBTC15M", "KXETH15M"}
        fresh = {"KXBTC15M"}
        add, drop = kdr.refresh_diff(current, fresh)
        assert add == []
        assert drop == ["KXETH15M"]

    def test_both_empty(self):
        """refresh_diff handles empty sets."""
        add, drop = kdr.refresh_diff(set(), set())
        assert add == []
        assert drop == []


# --- gap_action tests ---------------------------------------------------------
class TestGapAction:
    """gap_action: determine reconnect vs resync."""

    def test_returns_reconnect_when_at_cap(self):
        """gap_action returns reconnect when resyncs at cap."""
        result = kdr.gap_action(1, 1, 5)  # resyncs at MAX_SNAPSHOT_RESYNCS
        assert result == "reconnect"

    def test_returns_resync_when_below_cap(self):
        """gap_action returns resync when repairable."""
        result = kdr.gap_action(1, 1, 4)  # resyncs below cap
        assert result == "resync"

    def test_returns_reconnect_when_mismatch(self):
        """gap_action returns reconnect when seq mismatch."""
        result = kdr.gap_action(1, 2, 2)  # sid != book_sid
        assert result == "reconnect"

    def test_returns_reconnect_when_book_sid_none(self):
        """gap_action returns reconnect when book_sid is None."""
        result = kdr.gap_action(1, None, 0)
        assert result == "reconnect"


# --- heartbeat_fields tests ---------------------------------------------------
class TestHeartbeatFields:
    """heartbeat_fields: format heartbeat string."""

    def test_returns_string(self):
        """heartbeat_fields returns string."""
        rec = kdr.Recorder()
        result = kdr.heartbeat_fields(rec, 0, 0)
        assert isinstance(result, str)

    def test_includes_heartrate(self):
        """heartbeat_fields includes HEARTBEAT prefix."""
        rec = kdr.Recorder()
        result = kdr.heartbeat_fields(rec, 0, 0)
        assert "HEARTBEAT" in result

    def test_shows_counter_values(self):
        """heartbeat_fields shows counter values."""
        rec = kdr.Recorder()
        rec.books_logged = 5
        rec.trades_logged = 3
        result = kdr.heartbeat_fields(rec, 0, 0)
        assert "books_logged=5" in result
        assert "trades_logged=3" in result


# --- Recorder tests ----------------------------------------------------------
class TestRecorder:
    """Recorder: class for maintaining depth book state."""

    def test_initializes_with_empty_books(self):
        """Recorder initializes with empty books dict."""
        rec = kdr.Recorder()
        assert rec.books == {}

    def test_initializes_counters_zero(self):
        """Recorder initializes all counters to zero."""
        rec = kdr.Recorder()
        assert rec.books_logged == 0
        assert rec.trades_logged == 0
        assert rec.l2_logged == 0
        assert rec.seq_gaps == 0

    def test_apply_snapshot_stores_book(self):
        """apply_snapshot stores book state."""
        rec = kdr.Recorder()
        msg = {
            "market_ticker": "KXBTC15M",
            "yes_dollars_fp": [["0.50", "100"], ["0.51", "200"]],
            "no_dollars_fp": [["0.49", "150"]],
        }
        rec.apply_snapshot(msg)
        assert "KXBTC15M" in rec.books
        assert rec.books["KXBTC15M"]["yes"][50] == 100 * 100  # Fixed-point

    def test_apply_delta_returns_false_for_unknown_market(self):
        """apply_delta returns False for unknown market."""
        rec = kdr.Recorder()
        delta_msg = {
            "market_ticker": "UNKNOWN",
            "side": "yes",
            "price_dollars": "0.50",
            "delta_fp": "50",
        }
        result = rec.apply_delta(delta_msg)
        assert result is False

    def test_apply_delta_updates_existing_book(self):
        """apply_delta updates price level in existing book."""
        rec = kdr.Recorder()
        rec.apply_snapshot({
            "market_ticker": "KXBTC15M",
            "yes_dollars_fp": [["0.50", "100"]],
            "no_dollars_fp": [],
        })
        delta_msg = {
            "market_ticker": "KXBTC15M",
            "side": "yes",
            "price_dollars": "0.50",
            "delta_fp": "50",
        }
        result = rec.apply_delta(delta_msg)
        assert result is True
        # _fp("50") = 5000, existing was 10000 (100 contracts = 10000 centi-contracts)
        # So 10000 + 5000 = 15000
        assert rec.books["KXBTC15M"]["yes"][50] == 15000

    def test_recorder_log_trade_increments_counter(self):
        """log_trade increments trades_logged counter."""
        rec = kdr.Recorder()
        # Need to set up the recorder to accept the trade
        rec.apply_snapshot({
            "market_ticker": "KXBTC15M",
            "yes_dollars_fp": [["0.50", "100"]],
            "no_dollars_fp": [],
        })
        with patch.object(rec, "_write", return_value=True):
            msg = {
                "market_ticker": "KXBTC15M",
                "ts_ms": 1000,
                "yes_price_dollars": "0.50",
                "count_fp": "10",
                "taker_side": "yes",
            }
            rec.log_trade(msg, 1000)
        assert rec.trades_logged == 1

    def test_apply_snapshot_clears_existing_book(self):
        """apply_snapshot replaces existing book."""
        rec = kdr.Recorder()
        rec.apply_snapshot({
            "market_ticker": "KXBTC15M",
            "yes_dollars_fp": [["0.50", "100"]],
            "no_dollars_fp": [],
        })
        # Apply a new snapshot
        rec.apply_snapshot({
            "market_ticker": "KXBTC15M",
            "yes_dollars_fp": [["0.51", "300"]],
            "no_dollars_fp": [],
        })
        assert rec.books["KXBTC15M"]["yes"][51] == 300 * 100
        assert 50 not in rec.books["KXBTC15M"]["yes"]


# --- Module constants verification -------------------------------------------
def test_module_constants_defined():
    """Verify module has expected constants."""
    assert hasattr(kdr, "ROLL_BYTES")
    assert hasattr(kdr, "SIZE_CHECK_MS")
    assert hasattr(kdr, "MARKOUT_BOOK_MAX_AGE_MS")
    assert hasattr(kdr, "BASE")
    assert hasattr(kdr, "WS_URL")
    assert hasattr(kdr, "WS_PATH")

def test_tools_constants():
    """Verify TOOLS-related constants."""
    assert hasattr(kdr, "KEY_ID_ENV_FILE")
    assert kdr.SERIES == ["KXBTC15M", "KXETH15M"]


def test_timing_constants():
    """Verify timing constants are positive."""
    assert kdr.REFRESH_S > 0
    assert kdr.SILENCE_S > 0
    assert kdr.HEARTBEAT_S > 0
    assert kdr.MAX_SNAPSHOT_RESYNCS > 0


def test_max_snapshot_resyncs():
    """MAX_SNAPSHOT_RESYNCS is 5 as documented."""
    assert kdr.MAX_SNAPSHOT_RESYNCS == 5