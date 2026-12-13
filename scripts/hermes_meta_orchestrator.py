#!/usr/bin/env python3
"""
hermes_meta_orchestrator.py — Hermes Meta-Orchestrator session stub (Proposal V17).

Hermes is a meta-orchestration session that supervises the HydrogenBot trading
lanes (Kalshi dry trader, Polymarket US dry trader, recorders, schedulers).
It reads lane state from the local SQLite DB, the gate logs, and MemPalace,
and emits coordination signals (pause/resume/adjust) via the control inbox.

This is a read-only observation + advisory session: it does NOT place orders,
modify risk caps, or change config. All control signals go through the
existing `control` module / `send_command.py` path.

Non-money-path infrastructure: no live orders, no position changes, no
risk-cap relaxation.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

import config

log = logging.getLogger("hermes_meta_orchestrator")

# ── Paths ──────────────────────────────────────────────────────────────────
LOCAL_DB_PATH = Path(
    os.environ.get("SUPERBOT_LOCAL_DB_PATH", "~/.superbot/superbot.db")
).expanduser()
GATES_LOG_FILE = Path(
    os.environ.get("GATES_LOG_FILE", "/var/lib/hydrogenbot/logs/kalshi-gates.jsonl")
)
CONTROL_DB_PATH = Path(
    os.environ.get("SUPERBOT_CONTROL_DB_PATH", "~/.superbot/control.db")
).expanduser()
HEARTBEAT_INTERVAL = float(os.environ.get("HERMES_HEARTBEAT_INTERVAL", "60.0"))

# ── Lane state ─────────────────────────────────────────────────────────────
class LaneState:
    """Observed state of one trading lane."""
    def __init__(self, name: str):
        self.name = name
        self.orders_today = 0
        self.positions = 0
        self.realized_pnl = 0.0
        self.consecutive_no_tradeable = 0
        self.last_cycle_ts: Optional[float] = None
        self.risk_halted = False
        self.last_gate_decision: Optional[str] = None
        self.last_gate_reasons: list[str] = []


def read_lane_state(name: str) -> LaneState:
    """Read observed state for a lane from local DB and gate logs."""
    lane = LaneState(name)
    # Read from local DB if present
    if LOCAL_DB_PATH.exists():
        try:
            conn = sqlite3.connect(str(LOCAL_DB_PATH))
            cur = conn.cursor()
            # Try bot_state table (schema varies by lane)
            try:
                cur.execute(
                    "SELECT key, value FROM bot_state WHERE key IN "
                    "('orders_today','positions','realized_pnl',"
                    "'consecutive_no_tradeable','risk_halted')"
                )
                for key, value in cur.fetchall():
                    if key == "orders_today":
                        lane.orders_today = int(value or 0)
                    elif key == "positions":
                        lane.positions = int(value or 0)
                    elif key == "realized_pnl":
                        lane.realized_pnl = float(value or 0.0)
                    elif key == "consecutive_no_tradeable":
                        lane.consecutive_no_tradeable = int(value or 0)
                    elif key == "risk_halted":
                        lane.risk_halted = bool(value)
            except sqlite3.OperationalError:
                pass
            conn.close()
        except Exception as e:
            log.debug("Could not read lane state from DB: %s", e)

    # Read last gate decision from gate log
    if GATES_LOG_FILE.exists():
        try:
            lines = GATES_LOG_FILE.read_text(encoding="utf-8").splitlines()
            if lines:
                last = json.loads(lines[-1])
                lane.last_gate_decision = last.get("decision")
                lane.last_gate_reasons = last.get("reasons", [])
        except Exception as e:
            log.debug("Could not read gate log: %s", e)

    return lane


def assess_lane(lane: LaneState) -> str:
    """Return an advisory assessment string for a lane."""
    issues = []
    if lane.risk_halted:
        issues.append("risk-halted")
    if lane.consecutive_no_tradeable >= config.ZERO_TRADEABLE_ALERT_CYCLES:
        issues.append(f"{lane.consecutive_no_tradeable} consecutive no-tradeable cycles")
    if lane.last_gate_decision == "block" and lane.last_gate_reasons:
        issues.append(f"gate blocked: {lane.last_gate_reasons[0]}")
    if lane.orders_today == 0 and lane.consecutive_no_tradeable > 0:
        issues.append("no orders placed today")
    if not issues:
        return "healthy"
    return "; ".join(issues)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    )

    log.info("Hermes Meta-Orchestrator starting")
    log.info("Local DB: %s", LOCAL_DB_PATH)
    log.info("Gates log: %s", GATES_LOG_FILE)
    log.info("Control DB: %s", CONTROL_DB_PATH)

    # Observe lanes
    for lane_name in ("kalshi", "poly_us"):
        lane = read_lane_state(lane_name)
        assessment = assess_lane(lane)
        log.info(
            "Lane %s: orders_today=%d positions=%d realized_pnl=%.4f "
            "no_tradeable=%d risk_halted=%s — %s",
            lane.name, lane.orders_today, lane.positions, lane.realized_pnl,
            lane.consecutive_no_tradeable, lane.risk_halted, assessment,
        )

    log.info("Hermes Meta-Orchestrator cycle complete")


if __name__ == "__main__":
    main()
