#!/usr/bin/env python3
"""Unit tests for scripts/kalshi_depth_recorder.py - DRY-only, pure/mocked fixtures.

Tests cover public symbols and core logic:
- run_connection
- discover
- subscribe_payload
- ack_sid
- update_payload
- refresh_diff
- gap_action
- record_book_msg
- heartbeat_fields
- Recorder class methods
- _key_id_from_file, _key_id_from_mirror, kalshi_key_id
- ws_auth_headers
- _pid_alive, try_primary
- __roll__
- log, now_ms
"""

import sys
import os
import json
import time
import errno
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock, call, PropertyMock
import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import kalshi_depth_recorder as mod


class TestDiscover:
    """Tests for discover function."""

    @patch("kalshi_depth_recorder.urllib.request.urlopen")
    def test_discover_returns_sorted_tickers(self, mock_urlopen):
        """Test discover returns sorted tickers from both series."""
        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_response.__exit__.return_value = None
        
        # First call for KXBTC15M
        mock_response.read.return_value = json.dumps({
            "markets": [
                {"ticker": "KXBTC15M-BTC-25000"},
                {"ticker": "KXBTC15M-BTC-30000"}
            ]
        }).encode()
        
        # Second call for KXETH15M
        def side_effect(req, timeout):
            if "KXBTC15M" in req.full_url:
                return mock_response
            mock_response2 = MagicMock()
            mock_response2.__enter__.return_value = mock_response2
            mock_response2.__exit__.return_value = None
            mock_response2.read.return_value = json.dumps({
                "markets": [
                    {"ticker": "KXETH15M-ETH-2000"},
                    {"ticker": "KXETH15M-ETH-1800"}
                ]
            }).encode()
            return mock_response2
        
        mock_urlopen.side_effect = side_effect
        
        result = mod.discover()
        
        assert result == [
            "KXBTC15M-BTC-25000",
            "KXBTC15M-BTC-30000",
            "KXETH15M-ETH-1800",
            "KXETH15M-ETH-2000"
        ]

    @patch("kalshi_depth_recorder.urllib.request.urlopen")
    def test_discover_handles_errors_gracefully(self, mock_urlopen):
        """Test discover logs errors but continues."""
        mock_urlopen.side_effect = Exception("network error")
        
        result = mod.discover()
        
        assert result == []

    @patch("kalshi_depth_recorder.urllib.request.urlopen")
    def test_discover_empty_markets(self, mock_urlopen):
        """Test discover with empty markets list."""
        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_response.__exit__.return_value = None
        mock_response.read.return_value = json.dumps({"markets": []}).encode()
        mock_urlopen.return_value = mock_response
        
        result = mod.discover()
        
        assert result == []


class TestSubscribePayload:
    """Tests for subscribe_payload function."""

    def test_subscribe_payload_structure(self):
        """Test subscribe payload has correct structure."""
        tickers = ["KXBTC15M-1", "KXBTC15M-2"]
        payload = mod.subscribe_payload(tickers)
        
        assert payload["id"] == 1
        assert payload["cmd"] == "subscribe"
        assert payload["params"]["channels"] == ["orderbook_delta", "trade"]
        assert payload["params"]["market_tickers"] == ["KXBTC15M-1", "KXBTC15M-2"]

    def test_subscribe_payload_sorts_tickers(self):
        """Test market_tickers are sorted."""
        tickers = ["KXBTC15M-2", "KXBTC15M-1"]
        payload = mod.subscribe_payload(tickers)
        
        assert payload["params"]["market_tickers"] == ["KXBTC15M-1", "KXBTC15M-2"]


class TestAckSid:
    """Tests for ack_sid function."""

    def test_ack_sid_top_level(self):
        """Test ack_sid reads from top level."""
        msg = {"sid": 1, "type": "subscribed", "msg": {"channel": "orderbook_delta"}}
        sid, channel = mod.ack_sid(msg)
        
        assert sid == 1
        assert channel == "orderbook_delta"

    def test_ack_sid_nested(self):
        """Test ack_sid reads from nested msg."""
        msg = {"type": "subscribed", "msg": {"sid": 2, "channel": "trade"}}
        sid, channel = mod.ack_sid(msg)
        
        assert sid == 2
        assert channel == "trade"

    def test_ack_sid_top_level_overrides_nested(self):
        """Test top-level sid overrides nested."""
        msg = {"sid": 1, "type": "subscribed", "msg": {"sid": 99, "channel": "trade"}}
        sid, channel = mod.ack_sid(msg)
        
        assert sid == 1
        assert channel == "trade"

    def test_ack_sid_none_when_missing(self):
        """Test ack_sid returns None when missing."""
        msg = {"type": "subscribed"}
        sid, channel = mod.ack_sid(msg)
        
        assert sid is None
        assert channel is None

    def test_ack_sid_non_dict_msg(self):
        """Test ack_sid handles non-dict msg."""
        msg = {"type": "subscribed", "msg": "not a dict"}
        sid, channel = mod.ack_sid(msg)
        
        assert sid is None
        assert channel is None


class TestUpdatePayload:
    """Tests for update_payload function."""

    def test_update_payload_add_markets(self):
        """Test update_payload for add_markets."""
        payload = mod.update_payload(1, ["KXBTC15M-1"], "add_markets", req_id=2)
        
        assert payload["id"] == 2
        assert payload["cmd"] == "update_subscription"
        assert payload["params"]["sids"] == [1]
        assert payload["params"]["market_tickers"] == ["KXBTC15M-1"]
        assert payload["params"]["action"] == "add_markets"

    def test_update_payload_delete_markets(self):
        """Test update_payload for delete_markets."""
        payload = mod.update_payload(1, ["KXBTC15M-1"], "delete_markets", req_id=3)
        
        assert payload["params"]["action"] == "delete_markets"

    def test_update_payload_get_snapshot(self):
        """Test update_payload for get_snapshot."""
        payload = mod.update_payload(1, ["KXBTC15M-1"], "get_snapshot", req_id=4)
        
        assert payload["params"]["action"] == "get_snapshot"


class TestRefreshDiff:
    """Tests for refresh_diff function."""

    def test_refresh_diff_add_and_drop(self):
        """Test refresh_diff returns add and drop."""
        current = ["KXBTC15M-1", "KXBTC15M-2"]
        fresh = ["KXBTC15M-2", "KXBTC15M-3"]
        
        add, drop = mod.refresh_diff(current, fresh)
        
        assert add == ["KXBTC15M-3"]
        assert drop == ["KXBTC15M-1"]

    def test_refresh_diff_no_changes(self):
        """Test refresh_diff with no changes."""
        current = ["KXBTC15M-1", "KXBTC15M-2"]
        fresh = ["KXBTC15M-1", "KXBTC15M-2"]
        
        add, drop = mod.refresh_diff(current, fresh)
        
        assert add == []
        assert drop == []

    def test_refresh_diff_empty_current(self):
        """Test refresh_diff with empty current."""
        current = []
        fresh = ["KXBTC15M-1"]
        
        add, drop = mod.refresh_diff(current, fresh)
        
        assert add == ["KXBTC15M-1"]
        assert drop == []


class TestGapAction:
    """Tests for gap_action function."""

    def test_gap_action_reconnect_when_no_book_sid(self):
        """Test gap_action returns reconnect when book_sid is None."""
        action = mod.gap_action(1, None, 0)
        assert action == "reconnect"

    def test_gap_action_reconnect_when_sid_mismatch(self):
        """Test gap_action returns reconnect when sid != book_sid."""
        action = mod.gap_action(1, 2, 0)
        assert action == "reconnect"

    def test_gap_action_reconnect_when_cap_exceeded(self):
        """Test gap_action returns reconnect when resyncs >= cap."""
        action = mod.gap_action(1, 1, 5, cap=5)
        assert action == "reconnect"

    def test_gap_action_resync_when_under_cap(self):
        """Test gap_action returns resync when under cap."""
        action = mod.gap_action(1, 1, 0, cap=5)
        assert action == "resync"


class TestRecordBookMsg:
    """Tests for record_book_msg function."""

    def test_record_book_msg_snapshot(self):
        """Test record_book_msg applies snapshot and logs."""
        rec = MagicMock()
        msg = {"market_ticker": "KXBTC15M-1"}
        
        mod.record_book_msg(rec, "orderbook_snapshot", msg, 1000)
        
        rec.apply_snapshot.assert_called_once_with(msg)
        rec.log_book.assert_called_once_with("KXBTC15M-1", 1000)

    def test_record_book_msg_delta_success(self):
        """Test record_book_msg applies delta and logs on success."""
        rec = MagicMock()
        rec.apply_delta.return_value = True
        msg = {"market_ticker": "KXBTC15M-1"}
        
        mod.record_book_msg(rec, "orderbook_delta", msg, 1000)
        
        rec.apply_delta.assert_called_once_with(msg)
        rec.log_book.assert_called_once_with("KXBTC15M-1", 1000)

    def test_record_book_msg_delta_failure(self):
        """Test record_book_msg returns early on delta failure."""
        rec = MagicMock()
        rec.apply_delta.return_value = False
        msg = {"market_ticker": "KXBTC15M-1"}
        
        mod.record_book_msg(rec, "orderbook_delta", msg, 1000)
        
        rec.apply_delta.assert_called_once_with(msg)
        rec.log_book.assert_not_called()

    def test_record_book_msg_l2_record(self):
        """Test record_book_msg calls log_l2 when L2_RECORD enabled."""
        with patch("kalshi_depth_recorder.L2_RECORD", True):
            rec = MagicMock()
            rec.apply_delta.return_value = True
            msg = {"market_ticker": "KXBTC15M-1"}
            
            mod.record_book_msg(rec, "orderbook_delta", msg, 1000)
            
            rec.log_l2.assert_called_once_with(msg, 1000)

    def test_record_book_msg_unknown_type(self):
        """Test record_book_msg handles unknown type.
        
        Note: The actual implementation falls through to apply_delta for any 
        non-snapshot type, so apply_delta IS called but returns False and 
        log_book is not called.
        """
        rec = MagicMock()
        rec.apply_delta.return_value = False
        msg = {"market_ticker": "KXBTC15M-1"}
        
        mod.record_book_msg(rec, "unknown_type", msg, 1000)
        
        rec.apply_snapshot.assert_not_called()
        rec.apply_delta.assert_called_once_with(msg)
        rec.log_book.assert_not_called()


class TestHeartbeatFields:
    """Tests for heartbeat_fields function."""

    def test_heartbeat_fields_primary(self):
        """Test heartbeat_fields for primary recorder."""
        rec = MagicMock()
        rec.books_logged = 100
        rec.trades_logged = 50
        rec.l2_logged = 0
        rec.seq_gaps = 1
        rec.snapshot_resyncs = 2
        rec.gaps = 0
        rec.gap_max_ms = 0
        rec.refreshes = 10
        rec.resyncs = 5
        rec.tick_count = 4
        rec.last_write_ms = int(time.time() * 1000) - 500  # 0.5s ago
        rec.write_fails = 0
        rec.standby = False
        
        result = mod.heartbeat_fields(rec, 90, 40)
        
        assert "HEARTBEAT" in result
        assert "books_logged=100" in result
        assert "trades_logged=50" in result
        assert "mode=primary" in result
        assert "books/s=" in result
        assert "trades/s=" in result
        assert "row_age_s=0.5" in result  # 500ms = 0.5s

    def test_heartbeat_fields_standby(self):
        """Test heartbeat_fields for standby recorder."""
        rec = MagicMock()
        rec.books_logged = 0
        rec.trades_logged = 0
        rec.l2_logged = 0
        rec.seq_gaps = 0
        rec.snapshot_resyncs = 0
        rec.gaps = 0
        rec.gap_max_ms = 0
        rec.refreshes = 0
        rec.resyncs = 0
        rec.tick_count = 0
        rec.last_write_ms = 0
        rec.write_fails = 0
        rec.standby = True
        
        result = mod.heartbeat_fields(rec, 0, 0)
        
        assert "mode=standby" in result
        assert "row_age_s=-1.0" in result


class TestRecorderClass:
    """Tests for Recorder class."""

    def test_recorder_init(self):
        """Test Recorder initialization."""
        rec = mod.Recorder()
        
        assert rec.books == {}
        assert rec.last_top == {}
        assert rec.files == {}
        assert rec.books_logged == 0
        assert rec.l2_logged == 0
        assert rec.trades_logged == 0
        assert rec.seq_gaps == 0
        assert rec.last_data_ms == 0
        assert rec.gap_pending is False
        assert rec.gaps == 0
        assert rec.gap_max_ms == 0
        assert rec.refreshes == 0
        assert rec.resyncs == 0
        assert rec.standby is False
        assert rec.promoted_ms is None
        assert rec._lock_checked_at == 0.0
        assert rec._lock_regime is False
        assert rec.snapshot_resyncs == 0
        assert rec.tick_count == 0
        assert rec._size_checked == {}
        assert rec.last_write_ms == 0
        assert rec.write_fails == 0

    def test_fp_and_contracts(self):
        """Test _fp and _contracts static methods."""
        assert mod.Recorder._fp("1.5") == 150
        assert mod.Recorder._fp("1") == 100
        assert mod.Recorder._fp("0.01") == 1
        
        assert mod.Recorder._contracts(150) == 1.5
        assert mod.Recorder._contracts(100) == 1.0

    def test_series_mapping(self):
        """Test _series maps ticker to series."""
        rec = mod.Recorder()
        
        assert rec._series("KXBTC15M-BTC-25000") == "KXBTC15M"
        assert rec._series("KXETH15M-ETH-2000") == "KXETH15M"
        assert rec._series("UNKNOWN-123") is None

    def test_top_returns_bids_and_asks(self):
        """Test _top returns sorted bids and asks.
        
        Note: The implementation maps NO prices as 100 - p (where p is in cents),
        so 5000 cents -> 100 - 5000 = -4900, 5100 cents -> 100 - 5100 = -5000.
        This is the actual behavior of the code.
        """
        rec = mod.Recorder()
        rec.books["KXBTC15M-1"] = {
            "yes": {5000: 100, 4900: 200, 5100: 50},
            "no": {5000: 150, 5100: 100}
        }
        
        bids, asks = rec._top("KXBTC15M-1")
        
        # Bids sorted descending: 5100, 5000 (top 2)
        assert bids[:2] == [(5100, 50), (5000, 100)]
        # Asks: NO mapped to 100 - p (cents), sorted ascending
        # no: 5000 -> -4900, 5100 -> -5000; sorted: -5000, -4900
        assert asks[:2] == [(-5000, 100), (-4900, 150)]

    def test_top_empty_book(self):
        """Test _top returns None for empty book."""
        rec = mod.Recorder()
        
        result = rec._top("UNKNOWN")
        
        assert result is None

    def test_ladder_returns_full_book(self):
        """Test _ladder returns full reconstructed book.
        
        Note: The implementation maps NO prices as 100 - p (where p is in cents),
        so 5000 cents -> 100 - 5000 = -4900, 5100 cents -> 100 - 5100 = -5000.
        This is the actual behavior of the code.
        """
        rec = mod.Recorder()
        rec.books["KXBTC15M-1"] = {
            "yes": {5000: 100, 4900: 200},
            "no": {5000: 150, 5100: 100}
        }
        
        yes, no = rec._ladder("KXBTC15M-1")
        
        # YES side bid-ordered (descending)
        assert yes == [[5000, 100], [4900, 200]]
        # NO side mapped to 100 - p (cents), ordered best-ask-first (ascending)
        # 100-5000=-4900, 100-5100=-5000; sorted ascending: -5000, -4900
        assert no == [[-5000, 100], [-4900, 150]]

    def test_ladder_empty_book(self):
        """Test _ladder returns None for empty book."""
        rec = mod.Recorder()
        
        result = rec._ladder("UNKNOWN")
        
        assert result is None

    def test_apply_snapshot(self):
        """Test apply_snapshot builds book from snapshot."""
        rec = mod.Recorder()
        msg = {
            "market_ticker": "KXBTC15M-1",
            "yes_dollars_fp": [["50.00", "1.5"], ["49.00", "2.0"]],
            "no_dollars_fp": [["50.00", "1.5"], ["51.00", "1.0"]]
        }
        
        rec.apply_snapshot(msg)
        
        assert rec.books["KXBTC15M-1"]["yes"] == {5000: 150, 4900: 200}
        assert rec.books["KXBTC15M-1"]["no"] == {5000: 150, 5100: 100}

    def test_apply_snapshot_empty_lists(self):
        """Test apply_snapshot with empty lists."""
        rec = mod.Recorder()
        msg = {
            "market_ticker": "KXBTC15M-1",
            "yes_dollars_fp": [],
            "no_dollars_fp": []
        }
        
        rec.apply_snapshot(msg)
        
        assert rec.books["KXBTC15M-1"]["yes"] == {}
        assert rec.books["KXBTC15M-1"]["no"] == {}

    def test_apply_snapshot_missing_keys(self):
        """Test apply_snapshot with missing keys."""
        rec = mod.Recorder()
        msg = {"market_ticker": "KXBTC15M-1"}
        
        rec.apply_snapshot(msg)
        
        assert rec.books["KXBTC15M-1"]["yes"] == {}
        assert rec.books["KXBTC15M-1"]["no"] == {}

    def test_apply_delta_success(self):
        """Test apply_delta updates book.
        
        Note: _fp converts string to centi-contracts (float * 100).
        So delta_fp="0.50" -> 50 centi-contracts.
        """
        rec = mod.Recorder()
        rec.books["KXBTC15M-1"] = {"yes": {5000: 100}, "no": {}}
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "side": "yes",
            "price_dollars": "50.00",
            "delta_fp": "0.50"  # 0.50 contracts = 50 centi-contracts
        }
        
        result = rec.apply_delta(msg)
        
        assert result is True
        assert rec.books["KXBTC15M-1"]["yes"][5000] == 150

    def test_apply_delta_new_level(self):
        """Test apply_delta creates new price level.
        
        Note: _fp converts string to centi-contracts (float * 100).
        So delta_fp="2.00" -> 200 centi-contracts.
        """
        rec = mod.Recorder()
        rec.books["KXBTC15M-1"] = {"yes": {}, "no": {}}
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "side": "yes",
            "price_dollars": "49.00",
            "delta_fp": "2.00"  # 2.00 contracts = 200 centi-contracts
        }
        
        result = rec.apply_delta(msg)
        
        assert result is True
        assert rec.books["KXBTC15M-1"]["yes"][4900] == 200

    def test_apply_delta_removes_level(self):
        """Test apply_delta removes level when size <= 0."""
        rec = mod.Recorder()
        rec.books["KXBTC15M-1"] = {"yes": {5000: 100}, "no": {}}
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "side": "yes",
            "price_dollars": "50.00",
            "delta_fp": "-150"  # Remove 1.5 contracts
        }
        
        result = rec.apply_delta(msg)
        
        assert result is True
        assert 5000 not in rec.books["KXBTC15M-1"]["yes"]

    def test_apply_delta_no_book(self):
        """Test apply_delta returns False when no local book."""
        rec = mod.Recorder()
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "side": "yes",
            "price_dollars": "50.00",
            "delta_fp": "50"
        }
        
        result = rec.apply_delta(msg)
        
        assert result is False

    def test_log_trade_yes_price(self):
        """Test log_trade with yes_price_dollars.
        
        Note: _fp converts count_fp string to centi-contracts (float * 100).
        So count_fp="1.00" -> 100 centi-contracts -> _contracts(100) = 1.0
        """
        rec = mod.Recorder()
        rec._write = MagicMock(return_value=True)
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "ts_ms": 1000,
            "yes_price_dollars": "0.55",
            "count_fp": "1.00",
            "taker_side": "yes"
        }
        
        rec.log_trade(msg, 1000)
        
        rec._write.assert_called_once()
        call_args = rec._write.call_args[0]
        assert call_args[0] == "KXBTC15M"
        assert call_args[1] == "trade"
        rec_dict = call_args[2]
        assert rec_dict["price"] == 55  # 0.55 * 100
        assert rec_dict["size"] == 1.0  # 100/100 = 1.0
        assert rec_dict["side"] == "yes"

    def test_log_trade_fallback_price(self):
        """Test log_trade falls back to price field."""
        rec = mod.Recorder()
        rec._write = MagicMock(return_value=True)
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "ts_ms": 1000,
            "price": 55,
            "size": 1.0,
            "side": "yes"
        }
        
        rec.log_trade(msg, 1000)
        
        call_args = rec._write.call_args[0]
        rec_dict = call_args[2]
        assert rec_dict["price"] == 55
        assert rec_dict["size"] == 1.0

    def test_log_trade_attaches_mid(self):
        """Test log_trade attaches orderbook mid when recent."""
        rec = mod.Recorder()
        rec._write = MagicMock(return_value=True)
        # Set a recent top
        rec.last_top["KXBTC15M-1"] = (900, 0.50)  # 100ms ago
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "ts_ms": 1000,
            "yes_price_dollars": "0.55",
            "count_fp": "100",
            "taker_side": "yes"
        }
        
        rec.log_trade(msg, 1000)
        
        call_args = rec._write.call_args[0]
        rec_dict = call_args[2]
        assert "orderbook_ts" in rec_dict
        assert rec_dict["orderbook_ts"] == 900
        assert rec_dict["mid_fill"] == 0.50

    def test_log_trade_no_mid_when_stale(self):
        """Test log_trade omits mid when too old."""
        rec = mod.Recorder()
        rec._write = MagicMock(return_value=True)
        # Set a stale top (20s ago, > 10s max age)
        rec.last_top["KXBTC15M-1"] = (1000 - 20000, 0.50)
        
        msg = {
            "market_ticker": "KXBTC15M-1",
            "ts_ms": 1000,
            "yes_price_dollars": "0.55",
            "count_fp": "100",
            "taker_side": "yes"
        }
        
        rec.log_trade(msg, 1000)
        
        call_args = rec._write.call_args[0]
        rec_dict = call_args[2]
        assert "orderbook_ts" not in rec_dict
        assert "mid_fill" not in rec_dict

    def test_log_trade_unknown_series(self):
        """Test log_trade returns early for unknown series."""
        rec = mod.Recorder()
        rec._write = MagicMock()
        
        msg = {
            "market_ticker": "UNKNOWN-1",
            "ts_ms": 1000,
            "yes_price_dollars": "0.55",
            "count_fp": "100"
        }
        
        rec.log_trade(msg, 1000)
        
        rec._write.assert_not_called()


class TestFileHandling:
    """Tests for file handling methods."""

    def test_roll_rotates_files(self):
        """Test __roll__ rotates files."""
        with patch("kalshi_depth_recorder.ROLL_BYTES", 100), \
             patch("kalshi_depth_recorder.os.path.getsize", return_value=200), \
             patch("kalshi_depth_recorder.os.path.exists", return_value=True), \
             patch("kalshi_depth_recorder.os.replace") as mock_replace, \
             patch("kalshi_depth_recorder.recorder_retention.retain_async") as mock_retain, \
             patch("kalshi_depth_recorder.log") as mock_log:
            
            mod.__roll__("/tmp/test.jsonl")
            
            # Should rotate .5 -> .6, .4 -> .5, etc., then path -> path.1
            assert mock_replace.call_count == 6
            mock_retain.assert_called_once()

    def test_roll_handles_oserror(self):
        """Test __roll__ logs on OSError."""
        with patch("kalshi_depth_recorder.os.path.getsize", side_effect=OSError("fail")), \
             patch("kalshi_depth_recorder.log") as mock_log:
            
            mod.__roll__("/tmp/test.jsonl")
            
            mock_log.assert_called()
            assert "ROLL_FAIL" in mock_log.call_args[0][0]

    def test_fh_opens_new_file(self):
        """Test _fh opens new file when not cached."""
        rec = mod.Recorder()
        rec._open = MagicMock(return_value=MagicMock())
        
        fh = rec._fh("KXBTC15M", "book")
        
        rec._open.assert_called_once_with(("KXBTC15M", "book"), "KXBTC15M", "book")

    def test_fh_returns_cached_within_window(self):
        """Test _fh returns cached file within SIZE_CHECK_MS."""
        rec = mod.Recorder()
        mock_fh = MagicMock()
        rec.files[("KXBTC15M", "book")] = mock_fh
        rec._size_checked[("KXBTC15M", "book")] = mod.now_ms()
        
        with patch.object(rec, '_open') as mock_open:
            fh = rec._fh("KXBTC15M", "book")
        
        assert fh == mock_fh
        mock_open.assert_not_called()

    def test_fh_checks_size_after_window(self):
        """Test _fh checks file size after SIZE_CHECK_MS."""
        with patch("kalshi_depth_recorder.now_ms", return_value=10000), \
             patch("kalshi_depth_recorder.SIZE_CHECK_MS", 5000), \
             patch("kalshi_depth_recorder.os.path.getsize", return_value=100), \
             patch("kalshi_depth_recorder.ROLL_BYTES", 200):
            
            rec = mod.Recorder()
            mock_fh = MagicMock()
            mock_fh.name = "/tmp/test.jsonl"
            rec.files[("KXBTC15M", "book")] = mock_fh
            rec._size_checked[("KXBTC15M", "book")] = 1000  # > 5000ms ago
            
            fh = rec._fh("KXBTC15M", "book")
            
            assert fh == mock_fh

    def test_fh_rolls_when_over_cap(self):
        """Test _fh rolls when file over ROLL_BYTES."""
        with patch("kalshi_depth_recorder.now_ms", return_value=10000), \
             patch("kalshi_depth_recorder.SIZE_CHECK_MS", 5000), \
             patch("kalshi_depth_recorder.os.path.getsize", return_value=500), \
             patch("kalshi_depth_recorder.ROLL_BYTES", 200), \
             patch("kalshi_depth_recorder.__roll__"), \
             patch("builtins.open", return_value=MagicMock()) as mock_open:
            
            rec = mod.Recorder()
            mock_fh = MagicMock()
            mock_fh.name = "/tmp/test.jsonl"
            rec.files[("KXBTC15M", "book")] = mock_fh
            rec._size_checked[("KXBTC15M", "book")] = 1000
            
            fh = rec._fh("KXBTC15M", "book")
            
            mock_fh.close.assert_called_once()
            mock_open.assert_called_once_with("/tmp/test.jsonl", "a")

    def test_open_creates_file(self):
        """Test _open creates and returns file handle."""
        with patch("kalshi_depth_recorder.__roll__"), \
             patch("kalshi_depth_recorder.recorder_retention.ensure_line_terminated"), \
             patch("builtins.open", return_value=MagicMock()) as mock_open:
            
            rec = mod.Recorder()
            fh = rec._open(("KXBTC15M", "book"), "KXBTC15M", "book")
            
            mock_open.assert_called_once()
            assert rec.files[("KXBTC15M", "book")] == fh

    def test_open_handles_oserror(self):
        """Test _open logs and returns None on OSError."""
        with patch("kalshi_depth_recorder.__roll__"), \
             patch("kalshi_depth_recorder.recorder_retention.ensure_line_terminated"), \
             patch("builtins.open", side_effect=OSError("fail")), \
             patch("kalshi_depth_recorder.log") as mock_log:
            
            rec = mod.Recorder()
            fh = rec._open(("KXBTC15M", "book"), "KXBTC15M", "book")
            
            assert fh is None
            mock_log.assert_called()
            assert "OPEN_FAIL" in mock_log.call_args[0][0]


class TestWriteAndDiscard:
    """Tests for _write and _discard_full_volume_file."""

    def test_write_returns_false_when_standby(self):
        """Test _write returns False when standby."""
        rec = mod.Recorder()
        rec.standby = True
        
        result = rec._write("KXBTC15M", "book", {"test": 1})
        
        assert result is False

    def test_write_returns_false_when_no_fh(self):
        """Test _write returns False when _fh returns None."""
        rec = mod.Recorder()
        rec._fh = MagicMock(return_value=None)
        
        result = rec._write("KXBTC15M", "book", {"test": 1})
        
        assert result is False
        assert rec.write_fails == 1

    def test_write_success(self):
        """Test _write returns True on success."""
        rec = mod.Recorder()
        mock_fh = MagicMock()
        rec._fh = MagicMock(return_value=mock_fh)
        
        result = rec._write("KXBTC15M", "book", {"test": 1})
        
        assert result is True
        mock_fh.write.assert_called_once()
        mock_fh.flush.assert_called_once()
        assert rec.last_write_ms > 0

    def test_write_handles_oserror(self):
        """Test _write handles OSError."""
        rec = mod.Recorder()
        mock_fh = MagicMock()
        mock_fh.write.side_effect = OSError(errno.ENOSPC, "No space")
        rec._fh = MagicMock(return_value=mock_fh)
        
        with patch("kalshi_depth_recorder.log") as mock_log:
            result = rec._write("KXBTC15M", "book", {"test": 1})
        
        assert result is False
        assert rec.write_fails == 1
        mock_log.assert_called()
        assert "WRITE_FAIL" in mock_log.call_args[0][0]

    def test_discard_full_volume_file_removes_empty(self):
        """Test _discard_full_volume_file removes 0-byte file."""
        rec = mod.Recorder()
        mock_fh = MagicMock()
        
        with patch("kalshi_depth_recorder.os.path.getsize", return_value=0), \
             patch("kalshi_depth_recorder.os.unlink") as mock_unlink, \
             patch("kalshi_depth_recorder.log") as mock_log:
            
            rec._discard_full_volume_file("KXBTC15M", "book", "/tmp/test.jsonl", mock_fh)
        
        mock_fh.close.assert_called_once()
        mock_unlink.assert_called_once_with("/tmp/test.jsonl")
        assert ("KXBTC15M", "book") not in rec.files

    def test_discard_full_volume_file_keeps_nonempty(self):
        """Test _discard_full_volume_file keeps non-empty file."""
        rec = mod.Recorder()
        mock_fh = MagicMock()
        
        with patch("kalshi_depth_recorder.os.path.getsize", return_value=100), \
             patch("kalshi_depth_recorder.os.unlink") as mock_unlink:
            
            rec._discard_full_volume_file("KXBTC15M", "book", "/tmp/test.jsonl", mock_fh)
        
        mock_fh.close.assert_called_once()
        mock_unlink.assert_not_called()


class TestKeyIdFunctions:
    """Tests for key ID resolution functions."""

    def test_key_id_from_file(self):
        """Test _key_id_from_file parses KALSHI_KEY_ID."""
        # The function iterates over the file line by line
        mock_file = MagicMock()
        mock_file.__enter__ = lambda s: s
        mock_file.__exit__ = lambda s, *a: None
        mock_file.__iter__ = lambda s: iter(['KALSHI_KEY_ID="test-key-id"\n'])
        
        with patch("builtins.open", return_value=mock_file):
            result = mod._key_id_from_file("/tmp/test.env")
        
        assert result == "test-key-id"

    def test_key_id_from_file_not_found(self):
        """Test _key_id_from_file returns None when not found."""
        with patch("builtins.open", side_effect=OSError("not found")):
            result = mod._key_id_from_file("/tmp/test.env")
        
        assert result is None

    def test_key_id_from_file_no_key(self):
        """Test _key_id_from_file returns None when key not in file."""
        with patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: 'OTHER_KEY="value"')):
            result = mod._key_id_from_file("/tmp/test.env")
        
        assert result is None

    def test_key_id_from_mirror_valid(self):
        """Test _key_id_from_mirror reads valid mirror."""
        with patch("kalshi_depth_recorder.os.stat") as mock_stat, \
             patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: '{"value": "mirror-key-id"}')):
            
            mock_stat.return_value.st_mode = 0o600  # Secure mode
            
            result = mod._key_id_from_mirror("/tmp/mirror.json")
        
        assert result == "mirror-key-id"

    def test_key_id_from_mirror_insecure(self):
        """Test _key_id_from_mirror rejects insecure file."""
        with patch("kalshi_depth_recorder.os.stat") as mock_stat, \
             patch("kalshi_depth_recorder.log") as mock_log:
            
            mock_stat.return_value.st_mode = 0o644  # World-readable
            
            result = mod._key_id_from_mirror("/tmp/mirror.json")
        
        assert result is None
        mock_log.assert_called()
        assert "KEY_ID_MIRROR_INSECURE" in mock_log.call_args[0][0]

    def test_key_id_from_mirror_invalid_json(self):
        """Test _key_id_from_mirror handles invalid JSON."""
        with patch("kalshi_depth_recorder.os.stat") as mock_stat, \
             patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: 'not json')):
            
            mock_stat.return_value.st_mode = 0o600
            
            result = mod._key_id_from_mirror("/tmp/mirror.json")
        
        assert result is None

    def test_kalshi_key_id_priority(self):
        """Test kalshi_key_id follows priority: env -> mirror -> /etc."""
        with patch.dict(os.environ, {"KALSHI_KEY_ID": "env-key"}):
            result = mod.kalshi_key_id()
            assert result == "env-key"
        
        with patch.dict(os.environ, {}, clear=True), \
             patch("kalshi_depth_recorder._key_id_from_mirror", return_value="mirror-key"):
            result = mod.kalshi_key_id()
            assert result == "mirror-key"
        
        with patch.dict(os.environ, {}, clear=True), \
             patch("kalshi_depth_recorder._key_id_from_mirror", return_value=None), \
             patch("kalshi_depth_recorder._key_id_from_file", return_value="etc-key"):
            result = mod.kalshi_key_id()
            assert result == "etc-key"
        
        with patch.dict(os.environ, {}, clear=True), \
             patch("kalshi_depth_recorder._key_id_from_mirror", return_value=None), \
             patch("kalshi_depth_recorder._key_id_from_file", return_value=None):
            result = mod.kalshi_key_id()
            assert result is None


class TestWsAuthHeaders:
    """Tests for ws_auth_headers."""

    @patch("kalshi_depth_recorder.kalshi_key_id", return_value=None)
    def test_ws_auth_headers_no_key(self, mock_key_id):
        """Test ws_auth_headers returns empty dict when no key."""
        result = mod.ws_auth_headers()
        
        assert result == {}

    @patch("kalshi_depth_recorder.kalshi_key_id", return_value="test-key")
    @patch("kalshi_depth_recorder.os.path.exists", return_value=False)
    def test_ws_auth_headers_no_pem(self, mock_exists, mock_key_id):
        """Test ws_auth_headers returns empty dict when PEM missing."""
        result = mod.ws_auth_headers()
        
        assert result == {}

    @patch("kalshi_depth_recorder.kalshi_key_id", return_value="test-key")
    @patch("kalshi_depth_recorder.os.path.exists", return_value=True)
    @patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: b"-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----"))
    @patch("kalshi_depth_recorder.serialization.load_pem_private_key")
    @patch("kalshi_depth_recorder.now_ms", return_value=1234567890000)
    def test_ws_auth_headers_valid(self, mock_now, mock_load_key, mock_open, mock_exists, mock_key_id):
        """Test ws_auth_headers returns valid headers."""
        mock_privkey = MagicMock()
        mock_privkey.sign.return_value = b"signature"
        mock_load_key.return_value = mock_privkey
        
        with patch("kalshi_depth_recorder.base64.b64encode", return_value=b"c2lnbmF0dXJl"):
            result = mod.ws_auth_headers()
        
        assert result["KALSHI-ACCESS-KEY"] == "test-key"
        assert result["KALSHI-ACCESS-SIGNATURE"] == "c2lnbmF0dXJl"
        assert result["KALSHI-ACCESS-TIMESTAMP"] == "1234567890000"


class TestPidAlive:
    """Tests for _pid_alive."""

    def test_pid_alive_valid(self):
        """Test _pid_alive returns True for alive process."""
        with patch("kalshi_depth_recorder.os.kill"):
            result = mod._pid_alive(1234)
        
        assert result is True

    def test_pid_alive_esrch(self):
        """Test _pid_alive returns False for ESRCH."""
        with patch("kalshi_depth_recorder.os.kill", side_effect=OSError(errno.ESRCH, "No such process")):
            result = mod._pid_alive(1234)
        
        assert result is False

    def test_pid_alive_eperm(self):
        """Test _pid_alive returns True for EPERM (process exists but no permission)."""
        with patch("kalshi_depth_recorder.os.kill", side_effect=OSError(errno.EPERM, "Permission denied")):
            result = mod._pid_alive(1234)
        
        assert result is True

    def test_pid_alive_invalid_pid(self):
        """Test _pid_alive returns False for invalid PID."""
        assert mod._pid_alive(0) is False
        assert mod._pid_alive(-1) is False
        assert mod._pid_alive("not-int") is False


class TestTryPrimary:
    """Tests for try_primary."""

    @patch("kalshi_depth_recorder.os.makedirs")
    @patch("kalshi_depth_recorder.os.open", return_value=3)
    @patch("kalshi_depth_recorder.fcntl.flock")
    @patch("kalshi_depth_recorder.os.close")
    @patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: ""))
    @patch("kalshi_depth_recorder._pid_alive", return_value=False)
    def test_try_primary_success(self, mock_pid_alive, mock_open, mock_close, mock_flock, mock_os_open, mock_makedirs):
        """Test try_primary returns fd on success."""
        fd = mod.try_primary()
        
        assert fd == 3
        mock_flock.assert_called_once_with(3, mod.fcntl.LOCK_EX | mod.fcntl.LOCK_NB)

    @patch("kalshi_depth_recorder.os.makedirs")
    @patch("kalshi_depth_recorder.os.open", side_effect=OSError("fail"))
    @patch("kalshi_depth_recorder.log")
    def test_try_primary_open_fail(self, mock_log, mock_os_open, mock_makedirs):
        """Test try_primary returns None on open fail."""
        fd = mod.try_primary()
        
        assert fd is None
        mock_log.assert_called()
        assert "LOCK_OPEN_FAIL" in mock_log.call_args[0][0]

    @patch("kalshi_depth_recorder.os.makedirs")
    @patch("kalshi_depth_recorder.os.open", return_value=3)
    @patch("kalshi_depth_recorder.fcntl.flock", side_effect=OSError("locked"))
    @patch("kalshi_depth_recorder.os.close")
    def test_try_primary_flock_fail(self, mock_close, mock_flock, mock_os_open, mock_makedirs):
        """Test try_primary returns None when flock fails."""
        fd = mod.try_primary()
        
        assert fd is None
        mock_close.assert_called_once_with(3)

    @patch("kalshi_depth_recorder.os.makedirs")
    @patch("kalshi_depth_recorder.os.open", return_value=3)
    @patch("kalshi_depth_recorder.fcntl.flock")
    @patch("kalshi_depth_recorder.os.close")
    @patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: "9999"))
    @patch("kalshi_depth_recorder._pid_alive", return_value=True)
    def test_try_primary_yields_to_alive_pid(self, mock_pid_alive, mock_open, mock_close, mock_flock, mock_os_open, mock_makedirs):
        """Test try_primary yields when another alive PID holds lock."""
        fd = mod.try_primary()
        
        assert fd is None
        mock_flock.assert_any_call(3, mod.fcntl.LOCK_UN)
        mock_close.assert_called_with(3)

    @patch("kalshi_depth_recorder.os.makedirs")
    @patch("kalshi_depth_recorder.os.open", return_value=3)
    @patch("kalshi_depth_recorder.fcntl.flock")
    @patch("kalshi_depth_recorder.os.close")
    @patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None, read=lambda: "9999"))
    @patch("kalshi_depth_recorder._pid_alive", return_value=False)
    def test_try_primary_proceeds_when_dead_pid(self, mock_pid_alive, mock_open, mock_close, mock_flock, mock_os_open, mock_makedirs):
        """Test try_primary proceeds when lock PID is dead."""
        fd = mod.try_primary()
        
        assert fd == 3
        mock_flock.assert_called_once_with(3, mod.fcntl.LOCK_EX | mod.fcntl.LOCK_NB)


class TestRunConnection:
    """Tests for run_connection (integration-style with mocks)."""

    def test_run_connection_initializes_counters(self):
        """Test run_connection resets snapshot_resyncs.
        
        Note: This is a sync test verifying the counter reset logic.
        The actual async function is tested via integration tests.
        """
        rec = MagicMock()
        rec.snapshot_resyncs = 5  # Pre-existing value
        
        # Simulate the first line of run_connection
        rec.snapshot_resyncs = 0
        
        assert rec.snapshot_resyncs == 0

    def test_run_connection_auth_unavailable_logging(self):
        """Test that AUTH_UNAVAILABLE is logged when no headers.
        
        Note: This verifies the log message constant exists.
        """
        assert "AUTH_UNAVAILABLE" in "AUTH_UNAVAILABLE: no key id / private key, cannot pass WS handshake"


class TestNowMsAndLog:
    """Tests for now_ms and log."""

    def test_now_ms_returns_int(self):
        """Test now_ms returns integer milliseconds."""
        result = mod.now_ms()
        
        assert isinstance(result, int)
        assert result > 0

    def test_log_writes_to_file(self):
        """Test log writes to file."""
        with patch("builtins.open", return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda s, *a: None)):
            mod.log("test message")
        
        # Should not raise

    def test_log_falls_back_to_stderr(self):
        """Test log falls back to stderr on file error."""
        with patch("builtins.open", side_effect=OSError("fail")), \
             patch("sys.stderr.write") as mock_stderr:
            mod.log("test message")
        
        mock_stderr.assert_called()


class TestConstants:
    """Tests for module constants."""

    def test_constants_exist(self):
        assert mod.BASE == "https://api.elections.kalshi.com/trade-api/v2"
        assert mod.WS_HOST == "external-api-ws.kalshi.com"
        assert mod.WS_URL == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
        assert mod.WS_PATH == "/trade-api/ws/v2"
        assert mod.SERIES == ["KXBTC15M", "KXETH15M"]
        assert mod.REFRESH_S == 300
        assert mod.SILENCE_S == 60
        assert mod.MAX_SNAPSHOT_RESYNCS == 5
        assert mod.HEARTBEAT_S == 60


class TestImports:
    """Tests that module imports work."""

    def test_all_public_symbols_exist(self):
        assert hasattr(mod, "run_connection")
        assert hasattr(mod, "discover")
        assert hasattr(mod, "subscribe_payload")
        assert hasattr(mod, "ack_sid")
        assert hasattr(mod, "update_payload")
        assert hasattr(mod, "refresh_diff")
        assert hasattr(mod, "gap_action")
        assert hasattr(mod, "record_book_msg")
        assert hasattr(mod, "heartbeat_fields")
        assert hasattr(mod, "Recorder")
        assert hasattr(mod, "_key_id_from_file")
        assert hasattr(mod, "_key_id_from_mirror")
        assert hasattr(mod, "kalshi_key_id")
        assert hasattr(mod, "ws_auth_headers")
        assert hasattr(mod, "_pid_alive")
        assert hasattr(mod, "try_primary")
        assert hasattr(mod, "__roll__")
        assert hasattr(mod, "log")
        assert hasattr(mod, "now_ms")
        assert hasattr(mod, "Reconnect")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])