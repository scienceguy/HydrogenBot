#!/usr/bin/env python3
"""GAP57-07: Unit tests for tools/sigma_leaderboard_audit.py.

Tests cover:
  * audit: valid leaderboard + tracker, malformed JSONL, missing fields,
    suspicious passed rows, tracker close_allowed mismatch, missing files
  * REQUIRED_FIELDS: all 14 required fields
  * main: CLI entry point with --json flag
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import sigma_leaderboard_audit as sla  # noqa: E402


# --- Test class: module constants -----------------------------------------

class TestConstants:
    """Module-level constants."""

    def test_required_fields(self):
        """REQUIRED_FIELDS has 12 fields."""
        assert len(sla.REQUIRED_FIELDS) == 12
        assert "timestamp" in sla.REQUIRED_FIELDS
        assert "exp_id" in sla.REQUIRED_FIELDS
        assert "venue" in sla.REQUIRED_FIELDS
        assert "strategy_name" in sla.REQUIRED_FIELDS
        assert "params" in sla.REQUIRED_FIELDS
        assert "oos_trades" in sla.REQUIRED_FIELDS
        assert "oos_net_ev" in sla.REQUIRED_FIELDS
        assert "oos_net_pnl" in sla.REQUIRED_FIELDS
        assert "simulated_terminal_equity" in sla.REQUIRED_FIELDS
        assert "max_drawdown_pct" in sla.REQUIRED_FIELDS
        assert "calmar_ratio" in sla.REQUIRED_FIELDS
        assert "passed_stress_test" in sla.REQUIRED_FIELDS


# --- Test class: audit ----------------------------------------------------

class TestAudit:
    """audit: valid leaderboard + tracker, malformed JSONL, missing fields."""

    def test_audit_empty(self, monkeypatch, tmp_path):
        """Empty/missing leaderboard + tracker returns ok with zeros."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert result["ok"] is True
        assert result["leaderboard_rows"] == 0
        assert result["malformed_lines"] == 0
        assert result["passed_stress_rows"] == 0
        assert result["suspicious_passed_rows"] == 0
        assert result["errors"] == []
        assert result["tracker_issues"] == []

    def test_audit_valid_leaderboard(self, monkeypatch, tmp_path):
        """Valid leaderboard rows pass audit."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        rows = [
            {"timestamp": "2027-01-01T00:00:00Z", "exp_id": "e1", "venue": "kalshi",
             "strategy_name": "s1", "params": {}, "oos_trades": 200,
             "oos_net_ev": 1.0, "oos_net_pnl": 10.0,
             "simulated_terminal_equity": 100.0, "max_drawdown_pct": 5.0,
             "calmar_ratio": 2.0, "passed_stress_test": True},
            {"timestamp": "2027-01-01T00:01:00Z", "exp_id": "e2", "venue": "polymarket_us",
             "strategy_name": "s2", "params": {}, "oos_trades": 150,
             "oos_net_ev": 0.5, "oos_net_pnl": 5.0,
             "simulated_terminal_equity": 50.0, "max_drawdown_pct": 3.0,
             "calmar_ratio": 1.5, "passed_stress_test": False},
        ]
        lb.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        tr.write_text(json.dumps({"terminal_target_usd": 50.0, "venues": {
            "kalshi": {"live_verified_equity_usd": 60.0, "simulated_best_equity_usd": 70.0},
            "polymarket_us": {"live_verified_equity_usd": 55.0, "simulated_best_equity_usd": 65.0},
        }, "close_allowed": True}))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert result["leaderboard_rows"] == 2
        assert result["passed_stress_rows"] == 1
        assert result["suspicious_passed_rows"] == 0
        assert result["errors"] == []
        assert result["tracker_issues"] == []
        assert result["ok"] is True

    def test_audit_malformed_json(self, monkeypatch, tmp_path):
        """Malformed JSON lines counted."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        lb.write_text('{"exp_id": "e1"}\n{bad json}\n{"exp_id": "e2"}\n')
        tr.write_text(json.dumps({"terminal_target_usd": 0.0, "venues": {}}))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert result["malformed_lines"] == 1
        assert result["leaderboard_rows"] == 2

    def test_audit_missing_fields(self, monkeypatch, tmp_path):
        """Rows missing required fields generate errors."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        lb.write_text('{"exp_id": "e1"}\n')
        tr.write_text(json.dumps({"terminal_target_usd": 0.0, "venues": {}}))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert result["leaderboard_rows"] == 1
        assert any("missing" in e for e in result["errors"])

    def test_audit_suspicious_pass(self, monkeypatch, tmp_path):
        """Row with passed_stress_test=true but low trades flagged suspicious."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        lb.write_text(json.dumps({
            "timestamp": "2027-01-01T00:00:00Z", "exp_id": "e1", "venue": "kalshi",
            "strategy_name": "s1", "params": {}, "oos_trades": 10,
            "oos_net_ev": 0.01, "oos_net_pnl": 1.0,
            "simulated_terminal_equity": 10.0, "max_drawdown_pct": 1.0,
            "calmar_ratio": 1.0, "passed_stress_test": True,
            "outcome_source": "settlement_recorded",
        }) + "\n")
        tr.write_text(json.dumps({"terminal_target_usd": 0.0, "venues": {}}))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert result["suspicious_passed_rows"] == 1
        assert result["ok"] is False
        assert any("passed_stress_test" in w for w in result["warnings"])

    def test_audit_tracker_missing(self, monkeypatch, tmp_path):
        """Missing tracker file generates warning."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "missing_tracker.json"
        lb.write_text('{"exp_id": "e1"}\n')
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert any("tracker missing" in w for w in result["warnings"])

    def test_audit_tracker_close_allowed_mismatch(self, monkeypatch, tmp_path):
        """close_allowed true but venues not at target flagged."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        lb.write_text('{"exp_id": "e1"}\n')
        tr.write_text(json.dumps({
            "terminal_target_usd": 100.0,
            "venues": {
                "kalshi": {"live_verified_equity_usd": 50.0, "simulated_best_equity_usd": 60.0},
                "polymarket_us": {"live_verified_equity_usd": 55.0, "simulated_best_equity_usd": 65.0},
            },
            "close_allowed": True,
        }))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert any("close_allowed" in t for t in result["tracker_issues"])

    def test_audit_tracker_missing_venue(self, monkeypatch, tmp_path):
        """Missing venue entries in tracker flagged."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        lb.write_text('{"exp_id": "e1"}\n')
        tr.write_text(json.dumps({
            "terminal_target_usd": 0.0,
            "venues": {"kalshi": {"live_verified_equity_usd": 1.0, "simulated_best_equity_usd": 2.0}},
        }))
        monkeypatch.setattr(sla, "LB_PATH", lb)
        monkeypatch.setattr(sla, "TRACKER_PATH", tr)
        result = sla.audit()
        assert any("missing" in t.lower() for t in result["tracker_issues"])


# --- Test class: main -----------------------------------------------------

class TestMain:
    """main: CLI entry point."""

    def test_main_returns_int(self, monkeypatch, capsys):
        """main runs and returns exit code."""
        monkeypatch.setattr(sla, "audit", lambda: {
            "ok": True, "leaderboard_rows": 0, "passed_stress_rows": 0,
            "suspicious_passed_rows": 0, "venues": {}, "errors": [],
            "warnings": [], "tracker_issues": [],
        })
        monkeypatch.setattr(sys, "argv", ["sigma_leaderboard_audit.py", "--json"])
        try:
            result = sla.main()
        except SystemExit as e:
            assert e.code == 0
        else:
            assert result == 0

        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["ok"] is True