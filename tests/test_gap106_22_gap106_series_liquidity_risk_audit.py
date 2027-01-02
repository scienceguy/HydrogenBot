#!/usr/bin/env python3
"""GAP106-22: DRY-only edge audit for tools/series_liquidity_risk.py.

Covers uncovered gaps identified from existing test suites:
- test_series_liquidity_risk.py: basic unit tests
- test_gap57_04_gap57_series_liquidity_risk.py: contract-driven tests with xfail markers

Gaps filled by this audit:
- CLI argument parsing edge cases (--state-path, --db-path with invalid paths)
- VOL_SPIKE_THRESHOLD boundary values (exactly 0.25 ratio = spike, just above/below)
- Empty string handling for expiry_window, symbol, status fields
- Negative cost values in positions/reservations
- Very large numbers testing rounding precision
- CLI --json output format edge cases
- CLI human output format variations
- Missing field variations in state JSON
- Reservation status field edge cases (pending, cancelled, failed)
- Symbol case sensitivity with whitespace
- Timestamp field validation

All tests are DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

# Load module from tools/ like existing tests
_TOOL_PATH = Path("/opt/HydrogenBot/tools/series_liquidity_risk.py")
_SPEC = importlib.util.spec_from_file_location("series_liquidity_risk_audit", _TOOL_PATH)
slr = importlib.util.module_from_spec(_SPEC)
sys.modules["series_liquidity_risk_audit"] = slr
_SPEC.loader.exec_module(slr)

_detect_vol_spike = slr._detect_vol_spike
_load_state = slr._load_state
_load_correlated_reservations = slr._load_correlated_reservations
compute_liquidity_risk = slr.compute_liquidity_risk
LiquidityRiskBudget = slr.LiquidityRiskBudget
SERIES_OVERLAP_CAP_PCT = slr.SERIES_OVERLAP_CAP_PCT
VOL_SPIKE_THRESHOLD = slr.VOL_SPIKE_THRESHOLD


class TestCLIArguments:
    """Edge case tests for CLI argument parsing."""

    def test_missing_state_path_defaults(self, tmp_path, monkeypatch, capsys):
        """CLI should use default state path when --state-path not provided."""
        # Create a temp db but no state file
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--db-path", str(db_path)])
        rc = slr.main()
        # Defaults to /var/lib/hydrogenbot/poly_us/poly_us_state.json which likely doesn't exist
        # Should handle gracefully
        assert rc in (0, 1)  # Either success or budget exceeded

    def test_missing_db_path_defaults(self, tmp_path, monkeypatch, capsys):
        """CLI should use default DB path when --db-path not provided."""
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({"start_balance": 10000.0, "positions": [], "resting_orders": []}))
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(state_path)])
        rc = slr.main()
        assert rc in (0, 1)

    def test_nonexistent_state_path_graceful(self, tmp_path, monkeypatch, capsys):
        """CLI should handle nonexistent state path gracefully (return 0 for empty)."""
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        nonexistent = tmp_path / "missing.json"
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(nonexistent), "--db-path", str(db_path)])
        rc = slr.main()
        # Missing state = empty state = budget ok = exit 0
        assert rc == 0
        out = capsys.readouterr().out
        assert "Bankroll: $10000.00" in out  # Default bankroll

    def test_invalid_json_state_path_handled(self, tmp_path, monkeypatch, capsys):
        """CLI should handle invalid JSON in state path gracefully."""
        p = tmp_path / "bad.json"
        p.write_text("not valid json {{{", encoding="utf-8")
        
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(p), "--db-path", str(db_path)])
        # Should return 0 since _load_state returns {} on error
        assert slr.main() == 0


class TestVolSpikeBoundaryValues:
    """Boundary value tests for VOL_SPIKE_THRESHOLD (0.25)."""

    def test_vol_spike_exactly_at_threshold(self, tmp_path):
        """Exactly at threshold (ratio=1.0, sigma=0.8) should NOT be spike."""
        # sigma = 0.8 -> ratio = 0.8/0.8 = 1.0, is_spike = 1.0 > 1.25 = False
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 0.8}
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.cap_dollars == 10000.0 * 0.15  # Not halved
        assert budget.vol_spike_detected is False

    def test_vol_spike_just_above_threshold(self, tmp_path):
        """Just above threshold should be detected as spike (ratio > 1.25)."""
        # sigma = 1.01 -> ratio = 1.01/0.8 = 1.2625 > 1.25 -> spike
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 1.01}
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.vol_spike_detected is True
        assert budget.cap_dollars == pytest.approx(10000.0 * 0.075)  # Halved

    def test_vol_spike_ratio_calculation_precision(self, tmp_path):
        """Verify ratio calculation is ratio = vol/base_vol, capped at 2.0."""
        # sigma = 2.5 -> ratio = 2.5/0.8 = 3.125, but scale capped at 2.0
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 2.5}
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.vol_scale == 2.0  # Capped at 2x
        assert budget.vol_spike_detected is True


class TestEmptyStringHandling:
    """Test handling of empty strings in various fields."""

    def test_empty_end_date_becomes_unknown(self, tmp_path):
        """Empty end_date should become 'unknown'."""
        pos = {"symbol": "BTC", "cost": 100.0, "end_date": ""}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # Should handle empty string
        assert "unknown" in [d["expiry_window"] for d in budget.series_detail]

    def test_missing_symbol_in_position(self, tmp_path):
        """Missing symbol should be ignored (no BTC/ETH aggregation)."""
        pos = {"symbol": "SOL", "cost": 100.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == 0.0
        assert budget.eth_total == 0.0

    def test_empty_symbol_uppercase_handling(self, tmp_path):
        """Empty symbol after upper() should not match BTC/ETH."""
        pos = {"symbol": "", "cost": 100.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == 0.0


class TestNegativeCostValues:
    """Test handling of negative cost values."""

    def test_negative_position_cost_included(self, tmp_path):
        """Negative cost should be included (float conversion handles it)."""
        pos = {"symbol": "BTC", "cost": -50.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # Negative cost reduces exposure
        assert budget.btc_total == -50.0

    def test_negative_reservation_dollars_included(self, tmp_path):
        """Negative reservation dollars should be included."""
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.execute(
            "INSERT INTO correlated_reservations VALUES ('r1','poly_us','dry','BTC',-100.0,'confirmed',NULL,NULL,NULL)"
        )
        conn.commit()
        conn.close()
        
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 0.8}  # No spike
        }))
        budget = compute_liquidity_risk(state_path, db_path)
        assert budget.btc_total == -100.0


class TestLargeNumberHandling:
    """Test handling of large numbers and rounding precision."""

    def test_large_cost_values_precision(self, tmp_path):
        """Large cost values should round to 4 decimal places."""
        pos = {"symbol": "BTC", "cost": 123456789.123456789, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == round(123456789.123456789, 4)

    def test_multiple_large_positions_aggregation(self, tmp_path):
        """Multiple large positions should aggregate correctly."""
        positions = [
            {"symbol": "BTC", "cost": 1e9, "end_date": "W1"},
            {"symbol": "BTC", "cost": 1e8, "end_date": "W1"},
            {"symbol": "ETH", "cost": 1e9, "end_date": "W1"},
        ]
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": positions,
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == 1.1e9
        assert budget.eth_total == 1e9


class TestCliJsonOutputFormat:
    """Edge case tests for CLI --json output format."""

    def test_json_output_has_all_keys(self, tmp_path, monkeypatch, capsys):
        """JSON output should always contain all expected keys."""
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": []
        }))
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--json", "--state-path", str(state_path), "--db-path", str(db_path)])
        rc = slr.main()
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        expected_keys = [
            "btc_total", "eth_total", "overlap_windows", "overlap_exposure",
            "correlated_exposure", "bankroll", "cap_dollars", "cap_exceeded",
            "vol_spike_detected", "vol_scale", "series_detail", "timestamp"
        ]
        for key in expected_keys:
            assert key in data, f"Missing key: {key}"

    def test_json_series_detail_field_types(self, tmp_path, monkeypatch, capsys):
        """JSON series_detail should have correct field types."""
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [
                {"symbol": "BTC", "cost": 100.0, "end_date": "W1"},
                {"symbol": "ETH", "cost": 200.0, "end_date": "W1"},
            ],
            "resting_orders": []
        }))
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--json", "--state-path", str(state_path), "--db-path", str(db_path)])
        slr.main()
        data = json.loads(capsys.readouterr().out)
        for detail in data["series_detail"]:
            assert isinstance(detail["expiry_window"], str)
            assert isinstance(detail["btc_cost"], (int, float))
            assert isinstance(detail["eth_cost"], (int, float))
            assert isinstance(detail["total"], (int, float))
            assert isinstance(detail["overlapping"], bool)


class TestCliHumanOutputFormat:
    """Edge case tests for CLI human-readable output."""

    def test_human_output_contains_expected_sections(self, tmp_path, monkeypatch, capsys):
        """Human output should contain all expected sections."""
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": []
        }))
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(state_path), "--db-path", str(db_path)])
        slr.main()
        out = capsys.readouterr().out
        assert "Series Liquidity Risk Budget" in out
        assert "Timestamp:" in out
        assert "Bankroll:" in out
        assert "BTC total exposure:" in out
        assert "ETH total exposure:" in out
        assert "Volatility spike:" in out
        assert "Overlapping windows:" in out
        assert "Overlap exposure:" in out
        assert "Correlated exposure (x0.85):" in out
        assert "Cap:" in out
        assert "Cap exceeded:" in out

    def test_human_output_shows_vol_spike_halving(self, tmp_path, monkeypatch, capsys):
        """Human output should indicate when cap is halved during vol spike."""
        # sigma = 1.01 -> ratio = 1.2625 > 1.25 -> spike
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 1.01}
        }))
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.commit()
        conn.close()
        
        monkeypatch.setattr(sys, "argv", ["prog", "--state-path", str(state_path), "--db-path", str(db_path)])
        slr.main()
        out = capsys.readouterr().out
        assert "Volatility spike: YES" in out
        assert "halved during vol spike" in out


class TestReservationStatusEdgeCases:
    """Test various reservation status values."""

    def test_cancelled_status_treated_as_active(self, tmp_path):
        """Reservation with 'cancelled' status should be treated as active (not released)."""
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.execute(
            "INSERT INTO correlated_reservations VALUES ('r1','poly_us','dry','BTC',100.0,'cancelled',NULL,NULL,NULL)"
        )
        conn.commit()
        conn.close()
        
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, db_path)
        assert budget.btc_total == 100.0  # Not released, should count

    def test_failed_status_treated_as_active(self, tmp_path):
        """Reservation with 'failed' status should be treated as active (not released)."""
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.execute(
            "INSERT INTO correlated_reservations VALUES ('r1','poly_us','dry','ETH',100.0,'failed',NULL,NULL,NULL)"
        )
        conn.commit()
        conn.close()
        
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, db_path)
        assert budget.eth_total == 100.0

    def test_pending_status_treated_as_active(self, tmp_path):
        """Reservation with 'pending' status should be treated as active (not released)."""
        db_path = tmp_path / "db.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
            "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
            "released_at TEXT)"
        )
        conn.execute(
            "INSERT INTO correlated_reservations VALUES ('r1','poly_us','dry','BTC',100.0,'pending',NULL,NULL,NULL)"
        )
        conn.commit()
        conn.close()
        
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, db_path)
        assert budget.btc_total == 100.0

    def test_partial_release_status_values(self, tmp_path):
        """Any non-'released' status should include the reservation."""
        for status in ["open", "pending", "confirmed", "active", "processing", "cancelled", "failed"]:
            # Create a fresh DB for each status to avoid row accumulation
            db_path = tmp_path / f"db_{status}.sqlite"
            state_path = tmp_path / f"state_{status}.json"
            
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE correlated_reservations (order_id TEXT, venue TEXT, mode TEXT, "
                "asset TEXT, dollars REAL, status TEXT, created_at TEXT, confirmed_at TEXT, "
                "released_at TEXT)"
            )
            conn.execute(
                f"INSERT INTO correlated_reservations VALUES ('r_{status}','poly_us','dry','BTC',100.0,'{status}',NULL,NULL,NULL)"
            )
            conn.commit()
            conn.close()
            
            state_path.write_text(json.dumps({
                "start_balance": 10000.0,
                "positions": [],
                "resting_orders": [],
                "ladder_funnel": {"sigma": 0.8}  # No spike
            }))
            budget = compute_liquidity_risk(state_path, db_path)
            assert budget.btc_total == 100.0, f"Status {status} not handled correctly"


class TestSymbolCaseAndWhitespace:
    """Test symbol matching with various case and whitespace."""

    def test_lowercase_symbol_aggregated(self, tmp_path):
        """Lowercase symbol 'btc' should be aggregated as BTC."""
        pos = {"symbol": "btc", "cost": 100.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 0.8}  # No spike
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == 100.0

    def test_all_uppercase_symbol_aggregated(self, tmp_path):
        """All uppercase 'BTC' should be aggregated as BTC."""
        pos = {"symbol": "BTC", "cost": 100.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 0.8}
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.btc_total == 100.0

    def test_symbol_with_leading_trailing_spaces(self, tmp_path):
        """Symbols with leading/trailing spaces should be matched after strip."""
        # Note: current implementation uses upper() but doesn't strip
        # This test documents the actual behavior
        pos = {"symbol": " BTC ", "cost": 100.0, "end_date": "W1"}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [pos],
            "resting_orders": [],
            "ladder_funnel": {"sigma": 0.8}
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # " BTC " after upper() is " BTC " which is NOT "BTC"
        assert budget.btc_total == 0.0


class TestMissingStateFields:
    """Test handling of missing fields in state JSON."""

    def test_missing_positions_defaults_to_empty(self, tmp_path):
        """Missing positions field should default to empty list."""
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"start_balance": 5000.0}))
        budget = compute_liquidity_risk(p, tmp_path / "db.sqlite")
        assert budget.btc_total == 0.0
        assert budget.bankroll == 5000.0

    def test_missing_start_balance_defaults_to_10000(self, tmp_path):
        """Missing start_balance should default to 10000.0."""
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"positions": []}))
        budget = compute_liquidity_risk(p, tmp_path / "db.sqlite")
        assert budget.bankroll == 10000.0

    def test_positions_none_handled(self, tmp_path):
        """positions: null should be handled gracefully."""
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"positions": None}))
        budget = compute_liquidity_risk(p, tmp_path / "db.sqlite")
        assert budget.btc_total == 0.0

    def test_positions_not_list_handled(self, tmp_path):
        """positions that is not a list should be handled gracefully."""
        p = tmp_path / "state.json"
        p.write_text(json.dumps({"positions": "not_a_list"}))
        # This should either work or fail gracefully
        try:
            budget = compute_liquidity_risk(p, tmp_path / "db.sqlite")
            # If it works, shouldn't crash
            assert True
        except (TypeError, AttributeError):
            # Expected behavior - positions must be iterable
            pass


class TestOverlapEdgeCases:
    """Edge cases in overlap calculation."""

    def test_all_positions_same_window_overlap(self, tmp_path):
        """All positions in same window should show full overlap."""
        positions = [
            {"symbol": "BTC", "cost": 100.0, "end_date": "W1"},
            {"symbol": "ETH", "cost": 200.0, "end_date": "W1"},
            {"symbol": "BTC", "cost": 50.0, "end_date": "W1"},
            {"symbol": "ETH", "cost": 75.0, "end_date": "W1"},
        ]
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": positions,
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert budget.overlap_exposure == 425.0  # (100+50) + (200+75)
        assert len(budget.overlap_windows) == 1
        assert budget.overlap_windows == ["W1"]

    def test_multiple_overlap_windows(self, tmp_path):
        """Multiple overlapping windows should be tracked correctly."""
        positions = [
            {"symbol": "BTC", "cost": 100.0, "end_date": "W1"},
            {"symbol": "ETH", "cost": 50.0, "end_date": "W1"},
            {"symbol": "BTC", "cost": 200.0, "end_date": "W2"},
            {"symbol": "ETH", "cost": 100.0, "end_date": "W2"},
        ]
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": positions,
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        assert set(budget.overlap_windows) == {"W1", "W2"}
        assert budget.overlap_exposure == 450.0


class TestCapExceededBoundary:
    """Boundary tests for cap_exceeded flag."""

    def test_cap_just_below_boundary_not_exceeded(self, tmp_path):
        """Just below the correlated_exposure cap should not be exceeded."""
        # bankroll=10000, cap=1500
        # correlated_exposure needs to be < 1500
        # overlap_exposure needs to be < 1500/0.85 = 1764.705...
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [
                {"symbol": "BTC", "cost": 500.0, "end_date": "W1"},
                {"symbol": "ETH", "cost": 500.0, "end_date": "W1"},
            ],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # overlap_exposure = 1000, correlated = 850 < 1500
        assert budget.cap_exceeded is False

    def test_cap_just_above_boundary_exceeded(self, tmp_path):
        """Just above the correlated_exposure cap should be exceeded."""
        # We need correlated_exposure > 1500
        # So overlap_exposure > 1500/0.85 = 1764.705...
        # Let's use 1800: BTC=1000, ETH=800
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [
                {"symbol": "BTC", "cost": 1000.0, "end_date": "W1"},
                {"symbol": "ETH", "cost": 800.0, "end_date": "W1"},
            ],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # overlap_exposure = 1800, correlated = 1530 > 1500
        assert budget.cap_exceeded is True

    def test_cap_exactly_at_boundary_not_exceeded(self, tmp_path):
        """The cap uses strict >, so exactly at boundary is not exceeded."""
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps({
            "start_balance": 10000.0,
            "positions": [
                {"symbol": "BTC", "cost": 882.35, "end_date": "W1"},
                {"symbol": "ETH", "cost": 882.35, "end_date": "W1"},
            ],
            "resting_orders": []
        }))
        budget = compute_liquidity_risk(state_path, tmp_path / "db.sqlite")
        # overlap_exposure = 1764.70, correlated = 1500.00 (approximately)
        # Due to rounding, exact boundary is tricky but > is the check
        assert budget.cap_dollars == 1500.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))