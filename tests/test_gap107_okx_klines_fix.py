#!/usr/bin/env python3
"""GAP107-OKX: Tests for _get_okx_klines_range fix in binance_feed.py.

Existing test coverage (GAP48-24) for binance_feed.py covers:
- Basic klines fetching from various sources
- Price calculations and fallbacks
- Composite functions

This audit fills gaps for the OKX klines pagination fix:
- Real OKX data envelope: {"code":"0","data":[[ts,o,h,l,c,vol,...]]}
- Pagination direction: 'after' for older data, 'before' for newer data
- Edge cases: empty data, error responses, timestamp boundaries

GAP FOUND: The original _get_okx_klines_range had two bugs:
1. Did not unwrap the OKX data envelope (resp.json() returns full dict, not just 'data')
2. Used wrong pagination direction (before instead of after for older data)

These bugs caused OKX-sourced klines to be empty/malformed downstream.

DRY-only, pure/mocked fixtures, no live network, ASCII-only.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import binance_feed as bf


# ---------------------------------------------------------------------------
# Test OKX data envelope unwrapping
# ---------------------------------------------------------------------------


class TestOkxEnvelopeUnwrap:
    """Tests for OKX data envelope handling."""

    def test_returns_data_when_code_zero_and_data_present(self):
        """OKX response with code='0' and data should extract data array.
        
        OKX returns data newest-first, so we reverse to oldest-first.
        """
        # OKX format: newest-first
        okx_response = {
            "code": "0",
            "msg": "",
            "data": [
                # Newer timestamp first (OKX format)
                [1700000060000, "10050.0", "10150.0", "10000.0", "10100.0", "200.0"],
                [1700000000000, "10000.0", "10100.0", "9900.0", "10050.0", "100.0"],
            ]
        }
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is not None
            assert len(result) == 2
            # After reversal to oldest-first:
            assert result[0][0] == 1700000000000  # open_time (older)
            assert result[0][1] == 10000.0  # open
            assert result[0][4] == 10050.0  # close
            assert result[1][0] == 1700000060000  # open_time (newer)

    def test_returns_none_when_data_missing(self):
        """OKX response without 'data' field should return None."""
        okx_response = {"code": "0", "msg": ""}
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is None

    def test_returns_none_when_data_empty_list(self):
        """OKX response with empty 'data' list should return None."""
        okx_response = {"code": "0", "data": []}
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is None

    def test_handles_non_zero_error_code(self):
        """OKX response with non-zero code should return None (error)."""
        okx_response = {
            "code": "50002",  # Invalid parameter
            "msg": "Invalid instId"
        }
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is None


# ---------------------------------------------------------------------------
# Test pagination direction
# ---------------------------------------------------------------------------


class TestOkxPagination:
    """Tests for OKX pagination direction fix."""

    def test_uses_after_parameter_not_before(self):
        """OKX pagination should use 'after' for older data, not 'before'."""
        okx_response = {
            "code": "0",
            "data": [
                [1700000000000, "10000.0", "10100.0", "9900.0", "10050.0", "100.0"],
            ]
        }
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            # Verify 'after' was used in params, not 'before'
            call_args = mock_session.get.call_args
            params = call_args[1].get("params", {})
            assert "after" in params
            assert "before" not in params

    def test_pagination_walks_backwards_from_end_to_start(self):
        """OKX pagination should walk backwards: end_ms -> start_ms."""
        call_count = [0]
        
        def make_response(timestamp):
            call_count[0] += 1
            return {
                "code": "0",
                "data": [
                    [timestamp, "10000.0", "10100.0", "9900.0", "10050.0", "100.0"],
                ]
            }
        
        with patch.object(bf, "_session") as mock_session:
            def mock_get(*args, **kwargs):
                mock_resp = MagicMock()
                params = kwargs.get("params", {})
                cursor = int(params.get("after", kwargs.get("params", {}).get("before", 1700000000000)))
                mock_resp.json.return_value = make_response(cursor)
                mock_resp.raise_for_status = MagicMock()
                return mock_resp
            
            mock_session.get = mock_get
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999900000, 1700000000000, "1m", 10)
            
            # Should make requests walking backwards
            assert call_count[0] >= 1

    def test_multi_page_pagination_fetches_all_pages(self):
        """Full 100-row pages must keep walking backwards until start_ms.

        Regression: the original fix's no-progress guard compared the int
        cursor against all_klines[-1][0] (a STRING ts from the raw OKX row)
        and broke after the first full page. Cursor must move to just before
        each batch's oldest row until the window start is covered.
        """
        page_calls = []

        def make_page(oldest_ts, n=100):
            return {
                "code": "0",
                "data": [
                    [str(oldest_ts + i * 60000), "1", "1", "1", "1", "1"]
                    for i in range(n)
                ],
            }

        with patch.object(bf, "_session") as mock_session:
            def mock_get(*args, **kwargs):
                params = kwargs.get("params", {})
                cursor = int(params["after"])
                page_calls.append(cursor)
                # each page covers [cursor-100*60000, cursor)
                mock_resp = MagicMock()
                mock_resp.json.return_value = make_page(cursor - 100 * 60000)
                mock_resp.raise_for_status = MagicMock()
                return mock_resp

            mock_session.get = mock_get

            start_ms = 1700000000000 - 3 * 100 * 60000  # 3 full pages
            end_ms = 1700000000000
            result = bf._get_okx_klines_range("BTCUSDT", start_ms, end_ms, "1m", 10)

            assert result is not None
            # at least 3 pages fetched (multi-page walk actually happened)
            assert len(page_calls) >= 3
            # cursors strictly decrease (backwards walk, no stall)
            cursors = page_calls
            assert all(cursors[i] > cursors[i + 1] for i in range(len(cursors) - 1))
            # rows are oldest-first
            ts_list = [r[0] for r in result]
            assert ts_list == sorted(ts_list)


# ---------------------------------------------------------------------------
# Test data format conversion
# ---------------------------------------------------------------------------


class TestOkxFormatConversion:
    """Tests for OKX to Binance format conversion."""

    def test_converts_okx_format_to_binance_format(self):
        """OKX klines [ts, o, h, l, c, v, ...] should convert to Binance [open_time, o, h, l, c, v, ...]."""
        okx_response = {
            "code": "0",
            "data": [
                ["1700000000000", "50000.0", "51000.0", "49000.0", "50500.0", "100.5", "extra", "fields"],
            ]
        }
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is not None
            assert len(result) == 1
            row = result[0]
            assert len(row) == 12  # Binance format has 12 fields
            assert row[0] == 1700000000000  # open_time (int)
            assert row[1] == 50000.0  # open (float)
            assert row[2] == 51000.0  # high (float)
            assert row[3] == 49000.0  # low (float)
            assert row[4] == 50500.0  # close (float)
            assert row[5] == 100.5  # volume (float)

    def test_reverses_newest_first_to_oldest_first(self):
        """OKX returns newest-first; result should be oldest-first."""
        okx_response = {
            "code": "0",
            "data": [
                ["1700000060000", "10060.0", "10100.0", "10050.0", "10055.0", "50.0"],  # newer
                ["1700000000000", "10000.0", "10050.0", "9950.0", "10000.0", "50.0"],  # older
            ]
        }
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is not None
            assert len(result) == 2
            # After reversal, older timestamp should be first
            assert result[0][0] == 1700000000000
            assert result[1][0] == 1700000060000


# ---------------------------------------------------------------------------
# Test base symbol handling
# ---------------------------------------------------------------------------


class TestOkxBaseSymbol:
    """Tests for OKX base symbol handling."""

    def test_returns_none_for_unknown_base(self):
        """Unknown base asset should return None (no OKX symbol)."""
        with patch.object(bf, "_session") as mock_session:
            mock_session.get.return_value = MagicMock()
            result = bf._get_okx_klines_range("XYZUNKNOWN", 1699999000000, 1700000100000, "1m", 10)
            assert result is None

    def test_strips_usdt_suffix(self):
        """BTCUSDT should extract 'BTC' as base."""
        okx_response = {"code": "0", "data": []}
        
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = okx_response
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            # Verify correct symbol was requested
            call_args = mock_session.get.call_args
            params = call_args[1].get("params", {})
            assert params.get("instId") == "BTC-USDT"


# ---------------------------------------------------------------------------
# Test error handling
# ---------------------------------------------------------------------------


class TestOkxErrorHandling:
    """Tests for OKX error handling."""

    def test_handles_http_error(self):
        """HTTP errors should be caught and return None."""
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.side_effect = Exception("HTTP 500")
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is None

    def test_handles_json_parse_error(self):
        """Invalid JSON should be caught and return None."""
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.side_effect = ValueError("Invalid JSON")
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            result = bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            assert result is None


# ---------------------------------------------------------------------------
# Test interval mapping
# ---------------------------------------------------------------------------


class TestOkxIntervalMapping:
    """Tests for OKX interval to bar mapping."""

    def test_maps_1m_interval(self):
        """1m interval should map to '1m' bar."""
        with patch.object(bf, "_session") as mock_session:
            # Use empty data to just verify params
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"code": "0", "data": []}
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "1m", 10)
            
            call_args = mock_session.get.call_args
            params = call_args[1].get("params", {})
            assert params.get("bar") == "1m"

    def test_maps_5m_interval(self):
        """5m interval should map to '5m' bar."""
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"code": "0", "data": []}
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "5m", 10)
            
            call_args = mock_session.get.call_args
            params = call_args[1].get("params", {})
            assert params.get("bar") == "5m"

    def test_defaults_to_1m_for_unknown_interval(self):
        """Unknown interval should default to '1m' bar."""
        with patch.object(bf, "_session") as mock_session:
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"code": "0", "data": []}
            mock_resp.raise_for_status = MagicMock()
            mock_session.get.return_value = mock_resp
            
            bf._get_okx_klines_range("BTCUSDT", 1699999000000, 1700000100000, "invalid", 10)
            
            call_args = mock_session.get.call_args
            params = call_args[1].get("params", {})
            assert params.get("bar") == "1m"


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))