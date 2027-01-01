#!/usr/bin/env python3
"""
backlog_refill_watcher.py
Tails global_vps_logstream.jsonl for BACKLOG_REFILL_NEEDED events and
automatically triggers HydrogenBot Orchestrator (with cooldown & deduplication)
to decompose and enqueue new non-overlapping tasks for the 24 Greek slots.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
SCHEDULER_SCRIPT = Path(os.environ.get("HBOT_SCHEDULER_SCRIPT", BASE_DIR / "greek_slot_scheduler.py"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:49374").rstrip("/")
ORCH_SID_FILE = Path("/run/hydrogenbot/orchestrator_session_id")
ORCHESTRATOR_SESSION = os.environ.get("HBOT_ORCHESTRATOR_SESSION", "ses_d4f23dba9ffemF3CHza2E4C7dM")
REFILL_COOLDOWN_SEC = float(os.environ.get("HBOT_REFILL_COOLDOWN_SEC", "45.0"))
REFILL_LOW_WATER = int(os.environ.get("HBOT_REFILL_LOW_WATER", "12"))
REFILL_LONG_RETRY_SEC = float(os.environ.get("HBOT_REFILL_LONG_RETRY_SEC", "900.0"))
REFILL_DROP_DELTA = int(os.environ.get("HBOT_REFILL_DROP_DELTA", "4"))
POLL_SEC = 1.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [backlog-watcher] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("backlog_refill_watcher")


def _auth_header() -> str:
    for p in (Path("/home/ubuntu/.local/state/opencode/service.json"),
              Path("/home/ubuntu/.config/opencode/service.json")):
        try:
            pw = json.loads(p.read_text()).get("password")
            if pw:
                return "Basic " + base64.b64encode(f"opencode:{pw}".encode()).decode()
        except Exception:
            continue
    return ""


def _orchestrator_sid() -> str:
    try:
        if ORCH_SID_FILE.exists():
            sid = ORCH_SID_FILE.read_text(encoding="utf-8").strip()
            if sid:
                return sid
    except OSError:
        pass
    return ORCHESTRATOR_SESSION


def trigger_orchestrator_refill(ready_tasks: int, target_depth: int) -> None:
    deficit = max(target_depth - ready_tasks, 8)
    prompt = (
        f"[AUTO-REFILL TRIGGER | READY_TASKS={ready_tasks}/{target_depth} | DEFICIT={deficit}]\n"
        f"The 24-slot Greek agent backlog is below saturation depth. Immediately inspect active project "
        f"milestones, open GitHub issues/PRs, test coverage gaps, and MemPalace action items, then enqueue "
        f"at least {deficit} new non-overlapping, path-isolated tasks into `{BACKLOG_FILE}` using:\n"
        f"`python3 {SCHEDULER_SCRIPT} enqueue --task-id <ID> --title <TITLE> --prompt <PROMPT> "
        f"--preferred-agent <GREEK_AGENT> --paths <ISOLATED_PATHS>`\n"
        f"Ensure zero path overlap with currently RUNNING slots so all 24 agents continue without idling."
    )
    sid = _orchestrator_sid()
    body = json.dumps({"text": prompt}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    auth = _auth_header()
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(f"{OPENCODE_URL}/api/session/{sid}/prompt", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        log.info("Triggered orchestrator backlog refill (sid=%s ready=%d/%d, deficit=%d)", sid[:12], ready_tasks, target_depth, deficit)
    except Exception as exc:
        log.warning("Backlog refill trigger failed: %s", exc)


def watch() -> None:
    LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOGSTREAM_FILE.touch(exist_ok=True)
    last_trigger_ts = 0.0
    last_ready_at_trigger = None
    offset = LOGSTREAM_FILE.stat().st_size

    log.info("Watching %s for BACKLOG_REFILL_NEEDED events...", LOGSTREAM_FILE)
    while True:
        try:
            current_size = LOGSTREAM_FILE.stat().st_size
            if current_size < offset:
                offset = 0  # Handle logrotate truncation
            if current_size > offset:
                with LOGSTREAM_FILE.open("r", encoding="utf-8") as f:
                    f.seek(offset)
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            evt = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if evt.get("event") == "BACKLOG_REFILL_NEEDED" and int(evt.get("ready_tasks", 0)) < REFILL_LOW_WATER:
                            if int(evt.get("idle_slots", 1)) <= 0:
                                continue
                            ready = int(evt.get("ready_tasks", 0))
                            now = time.time()
                            since = now - last_trigger_ts
                            dropped = last_ready_at_trigger is None or ready <= (last_ready_at_trigger - REFILL_DROP_DELTA)
                            if since >= REFILL_COOLDOWN_SEC and (since >= REFILL_LONG_RETRY_SEC or dropped):
                                last_trigger_ts = now
                                last_ready_at_trigger = ready
                                trigger_orchestrator_refill(
                                    ready,
                                    int(evt.get("target_depth", 24)),
                                )
                    offset = f.tell()
        except Exception as exc:
            log.warning("Watcher loop error: %s", exc)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    watch()