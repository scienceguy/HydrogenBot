#!/usr/bin/env python3
"""GAP57-07: Unit tests for tools/sigma_leaderboard_audit.py.

Tests cover:
  * audit: valid leaderboard + tracker, malformed JSONL, missing fields,
    suspicious passed rows, tracker close_allowed mismatch, missing files
  * REQUIRED_FIELDS: all 12 required fields
  * main: CLI entry point with --json flag
  * pure fixtures, no live network/keys/services

DRY-only, ASCII, compile-clean.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest


# =====================================================================
# Test fixtures and helpers
# =====================================================================

VALID_ROW = {
    "timestamp": "2024-01-01T00:00:00Z",
    "exp_id": "exp_001",
    "venue": "kalshi",
    "strategy_name": "test_strat",
    "params": {"param1": 1},
    "oos_trades": 200,
    "oos_net_ev": 1.5,
    "oos_net_pnl": 100.0,
    "simulated_terminal_equity": 10000.0,
    "max_drawdown_pct": 5.0,
    "calmar_ratio": 2.0,
    "passed_stress_test": True,
    "outcome_source": "settlement_recorded",
}


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _write_tracker(path: Path, data: dict) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f)


def _make_audit_module(lb_path: Path, tr_path: Path):
    """Create a fresh audit module instance with patched environment variables."""
    import importlib.util
    
    TOOL_PATH = Path("/opt/HydrogenBot/tools/sigma_leaderboard_audit.py")
    
    # Set environment variables BEFORE loading module
    old_lb = os.environ.get("SIGMA_LEADERBOARD_PATH")
    old_tr = os.environ.get("SIGMA_TRACKER_PATH")
    os.environ["SIGMA_LEADERBOARD_PATH"] = str(lb_path)
    os.environ["SIGMA_TRACKER_PATH"] = str(tr_path)
    
    try:
        spec = importlib.util.spec_from_file_location("sigma_leaderboard_audit_test", str(TOOL_PATH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        # Restore environment
        if old_lb is not None:
            os.environ["SIGMA_LEADERBOARD_PATH"] = old_lb
        else:
            os.environ.pop("SIGMA_LEADERBOARD_PATH", None)
        if old_tr is not None:
            os.environ["SIGMA_TRACKER_PATH"] = old_tr
        else:
            os.environ.pop("SIGMA_TRACKER_PATH", None)


# =====================================================================
# Module constants tests
# =====================================================================

class TestConstants:
    """Module-level constants."""

    def test_required_fields(self):
        """REQUIRED_FIELDS has 12 fields."""
        import importlib.util
        TOOL_PATH = Path("/opt/HydrogenBot/tools/sigma_leaderboard_audit.py")
        spec = importlib.util.spec_from_file_location("sigma_leaderboard_audit_check", str(TOOL_PATH))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        
        assert len(mod.REQUIRED_FIELDS) == 12
        assert "timestamp" in mod.REQUIRED_FIELDS
        assert "exp_id" in mod.REQUIRED_FIELDS
        assert "venue" in mod.REQUIRED_FIELDS
        assert "strategy_name" in mod.REQUIRED_FIELDS
        assert "params" in mod.REQUIRED_FIELDS
        assert "oos_trades" in mod.REQUIRED_FIELDS
        assert "oos_net_ev" in mod.REQUIRED_FIELDS
        assert "oos_net_pnl" in mod.REQUIRED_FIELDS
        assert "simulated_terminal_equity" in mod.REQUIRED_FIELDS
        assert "max_drawdown_pct" in mod.REQUIRED_FIELDS
        assert "calmar_ratio" in mod.REQUIRED_FIELDS
        assert "passed_stress_test" in mod.REQUIRED_FIELDS


# =====================================================================
# audit() tests
# =====================================================================

class TestAudit:
    """audit: valid leaderboard + tracker, malformed JSONL, missing fields."""

    def test_audit_empty(self, tmp_path):
        """Empty/missing leaderboard + tracker returns ok with zeros."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is True
        assert result["leaderboard_rows"] == 0
        assert result["malformed_lines"] == 0
        assert result["passed_stress_rows"] == 0
        assert result["suspicious_passed_rows"] == 0
        assert result["errors"] == []
        assert result["tracker_issues"] == []

    def test_audit_valid_leaderboard(self, tmp_path):
        """Valid leaderboard rows pass audit."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        rows = [
            {**VALID_ROW, "exp_id": "e1", "venue": "kalshi"},
            {**VALID_ROW, "exp_id": "e2", "venue": "polymarket_us", "passed_stress_test": False, "oos_trades": 150, "oos_net_ev": 0.5},
        ]
        _write_jsonl(lb, rows)
        _write_tracker(tr, {"terminal_target_usd": 50.0, "venues": {
            "kalshi": {"live_verified_equity_usd": 60.0, "simulated_best_equity_usd": 70.0},
            "polymarket_us": {"live_verified_equity_usd": 55.0, "simulated_best_equity_usd": 65.0},
        }, "close_allowed": True})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["leaderboard_rows"] == 2
        assert result["passed_stress_rows"] == 1
        assert result["suspicious_passed_rows"] == 0
        assert result["errors"] == []
        assert result["tracker_issues"] == []
        assert result["ok"] is True

    def test_audit_malformed_json(self, tmp_path):
        """Malformed JSON lines counted."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        with lb.open("w") as f:
            f.write('{"exp_id": "e1"}\n')
            f.write('{bad json}\n')
            f.write('{"exp_id": "e2"}\n')
        _write_tracker(tr, {"terminal_target_usd": 0.0, "venues": {}})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["malformed_lines"] == 1
        assert result["leaderboard_rows"] == 2

    def test_audit_missing_fields(self, tmp_path):
        """Rows missing required fields generate errors."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        _write_jsonl(lb, [{"exp_id": "e1"}])
        _write_tracker(tr, {"terminal_target_usd": 0.0, "venues": {}})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["leaderboard_rows"] == 1
        assert any("missing" in e for e in result["errors"])

    def test_audit_suspicious_pass(self, tmp_path):
        """Row with passed_stress_test=true but low trades flagged suspicious."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        row = {**VALID_ROW, "oos_trades": 10, "oos_net_ev": 0.01}
        _write_jsonl(lb, [row])
        _write_tracker(tr, {"terminal_target_usd": 0.0, "venues": {}})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["passed_stress_rows"] == 1
        assert result["suspicious_passed_rows"] == 1
        assert result["ok"] is False
        assert any("passed_stress_test" in w for w in result["warnings"])

    def test_audit_tracker_missing(self, tmp_path):
        """Missing tracker file generates warning."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "missing_tracker.json"
        _write_jsonl(lb, [VALID_ROW])
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert any("tracker missing" in w for w in result["warnings"])

    def test_audit_tracker_close_allowed_mismatch(self, tmp_path):
        """close_allowed true but venues not at target flagged."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        _write_jsonl(lb, [VALID_ROW])
        _write_tracker(tr, {"terminal_target_usd": 50.0, "venues": {
            "kalshi": {"live_verified_equity_usd": 10.0, "simulated_best_equity_usd": 20.0},
            "polymarket_us": {"live_verified_equity_usd": 30.0, "simulated_best_equity_usd": 40.0},
        }, "close_allowed": True})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert any("close_allowed" in t for t in result["tracker_issues"])

    def test_audit_tracker_missing_venue(self, tmp_path):
        """Missing venue entries in tracker flagged."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        _write_jsonl(lb, [VALID_ROW])
        _write_tracker(tr, {"terminal_target_usd": 0.0, "venues": {}})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert any("missing kalshi/polymarket_us" in t for t in result["tracker_issues"])

    def test_audit_multiple_rows(self, tmp_path):
        """Multiple rows with mixed pass/fail."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        rows = [
            {**VALID_ROW, "exp_id": "e1", "oos_trades": 200, "oos_net_ev": 1.0},
            {**VALID_ROW, "exp_id": "e2", "oos_trades": 100, "oos_net_ev": 1.0, "passed_stress_test": True},
            {**VALID_ROW, "exp_id": "e3", "passed_stress_test": False},
        ]
        _write_jsonl(lb, rows)
        _write_tracker(tr, {})
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["leaderboard_rows"] == 3
        assert result["passed_stress_rows"] == 2
        assert result["suspicious_passed_rows"] == 1
        assert result["ok"] is False


# =====================================================================
# main() tests
# =====================================================================

class TestMain:
    """main: CLI entry point."""

    def test_main_returns_int(self, tmp_path, capsys):
        """main runs and returns exit code."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        _write_jsonl(lb, [VALID_ROW])
        _write_tracker(tr, {})
        sla = _make_audit_module(lb, tr)
        
        with patch.object(sys, "argv", ["sigma_leaderboard_audit.py", "--json"]):
            try:
                result = sla.main()
            except SystemExit as e:
                result = e.code
        assert result == 0
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["ok"] is True
        assert parsed["leaderboard_rows"] == 1

    def test_main_pretty_output(self, tmp_path, capsys):
        """Default output is pretty printed."""
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        _write_jsonl(lb, [VALID_ROW])
        _write_tracker(tr, {})
        sla = _make_audit_module(lb, tr)
        
        with patch.object(sys, "argv", ["sigma_leaderboard_audit.py"]):
            try:
                sla.main()
            except SystemExit:
                pass
        out = capsys.readouterr().out
        assert "Sigma leaderboard audit: ok=" in out
        assert "rows=1" in out


# =====================================================================
# Input robustness tests (xfail for real source gaps)
# =====================================================================

class TestAuditInputRobustness:
    """Genuine contract gaps, probe-verified before writing:
      * a valid-JSON but non-object leaderboard row (int/list) crashes audit()
        with TypeError/AttributeError instead of being surfaced as an error;
      * a passed row whose oos_trades/oos_net_ev is non-numeric crashes audit()
        with ValueError instead of surfacing an error line;
      * a tracker venue that is not a dict crashes audit() with AttributeError;
      * a non-numeric terminal_target_usd crashes audit() with ValueError;
      * oos_net_ev = NaN/Inf with passed_stress_test=true is accepted as a
        clean pass (ok=True, suspicious=0) instead of being rejected.

    No production fix is in scope for a test-only lane, so each is a strict
    xfail. Every fixture is otherwise clean, so silently ignoring the bad input
    would flip ok to True and the assertions would catch that too.
    """

    @staticmethod
    def _paths(tmp_path):
        lb = tmp_path / "lb.jsonl"
        tr = tmp_path / "tracker.json"
        return lb, tr

    @staticmethod
    def _good_row(**overrides):
        row = {"timestamp": "t", "exp_id": "e1", "venue": "kalshi",
               "strategy_name": "s", "params": {}, "oos_trades": 200,
               "oos_net_ev": 1.0, "oos_net_pnl": 1.0,
               "simulated_terminal_equity": 100.0, "max_drawdown_pct": 1.0,
               "calmar_ratio": 1.0, "passed_stress_test": True,
               "outcome_source": "settlement_recorded"}
        row.update(overrides)
        return json.dumps(row)

    @staticmethod
    def _clean_tracker(**overrides):
        tracker = {"terminal_target_usd": 0.0,
                   "venues": {"kalshi": {"live_verified_equity_usd": 50.0,
                                        "simulated_best_equity_usd": 60.0},
                              "polymarket_us": {"live_verified_equity_usd": 50.0,
                                                "simulated_best_equity_usd": 60.0}},
                   "close_allowed": True}
        tracker.update(overrides)
        return json.dumps(tracker)

    def test_audit_empty_leaderboard_is_ok(self, tmp_path):
        """Empty leaderboard file is ok (not an error)."""
        lb, tr = self._paths(tmp_path)
        lb.write_text("")
        tr.write_text(self._clean_tracker())
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is True
        assert result["leaderboard_rows"] == 0

    @pytest.mark.xfail(strict=True, reason="a valid-JSON non-object leaderboard row crashes audit() with TypeError/AttributeError instead of being surfaced as an error")
    def test_audit_non_object_json_list_row_is_surfaced_not_crashing(self, tmp_path):
        lb, tr = self._paths(tmp_path)
        lb.write_text(self._good_row() + "\n[1, 2]\n")
        tr.write_text(self._clean_tracker())
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is False

    @pytest.mark.parametrize("field,value", [("oos_trades", "abc"),
                                            ("oos_net_ev", "abc")])
    @pytest.mark.xfail(strict=True, reason="a passed row with non-numeric oos_trades/oos_net_ev crashes audit() with ValueError instead of surfacing an error")
    def test_audit_passed_row_non_numeric_metric_is_surfaced_not_crashing(self, tmp_path, field, value):
        """A passed row with a non-numeric metric must be surfaced as an error."""
        lb, tr = self._paths(tmp_path)
        lb.write_text(self._good_row(**{field: value}) + "\n")
        tr.write_text(self._clean_tracker())
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is False

    @pytest.mark.xfail(strict=True, reason="a non-dict tracker venue crashes audit() with AttributeError instead of surfacing a tracker issue")
    def test_audit_tracker_non_dict_venue_is_surfaced_not_crashing(self, tmp_path):
        """A tracker venue that is not an object must be surfaced, not crash."""
        lb, tr = self._paths(tmp_path)
        lb.write_text("")
        tr.write_text(json.dumps({
            "terminal_target_usd": 0.0,
            "venues": {"kalshi": "not-a-dict",
                       "polymarket_us": {"live_verified_equity_usd": 50.0,
                                         "simulated_best_equity_usd": 60.0}},
            "close_allowed": True,
        }))
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is False

    @pytest.mark.xfail(strict=True, reason="a non-numeric terminal_target_usd crashes audit() with ValueError instead of surfacing a tracker issue")
    def test_audit_tracker_non_numeric_target_is_surfaced_not_crashing(self, tmp_path):
        """A non-numeric terminal_target_usd must be surfaced, not crash."""
        lb, tr = self._paths(tmp_path)
        lb.write_text(self._good_row())
        tr.write_text(self._clean_tracker(terminal_target_usd="abc"))
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is False

    @pytest.mark.parametrize("value", [float("nan"), float("inf")])
    @pytest.mark.xfail(strict=True, reason="oos_net_ev NaN/Inf on a passed row is accepted as a clean pass (ok=True) instead of being rejected")
    def test_audit_non_finite_ev_pass_is_not_skill(self, tmp_path, value):
        """NaN/Inf oos_net_ev on a passed row must not count as a clean pass."""
        lb, tr = self._paths(tmp_path)
        lb.write_text(self._good_row(oos_net_ev=value))
        tr.write_text(self._clean_tracker())
        sla = _make_audit_module(lb, tr)
        result = sla.audit()
        assert result["ok"] is False
        assert result["suspicious_passed_rows"] > 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])