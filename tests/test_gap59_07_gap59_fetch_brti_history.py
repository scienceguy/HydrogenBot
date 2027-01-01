"""
GAP59-07: Unit tests verifying scripts/fetch_brti_history.py.

Tests cover:
- INDEX_IDS mapping completeness
- fetch_span function: core logic, boundaries, malformed/empty input
- main function: argument parsing, asset filtering, output format
- Date/time handling (anchor truncation, timezone)
- JSONL output format
- Pure/mocked fixtures, no live network/keys/services
"""

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest

# Import the module under test
import scripts.fetch_brti_history as fbh
from scripts.fetch_brti_history import (
    INDEX_IDS,
    fetch_span,
    main,
)


class TestIndexIds:
    """Tests for INDEX_IDS constant."""

    def test_all_expected_assets_present(self):
        """INDEX_IDS contains all expected assets."""
        expected = {"BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR"}
        assert set(INDEX_IDS.keys()) == expected

    def test_btc_uses_brti(self):
        """BTC maps to BRTI (legacy short id)."""
        assert INDEX_IDS["BTC"] == "BRTI"

    def test_others_use_asset_usd_rti(self):
        """Non-BTC assets map to <ASSET>USD_RTI format."""
        for asset in ["ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR"]:
            assert INDEX_IDS[asset] == f"{asset}USD_RTI"

    def test_no_duplicates(self):
        """No duplicate index IDs."""
        assert len(INDEX_IDS) == len(set(INDEX_IDS.values()))


class TestFetchSpan:
    """Tests for fetch_span function."""

    def setup_method(self):
        """Create mock client."""
        self.mock_client = MagicMock()
        self.start = datetime(2026, 12, 30, 9, 30, 0, tzinfo=timezone.utc)

    def test_hourly_anchor_truncation(self):
        """Each hour window is anchored to hour boundary."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        with patch("time.sleep", return_value=None):  # speed up
            fetch_span(self.mock_client, "BRTI", self.start, 3)

        # Verify anchors are truncated to hour boundary
        calls = self.mock_client.get_cfbenchmarks_history.call_args_list
        assert len(calls) == 3
        for h, call in enumerate(calls):
            timestamp = call.kwargs["timestamp"]
            anchor_dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            expected = (self.start + timedelta(hours=h)).replace(minute=0, second=0, microsecond=0)
            assert anchor_dt == expected
            assert anchor_dt.minute == 0
            assert anchor_dt.second == 0
            assert anchor_dt.microsecond == 0

    def test_successful_fetch_returns_ticks(self):
        """Successful response returns parsed ticks."""
        payload = [
            {"time": 1703943000, "value": "42150.50"},
            {"time": 1703943060, "value": "42151.00"},
        ]
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": payload}}

        result = fetch_span(self.mock_client, "BRTI", self.start, 1)

        assert len(result) == 2
        assert result[0] == {"time": 1703943000, "value": 42150.5}
        assert result[1] == {"time": 1703943060, "value": 42151.0}

    def test_skips_failed_hour(self):
        """Failed hour is skipped, not coerced to zero."""
        # Hour 0 succeeds, hour 1 fails, hour 2 succeeds
        def side_effect(*args, **kwargs):
            h = len(calls)
            if h == 1:
                raise Exception("API error")
            return {"data": {"payload": [{"time": 1000 + h, "value": "100"}]}}
        calls = []

        def mock_get(*args, **kwargs):
            calls.append(None)
            return side_effect(*args, **kwargs)

        self.mock_client.get_cfbenchmarks_history.side_effect = mock_get

        result = fetch_span(self.mock_client, "BRTI", self.start, 3)

        # Should have 2 successful hours (0 and 2), hour 1 skipped
        assert len(result) == 2
        assert self.mock_client.get_cfbenchmarks_history.call_count == 3

    def test_empty_payload_returns_no_ticks(self):
        """Empty payload returns empty list for that hour."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        result = fetch_span(self.mock_client, "BRTI", self.start, 1)

        assert result == []

    def test_missing_data_or_payload_handled(self):
        """Missing 'data' or 'payload' keys handled gracefully."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {}}  # no payload
        result = fetch_span(self.mock_client, "BRTI", self.start, 1)
        assert result == []

        self.mock_client.get_cfbenchmarks_history.return_value = {}  # no data
        result = fetch_span(self.mock_client, "BRTI", self.start, 1)
        assert result == []

    def test_malformed_ticks_skipped(self):
        """Malformed ticks (missing time/value, wrong types) are skipped."""
        payload = [
            {"time": 1000, "value": "100.0"},  # valid
            {"value": "200.0"},  # missing time
            {"time": "not_int", "value": "100"},  # bad time
            {"time": 2000, "value": "bad_float"},  # bad value
            {"time": 3000, "value": "300.0"},  # valid
        ]
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": payload}}

        result = fetch_span(self.mock_client, "BRTI", self.start, 1)

        # Only 2 valid ticks should be returned
        assert len(result) == 2
        assert result[0] == {"time": 1000, "value": 100.0}
        assert result[1] == {"time": 3000, "value": 300.0}

    def test_multiple_hours_aggregated(self):
        """Ticks from multiple hours are aggregated in order."""
        hour0_payload = [{"time": 1000, "value": "100"}]
        hour1_payload = [{"time": 2000, "value": "200"}]
        hour2_payload = [{"time": 3000, "value": "300"}]
        payloads = [hour0_payload, hour1_payload, hour2_payload]
    
        def side_effect(*args, **kwargs):
            h = len(calls)
            calls.append(None)
            return {"data": {"payload": payloads[h]}}
        calls = []
        self.mock_client.get_cfbenchmarks_history.side_effect = side_effect
    
        result = fetch_span(self.mock_client, "BRTI", self.start, 3)
    
        assert len(result) == 3
        assert result == [
            {"time": 1000, "value": 100.0},
            {"time": 2000, "value": 200.0},
            {"time": 3000, "value": 300.0},
        ]


class TestMainFunction:
    """Tests for main function / CLI."""

    def setup_method(self):
        """Setup temporary directory and mock client."""
        self.tmpdir = tempfile.TemporaryDirectory()
        self.out_file = Path(self.tmpdir.name) / "output.jsonl"

        self.mock_client_class = MagicMock()
        self.mock_client = MagicMock()
        self.mock_client_class.return_value = self.mock_client

        # Patch the client import
        self.client_patch = patch("scripts.fetch_brti_history.kalshi_client.KalshiClient", self.mock_client_class)
        self.client_patch.start()

    def teardown_method(self):
        self.client_patch.stop()
        self.tmpdir.cleanup()

    def test_invalid_start_format_returns_2(self):
        """Invalid --start format returns exit code 2."""
        with patch("sys.argv", ["fetch_brti_history.py", "--start", "invalid", "--out", str(self.out_file)]):
            result = fbh.main()
            assert result == 2

    def test_naive_start_treated_as_utc(self):
        """Naive datetime in --start is treated as UTC."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0
        # Verify the start was treated as UTC
        calls = self.mock_client.get_cfbenchmarks_history.call_args_list
        timestamp = calls[0].kwargs["timestamp"]
        assert "T09:00:00" in timestamp  # hour-truncated

    def test_z_suffix_start_parsed(self):
        """ISO with Z suffix is parsed correctly."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0

    def test_all_assets_default(self):
        """--assets all fetches all INDEX_IDS."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": [{"time": 1000, "value": "100"}]}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0
        # Should have called for all 9 assets
        assert self.mock_client.get_cfbenchmarks_history.call_count == 9  # 9 assets * 1 hour

    def test_specific_assets_comma_list(self):
        """--assets with comma list fetches only those."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": [{"time": 1000, "value": "100"}]}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--assets", "BTC,ETH", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0
        assert self.mock_client.get_cfbenchmarks_history.call_count == 2  # 2 assets * 1 hour

    def test_writes_jsonl_format(self):
        """Output file is valid JSONL with asset field."""
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": [{"time": 1000, "value": "100.5"}]}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--assets", "BTC", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0
        # Verify output file
        lines = self.out_file.read_text().strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["asset"] == "BTC"
        assert record["time"] == 1000
        assert record["value"] == 100.5

    def test_multiple_hours_written(self):
        """Multiple hours produce multiple ticks per asset."""
        # Return 1 tick per hour (different for each call)
        def side_effect(*args, **kwargs):
            h = len(calls)
            calls.append(None)
            return {"data": {"payload": [{"time": 1000 + h, "value": "100"}]}}
        calls = []
        self.mock_client.get_cfbenchmarks_history.side_effect = side_effect

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--hours", "3", "--assets", "BTC", "--out", str(self.out_file)]):
            result = fbh.main()

        assert result == 0
        lines = self.out_file.read_text().strip().split("\n")
        assert len(lines) == 3  # 3 hours * 1 tick each
        for i, line in enumerate(lines):
            record = json.loads(line)
            assert record["time"] == 1000 + i

    def test_creates_output_directory(self):
        """Creates parent directory for output file."""
        nested_out = Path(self.tmpdir.name) / "nested" / "dir" / "output.jsonl"
        self.mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--out", str(nested_out)]):
            result = fbh.main()

        assert result == 0
        assert nested_out.parent.exists()


class TestPureFixtures:
    """Tests using only pure fixtures."""

    def test_index_ids_constant_frozen(self):
        """INDEX_IDS is a dict (not modified at runtime)."""
        # Verify it's the original module-level dict
        assert isinstance(fbh.INDEX_IDS, dict)
        assert "BTC" in fbh.INDEX_IDS

    def test_datetime_anchor_truncation(self):
        """Hour anchor truncation works correctly."""
        start = datetime(2026, 12, 30, 9, 30, 45, 123456, tzinfo=timezone.utc)
        for h in range(3):
            anchor = (start + timedelta(hours=h)).replace(minute=0, second=0, microsecond=0)
            assert anchor.minute == 0
            assert anchor.second == 0
            assert anchor.microsecond == 0
            expected = datetime(2026, 12, 30, 9 + h, 0, 0, tzinfo=timezone.utc)
            assert anchor == expected

    def test_timezone_handling(self):
        """Timezone handling for various input formats."""
        # UTC with Z
        dt1 = datetime.fromisoformat("2026-12-30T09:30:00Z".replace("Z", "+00:00"))
        assert dt1.tzinfo == timezone.utc
        assert dt1.hour == 9

        # Naive
        dt2 = datetime.fromisoformat("2026-12-30T09:30:00")
        assert dt2.tzinfo is None
        dt2_utc = dt2.replace(tzinfo=timezone.utc)
        assert dt2_utc.tzinfo == timezone.utc
        assert dt2_utc.hour == 9

        # With offset
        dt3 = datetime.fromisoformat("2026-12-30T14:30:00+05:00")
        assert dt3.tzinfo is not None
        dt3_utc = dt3.astimezone(timezone.utc)
        assert dt3_utc.hour == 9  # 14:30 - 5 hours = 09:30 UTC


class TestEdgeCases:
    """Edge case tests."""

    def test_zero_hours_returns_empty(self):
        """hours=0 returns empty list."""
        mock_client = MagicMock()
        start = datetime(2026, 12, 30, 9, 30, 0, tzinfo=timezone.utc)
        result = fetch_span(mock_client, "BRTI", start, 0)
        assert result == []

    def test_negative_hours_returns_empty(self):
        """hours=-1 returns empty list (range(-1) is empty)."""
        mock_client = MagicMock()
        start = datetime(2026, 12, 30, 9, 30, 0, tzinfo=timezone.utc)
        result = fetch_span(mock_client, "BRTI", start, -1)
        assert result == []

    def test_asset_case_insensitive(self):
        """Asset names in --assets are case-insensitive."""
        mock_client = MagicMock()
        mock_client.get_cfbenchmarks_history.return_value = {"data": {"payload": []}}

        with patch("scripts.fetch_brti_history.kalshi_client.KalshiClient", return_value=mock_client):
            with patch("sys.argv", ["fetch_brti_history.py", "--start", "2026-12-30T09:30:00Z", "--assets", "btc,eth", "--out", "/tmp/test.jsonl"]):
                result = fbh.main()

        assert result == 0
        # Should have called for BTC and ETH (uppercased)
        calls = mock_client.get_cfbenchmarks_history.call_args_list
        assert len(calls) == 2


# Run with: python3 scripts/run_locked_pytest.py --timeout 600 -q tests/test_gap59_07_gap59_fetch_brti_history.py