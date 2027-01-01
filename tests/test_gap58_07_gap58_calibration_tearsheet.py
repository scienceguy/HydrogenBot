"""
GAP58-07: Unit tests verifying scripts/calibration_tearsheet.py.

Tests cover:
- Calibration tearsheet metrics math (_stats, _epoch_stats)
- Empty input handling
- Date parsing (_parse_dt, _parse_iso_utc, _effective_ts)
- Trade filtering (_filter_since, _trades_in_range)
- Epoch building (_build_epochs, build_epoch_tearsheet)
- Rollback check (check_rollback)
- Pure/mocked fixtures, no live network/keys/services
"""

import json
import tempfile
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# Import the module under test
import scripts.calibration_tearsheet as ct
from scripts.calibration_tearsheet import (
    MIN_COHORT_N_FOR_QUOTE,
    _open_ro,
    _fetch_settled,
    _fetch_poly_settled,
    _parse_dt,
    _parse_iso_utc,
    _effective_ts,
    _filter_since,
    _resolve_since_commit,
    _stats,
    _load_ledger,
    _close_epoch,
    _build_epochs,
    _trades_in_range,
    _epoch_stats,
    build_epoch_tearsheet,
    build_tearsheet,
    check_rollback,
    _format_pf,
    _format_dd,
    _format_wr,
    _format_net,
)


class TestParseDt:
    """Tests for _parse_dt function."""

    def test_valid_iso_formats(self):
        """Valid ISO formats are parsed correctly."""
        assert _parse_dt("2026-12-30T10:30:00") == datetime(2026, 12, 30, 10, 30, 0)
        assert _parse_dt("2026-12-30T10:30:00.123") == datetime(2026, 12, 30, 10, 30, 0, 123000)
        assert _parse_dt("2026-12-30 10:30:00") == datetime(2026, 12, 30, 10, 30, 0)
        assert _parse_dt("2026-12-30 10:30:00.123") == datetime(2026, 12, 30, 10, 30, 0, 123000)

    def test_invalid_format_returns_none(self):
        """Invalid format returns None."""
        assert _parse_dt("invalid") is None
        assert _parse_dt("") is None
        assert _parse_dt("not-a-date") is None

    def test_none_returns_none(self):
        """None input returns None."""
        assert _parse_dt(None) is None


class TestParseIsoUtc:
    """Tests for _parse_iso_utc function."""

    def test_utc_with_z_suffix(self):
        """ISO with Z suffix is parsed as UTC."""
        dt = _parse_iso_utc("2026-12-30T10:30:00Z")
        assert dt is not None
        assert dt.tzinfo == timezone.utc
        assert dt.hour == 10

    def test_utc_with_offset(self):
        """ISO with explicit offset is converted to UTC."""
        dt = _parse_iso_utc("2026-12-30T10:30:00+05:00")
        assert dt is not None
        assert dt.tzinfo == timezone.utc
        assert dt.hour == 5  # 10:30 - 5 hours = 5:30 UTC

    def test_naive_treated_as_utc(self):
        """Naive datetime is treated as UTC."""
        dt = _parse_iso_utc("2026-12-30T10:30:00")
        assert dt is not None
        assert dt.tzinfo == timezone.utc

    def test_invalid_returns_none(self):
        """Invalid input returns None."""
        assert _parse_iso_utc("invalid") is None
        assert _parse_iso_utc("") is None
        assert _parse_iso_utc(None) is None


class TestEffectiveTs:
    """Tests for _effective_ts function."""

    def test_settled_at_preferred(self):
        """settled_at is preferred over ts."""
        trade = {"settled_at": "2026-12-30T10:30:00Z", "ts": "2026-12-29T10:30:00Z"}
        dt = _effective_ts(trade)
        assert dt == datetime(2026, 12, 30, 10, 30, 0, tzinfo=timezone.utc)

    def test_falls_back_to_ts(self):
        """Falls back to ts when settled_at missing."""
        trade = {"ts": "2026-12-30T10:30:00Z"}
        dt = _effective_ts(trade)
        assert dt == datetime(2026, 12, 30, 10, 30, 0, tzinfo=timezone.utc)

    def test_none_when_both_missing(self):
        """Returns None when both missing."""
        trade = {}
        dt = _effective_ts(trade)
        assert dt is None


class TestFilterSince:
    """Tests for _filter_since function."""

    def test_keeps_trades_after_cutoff(self):
        """Keeps trades with effective_ts >= cutoff."""
        trades = [
            {"ts": "2026-12-30T10:00:00Z", "pnl_dollars": 1.0},
            {"ts": "2026-12-30T12:00:00Z", "pnl_dollars": 2.0},
            {"ts": "2026-12-29T10:00:00Z", "pnl_dollars": 3.0},
        ]
        cutoff = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        kept, undated = _filter_since(trades, cutoff)
        assert len(kept) == 1
        assert kept[0]["pnl_dollars"] == 2.0
        assert undated == 0

    def test_counts_undated(self):
        """Counts trades without valid timestamp as undated."""
        trades = [
            {"ts": "2026-12-30T10:00:00Z", "pnl_dollars": 1.0},
            {"ts": "invalid", "pnl_dollars": 2.0},
            {},  # no timestamp
        ]
        cutoff = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
        kept, undated = _filter_since(trades, cutoff)
        assert len(kept) == 1
        assert undated == 2


class TestResolveSinceCommit:
    """Tests for _resolve_since_commit function."""

    def test_returns_none_for_invalid_ref(self):
        """Returns (None, None) for invalid git ref."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # No git repo here
            epoch, iso = _resolve_since_commit("invalid-ref", repo_root=tmpdir)
            assert epoch is None
            assert iso is None


class TestStats:
    """Tests for _stats function."""

    def test_empty_returns_zero_stats(self):
        """Empty trades list returns zeroed stats dict."""
        result = _stats([])
        assert result["n"] == 0
        assert result["wins"] == 0
        assert result["losses"] == 0
        assert result["gross_profit"] == 0.0
        assert result["gross_loss"] == 0.0
        assert result["net_pnl"] == 0.0
        assert result["profit_factor"] is None
        assert result["win_rate_pct"] is None
        assert result["avg_pnl"] == 0.0
        assert result["max_drawdown_dollars"] == 0.0
        assert result["dollars_per_hour"] is None
        assert result["span_hours"] == 0.0
        assert result["claimed_edge_cents_mean"] is None
        assert result["realized_pnl_cents_mean"] is None
        assert result["edge_gap_cents"] is None

    def test_single_win(self):
        """Single winning trade stats."""
        trades = [{"pnl_dollars": 10.0, "contracts": 10, "edge": 5.0, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["n"] == 1
        assert result["wins"] == 1
        assert result["losses"] == 0
        assert result["gross_profit"] == 10.0
        assert result["gross_loss"] == 0.0
        assert result["net_pnl"] == 10.0
        assert result["profit_factor"] is None  # gross_loss == 0
        assert result["win_rate_pct"] == 100.0
        assert result["avg_pnl"] == 10.0
        assert result["max_drawdown_dollars"] == 0.0

    def test_single_loss(self):
        """Single losing trade stats."""
        trades = [{"pnl_dollars": -5.0, "contracts": 5, "edge": 3.0, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["n"] == 1
        assert result["wins"] == 0
        assert result["losses"] == 1
        assert result["gross_profit"] == 0.0
        assert result["gross_loss"] == 5.0
        assert result["net_pnl"] == -5.0
        assert result["profit_factor"] == 0.0  # gross_profit == 0, gross_loss > 0
        assert result["win_rate_pct"] == 0.0
        assert result["max_drawdown_dollars"] == 5.0  # peak 0, cum -5, dd 5

    def test_mixed_trades(self):
        """Mixed wins and losses."""
        trades = [
            {"pnl_dollars": 10.0, "contracts": 10, "edge": 5.0, "ts": "2026-12-30T10:00:00Z"},
            {"pnl_dollars": -5.0, "contracts": 5, "edge": 3.0, "ts": "2026-12-30T11:00:00Z"},
            {"pnl_dollars": 3.0, "contracts": 3, "edge": 2.0, "ts": "2026-12-30T12:00:00Z"},
        ]
        result = _stats(trades)
        assert result["n"] == 3
        assert result["wins"] == 2
        assert result["losses"] == 1
        assert result["gross_profit"] == 13.0
        assert result["gross_loss"] == 5.0
        assert result["net_pnl"] == 8.0
        assert result["profit_factor"] == 13.0 / 5.0
        # win_rate_pct is rounded to 4 decimal places: 200/3 = 66.6666... -> 66.6667
        assert result["win_rate_pct"] == round(200.0 / 3.0, 4)
        assert result["avg_pnl"] == round(8.0 / 3.0, 6)

    def test_profit_factor_none_when_gross_loss_zero(self):
        """Profit factor is None when gross_loss == 0 (all wins or zero trades)."""
        trades = [{"pnl_dollars": 10.0, "contracts": 10, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["profit_factor"] is None

    def test_profit_factor_zero_when_no_gross_profit(self):
        """Profit factor is 0.0 when gross_profit == 0 and gross_loss > 0."""
        trades = [{"pnl_dollars": -5.0, "contracts": 5, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["profit_factor"] == 0.0

    def test_max_drawdown_calculation(self):
        """Max drawdown is calculated correctly."""
        # Sequence: +10, -5, +3, -15 -> peak 10, cum 10 -> 5 -> 8 -> -7, max_dd = 17
        trades = [
            {"pnl_dollars": 10.0, "ts": "2026-12-30T10:00:00Z"},
            {"pnl_dollars": -5.0, "ts": "2026-12-30T11:00:00Z"},
            {"pnl_dollars": 3.0, "ts": "2026-12-30T12:00:00Z"},
            {"pnl_dollars": -15.0, "ts": "2026-12-30T13:00:00Z"},
        ]
        result = _stats(trades)
        assert result["max_drawdown_dollars"] == 17.0  # peak 10, trough -7

    def test_span_hours_minimum(self):
        """Span hours has minimum of 1e-3 to avoid division by zero."""
        trades = [{"pnl_dollars": 10.0, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["span_hours"] >= 1e-3
        assert result["dollars_per_hour"] == 10.0 / result["span_hours"]

    def test_edge_calibration(self):
        """Edge calibration fields computed correctly."""
        trades = [
            {"pnl_dollars": 10.0, "contracts": 10, "edge": 5.0, "ts": "2026-12-30T10:00:00Z"},
            {"pnl_dollars": -5.0, "contracts": 5, "edge": 3.0, "ts": "2026-12-30T11:00:00Z"},
        ]
        result = _stats(trades)
        # claimed_edge = (5.0 + 3.0) / 2 = 4.0 cents
        assert result["claimed_edge_cents_mean"] == 4.0
        # realized_cents: 10.0/10*100 = 100.0, -5.0/5*100 = -100.0
        # realized_mean = (100.0 + -100.0) / 2 = 0.0
        assert result["realized_pnl_cents_mean"] == 0.0
        assert result["edge_gap_cents"] == 4.0  # 4.0 - 0.0


class TestLoadLedger:
    """Tests for _load_ledger function."""

    def test_valid_jsonl_loads(self):
        """Valid JSONL file loads correctly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "ledger.jsonl"
            path.write_text('{"event": "epoch_start", "timestamp": "2026-12-30T10:00:00Z"}\n'
                           '{"event": "epoch_end", "timestamp": "2026-12-30T12:00:00Z"}\n')
            rows = ct._load_ledger(str(path))
            assert len(rows) == 2
            assert rows[0]["event"] == "epoch_start"
            assert rows[1]["event"] == "epoch_end"

    def test_malformed_lines_skipped(self):
        """Malformed JSON lines are skipped."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "ledger.jsonl"
            path.write_text('{"event": "epoch_start"}\n'
                           'invalid json\n'
                           '{"event": "epoch_end"}\n')
            rows = ct._load_ledger(str(path))
            assert len(rows) == 2

    def test_missing_file_returns_empty(self):
        """Missing file returns empty list."""
        rows = ct._load_ledger("/nonexistent/path.jsonl")
        assert rows == []


class TestCloseEpoch:
    """Tests for _close_epoch function."""

    def test_basic_epoch_closure(self):
        """Basic epoch dict built correctly."""
        start = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        epoch = _close_epoch(1, start, end, 100, 50.0, 1.5, 10.0, "halt", True)
        assert epoch["epoch_id"] == 1
        assert epoch["start_ts"] == start.isoformat()
        assert epoch["end_ts"] == end.isoformat()
        assert epoch["trades"] == 100
        assert epoch["net_pnl"] == 50.0
        assert epoch["profit_factor"] == 1.5
        assert epoch["max_drawdown_dollars"] == 10.0
        assert epoch["halt_reason"] == "halt"
        assert epoch["has_stats"] is True


class TestBuildEpochs:
    """Tests for _build_epochs function."""

    def test_epoch_start_end_pair(self):
        """epoch_start and epoch_end create a closed epoch."""
        rows = [
            {"event": "epoch_start", "timestamp": "2026-12-30T10:00:00Z", "epoch_id": 1},
            {"event": "epoch_end", "timestamp": "2026-12-30T12:00:00Z", "epoch_id": 1, "trades": 10, "net_pnl": 5.0, "profit_factor": 1.2, "max_drawdown_dollars": 2.0, "halt_reason": None, "epoch_max_drawdown": None},
        ]
        epochs, open_start, open_id = _build_epochs(rows)
        assert len(epochs) == 1
        assert epochs[0]["epoch_id"] == 1
        assert epochs[0]["trades"] == 10
        assert open_start is None
        assert open_id is None

    def test_auto_reset_creates_epoch(self):
        """auto_reset event creates closed epoch."""
        rows = [
            {"event": "auto_reset", "timestamp": "2026-12-30T12:00:00Z", "epoch_id": 1,
             "epoch_ended_at": "2026-12-30T12:00:00Z", "epoch_started_at": "2026-12-30T10:00:00Z",
             "trades_count": 20, "realized_net_pnl": 15.0, "pf": 1.5, "halt_reason": "ruin", "new_epoch_id": 2, "triggering_loss": -50.0, "max_drawdown": 30.0},
        ]
        epochs, open_start, open_id = _build_epochs(rows)
        assert len(epochs) == 1
        assert epochs[0]["epoch_id"] == 1
        assert epochs[0]["trades"] == 20
        assert epochs[0]["net_pnl"] == 15.0
        assert epochs[0]["halt_reason"] == "ruin"
        assert epochs[0]["new_epoch_id"] == 2
        assert open_start is not None  # new epoch started
        assert open_id == 2


class TestTradesInRange:
    """Tests for _trades_in_range function."""

    def test_filters_by_start_and_end(self):
        """Filters trades within [start, end)."""
        trades = [
            {"ts": "2026-12-30T09:00:00Z"},  # before start
            {"ts": "2026-12-30T10:30:00Z"},  # in range
            {"ts": "2026-12-30T11:30:00Z"},  # in range
            {"ts": "2026-12-30T12:00:00Z"},  # at end (excluded)
            {"ts": "2026-12-30T13:00:00Z"},  # after end
        ]
        start = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        result = _trades_in_range(trades, start, end)
        assert len(result) == 2  # 10:30 and 11:30

    def test_none_end_means_no_upper_bound(self):
        """None end means no upper bound."""
        trades = [
            {"ts": "2026-12-30T10:30:00Z"},
            {"ts": "2026-12-30T11:30:00Z"},
        ]
        start = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
        result = _trades_in_range(trades, start, None)
        assert len(result) == 2

    def test_none_start_means_no_lower_bound(self):
        """None start means no lower bound."""
        trades = [
            {"ts": "2026-12-30T10:30:00Z"},
            {"ts": "2026-12-30T09:30:00Z"},
        ]
        end = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
        result = _trades_in_range(trades, None, end)
        assert len(result) == 2


class TestEpochStats:
    """Tests for _epoch_stats function."""

    def test_empty_returns_zero(self):
        """Empty trades returns zeroed stats."""
        result = _epoch_stats([])
        assert result["n"] == 0
        assert result["net_pnl"] == 0.0
        assert result["profit_factor"] is None
        assert result["max_drawdown_dollars"] == 0.0
        assert result["win_rate_pct"] is None

    def test_delegates_to_stats(self):
        """Delegates to _stats for subset."""
        trades = [
            {"pnl_dollars": 10.0, "ts": "2026-12-30T10:00:00Z"},
            {"pnl_dollars": -5.0, "ts": "2026-12-30T11:00:00Z"},
        ]
        result = _epoch_stats(trades)
        assert result["n"] == 2
        assert result["net_pnl"] == 5.0
        assert result["win_rate_pct"] == 50.0


class TestBuildEpochTearsheet:
    """Tests for build_epoch_tearsheet function."""

    def test_empty_epochs(self):
        """No epochs returns empty structure."""
        result = build_epoch_tearsheet([], [], None, None)
        assert result["mode"] == "epoch"
        assert result["all_time"]["n"] == 0
        assert result["epochs"] == []
        assert result["current_epoch"] is None

    def test_single_epoch_with_trades(self):
        """Single epoch with matching trades."""
        trades = [
            {"pnl_dollars": 10.0, "ts": "2026-12-30T10:30:00Z"},
            {"pnl_dollars": -5.0, "ts": "2026-12-30T11:30:00Z"},
        ]
        epochs = [{
            "epoch_id": 1,
            "start_ts": "2026-12-30T10:00:00Z",
            "end_ts": "2026-12-30T12:00:00Z",
            "trades": 2,
            "net_pnl": 5.0,
            "profit_factor": 2.0,
            "max_drawdown_dollars": 0.0,
            "halt_reason": None,
            "has_stats": True,
        }]
        result = build_epoch_tearsheet(trades, epochs, None, None)
        assert result["mode"] == "epoch"
        assert len(result["epochs"]) == 1
        assert result["epochs"][0]["n"] == 2
        assert result["epochs"][0]["net_pnl"] == 5.0

    def test_cutoff_excludes_old_epochs(self):
        """Cutoff excludes epochs entirely before it."""
        trades = [{"pnl_dollars": 10.0, "ts": "2026-12-30T10:30:00Z"}]
        epochs = [{
            "epoch_id": 1,
            "start_ts": "2026-12-29T10:00:00Z",
            "end_ts": "2026-12-29T12:00:00Z",
            "trades": 1,
            "net_pnl": 5.0,
            "profit_factor": 1.0,
            "max_drawdown_dollars": 0.0,
            "halt_reason": None,
            "has_stats": True,
        }]
        cutoff = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)
        result = build_epoch_tearsheet(trades, epochs, None, None, cutoff_dt=cutoff)
        assert result["epochs"] == []  # epoch excluded entirely

    def test_current_epoch(self):
        """Current (open) epoch included."""
        trades = [{"pnl_dollars": 10.0, "ts": "2026-12-30T10:30:00Z"}]
        open_start = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
        result = build_epoch_tearsheet(trades, [], open_start, 5)
        assert result["current_epoch"] is not None
        assert result["current_epoch"]["epoch_id"] == 5
        assert result["current_epoch"]["n"] == 1
        assert result["current_epoch"]["net_pnl"] == 10.0


class TestBuildTearsheet:
    """Tests for build_tearsheet function (mocking DB access)."""

    def test_empty_dbs_return_zero_stats(self):
        """Empty/missing DBs return zeroed stats."""
        with patch("scripts.calibration_tearsheet._open_ro", return_value=None):
            result = ct.build_tearsheet("/nonexistent.db", "/nonexistent.db", "/nonexistent.json")
            assert result["kalshi"]["n"] == 0
            assert result["polymarket_us"]["n"] == 0
            assert result["combined"]["n"] == 0
            assert result["kalshi_db"] == "/nonexistent.db"
            assert result["poly_db"] == "/nonexistent.db"


class TestCheckRollback:
    """Tests for check_rollback function."""

    def _base_ts(self):
        """Base ts dict with all required keys."""
        return {
            "combined": {
                "n": 100,
                "net_pnl": 10.0,
                "profit_factor": 1.5,
                "max_drawdown_dollars": 5.0,
                "claimed_edge_cents_mean": 2.0,
                "realized_pnl_cents_mean": 1.0,
            }
        }

    def test_pass_when_all_ok(self):
        """PASS when all criteria met."""
        ts = self._base_ts()
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "PASS"
        assert code == 0

    def test_insufficient_n(self):
        """INSUFFICIENT when n < min_n."""
        ts = self._base_ts()
        ts["combined"]["n"] = 10
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "INSUFFICIENT"
        assert code == 0

    def test_rollback_on_negative_net_pnl(self):
        """ROLLBACK when net_pnl < 0."""
        ts = self._base_ts()
        ts["combined"]["net_pnl"] = -5.0
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_rollback_on_pf_below_1(self):
        """ROLLBACK when profit_factor < 1.0."""
        ts = self._base_ts()
        ts["combined"]["profit_factor"] = 0.8
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_rollback_on_dd_threshold(self):
        """ROLLBACK when max_drawdown >= threshold."""
        ts = self._base_ts()
        ts["combined"]["max_drawdown_dollars"] = 20.0
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_rollback_on_edge_gap(self):
        """ROLLBACK when claimed edge positive but realized negative."""
        ts = self._base_ts()
        ts["combined"]["claimed_edge_cents_mean"] = 5.0
        ts["combined"]["realized_pnl_cents_mean"] = -2.0
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "ROLLBACK"
        assert code == 1

    def test_edge_gap_requires_min_n(self):
        """Edge gap check requires min_n."""
        ts = self._base_ts()
        ts["combined"]["n"] = 10
        ts["combined"]["claimed_edge_cents_mean"] = 5.0
        ts["combined"]["realized_pnl_cents_mean"] = -2.0
        status, code = ct.check_rollback(ts, min_n=20, dd_threshold=15.0)
        assert status == "INSUFFICIENT"
        assert code == 0


class TestFormatters:
    """Tests for formatting functions."""

    def test_format_pf(self):
        assert _format_pf(1.5) == "1.5000"
        assert _format_pf(None) == "n/a"

    def test_format_dd(self):
        assert _format_dd(10.5) == "10.5000"
        assert _format_dd(None) == "0.0000"

    def test_format_wr(self):
        assert _format_wr(50.0) == "50.00%"
        assert _format_wr(None) == "n/a"

    def test_format_net(self):
        assert _format_net(10.0) == "+10.0000"
        assert _format_net(-5.0) == "-5.0000"
        assert _format_net(None) == "0.0000"


class TestConstants:
    """Tests for module constants."""

    def test_min_cohort_n(self):
        assert MIN_COHORT_N_FOR_QUOTE == 50


class TestPureFixtures:
    """Tests using only pure fixtures."""

    def test_stats_rounding(self):
        """Stats values are rounded to 6 decimal places."""
        trades = [{"pnl_dollars": 10.123456789, "contracts": 10, "ts": "2026-12-30T10:00:00Z"}]
        result = _stats(trades)
        assert result["net_pnl"] == 10.123457
        assert result["avg_pnl"] == 10.123457

    def test_datetime_parsing_edge_cases(self):
        """Edge cases in datetime parsing."""
        # Microseconds truncated to 6 digits
        dt = _parse_dt("2026-12-30T10:30:00.1234567")
        assert dt.microsecond == 123456


# Run with: python3 scripts/run_locked_pytest.py --timeout 600 -q tests/test_gap58_07_gap58_calibration_tearsheet.py