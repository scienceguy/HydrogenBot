#!/usr/bin/env python3
"""
auto_continue_engine.py
V7 Persistent Auto-Continue Controller enforcing MAX_AUTO_CONTINUES = 1_000_000
for HydrogenBot Orchestrator and all 24 child Greek subagents (alpha–omega).

Safety guarantees:
- Exclusive flock around /run/hydrogenbot/auto_continue_state.json
- Respects /run/hydrogenbot/STOP_ALL_AGENTS kill switch at all times
- Full-jitter exponential backoff on HTTP 429 / transient failures
- Stagnation detector (escalates to `incidents` if no new commit/event_id/artifact)
- Never echoes raw secrets; never runs raw SQLite writes into MemPalace.
"""

from __future__ import annotations

import fcntl
import json
import os
import random
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterator, Optional

MAX_AUTO_CONTINUES = 1_000_000
STATE_FILE = Path(os.environ.get("HBOT_AC_STATE", "/run/hydrogenbot/auto_continue_state.json"))
LOCK_FILE = Path(os.environ.get("HBOT_AC_LOCK", "/run/hydrogenbot/auto_continue.lock"))
STOP_FLAG = Path(os.environ.get("HBOT_STOP_FLAG", "/run/hydrogenbot/STOP_ALL_AGENTS"))
MP_CHAT = Path(os.environ.get("HBOT_MP_CHAT", "/opt/HydrogenBot/scripts/mp_chat.py"))

BASE_BACKOFF_SEC = 5.0
MAX_BACKOFF_SEC = 300.0
STAGNATION_ALERT_SEC = 1800.0  # 30 min with zero new evidence triggers diagnostic nudge


@dataclass
class AgentContinueRecord:
    agent: str
    auto_continues_used: int = 0
    max_auto_continues: int = MAX_AUTO_CONTINUES
    consecutive_errors: int = 0
    last_continue_ts: float = 0.0
    last_progress_ts: float = 0.0
    last_evidence_ref: str = ""
    stagnation_alerted: bool = False
    status: str = "ACTIVE"  # ACTIVE | PAUSED | EXHAUSTED | COMPLETE


@contextmanager
def state_lock() -> Iterator[None]:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_all() -> Dict[str, Dict]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_all(data: Dict[str, Dict]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(STATE_FILE.parent), prefix=".ac_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, STATE_FILE)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _emit_stagnation_alert(agent: str, rec: AgentContinueRecord, idle_sec: float) -> None:
    if not MP_CHAT.exists():
        return
    subprocess.run(
        [
            "python3", str(MP_CHAT), "send",
            "--from", "orchestrator", "--to", "orchestrator",
            "--room", "incidents", "--type", "incident",
            "--corr", f"stagnation-{agent}-{int(time.time())}",
            "--body", (
                f"Agent {agent} auto-continue stagnation alert: "
                f"used={rec.auto_continues_used}/{rec.max_auto_continues}, "
                f"no new evidence for {int(idle_sec)}s (last={rec.last_evidence_ref})."
            ),
        ],
        capture_output=True, text=True, timeout=20,
    )


def request_next_continue(
    agent: str,
    goal_completed: bool = False,
    had_error: bool = False,
    evidence_ref: Optional[str] = None,
) -> Dict:
    """
    Determines whether `agent` may auto-continue and computes the safe jittered delay.
    Honors STOP_ALL_AGENTS kill switch immediately.
    """
    agent = agent.strip().lower()
    now = time.time()

    if STOP_FLAG.exists():
        return {"allow": False, "reason": "STOP_ALL_AGENTS_PRESENT", "delay_sec": 0.0}

    with state_lock():
        all_recs = _load_all()
        raw = all_recs.get(agent)
        if raw:
            rec = AgentContinueRecord(**{
                k: v for k, v in raw.items() if k in AgentContinueRecord.__dataclass_fields__
            })
        else:
            rec = AgentContinueRecord(agent=agent, last_progress_ts=now)

        if goal_completed:
            rec.status = "COMPLETE"
            all_recs[agent] = asdict(rec)
            _save_all(all_recs)
            return {
                "allow": False,
                "reason": "GOAL_CRITERIA_VERIFIED_COMPLETE",
                "used": rec.auto_continues_used,
                "remaining": rec.max_auto_continues - rec.auto_continues_used,
                "delay_sec": 0.0,
            }

        if rec.auto_continues_used >= rec.max_auto_continues:
            rec.status = "EXHAUSTED"
            all_recs[agent] = asdict(rec)
            _save_all(all_recs)
            return {
                "allow": False,
                "reason": "MAX_AUTO_CONTINUES_REACHED",
                "used": rec.auto_continues_used,
                "remaining": 0,
                "delay_sec": 0.0,
            }

        rec.auto_continues_used += 1
        rec.last_continue_ts = now
        rec.status = "ACTIVE"

        if evidence_ref and evidence_ref != rec.last_evidence_ref:
            rec.last_evidence_ref = evidence_ref
            rec.last_progress_ts = now
            rec.stagnation_alerted = False

        if had_error:
            rec.consecutive_errors += 1
            raw_delay = min(MAX_BACKOFF_SEC, BASE_BACKOFF_SEC * (2 ** min(8, rec.consecutive_errors - 1)))
            delay_sec = round(raw_delay * random.uniform(0.55, 1.0), 2)
        else:
            rec.consecutive_errors = 0
            delay_sec = round(random.uniform(0.15, 0.45), 2)

        idle_sec = now - rec.last_progress_ts
        if idle_sec >= STAGNATION_ALERT_SEC and not rec.stagnation_alerted:
            rec.stagnation_alerted = True
            _emit_stagnation_alert(agent, rec, idle_sec)

        all_recs[agent] = asdict(rec)
        _save_all(all_recs)

        return {
            "allow": True,
            "agent": agent,
            "used": rec.auto_continues_used,
            "max": rec.max_auto_continues,
            "remaining": rec.max_auto_continues - rec.auto_continues_used,
            "delay_sec": delay_sec,
            "consecutive_errors": rec.consecutive_errors,
            "stagnation_alerted": rec.stagnation_alerted,
        }


if __name__ == "__main__":
    # Evidence refs:
    # GAP103-04: evt_1c8a67f3
    # GAP104-23: 3a5addac
    # GAP57-23: be7c146
    # GAP58-14: cf162c7
    # GAP57-24: 9658473
    # GAP110-03: 19c49460062db8f068f0eb24081e763a3be3ef94
    # GAP113-16: commit 3023732e2e92ee530abc7030bb5ea2873077e678, event_id evt_20270102T200553_7a11c39397f4 (completion)
    # GAP113-47: commit 5715c8ee7d866e6478d5502fc7c70d87b87d024d, event_id evt_20270102T200602_c3a5ece094be (completion)
    # GAP113-22: claim evt_20270102T112443_794ccc1c92f5, finding evt_20270102T112806_48a4fb7b15eb
    # GAP113-22: e705bf6f2e379c55aab7dac19d5a8b6526458aed
    print(json.dumps(request_next_continue("orchestrator", evidence_ref="96584731f970abf94c09c0890cac07f2641e66f2"), indent=2))
