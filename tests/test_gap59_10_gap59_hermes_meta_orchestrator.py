"""Tests for scripts/hermes_meta_orchestrator.py (GAP59-10).

Verifies hermes_meta_orchestrator: core logic, boundaries, malformed/empty input,
pure/mocked fixtures.
Target scope: scripts/hermes_meta_orchestrator.py.

Pure fixtures, no live network/keys/services.
"""
import json
import sys
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import hermes_meta_orchestrator as hmo


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _write_jsonl(path: Path, lines: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# LaneState tests
# ---------------------------------------------------------------------------

class TestLaneState:
    def test_default_state(self):
        lane = hmo.LaneState("kalshi")
        assert lane.name == "kalshi"
        assert lane.orders_today == 0
        assert lane.positions == 0
        assert lane.realized_pnl == 0.0
        assert lane.consecutive_no_tradeable == 0
        assert lane.last_cycle_ts is None
        assert lane.risk_halted is False
        assert lane.last_gate_decision is None
        assert lane.last_gate_reasons == []

    def test_state_attributes_mutable(self):
        lane = hmo.LaneState("poly_us")
        lane.orders_today = 5
        lane.risk_halted = True
        assert lane.orders_today == 5
        assert lane.risk_halted is True


# ---------------------------------------------------------------------------
# read_lane_state tests
# ---------------------------------------------------------------------------

class TestReadLaneState:
    def test_no_db_no_log_returns_defaults(self, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "nonexistent.log"
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.orders_today == 0
        assert lane.risk_halted is False
        assert lane.last_gate_decision is None

    def test_reads_db_bot_state(self, tmp_path):
        db = tmp_path / "bot.db"
        conn = sqlite3.connect(str(db))
        cur = conn.cursor()
        cur.execute("CREATE TABLE bot_state (key TEXT, value TEXT)")
        cur.execute("INSERT INTO bot_state VALUES ('orders_today', '42')")
        cur.execute("INSERT INTO bot_state VALUES ('positions', '3')")
        cur.execute("INSERT INTO bot_state VALUES ('realized_pnl', '12.50')")
        cur.execute("INSERT INTO bot_state VALUES ('consecutive_no_tradeable', '0')")
        cur.execute("INSERT INTO bot_state VALUES ('risk_halted', '')")  # empty string -> falsy
        conn.commit()
        conn.close()

        log = tmp_path / "nonexistent.log"
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.orders_today == 42
        assert lane.positions == 3
        assert lane.realized_pnl == 12.50
        assert lane.consecutive_no_tradeable == 0
        assert lane.risk_halted is False

    def test_reads_db_risk_halted_true(self, tmp_path):
        db = tmp_path / "bot.db"
        conn = sqlite3.connect(str(db))
        cur = conn.cursor()
        cur.execute("CREATE TABLE bot_state (key TEXT, value TEXT)")
        cur.execute("INSERT INTO bot_state VALUES ('risk_halted', '1')")
        conn.commit()
        conn.close()

        log = tmp_path / "nonexistent.log"
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.risk_halted is True

    def test_db_missing_table_ignored(self, tmp_path):
        db = tmp_path / "bot.db"
        conn = sqlite3.connect(str(db))
        cur = conn.cursor()
        cur.execute("CREATE TABLE other (key TEXT, value TEXT)")
        conn.commit()
        conn.close()

        log = tmp_path / "nonexistent.log"
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.orders_today == 0

    def test_reads_gate_log_last_line(self, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "gates.jsonl"
        _write_jsonl(log, [
            json.dumps({"decision": "pass", "reasons": ["ok"]}),
            json.dumps({"decision": "block", "reasons": ["spread too wide"]}),
        ])
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.last_gate_decision == "block"
        assert lane.last_gate_reasons == ["spread too wide"]

    def test_gate_log_malformed_last_line(self, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "gates.jsonl"
        log.write_text("not json at all\n")
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.last_gate_decision is None
        assert lane.last_gate_reasons == []

    def test_gate_log_empty(self, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "gates.jsonl"
        log.write_text("")
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log):
            lane = hmo.read_lane_state("kalshi")
        assert lane.last_gate_decision is None


# ---------------------------------------------------------------------------
# assess_lane tests
# ---------------------------------------------------------------------------

class TestAssessLane:
    def test_healthy(self):
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = False
        lane.consecutive_no_tradeable = 0
        lane.last_gate_decision = "pass"
        lane.last_gate_reasons = []
        lane.orders_today = 5
        assert hmo.assess_lane(lane) == "healthy"

    def test_risk_halted(self):
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = True
        assert hmo.assess_lane(lane) == "risk-halted"

    def test_consecutive_no_tradeable_at_threshold(self, monkeypatch):
        monkeypatch.setattr(hmo.config, "ZERO_TRADEABLE_ALERT_CYCLES", 3)
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = False
        lane.consecutive_no_tradeable = 3
        lane.last_gate_decision = "pass"
        lane.last_gate_reasons = []
        lane.orders_today = 5
        assessment = hmo.assess_lane(lane)
        assert "3 consecutive no-tradeable cycles" in assessment

    def test_gate_blocked(self):
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = False
        lane.consecutive_no_tradeable = 0
        lane.last_gate_decision = "block"
        lane.last_gate_reasons = ["insufficient cushion"]
        lane.orders_today = 5
        assert hmo.assess_lane(lane) == "gate blocked: insufficient cushion"

    def test_no_orders_with_no_tradeable(self):
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = False
        lane.consecutive_no_tradeable = 2
        lane.last_gate_decision = "pass"
        lane.last_gate_reasons = []
        lane.orders_today = 0
        assert hmo.assess_lane(lane) == "no orders placed today"

    def test_multiple_issues_joined(self, monkeypatch):
        monkeypatch.setattr(hmo.config, "ZERO_TRADEABLE_ALERT_CYCLES", 3)
        lane = hmo.LaneState("kalshi")
        lane.risk_halted = True
        lane.consecutive_no_tradeable = 3
        lane.last_gate_decision = "block"
        lane.last_gate_reasons = ["spread wide"]
        lane.orders_today = 0
        assessment = hmo.assess_lane(lane)
        assert "risk-halted" in assessment
        assert "3 consecutive no-tradeable cycles" in assessment
        assert "gate blocked: spread wide" in assessment
        assert "no orders placed today" in assessment


# ---------------------------------------------------------------------------
# main tests
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_runs_without_errors(self, monkeypatch, capsys, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "nonexistent.log"
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log), \
             patch.object(hmo.log, "info"):
            hmo.main()

    def test_main_observes_both_lanes(self, monkeypatch, tmp_path):
        db = tmp_path / "nonexistent.db"
        log = tmp_path / "nonexistent.log"
        observed = []
        with patch.object(hmo, "LOCAL_DB_PATH", db), \
             patch.object(hmo, "GATES_LOG_FILE", log), \
             patch.object(hmo, "read_lane_state", side_effect=lambda name: observed.append(name) or hmo.LaneState(name)), \
             patch.object(hmo.log, "info"):
            hmo.main()
        assert "kalshi" in observed
        assert "poly_us" in observed


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
