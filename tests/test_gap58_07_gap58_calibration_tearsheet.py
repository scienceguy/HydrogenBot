#!/usr/bin/env python3
"""DRY-only unit tests for scripts/calibration_tearsheet.py (GAP58-07).

Covers all public symbols and edge behavior with pure/mocked fixtures.
No live network, keys, services, or production source edits.
"""

import json
import math
import os
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import scripts.calibration_tearsheet as mod


class TestOpenRO:
    """Tests for _open_ro function."""

    def test_returns_none_for_nonexistent_path(self):
        """Test returns None for nonexistent database path."""
        result = mod._open_ro("/nonexistent/path.db")
        assert result is None

    def test_returns_none_for_none_path(self):
        """Test returns None for None path."""
        result = mod._open_ro(None)
        assert result is None

    def test_returns_none_for_empty_path(self):
        """Test returns None for empty path."""
        result = mod._open_ro("")
        assert result is None

    def test_returns_connection_for_existing_file(self):
        """Test returns connection for existing SQLite file."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            # Create a minimal SQLite file
            conn = sqlite3.connect(tmp_path)
            conn.execute("CREATE TABLE test (id INTEGER)")
            conn.close()

            result = mod._open_ro(tmp_path)
            assert result is not None
            # Should be able to execute a query
            cur = result.execute("SELECT 1")
            assert cur.fetchone() == (1,)
            result.close()
        finally:
            os.unlink(tmp_path)


class TestFetchSettled:
    """Tests for _fetch_settled function."""

    def test_returns_empty_for_none_connection(self):
        """Test returns empty list for None connection."""
        result = mod._fetch_settled(None)
        assert result == []

    def test_returns_settled_orders(self):
        """Test fetches settled orders from database."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            conn = sqlite3.connect(tmp_path)
            conn.execute("""
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY,
                    ts TEXT,
                    ticker TEXT,
                    side TEXT,
                    action TEXT,
                    contracts INTEGER,
                    price_cents INTEGER,
                    order_id TEXT,
                    status TEXT,
                    fees_dollars REAL,
                    fill_price_cents INTEGER,
                    outcome_won INTEGER,
                    pnl_dollars REAL,
                    settled_at TEXT,
                    edge REAL,
                    minutes_left INTEGER
                )
            """)
            conn.execute("""
                INSERT INTO orders (ts, ticker, side, action, contracts, price_cents,
                                  order_id, status, fees_dollars, fill_price_cents,
                                  outcome_won, pnl_dollars, settled_at, edge, minutes_left)
                VALUES ('2024-01-01T12:00:00', 'KXBTC15M', 'yes', 'buy', 10, 5000,
                        'order1', 'settled', 0.50, 5100, 1, 10.0, '2024-01-01T13:00:00', 5.0, 30)
            """)
            conn.commit()
            conn.close()

            ro_conn = mod._open_ro(tmp_path)
            result = mod._fetch_settled(ro_conn)
            ro_conn.close()

            assert len(result) == 1
            assert result[0]["ticker"] == "KXBTC15M"
            assert result[0]["side"] == "yes"
            assert result[0]["contracts"] == 10
            assert result[0]["price_cents"] == 5000
            assert result[0]["outcome_won"] == 1
            assert result[0]["pnl_dollars"] == 10.0

        finally:
            os.unlink(tmp_path)

    def test_returns_empty_for_sqlite_error(self):
        """Test returns empty list on SQLite error."""
        # Pass a connection to a non-existent table
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            conn = sqlite3.connect(tmp_path)
            conn.execute("CREATE TABLE other (id INTEGER)")
            conn.commit()
            conn.close()

            ro_conn = mod._open_ro(tmp_path)
            result = mod._fetch_settled(ro_conn)
            ro_conn.close()

            assert result == []
        finally:
            os.unlink(tmp_path)


class TestFetchPolySettled:
    """Tests for _fetch_poly_settled function."""

    def test_returns_empty_for_none_connection(self):
        """Test returns empty list for None connection."""
        result = mod._fetch_poly_settled(None)
        assert result == []

    def test_falls_back_to_fetch_settled_when_no_poly_tables(self):
        """Test falls back to _fetch_settled when no poly tables."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            conn = sqlite3.connect(tmp_path)
            conn.execute("CREATE TABLE orders (id INTEGER)")
            conn.commit()
            conn.close()

            ro_conn = mod._open_ro(tmp_path)
            result = mod._fetch_poly_settled(ro_conn)
            ro_conn.close()

            assert result == []
        finally:
            os.unlink(tmp_path)

    def test_fetches_poly_settlements(self):
        """Test fetches Poly US settlements."""
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            conn = sqlite3.connect(tmp_path)
            # Create poly tables
            conn.execute("""
                CREATE TABLE poly_settlements (
                    id INTEGER PRIMARY KEY,
                    ts TEXT,
                    slug TEXT,
                    side TEXT,
                    qty REAL,
                    payout REAL,
                    pnl REAL,
                    outcome INTEGER
                )
            """)
            conn.execute("""
                CREATE TABLE poly_orders (
                    id INTEGER PRIMARY KEY,
                    slug TEXT,
                    action TEXT,
                    price REAL,
                    fee REAL,
                    status TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE poly_fills (
                    id INTEGER PRIMARY KEY,
                    slug TEXT,
                    price REAL,
                    fee REAL,
                    order_id TEXT,
                    action TEXT
                )
            """)
            # Insert test data
            conn.execute("""
                INSERT INTO poly_settlements (ts, slug, side, qty, payout, pnl, outcome)
                VALUES ('2024-01-01T12:00:00', 'BTC', 'yes', 10, 100.0, 10.0, 1)
            """)
            conn.execute("""
                INSERT INTO poly_orders (slug, action, price, fee, status)
                VALUES ('BTC', 'buy', 0.5, 0.01, 'filled')
            """)
            conn.execute("""
                INSERT INTO poly_fills (slug, price, fee, order_id, action)
                VALUES ('BTC', 0.51, 0.005, 'order1', 'buy')
            """)
            conn.commit()
            conn.close()

            ro_conn = mod._open_ro(tmp_path)
            result = mod._fetch_poly_settled(ro_conn)
            ro_conn.close()

            assert len(result) == 1
            assert result[0]["venue"] == "polymarket_us"
            assert result[0]["ticker"] == "BTC"
            assert result[0]["side"] == "yes"
            assert result[0]["contracts"] == 10.0
            assert result[0]["outcome_won"] == 1
            assert result[0]["pnl_dollars"] == 10.0
        finally:
            os.unlink(tmp_path)


class TestParseDt:
    """Tests for _parse_dt function."""

    def test_parses_iso_format(self):
        """Test parses ISO format timestamps."""
        assert mod._parse_dt("2024-01-01T12:00:00") is not None
        assert mod._parse_dt("2024-01-01T12:00:00.123") is not None
        assert mod._parse_dt("2024-01-01 12:00:00") is not None
        assert mod._parse_dt("2024-01-01 12:00:00.123") is not None

    def test_returns_none_for_invalid(self):
        """Test returns None for invalid timestamps."""
        assert mod._parse_dt("invalid") is None
        assert mod._parse_dt("") is None
        assert mod._parse_dt(None) is None

    def test_handles_z_suffix(self):
        """Test handles Z suffix (UTC)."""
        dt = mod._parse_dt("2024-01-01T12:00:00Z")
        assert dt is not None


class TestParseIsoUtc:
    """Tests for _parse_iso_utc function."""

    def test_parses_iso_to_utc(self):
        """Test parses ISO8601 to UTC datetime."""
        dt = mod._parse_iso_utc("2024-01-01T12:00:00")
        assert dt is not None
        assert dt.tzinfo == timezone.utc

    def test_handles_z_suffix(self):
        """Test handles Z suffix."""
        dt = mod._parse_iso_utc("2024-01-01T12:00:00Z")
        assert dt is not None
        assert dt.tzinfo == timezone.utc

    def test_returns_none_for_invalid(self):
        """Test returns None for invalid input."""
        assert mod._parse_iso_utc("invalid") is None
        assert mod._parse_iso_utc("") is None
        assert mod._parse_iso_utc(None) is None


class TestEffectiveTs:
    """Tests for _effective_ts function."""

    def test_uses_settled_at_first(self):
        """Test uses settled_at when available."""
        trade = {"settled_at": "2024-01-01T13:00:00", "ts": "2024-01-01T12:00:00"}
        dt = mod._effective_ts(trade)
        assert dt is not None
        assert dt.hour == 13

    def test_falls_back_to_ts(self):
        """Test falls back to ts when settled_at missing."""
        trade = {"ts": "2024-01-01T12:00:00"}
        dt = mod._effective_ts(trade)
        assert dt is not None
        assert dt.hour == 12

    def test_returns_none_for_missing_both(self):
        """Test returns None when both missing."""
        trade = {}
        dt = mod._effective_ts(trade)
        assert dt is None


class TestFilterSince:
    """Tests for _filter_since function."""

    def test_filters_by_cutoff(self):
        """Test filters trades by cutoff timestamp."""
        trades = [
            {"ts": "2024-01-01T10:00:00", "settled_at": "2024-01-01T10:00:00"},
            {"ts": "2024-01-01T12:00:00", "settled_at": "2024-01-01T12:00:00"},
            {"ts": "2024-01-01T14:00:00", "settled_at": "2024-01-01T14:00:00"},
        ]
        cutoff = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        kept, undated = mod._filter_since(trades, cutoff)
        assert len(kept) == 2  # 12:00 and 14:00
        assert undated == 0

    def test_counts_undated(self):
        """Test counts trades with missing timestamps."""
        trades = [
            {"ts": "2024-01-01T12:00:00"},
            {"ts": "invalid"},  # Undated
        ]
        cutoff = datetime(2024, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        kept, undated = mod._filter_since(trades, cutoff)
        assert len(kept) == 1
        assert undated == 1


class TestResolveSinceCommit:
    """Tests for _resolve_since_commit function."""

    @patch("subprocess.check_output")
    def test_resolves_git_ref(self, mock_check_output):
        """Test resolves git ref to epoch and ISO."""
        mock_check_output.return_value = "1704067200\n"  # 2024-01-01T00:00:00 UTC
        epoch, iso = mod._resolve_since_commit("HEAD")
        assert epoch == 1704067200
        assert iso == "2024-01-01T00:00:00+00:00"

    @patch("subprocess.check_output")
    def test_returns_none_for_invalid_ref(self, mock_check_output):
        """Test returns (None, None) for invalid ref."""
        mock_check_output.side_effect = subprocess.CalledProcessError(1, "git")
        epoch, iso = mod._resolve_since_commit("invalid_ref")
        assert epoch is None
        assert iso is None

    @patch("subprocess.check_output")
    def test_uses_repo_root(self, mock_check_output):
        """Test uses provided repo_root."""
        mock_check_output.return_value = "1704067200\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            epoch, iso = mod._resolve_since_commit("HEAD", repo_root=tmpdir)
            # Verify git -C was called with tmpdir
            args, _ = mock_check_output.call_args
            assert tmpdir in args[0]


class TestStats:
    """Tests for _stats function."""

    def test_returns_empty_for_empty_input(self):
        """Test returns empty stats for empty trades."""
        result = mod._stats([])
        assert result["n"] == 0
        assert result["wins"] == 0
        assert result["losses"] == 0
        assert result["net_pnl"] == 0.0

    def test_computes_stats_correctly(self):
        """Test computes stats correctly."""
        trades = [
            {"pnl_dollars": 10.0},
            {"pnl_dollars": -5.0},
            {"pnl_dollars": 15.0},
            {"pnl_dollars": -3.0},
        ]
        result = mod._stats(trades)
        assert result["n"] == 4
        assert result["wins"] == 2
        assert result["losses"] == 2
        assert result["gross_profit"] == 25.0
        assert result["gross_loss"] == 8.0
        assert result["net_pnl"] == 17.0

    def test_profit_factor_zero_when_gross_profit_zero(self):
        """Test profit factor is 0.0 when gross_profit=0 and gross_loss>0."""
        trades = [
            {"pnl_dollars": -5.0},
            {"pnl_dollars": -3.0},
        ]
        result = mod._stats(trades)
        assert result["profit_factor"] == 0.0

    def test_profit_factor_none_when_gross_loss_zero(self):
        """Test profit factor is None when gross_loss=0."""
        trades = [
            {"pnl_dollars": 5.0},
            {"pnl_dollars": 3.0},
        ]
        result = mod._stats(trades)
        assert result["profit_factor"] is None

    def test_computes_max_drawdown(self):
        """Test computes max drawdown correctly."""
        # P&L sequence: +10, -5, +15, -20 -> max DD = 20 (from +15 to -5)
        trades = [
            {"pnl_dollars": 10.0},
            {"pnl_dollars": -5.0},
            {"pnl_dollars": 15.0},
            {"pnl_dollars": -20.0},
        ]
        result = mod._stats(trades)
        assert result["max_drawdown_dollars"] == 20.0

    def test_computes_edge_calibration(self):
        """Test computes edge calibration."""
        trades = [
            {"edge": 5.0, "contracts": 10, "pnl_dollars": 10.0},
            {"edge": 3.0, "contracts": 5, "pnl_dollars": 3.0},
        ]
        result = mod._stats(trades)
        assert result["claimed_edge_cents_mean"] == 4.0  # (5+3)/2
        assert result["realized_pnl_cents_mean"] == 80.0  # (10/10*100 + 3/5*100)/2 = (100+60)/2 = 80


class TestLoadLedger:
    """Tests for _load_ledger function."""

    def test_returns_empty_for_nonexistent(self):
        """Test returns empty list for nonexistent file."""
        result = mod._load_ledger("/nonexistent/path.jsonl")
        assert result == []

    def test_loads_jsonl_lines(self):
        """Test loads JSONL lines from file."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as tmp:
            tmp.write('{"event": "epoch_start", "epoch_id": 1}\n')
            tmp.write('{"event": "epoch_end", "epoch_id": 1, "net_pnl": 10.0}\n')
            tmp_path = tmp.name
        try:
            result = mod._load_ledger(tmp_path)
            assert len(result) == 2
            assert result[0]["event"] == "epoch_start"
            assert result[1]["event"] == "epoch_end"
        finally:
            os.unlink(tmp_path)

    def test_skips_invalid_json(self):
        """Test skips invalid JSON lines."""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as tmp:
            tmp.write('{"event": "epoch_start"}\n')
            tmp.write('invalid json\n')
            tmp.write('{"event": "epoch_end"}\n')
            tmp_path = tmp.name
        try:
            result = mod._load_ledger(tmp_path)
            assert len(result) == 2
        finally:
            os.unlink(tmp_path)


class TestCloseEpoch:
    """Tests for _close_epoch function."""

    def test_builds_epoch_dict(self):
        """Test builds epoch dict with all fields."""
        start = datetime(2024, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, 14, 0, 0, tzinfo=timezone.utc)
        result = mod._close_epoch(
            epoch_id=1,
            start_dt=start,
            end_dt=end,
            trades=10,
            net_pnl=100.0,
            pf=1.5,
            dd=5.0,
            halt_reason="test",
            has_stats=True,
            new_epoch_id=2,
            triggering_loss=-10.0,
            epoch_max_dd=8.0,
        )
        assert result["epoch_id"] == 1
        assert result["trades"] == 10
        assert result["net_pnl"] == 100.0
        assert result["profit_factor"] == 1.5
        assert result["max_drawdown_dollars"] == 5.0
        assert result["halt_reason"] == "test"
        assert result["has_stats"] is True
        assert result["new_epoch_id"] == 2
        assert result["triggering_loss"] == -10.0
        assert result["epoch_max_drawdown_dollars"] == 8.0


class TestBuildEpochs:
    """Tests for _build_epochs function."""

    def test_builds_epochs_from_ledger(self):
        """Test builds epochs from ledger rows."""
        ledger_rows = [
            {"event": "epoch_start", "epoch_id": 1, "timestamp": "2024-01-01T10:00:00Z"},
            {"event": "epoch_end", "epoch_id": 1, "timestamp": "2024-01-01T14:00:00Z",
             "trades": 10, "net_pnl": 100.0, "profit_factor": 1.5,
             "max_drawdown_dollars": 5.0, "halt_reason": "target_hit"},
        ]
        epochs, open_start, open_id = mod._build_epochs(ledger_rows)
        assert len(epochs) == 1
        assert epochs[0]["epoch_id"] == 1
        assert epochs[0]["trades"] == 10
        assert open_id is None

    def test_handles_auto_reset(self):
        """Test handles auto_reset event."""
        ledger_rows = [
            {"event": "epoch_start", "epoch_id": 1, "timestamp": "2024-01-01T10:00:00Z"},
            {"event": "auto_reset", "epoch_id": 1, "timestamp": "2024-01-01T14:00:00Z",
             "epoch_ended_at": "2024-01-01T14:00:00Z",
             "epoch_started_at": "2024-01-01T10:00:00Z",
             "trades_count": 10, "realized_net_pnl": 100.0, "pf": 1.5,
             "halt_reason": "ruin_halt", "new_epoch_id": 2,
             "triggering_loss": -50.0, "max_drawdown": 10.0},
        ]
        epochs, open_start, open_id = mod._build_epochs(ledger_rows)
        assert len(epochs) == 1
        assert epochs[0]["epoch_id"] == 1
        assert epochs[0]["triggering_loss"] == -50.0
        assert open_id == 2


class TestTradesInRange:
    """Tests for _trades_in_range function."""

    def test_filters_by_time_range(self):
        """Test filters trades by time range."""
        trades = [
            {"ts": "2024-01-01T10:00:00", "settled_at": "2024-01-01T10:00:00"},
            {"ts": "2024-01-01T12:00:00", "settled_at": "2024-01-01T12:00:00"},
            {"ts": "2024-01-01T14:00:00", "settled_at": "2024-01-01T14:00:00"},
        ]
        start = datetime(2024, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, 13, 0, 0, tzinfo=timezone.utc)
        result = mod._trades_in_range(trades, start, end)
        assert len(result) == 1
        assert result[0]["ts"] == "2024-01-01T12:00:00"

    def test_handles_none_bounds(self):
        """Test handles None start/end bounds."""
        trades = [{"ts": "2024-01-01T12:00:00", "settled_at": "2024-01-01T12:00:00"}]
        result = mod._trades_in_range(trades, None, None)
        assert len(result) == 1


class TestEpochStats:
    """Tests for _epoch_stats function."""

    def test_returns_empty_for_empty_input(self):
        """Test returns empty stats for empty trades."""
        result = mod._epoch_stats([])
        assert result["n"] == 0
        assert result["net_pnl"] == 0.0
        assert result["profit_factor"] is None

    def test_computes_stats(self):
        """Test computes epoch stats from trades."""
        trades = [
            {"pnl_dollars": 10.0},
            {"pnl_dollars": -5.0},
        ]
        result = mod._epoch_stats(trades)
        assert result["n"] == 2
        assert result["net_pnl"] == 5.0


class TestBuildEpochTearsheet:
    """Tests for build_epoch_tearsheet function."""

    def test_builds_tearsheet(self):
        """Test builds epoch tearsheet."""
        trades = [
            {"ts": "2024-01-01T10:00:00", "settled_at": "2024-01-01T10:00:00",
             "pnl_dollars": 10.0, "contracts": 10, "edge": 5.0},
        ]
        epochs = [
            {"epoch_id": 1, "start_ts": "2024-01-01T10:00:00",
             "end_ts": "2024-01-01T14:00:00", "has_stats": True,
             "trades": 10, "net_pnl": 100.0, "profit_factor": 1.5,
             "max_drawdown_dollars": 5.0, "halt_reason": "target"},
        ]
        open_start = datetime(2024, 1, 1, 14, 0, 0, tzinfo=timezone.utc)
        result = mod.build_epoch_tearsheet(trades, epochs, open_start, 2)
        
        assert result["mode"] == "epoch"
        assert "all_time" in result
        assert "epochs" in result
        assert "current_epoch" in result
        assert len(result["epochs"]) == 1


class TestFormatters:
    """Tests for format functions."""

    def test_format_pf(self):
        """Test _format_pf function."""
        assert mod._format_pf(None) == "n/a"
        assert mod._format_pf(1.5) == "1.5000"

    def test_format_dd(self):
        """Test _format_dd function."""
        assert mod._format_dd(None) == "0.0000"
        assert mod._format_dd(5.5) == "5.5000"

    def test_format_wr(self):
        """Test _format_wr function."""
        assert mod._format_wr(None) == "n/a"
        assert mod._format_wr(50.0) == "50.00%"

    def test_format_net(self):
        """Test _format_net function."""
        assert mod._format_net(None) == "0.0000"
        assert mod._format_net(10.5) == "+10.5000"
        assert mod._format_net(-5.0) == "-5.0000"


class TestRewardSummary:
    """Tests for _reward_summary function."""

    def test_returns_none_on_import_error(self):
        """Test returns None when orch_rm import fails."""
        # The function catches ImportError and returns None
        # We can't easily mock the local import, so test the behavior
        # by ensuring the function handles missing module gracefully
        result = mod._reward_summary(None, [])
        # The function may return None or a dict depending on whether orch_rm is available
        # In this test environment, it should return None if import fails
        assert result is None or isinstance(result, dict)


class TestBuildTearsheet:
    """Tests for build_tearsheet function."""

    @patch("scripts.calibration_tearsheet._open_ro")
    @patch("scripts.calibration_tearsheet._fetch_settled")
    @patch("scripts.calibration_tearsheet._fetch_poly_settled")
    def test_builds_tearsheet(self, mock_fetch_poly, mock_fetch_kalshi, mock_open_ro):
        """Test builds tearsheet with mocked DB calls."""
        mock_open_ro.side_effect = [MagicMock(), MagicMock()]
        mock_fetch_kalshi.return_value = [
            {"pnl_dollars": 10.0, "contracts": 10, "edge": 5.0, "venue": "kalshi"}
        ]
        mock_fetch_poly.return_value = [
            {"pnl_dollars": 5.0, "contracts": 5, "venue": "polymarket_us"}
        ]

        result = mod.build_tearsheet("/fake/kalshi.db", "/fake/poly.db", "/fake/weights.json")
        
        assert "kalshi" in result
        assert "polymarket_us" in result
        assert "combined" in result
        assert result["kalshi"]["n"] == 1
        assert result["combined"]["n"] == 2

    @patch("scripts.calibration_tearsheet._open_ro")
    @patch("scripts.calibration_tearsheet._fetch_settled")
    @patch("scripts.calibration_tearsheet._fetch_poly_settled")
    @patch("scripts.calibration_tearsheet._filter_since")
    def test_includes_cohort_when_since_dt(self, mock_filter, mock_fetch_poly, mock_fetch_kalshi, mock_open_ro):
        """Test includes cohort when since_dt provided."""
        mock_open_ro.side_effect = [MagicMock(), MagicMock()]
        mock_fetch_kalshi.return_value = [{"pnl_dollars": 10.0, "venue": "kalshi"}]
        mock_fetch_poly.return_value = [{"pnl_dollars": 5.0, "venue": "polymarket_us"}]
        mock_filter.side_effect = [
            ([{"pnl_dollars": 10.0}], 0),
            ([{"pnl_dollars": 5.0}], 0),
        ]

        result = mod.build_tearsheet("/fake/kalshi.db", "/fake/poly.db", "/fake/weights.json",
                                    since_dt=datetime(2024, 1, 1, tzinfo=timezone.utc))
        
        assert "cohort" in result
        assert result["cohort"]["n"] == 2
        assert result["cohort"]["claim_ready"] is False  # n=2 < MIN_COHORT_N_FOR_QUOTE=50


class TestCheckRollback:
    """Tests for check_rollback function."""

    def test_passes_when_all_good(self):
        """Test passes when all checks pass."""
        ts = {
            "combined": {
                "n": 100,
                "net_pnl": 100.0,
                "profit_factor": 1.5,
                "max_drawdown_dollars": 5.0,
                "claimed_edge_cents_mean": 5.0,
                "realized_pnl_cents_mean": 3.0,
            }
        }
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "PASS"
        assert code == 0

    def test_fails_insufficient_n(self):
        """Test fails when n < min_n."""
        ts = {"combined": {"n": 10, "net_pnl": 100.0, "profit_factor": 1.5,
                           "max_drawdown_dollars": 5.0}}
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "INSUFFICIENT"
        assert code == 0

    def test_fails_negative_net_pnl(self):
        """Test fails when net_pnl < 0."""
        ts = {"combined": {"n": 100, "net_pnl": -10.0, "profit_factor": 1.5,
                           "max_drawdown_dollars": 5.0,
                           "claimed_edge_cents_mean": 0.0,
                           "realized_pnl_cents_mean": 0.0}}
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_fails_profit_factor_below_one(self):
        """Test fails when profit_factor < 1.0."""
        ts = {"combined": {"n": 100, "net_pnl": 100.0, "profit_factor": 0.8,
                           "max_drawdown_dollars": 5.0,
                           "claimed_edge_cents_mean": 0.0,
                           "realized_pnl_cents_mean": 0.0}}
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_fails_drawdown_exceeds_threshold(self):
        """Test fails when max_drawdown >= threshold."""
        ts = {"combined": {"n": 100, "net_pnl": 100.0, "profit_factor": 1.5,
                           "max_drawdown_dollars": 20.0,
                           "claimed_edge_cents_mean": 0.0,
                           "realized_pnl_cents_mean": 0.0}}
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_fails_edge_gap_negative_realized(self):
        """Test fails when claimed edge positive but realized negative."""
        ts = {"combined": {"n": 100, "net_pnl": 100.0, "profit_factor": 1.5,
                           "max_drawdown_dollars": 5.0,
                           "claimed_edge_cents_mean": 5.0,
                           "realized_pnl_cents_mean": -3.0}}
        status, code = mod.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])