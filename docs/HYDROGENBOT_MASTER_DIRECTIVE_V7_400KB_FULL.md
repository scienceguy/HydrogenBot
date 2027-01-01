# HYDROGENBOT MASTER DIRECTIVE V7 — FULL 400KB+ CONSOLIDATED EDITION (`MAX_AUTO_CONTINUES = 1_000_000`)

> **Document Status:** Authoritative V7 Complete Consolidated Master Specification (read in chunks by Orchestrator/agents as needed; supersedes all prior drafts).
> **Effective Date:** 2026-12-31
> **Auto-Continue Ceiling:** **`MAX_AUTO_CONTINUES = 1_000_000`** (persistent, `flock`-guarded, `STOP_ALL_AGENTS` kill switch, stagnation alerts after 30 min without new evidence).
> **Swarm Topology:** **`MAX_ACTIVE_SLOTS = 24`** Greek child subagents (`alpha`–`omega`) nested directly inside the HydrogenBot Orchestrator's `parentID` on `http://127.0.0.1:4096` (`directory = "/opt/HydrogenBot"`).
> **Provider Topology:** **`kappa`** = permanent mono `copilot-cli` (Local Repo Steward); **`gamma`** = permanent mono `github-mcp` (Remote Repo Steward); **all other 22 Greek lanes + Orchestrator** = **OAK Tier-2 Failover Loop Chain**.
> **Universal MCP Rule:** **`mempalace_*: true` is ALWAYS enabled and visible for ALL 26 agents** (`alpha`–`omega`, `orchestrator`, `hermes`, **including `kappa` & `gamma`**).
> **Sigma Terminal Gate:** Continuous quick parallel backtesting across **ALL recorded TeraBox `.zst` depth tapes** (NEVER 31-minute slices!) until **`$10,000 → >= $3,250,000` net-positive PnL on BOTH Kalshi AND Polymarket US** independently. All approvals/verdicts routed to **HydrogenBot Orchestrator (NOT Hermes)**.

---

## Part I — V7 `MAX_AUTO_CONTINUES = 1_000_000` Controller (`auto_continue_engine.py`)

```python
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
    print(json.dumps(request_next_continue("orchestrator", evidence_ref="boot-check"), indent=2))
```

---

## Part II — Full TeraBox Depth-Tape Enumeration & Manifest Builder (`build_terabox_tape_manifest.py`)

No `limit=6` / `limit=8` caps. Enumerates **100%** of recorded `.zst` / `.tar.zst` archives for BOTH Kalshi and Polymarket US so D4–D9 never run against a 31-minute slice again.

```python
#!/usr/bin/env python3
"""
build_terabox_tape_manifest.py
Enumerates 100% of recorded .zst / .tar.zst depth-tape archives on TeraBox
(NO limit=6 / limit=8 caps!) via rclone lsjson --recursive or paginated PCS API,
parses UTC coverage windows, and writes an immutable tape_manifest.json used by
Sigma's D4–D9 dual-venue backtests (Kalshi + Polymarket US).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

MANIFEST_OUT = Path("/opt/HydrogenBot/tools/edge_search/tape_manifest.json")
RCLONE_REMOTE = os.getenv("TERABOX_RCLONE_REMOTE", "terabox:hydrogenbot-recorders").rstrip("/")
PCS_DIR = os.getenv("TERABOX_PCS_DIR", "/hydrogenbot-recorders").rstrip("/")
TERABOX_BDUSS = os.getenv("TERABOX_BDUSS", "")
TERABOX_NDUS = os.getenv("TERABOX_NDUS", "")

TS_REGEX = re.compile(r"(20\d{2})(\d{2})(\d{2})[T_]?(\d{2})(\d{2})(\d{2})")


def _infer_venue(path: str) -> str:
    low = path.lower()
    if "poly" in low:
        return "polymarket_us"
    if "kalshi" in low:
        return "kalshi"
    return "unknown"


def _infer_series(path: str) -> str:
    up = path.upper()
    for sym in ("KXBTCD", "KXETHD", "KXSOL", "KXXRP", "BTC", "ETH", "SOL", "XRP"):
        if sym in up:
            return sym
    return "UNKNOWN"


def _infer_utc_hint(path: str) -> str:
    m = TS_REGEX.search(path)
    if not m:
        return ""
    y, mo, d, h, mi, s = m.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{s}Z"


def enumerate_rclone_all() -> List[Dict[str, Any]]:
    res = subprocess.run(
        ["rclone", "lsjson", "--recursive", "--files-only", RCLONE_REMOTE],
        capture_output=True, text=True, check=True, timeout=180,
    )
    items = json.loads(res.stdout or "[]")
    out = []
    for e in items:
        rel = e.get("Path", "")
        if not rel.lower().endswith(".zst"):
            continue
        out.append({
            "remote_path": f"{RCLONE_REMOTE}/{rel}",
            "venue": _infer_venue(rel),
            "series": _infer_series(rel),
            "size_bytes": int(e.get("Size", 0)),
            "mod_time": e.get("ModTime", ""),
            "utc_hint": _infer_utc_hint(rel),
            "manifest_id": hashlib.sha256(f"{rel}|{e.get('Size', 0)}|{e.get('ModTime', '')}".encode()).hexdigest()[:16],
        })
    return out


def enumerate_pcs_paginated() -> List[Dict[str, Any]]:
    if not (TERABOX_BDUSS or TERABOX_NDUS):
        raise RuntimeError("Missing TERABOX_BDUSS / TERABOX_NDUS for PCS API enumeration.")
    cookies = []
    if TERABOX_BDUSS:
        cookies.append(f"BDUSS={TERABOX_BDUSS}")
    if TERABOX_NDUS:
        cookies.append(f"ndus={TERABOX_NDUS}")
    headers = {"Cookie": "; ".join(cookies), "User-Agent": "Mozilla/5.0"}

    stack = [PCS_DIR]
    out: List[Dict[str, Any]] = []
    while stack:
        cur_dir = stack.pop()
        page = 1
        while True:
            params = urllib.parse.urlencode({
                "method": "list",
                "app_id": "250528",
                "dir": cur_dir,
                "order": "time",
                "desc": "1",
                "num": "1000",
                "page": str(page),
            })
            url = f"https://terabox.com/rest/2.0/pcs/file?{params}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            rows = payload.get("list", [])
            if not rows:
                break
            for item in rows:
                p = item.get("path", "")
                if item.get("isdir", 0) == 1:
                    stack.append(p)
                elif p.lower().endswith(".zst"):
                    sz = int(item.get("size", 0))
                    mt = str(item.get("server_mtime", ""))
                    out.append({
                        "remote_path": p,
                        "venue": _infer_venue(p),
                        "series": _infer_series(p),
                        "size_bytes": sz,
                        "mod_time": mt,
                        "utc_hint": _infer_utc_hint(p),
                        "manifest_id": hashlib.sha256(f"{p}|{sz}|{mt}".encode()).hexdigest()[:16],
                    })
            if len(rows) < 1000:
                break
            page += 1
    return out


def build_manifest() -> Dict[str, Any]:
    use_rclone = subprocess.run(["rclone", "version"], capture_output=True).returncode == 0
    archives = enumerate_rclone_all() if use_rclone else enumerate_pcs_paginated()
    archives.sort(key=lambda a: (a["venue"], a["series"], a["utc_hint"] or a["mod_time"], a["remote_path"]))

    summary: Dict[str, Dict[str, Any]] = {}
    for venue in ("kalshi", "polymarket_us", "unknown"):
        subset = [a for a in archives if a["venue"] == venue]
        hints = sorted(a["utc_hint"] for a in subset if a["utc_hint"])
        summary[venue] = {
            "archive_count": len(subset),
            "total_gb": round(sum(a["size_bytes"] for a in subset) / (1024 ** 3), 4),
            "earliest_utc_hint": hints[0] if hints else None,
            "latest_utc_hint": hints[-1] if hints else None,
        }

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_mode": "rclone" if use_rclone else "pcs_api",
        "total_archives": len(archives),
        "summary_by_venue": summary,
        "archives": archives,
    }
    MANIFEST_OUT.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_OUT.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    m = build_manifest()
    print(json.dumps(m["summary_by_venue"], indent=2))
```

---

## Part III — Embedded Complete V6 OAK Tier-2 Failover Master Directive


# HYDROGENBOT MASTER DIRECTIVE v6 — OAK Tier-2 Failover Loop Chain, 24-Slot Zero-Bloat Swarm, Copilot CLI / GitHub MCP Mono-Stewards & Sigma Dual-Venue $3.25M Compounding Engine

> **Document Status:** Canonical Consolidated Master Specification (v6 — supersedes `hydrogenbot-sigma-master-directive.md`, `hydrogenbot-copilot-github-mcp-directive.md`, and all prior v3/v4 drafts where conflicts exist).
> **Effective Date:** 2026-12-30
> **Repository Scope:** Scoped write access strictly to `/opt/HydrogenBot/` and `/tmp/hb-worktrees/` (all other `/opt/` paths remain read-only).
> **Active Concurrency:** `MAX_ACTIVE_SLOTS = 24` (`alpha`–`omega`, single async batch of 24, persistent auto-compacted child subagent sessions attached to the HydrogenBot Orchestrator's `parentID` on `http://127.0.0.1:4096`).
> **Provider Topology:**
> - **`kappa` (PERMANENT MONO-PROVIDER):** Standalone `copilot-cli` only. Local Repository Steward. **Excluded from OAK Tier-2 Failover Loop.**
> - **`gamma` (PERMANENT MONO-PROVIDER):** Official `github-mcp` only. Remote Repository Steward. **Excluded from OAK Tier-2 Failover Loop.**
> - **All other 22 Greek subagents (`alpha`, `beta`, `delta`–`zeta`, `eta`–`iota`, `lambda`–`omega`) + Orchestrator:** **OAK Tier-2 Failover Loop Chain** across all wired providers with circuit breakers, token-bucket pacing, HTTP 429 jittered backoff, and automatic failover rotation.

---

## Table of Contents

1. [Executive Summary & Supersession Reconciliation](#1-executive-summary--supersession-reconciliation)
2. [Embedded `/goal` Commands (Verified Under 4,000 Characters)](#2-embedded-goal-commands-verified-under-4000-characters)
3. [Doctrine, Scope Override & Security Hygiene](#3-doctrine-scope-override--security-hygiene)
4. [OAK Tier-2 Failover Loop Chain Architecture & Complete Code](#4-oak-tier-2-failover-loop-chain-architecture--complete-code)
5. [24-Agent Provider Topology & Permanent Stewards (`kappa` & `gamma`)](#5-24-agent-provider-topology--permanent-stewards-kappa--gamma)
6. [OpenCode UI Visibility, `prompt_async` & Anti-Zombie Heartbeats](#6-opencode-ui-visibility-prompt_async--anti-zombie-heartbeats)
7. [Hardened Scheduler Locks, `paths_overlap()` & Zero-Bloat Linked Worktrees](#7-hardened-scheduler-locks-paths_overlap--zero-bloat-linked-worktrees)
8. [Consolidated v4/v6 Host Deployment Stack, Systemd Units & TUI Runbook](#8-consolidated-v4v5-host-deployment-stack-systemd-units--tui-runbook)
9. [Bidirectional GitHub Copilot MCP Bridge & `CloudYieldManager`](#9-bidirectional-github-copilot-mcp-bridge--cloudyieldmanager)
10. [Sigma Master Directive — Dual-Venue $10,000 → $3,250,000 Compounding Engine](#10-sigma-master-directive--dual-venue-10000--3250000-compounding-engine)
11. [Complete Sigma Code & Configuration Suite (Fixed & Hardened)](#11-complete-sigma-code--configuration-suite-fixed--hardened)
12. [Canonical MemPalace Logstream, Exact Read-Back & Knowledge Graph Schema](#12-canonical-mempalace-logstream-exact-read-back--knowledge-graph-schema)
13. [Trading, Calibration, Runtime Bug Fixes & Safety Locks](#13-trading-calibration-runtime-bug-fixes--safety-locks)
14. [Git, QA (`Chi` `flock` Lock), Hermes R332 Wake & Offline Qlib Governance](#14-git-qa-chi-flock-lock-hermes-r332-wake--offline-qlib-governance)
15. [Comprehensive Engineering Roadmap & Further Improvements (20 Upgrades)](#15-comprehensive-engineering-roadmap--further-improvements-20-upgrades)
16. [Tombstoned Strategies & Prohibited Actions](#16-tombstoned-strategies--prohibited-actions)
17. [End-to-End Deployment, Verification & Acceptance Checklist](#17-end-to-end-deployment-verification--acceptance-checklist)

---

## 1. Executive Summary & Supersession Reconciliation

Where earlier standalone directive drafts conflicted, **this v6 Master Directive is authoritative**:

| Conflict Area | Older Draft Value | Authoritative v6 Rule |
| :--- | :--- | :--- |
| Active slot cap | `MAX_ACTIVE_SLOTS = 4` (`hydrogenbot-copilot-github-mcp-directive.md`) | **`MAX_ACTIVE_SLOTS = 24`** (`alpha`–`omega`, single async batch of 24, persistent auto-compacted) |
| Worktree path | `/opt/superbot-worktrees/<greek>` | **`/tmp/hb-worktrees/<greek>`** linked worktrees (`lane/<greek>` branch, symlinks for shared dirs, `>= 2 GB` disk guard, 15-min reaper) |
| Provider routing | Dual-provider ad-hoc (`copilot-cli` / `github-mcp`) | **22 slots + Orchestrator on OAK Tier-2 Failover Loop Chain**; **`kappa` mono `copilot-cli`** & **`gamma` mono `github-mcp`** permanently excluded from OAK failover |
| Session hierarchy & UI visibility | Detached `parentID=None` top-level sessions | **Child subagent sessions attached to `parentID=<ORCHESTRATOR_SESSION_ID>`** under `/opt/HydrogenBot` on `http://127.0.0.1:4096` so ALL 24 appear live inside the Orchestrator's parent session |
| Dispatch transport | `opencode run --attach` CLI subprocesses | **Direct HTTP `POST http://127.0.0.1:4096/session/{id}/prompt_async`** with `150–400ms` jittered stagger |
| Heartbeats | Hand-rolled `agent_worker_loop.py` spawning `python3` every 30s | **Zero zombie subprocesses:** scheduler polls `GET /session` & `/session/{id}/status` directly; optional 1-byte mtime `.hb` touch + singleton `flock` |
| `paths_overlap()` | Hardcoded `return False` (broken!) | **Real normalized symlink-resolved prefix overlap check** + `flock` around `scheduler_state.json` & `task_backlog.json` |
| Sigma approvals | Escalate to `hermes` | **Escalate ALL approvals, money-path & security verdicts to `orchestrator` (NOT Hermes)** |
| Sigma exit gate | Single-venue / vague target | **Independent `$10,000 → ≥ $3,250,000` net-positive PnL on BOTH Kalshi AND Polymarket US** using ALL available data via continuous quick parallel backtests |
| `d6_cross_venue.py` expiry fallback | Match by asset only when `exp is None` (broken!) | **Skip & count `skipped_no_expiry`** (or match strictly by parsed close timestamp `<= 60s` with deterministic `sorted()` tie-break) |
| `sigma_ledger.py` newline | Unescaped raw newline inside string literal | **Fixed `"\n"` escape sequence** |
| Exposure snapshots vs. heartbeat | Confusion between 2s loop and 15m throttle | **NEVER alter either `2.0s` `shared_exposure.db` snapshot loop**; throttle ONLY `mempalace_bridge.py:heartbeat()` to `900s` |

---

## 2. Embedded `/goal` Commands (Verified Under 4,000 Characters)

### 2.1 HydrogenBot Orchestrator `/goal`
Register this pointer `/goal` inside the HydrogenBot Orchestrator session:

```text
/goal Execute HYDROGENBOT_MASTER_DIRECTIVE_V6_OAK_FAILOVER.md in full. 1) OAK TIER-2 FAILOVER LOOP: Wire all available providers (github-copilot/*, NVIDIA Kimi K3.1 Pro, GLM 5.3 Flash, Kilo Auto Free, OpenRouter Free, copilot-cli, github-mcp) into the OAK Tier-2 Failover Loop Chain (circuit breakers, 429 jittered exponential backoff, token-bucket pacing, health scoring, automatic rotation). Run ALL 22 standard Greek lanes + Orchestrator on OAK Tier-2 Failover. EXCLUDE kappa (permanent mono-provider copilot-cli, Local Repo Steward) and gamma (permanent mono-provider github-mcp, Remote Repo Steward) from OAK failover. 2) 24/24 SWARM & UI VISIBILITY: Maintain EXACTLY 24 actively working, unique, non-overlapping, persistent, auto-compacted child subagent sessions nested under the Orchestrator's parentID (Alpha-Omega, parentID=<ORCHESTRATOR_SID>, dir=/opt/HydrogenBot, titled "<Greek> [<n>/24] — <TASK_ID>") on http://127.0.0.1:4096 via direct HTTP prompt_async with 150-400ms stagger. Restore REAL paths_overlap(), guard scheduler_state.json with flock (/run/hydrogenbot/scheduler.lock), remove zombie 30s python3 heartbeat subprocess loops. Zero-idle rule: never sleep/poll on background jobs. 3) WORKTREES & HOST STACK: Zero-bloat linked worktrees at /tmp/hb-worktrees/<greek> (lane/<greek>, >=2GB free guard, 15m hb-worktree-reaper.timer). Keep zram-swap.service (4GB LZ4), greek-slot-scheduler.service (Type=notify, WatchdogSec=45s), 30s audit timer, backlog_refill_watcher.py, swarm_telemetry.py, and logrotate healthy. 4) SIGMA: Enforce Sigma's dual-venue $10,000->=$3,250,000 goal on BOTH Kalshi AND Polymarket US (quick parallel cached sweeps, fix D4 books=0 & SELL-side failures, skip exp=None in d6_cross_venue.py, build D6-D9 Kelly/BOCPD/conformal/stress harness, preserve tools/edge_search/ + SHA-256 tape manifests, >=2 fresh web searches/turn implemented & saved to MemPalace). YOU (Orchestrator) handle ALL approvals/verdicts for Sigma (NOT Hermes). 5) SAFETY & MEMPALACE: DRY_RUN=true, both CONFIRM_LIVE=false, zero live orders, protect G7 Kalshi dry soak (PID 3469007, ends 2026-12-30 20:17:37Z), PLATT_CALIBRATION_ENABLED=False until leakage-free n>=100 beats raw Brier 0.2143 (math.isfinite pre-clamp), NEVER alter either 2.0s shared_exposure.db snapshot loop (throttle ONLY mempalace_bridge.py:heartbeat() to 900s), path-only secrets (/var/lib/hydrogenbot/secrets/, chmod 600), all 24 subagents share the pytest flock turn lock, explicit-path git staging, git push origin HEAD:main + ls-remote equality, offline Qlib venv (>=5435523), MemPalace CLI append + exact grep -F "<exact_event_id>" read-back, >=2 fresh end-of-turn web searches, and honor all tombstones.
```

### 2.2 Sigma Child `/goal`
Deliver this pointer `/goal` directly into Sigma's persistent top-level session (`corr: hb-edge-search-20261230`, `lane3`):

```text
/goal Execute Section 10-11 of HYDROGENBOT_MASTER_DIRECTIVE_V6_OAK_FAILOVER.md (corr hb-edge-search-20261230) on the OAK Tier-2 Failover Loop Chain until BOTH Kalshi AND Polymarket US independently reach >= $3,250,000 from $10,000 net-positive PnL using ALL available data (Terabox .zst streamed zero-bloat + local Kalshi & Polymarket US tapes) with zero lookahead leakage. 1) NEVER STOP / ZERO-IDLE: Never report done, pause, or stop until BOTH venues hit >= $3.25M verified OOS. Overcome blockers autonomously. Never sleep/poll on background jobs—build ahead immediately. 2) QUICK PARALLEL & D4/D5/D6 FIXES: Fix D4 books=0 & 100% SELL-side failure before scaling D5 (PID 381237). In d6_cross_venue.py NEVER match by asset only when exp is None (skip skipped_no_expiry or match close_ts<=60s deterministically with sorted()). Stream .zst via rclone/PCS API (512MB /tmp/sigma-scratch/zst_cache cap), vectorize NumPy/Parquet caches, preserve ALL tools/edge_search/*.py + SHA-256 tape_manifest.json. 3) IMPLEMENT D6-D9: Binary fractional Kelly f=(p-P)/(1-P) (53.5% taker BE at 50c, 3pp haircut, 0.125x/0.25x/0.50x, caps 2-5%/10%, n>=100 gate), adaptive-threshold BOCPD/CUSUM/EWMA vol-regime detector, regime-aware conformal calibration (p_low ablation), purged/embargoed 60/20/20 stress harness (0.10-0.50 fill sweep, fee shocks, 50/250/1000ms latency, 1000+ bootstrap CIs, Deflated Sharpe). 18 pooled regimes only. 4) APPROVALS, MEMPALACE & RESEARCH: Route ALL approvals/verdicts to HydrogenBot Orchestrator (NOT Hermes). Execute >=2 fresh web searches every turn implemented directly in code. CLI append ONLY (--from-agent sigma --to-agent orchestrator) + exact grep -F "<exact_event_id>" read-back. Full KG edges. Honor DRY_RUN=true, zero live orders, G7 soak PID 3469007, 2.0s snapshot loops, no raw secrets, and all tombstones.
```

---

## 3. Doctrine, Scope Override & Security Hygiene

### 3.1 Authorized Rule Modifications
Effective immediately for the HydrogenBot Orchestrator and all 24 Greek subagents (`alpha`–`omega`):
- **REPLACED:** `"Never touch: /opt/"` → **Scoped strictly to `/opt/HydrogenBot/` and `/tmp/hb-worktrees/`** (all other `/opt/` paths remain read-only).
- **LIFTED:** `"No repo edits (no edits to /opt/HydrogenBot/)"`.

### 3.2 Zero-Secret & Credential Hygiene
- **Authorized Path-Only Access:** Secrets may be read, wired, or rotated strictly via path-only references (`/var/lib/hydrogenbot/secrets/`, `chmod 600`, systemd `EnvironmentFile=-/etc/hydrogenbot/hydrogenbot.env`, `{env:VAR_NAME}`, or host keyrings `gh` / `copilot`).
- **Absolute Ban:** Never echo, print, log, commit, store in MemPalace, or paste plaintext tokens (`BW_SESSION`, `GH_TOKEN`, `GITHUB_TOKEN`, `TERABOX_BDUSS`, `TERABOX_NDUS`, provider API keys, or `.env` contents) into chat, PR comments, MCP configs, or `logstream.jsonl`.
- **Pre-Commit Secret Scan Gate:** `kappa` (Local Repo Steward) runs a regex/entropy secret check on every staged diff prior to committing.

---

## 4. OAK Tier-2 Failover Loop Chain Architecture & Complete Code

### 4.1 Why OAK Tier-2 Failover Exists
Earlier telemetry showed provider storms (`HTTP 429: Too Many Requests — Attempt 4 - retrying in 1s`) hitting OpenCode while `swarm_telemetry.py` logged `429_backoffs=0`, stalling all 24 slots in lockstep. The **OAK Tier-2 Failover Loop Chain** eliminates single-provider stalls by:
1. Wiring **every available provider** into an ordered, health-scored failover ring.
2. Tracking per-provider **sliding-window error/429 rates, latency EWMA, token buckets, and circuit-breaker state (`CLOSED` → `OPEN` → `HALF_OPEN`)**.
3. Applying **full-jitter exponential backoff** (never fixed `1s` retries!) when a provider returns HTTP `429` or `5xx`.
4. Emitting structured `SLOT_429_BACKOFF` and `OAK_FAILOVER_HOP` events into `/var/log/hydrogenbot/logstream.jsonl` so `swarm_telemetry.py` has 100% live visibility.
5. **Hard-bypassing** OAK failover for the two permanent mono-provider stewards:
   - **`kappa`** → ALWAYS routes exclusively to `copilot-cli` (no fallback hop into OAK).
   - **`gamma`** → ALWAYS routes exclusively to `github-mcp` (no fallback hop into OAK).

### 4.2 Ordered OAK Tier-2 Failover Loop Chain
All 22 standard Greek lanes (`alpha`, `beta`, `delta`–`zeta`, `eta`–`iota`, `lambda`–`omega`) and the Orchestrator traverse this loop chain:

| Priority | Provider ID | Model / Execution Endpoint | Role in Chain | Base Cooldown on 429 | Token Budget Hint |
| :---: | :--- | :--- | :--- | :---: | :---: |
| 1 | `github-copilot-primary` | `github-copilot/claude-sonnet-4.6` | Primary reasoning & multi-file coding | `15s` (jittered) | Standard |
| 2 | `nvidia-kimi-k31-pro` | NVIDIA `kimi-k3.1-pro` | High-capacity reasoning failover | `12s` (jittered) | High |
| 3 | `glm-53-flash` | `glm-5.3-flash` | Fast low-latency coding/analysis failover | `8s` (jittered) | Fast |
| 4 | `kilo-auto-free` | `kilo/auto-free` | Zero-cost burst-absorption tier | `20s` (jittered) | Burst |
| 5 | `openrouter-free` | `openrouter/free` | Secondary zero-cost failover ring | `25s` (jittered) | Burst |
| 6 | `copilot-cli-local` | Local `copilot -p` (non-steward fallback) | Synchronous local execution fallback when cloud APIs 429 | `30s` (jittered) | Local-capped |
| 7 | `github-mcp-async` | Cloud `assign_copilot_to_issue` (non-steward overflow) | Async PR offload when VPS/API pressure spikes (triggers `SLOT_YIELD`) | `45s` (jittered) | Async |

> **Loop Behavior:** If a call fails on Provider *i* with `429`, `502/503/504`, timeout, or connection reset, the router trips that provider's failure counter, emits `SLOT_429_BACKOFF` / `OAK_FAILOVER_HOP` to `/var/log/hydrogenbot/logstream.jsonl`, and **immediately loops to the next healthy provider** *(i+1 mod N)* without sleeping the entire swarm. If all providers are momentarily `OPEN`, it picks the provider with the **earliest `open_until` expiry** and waits with capped full-jitter backoff (`min(60, 2 ** attempt) * random.uniform(0.5, 1.0)`).

### 4.3 Complete OAK Tier-2 Failover Router (`/opt/HydrogenBot/scheduler/oak_tier2_failover.py`)

```python
#!/usr/bin/env python3
"""
oak_tier2_failover.py
OAK Tier-2 Failover Loop Chain Router for HydrogenBot 24-Slot Swarm.

Enforces:
- Permanent mono-provider exclusion:
    * kappa -> copilot-cli ONLY (Local Repo Steward)
    * gamma -> github-mcp ONLY (Remote Repo Steward)
- All other 22 Greek lanes + Orchestrator -> Full OAK Tier-2 Failover Loop Chain
- Per-provider circuit breakers (CLOSED -> OPEN -> HALF_OPEN)
- Full-jitter exponential backoff on HTTP 429 / 5xx (no fixed 1s retry storms)
- Structured JSONL telemetry emission (SLOT_429_BACKOFF, OAK_FAILOVER_HOP)
- Persistent atomic state under /run/hydrogenbot/oak_failover_state.json
- ZERO raw secrets printed or persisted.
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

LOGSTREAM_PATH = Path(os.environ.get("HBOT_LOGSTREAM", "/var/log/hydrogenbot/logstream.jsonl"))
STATE_PATH = Path(os.environ.get("HBOT_OAK_STATE", "/run/hydrogenbot/oak_failover_state.json"))

# Permanent mono-provider stewards — NEVER enter the OAK failover loop.
PERMANENT_MONO_PROVIDERS: Dict[str, str] = {
    "kappa": "copilot-cli",   # Permanent Local Repo Steward
    "gamma": "github-mcp",    # Permanent Remote Repo Steward
}


@dataclass
class ProviderSpec:
    provider_id: str
    model: str
    kind: str  # "api" | "copilot-cli" | "github-mcp"
    base_cooldown_sec: float = 15.0
    max_cooldown_sec: float = 180.0
    failure_threshold: int = 3
    rpm_limit: int = 30
    weight: float = 1.0


@dataclass
class ProviderHealth:
    state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    consecutive_failures: int = 0
    total_requests: int = 0
    total_successes: int = 0
    total_429s: int = 0
    total_errors: int = 0
    open_until_ts: float = 0.0
    ewma_latency_ms: float = 0.0
    last_error: str = ""
    tokens: float = 30.0
    last_refill_ts: float = field(default_factory=time.time)


DEFAULT_OAK_CHAIN: List[ProviderSpec] = [
    ProviderSpec("github-copilot-primary", "github-copilot/claude-sonnet-4.6", "api", 15.0, 180.0, 3, 24, 1.0),
    ProviderSpec("nvidia-kimi-k31-pro", "nvidia/kimi-k3.1-pro", "api", 12.0, 150.0, 3, 20, 0.95),
    ProviderSpec("glm-53-flash", "zhipu/glm-5.3-flash", "api", 8.0, 120.0, 3, 40, 0.90),
    ProviderSpec("kilo-auto-free", "kilo/auto-free", "api", 20.0, 180.0, 2, 18, 0.80),
    ProviderSpec("openrouter-free", "openrouter/free", "api", 25.0, 240.0, 2, 15, 0.75),
    ProviderSpec("copilot-cli-local", "copilot-cli/local", "copilot-cli", 30.0, 240.0, 2, 8, 0.60),
    ProviderSpec("github-mcp-async", "github-mcp/cloud-agent", "github-mcp", 45.0, 300.0, 2, 6, 0.50),
]


def _emit_event(event_type: str, payload: Dict[str, Any]) -> None:
    try:
        LOGSTREAM_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event_type,
            **payload,
        }
        with LOGSTREAM_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


class OakTier2FailoverRouter:
    """Thread-safe OAK Tier-2 Failover Loop Chain router."""

    def __init__(
        self,
        chain: Optional[List[ProviderSpec]] = None,
        state_path: Path = STATE_PATH,
    ) -> None:
        self.chain = chain or list(DEFAULT_OAK_CHAIN)
        self.chain_map = {p.provider_id: p for p in self.chain}
        self.state_path = state_path
        self._lock = threading.Lock()
        self.health: Dict[str, ProviderHealth] = {
            p.provider_id: ProviderHealth(tokens=float(p.rpm_limit)) for p in self.chain
        }
        self._cursor: int = 0
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            for pid, hdict in raw.get("health", {}).items():
                if pid in self.health:
                    self.health[pid] = ProviderHealth(**{
                        k: v for k, v in hdict.items() if k in ProviderHealth.__dataclass_fields__
                    })
            self._cursor = int(raw.get("cursor", 0)) % max(1, len(self.chain))
        except Exception:
            pass

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": time.time(),
            "cursor": self._cursor,
            "permanent_mono_providers": PERMANENT_MONO_PROVIDERS,
            "health": {pid: asdict(h) for pid, h in self.health.items()},
        }
        fd, tmp = tempfile.mkstemp(dir=str(self.state_path.parent), prefix=".oak_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _refill_bucket(self, spec: ProviderSpec, h: ProviderHealth, now: float) -> None:
        elapsed = max(0.0, now - h.last_refill_ts)
        rate_per_sec = spec.rpm_limit / 60.0
        h.tokens = min(float(spec.rpm_limit), h.tokens + elapsed * rate_per_sec)
        h.last_refill_ts = now

    @staticmethod
    def is_mono_provider_agent(agent: str) -> bool:
        return agent.strip().lower() in PERMANENT_MONO_PROVIDERS

    def get_mono_provider(self, agent: str) -> Optional[str]:
        return PERMANENT_MONO_PROVIDERS.get(agent.strip().lower())

    def select_provider_order(self, agent: str, task_id: str = "") -> List[ProviderSpec]:
        """
        Returns the ordered provider list for this agent.
        - kappa -> [copilot-cli ONLY]
        - gamma -> [github-mcp ONLY]
        - all others -> healthy OAK Tier-2 Failover Loop Chain (rotated round-robin).
        """
        norm = agent.strip().lower()
        if norm == "kappa":
            return [ProviderSpec("copilot-cli", "copilot-cli/local", "copilot-cli", 30.0, 240.0, 3, 12, 1.0)]
        if norm == "gamma":
            return [ProviderSpec("github-mcp", "github-mcp/cloud-agent", "github-mcp", 45.0, 300.0, 3, 10, 1.0)]

        now = time.time()
        with self._lock:
            n = len(self.chain)
            start = self._cursor % n
            self._cursor = (self._cursor + 1) % n

            healthy: List[ProviderSpec] = []
            cooling: List[Tuple[float, ProviderSpec]] = []

            for offset in range(n):
                spec = self.chain[(start + offset) % n]
                h = self.health[spec.provider_id]
                self._refill_bucket(spec, h, now)

                if h.state == "OPEN" and now >= h.open_until_ts:
                    h.state = "HALF_OPEN"

                if h.state in ("CLOSED", "HALF_OPEN") and h.tokens >= 1.0:
                    healthy.append(spec)
                else:
                    wait_until = h.open_until_ts if h.state == "OPEN" else now + 2.0
                    cooling.append((wait_until, spec))

            cooling.sort(key=lambda item: item[0])
            self._save_state()
            return healthy + [spec for _, spec in cooling]

    def record_success(self, provider_id: str, latency_ms: float) -> None:
        with self._lock:
            h = self.health.get(provider_id)
            if not h:
                return
            h.total_requests += 1
            h.total_successes += 1
            h.consecutive_failures = 0
            h.state = "CLOSED"
            h.open_until_ts = 0.0
            h.last_error = ""
            h.tokens = max(0.0, h.tokens - 1.0)
            h.ewma_latency_ms = (
                latency_ms if h.ewma_latency_ms <= 0 else (0.75 * h.ewma_latency_ms + 0.25 * latency_ms)
            )
            self._save_state()

    def record_failure(
        self,
        agent: str,
        task_id: str,
        provider_id: str,
        status_code: Optional[int],
        error_msg: str,
    ) -> float:
        now = time.time()
        with self._lock:
            spec = self.chain_map.get(provider_id)
            h = self.health.get(provider_id)
            if not spec or not h:
                return 5.0

            h.total_requests += 1
            h.total_errors += 1
            h.consecutive_failures += 1
            h.last_error = error_msg[:200]
            h.tokens = max(0.0, h.tokens - 1.0)

            is_429 = status_code == 429 or "429" in error_msg or "Too Many Requests" in error_msg
            if is_429:
                h.total_429s += 1

            backoff = min(spec.max_cooldown_sec, spec.base_cooldown_sec * (2 ** max(0, h.consecutive_failures - 1)))
            jittered = backoff * random.uniform(0.55, 1.0)

            if is_429 or h.consecutive_failures >= spec.failure_threshold:
                h.state = "OPEN"
                h.open_until_ts = now + jittered

            self._save_state()

        if is_429:
            _emit_event("SLOT_429_BACKOFF", {
                "agent": agent,
                "task_id": task_id,
                "provider_id": provider_id,
                "backoff_sec": round(jittered, 2),
                "consecutive_failures": h.consecutive_failures,
            })
        else:
            _emit_event("OAK_PROVIDER_ERROR", {
                "agent": agent,
                "task_id": task_id,
                "provider_id": provider_id,
                "status_code": status_code,
                "backoff_sec": round(jittered, 2),
            })
        return jittered

    def execute_with_failover(
        self,
        agent: str,
        task_id: str,
        call_fn: Callable[[ProviderSpec], Any],
        max_loops: int = 2,
    ) -> Tuple[str, Any]:
        """
        Executes call_fn against the agent's allowed provider(s).
        kappa & gamma execute strictly on their permanent mono-provider (no failover hops).
        All other 22 agents + Orchestrator loop through OAK Tier-2 Failover.
        """
        mono = self.get_mono_provider(agent)
        if mono is not None:
            spec = self.select_provider_order(agent, task_id)[0]
            t0 = time.time()
            try:
                out = call_fn(spec)
                return spec.provider_id, out
            except Exception as exc:
                _emit_event("MONO_PROVIDER_ERROR", {
                    "agent": agent,
                    "task_id": task_id,
                    "provider_id": mono,
                    "error": str(exc)[:200],
                })
                raise

        last_exc: Optional[Exception] = None
        for loop_idx in range(max_loops):
            order = self.select_provider_order(agent, task_id)
            for hop_idx, spec in enumerate(order):
                t0 = time.time()
                try:
                    result = call_fn(spec)
                    latency_ms = (time.time() - t0) * 1000.0
                    self.record_success(spec.provider_id, latency_ms)
                    return spec.provider_id, result
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc)
                    status_code = 429 if ("429" in msg or "Too Many Requests" in msg) else None
                    delay = self.record_failure(agent, task_id, spec.provider_id, status_code, msg)
                    _emit_event("OAK_FAILOVER_HOP", {
                        "agent": agent,
                        "task_id": task_id,
                        "failed_provider": spec.provider_id,
                        "loop": loop_idx + 1,
                        "hop": hop_idx + 1,
                        "suggested_delay_sec": round(delay, 2),
                    })
                    # Immediately try next healthy provider in the chain.
            if loop_idx + 1 < max_loops:
                time.sleep(random.uniform(1.5, 4.0))

        raise RuntimeError(
            f"OAK Tier-2 Failover exhausted for agent={agent} task={task_id}: {last_exc}"
        )


if __name__ == "__main__":
    router = OakTier2FailoverRouter()
    print("kappa:", [p.provider_id for p in router.select_provider_order("kappa")])
    print("gamma:", [p.provider_id for p in router.select_provider_order("gamma")])
    print("sigma:", [p.provider_id for p in router.select_provider_order("sigma")])
```

---

## 5. 24-Agent Provider Topology & Permanent Stewards (`kappa` & `gamma`)

### 5.1 Permanent Role & Provider Matrix

| Slots | Agents | Execution / Model Provider | Repo Stewardship / Standing Lane |
| :---: | :--- | :--- | :--- |
| `3/24` | **`gamma`** | **`github-mcp` ONLY** (excluded from OAK) | **Permanent Remote Repo Steward** — GitHub issues, PRs, reviews, Actions CI, `copilot`-env cloud workflows, `assign_copilot_to_issue` (`SLOT_YIELD` on async dispatch) |
| `10/24` | **`kappa`** | **`copilot-cli` ONLY** (excluded from OAK) | **Permanent Local Repo Steward** — `/tmp/hb-worktrees/` hygiene, staging, pre-commit secret scan, rebases, conflict resolution, pushes (`git push origin HEAD:main` + `ls-remote`) |
| `18/24` | **`sigma`** | **OAK Tier-2 Failover Loop Chain** | **Continuous Dual-Venue $10k → $3.25M Engine** — Kalshi & Polymarket US parallel backtests, D4–D9, `tools/edge_search/`, approvals routed to **Orchestrator** |
| `22/24` | **`chi`** | **OAK Tier-2 Failover Loop Chain** | **Shared `flock` pytest Runner (all 24 subagents take turns)** (`python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`) |
| Other 20 | `alpha`, `beta`, `delta`–`zeta`, `eta`–`iota`, `lambda`–`rho`, `tau`–`phi`, `psi`, `omega` | **OAK Tier-2 Failover Loop Chain** | Path-locked specialist lanes (ML/calibration, rate-limit wiring, heartbeat throttle, ZRAM/systemd ops, retention hardening, Copilot MCP bridge, MemPalace telemetry/KG, pytest monkeypatch migration, offline Qlib) |

### 5.2 Bulk Generator Script (`scripts/generate_greek_oak_agents.py`)
Backs up `.opencode/agents/` with timestamped `.bak.<epoch>`, generates all 24 agent definitions enforcing strict mono-provider lock on `kappa` and `gamma` and **OAK Tier-2 Failover Loop Chain** on the remaining 22, and emits the `opencode.json` merge patch:

```python
#!/usr/bin/env python3
"""
Bulk generator for the 24 persistent auto-compacted Greek subagents (v6):
- kappa  : PERMANENT Copilot CLI mono-provider & Local Repo Steward (NO OAK failover).
- gamma  : PERMANENT GitHub MCP mono-provider & Remote Repo Steward (NO OAK failover).
- Others : OAK Tier-2 Failover Loop Chain across all wired providers.
"""
from pathlib import Path
import json
import shutil
import time

GREEK_AGENTS = [
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
    "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "sigma",
    "tau", "upsilon", "phi", "chi", "psi", "omega",
]

REPO_ROOT = Path("/opt/HydrogenBot")
AGENTS_DIR = REPO_ROOT / ".opencode" / "agents"
WORKTREES_BASE = Path("/tmp/hb-worktrees")
SCHEDULER_CTL = "/opt/HydrogenBot/scheduler/greek_slot_scheduler.py"

COPILOT_CLI_PREFIX = "copilot-cli"
GITHUB_MCP_PREFIX = "github"
OAK_PRIMARY_MODEL = "github-copilot/claude-sonnet-4.6"

OAK_CHAIN_IDS = [
    "github-copilot-primary",
    "nvidia-kimi-k31-pro",
    "glm-53-flash",
    "kilo-auto-free",
    "openrouter-free",
    "copilot-cli-local",
    "github-mcp-async",
]

KAPPA_TEMPLATE = """---
description: Permanent Copilot CLI Mono-Provider & Local Repository Steward (Kappa — Excluded from OAK Failover).
mode: subagent
model: copilot-cli/local
provider_policy: MONO_PROVIDER_LOCKED
oak_tier2_failover: false
tools:
  bash: true
  read: true
  write: true
  edit: true
  {copilot_cli_prefix}_*: true
  {github_mcp_prefix}_*: false
---

You are **Kappa** (`kappa`), the **Permanent Copilot CLI Mono-Provider & Local Repository Management Steward** for HydrogenBot.
- **Excluded from OAK Tier-2 Failover Loop:** Never rotate to external OAK providers or remote `github-mcp`. Escalate remote PR/issue/CI tasks to `gamma`.
- **Worktree:** `{worktree_path}` (`lane/kappa`).
- **Pre-Commit Mandate:** Verify zero secrets staged, explicit-path staging only, clean `git diff --cached`, and push via `git push origin HEAD:main` followed by `git ls-remote origin refs/heads/main` equality check.
- **Session Resume:** Persist `{worktree_path}/.copilot-session-id` atomically across auto-compaction.
- **MemPalace:** CLI append ONLY (`--from-agent kappa`, exact `grep -F "<exact_event_id>"` read-back).
"""

GAMMA_TEMPLATE = """---
description: Permanent GitHub MCP Mono-Provider & Remote Repository Steward (Gamma — Excluded from OAK Failover).
mode: subagent
model: github-mcp/cloud-agent
provider_policy: MONO_PROVIDER_LOCKED
oak_tier2_failover: false
tools:
  bash: true
  read: true
  write: false
  edit: false
  {copilot_cli_prefix}_*: false
  {github_mcp_prefix}_*: true
---

You are **Gamma** (`gamma`), the **Permanent GitHub MCP Mono-Provider & Remote Repository Management Steward** for HydrogenBot.
- **Excluded from OAK Tier-2 Failover Loop:** Never run local `copilot` CLI edits or rotate into OAK API providers. Delegate local git worktree operations to `kappa`.
- **Owns:** GitHub issues, pull requests, review comments, Actions CI monitoring, `copilot`-environment secret workflows, and `assign_copilot_to_issue`.
- **Mandatory Yield Protocol:** Immediately emit `SLOT_YIELD` upon dispatching an async cloud coding task:
  `python3 {scheduler_ctl} yield --agent gamma --provider github-mcp --ref "<OWNER/REPO#ISSUE_OR_PR>"`
- **MemPalace:** CLI append ONLY (`--from-agent gamma`, exact `grep -F "<exact_event_id>"` read-back).
"""

OAK_WORKER_TEMPLATE = """---
description: Persistent auto-compacted Greek worker ({greek_title}) on OAK Tier-2 Failover Loop Chain.
mode: subagent
model: {model}
provider_policy: OAK_TIER2_FAILOVER_LOOP
oak_tier2_failover: true
oak_chain: {oak_chain_json}
tools:
  bash: true
  read: true
  write: true
  edit: true
  {copilot_cli_prefix}_*: true
  {github_mcp_prefix}_*: true
---

You are **{greek_title}** (`{greek}`), a persistent, auto-compacted specialist subagent operating on the **OAK Tier-2 Failover Loop Chain**.
- **Provider Policy:** Traverse the OAK Tier-2 Failover Loop Chain automatically on HTTP 429/5xx/timeouts with full-jitter backoff. Never freeze waiting on a single provider.
- **Worktree:** `{worktree_path}` (`lane/{greek}`, zero-bloat linked worktree — NEVER edit inside another slot's worktree).
- **Repo Escalation:** Local git hygiene -> `kappa` (`copilot-cli`); remote PR/issue/CI -> `gamma` (`github-mcp`).
- **QA Lock:** All 24 subagents run focused pytest ONLY via `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>` (FIFO bounded wait, duplicate-run suppression -- never `flock -n`, never bypass, never stack retry loops). After tests pass, commit and push only the locked paths with `python3 tools/subagent_commit_push.py --agent <agent> --task-id <task-id> --paths <locked path(s)>` (never --no-verify, never force-push).
- **Zero-Idle Rule:** Never sleep or poll repeatedly on background jobs; move immediately to remaining non-dependent tasks.
- **End-of-Turn Web Research:** Execute >= 2 fresh task-relevant web searches, implement actionable findings, and store them in MemPalace (`--from-agent {greek}`, exact `grep -F "<exact_event_id>"` read-back).
"""


def main() -> None:
    epoch = int(time.time())
    if AGENTS_DIR.exists():
        backup_dir = AGENTS_DIR.parent / f"agents.bak.{epoch}"
        shutil.copytree(AGENTS_DIR, backup_dir)
        print(f"Backed up existing agents -> {backup_dir}")
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)

    opencode_patch: dict[str, dict] = {}
    for idx, greek in enumerate(GREEK_AGENTS, start=1):
        worktree_path = WORKTREES_BASE / greek
        md_path = AGENTS_DIR / f"{greek}.md"

        if greek == "kappa":
            content = KAPPA_TEMPLATE.format(
                worktree_path=worktree_path,
                copilot_cli_prefix=COPILOT_CLI_PREFIX,
                github_mcp_prefix=GITHUB_MCP_PREFIX,
            )
            opencode_patch[greek] = {
                "slot": idx,
                "mode": "subagent",
                "model": "copilot-cli/local",
                "provider_policy": "MONO_PROVIDER_LOCKED",
                "oak_tier2_failover": False,
                "role": "copilot-cli-mono-local-repo",
                "tools": {f"{COPILOT_CLI_PREFIX}_*": True, f"{GITHUB_MCP_PREFIX}_*": False},
            }
        elif greek == "gamma":
            content = GAMMA_TEMPLATE.format(
                worktree_path=worktree_path,
                copilot_cli_prefix=COPILOT_CLI_PREFIX,
                github_mcp_prefix=GITHUB_MCP_PREFIX,
                scheduler_ctl=SCHEDULER_CTL,
            )
            opencode_patch[greek] = {
                "slot": idx,
                "mode": "subagent",
                "model": "github-mcp/cloud-agent",
                "provider_policy": "MONO_PROVIDER_LOCKED",
                "oak_tier2_failover": False,
                "role": "github-mcp-mono-remote-repo",
                "tools": {f"{COPILOT_CLI_PREFIX}_*": False, f"{GITHUB_MCP_PREFIX}_*": True},
            }
        else:
            content = OAK_WORKER_TEMPLATE.format(
                greek=greek,
                greek_title=greek.capitalize(),
                model=OAK_PRIMARY_MODEL,
                oak_chain_json=json.dumps(OAK_CHAIN_IDS),
                worktree_path=worktree_path,
                copilot_cli_prefix=COPILOT_CLI_PREFIX,
                github_mcp_prefix=GITHUB_MCP_PREFIX,
            )
            opencode_patch[greek] = {
                "slot": idx,
                "mode": "subagent",
                "model": OAK_PRIMARY_MODEL,
                "provider_policy": "OAK_TIER2_FAILOVER_LOOP",
                "oak_tier2_failover": True,
                "oak_chain": OAK_CHAIN_IDS,
                "role": "oak-tier2-failover-worker",
                "tools": {f"{COPILOT_CLI_PREFIX}_*": True, f"{GITHUB_MCP_PREFIX}_*": True},
            }

        md_path.write_text(content, encoding="utf-8")

    out_path = REPO_ROOT / f"opencode_oak_24slot_patch.{epoch}.json"
    out_path.write_text(
        json.dumps(
            {
                "max_active_slots": 24,
                "compaction": {"auto": True, "prune": True},
                "tools": {
                    f"{COPILOT_CLI_PREFIX}_*": False,
                    f"{GITHUB_MCP_PREFIX}_*": False,
                },
                "permanent_mono_stewards": {
                    "local_copilot_cli": "kappa",
                    "remote_github_mcp": "gamma",
                },
                "oak_tier2_failover_chain": OAK_CHAIN_IDS,
                "agent": opencode_patch,
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"Generated 24 Greek agent files (2 mono-locked, 22 OAK Tier-2 Failover) -> {AGENTS_DIR}")
    print(f"Wrote merge patch -> {out_path}")


if __name__ == "__main__":
    main()
```

---

## 6. OpenCode UI Visibility, `prompt_async` & Anti-Zombie Heartbeats

### 6.1 Mandatory Parent-Session Subagent Hierarchy (ALL 24 Inside Orchestrator's Parent Session)
All 24 Greek sessions (`alpha`–`omega`) MUST appear in the OpenCode UI as **child subagent sessions nested directly inside the HydrogenBot Orchestrator's parent session** (superseding prior `parentID=None` top-level guidance):
1. **Pinned Orchestrator Parent ID:** Store the canonical Orchestrator session ID in `/run/hydrogenbot/orchestrator_session_id` (and mirror in `scheduler_state.json -> orchestrator_session_id`).
2. **Exact Parent Attachment:** Every Greek session (`alpha`–`omega`) MUST be created with `"parentID": "<ORCHESTRATOR_SESSION_ID>"` via `POST http://127.0.0.1:4096/session` under `directory = "/opt/HydrogenBot"`.
3. **Explicit Canonical Title:** `"<Greek> [<slot>/24] — <TASK_ID>"` (e.g., `"Alpha [1/24] — VPIN-MODULE"`, `"Gamma [3/24] — GITHUB-MCP-REMOTE"`, `"Kappa [10/24] — COPILOT-CLI-LOCAL"`, `"Sigma [18/24] — DUAL-VENUE-3.25M"`).
4. **Direct HTTP Streaming Dispatch:** Send tasks via `POST http://127.0.0.1:4096/session/{id}/prompt_async` with `150–400ms` jittered staggering (never spawn 24 `opencode run --attach` CLI subprocesses) so live reasoning text and tool calls stream directly inside each child subagent under the Orchestrator parent session.
5. **No Orphaned `parentID=None` Duplicates:** Re-create or re-parent any detached `parentID=None` Greek worker sessions under `ORCHESTRATOR_SESSION_ID` so the UI shows one clean 24-child subagent tree.

### 6.2 Audit & Parent-Binding Helper (`/opt/HydrogenBot/scripts/verify_24_subagents_ui.py`)
```python
#!/usr/bin/env python3
"""
Verify (and optionally bootstrap) all 24 Greek subagent sessions as children of
the HydrogenBot Orchestrator's parent session on http://127.0.0.1:4096.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096").rstrip("/")
ORCH_SID_FILE = Path("/run/hydrogenbot/orchestrator_session_id")
TARGET_DIR = "/opt/HydrogenBot"
GREEKS = [
    "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
    "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
    "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
    "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega",
]


def _get_sessions() -> list[dict]:
    with urllib.request.urlopen(f"{BASE_URL}/session", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _create_child_session(parent_id: str, title: str) -> dict:
    payload = json.dumps({
        "parentID": parent_id,
        "title": title,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/session?directory={TARGET_DIR}",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    orch_sid = os.environ.get("HBOT_ORCHESTRATOR_SID", "").strip()
    if not orch_sid and ORCH_SID_FILE.exists():
        orch_sid = ORCH_SID_FILE.read_text(encoding="utf-8").strip()
    if not orch_sid:
        print("ERROR: Set HBOT_ORCHESTRATOR_SID or write /run/hydrogenbot/orchestrator_session_id", file=sys.stderr)
        return 2

    sessions = _get_sessions()
    children = [s for s in sessions if s.get("parentID") == orch_sid]
    orphans = [
        s for s in sessions
        if s.get("parentID") != orch_sid
        and any((s.get("title") or "").lower().startswith(g.lower()) for g in GREEKS)
    ]

    print(f"ORCH_PARENT={orch_sid} | TOTAL_SESSIONS={len(sessions)} | ATTACHED_CHILDREN={len(children)} | ORPHANS={len(orphans)}")
    for s in sorted(children, key=lambda x: x.get("title", "")):
        print(f"  OK     {s.get('id')} | parent={s.get('parentID')} | dir={s.get('directory')} | title={s.get('title')}")
    for s in sorted(orphans, key=lambda x: x.get("title", "")):
        print(f"  ORPHAN {s.get('id')} | parent={s.get('parentID')} | dir={s.get('directory')} | title={s.get('title')}")

    if len(children) < 24 and "--ensure" in sys.argv:
        existing_prefixes = {(s.get("title") or "").split(" ")[0].lower() for s in children}
        for idx, greek in enumerate(GREEKS, start=1):
            if greek.lower() not in existing_prefixes:
                role = "COPILOT-CLI-LOCAL" if greek == "Kappa" else (
                    "GITHUB-MCP-REMOTE" if greek == "Gamma" else "QUEUED"
                )
                created = _create_child_session(orch_sid, f"{greek} [{idx}/24] — {role}")
                print(f"  CREATED {created.get('id')} -> parent={orch_sid} title={created.get('title')}")

    return 0 if len(children) >= 24 else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

```bash
# Audit current tree (read-only)
python3 /opt/HydrogenBot/scripts/verify_24_subagents_ui.py

# Ensure any missing Greek child sessions are created under Orchestrator parentID
HBOT_ORCHESTRATOR_SID="<YOUR_ORCH_SESSION_ID>" python3 /opt/HydrogenBot/scripts/verify_24_subagents_ui.py --ensure
```

### 6.3 Anti-Zombie Heartbeat Architecture
- **BANNED:** Spawning `nohup python3 agent_worker_loop.py &` inside task prompts with an infinite `while RUNNING:` loop that calls `subprocess.run([python3, greek_slot_scheduler.py, "heartbeat"])` every 30s per agent (creates zombie processes, lock contention on `scheduler_state.json`, and fake liveness for dead sessions).
- **REQUIRED:**
  1. The scheduler (`greek_slot_scheduler.py`) is the **single lightweight poller** checking `GET /session` and `GET /session/{id}/status` over HTTP.
  2. When a worker wants to stamp progress locally, it performs an atomic 1-byte mtime touch on `/run/hydrogenbot/slots/<agent>.hb` (zero Python subprocess spawn, zero JSON lock fight).
  3. Under CPU load `> 8` on 4 vCPUs, heartbeat staleness detection scales adaptively (`HEARTBEAT_STALE_SEC` baseline `90s`, load-adjusted ceiling `180s`) so healthy high-load runs never trigger a 467/hr stale-recovery storm.

---

## 7. Hardened Scheduler Locks, `paths_overlap()` & Zero-Bloat Linked Worktrees

### 7.1 Restored Real `paths_overlap()` + Exclusive `flock` State Guard
**Never** hardcode `paths_overlap()` to `return False`. Use real normalized symlink-resolved prefix overlap detection AND wrap every `load → tick → save` cycle in an exclusive `flock` (`/run/hydrogenbot/scheduler.lock`):

```python
import fcntl
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List

SCHEDULER_LOCK_PATH = Path("/run/hydrogenbot/scheduler.lock")


def normalize_lock_path(p: str, repo_root: str = "/opt/HydrogenBot") -> str:
    raw = os.path.normpath(p.strip().rstrip("/"))
    if not os.path.isabs(raw):
        raw = os.path.normpath(os.path.join(repo_root, raw))
    return os.path.realpath(raw)


def paths_overlap(paths_a: List[str], paths_b: List[str], repo_root: str = "/opt/HydrogenBot") -> bool:
    """True if any normalized path in paths_a equals, contains, or is inside any path in paths_b."""
    if not paths_a or not paths_b:
        return False
    norm_a = [normalize_lock_path(p, repo_root) for p in paths_a if p.strip()]
    norm_b = [normalize_lock_path(p, repo_root) for p in paths_b if p.strip()]
    for a in norm_a:
        for b in norm_b:
            if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
                return True
    return False


@contextmanager
def scheduler_state_lock() -> Iterator[None]:
    SCHEDULER_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with SCHEDULER_LOCK_PATH.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
```

### 7.2 Mandatory Task-Uniqueness & Overlap Verification Assertion
After every dispatch wave, print and assert:
- `RUNNING == 24`, `IDLE == 0`
- `len(set(running_task_ids)) == 24` (zero duplicate `task_id`s, zero placeholder tasks like `TEST-ALPHA`, zero clone swarms like `IOTA-BRACKET-2/3/4`)
- `0` pairwise `paths_overlap()` collisions across all 24 active `write_paths` sets

### 7.3 Zero-Bloat Linked Worktree Lifecycle (`/opt/HydrogenBot/scripts/worktree_lifecycle.py`)
```python
import os
import shutil
import subprocess
from pathlib import Path

REPO_DIR = Path("/opt/HydrogenBot")
WT_ROOT = Path("/tmp/hb-worktrees")
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB circuit breaker
SHARED_DIRS = ("venv", ".venv", "node_modules", "data", "logs")


def _run_git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def ensure_disk_headroom() -> bool:
    WT_ROOT.mkdir(parents=True, exist_ok=True)
    opt_free = shutil.disk_usage(REPO_DIR).free
    tmp_free = shutil.disk_usage(WT_ROOT).free
    if opt_free < MIN_FREE_BYTES or tmp_free < MIN_FREE_BYTES:
        _run_git("worktree", "prune", check=False)
        _run_git("gc", "--prune=now", "--quiet", check=False)
        opt_free = shutil.disk_usage(REPO_DIR).free
        tmp_free = shutil.disk_usage(WT_ROOT).free
    return opt_free >= MIN_FREE_BYTES and tmp_free >= MIN_FREE_BYTES


def prepare_lane_worktree(agent: str, base_branch: str = "main") -> Path:
    agent = agent.strip().lower()
    if not ensure_disk_headroom():
        raise RuntimeError(f"Insufficient disk space (<2GB) for worktree {agent}")
    wt_path = WT_ROOT / agent
    branch_name = f"lane/{agent}"
    if wt_path.exists():
        cleanup_lane_worktree(agent, delete_branch=False)
    _run_git("worktree", "add", "-B", branch_name, str(wt_path), base_branch)
    for folder in SHARED_DIRS:
        src, dst = REPO_DIR / folder, wt_path / folder
        if src.exists() and not dst.exists() and not dst.is_symlink():
            os.symlink(src, dst)
    return wt_path


def cleanup_lane_worktree(agent: str, delete_branch: bool = False) -> None:
    agent = agent.strip().lower()
    wt_path = WT_ROOT / agent
    branch_name = f"lane/{agent}"
    if wt_path.exists():
        for folder in SHARED_DIRS:
            link_path = wt_path / folder
            if link_path.is_symlink():
                link_path.unlink()
        _run_git("worktree", "remove", "--force", str(wt_path), check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    _run_git("worktree", "prune", check=False)
    if delete_branch:
        _run_git("branch", "-d", branch_name, check=False)
```

### 7.4 15-Minute Orphan Worktree Reaper (`hb-worktree-reaper.timer`)
Deploy `/opt/HydrogenBot/scripts/prune_hb_worktrees.sh` (`IDLE_MINUTES=30`, `MIN_FREE_KB=2097152`) plus `/etc/systemd/system/hb-worktree-reaper.service` (`Nice=19`, `IOSchedulingClass=idle`) and `/etc/systemd/system/hb-worktree-reaper.timer` (`OnBootSec=5min`, `OnUnitActiveSec=15min`, `Persistent=true`).

---

## 8. Consolidated v4/v6 Host Deployment Stack, Systemd Units & TUI Runbook

### 8.1 Unified Host Layout (ARM64 / 4 vCPU / 23 GB RAM / No Disk Swap)
- Installer: `install_24slot_master-v4.sh` (`bash -n` & `--dry-run` verified; timestamped backups, `ERR` rollback trap, `py_compile`/JSON validation, telemetry smoke check).
- Runbook: `hydrogenbot_24slot_master_architecture-v4.md` (paired with this v6 master directive).
- Core files:
  - `/opt/hydrogenbot/greek_slot_scheduler.py` (`Type=notify`, `WatchdogSec=45s`, `OOMScoreAdjust=-500`, `MemoryMax=128M`, `CPUQuota=15%`, 6 restarts/5 min circuit breaker)
  - `/opt/hydrogenbot/oak_tier2_failover.py` (OAK Tier-2 Failover Loop Chain router)
  - `/opt/hydrogenbot/agent_worker_loop.py` (singleton PID `flock`, jitter, `512M` cgroup cap, git path-scope audit)
  - `/opt/hydrogenbot/backlog_refill_watcher.py` (`45s` cooldown, logrotate truncation handling)
  - `/opt/hydrogenbot/swarm_telemetry.py` (`--json`, `--append-logstream`, ZRAM ratio, 429s, stale recoveries, MemPalace RO counts)
  - `/opt/hydrogenbot/task_backlog.json` (24-task non-overlapping starter backlog)
  - `/run/hydrogenbot/slots/`, `/run/hydrogenbot/respawn_queue.json`, `/run/hydrogenbot/scheduler.lock`, `/run/hydrogenbot/STOP_ALL_AGENTS`
  - `/var/log/hydrogenbot/logstream.jsonl` + `/etc/logrotate.d/hydrogenbot`
  - `/var/lib/hydrogenbot/secrets/` (`chmod 600`, path-only `EnvironmentFile=`)

### 8.2 Systemd Units & Resource Guardrails
- `zram-swap.service`: `4 GB` LZ4 compressed RAM swap, priority `100`, `Before=swap.target opencode-headless.service greek-slot-scheduler.service`.
- `/etc/sysctl.d/99-hbot-zram.conf`: ZRAM vm tuning.
- `opencode-headless.service.d/20-24slot-swarm.conf`: `MemoryHigh=16G`, `MemoryMax=18G`, `OMP_NUM_THREADS=1`, `ORT_INTRA_OP_NUM_THREADS=1`.
- `greek-slot-scheduler-audit.service` + `.timer`: `OnUnitActiveSec=30s`.
- `hb-worktree-reaper.service` + `.timer`: `OnUnitActiveSec=15min`.
- `hbot-backlog-watcher.service`: autonomous refill watcher.
- Thresholds: `MAX_ACTIVE_SLOTS=24` | `RAM_FLOOR_MB=1536` | `ZRAM_CEILING_PCT=82.0` | `HEARTBEAT_STALE_SEC=90` (load-adaptive up to `180s` when load > 8) | `TASK_ORPHAN_SEC=300`.

### 8.3 OpenCode TUI & Operator Commands
```bash
# Attach interactively to live server (all 24 top-level sessions visible)
opencode attach http://127.0.0.1:4096

# Live 5-second swarm telemetry & OAK health
watch -n 5 python3 /opt/hydrogenbot/swarm_telemetry.py
cat /run/hydrogenbot/oak_failover_state.json

# Scheduler table, respawn queue, local stream & ZRAM
python3 /opt/hydrogenbot/greek_slot_scheduler.py status
cat /run/hydrogenbot/respawn_queue.json
tail -f /var/log/hydrogenbot/logstream.jsonl
swapon --show && cat /sys/block/zram0/mm_stat

# Graceful drain/pause & resume
touch /run/hydrogenbot/STOP_ALL_AGENTS
rm -f /run/hydrogenbot/STOP_ALL_AGENTS

# Post-reboot recovery ("Interaction cancelled because the location shut down")
systemctl status opencode-headless.service zram-swap.service greek-slot-scheduler.service --no-pager
curl -sf http://127.0.0.1:4096/global/health
```

---

## 9. Bidirectional GitHub Copilot MCP Bridge & `CloudYieldManager`

- **Outbound (VPS → Copilot MCP):** `https://api.githubcopilot.com/mcp/` via path-only scoped token (`/var/lib/hydrogenbot/secrets/`, `chmod 600`).
- **Inbound (Copilot Cloud → Repo/Orchestrator):** `.github/copilot-mcp-config.json` scoped strictly to non-secret paths.
- **Resilient Relay Fallback:** GitHub Issue/PR comment relay + idempotent dead-letter queue for consecutive MCP outages.
- **`CloudYieldManager`** (`/var/run/hydrogenbot/cloud_yield_lanes.json`):
  - Strictly enforces `PERMANENT_MONO_PROVIDERS = {"kappa": "copilot-cli", "gamma": "github-mcp"}`.
  - Records `SLOT_YIELD` immediately when `gamma` (or overflow lanes) dispatch async cloud PRs via `github-mcp`.
  - Polls non-blockingly via `gh pr view` / `gh issue view` every `45s` (no secrets printed) and promotes ready PRs (`MERGED`, `CLOSED`, or `OPEN` + `isDraft=false`) to `WAKE_QUEUED` → `SLOT_WAKE` → `SLOT_RESUME`.

---

## 10. Sigma Master Directive — Dual-Venue $10,000 → $3,250,000 Compounding Engine

### 10.1 Persistent Terminal Exit Gate (DO NOT CLOSE)
- **Dual-Venue Requirement:** Sigma (`sigma`, `lane3`, `corr: hb-edge-search-20261230`, running on **OAK Tier-2 Failover Loop Chain**) MUST continuously execute quick parallel backtests and experiments across **ALL available data** until verified, risk-adjusted net-positive PnL reaches **`$3,250,000` from `$10,000` (`325×`) on BOTH Kalshi AND Polymarket US independently** (`close_allowed: false` in `experiments/sigma_milestone_tracker.json` until both hit `$3.25M`).
- **Never Report Done / Zero-Idle / Self-Solve:** Never pause, cease work, sleep, or poll repeatedly on background jobs. While a heavy run executes (e.g., D4/D5), immediately author, `py_compile`, and smoke-test D6–D9, SHA-256 tape manifests, the Polymarket US adapter, and KG-edge helpers.
- **Approval Routing:** Request **ALL approvals, escalations, money-path, and security verdicts from the HydrogenBot Orchestrator (NOT Hermes)**.

### 10.2 Mandatory Pipeline & Bug Fixes
1. **D4/D5 `books=0` & 100% `SELL`-side Failure Audit:** Verify `d5_conditioned_entry.py` reads `yes_bid`/`yes_ask` keys from `book_*` files (never broken L2 arrays) and applies correct `SELL`-side sign & `(1 - P)` fee math before burning CPU on `PID 381237`.
2. **`d6_cross_venue.py` Safe Expiry Matching (FIX):** NEVER fall back to asset-only matching when `expiry_from_ticker(full_ticker)` returns `None`. Increment `skipped_no_expiry` and skip — or match strictly by parsed settlement close timestamp within `<= 60s` using deterministic `sorted(matching_slugs)` tie-breaking. Log `total_kalshi`, `matched_exact`, `matched_by_ts`, `skipped_no_asset`, `skipped_no_expiry`, `skipped_no_poly`, and unparsed ticker samples (`<= 10`).
3. **D6 — Binary Fractional Kelly Sizer (`tools/edge_search/d6_kelly_sizer.py`):** Exact Kalshi binary formula `f = (p - P) / (1 - P)`, taker fee `0.07 * P * (1 - P)` (verify `53.5%` taker break-even at `50c`), maker `0`, `3pp` calibration-error haircut (zero-growth boundary `19.9%`), `0.125x/0.25x/0.50x` sizing ladder, caps (`2–5%` single market, `10%` event), min trade gates (`n < 50` zero, `50–99` micro, `>= 100` fractional Kelly, `>= 200` higher ceiling), `math.isfinite()` pre-clamp.
4. **D7 — Adaptive-Threshold Vol-Regime Detector (`tools/edge_search/d7_regime_detector.py`):** Adaptive-threshold BOCPD (`0/7 → 5/7`), CUSUM, EWMA/MMD separating true shifts from GARCH vol clustering; focus on predictable vol regimes (not directional noise) with hysteresis/dwell time.
5. **D8 — Regime-Aware Conformal Calibration (`tools/edge_search/d8_conformal_calibration.py`):** Distribution-free uncertainty bounds across 18 pooled regimes (`3 price bands × 3 time-left × 2 sides`); feed `p_low` into D6 Kelly as an ablation arm; track rolling OOS Brier vs. raw baseline `0.2143`.
6. **D9 — Purged/Embargoed Walk-Forward Stress Harness (`tools/edge_search/d9_stress_validator.py`):** Cross/print fill-ratio sweep `[0.10, 0.20, 0.301, 0.40, 0.50]`, fee shocks (`maker=0`, `+1 tick` adverse selection, `taker=0.07p(1-p)`, `1.25x` stress), latency/queue decay (`50/250/1000ms`), purged/embargoed `60/20/20` splits, `1,000+` bootstrap CIs (PF, `max_DD`, Calmar, ending equity), and Deflated Sharpe / multiple-testing haircut.
7. **Acceptance Gates:** OOS trades `>= 150`, OOS `net_EV >= 0.005`, max drawdown `<= 20.0%`, `±10%` parameter stability `net_EV > 0`, passes `+25%` adverse slippage stress. Separate BTC vs. ETH (and per-series) attribution.
8. **Mandatory End-of-Turn Web Research:** `>= 2` fresh, non-duplicative task-relevant web searches at the END of EVERY turn, meaningfully implemented directly in code under `tools/edge_search/` and logged in MemPalace.

---

## 11. Complete Sigma Code & Configuration Suite (Fixed & Hardened)

> Note: Fixed the literal newline bug present in the original `sigma_ledger.py` draft (`"\n"` properly escaped). Keep `/tmp/sigma-scratch/zst_cache` capped at `512 MB`, preserve all reusable `tools/edge_search/*.py` scripts, and track equity independently for both `kalshi` and `polymarket_us`.

### 11.1 `experiments/sigma_milestone_tracker.json`
Use the exact 4-tier scaling schema (`T1_SEED` `$10k–$50k`, `T2_GROWTH` `$50k–$250k`, `T3_SCALE` `$250k–$1M`, `T4_TERMINAL` `$1M–$3.25M`) with `close_allowed: false` until `kalshi` and `polymarket_us` **both** reach `target_usd: 3250000.0`, plus `approval_authority: "orchestrator"` and `provider_policy: "OAK_TIER2_FAILOVER_LOOP"`.

### 11.2 `scripts/sigma_ledger.py` (Newline Bug Fixed)
```python
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

EXP_DIR = Path(__file__).resolve().parent.parent / "experiments"
TRACKER_PATH = EXP_DIR / "sigma_milestone_tracker.json"
LEADERBOARD_PATH = EXP_DIR / "sigma_leaderboard.jsonl"
SCRATCH_DIR = Path("/tmp/sigma-scratch")


def cleanup_scratch() -> None:
    if SCRATCH_DIR.exists():
        shutil.rmtree(SCRATCH_DIR, ignore_errors=True)


def record_experiment_result(
    exp_id: str,
    venue: str,
    strategy_name: str,
    params: dict,
    oos_trades: int,
    oos_net_ev: float,
    oos_net_pnl: float,
    simulated_terminal_equity: float,
    max_drawdown_pct: float,
    calmar_ratio: float,
    passed_stress_test: bool,
) -> dict:
    venue = venue.lower()
    if venue not in {"kalshi", "polymarket_us"}:
        raise ValueError(f"Unsupported venue: {venue}")

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "exp_id": exp_id,
        "venue": venue,
        "strategy_name": strategy_name,
        "params": params,
        "oos_trades": oos_trades,
        "oos_net_ev": round(oos_net_ev, 6),
        "oos_net_pnl": round(oos_net_pnl, 2),
        "simulated_terminal_equity": round(simulated_terminal_equity, 2),
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "calmar_ratio": round(calmar_ratio, 3),
        "passed_stress_test": passed_stress_test,
    }

    EXP_DIR.mkdir(parents=True, exist_ok=True)
    with LEADERBOARD_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")

    if TRACKER_PATH.exists():
        tracker = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
        v_data = tracker["venues"][venue]
        target = tracker["terminal_target_usd"]

        if (
            passed_stress_test
            and oos_trades >= 150
            and oos_net_ev > 0
            and simulated_terminal_equity > v_data["simulated_best_equity_usd"]
        ):
            v_data["simulated_best_equity_usd"] = round(simulated_terminal_equity, 2)
            v_data["active_champion_strategy"] = strategy_name
            v_data["best_oos_net_ev_per_trade"] = round(oos_net_ev, 6)
            v_data["best_oos_calmar"] = round(calmar_ratio, 3)

        pct = min(100.0, (v_data["live_verified_equity_usd"] / target) * 100.0)
        v_data["percent_to_target"] = round(pct, 4)
        if v_data["live_verified_equity_usd"] >= target:
            v_data["status"] = "REACHED"

        both_reached = (
            tracker["venues"]["kalshi"]["live_verified_equity_usd"] >= target
            and tracker["venues"]["polymarket_us"]["live_verified_equity_usd"] >= target
        )
        tracker["close_allowed"] = both_reached
        tracker["status"] = "COMPLETE" if both_reached else "ACTIVE_UNTIL_REACHED"
        TRACKER_PATH.write_text(json.dumps(tracker, indent=2) + "\n", encoding="utf-8")

    cleanup_scratch()
    return entry
```

### 11.3 Paired Sigma Modules (Keep in `/opt/HydrogenBot/scripts/` & `experiments/`)
- `experiments/sigma_research_queue.json` (`EXP-001` LightGBM OFI + Microprice, `EXP-002` Kalman + Hurst, `EXP-003` Bayesian Fractional Kelly + correlation haircut, `EXP-004` Kalshi vs. Polymarket US lead-lag).
- `scripts/zst_stream_loader.py` (dual-mode `rclone` + TeraBox PCS API `.zst`/`.tar.zst` streaming loader, `512 MB` LRU cap at `/tmp/sigma-scratch/zst_cache`, secrets read from env only).
- `scripts/sigma_parallel_runner.py` (bounded `ProcessPoolExecutor`, tiered Kelly & order-book depth caps, `+25%` slippage stress gate, newline fix `"\n"` on `QUEUE_PATH.write_text`).
- `scripts/sigma_research_replenisher.py` (evolutionary `±10%` winner mutation, web-research inbox consumption, SHA-256 deduplication, halts only when both Kalshi & Polymarket US hit `$3,250,000`).

---

## 12. Canonical MemPalace Logstream, Exact Read-Back & Knowledge Graph Schema

- **Canonical DB:** `/var/lib/superbot/mempalace/logstream.sqlite3`
- **Write Rule:** ALWAYS append via CLI with explicit `--from-agent <greek_name>` (**NEVER raw SQLite INSERT/UPDATE**). Sigma appends with `--to-agent orchestrator`.
  ```bash
  /usr/local/bin/mempalace logstream append --json \
    --stream project/hydrogenbot \
    --room coordination \
    --from-agent <greek_name> \
    --to-agent orchestrator \
    --type status.update \
    --corr <corr_id> \
    --topic <topic> \
    --body "<summary>"
  ```
- **Exact Read-Back Rule:** Verify EVERY posted event strictly via fixed-string match on the exact returned `event_id` — **NEVER** `grep -E "evt_...|agent_name"`:
  ```bash
  /usr/local/bin/mempalace logstream list \
    --stream project/hydrogenbot \
    --room coordination \
    --limit 300 | grep -F "<exact_event_id>"
  ```
- **KG-Edge Schema:** `(web_source -> feature_formula -> sweep_id/data_window/n/venue -> cross-print_ratio/fees/net_PnL/PF/max_DD/ending_equity -> regime/asset -> verdict candidate|rejected|tombstoned)`.

---

## 13. Trading, Calibration, Runtime Bug Fixes & Safety Locks

- **Live Execution Locks:** `DRY_RUN=true`; both `CONFIRM_LIVE` flags remain `false`; **ZERO live orders**.
- **Soak Protection:** Protect G7 Kalshi dry soak (`PID 3469007`, ends `2026-12-30 20:17:37Z`).
- **Calibration Gate:** `PLATT_CALIBRATION_ENABLED=False` until a strictly leakage-free holdout (`n >= 100`) beats raw Brier `0.2143` (leaked Platt `0.2120` tombstoned; leakage-free OOS was `0.2219`).
- **Numerical Hygiene:**
  - `signals.py:platt_scale()`: check `math.isfinite(prob)` **BEFORE** clamping into `[1e-6, 1 - 1e-6]` so NaN/Inf fall back to `0.5`.
  - `scripts/continuous_ml_trainer.py:brier_score()`: remove duplicate `dp` line and guard with `math.isfinite(dp)`.
- **Auto-Reset Ruin Fix:** `poly_us_trader.py:reset_state()` keeps `epoch_peak_equity` scoped strictly to the current epoch (`initial_cash`) for the ruin trigger; lifetime `peak_equity` is reporting-only (fixes infinite `epoch_id=114` / `max_drawdown=90.16` loop).
- **Trader Hygiene:** Bind local `state = get_state()` in `trader.py:_refresh_stale_book_ts()`; pass `live=not config.DRY_RUN` and move `state.last_series_fee_refresh = time.time()` inside `try:` in `trader.py:_refresh_series_fee_models()`.
- **Heartbeat vs. Exposure Interlock (CRITICAL):** **DO NOT alter** either `2.0s` `shared_exposure.db` snapshot loop (`start_kalshi_snapshot_publish_loop` / Poly `_snapshot_loop`; interlock requires `< 5.0s` freshness). Throttle **ONLY** `mempalace_bridge.py:heartbeat()` via `MEMPALACE_HEARTBEAT_INTERVAL_S=900`.

---

## 14. Git, QA (`Chi` `flock` Lock), Hermes R332 Wake & Offline Qlib Governance

- **Baseline Published HEAD:** `6f5e886` (prior: `f503829` auto-reset, `ad50221`).
- **Git Rules:** NO destructive git (`reset --hard`, `push --force`, `clean -fd`). Explicit-path staging ONLY. Append-only `TASK_LEDGER.MD`. Push via `git push origin HEAD:main` and verify `git ls-remote origin refs/heads/main` matches local `HEAD`.
- **QA Lock:** all 24 subagents run focused pytest ONLY via `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>` (FIFO bounded wait, duplicate-run suppression); after tests pass, commit and push only the locked paths via `python3 tools/subagent_commit_push.py`.
- **Hermes & Qlib:** Keep Hermes R332 wake active. Run Qlib strictly offline in its dedicated venv (`>= 5435523`, never PyPI `0.9.7`, never imported into the trading hot path).

---

## 15. Comprehensive Engineering Roadmap & Further Improvements (20 Upgrades)

1. **OAK Tier-2 Failover Live Telemetry Panel:** Expose per-provider state (`CLOSED`/`OPEN`/`HALF_OPEN`), `total_429s`, `ewma_latency_ms`, and `hop_count` inside `swarm_telemetry.py` while clearly tagging `kappa` (`MONO:copilot-cli`) and `gamma` (`MONO:github-mcp`).
2. **Pre-Flight Patch Gate & Auto-Rebase Routing:** Require `sha256sum` match + `git apply --check RC=0` on every incoming patch; auto-route `RC=128` corrupt diffs to a rebase task before staging.
3. **Wire Existing `rate_limit.py` Primitives:** Connect `TokenBucket`, `RateLimiter`, and `Backoff` in runtime HTTP paths alongside OAK's jittered dispatch stagger (`150–400ms`).
4. **Automated Drift & Consistency Detector:** Compare local `HEAD`, `git ls-remote origin refs/heads/main`, deployed `/opt/hydrogenbot` SHA, and latest `TASK_LEDGER.MD` entry every audit cycle; alert MemPalace on mismatch.
5. **Pytest Global-State Isolation Migration:** Migrate the 169 bare `config.* =` mutations across 10 test files (top: `test_momentum_maker_e2e.py=56`, `test_bs_calibration_rolling.py=50`, `test_risk.py=24`, `test_dryrun_growth_sim.py=18`, `test_observability.py=6`) to `monkeypatch.setattr`.
6. **Verified MemPalace Append Wrapper:** Enforce required fields (`corr`, `topic`, `from_agent`, `to_agent`, `type`), capture `event_id`, run `grep -F "<exact_event_id>"`, exit non-zero on failure.
7. **Immutable SHA-256 Tape Manifest:** Checksum every Terabox `.zst` / `book_*` archive before heavy sweeps for bit-for-bit reproducibility.
8. **Crash/Reboot Idempotency Hook:** Check `corr_id` + `task.result` + git commit marker before respawning orphaned tasks from `/run/hydrogenbot/respawn_queue.json`.
9. **ZRAM/RAM Early-Warning Throttle:** Pause new heavy Python subprocesses (never heartbeats) when free RAM `< 1536 MB` or ZRAM `> 82.0%`.
10. **Shadow-Mode Calibration JSONL Audit:** Log raw prob, candidate Platt prob, outcome, rolling Brier, `n`, and leakage-guard timestamps.
11. **Copilot Relay SLA & Idempotent Dead-Letter Queue:** Queue failed MCP coordination notes and flush via GitHub Issue/PR relay with correlation IDs.
12. **Per-Slot SLO Scorecard:** Track completions/h, median latency, 429s, stale recoveries, and patch failure rate; auto-rotate chronic failing templates to diagnostic sub-tasks.
13. **Deterministic Chaos / Fault-Injection Smoke Suite:** In an isolated temp dir, simulate worker `SIGKILL`, `logstream.jsonl` inode swap, HTTP `429` burst, and low-RAM throttle to verify recovery before a real outage.
14. **Content-Addressable Provenance Manifest:** Link `sha256(diff) -> corr_id -> chi_pytest_log_hash -> mempalace_event_id -> origin/main SHA`.
15. **Two-Stage Promotion Gate Ledger:** `DRY → Shadow → Candidate → Orchestrator Approval` with explicit numeric exit criteria at every stage.
16. **Dead-Man Switch & Compaction-Safe Resume Pointer:** Alert Orchestrator if any active slot holds a lock past `TASK_ORPHAN_SEC=300` without progress; embed active PIDs, locks, and `corr_id`s in every checkpoint.
17. **Boot-Time Dependency & Environment Lock Check:** Verify Python/numpy versions, offline Qlib commit `>= 5435523`, and zero PyPI `qlib 0.9.7` contamination.
18. **Per-Series Correlated Liquidity Risk Budget:** Cap overlapping BTC/ETH expiry-window exposure during volatility spikes.
19. **Empirical Depth-Weighted Fill-Probability Curve:** Replace static single-ratio fill assumptions with depth-weighted queue-position decay curves bounded around `0.301` cross/print.
20. **Automated Candidate Dossier Packager:** Bundle D4–D9 outputs, leave-one-window-out sensitivity, bootstrap CIs, sim-to-dry-run parity audit, and exact MemPalace event IDs whenever submitting a candidate to the Orchestrator for approval.
21. **Parent-Session Tree Auto-Repair:** During every `30s` audit cycle (`greek-slot-scheduler-audit.timer`), verify all 24 Greek sessions report `parentID == ORCHESTRATOR_SID`; flag or re-attach any detached `parentID=None` orphans immediately so the UI subagent drawer stays complete.
22. **Pinned Orchestrator Session ID Registry:** Write the active Orchestrator session ID atomically to `/run/hydrogenbot/orchestrator_session_id` on startup so reboots and `greek-slot-scheduler.service` restarts never lose the parent-child tree anchor.
23. **Live SSE Reasoning-Stream Health Check:** Subscribe briefly (non-blocking) to OpenCode's SSE event stream (`/event`) to verify each `prompt_async` subagent actually emits token/reasoning deltas rather than stalling silently at HTTP 202.
24. **Aligned Subagent Auto-Compaction Budgets:** Tune `compaction.auto: true` + `compaction.prune: true` with conservative per-child context thresholds so all 24 child subagents sharing host RAM stay lean and compact before triggering ZRAM pressure.
25. **Per-Subagent Token & Cost Rollup in Telemetry:** Aggregate prompt/completion tokens, cache-hit rate, and OAK provider hop counts per Greek child session inside `swarm_telemetry.py` so runaway loops or expensive failover hops stand out immediately.
26. **Hot-Reloadable OAK Failover Config:** Support `SIGHUP` / mtime-based reload of provider RPM limits, cooldowns, and weights from `/opt/HydrogenBot/scheduler/oak_providers.json` without restarting `greek-slot-scheduler.service` or dropping any of the 24 live child subagent streams.

---

## 16. Tombstoned Strategies & Prohibited Actions

- Taker lag-arb, A3 1-tick cap widen, `PER_TRADE_PCT` bump
- Naive 5 bps jump-size cancel-ahead, 40–49c band (`n=7`), self-price basis derivations
- Qlib in trading hot path or installing PyPI `qlib 0.9.7`
- Leaked Platt calibration Brier `0.2120`
- 54,000-cell over-stratified micro-grids
- Hardcoding `paths_overlap()` to `return False`
- Spawning unguarded `nohup python3 agent_worker_loop.py &` 30s subprocess heartbeat loops
- Asset-only fallback matching in `d6_cross_venue.py` when `expiry_from_ticker()` returns `None`
- Routing `kappa` or `gamma` through the OAK Tier-2 Failover Loop Chain (they are permanent mono-providers)
- Spawning detached `parentID=None` Greek worker sessions outside the HydrogenBot Orchestrator's parent session
- Deleting reusable simulator scripts (`tools/edge_search/*.py`) during scratch cleanup
- Changing either `2.0s` `shared_exposure.db` snapshot loop to `15 min`
- Combining `event_id|agent_name` in MemPalace read-back greps
- Raw SQLite inserts into `/var/lib/superbot/mempalace/logstream.sqlite3`
- Destructive git commands or echoing raw secrets anywhere

---

## 17. End-to-End Deployment, Verification & Acceptance Checklist

1. **Syntax & Config Checks:**
   ```bash
   jq empty ~/.config/opencode/opencode.json
   python3 -m py_compile /opt/HydrogenBot/scheduler/oak_tier2_failover.py /opt/HydrogenBot/scripts/generate_greek_oak_agents.py /opt/HydrogenBot/scripts/worktree_lifecycle.py /opt/HydrogenBot/scripts/sigma_ledger.py
   ```
2. **Generate 24 Agents & Verify Provider Split:**
   - Run `python3 /opt/HydrogenBot/scripts/generate_greek_oak_agents.py`.
   - Run `python3 /opt/HydrogenBot/scheduler/oak_tier2_failover.py` and confirm:
     - `kappa: ['copilot-cli']`
     - `gamma: ['github-mcp']`
     - `sigma` (and all other 21 lanes): full 7-provider OAK Tier-2 Failover Loop Chain.
3. **Host Stack & Timers:**
   - Verify `zram-swap.service`, `opencode-headless.service`, `greek-slot-scheduler.service`, `greek-slot-scheduler-audit.timer`, `hbot-backlog-watcher.service`, and `hb-worktree-reaper.timer` are all `active`.
   - Confirm `swapon --show` lists `/dev/zram0` (`4 GB` LZ4).
4. **24/24 UI Visibility & Uniqueness:**
   - Verify `verify_24_subagents_ui.py` confirms all 24 Greek sessions have `parentID == <ORCHESTRATOR_SESSION_ID>`, `directory="/opt/HydrogenBot"`, and titled `"<Greek> [<n>/24] — <TASK_ID>"` inside the Orchestrator's parent session.
   - Confirm `RUNNING=24`, `IDLE=0`, `len(set(task_ids)) == 24`, and `0` pairwise `paths_overlap()` collisions.
5. **Sigma Readiness & Dual-Venue Tracking:**
   - Confirm `d6_cross_venue.py` passes fixture test (no asset-only mismatch when `exp is None`).
   - Confirm `sigma_milestone_tracker.json` shows `close_allowed: false` and tracks both `kalshi` and `polymarket_us` independently toward `$3,250,000`.
6. **Final MemPalace Confirmation:**
   - Append deployment confirmation via CLI (`--from-agent orchestrator`) and verify with `grep -F "<exact_event_id>"`.



---


## Part IV — Embedded Complete Universal MemPalace Collaboration & MCP Directive


# HYDROGENBOT UNIVERSAL MEMPALACE COLLABORATION & MCP ACCESS DIRECTIVE (v1)

> **Document Status:** Canonical Master Specification for Inter-Agent Communication, Universal MemPalace MCP Visibility, Knowledge Logging & Room/Wing Collaboration.
> **Companion Specification:** `HYDROGENBOT_MASTER_DIRECTIVE_V6_OAK_FAILOVER.md`
> **Effective Date:** 2026-12-30
> **Applies To:** ALL 24 Greek subagents (`alpha`–`omega`), **HydrogenBot Orchestrator**, **Hermes**, and any future agent/subagent deployed on this inference server.
> **Core Mandate:** Make it **effortless, zero-friction, standardized, and actively encouraged** for **any agent or subagent to log knowledge and communicate directly with any other agent or subagent** via MemPalace MCP tools, rooms, personal wings, shared brain index, direct messages, broadcasts, and topic group chats.
> **Non-Negotiable MCP Visibility Rule:** **`mempalace_*: true` MUST remain universally enabled and visible in EVERY agent's toolset** — global `opencode.json`, Orchestrator, Hermes, all 22 OAK Tier-2 Failover lanes, **AND** both permanent mono-provider stewards (`kappa` & `gamma`). **Never hide MemPalace MCP tools from any agent.**

---

## Table of Contents

1. [Core Philosophy & Universal Rules](#1-core-philosophy--universal-rules)
2. [Universal MemPalace MCP Visibility Contract & Auto-Enabler Script](#2-universal-mempalace-mcp-visibility-contract--auto-enabler-script)
3. [Canonical Room, Wing, Direct Message & Group-Chat Topology](#3-canonical-room-wing-direct-message--group-chat-topology)
4. [Complete 26-Agent Server Directory (`agent_directory.json`)](#4-complete-26-agent-server-directory-agent_directoryjson)
5. [Message-Type Contract, Threading & Knowledge Graph Schema](#5-message-type-contract-threading--knowledge-graph-schema)
6. [Complete Universal Messaging Helper (`/opt/HydrogenBot/scripts/mp_chat.py`)](#6-complete-universal-messaging-helper-opthydrogenbotscriptsmp_chatpy)
7. [Event-Driven Live Wake Router (`/opt/HydrogenBot/scripts/mempalace_wake_router.py`)](#7-event-driven-live-wake-router-opthydrogenbotscriptsmempalace_wake_routerpy)
8. [Systemd Unit & Operational Wiring](#8-systemd-unit--operational-wiring)
9. [Daily Wing Health, Collaboration Digest & Silent-Slot Monitor (`mp_wing_digest.py`)](#9-daily-wing-health-collaboration-digest--silent-slot-monitor-mp_wing_digestpy)
10. [Cross-Compaction Context Hydration & Playbooks](#10-cross-compaction-context-hydration--playbooks)
11. [Concrete Everyday Collaboration Examples](#11-concrete-everyday-collaboration-examples)
12. [20 Further Improvements & Recommendations](#12-20-further-improvements--recommendations)
13. [Safety Locks, Secret Redaction & Prohibited Actions](#13-safety-locks-secret-redaction--prohibited-actions)
14. [End-to-End Verification & Acceptance Checklist](#14-end-to-end-verification--acceptance-checklist)

---

## 1. Core Philosophy & Universal Rules

### 1.1 Zero-Friction Open Peer-to-Peer Mesh
- **Anyone can talk to anyone:** Any agent (`alpha`–`omega`, `orchestrator`, `hermes`, or any newly added worker) is **explicitly encouraged** to message, ask questions, share discoveries, warn peers about broken fixtures or `429` bursts, request reviews, and coordinate handoffs across MemPalace rooms, personal wings, direct messages (`from -> to`), and group broadcasts (`from -> *`).
- **Collaborate first, duplicate never:** Before launching a non-trivial investigation, bug fix, or web search, check your unread inbox and the relevant room so two slots never solve the exact same problem twice.
- **Log knowledge while it's fresh:** Whenever you verify a root cause, discover a gotcha, implement a web-search finding, pass/fail a backtest sweep, or produce a reusable script, record it immediately in MemPalace (your personal wing + the matching topic room + a Knowledge Graph edge when applicable).

### 1.2 Preserved Approval & Governance Boundaries
- **Open collaboration ≠ bypassed approvals:** Every agent is completely free to collaborate technically with **Hermes** and all 24 peers. However, **Sigma (and all HydrogenBot research/execution lanes) MUST still request formal approvals, escalations, money-path, and security verdicts from the HydrogenBot Orchestrator (NOT Hermes).**
- **V6 Topology Preserved:**
  - All 24 Greek sessions remain child subagents nested directly under the HydrogenBot Orchestrator's `parentID` on `http://127.0.0.1:4096` (`directory = "/opt/HydrogenBot"`).
  - **`kappa`** stays permanent mono-provider **`copilot-cli`** (Local Repo Steward) — **WITH full MemPalace MCP access enabled**.
  - **`gamma`** stays permanent mono-provider **`github-mcp`** (Remote Repo Steward) — **WITH full MemPalace MCP access enabled**.
  - **All other 22 Greek subagents + Orchestrator** run on the **OAK Tier-2 Failover Loop Chain** — **WITH full MemPalace MCP access enabled**.
  - **all 24 subagents** take turns on the **shared `flock` pytest lock** (`python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`).

### 1.3 Canonical Storage & Integrity Rules
- **Canonical DB:** `/var/lib/superbot/mempalace/logstream.sqlite3`
- **Write Rule:** Write **ONLY** via MemPalace MCP tools or the official CLI (`/usr/local/bin/mempalace logstream append --json ...` with explicit `--from-agent <name>`). **NEVER** run raw SQLite `INSERT`/`UPDATE` statements against `logstream.sqlite3`.
- **Mandatory Exact Read-Back Rule:** Every posted completion, handoff, verdict, or KG edge MUST be verified via fixed-string match on the exact returned `event_id` — **NEVER** `grep -E "evt_...|agent_name"`:
  ```bash
  /usr/local/bin/mempalace logstream list \
    --stream project/hydrogenbot \
    --room <room> \
    --limit 300 | grep -F "<exact_event_id>"
  ```
- **Zero Secret Leakage:** Never store API keys, `BW_SESSION`, `GH_TOKEN`, `GITHUB_TOKEN`, `TERABOX_BDUSS`, `TERABOX_NDUS`, `.env` values, or plaintext credentials anywhere in MemPalace.

---

## 2. Universal MemPalace MCP Visibility Contract & Auto-Enabler Script

### 2.1 Non-Negotiable MCP Access Policy
In `~/.config/opencode/opencode.json` (and any project-level `opencode.json` under `/opt/HydrogenBot/`):
1. **Global `tools`:** MUST include `"mempalace_*": true` (NEVER `false` — unlike raw `copilot-cli_*` or `github_*`, **MemPalace MCP tools must remain visible to the Orchestrator AND every subagent at all times**).
2. **Per-agent frontmatter (`.opencode/agents/*.md`):** Every single one of the 24 Greek agent files (`alpha.md` through `omega.md`, **including `gamma.md` and `kappa.md`**) plus Orchestrator and Hermes profiles MUST declare:
   ```yaml
   tools:
     mempalace_*: true
   ```
3. **Graceful MCP + CLI Dual Access:** Agents should use **MemPalace MCP tools natively** whenever available in their tool drawer (for rich wing search, KG traversal, memory recall, and room reads/writes), with `/opt/HydrogenBot/scripts/mp_chat.py` and `/usr/local/bin/mempalace` CLI always available as rock-solid deterministic fallbacks for bash scripts and automated hooks.

### 2.2 Auto-Enabler & Auditor (`/opt/HydrogenBot/scripts/enable_mempalace_mcp_all.py`)
Run this script after any config edit or agent regeneration to guarantee 100% universal MemPalace MCP visibility across the entire server (creates timestamped `.bak.<epoch>` backups before editing):

```python
#!/usr/bin/env python3
"""
enable_mempalace_mcp_all.py
Guarantees MemPalace MCP tools (`mempalace_*`) are visible and enabled across:
- ~/.config/opencode/opencode.json (global + every agent entry)
- /opt/HydrogenBot/opencode.json (if present)
- All 24 /opt/HydrogenBot/.opencode/agents/<greek>.md files (including kappa & gamma)

Never modifies provider mono-locks for kappa (copilot-cli) or gamma (github-mcp).
Never prints secret values or env vars.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path

GREEKS = [
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
    "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "sigma",
    "tau", "upsilon", "phi", "chi", "psi", "omega",
]

CONFIG_CANDIDATES = [
    Path.home() / ".config" / "opencode" / "opencode.json",
    Path("/opt/HydrogenBot/opencode.json"),
]
AGENTS_DIR = Path("/opt/HydrogenBot/.opencode/agents")
MCP_PATTERN_KEY = "mempalace_*"


def _backup(path: Path, epoch: int) -> Path:
    bak = path.with_name(f"{path.name}.bak.{epoch}")
    shutil.copy2(path, bak)
    return bak


def patch_opencode_json(cfg_path: Path, epoch: int, dry_run: bool) -> dict:
    report = {"path": str(cfg_path), "exists": cfg_path.exists(), "changed": False}
    if not cfg_path.exists():
        return report

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    changed = False

    # 1. Global tools visibility
    tools = raw.setdefault("tools", {})
    if tools.get(MCP_PATTERN_KEY) is not True:
        tools[MCP_PATTERN_KEY] = True
        changed = True

    # 2. Verify mempalace MCP server isn't explicitly disabled
    mcp_servers = raw.get("mcp", {}).get("servers", {})
    for srv_name, srv_cfg in mcp_servers.items():
        if "mempalace" in srv_name.lower() and isinstance(srv_cfg, dict):
            if srv_cfg.get("enabled") is False:
                srv_cfg["enabled"] = True
                changed = True

    # 3. Per-agent tool visibility (global + all 24 Greeks + orchestrator + hermes)
    agents = raw.setdefault("agent", {})
    for name in list(agents.keys()) + GREEKS + ["orchestrator", "hermes"]:
        entry = agents.get(name)
        if not isinstance(entry, dict):
            continue
        atools = entry.setdefault("tools", {})
        if atools.get(MCP_PATTERN_KEY) is not True:
            atools[MCP_PATTERN_KEY] = True
            changed = True

    report["changed"] = changed
    if changed and not dry_run:
        bak = _backup(cfg_path, epoch)
        report["backup"] = str(bak)
        cfg_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return report


def patch_agent_markdown(md_path: Path, epoch: int, dry_run: bool) -> dict:
    report = {"path": str(md_path), "exists": md_path.exists(), "changed": False}
    if not md_path.exists():
        return report

    text = md_path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return report

    end_idx = text.find("\n---\n", 4)
    if end_idx == -1:
        return report

    front = text[4:end_idx]
    body = text[end_idx + 5:]
    new_front = front

    if re.search(r"^\s*mempalace_\*:\s*false\b", front, flags=re.M):
        new_front = re.sub(
            r"^(\s*)mempalace_\*:\s*false\b",
            r"\1mempalace_*: true",
            front,
            flags=re.M,
        )
    elif not re.search(r"^\s*mempalace_\*:\s*true\b", front, flags=re.M):
        if re.search(r"^tools:\s*$", front, flags=re.M):
            new_front = re.sub(
                r"^(tools:\s*\n)",
                r"\1  mempalace_*: true\n",
                front,
                count=1,
                flags=re.M,
            )
        else:
            new_front = front.rstrip() + "\ntools:\n  mempalace_*: true\n"

    if new_front != front:
        report["changed"] = True
        if not dry_run:
            bak = _backup(md_path, epoch)
            report["backup"] = str(bak)
            md_path.write_text(f"---\n{new_front}\n---\n{body}", encoding="utf-8")
    return report


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    epoch = int(time.time())
    results = []

    for cfg in CONFIG_CANDIDATES:
        results.append(patch_opencode_json(cfg, epoch, dry_run))

    if AGENTS_DIR.exists():
        for greek in GREEKS:
            results.append(patch_agent_markdown(AGENTS_DIR / f"{greek}.md", epoch, dry_run))

    changed = [r for r in results if r["changed"]]
    missing = [r for r in results if not r["exists"]]
    print(json.dumps({
        "dry_run": dry_run,
        "checked": len(results),
        "changed": len(changed),
        "missing": len(missing),
        "details": changed,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

---

## 3. Canonical Room, Wing, Direct Message & Group-Chat Topology

### 3.1 Three-Layer Memory & Communication Model
1. **Personal Wings (`alpha`–`omega`, `orchestrator`, `hermes`):**
   - Private-first structured notebook per agent storing verified discoveries, script paths, checkpoint summaries, compaction resume pointers, and reusable code references (never raw secrets).
2. **Topic Group Rooms (`stream: project/hydrogenbot`):**
   - Shared real-time collaboration channels where ANY agent can read, post, thread replies, and collaborate without noise drowning out critical alerts.
3. **Shared Brain Index:**
   - Curated, verified cross-agent knowledge promoted from personal wings and rooms once backed by tests, OOS results, or code commits.

### 3.2 Standardized Group Rooms Matrix

| Room Name | Purpose | Primary Participants | Escalation SLA |
| :--- | :--- | :--- | :---: |
| `coordination` | Cross-lane handoffs, wave sync, task dependencies, broadcasts (`-> *`) | All 26 agents | `10 min` |
| `research` | Web-search findings, formulas, Kalshi + Polymarket US backtests, KG edges | `sigma`, research lanes, `orchestrator`, `hermes` | `30 min` |
| `repo-local` | Linked worktrees (`/tmp/hb-worktrees/`), rebases, secret scans, commits, `ls-remote` pushes | `@kappa` + all lanes | `10 min` |
| `repo-remote` | GitHub issues, PRs, reviews, Actions CI, `copilot`-env cloud agent callbacks | `@gamma` + all lanes | `15 min` |
| `qa-pytest` | Serialized `flock` pytest runs, failure repros, fixture migrations | `@chi` + all lanes | `10 min` |
| `infra-ops` | ZRAM, systemd, OAK Tier-2 failover hops, HTTP 429 bursts, disk/RAM alerts, UI visibility | `orchestrator`, ops lanes, `hermes` | `5 min` |
| `approvals` | Formal approval requests & verdicts (`to: orchestrator` ONLY) | `sigma` & all lanes ↔ `orchestrator` | `15 min` |
| `incidents` | Crashes, corrupt diffs, stale locks, unacked handoffs `>10m`, drift mismatches, secret hits | `orchestrator`, `hermes`, all lanes | `5 min` |
| `copilot-relay` | Coordination summaries synced via bidirectional GitHub Copilot MCP bridge | `gamma`, `kappa`, `orchestrator` | `30 min` |
| `broadcast` | High-signal server-wide announcements (new directives, tombstones, freeze/resume) | `orchestrator` / `hermes` → `*` | Immediate |

---

## 4. Complete 26-Agent Server Directory (`/opt/HydrogenBot/config/agent_directory.json`)

Every agent discovers peers, specialties, wings, rooms, and provider policies from this single registry:

```json
{
  "schema_version": "1.0",
  "stream": "project/hydrogenbot",
  "canonical_db": "/var/lib/superbot/mempalace/logstream.sqlite3",
  "mcp_policy": "MEMPALACE_ENABLED_FOR_ALL",
  "approval_authority": "orchestrator",
  "rooms": [
    "coordination", "research", "repo-local", "repo-remote", "qa-pytest",
    "infra-ops", "approvals", "incidents", "copilot-relay", "broadcast"
  ],
  "agents": {
    "orchestrator": { "slot": 0,  "wing": "orchestrator", "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Swarm Coordinator & Approval Authority", "rooms": ["*"] },
    "hermes":       { "slot": -1, "wing": "hermes",       "provider": "SERVER_AGENT",            "mcp_mempalace": true, "role": "R332 Wake & Cross-System Collaborator", "rooms": ["coordination", "research", "infra-ops", "incidents", "broadcast"] },
    "alpha":        { "slot": 1,  "wing": "alpha",        "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Core Specialist Lane", "rooms": ["coordination", "research", "infra-ops"] },
    "beta":         { "slot": 2,  "wing": "beta",         "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Core Specialist Lane", "rooms": ["coordination", "research", "repo-local"] },
    "gamma":        { "slot": 3,  "wing": "gamma",        "provider": "MONO:github-mcp",         "mcp_mempalace": true, "role": "Permanent Remote Repo Steward (PRs/Issues/CI)", "rooms": ["coordination", "repo-remote", "copilot-relay", "incidents"] },
    "delta":        { "slot": 4,  "wing": "delta",        "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Core Specialist Lane", "rooms": ["coordination", "research", "qa-pytest"] },
    "epsilon":      { "slot": 5,  "wing": "epsilon",      "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Core Specialist Lane", "rooms": ["coordination", "research", "infra-ops"] },
    "zeta":         { "slot": 6,  "wing": "zeta",         "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Audit / Patch Pre-Staging Lane", "rooms": ["coordination", "repo-local", "incidents"] },
    "eta":          { "slot": 7,  "wing": "eta",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Latency & Telemetry Lane", "rooms": ["coordination", "infra-ops"] },
    "theta":        { "slot": 8,  "wing": "theta",        "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "ML / Calibration Tests Lane", "rooms": ["coordination", "research", "qa-pytest"] },
    "iota":         { "slot": 9,  "wing": "iota",         "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Bracket & Risk Audit Lane", "rooms": ["coordination", "research", "incidents"] },
    "kappa":        { "slot": 10, "wing": "kappa",        "provider": "MONO:copilot-cli",        "mcp_mempalace": true, "role": "Permanent Local Repo Steward (Worktrees/Git/Secrets)", "rooms": ["coordination", "repo-local", "copilot-relay", "incidents"] },
    "lambda":       { "slot": 11, "wing": "lambda",       "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Retention & VPIN Features Lane", "rooms": ["coordination", "research", "repo-local"] },
    "mu":           { "slot": 12, "wing": "mu",           "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Heartbeat Throttle & Perf Lane", "rooms": ["coordination", "infra-ops"] },
    "nu":           { "slot": 13, "wing": "nu",           "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "ML Hygiene & G7 Soak Monitor Lane", "rooms": ["coordination", "research", "infra-ops"] },
    "xi":           { "slot": 14, "wing": "xi",           "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Docs & Copilot MCP Bridge Lane", "rooms": ["coordination", "copilot-relay", "repo-remote"] },
    "omicron":      { "slot": 15, "wing": "omicron",      "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Trainer & Platt Calibration Lane", "rooms": ["coordination", "research", "qa-pytest"] },
    "pi":           { "slot": 16, "wing": "pi",           "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Holdout & Monkeypatch Lane", "rooms": ["coordination", "research", "qa-pytest"] },
    "rho":          { "slot": 17, "wing": "rho",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Signals & Adapter Parity Lane", "rooms": ["coordination", "research", "repo-local"] },
    "sigma":        { "slot": 18, "wing": "sigma",        "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Dual-Venue $10k->$3.25M Backtest Engine (Kalshi+PolyUS)", "rooms": ["coordination", "research", "qa-pytest", "approvals", "incidents"] },
    "tau":          { "slot": 19, "wing": "tau",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Retention Hardening & Cleanup Lane", "rooms": ["coordination", "repo-local", "infra-ops"] },
    "upsilon":      { "slot": 20, "wing": "upsilon",      "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Rate-Limit Wiring & Backoff Lane", "rooms": ["coordination", "infra-ops", "qa-pytest"] },
    "phi":          { "slot": 21, "wing": "phi",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Feature Engineering & Edge Support Lane", "rooms": ["coordination", "research"] },
    "chi":          { "slot": 22, "wing": "chi",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "SOLE flock pytest Runner", "rooms": ["coordination", "qa-pytest", "incidents"] },
    "psi":          { "slot": 23, "wing": "psi",          "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "Champion Board & Telemetry Lane", "rooms": ["coordination", "research", "infra-ops"] },
    "omega":        { "slot": 24, "wing": "omega",        "provider": "OAK_TIER2_FAILOVER_LOOP", "mcp_mempalace": true, "role": "CI / Audit / Drift Verification Lane", "rooms": ["coordination", "qa-pytest", "repo-remote", "incidents"] }
  }
}
```

---

## 5. Message-Type Contract, Threading & Knowledge Graph Schema

### 5.1 Standardized Message Types

| `type` | When to Use | Triggers Wake? | Requires Ack? |
| :--- | :--- | :---: | :---: |
| `question` | Asking another agent for context, code location, or verification | Yes | Yes (`10m`) |
| `answer` | Direct reply to a `question` (carries `reply_to`) | Yes | No |
| `task.handoff` | Handing a branch, diff, or test request to the next owner | Yes | Yes (`10m`) |
| `finding` | Verified root cause, bug discovery, or web-search implementation result | Optional (`@mention`) | No |
| `kg.edge` | Structured research lineage edge | No | No |
| `blocker` | Concrete obstacle with exact error/PID/path requesting help or reroute | Yes | Yes (`10m`) |
| `approval.request` | Formal approval request (`to: orchestrator` ONLY) | Yes | Yes (`15m`) |
| `approval.verdict` | Orchestrator decision (`approved` \| `rejected` \| `revise`) | Yes | No |
| `status.update` | Concise milestone checkpoint (never spam every loop tick) | No | No |
| `incident` | Outage, drift mismatch, secret-scan hit, OOM/ZRAM alert, unacked SLA breach | Yes (`orchestrator`) | Yes (`5m`) |

### 5.2 Knowledge Graph Edge Schema
Every research discovery or sweep outcome logged via `kg.edge` follows this exact lineage:
```text
(web_source -> feature_formula -> sweep_id/data_window/n/venue -> cross-print_ratio/fees/net_PnL/PF/max_DD/ending_equity -> regime/asset -> verdict candidate|rejected|tombstoned)
```

### 5.3 Payload Size & Deduplication Discipline
- **4 KB inline body cap:** Keep messages concise and scannable. Put full logs, diffs, or tables in a file and include `{path, sha256, one_line_summary}`.
- **Hash deduplication:** Repeated identical alerts within `300s` are suppressed automatically by `mp_chat.py` (`suppressed_count=N`).
- **Heartbeat separation:** Throttle routine status heartbeats to `900s` — **NEVER touch the `2.0s` `shared_exposure.db` snapshot loops!**

---

## 6. Complete Universal Messaging Helper (`/opt/HydrogenBot/scripts/mp_chat.py`)

Zero external dependencies (Python 3 stdlib only). Includes:
- **Automatic secret redaction/blocking** (refuses to send raw tokens, PATs, API keys, cookies, or `.env` secrets)
- **Hash-based 5-minute anti-spam deduplication**
- **Strict CLI append** (`/usr/local/bin/mempalace logstream append --json`, never raw SQLite)
- **Automatic exact `grep -F "<exact_event_id>"` read-back verification**
- **Subcommands:** `send`, `broadcast`, `reply`, `inbox`, `tail`, `log-kg`, `who`

```python
#!/usr/bin/env python3
"""
mp_chat.py — Universal MemPalace Collaboration Helper for All 26 Server Agents.

Subcommands:
  send      Direct 1:1 message (alpha -> chi, sigma -> orchestrator, etc.)
  broadcast Group message to '*' in a room
  reply     Threaded reply preserving corr_id + reply_to
  inbox     Unread direct messages, @mentions, and replies since cursor
  tail      Recent room messages
  log-kg    Structured Knowledge Graph edge into `research`
  who       Active agent roster from /opt/HydrogenBot/config/agent_directory.json

Safety guarantees:
- Blocks raw secrets before touching MemPalace.
- Appends ONLY via /usr/local/bin/mempalace CLI (NEVER raw SQLite writes).
- Verifies EVERY posted event with fixed-string grep -F "<exact_event_id>".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

MEMPALACE_BIN = os.environ.get("MEMPALACE_BIN", "/usr/local/bin/mempalace")
DEFAULT_STREAM = os.environ.get("HBOT_MP_STREAM", "project/hydrogenbot")
DIRECTORY_PATH = Path(os.environ.get("HBOT_AGENT_DIR", "/opt/HydrogenBot/config/agent_directory.json"))
CURSOR_DIR = Path(os.environ.get("HBOT_MP_CURSORS", "/run/hydrogenbot/mp_cursors"))
DEDUP_PATH = Path(os.environ.get("HBOT_MP_DEDUP", "/run/hydrogenbot/mp_dedup.json"))

MAX_BODY_BYTES = 4096
DEDUP_WINDOW_SEC = 300

VALID_TYPES = {
    "question", "answer", "task.handoff", "finding", "kg.edge",
    "blocker", "approval.request", "approval.verdict", "status.update", "incident",
}

SECRET_PATTERNS = [
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)\b(BDUSS|ndus|BW_SESSION|GH_TOKEN|GITHUB_TOKEN|API_KEY|SECRET_KEY)\s*[=:]\s*['\"]?[^\s'\"]{12,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{24,}"),
]


def _contains_secret(text: str) -> Optional[str]:
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            return pat.pattern
    return None


def _check_dedup(key_hash: str) -> bool:
    """Returns True if duplicate within DEDUP_WINDOW_SEC."""
    now = time.time()
    cache: Dict[str, float] = {}
    if DEDUP_PATH.exists():
        try:
            cache = json.loads(DEDUP_PATH.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
    cache = {k: v for k, v in cache.items() if now - v < DEDUP_WINDOW_SEC}
    if key_hash in cache:
        return True
    cache[key_hash] = now
    DEDUP_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEDUP_PATH.write_text(json.dumps(cache), encoding="utf-8")
    return False


def _verify_readback(room: str, event_id: str, limit: int = 300) -> bool:
    res = subprocess.run(
        [
            MEMPALACE_BIN, "logstream", "list",
            "--stream", DEFAULT_STREAM,
            "--room", room,
            "--limit", str(limit),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if res.returncode != 0:
        return False
    # Exact fixed-string match on event_id ONLY (NEVER event_id|name!)
    return event_id in res.stdout


def append_and_verify(
    from_agent: str,
    to_agent: str,
    room: str,
    msg_type: str,
    corr: str,
    body: str,
    topic: Optional[str] = None,
    skip_dedup: bool = False,
) -> Dict[str, Any]:
    if msg_type not in VALID_TYPES:
        raise ValueError(f"Invalid type '{msg_type}'. Allowed: {sorted(VALID_TYPES)}")

    if _contains_secret(body):
        raise ValueError("REFUSED: outbound message matched a secret/credential pattern.")

    encoded = body.encode("utf-8")
    if len(encoded) > MAX_BODY_BYTES:
        raise ValueError(
            f"Body too large ({len(encoded)}B > {MAX_BODY_BYTES}B). Write large content to a file and pass path+sha256."
        )

    # Approval routing enforcement for Sigma
    if from_agent.lower() == "sigma" and msg_type == "approval.request" and to_agent.lower() != "orchestrator":
        raise ValueError("Sigma approval.request MUST be addressed to 'orchestrator' (NOT hermes).")

    dedup_hash = hashlib.sha256(f"{from_agent}|{to_agent}|{room}|{msg_type}|{body}".encode("utf-8")).hexdigest()[:16]
    if not skip_dedup and _check_dedup(dedup_hash):
        return {"status": "suppressed_duplicate", "hash": dedup_hash}

    cmd = [
        MEMPALACE_BIN, "logstream", "append", "--json",
        "--stream", DEFAULT_STREAM,
        "--room", room,
        "--from-agent", from_agent.lower(),
        "--to-agent", to_agent.lower(),
        "--type", msg_type,
        "--corr", corr,
        "--topic", topic or room,
        "--body", body,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if res.returncode != 0:
        raise RuntimeError(f"mempalace append failed (rc={res.returncode}): {res.stderr.strip()}")

    payload = json.loads(res.stdout.strip())
    event_id = payload.get("event_id") or payload.get("id") or ""
    if not event_id:
        raise RuntimeError(f"mempalace append returned no event_id: {res.stdout.strip()}")

    verified = _verify_readback(room, event_id)
    if not verified:
        raise RuntimeError(f"Read-back verification FAILED for event_id={event_id} in room={room}")

    return {"status": "sent_verified", "event_id": event_id, "room": room, "to": to_agent, "verified": True}


def _list_room(room: str, limit: int = 120) -> List[str]:
    res = subprocess.run(
        [
            MEMPALACE_BIN, "logstream", "list",
            "--stream", DEFAULT_STREAM,
            "--room", room,
            "--limit", str(limit),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if res.returncode != 0:
        return []
    return [ln for ln in res.stdout.splitlines() if ln.strip()]


def cmd_inbox(args: argparse.Namespace) -> int:
    me = args.agent.lower()
    mention = f"@{me}"
    rooms = [args.room] if args.room else [
        "coordination", "research", "repo-local", "repo-remote",
        "qa-pytest", "infra-ops", "approvals", "incidents", "broadcast",
    ]
    cursor_file = CURSOR_DIR / f"{me}.json"
    seen: List[str] = []
    if cursor_file.exists():
        try:
            seen = json.loads(cursor_file.read_text(encoding="utf-8")).get("seen", [])
        except Exception:
            seen = []
    seen_set = set(seen)
    matches: List[str] = []
    new_seen = list(seen)

    for room in rooms:
        for line in _list_room(room, limit=args.limit):
            evt_m = re.match(r"^(evt_[A-Za-z0-9_]+)", line.strip())
            eid = evt_m.group(1) if evt_m else ""
            if eid and eid in seen_set:
                continue
            low = line.lower()
            if (f"->{me} " in low) or ("->* " in low) or (mention in low):
                matches.append(f"[{room}] {line}")
                if eid:
                    new_seen.append(eid)
                    seen_set.add(eid)

    if args.ack:
        CURSOR_DIR.mkdir(parents=True, exist_ok=True)
        cursor_file.write_text(json.dumps({"seen": new_seen[-500:], "updated_at": time.time()}), encoding="utf-8")

    for m in matches[-args.limit:]:
        print(m)
    print(f"INBOX_COUNT={len(matches)} (agent={me}, ack={args.ack})")
    return 0


def cmd_who(_args: argparse.Namespace) -> int:
    if not DIRECTORY_PATH.exists():
        print(f"ERROR: directory not found at {DIRECTORY_PATH}", file=sys.stderr)
        return 1
    data = json.loads(DIRECTORY_PATH.read_text(encoding="utf-8"))
    for name, info in data.get("agents", {}).items():
        print(f"{info.get('slot', 0):>2} | {name:<12} | {info.get('provider', ''):<24} | mcp={info.get('mcp_mempalace')} | {info.get('role', '')}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Universal MemPalace collaboration CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_send = sub.add_parser("send")
    p_send.add_argument("--from", dest="from_agent", required=True)
    p_send.add_argument("--to", dest="to_agent", required=True)
    p_send.add_argument("--room", default="coordination")
    p_send.add_argument("--type", dest="msg_type", default="question")
    p_send.add_argument("--corr", required=True)
    p_send.add_argument("--topic", default=None)
    p_send.add_argument("--body", required=True)
    p_send.add_argument("--no-dedup", action="store_true")

    p_bc = sub.add_parser("broadcast")
    p_bc.add_argument("--from", dest="from_agent", required=True)
    p_bc.add_argument("--room", default="broadcast")
    p_bc.add_argument("--type", dest="msg_type", default="status.update")
    p_bc.add_argument("--corr", required=True)
    p_bc.add_argument("--topic", default=None)
    p_bc.add_argument("--body", required=True)

    p_rep = sub.add_parser("reply")
    p_rep.add_argument("--from", dest="from_agent", required=True)
    p_rep.add_argument("--to", dest="to_agent", required=True)
    p_rep.add_argument("--reply-to", required=True)
    p_rep.add_argument("--room", default="coordination")
    p_rep.add_argument("--corr", required=True)
    p_rep.add_argument("--body", required=True)

    p_kg = sub.add_parser("log-kg")
    p_kg.add_argument("--from", dest="from_agent", required=True)
    p_kg.add_argument("--corr", required=True)
    p_kg.add_argument("--source", required=True)
    p_kg.add_argument("--formula", required=True)
    p_kg.add_argument("--sweep", required=True)
    p_kg.add_argument("--metrics", required=True)
    p_kg.add_argument("--regime", required=True)
    p_kg.add_argument("--verdict", choices=["candidate", "rejected", "tombstoned"], required=True)

    p_in = sub.add_parser("inbox")
    p_in.add_argument("--agent", required=True)
    p_in.add_argument("--room", default=None)
    p_in.add_argument("--limit", type=int, default=40)
    p_in.add_argument("--ack", action="store_true")

    p_tail = sub.add_parser("tail")
    p_tail.add_argument("--room", default="coordination")
    p_tail.add_argument("--limit", type=int, default=25)

    sub.add_parser("who")

    args = parser.parse_args()
    if args.cmd == "send":
        out = append_and_verify(
            args.from_agent, args.to_agent, args.room, args.msg_type,
            args.corr, args.body, args.topic, skip_dedup=args.no_dedup,
        )
        print(json.dumps(out))
    elif args.cmd == "broadcast":
        out = append_and_verify(
            args.from_agent, "*", args.room, args.msg_type,
            args.corr, args.body, args.topic,
        )
        print(json.dumps(out))
    elif args.cmd == "reply":
        body = f"[reply_to={args.reply_to}] {args.body}"
        out = append_and_verify(
            args.from_agent, args.to_agent, args.room, "answer",
            args.corr, body,
        )
        print(json.dumps(out))
    elif args.cmd == "log-kg":
        body = (
            f"KG_EDGE: ({args.source} -> {args.formula} -> {args.sweep} -> "
            f"{args.metrics} -> {args.regime} -> verdict={args.verdict})"
        )
        out = append_and_verify(
            args.from_agent, "*", "research", "kg.edge",
            args.corr, body, topic="kg-edges", skip_dedup=True,
        )
        print(json.dumps(out))
    elif args.cmd == "inbox":
        return cmd_inbox(args)
    elif args.cmd == "tail":
        for ln in _list_room(args.room, limit=args.limit):
            print(ln)
    elif args.cmd == "who":
        return cmd_who(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

---

## 7. Event-Driven Live Wake Router (`/opt/HydrogenBot/scripts/mempalace_wake_router.py`)

Tails MemPalace rooms cleanly (zero zombie worker loops!), detects direct messages (`to_agent == <greek>`) and `@mentions`, and delivers a lightweight, debounced wake nudge directly into the target child subagent's live OpenCode session via `POST http://127.0.0.1:4096/session/{id}/prompt_async` (with `150–400ms` jitter). Also escalates unacknowledged `question`/`task.handoff`/`blocker` events older than `10 min` into `incidents` for `@orchestrator`:

```python
#!/usr/bin/env python3
"""
mempalace_wake_router.py
Event-driven MemPalace -> OpenCode live child session wake router.
- Wakes target child subagents (alpha–omega) on direct messages & @mentions.
- Uses HTTP POST /session/{id}/prompt_async with debounce + jitter (no 429 storms).
- Escalates unacknowledged questions/handoffs/blockers (>10 min) to `incidents`.
- ZERO raw SQLite writes (reads via CLI, escalates via mp_chat.py).
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Dict, Set

MEMPALACE_BIN = os.environ.get("MEMPALACE_BIN", "/usr/local/bin/mempalace")
OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096").rstrip("/")
SCHED_STATE = Path("/opt/HydrogenBot/scheduler/scheduler_state.json")
ROUTER_STATE = Path("/run/hydrogenbot/mp_wake_router_state.json")
STREAM = "project/hydrogenbot"
ROOMS = [
    "coordination", "research", "repo-local", "repo-remote",
    "qa-pytest", "infra-ops", "approvals", "incidents", "broadcast",
]
POLL_INTERVAL_SEC = 15
DEBOUNCE_SEC = 30
ESCALATE_AFTER_SEC = 600  # 10 min unanswered SLA
GREEKS = {
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta",
    "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "sigma",
    "tau", "upsilon", "phi", "chi", "psi", "omega",
}


def _load_state() -> dict:
    if ROUTER_STATE.exists():
        try:
            return json.loads(ROUTER_STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"seen_ids": [], "last_wake_ts": {}, "pending_ack": {}}


def _save_state(state: dict) -> None:
    ROUTER_STATE.parent.mkdir(parents=True, exist_ok=True)
    state["seen_ids"] = state["seen_ids"][-2000:]
    ROUTER_STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _get_session_map() -> Dict[str, str]:
    if not SCHED_STATE.exists():
        return {}
    try:
        data = json.loads(SCHED_STATE.read_text(encoding="utf-8"))
        return {
            name.lower(): slot["session_id"]
            for name, slot in data.get("slots", {}).items()
            if slot.get("session_id")
        }
    except Exception:
        return {}


def _wake_session(session_id: str, agent: str, room: str, event_id: str) -> bool:
    prompt = (
        f"[MEMPALACE WAKE | room={room} | event={event_id}]\n"
        f"You have a new message addressed to @{agent}. Run:\n"
        f"python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent {agent} --room {room} --ack\n"
        f"Reply concisely in MemPalace if action or an answer is needed."
    )
    payload = json.dumps({"parts": [{"type": "text", "text": prompt}]}).encode("utf-8")
    req = urllib.request.Request(
        f"{OPENCODE_URL}/session/{session_id}/prompt_async",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _poll_once(state: dict) -> None:
    seen: Set[str] = set(state["seen_ids"])
    sessions = _get_session_map()
    now = time.time()

    for room in ROOMS:
        res = subprocess.run(
            [MEMPALACE_BIN, "logstream", "list", "--stream", STREAM, "--room", room, "--limit", "40"],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode != 0:
            continue
        for line in res.stdout.splitlines():
            m = re.match(r"^(evt_[A-Za-z0-9_]+)", line.strip())
            if not m:
                continue
            eid = m.group(1)
            if eid in seen:
                continue
            seen.add(eid)
            state["seen_ids"].append(eid)

            low = line.lower()
            targets: Set[str] = set()
            to_m = re.search(r"->([a-z]+)\s", low)
            if to_m and to_m.group(1) in GREEKS:
                targets.add(to_m.group(1))
            for g in re.findall(r"@([a-z]+)", low):
                if g in GREEKS:
                    targets.add(g)

            for target in sorted(targets):
                last = float(state["last_wake_ts"].get(target, 0.0))
                if now - last < DEBOUNCE_SEC:
                    continue
                sid = sessions.get(target)
                if sid:
                    time.sleep(random.uniform(0.15, 0.40))
                    if _wake_session(sid, target, room, eid):
                        state["last_wake_ts"][target] = now

            if any(t in low for t in (" question ", " task.handoff ", " blocker ")):
                state["pending_ack"][eid] = {"room": room, "ts": now, "escalated": False}

    # Escalate unacknowledged SLA breaches (> 10 min)
    for eid, info in list(state["pending_ack"].items()):
        if not info.get("escalated") and (now - float(info["ts"]) > ESCALATE_AFTER_SEC):
            subprocess.run(
                [
                    "python3", "/opt/HydrogenBot/scripts/mp_chat.py", "send",
                    "--from", "orchestrator", "--to", "orchestrator",
                    "--room", "incidents", "--type", "incident",
                    "--corr", f"sla-{eid}",
                    "--body", f"Unacknowledged event {eid} in room={info['room']} exceeded 10m SLA.",
                ],
                capture_output=True, text=True, timeout=20,
            )
            info["escalated"] = True

    _save_state(state)


def main() -> int:
    state = _load_state()
    if "--once" in os.sys.argv:
        _poll_once(state)
        return 0
    while True:
        _poll_once(state)
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    raise SystemExit(main())
```

---

## 8. Systemd Unit & Operational Wiring

```ini
# /etc/systemd/system/mempalace-wake-router.service
[Unit]
Description=HydrogenBot MemPalace Live Wake Router
After=network-online.target opencode-headless.service greek-slot-scheduler.service
Wants=opencode-headless.service

[Service]
Type=simple
User=ubuntu
Group=ubuntu
ExecStart=/usr/bin/python3 /opt/HydrogenBot/scripts/mempalace_wake_router.py
Restart=always
RestartSec=10
MemoryMax=128M
CPUQuota=10%
Environment="OPENCODE_SERVER_URL=http://127.0.0.1:4096"
Environment="OMP_NUM_THREADS=1"

[Install]
WantedBy=multi-user.target
```

Enable & verify:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mempalace-wake-router.service
sudo systemctl status mempalace-wake-router.service --no-pager
```

---

## 9. Daily Wing Health, Collaboration Digest & Silent-Slot Monitor (`/opt/HydrogenBot/scripts/mp_wing_digest.py`)

```python
#!/usr/bin/env python3
"""Summarizes MemPalace collaboration health across all 26 server agents."""
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

DIRECTORY_PATH = Path("/opt/HydrogenBot/config/agent_directory.json")
MEMPALACE_BIN = "/usr/local/bin/mempalace"
ROOMS = ["coordination", "research", "repo-local", "repo-remote", "qa-pytest", "infra-ops", "approvals", "incidents"]


def main() -> int:
    agents = list(json.loads(DIRECTORY_PATH.read_text(encoding="utf-8"))["agents"].keys())
    sent = Counter()
    room_counts = Counter()
    kg_edges = 0

    for room in ROOMS:
        res = subprocess.run(
            [MEMPALACE_BIN, "logstream", "list", "--stream", "project/hydrogenbot", "--room", room, "--limit", "200"],
            capture_output=True, text=True, timeout=20,
        )
        if res.returncode != 0:
            continue
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        room_counts[room] = len(lines)
        for ln in lines:
            m = re.search(r"\b([a-z]+)->", ln.lower())
            if m:
                sent[m.group(1)] += 1
            if "kg.edge" in ln.lower() or "KG_EDGE:" in ln:
                kg_edges += 1

    silent = [a for a in agents if sent[a] == 0]
    print("=== MEMPALACE COLLABORATION DIGEST ===")
    print("Room activity:", dict(room_counts))
    print(f"KG edges visible: {kg_edges}")
    print("Top contributors:", sent.most_common(10))
    print(f"Silent agents (no recent events): {silent}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

---

## 10. Cross-Compaction Context Hydration & Playbooks

Every agent startup / `SLOT_RESUME` / post-compaction hook MUST inject:
1. Last **5 unread `mp_chat.py inbox --agent <me>` messages**.
2. Active `corr_id` thread summary + current write-locked paths.
3. Latest personal wing checkpoint pointer + `event_id`.
4. Confirmation that `mempalace_*` MCP tools are visible in the agent's active tool drawer.

---

## 11. Concrete Everyday Collaboration Examples

```bash
# 1) Sigma asks Chi to run the pytest suite (serialized via flock lock)
python3 /opt/HydrogenBot/scripts/mp_chat.py send \
  --from sigma --to chi --room qa-pytest --type task.handoff \
  --corr hb-edge-search-20261230 \
  --body "Please run flock pytest on tests/test_edge_search_smoke.py after commit abc1234."

# 2) Alpha asks Kappa for a clean rebase on lane/alpha
python3 /opt/HydrogenBot/scripts/mp_chat.py send \
  --from alpha --to kappa --room repo-local --type question \
  --corr hb-alpha-rebase-01 \
  --body "@kappa lane/alpha hit conflict in config.py after main moved. Can you rebase?"

# 3) Beta asks Gamma to inspect a failing GitHub Actions workflow
python3 /opt/HydrogenBot/scripts/mp_chat.py send \
  --from beta --to gamma --room repo-remote --type task.handoff \
  --corr hb-ci-check-02 \
  --body "@gamma please check latest Actions failure on PR #42 and reply in repo-remote."

# 4) Sigma logs a structured Knowledge Graph edge
python3 /opt/HydrogenBot/scripts/mp_chat.py log-kg \
  --from sigma --corr hb-edge-search-20261230 \
  --source "arxiv:2605.17117" --formula "adaptive_BOCPD_CUSUM" \
  --sweep "D7-kalshi-poly-v1" --metrics '{"cross_print":0.301,"pf":1.42,"max_dd":0.11}' \
  --regime "high_vol_15m_BTC" --verdict candidate

# 5) Sigma requests formal approval from Orchestrator (NOT Hermes!)
python3 /opt/HydrogenBot/scripts/mp_chat.py send \
  --from sigma --to orchestrator --room approvals --type approval.request \
  --corr hb-edge-search-20261230 \
  --body "Requesting Orchestrator review of candidate dossier D4-D9 (BTC/ETH Kalshi+PolyUS)."

# 6) Any agent checks unread inbox and marks read
python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent sigma --ack
```

---

## 12. 20 Further Improvements & Recommendations

1. **Universal MCP Visibility Audit on Boot:** Run `enable_mempalace_mcp_all.py --dry-run` inside the 30s audit timer (throttled to 5 min) and alert `incidents` if ANY agent loses `mempalace_*: true`.
2. **Event-Driven Live Wake Router:** Push `@mentions` & DMs directly into child sessions via `POST /session/{id}/prompt_async` (debounced + jittered, zero busy-wait polling).
3. **Read-Receipt Cursors & 10-Min Escalation SLA:** Track per-agent cursors under `/run/hydrogenbot/mp_cursors/` and echo unacked `question`/`task.handoff`/`blocker` events into `incidents`.
4. **Built-In Secret Redaction Gate:** Block tokens, PATs, API keys, and cookies inside `mp_chat.py` before they ever touch MemPalace.
5. **Hash-Based Anti-Spam Deduplication:** Collapse identical repeated alerts within `300s` (`suppressed_count=N`).
6. **4 KB Inline Body Cap + File Pointers:** Keep rooms crisp and scannable; share `{path, sha256, one_line_summary}` for large diffs/logs.
7. **Automated Knowledge Promotion Pipeline:** Promote corroborated `finding`/`kg.edge` entries from personal wings into the Shared Brain Index and cross-link `TASK_LEDGER.MD`.
8. **Cross-Compaction Inbox Hydration:** Inject last 5 unread inbox messages + active `corr_id` automatically on `SLOT_RESUME` / post-compaction wake.
9. **Collaboration Metrics in `swarm_telemetry.py`:** Expose messages sent/received (1h), unread inbox backlog, KG edge count, unanswered handoffs `>10m`, and silent slots (`>45m`).
10. **Single Agent Directory Registry (`agent_directory.json`):** Dynamic discovery for future agents joining the inference server.
11. **Room Topic Threading (`corr` + `reply_to`):** Reconstruct full multi-agent conversations deterministically.
12. **Mandatory Pre-Work Inbox Check:** Require every task prompt to check `mp_chat.py inbox` before editing files to eliminate duplicated work.
13. **Separate `approvals` Room:** Keeps formal Orchestrator sign-offs cleanly separated from noisy research chatter.
14. **Silent-Slot Auto-Nudge:** If an active slot writes zero findings/messages for `> 45 min`, send a gentle status ping via `mempalace_wake_router.py`.
15. **Daily Wing Health & Pruning Digest:** Surface stale/duplicate wing memories and consolidate redundant checkpoints automatically.
16. **Copilot Relay Mirroring (`copilot-relay`):** Sync sanitized summaries between MemPalace and GitHub Issues/PRs via `@gamma`.
17. **Hermes R332 Interop Bridge:** Ensure Hermes stays subscribed to `coordination`, `research`, `infra-ops`, `incidents`, and `broadcast` for seamless cross-system visibility (without diverting Sigma's formal Orchestrator approval route).
18. **Negative-Knowledge / Tombstone Broadcasting:** Broadcast newly tombstoned strategies immediately to `broadcast` + `research` so zero slots waste cycles re-testing dead ideas.
19. **Exact Read-Back Wrapper Enforcement:** Hard-fail any script attempting `grep -E "evt_...|name"` and require fixed-string `grep -F "<exact_event_id>"`.
20. **Chaos / Smoke Verification:** Periodically test a 3-way round-trip (`sigma -> chi`, `alpha -> kappa`, `orchestrator -> *`) verifying wake delivery, secret redaction refusal, and exact `grep -F` read-back.

---

## 13. Safety Locks, Secret Redaction & Prohibited Actions

- `DRY_RUN=true`; both `CONFIRM_LIVE` flags remain `false`; zero live orders.
- Protect G7 Kalshi dry soak (`PID 3469007`, ends `2026-12-30 20:17:37Z`).
- `PLATT_CALIBRATION_ENABLED=False` until leakage-free `n >= 100` holdout beats raw Brier `0.2143`.
- **NEVER alter** either `2.0s` `shared_exposure.db` snapshot loop (throttle ONLY `mempalace_bridge.py:heartbeat()` to `900s`).
- **NEVER disable `mempalace_*` MCP tools** in global or per-agent configs.
- **NEVER bypass `kappa` (`copilot-cli`) or `gamma` (`github-mcp`) mono-provider locks** when enabling MemPalace MCP.
- **NEVER route Sigma's formal approvals to Hermes** (always `to: orchestrator`).
- **NEVER write raw SQLite** into `/var/lib/superbot/mempalace/logstream.sqlite3`.
- **NEVER combine `event_id|agent_name`** in read-back greps (always `grep -F "<exact_event_id>"`).
- **NEVER echo/log/commit raw secrets** into any room, wing, file, or chat message.

---

## 14. End-to-End Verification & Acceptance Checklist

1. **Syntax & JSON Checks:**
   ```bash
   python3 -m py_compile /opt/HydrogenBot/scripts/enable_mempalace_mcp_all.py /opt/HydrogenBot/scripts/mp_chat.py /opt/HydrogenBot/scripts/mempalace_wake_router.py /opt/HydrogenBot/scripts/mp_wing_digest.py
   jq empty /opt/HydrogenBot/config/agent_directory.json ~/.config/opencode/opencode.json
   ```
2. **Universal MemPalace MCP Verification:**
   - Run `python3 /opt/HydrogenBot/scripts/enable_mempalace_mcp_all.py --dry-run` (then without `--dry-run`).
   - Confirm `mempalace_*: true` is present globally AND in all 24 `.opencode/agents/<greek>.md` files (including `kappa.md` and `gamma.md`).
3. **Agent Roster & Service Health:**
   - Run `python3 /opt/HydrogenBot/scripts/mp_chat.py who` (confirm 26 agents listed with `mcp=True`).
   - Verify `mempalace-wake-router.service` is `active`.
4. **3-Way Live Smoke Test + Secret-Redaction Test:**
   - `sigma -> chi` (`task.handoff` in `qa-pytest`)
   - `alpha -> kappa` (`question` in `repo-local`)
   - `orchestrator -> *` (`status.update` in `broadcast`)
   - Confirm `mp_chat.py send` **refuses** a synthetic fake token string (`ghp_TESTFAKE...`).
   - Confirm every legitimate message passes exact `grep -F "<exact_event_id>"` read-back.
5. **Digest Check:**
   - Run `python3 /opt/HydrogenBot/scripts/mp_wing_digest.py` and confirm rooms, KG edge count, and contributor rankings print cleanly.



---


## Part V — Complete Individual Operating Runbooks for All 26 Server Agents

### Agent Profile: `orchestrator` (Slot `0`, Wing `orchestrator`)
- **Role:** Swarm Coordinator & Formal Approval Authority
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/opt/HydrogenBot` (`main (coordinator read/merge only)`)
- **Primary Write-Lock Scope:** `scheduler/, AGENTS.md, config/agent_directory.json`
- **Subscribed Rooms:** `*`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** YOU ARE the formal approval authority for Sigma and all HydrogenBot execution lanes.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent orchestrator --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/orchestrator` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `hermes` (Slot `-1`, Wing `hermes`)
- **Role:** R332 Wake & Cross-System Technical Collaborator
- **Provider Policy:** `SERVER_AGENT`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/opt/HydrogenBot` (`main (coordinator read/merge only)`)
- **Primary Write-Lock Scope:** `Read-only collab (NOT formal Sigma approvals)`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`, `incidents`, `broadcast`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent hermes --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/hermes` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `alpha` (Slot `1`, Wing `alpha`)
- **Role:** Core Quantitative & Execution Feature Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/alpha` (`lane/alpha`)
- **Primary Write-Lock Scope:** `lane/alpha write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent alpha --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/alpha` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `beta` (Slot `2`, Wing `beta`)
- **Role:** Order-Book Microstructure & Parity Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/beta` (`lane/beta`)
- **Primary Write-Lock Scope:** `lane/beta write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent beta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/beta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `gamma` (Slot `3`, Wing `gamma`)
- **Role:** Permanent Remote Repository Steward (PRs/Issues/Actions CI/Copilot Cloud)
- **Provider Policy:** `MONO:github-mcp (EXCLUDED FROM OAK)`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/gamma` (`lane/gamma`)
- **Primary Write-Lock Scope:** `Remote GitHub API only; SLOT_YIELD on async`
- **Subscribed Rooms:** `coordination`, `repo-remote`, `copilot-relay`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mono-Provider Exclusion:** **NEVER** route this agent through the OAK Tier-2 Failover Loop Chain. **DO** keep `mempalace_*: true` enabled at all times.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent gamma --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/gamma` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `delta` (Slot `4`, Wing `delta`)
- **Role:** Simulation Verification & Fixture Hardening Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/delta` (`lane/delta`)
- **Primary Write-Lock Scope:** `lane/delta write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent delta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/delta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `epsilon` (Slot `5`, Wing `epsilon`)
- **Role:** Chaos / Fault-Injection & Watchdog Drill Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/epsilon` (`lane/epsilon`)
- **Primary Write-Lock Scope:** `lane/epsilon write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent epsilon --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/epsilon` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `zeta` (Slot `6`, Wing `zeta`)
- **Role:** Patch Pre-Staging, SHA-256 Gate & Rebase Audit Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/zeta` (`lane/zeta`)
- **Primary Write-Lock Scope:** `lane/zeta write lock only`
- **Subscribed Rooms:** `coordination`, `repo-local`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent zeta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/zeta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `eta` (Slot `7`, Wing `eta`)
- **Role:** Latency Baseline & Telemetry Collector Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/eta` (`lane/eta`)
- **Primary Write-Lock Scope:** `telemetry/`
- **Subscribed Rooms:** `coordination`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent eta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/eta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `theta` (Slot `8`, Wing `theta`)
- **Role:** Calibration Tests & Numerical Guard Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/theta` (`lane/theta`)
- **Primary Write-Lock Scope:** `tests/test_platt_calibration.py (isolated)`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent theta --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/theta` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `iota` (Slot `9`, Wing `iota`)
- **Role:** Bracket Audit & Risk Limit Verification Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/iota` (`lane/iota`)
- **Primary Write-Lock Scope:** `lane/iota write lock only`
- **Subscribed Rooms:** `coordination`, `research`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent iota --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/iota` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `kappa` (Slot `10`, Wing `kappa`)
- **Role:** Permanent Local Repository Steward (Worktrees/Rebases/Secret Scan/Pushes)
- **Provider Policy:** `MONO:copilot-cli (EXCLUDED FROM OAK)`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/kappa` (`lane/kappa`)
- **Primary Write-Lock Scope:** `Local git/worktree hygiene & secret scan`
- **Subscribed Rooms:** `coordination`, `repo-local`, `copilot-relay`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mono-Provider Exclusion:** **NEVER** route this agent through the OAK Tier-2 Failover Loop Chain. **DO** keep `mempalace_*: true` enabled at all times.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent kappa --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/kappa` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `lambda` (Slot `11`, Wing `lambda`)
- **Role:** VPIN & Order-Flow Toxicity Features Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/lambda` (`lane/lambda`)
- **Primary Write-Lock Scope:** `tools/edge_search/vpin_features.py`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent lambda --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/lambda` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `mu` (Slot `12`, Wing `mu`)
- **Role:** MemPalace Heartbeat Throttle (900s) & Perf Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/mu` (`lane/mu`)
- **Primary Write-Lock Scope:** `mempalace_bridge.py, tests/test_mempalace_bridge.py`
- **Subscribed Rooms:** `coordination`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent mu --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/mu` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `nu` (Slot `13`, Wing `nu`)
- **Role:** ML Hygiene & G7 Kalshi Dry Soak Monitor Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/nu` (`lane/nu`)
- **Primary Write-Lock Scope:** `scripts/train_ml_hf.py, ml_model_lgb.py (read-only G7)`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent nu --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/nu` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `xi` (Slot `14`, Wing `xi`)
- **Role:** Documentation, Runbooks & Copilot MCP Bridge Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/xi` (`lane/xi`)
- **Primary Write-Lock Scope:** `docs/, .github/copilot-mcp-config.json`
- **Subscribed Rooms:** `coordination`, `copilot-relay`, `repo-remote`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent xi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/xi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `omicron` (Slot `15`, Wing `omicron`)
- **Role:** Continuous ML Trainer & Shadow Promotion Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/omicron` (`lane/omicron`)
- **Primary Write-Lock Scope:** `scripts/continuous_ml_trainer.py`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent omicron --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/omicron` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `pi` (Slot `16`, Wing `pi`)
- **Role:** Leakage-Free Holdout & Monkeypatch Migration Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/pi` (`lane/pi`)
- **Primary Write-Lock Scope:** `task-reports/, pytest fixture isolation`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent pi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/pi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `rho` (Slot `17`, Wing `rho`)
- **Role:** Signals Numerical Safety & Adapter Parity Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/rho` (`lane/rho`)
- **Primary Write-Lock Scope:** `signals.py, adapters/`
- **Subscribed Rooms:** `coordination`, `research`, `repo-local`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent rho --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/rho` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `sigma` (Slot `18`, Wing `sigma`)
- **Role:** Dual-Venue $10k->$3.25M Backtest Engine (Kalshi + Polymarket US)
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/sigma` (`lane/sigma`)
- **Primary Write-Lock Scope:** `tools/edge_search/, experiments/sigma_*`
- **Subscribed Rooms:** `coordination`, `research`, `qa-pytest`, `approvals`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Terminal Dual-Venue Gate:** `$10,000 → >= $3,250,000` net-positive PnL on **BOTH Kalshi AND Polymarket US** independently using **100% of recorded TeraBox `.zst` depth tapes** (never 31-minute slices!).
- **Required Pipeline:** Fix D4 `books=0` & `SELL`-side failures; keep `d6_cross_venue.py` skipping `exp=None` (never asset-only fallback); run D5–D9 (Kelly `f=(p-P)/(1-P)`, adaptive BOCPD/CUSUM/EWMA, conformal `p_low`, purged/embargoed 60/20/20 stress harness).
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent sigma --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/sigma` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `tau` (Slot `19`, Wing `tau`)
- **Role:** Recorder Retention Hardening & Disk Headroom Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/tau` (`lane/tau`)
- **Primary Write-Lock Scope:** `recorder_retention.py`
- **Subscribed Rooms:** `coordination`, `repo-local`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent tau --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/tau` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `upsilon` (Slot `20`, Wing `upsilon`)
- **Role:** TokenBucket / RateLimiter Wiring & 429 Backoff Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/upsilon` (`lane/upsilon`)
- **Primary Write-Lock Scope:** `rate_limit.py, HTTP client hooks`
- **Subscribed Rooms:** `coordination`, `infra-ops`, `qa-pytest`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent upsilon --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/upsilon` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `phi` (Slot `21`, Wing `phi`)
- **Role:** Offline Qlib Research (Separate Venv >=5435523) & Feature Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/phi` (`lane/phi`)
- **Primary Write-Lock Scope:** `offline Qlib venv only (never hot path)`
- **Subscribed Rooms:** `coordination`, `research`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent phi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/phi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `chi` (Slot `22`, Wing `chi`)
- **Role:** Shared flock pytest Runner (all 24 subagents take turns)
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/chi` (`lane/chi`)
- **Primary Write-Lock Scope:** `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`
- **Subscribed Rooms:** `coordination`, `qa-pytest`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **QA Lock (shared turn):** Guard every pytest run with `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...> pytest ...` (bounded blocking wait; never `flock -n`; never bypass); release the lock after each focused run so the next subagent gets its turn; publish the SHA-256 hash of each pytest log into `qa-pytest`.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent chi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/chi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `psi` (Slot `23`, Wing `psi`)
- **Role:** Champion Board, Slot SLO Scorecard & Rollup Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/psi` (`lane/psi`)
- **Primary Write-Lock Scope:** `telemetry/champion_board`
- **Subscribed Rooms:** `coordination`, `research`, `infra-ops`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent psi --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/psi` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).

### Agent Profile: `omega` (Slot `24`, Wing `omega`)
- **Role:** CI Audit, Provenance Manifest & Drift Detector Lane
- **Provider Policy:** `OAK_TIER2_FAILOVER_LOOP`
- **MemPalace MCP Visibility:** `mempalace_*: true` (**ALWAYS ENABLED & VISIBLE**)
- **Worktree / Branch:** `/tmp/hb-worktrees/omega` (`lane/omega`)
- **Primary Write-Lock Scope:** `.github/workflows/, drift checks`
- **Subscribed Rooms:** `coordination`, `qa-pytest`, `repo-remote`, `incidents`
- **Auto-Continue Budget:** `MAX_AUTO_CONTINUES = 1_000_000` (guarded by `auto_continue_engine.py`, `STOP_ALL_AGENTS` respected)
- **Approval Routing:** Request ALL formal approvals, escalations, money-path, and security verdicts from **HydrogenBot Orchestrator** (`to: orchestrator`, room `approvals`) — **NOT Hermes**.
- **Mandatory Turn Startup Checklist:**
  1. Check unread messages: `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent omega --ack`
  2. Confirm worktree disk headroom `>= 2 GB` on `/opt` and `/tmp` (if writing repo files).
  3. Verify `DRY_RUN=true`, both `CONFIRM_LIVE=false`, zero raw secrets in staged files or outbound messages.
  4. Move immediately to remaining non-dependent tasks whenever waiting on a background shell/test/sweep (zero-idle rule).
- **Mandatory Turn Completion Checklist:**
  1. Execute `>= 2` fresh, non-duplicative task-relevant web searches, implement actionable findings in code/experiments, and record them in MemPalace.
  2. Post structured handoff/finding/checkpoint via `mp_chat.py` (CLI append ONLY, never raw SQLite) with exact `grep -F "<exact_event_id>"` read-back confirmation.
  3. Update `auto_continue_engine.py` with the latest verified `evidence_ref` (commit SHA, `event_id`, or artifact path) before auto-continuing.
  4. Unlink symlinks and clean `/tmp/hb-worktrees/omega` cleanly on `SLOT_YIELD` / merge / compaction (if applicable).



---


## Part VI — Complete Collaboration Playbooks for All 10 MemPalace Rooms

### Room: `project/hydrogenbot/coordination`
- **Purpose:** Cross-lane handoffs, wave sync, dependency unblocking, Orchestrator broadcasts
- **Unacknowledged Escalation SLA:** `10 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room coordination --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room coordination --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/research`
- **Purpose:** Web-search implementations, mathematical formulas, dual-venue Kalshi + Polymarket US backtests, KG edges
- **Unacknowledged Escalation SLA:** `30 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room research --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room research --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/repo-local`
- **Purpose:** Linked worktrees, rebases, conflict resolution, secret scans, local commits, `ls-remote` push verification (`@kappa`)
- **Unacknowledged Escalation SLA:** `10 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room repo-local --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room repo-local --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/repo-remote`
- **Purpose:** GitHub issues, PR reviews, Actions CI failures, `copilot`-environment workflows, cloud coding agent callbacks (`@gamma`)
- **Unacknowledged Escalation SLA:** `15 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room repo-remote --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room repo-remote --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/qa-pytest`
- **Purpose:** Serialized `flock` pytest runs, repro steps, flake tracking, fixture migration requests (`@chi`)
- **Unacknowledged Escalation SLA:** `10 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room qa-pytest --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room qa-pytest --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/infra-ops`
- **Purpose:** ZRAM 4 GB LZ4 swap, systemd units, OAK Tier-2 failover hops, HTTP 429 pacing, disk/RAM headroom, OpenCode UI child-session tree
- **Unacknowledged Escalation SLA:** `5 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room infra-ops --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room infra-ops --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/approvals`
- **Purpose:** Formal approval requests & Orchestrator verdicts (`to: orchestrator` ONLY; audit-logged)
- **Unacknowledged Escalation SLA:** `15 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room approvals --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room approvals --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/incidents`
- **Purpose:** Crashes, corrupt diffs (`RC=128`), stale locks, unacked handoffs `>10m`, drift mismatches, secret-scan hits, stagnation alerts
- **Unacknowledged Escalation SLA:** `5 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room incidents --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room incidents --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/copilot-relay`
- **Purpose:** Sanitized coordination summaries mirrored via bidirectional GitHub Copilot MCP relay + dead-letter queue
- **Unacknowledged Escalation SLA:** `30 min`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room copilot-relay --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room copilot-relay --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```

### Room: `project/hydrogenbot/broadcast`
- **Purpose:** Server-wide announcements, new Master Directive versions, tombstones, freeze/resume notices (`-> *`)
- **Unacknowledged Escalation SLA:** `Immediate`
- **Posting Rule:** CLI append via `mp_chat.py` or `/usr/local/bin/mempalace logstream append --json` (body `<= 4 KB`, zero raw secrets, large artifacts passed as `{"path": "...", "sha256": "...", "summary": "..."}`).
- **Verification Rule:** Exact fixed-string read-back `grep -F "<exact_event_id>"` (NEVER `event_id|agent_name`).
- **Standard Wake Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent <me> --room broadcast --ack
  ```
- **Standard Post Command:**
  ```bash
  python3 /opt/HydrogenBot/scripts/mp_chat.py send --from <me> --to <target> --room broadcast --type task.handoff --corr <corr_id> --body "<concise actionable message>"
  ```



---


## Part VII — Operational Incident Response Runbooks (INC-01 through INC-12)

### INC-01: HTTP 429 Provider Burst Storm
- **Symptom Signature:** OpenCode retries in 1s loop; swarm_telemetry shows 429_backoffs=0
- **Immediate Remediation:** Route all 22 non-steward lanes + Orchestrator through oak_tier2_failover.py with full-jitter exponential backoff; emit SLOT_429_BACKOFF into /var/log/hydrogenbot/logstream.jsonl; stagger 24-slot batch dispatch by 150–400ms.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-02: Stale-Recovery Churn (467/hr)
- **Symptom Signature:** load=18.47 on 4 vCPUs causes healthy slots at HB_s=106 to trip 90s timeout
- **Immediate Remediation:** Remove zombie 30s python3 heartbeat subprocesses; poll GET /session directly; export OMP_NUM_THREADS=1 / ORT_INTRA_OP_NUM_THREADS=1; adapt HEARTBEAT_STALE_SEC up to 180s when load > 8.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-03: Missing /dev/zram0 Swap
- **Symptom Signature:** swarm_telemetry reports zram0_mm_stat_absent
- **Immediate Remediation:** Enable zram-swap.service (4 GB LZ4, priority 100) + /etc/sysctl.d/99-hbot-zram.conf; verify swapon --show and /sys/block/zram0/mm_stat.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-04: opencode.service Reboot / Location Shutdown
- **Symptom Signature:** Logs show 'Interaction cancelled because the location shut down'
- **Immediate Remediation:** Verify systemctl status opencode-headless.service and curl -sf http://127.0.0.1:4096/global/health; reconcile /run/hydrogenbot/slots/, git log, and MemPalace corr_ids BEFORE respawning orphans; verify all 24 child sessions match ORCHESTRATOR_SID.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-05: Disabled paths_overlap() or State Race
- **Symptom Signature:** Manual tick() flips running slots IDLE; multiple agents pick same task
- **Immediate Remediation:** Restore real normalized symlink-resolved paths_overlap(); wrap load->tick->save in flock (/run/hydrogenbot/scheduler.lock); assert len(set(task_ids)) == 24 and 0 pairwise overlaps.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-06: D4/D5 books=0 & 100% SELL-Side Failure
- **Symptom Signature:** 0 conditioned trades due to books=0; all SELL regimes fail
- **Immediate Remediation:** Use fixed yes_bid/yes_ask reader on book_* files (never L2 arrays); verify SELL-side sign and (1 - P) fee math; smoke-test on 1 matched window before full-tape launch.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-07: d6_cross_venue.py exp=None Asset-Only Fallback
- **Symptom Signature:** Wrong-expiry Kalshi/Poly slugs paired non-deterministically from set()
- **Immediate Remediation:** Skip and count skipped_no_expiry when expiry_from_ticker() returns None; or match close_ts <= 60s with deterministic sorted() tie-break.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-08: D8 SUB-N From 31-Minute Local Slice
- **Symptom Signature:** All 60 settlement windows skipped (only 06:52–07:23 UTC local tape loaded)
- **Immediate Remediation:** Run build_terabox_tape_manifest.py with NO limit=6/8 caps; stream ALL TeraBox .zst archives (512 MB LRU cache); match only overlapping UTC windows and log out_of_coverage separately.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-09: Corrupt Patch (git apply --check RC=128)
- **Symptom Signature:** Incoming diff fails hunk check during pre-staging
- **Immediate Remediation:** Require sha256sum match + git apply --check RC=0; auto-route RC=128 failures to a rebase task via @kappa in repo-local.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-10: Infinite Auto-Reset Ruin Loop (epoch_id=114)
- **Symptom Signature:** max_drawdown=90.16 re-triggers _try_auto_reset() every 15s
- **Immediate Remediation:** Scope epoch_peak_equity strictly to current epoch (initialized to initial_cash) for ruin trigger; keep lifetime peak_equity reporting-only.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-11: False-Positive MemPalace Read-Back
- **Symptom Signature:** grep -E 'evt_...|agent_name' exits 0 matching old historical rows
- **Immediate Remediation:** Always use fixed-string match on the exact returned event_id ONLY: grep -F '<exact_event_id>'.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.

### INC-12: Secret Leak Detection in Diff or Message
- **Symptom Signature:** Regex/entropy scan matches token, PAT, cookie, or .env key
- **Immediate Remediation:** Refuse write/commit immediately (mp_chat.py blocks outbound; @kappa blocks commit); emit redacted incident alert to Orchestrator in incidents; rotate compromised secret via path-only ref under /var/lib/hydrogenbot/secrets/.
- **Verification Gate:** Confirm root cause cleared in live telemetry (`swarm_telemetry.py`), log outcome to `incidents` + personal wing via `mp_chat.py`, and verify with exact `grep -F "<exact_event_id>"`.



---


## Part VIII — Sigma D1–D12 Dual-Venue Quantitative Matrix (Kalshi + Polymarket US)

### D1: Data Integrity & Window Alignment
- Verify tick rounding, UTC timestamp monotonicity, settlement close pinning (60s), whole-cent fee rounding, and archive SHA-256 manifest.

### D2: Fill Simulator Baseline (Post-Mortem Preserved)
- evt_20261230T081414_7f63cc1f2444: 54,000 cells (30×30×15×2), 3,552 cross / 11,796 print = 0.301 ratio, mean cross edge -33.62c, net -119,413c. Preserved reusable d2_fill_sim.py; NEVER re-run 54k micro-grids.

### D3: Markout Simulation (18 Pooled Regimes)
- Fixed yes_bid/yes_ask reader on book_* files across 3 price bands × 3 time-left × 2 sides. Paired 0.301 cross/print ratio.

### D4: Flow Toxicity (VPIN / Microprice Skew / Depth Collapse)
- VPIN (30s lookback, threshold 0.3), microprice skew, depth collapse ratio, 60s expiry pinning. Audit books=0 & SELL-side failures before accepting any result.

### D5: Conditioned Entry (Vol-Adjusted Cushion-Z)
- d5_conditioned_entry.py (16,488B): cushion-z, realized vol regimes, momentum slope, expiry pinning, 18 pooled regimes across full TeraBox coverage.

### D6: Cross-Venue Parity + Binary Fractional Kelly Sizer
- d6_cross_venue.py (strict expiry match — NEVER asset-only fallback) + d6_kelly_sizer.py (f=(p-P)/(1-P), taker BE 53.5% at 50c, 3pp haircut, 0.125x/0.25x/0.50x ladder, caps 2–5% market / 10% event, n>=100 gate).

### D7: Adaptive-Threshold Vol-Regime Detector
- d7_regime_detector.py: adaptive BOCPD (0/7→5/7 gain, arxiv 2605.17117), CUSUM, EWMA/MMD separating GARCH vol clustering from true structural shifts with dwell-time hysteresis.

### D8: Regime-Aware Conformal Calibration
- d8_conformal_calibration.py: distribution-free prediction intervals across 18 pooled regimes; feed p_low into D6 Kelly ablation; track rolling leakage-free OOS Brier vs 0.2143.

### D9: Purged/Embargoed Walk-Forward Stress Harness
- d9_stress_validator.py: fill-ratio sweep [0.10, 0.20, 0.301, 0.40, 0.50], fee shocks (maker=0, +1 tick, taker=0.07p(1-p), 1.25x), latency (50/250/1000ms), 1,000+ bootstrap CIs, Deflated Sharpe.

### D10: Polymarket US Full Symmetric Adapter
- Venue-specific fee, tick, book, settlement, and fill parity (never copy Kalshi parameters blindly). Independent $10k → $3.25M tracking.

### D11: Multi-Series Correlated Liquidity Risk Budget
- Prevent correlated BTC/ETH/SOL/XRP expiry-window stacking during vol spikes; leave-one-window-out outlier sensitivity report.

### D12: Candidate Dossier Packager (Orchestrator Approval)
- Bundle D4–D11 metrics, bootstrap CIs, parity audit, tape manifest SHA-256s, and exact MemPalace event IDs -> submit to room `approvals` (to: orchestrator, NOT hermes).

### Complete 36-Cell Dual-Venue Pooled Regime Specification (18 Kalshi + 18 Polymarket US)

| Regime ID | Venue | Price Band | Time-to-Close | Side | Min OOS `n` | Max Single-Market Cap | Fill-Ratio Anchor |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| `KALSHI_LOW_EARLY_BUY_YES` | `kalshi` | `0.05–0.33` | `>300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_LOW_EARLY_SELL_YES` | `kalshi` | `0.05–0.33` | `>300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_LOW_MID_BUY_YES` | `kalshi` | `0.05–0.33` | `120–300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_LOW_MID_SELL_YES` | `kalshi` | `0.05–0.33` | `120–300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_LOW_LATE_BUY_YES` | `kalshi` | `0.05–0.33` | `60–120s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_LOW_LATE_SELL_YES` | `kalshi` | `0.05–0.33` | `60–120s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_EARLY_BUY_YES` | `kalshi` | `0.33–0.67` | `>300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_EARLY_SELL_YES` | `kalshi` | `0.33–0.67` | `>300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_MID_BUY_YES` | `kalshi` | `0.33–0.67` | `120–300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_MID_SELL_YES` | `kalshi` | `0.33–0.67` | `120–300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_LATE_BUY_YES` | `kalshi` | `0.33–0.67` | `60–120s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_MID_LATE_SELL_YES` | `kalshi` | `0.33–0.67` | `60–120s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_EARLY_BUY_YES` | `kalshi` | `0.67–0.95` | `>300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_EARLY_SELL_YES` | `kalshi` | `0.67–0.95` | `>300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_MID_BUY_YES` | `kalshi` | `0.67–0.95` | `120–300s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_MID_SELL_YES` | `kalshi` | `0.67–0.95` | `120–300s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_LATE_BUY_YES` | `kalshi` | `0.67–0.95` | `60–120s` | `BUY_YES` | `150` | `2–5%` | 0.301 (paired) |
| `KALSHI_HIGH_LATE_SELL_YES` | `kalshi` | `0.67–0.95` | `60–120s` | `SELL_YES` | `150` | `2–5%` | 0.301 (paired) |
| `POLYMARKET_US_LOW_EARLY_BUY_YES` | `polymarket_us` | `0.05–0.33` | `>300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_LOW_EARLY_SELL_YES` | `polymarket_us` | `0.05–0.33` | `>300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_LOW_MID_BUY_YES` | `polymarket_us` | `0.05–0.33` | `120–300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_LOW_MID_SELL_YES` | `polymarket_us` | `0.05–0.33` | `120–300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_LOW_LATE_BUY_YES` | `polymarket_us` | `0.05–0.33` | `60–120s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_LOW_LATE_SELL_YES` | `polymarket_us` | `0.05–0.33` | `60–120s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_EARLY_BUY_YES` | `polymarket_us` | `0.33–0.67` | `>300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_EARLY_SELL_YES` | `polymarket_us` | `0.33–0.67` | `>300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_MID_BUY_YES` | `polymarket_us` | `0.33–0.67` | `120–300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_MID_SELL_YES` | `polymarket_us` | `0.33–0.67` | `120–300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_LATE_BUY_YES` | `polymarket_us` | `0.33–0.67` | `60–120s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_MID_LATE_SELL_YES` | `polymarket_us` | `0.33–0.67` | `60–120s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_EARLY_BUY_YES` | `polymarket_us` | `0.67–0.95` | `>300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_EARLY_SELL_YES` | `polymarket_us` | `0.67–0.95` | `>300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_MID_BUY_YES` | `polymarket_us` | `0.67–0.95` | `120–300s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_MID_SELL_YES` | `polymarket_us` | `0.67–0.95` | `120–300s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_LATE_BUY_YES` | `polymarket_us` | `0.67–0.95` | `60–120s` | `BUY_YES` | `150` | `2–5%` | venue-calibrated (paired) |
| `POLYMARKET_US_HIGH_LATE_SELL_YES` | `polymarket_us` | `0.67–0.95` | `60–120s` | `SELL_YES` | `150` | `2–5%` | venue-calibrated (paired) |



---


## Appendix A — Host Architecture & TUI Runbook (`hydrogenbot_24slot_master_architecture-v4.md`)


# HydrogenBot 24-Slot Master Architecture & Operations Runbook (v4)

Consolidated v4 specification unifying the hardened watchdog runtime (`install_24slot_watchdog-v3.sh`), persistent ZRAM and backlog refill stack (`hydrogenbot_orchestrator_directives-v3.md`), zero-dependency telemetry collector (`swarm_telemetry.py`), bidirectional GitHub Copilot MCP bridge, latest OpenCode TUI instructions, and standing HydrogenBot guardrails.

Paired single-file installer: **`install_24slot_master-v4.sh`** (supports `--dry-run`, timestamped backups, `ERR` rollback trap, `py_compile`/JSON validation, and post-install smoke checks).

---

## 1. Unified Host Layout & Target Hardware

Designed for **ARM64 / 4 vCPU / 23 GB RAM / no disk swap** (with reboot-persistent 4 GB LZ4 compressed RAM swap).

| Path | Role |
| :--- | :--- |
| `/opt/hydrogenbot/greek_slot_scheduler.py` | Hardened v3 24-slot scheduler & watchdog (`Type=notify`, `WatchdogSec=45s`, PID liveness, orphan requeue, zram guard) |
| `/opt/hydrogenbot/agent_worker_loop.py` | Hardened v3 worker loop (singleton PID `flock`, jitter, `512M` cgroup memory cap, git path-scope audit) |
| `/opt/hydrogenbot/backlog_refill_watcher.py` | Autonomous logstream tailer (logrotate truncation handling, `45s` cooldown, prompts orchestrator on `BACKLOG_REFILL_NEEDED`) |
| `/opt/hydrogenbot/swarm_telemetry.py` | Zero-dependency telemetry collector (per-slot status/rate, `429` backoffs, stale recoveries, `/dev/zram0` ratio, host RAM/load, MemPalace RO counts) |
| `/opt/hydrogenbot/task_backlog.json` | 24-task non-overlapping starter backlog (preserved on reinstall if already present) |
| `/run/hydrogenbot/slots/` | Ephemeral per-slot heartbeat, PID, and task state files |
| `/run/hydrogenbot/respawn_queue.json` | Requeued/orphaned slot tasks awaiting respawn |
| `/run/hydrogenbot/STOP_ALL_AGENTS` | Emergency drain/pause sentinel file (`touch` to pause, `rm -f` to resume) |
| `/var/log/hydrogenbot/logstream.jsonl` | Local structured JSONL event stream rotated via `/etc/logrotate.d/hydrogenbot` |
| `/var/lib/superbot/mempalace/logstream.sqlite3` | Canonical fleet MemPalace coordination logstream (append via CLI only — never raw SQLite writes) |
| `/var/lib/hydrogenbot/secrets/` | Path-only secret files (`chmod 600`), referenced via systemd `EnvironmentFile=` |

### Hardware & Watchdog Guardrails

- `MAX_ACTIVE_SLOTS = 24` (`Alpha` through `Omega`, dispatched in a single async batch of 24 persistent auto-compacted sessions)
- `RAM_FLOOR_MB = 1536` | `ZRAM_CEILING_PCT = 82.0`
- `HEARTBEAT_STALE_SEC = 90` | `TASK_ORPHAN_SEC = 300`
- `WatchdogSec = 45s` (`Type=notify`) | `OOMScoreAdjust = -500`
- Scheduler cgroup limits: `MemoryMax=128M`, `CPUQuota=15%`
- Audit timer: `OnUnitActiveSec=30s`
- OpenCode headless drop-in: `MemoryHigh=16G`, `MemoryMax=18G`, `OMP_NUM_THREADS=1`, `ORT_INTRA_OP_NUM_THREADS=1`
- Circuit breaker: `6` restarts per `5` minutes

---

## 2. One-Command Install, Dry-Run & Rollback

### Pre-Flight Validation (`--dry-run`)
Runs all 8 staging steps in an isolated `/tmp/hbot-v4-dryrun.*` directory, checks `py_compile` on all 4 Python scripts, validates `task_backlog.json`, and executes a `swarm_telemetry.py` smoke check without touching systemd or `/opt/hydrogenbot`.

```bash
chmod +x install_24slot_master-v4.sh
bash -n install_24slot_master-v4.sh
./install_24slot_master-v4.sh --dry-run
```

### Live Atomic Install
Run as `root` (or via `sudo`) on the target VPS:

```bash
sudo ./install_24slot_master-v4.sh
```

What the installer executes atomically (with timestamped backup + `ERR` rollback trap):
1. Installs `zram-swap.service` (4 GB LZ4, priority `100`), `/etc/sysctl.d/99-hbot-zram.conf`, and `opencode-headless.service.d/20-24slot-swarm.conf`.
2. Installs hardened v3 `greek_slot_scheduler.py` into `/opt/hydrogenbot/`.
3. Installs hardened v3 `agent_worker_loop.py` into `/opt/hydrogenbot/`.
4. Installs `backlog_refill_watcher.py` and `swarm_telemetry.py` into `/opt/hydrogenbot/`.
5. Seeds 24-task `task_backlog.json` (preserves existing backlog if already present).
6. Installs `/etc/logrotate.d/hydrogenbot` and all systemd unit/timer files:
   - `zram-swap.service`
   - `greek-slot-scheduler.service` (`Type=notify`, `After=network-online.target zram-swap.service opencode-headless.service`)
   - `greek-slot-scheduler-audit.service` + `greek-slot-scheduler-audit.timer` (`OnUnitActiveSec=30s`)
   - `hbot-backlog-watcher.service` (`After=network-online.target greek-slot-scheduler.service opencode-headless.service`)
7. Validates Python syntax (`py_compile`) and `task_backlog.json` schema.
8. Reloads systemd, enables/starts services & audit timer, and runs post-install telemetry verification.

### Post-Install Health Verification

```bash
systemctl status zram-swap.service opencode-headless.service greek-slot-scheduler.service greek-slot-scheduler-audit.timer hbot-backlog-watcher.service --no-pager
systemctl list-timers greek-slot-scheduler-audit.timer --no-pager
swapon --show
cat /sys/block/zram0/mm_stat
python3 /opt/hydrogenbot/swarm_telemetry.py
```

---

## 3. Systemd Units & Autonomous Refill Flow

### Boot Ordering
```
zram-swap.service  ──┐
                     ├──▶ opencode-headless.service ──▶ greek-slot-scheduler.service ──▶ hbot-backlog-watcher.service
swap.target        ──┘                                          │
                                                                ▼ (every 30s)
                                                     greek-slot-scheduler-audit.timer
```

### Autonomous Backlog Refill (`backlog_refill_watcher.py`)
- Continuously tails `/var/log/hydrogenbot/logstream.jsonl`.
- Detects inode/size truncation across `logrotate` rotations and reopens cleanly without losing tail position.
- Enforces a `45s` cooldown between refill triggers.
- When `BACKLOG_REFILL_NEEDED` fires, prompts the OpenCode orchestrator (`http://127.0.0.1:4096`) to decompose and enqueue fresh path-isolated tasks so none of the 24 slots go idle.

---

## 4. Latest OpenCode TUI & Operator Monitoring Instructions

### Attach to the Headless OpenCode TUI
Attach interactively to the running headless server without interrupting background slots:

```bash
opencode attach http://127.0.0.1:4096
```

If the TUI disconnects or after an `opencode.service` reboot (`Interaction cancelled because the location shut down`):
1. Confirm the server is healthy:
   ```bash
   systemctl status opencode-headless.service --no-pager
   curl -sf http://127.0.0.1:4096/global/health || curl -sf http://127.0.0.1:4096/
   ```
2. Re-attach immediately — persistent sessions resume state:
   ```bash
   opencode attach http://127.0.0.1:4096
   ```
3. Inside the TUI:
   - Use `/goal` to inspect or update the active orchestrator or child session goal (strictly `<= 4,000` characters).
   - Keep `Alpha`–`Omega` sessions open and auto-compacting — do **not** close slots between waves.
   - Check for HTTP `429` burst backoffs before manually respawning; let `greek_slot_scheduler.py` apply jittered backoff first.

### Live Dashboards & Inspection

```bash
# Live 5-second swarm telemetry view
watch -n 5 python3 /opt/hydrogenbot/swarm_telemetry.py

# JSON telemetry output or append snapshot to MemPalace logstream
python3 /opt/hydrogenbot/swarm_telemetry.py --json
python3 /opt/hydrogenbot/swarm_telemetry.py --append-logstream

# Scheduler slot table and respawn queue
python3 /opt/hydrogenbot/greek_slot_scheduler.py status
cat /run/hydrogenbot/respawn_queue.json

# Live local JSONL event stream
tail -f /var/log/hydrogenbot/logstream.jsonl

# Service logs
journalctl -u greek-slot-scheduler.service -u greek-slot-scheduler-audit.service -u hbot-backlog-watcher.service -n 100 --no-pager
```

### Clean Drain, Pause & Resume

```bash
# Pause new slot dispatches gracefully (let in-flight steps finish)
touch /run/hydrogenbot/STOP_ALL_AGENTS

# Resume continuous 24-slot execution
rm -f /run/hydrogenbot/STOP_ALL_AGENTS
```

### Canonical MemPalace Logstream Verification
Always append via the CLI (never raw SQLite inserts) with an explicit Greek agent name:

```bash
/usr/local/bin/mempalace logstream append --json \
  --stream project/hydrogenbot \
  --room coordination \
  --from-agent <greek_name> \
  --type status.update \
  --corr <corr_id> \
  --topic <topic> \
  --body "<summary>"
```

**Read-back verification rule:** grep strictly by the exact returned `event_id` — **never** combine `event_id|agent_name` (which can false-positive on older rows from that agent):

```bash
/usr/local/bin/mempalace logstream list \
  --stream project/hydrogenbot \
  --room coordination \
  --limit 300 | grep -F "<exact_event_id>"
```

---

## 5. Bidirectional GitHub Copilot MCP Bridge

1. **Outbound (OpenCode VPS -> GitHub Copilot MCP):**
   - Configure MCP endpoint `https://api.githubcopilot.com/mcp/` using a scoped token stored in `/var/lib/hydrogenbot/secrets/` (`chmod 600`, path-only reference, never echoed in logs or committed).
2. **Inbound (Copilot Cloud -> Repo/Orchestrator):**
   - Commit `.github/copilot-mcp-config.json` with read/coordination permissions scoped strictly to non-secret repo paths.
   - Maintain a GitHub Issue / PR comment relay fallback if direct MCP transport is unavailable.
3. **Rule:** Never place raw API keys, Kalshi/Poly credentials, or private tokens in MCP configs, PR comments, or MemPalace events.

---

## 6. Standing HydrogenBot Guardrails & Dispatch Policy

### Dispatch & Concurrency
- Maintain **24 actively working concurrent persistent auto-compacted sub-agent sessions (`Alpha`–`Omega`)**, dispatched in a **single async batch of 24**.
- Zero idle rule: when waiting on a background shell/test/backtest, immediately move on to all remaining non-dependent tasks (do not poll/sleep repeatedly).
- All 24 subagents share the pytest flock and take turns: `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`.
- `Sigma` continuously advances the Terabox `.zst` parallel backtest child `/goal` (`$10,000 -> >= $3,250,000`), executing `>= 2` fresh task-relevant web searches at the end of every turn, implementing actionable findings, and storing results in MemPalace.

### Trading & Runtime Safety Locks
- `DRY_RUN=true`; both `CONFIRM_LIVE` flags remain `false`. Zero live orders.
- `PLATT_CALIBRATION_ENABLED=False` until a leakage-free `n >= 100` holdout beats raw Brier `0.2143` (note: check `math.isfinite()` *before* clamping in `platt_scale()` and `brier_score()`).
- **Do NOT alter** either `2.0s` `shared_exposure.db` snapshot loop (`start_kalshi_snapshot_publish_loop` / Poly `_snapshot_loop`); interlock requires `< 5.0s` freshness. Throttle only `mempalace_bridge.py:heartbeat()` (`MEMPALACE_HEARTBEAT_INTERVAL_S=900`).
- Epoch ruin trigger uses epoch-scoped `epoch_peak_equity` (not lifetime `peak_equity`) to prevent infinite auto-reset loops.
- Secrets: authorized to read/wire/rotate via path-only references (`/var/lib/hydrogenbot/secrets/`, `chmod 600`, systemd `EnvironmentFile=`). Never echo raw values in logs, chat, MemPalace, or git.

### Git & Research Discipline
- No destructive git (`reset --hard`, `push --force`, `clean -fd`). Explicit-path staging only.
- Append-only `TASK_LEDGER.MD`.
- Push with `git push origin HEAD:main` and verify `git ls-remote origin refs/heads/main` matches `HEAD`.
- Qlib runs strictly offline in a separate venv (`>= 5435523`, never PyPI `0.9.7`, never in the hot path).

### Tombstoned Strategies (Do Not Re-Run)
- Taker lag-arb, A3 1-tick cap widen, `PER_TRADE_PCT` bump
- Naive 5 bps jump-size cancel-ahead, 40–49c band (`n=7`), self-price basis derivations
- Qlib in hot path / PyPI `0.9.7`, leaked Platt `0.2120`, 54k-cell micro-grids
- Deleting reusable simulator scripts during scratch cleanup
- Changing `2.0s` `shared_exposure.db` snapshot loops to `15min`



---


## Appendix B — Calibration Directive Reference (`HYDROGENBOT_CALIBRATION_DIRECTIVE.md`)


# HydrogenBot Comprehensive Calibration & Execution Directive

**Version:** 2026-12-27 (Plan-First / 3-Wing Orchestrated Edition)  
**Target:** HydrogenBot Orchestrator (OCI dry-run host `/opt/HydrogenBot`)  
**Mode:** `DRY_RUN=true` ONLY — zero live orders, zero `CONFIRM_LIVE=true`, 100% dry/live code parity  
**Goal:** Sustain **high-volume, verified fee-adjusted net-positive trading** so dry-run balances on **both Kalshi and Polymarket US** trend steadily toward `>= $1,000,000` via settled trades only, with `0 failed` e2e tests and verified live readiness.

---

## 0. Executive Corrections Before Touching Any Calibration Knob

Your pasted reasoning surfaces three real strategic traps that must be corrected **before** any gate, signal, or sizing multiplier is loosened:

1. **Do NOT chase volume (`>= 20/hr`) on negative-EV slices.**
   - Your own read notes that *Kalshi taker mode is negative in every bucket* and *recent Cohort C / 388-settled overall P&L is mixed or negative*. Raising trade frequency on negative-EV or uncalibrated slices multiplies losses faster and triggers `PENALTY_ANTI_GAMING` / `PENALTY_EV_CALIBRATION_GUARD`.
   - **Rule:** High volume is earned strictly from **verified fee-adjusted net-positive EV** (`net_ev_cents > 0`), primarily by shifting eligible flow into **maker execution** (zero maker fee, honest fill simulation) and unblocking real discovery/book/oracle defects — **never** by relaxing EV floors to force fills.

2. **Do NOT add `if config.DRY_RUN:` strategy branches or let a reward score override failed deterministic gates.**
   - Overriding a rejected EV/cushion gate because a candidate's reward score is in the top quantile breaks **dry/live parity** (`AGENTS 11b`) and bypasses the very gates that prevent losing trades.
   - **Rule:** Keep **one code path** for dry and live. Implement every calibration lever as an **explicit config parameter** (not a `DRY_RUN`-only code branch). Use the calibrated reward model **only** to **re-rank** gate-passed candidates and (once validated with `n >= 50` settled trades) apply a **bounded sizing multiplier** within all hard caps.

3. **Do NOT calibrate a sizing multiplier on top of broken risk caps or corrupted P&L.**
   - Four `Must fix` defects from the latest code audit directly contaminate sizing, P&L, and fail-closed safety (`gates.py:840-878`, `trader.py:477-527`, `sizing.py:284,570-582`, `risk.py:173-186`). Fix those **first**, otherwise the reward weights and calibration loop will learn from phantom edges and un-capped risk.

4. **Investigate `Signal PASS ... model_prob=0.7 edge=-24c` immediately.**
   - Your log grep flagged a signal **passing** while reporting **`edge=-24c`**. Either `edge` is logged in the wrong sign/unit/side (YES vs NO), or a signal path is bypassing the net-EV check. Treat this as a P0 diagnostic before calibrating `MODEL_MIN_EDGE_CENTS` or `MIN_EV_EDGE_PCT`.

---

## 1. Orchestrator Role & Active 3-Wing Mesh

Maintain the **plan-first, delegate-execution** posture: you plan, decompose, verify evidence/math, enforce guardrails, audit diffs/commits, maintain live-readiness tracking, and coordinate Tier 1 reviews. **Delegate hands-on edits, diagnostics, log forensics, pytest sweeps, and calibration runs to your 3 active OAK Greek-letter subagents.**

**Rolling floor AND ceiling:** **EXACTLY 3 active Greek-letter subagents** (currently **Sigma**, **Omicron**, **Beta**). Communicate bi-directionally with all wings and between wings via the **canonical hub DB `/var/lib/superbot/mempalace/logstream.sqlite3` (707MB)** — never the stale 290KB `/home/ubuntu/.mempalace/logstream.sqlite3` — plus ongoing shared group chats.

| Wing | Current Hand | Immediate Scope | Next Queued Scope (as slots free) |
| :--- | :--- | :--- | :--- |
| **Wing 1 — Kalshi Signals, Discovery & Risk** | **Omicron** | Finish Kalshi gate-passed candidate re-ranking | P0 `edge=-24c` Signal PASS audit; Kalshi `Must fix` items (`trader.py:477-527`, `risk.py:173-186`, `trader.py:1670-1717`); 14 `available_markets` entry-window + `759+` dead-zone proof; maker-mode opportunity expansion |
| **Wing 2 — Poly US, Feeds, Gates & E2E Tests** | **Beta** | Finish Poly US gate-passed re-ranking + scheduled refresh job | Poly `Must fix` items (`gates.py:840-878`, `gates.py:290-299,339-345`, `sizing.py:284,570-582`, `poly_us_trader.py:3274-3289`); `signals.py:1596-1609` exit-timing lot bug; `429 waiting 0.0s` backoff; chunked pytest sweeps to `0 failed` |
| **Wing 3 — Orch-RM, Calibration & Tier 1 Review** | **Sigma** | Finish calibrated weights API / atomic weights file / CLI refresh | `orch_rm.py` neutral `0.0`/`None` fix + double-addition bug (`2.0+3.0=5.0` -> mutually exclusive); empirical gate calibration matrix; outbox/retry fixes (`n8n_client.py:599-625,692-713`); `local_db.py` migration guard; independent Greek-letter Tier 1 `review.verdict` (`APPROVE`) |

---

## 2. Phase 0 — Mandatory Preflight Audit (Read-Only, Run Immediately)

Before changing any calibration threshold, collect exact ground-truth numbers (never estimate or blend cohorts; use SQLite **space timestamps** `'YYYY-MM-DD HH:MM:SS'`, not `'T'`):

1. **Exact Venue Balances & Settled Cohort Stats**
   - Kalshi: `/var/lib/hydrogenbot/kalshi-paper-state.json` (`start_balance`, `pnl`, `equity`, `ledger` count) + `/var/lib/hydrogenbot/kalshi_local_dry.db` broken down by:
     - **Execution mode:** `maker` vs `taker` (`AGGRESSIVE_FILL`).
     - **Entry price bucket:** `<15c`, `15-29c`, `30-49c`, `50-69c`, `70-84c`, `85-99c`.
     - **Asset / series:** `KXBTC15M`, `KXETH15M`, `KXSOL15M`, `KXDOGE15M`, `KXXRP15M`, `KXHYPE15M`, `KXNEAR15M`, `KXZEC15M`, vs `KXCRYPTOLEAD15M`.
     - **Cohort:** Fixed post-change cohorts only; compute `n`, `W/L`, `WR%`, `GrossW`, `GrossL`, `Net`, `PF` (`0.00` when `gp==0, gl>0`; `inf` when `gl==0, gp>0`), `$/hr`, and `max_drawdown`.
   - Polymarket US: locate active state/DB path, confirm `0` orders vs any settled/open rows, and record redacted balance + active cycle count.

2. **Full Rejection Funnel (Separate Kalshi & Poly US, `_PID`-filtered to live processes)**
   - Strip timestamps, PIDs, tickers, and trailing `(exit: ...)` annotations before counting so `(exit: Volatile regime ...)` is never miscounted as the primary rejection reason.
   - Separate standard 15M crypto markets from `KXCRYPTOLEAD15M` (ranking markets).
   - For Kalshi `available_markets`: log `(ticker, close_time, minutes_left, minutes_in, yes_bid, yes_ask, no_bid, no_ask)` across one full 15-minute window (`:00` to `:15`) to confirm whether `tradable_brackets=0` is truly market timing (`8.0-14.5m ELAPSED`) or a `market_finder.py` / `120s` cache / `no_trade_cycles` counter bug.
   - For Poly US: capture 5 raw `unmodelled_no_spot_strike` slugs (`n=174`), 1 raw HTTP 200 `get_market_book` JSON sample (keys + non-secret numerics), and exact frequency of `429 waiting 0.0s`.

3. **Active Config Snapshot (Non-Secret Keys Only)**
   - Capture current `.env` vs `config.py` defaults vs `deploy/config-fingerprint.references` (`dry` and `live`) for: `MIN_EV_EDGE_PCT`, `GATES_MIN_CUSHION_Z`, `MODEL_PROB_MIN`, `MODEL_MIN_EDGE_CENTS`, `ENTRY_WINDOW_START_MIN`, `ENTRY_WINDOW_END_MIN`, `ENTRY_BAND_MIN`, `ENTRY_BAND_MAX`, `UNDERDOG_ENTRY_MIN`, `AGGRESSIVE_FILL`, `NO_ONLY`, `MAKER_GATES_ENABLED`, `MAX_OPEN_POSITIONS`, `MAX_ORDERS_PER_CYCLE`, `MAX_ORDERS_PER_DAY`, `PER_TRADE_PCT`, `WINDOW_TRADE_PCT`, `TOTAL_CASH_TRADABLE_PCT`, `MAX_TRADE_RISK_DOLLARS`, `HEDGE_MIN_NO_ENTRY_CENTS`, `POLY_CORRELATED_EXPOSURE_PCT`.

---

## 3. Phase 1 — Close Audit Must-Fix & Critical Should-Fix Defects First

No reward-conditioned sizing multiplier goes live until **all 4 Must-fix** items are committed, unit-tested, and Tier-1 `APPROVE`d:

### Must-Fix (Wave 1 — Blocking)
1. **`gates.py:840-878` — Remove fake fresh spot timestamps.**
   - Delete synthetic `spot_state["timestamp"] = time.time()` writes on quote-derived fallback prices.
   - Fail closed when a supported asset has no real spot. Keep an explicit no-feed allowlist only if non-feed markets genuinely require it.
2. **`trader.py:477-527` — Make Kalshi sizing exceptions fail closed.**
   - In `_pre_trade_check`, return `False` inside the `sizing.calculate_sizing` `except Exception` block (matching Poly US).
   - Regression test: mock `calculate_sizing` raising `RuntimeError` → assert no order is placed.
3. **`sizing.py:284,570-582` + `poly_us_trader.py:3274-3289` — Fix Poly US correlated exposure cap.**
   - Derive asset explicitly using `risk.market_asset` / `_poly_asset` and pass it in `SizingInputs` (no `KX`-only check that leaves `asset=""`).
   - Read correlated exposure percentage from config (`POLY_CORRELATED_EXPOSURE_PCT`, resolving missing definition in `config.py`).
   - Regression test: `portfolio=$1,400`, existing `BTC` exposure `$300` → remaining 20% cap `$0`, `$19.90` order blocked.
4. **`risk.py:173-186` — Remove self-clearing drawdown halt.**
   - Delete the `elif` at lines `180-186` that clears a drawdown halt and resets `session_high = cash` when `exposure <= 1e-6` and `cash >= start_balance`.
   - Regression test: `start=$1,000`, `peak=$1,300`, `cash=$1,010`, `exposure=0` (`-22.3%` DD > 15% halt) → halt remains active and `session_high` remains `$1,300`.

### High-Value Should-Fix (Wave 2 — Parallel / Immediate Follow-Up)
5. **`gates.py:290-299,339-345` — Source-matched spot age.**
   - Return `(price, age)` from `spot_for` (or read age from `_spot_cache_cb` when Coinbase supplies the price) so fallback age never comes from Binance's cache.
6. **`trader.py:1670-1717` — Atomic settlement replay.**
   - Prevent `apply_settlement_pnl` committing `pnl_ledger` while a failed `set_bot_state_batch` causes permanent loss of `session_pnl` on duplicate retry. Move `paper_mode.add_pnl` and `risk.update_daily_pnl` after state write succeeds (or execute in a single SQLite transaction). Add failure-injection test.
7. **`signals.py:1596-1609` — Exit-timing lot rounding.**
   - Replace `max(0.1, ...)` with `floor_contracts` (min `0.01`), cap at original `sig.contracts`, and recompute fee-inclusive `dollar_risk`. Add sub-`0.1` contract test (e.g. `0.05 * 0.75` must not become `0.1`).
8. **`n8n_client.py:692-713` — Preserve deterministic `event_id`.**
   - Use `event_id = str(data.get("event_id") or uuid.uuid4())` so `event_outbox.event_id UNIQUE` dedupes retries.
9. **`n8n_client.py:599-625` — Rotate nonce/timestamp inside retry loop.**
   - Move timestamp, nonce, signature, and header creation inside `for attempt`. Add `max_retries > 1` test asserting nonce changes across attempts.
10. **`local_db.py:262-275,2845-2851` — Safe schema migrations.**
    - Check `PRAGMA table_info` before `ALTER TABLE` (or catch duplicate-column `OperationalError` only; re-raise lock/disk/other errors).
11. **`pyproject.toml` + `tests/test_packaging.py` — Import graph & local `mempalace`.**
    - Add missing top-level runtime modules (or package discovery), reconcile PyPI `mempalace>=0.1.0` with `requirements.txt`, and make packaging test walk the real import graph.
12. **Poly US `429 waiting 0.0s` backoff.**
    - Honor `Retry-After` header with jittered exponential backoff and minimum sleep floor on HTTP 429s in `polymarket_us_client.py` (never `0.0s` spin-retry).

---

## 4. Phase 2 — Calibrating `scripts/orch_rm.py` & the Reward Loop

Fix the shadow reward layer so it produces clean, unhackable preference signals aligned with `arXiv:2606.13598` (*Orch-RM: Reward Modeling for Multi-Agent Orchestration*, Bradley-Terry `p*(y_1 > y_2 | x) = sigma[r*(x, y_1) - r*(x, y_2)]`):

1. **Fix double-addition & neutral-EV bugs in `scripts/orch_rm.py`:**
   - **Check duplicates first:** `grep -n -C 2 'REWARD_NET_EV\|PENALTY_NET_EV\|PENALTY_EV_CALIBRATION\|net_ev_cents' scripts/orch_rm.py`.
   - **Mutually exclusive positive reward:** Apply `REWARD_NET_EV_POSITIVE_CORROBORATED` (`3.0`, only when realized P&L `>= 0` and PF `>= 1.00`) **OR** `REWARD_NET_EV_POSITIVE` (`2.0`), **never both (`2.0 + 3.0 = 5.0`)**.
   - **Tri-state EV classification:**
     - `net_ev_cents is None` or `0.0` (non-trading engineering plans, diagnostics, reviews, or break-even): **NEUTRAL** (`0.0`, `is_bad=False`). Do **NOT** modify `test_penalty_classifier_clean_plan` to inject fake positive EV.
     - `net_ev_cents < 0`: **PENALTY** (`PENALTY_NET_EV_NEGATIVE`, scaled consistently with unit tests) and `z_l` (`is_bad=True`).
     - `net_ev_cents > 0`: **REWARD** (uncorroborated `2.0` vs corroborated `3.0`).
   - **EV calibration guard:** Keep `PENALTY_EV_CALIBRATION_GUARD` (`-8.0`) firing whenever high claimed `+EV` coincides with negative realized P&L.
   - **Align negative-EV test contract & inverted assertion** (`clean_feature > bad_feature` in `test_penalty_classifier_penalty_feature`). Run `pytest tests/test_orch_rm.py -q --tb=short` to `0 failed`.

2. **Empirical Calibration of Reward Weights (Sigma's API/Weights Loop):**
   - Fit weights across **both venues' settled trades** using **time-split out-of-sample validation** (train on earlier settled trades, evaluate on most recent holdout; never fit and score on the same window).
   - Use **Bayesian / L2 shrinkage toward `1.0` (neutral)** when a bucket has `< 50` settled trades so small-sample noise (e.g., Cohort B `15-29c` vs Cohort A `15-29c` sign flip) cannot blow up sizing.
   - **Atomic weights persistence:** Write weights to a temp file in the same directory, validate finite bounds & schema, then `os.replace()`. Record file hash + sample `n` + holdout `PF` / `Brier score` in logstream.
   - **Scheduled refresh job:** Trigger refresh only when new settled trades cross a threshold (e.g., `+20` settled) or on a calm cadence; never overwrite good weights if the new fit fails holdout validation.

3. **Safe Reward-Conditioned Sizing Multiplier (Config-Gated, Parity-Safe):**
   - **Preconditions:** All 4 Wave 1 `Must fix` items merged + Tier 1 `APPROVE`, and `orch_rm.py` tests `0 failed`.
   - **Design:** A single **config-gated multiplier** (default disabled `REWARD_SIZING_ENABLED=false` in code; enabled explicitly via config during the measured experiment) applied **only after** a candidate passes **all** deterministic gates:
     ```python
     # Pseudocode — never bypass Kelly, drawdown, staleness, cash, or MAX_TRADE_RISK_DOLLARS
     mult = clip(1.0 + k * centered_calibrated_reward, REWARD_MULT_MIN, REWARD_MULT_MAX)
     # Recommended initial conservative bounds:
     # REWARD_MULT_MIN = 0.50, REWARD_MULT_MAX = 1.25 (never jump to 2x-5x before n >= 50)
     # Shrinkage: blend mult toward 1.0 by n / (n + 50) for thin buckets
     ```
   - **Hard invariant:** `final_dollars = min(base_dollars * mult, kelly_dollars, max_trade_risk_dollars, correlated_remaining_cap, available_cash_cap)`. If `kelly_dollars <= 0`, return `0.0` unconditionally.

---

## 5. Phase 3 — Calibrating Signals, Parameters & Gates (One Isolated Lever at a Time)

Do **not** edit 10 knobs at once. Change **one isolated config lever**, run a fixed-cohort measurement window, record before/after metrics in logstream, and **rollback automatically** if `$/hr` and `PF` worsen.

### Priority Calibration Order (Highest Expected Impact First)

1. **Fix `model_prob` Calibration & `edge=-24c` Anomaly (Highest Leverage)**
   - Measure **reliability curve / Brier score / calibration slope** of `model_prob` vs actual binary settlement outcome (`0` or `1`) across settled trades by asset and price bucket.
   - If `model_prob=0.70` wins only `0.45` of the time, the **probability model** is overconfident — lowering `MIN_EV_EDGE_PCT` makes the bot lose money faster. Calibrate the probability/volatility input (`MODEL_PROB_CALIBRATION_ENABLED`, `MODEL_VOL_MAX` — also clean up the 4x duplicated assignments at `config.py:809-833`!).
   - Fix whatever caused `Signal PASS ... model_prob=0.7 edge=-24c` so no negative-edge signal prints or routes as PASS.

2. **Execution Style Shift: Maker-First Over Negative Taker Flow**
   - Since taker mode is fee-burdened and historically negative across buckets while maker has `0` fee, **prioritize unlocking safe maker flow** where spreads and fill realism support positive expectancy:
     - Validate `MAKER_GATES_ENABLED` and `honest_fill_simulator` assumptions (never assume 100% passive fills!).
     - Measure maker fill rate, markout at `+5s / +30s / expiry`, and **adverse selection** (do fills occur disproportionately right before spot moves against us?).
     - Restrict `AGGRESSIVE_FILL` (taker) strictly to high-edge dislocations where `net_ev_after_taker_fee >= hurdle`.

3. **Asset & Market-Type Filtering (Remove Structurally Unmodelled / Unprofitable Flow)**
   - Split and track `KXCRYPTOLEAD15M` (ranking markets — binary GBM inapplicable) separately from standard 15M binary crypto markets (`gates.py:828-834`). Stop burning orderbook/429 budget on markets that can never pass GBM gates.
   - On Poly US, resolve `unmodelled_no_spot_strike` (`n=174`) by verifying the exact slug format and mapping supported spot indices cleanly — do **not** bypass `spot_for()` for unmapped assets.
   - Consider expanding Poly US beyond only `92-99c` high-certainty scanning **only** once the correlated exposure cap (`sizing.py`) and readable-book / `429` backoff bugs are fixed and backtested with positive fee-adjusted EV.

4. **Entry Window & Cushion Tuning (Data-Driven, Not Guessing)**
   - Analyze settled `PnL`, `PF`, and `WR` by `minutes_in` (`8.0` to `14.5` elapsed) and by `cushion_z` decile.
   - **Hypotheses to test one at a time:**
     - If late-window entries (`12.5-14.5m`) show high pin-risk losses, tighten `ENTRY_WINDOW_END_MIN` or raise `cushion_z` in the final 2–3 minutes only.
     - If early-window (`8.0-10.0m`) has strong positive EV with wide maker spreads, keep/focus maker flow there.
     - Test `MIN_EV_EDGE_PCT` (`0.01` vs `0.03` vs `0.05`) and `GATES_MIN_CUSHION_Z` (`0.10` vs `0.25` vs `0.50`) as **paired empirical sweeps on historical settled tape + honest fill sim** before moving live `.env`.
   - Note: Reconcile `.env` (`MIN_EV_EDGE_PCT=0.01`, `GATES_MIN_CUSHION_Z=0.10`) with `deploy/config-fingerprint.references` (`0.05`, `0.50`) deliberately via Tier 1 review — never silently loosen reference fingerprints just to make a test pass.

5. **Price-Band Consistency (Avoid Sign-Flip Overfitting)**
   - Cohort A (`15-29c`: `-$222.21`, PF `0.47`) and Cohort B (`01-29c`: `+$20.78`, PF `1.08`) disagreed on sub-30c underdogs; Cohort C (`n=18`, too small!) currently shows sub-50c positive (`+$52.34`) and `>=50c` negative (`-$17.34`).
   - **Rule:** Do **not** ban or uncap a price band from `n < 50` settled trades. Compute **confidence intervals / bootstrap lower bounds** on EV per bucket before locking `ENTRY_BAND_MIN` / `UNDERDOG_ENTRY_MIN`.

6. **Dynamic Position Sizing & Compounding (After Positive Edge Is Verified)**
   - Use **fractional Kelly** (e.g., quarter-Kelly `0.25x` initially, bounded by `PER_TRADE_PCT` and `MAX_TRADE_RISK_DOLLARS`) once `model_prob` is calibrated — Kelly naturally scales balance smoothly toward `$1M` on true positive EV while keeping drawdown controlled.
   - Keep `kelly_dollars <= 0 -> return 0.0` strictly fail-closed.
   - Add **volatility-scaled sizing** (realized 15m vol shock cuts size automatically) and **per-asset correlation cap** across **both** Kalshi and Poly US combined so two simultaneous `BTC` bets cannot double-expose the account.

---

## 6. Additional Improvements & High-Leverage Suggestions

1. **Pre-Trade EV & Post-Trade Markout Attribution Dashboard (SQLite View / CLI)**
   - Guarantee every settled order records: `model_prob`, `market_implied_prob`, `fee_cents`, `claimed_net_ev_cents`, `realized_pnl_dollars`, `exec_mode` (`maker`/`taker`), `minutes_in`, `cushion_z`, `spot_source` (`shm`/`binance`/`coinbase`), `spot_age_ms`, `spread_cents`, `reward_score`, `reward_mult`, and `markout_5s`/`markout_30s`.
   - Verify `signals.outcome_pnl` backfill is actually populating on real post-`357` rows (not just unit tests).

2. **Realized-vs-Claimed EV Monitoring ("Edge Decay Alarm")**
   - Rolling window (`n=30` settled): compute `mean(realized_pnl_per_contract) - mean(claimed_net_ev_cents)`.
   - If the gap exceeds `-3c/contract` consistently, automatically shrink `REWARD_MULT_MAX` back toward `1.0`, emit a `calibration.drift` event to canonical logstream, and open a Wing 3 diagnostic — don't wait for a drawdown halt.

3. **LLM Consensus Health & Latency Gating**
   - Track LLM eval timeout/error rate and incremental lift (`PF` with LLM agree vs disagree vs timeout-fail-open). If LLM eval adds zero lift or stalls 15s cycles, keep it in shadow/logging mode until calibrated.

4. **429 Budget & Discovery Efficiency**
   - Separate discovery polling from active-window orderbook polling. Never fetch orderbooks for markets outside the `8.0-14.5m` entry window or ranking markets (`KXCRYPTOLEAD15M`).
   - Implement shared per-venue **token-bucket rate limiting** with `Retry-After` respect so 429s drop to near zero.

5. **Memory & Thread Hygiene (Deferred Safe Cleanups)**
   - Cap/TTL-evict Poly US `_bbo_ttl_cache`, `_book_ttl_cache`, and `_preview_validated` (`poly_us_trader.py:413-470,890,2254-2264`).
   - Use `with ThreadPoolExecutor(max_workers=5) as executor:` in `trader.py:1581-1596` instead of the throwaway `lru_cache` pool.
   - Harden `api/price.js:7-35` with symbol allowlist, `encodeURIComponent`, and `AbortSignal.timeout`.
   - **Hold:** Do **not** touch dirty `recorder_retention.py`, `docs/RESEARCH_ROUNDS.md`, or untracked `check_*.py` without explicit user approval. Verify zero systemd/cron/script callers before removing any of the 5 unused modules (`book_view.py`, `crossvenue_collect.py`, `probe_band.py`, `sweep_alpha.py`, `grid_latency.py`).

6. **Rolling Paper-to-Live Readiness Checklist (`reports/live_readiness.md`)**
   - Keep updated every wave with concrete pass/fail evidence:
     - `[ ]` All 4 Wave 1 `Must fix` defects closed + Tier 1 `APPROVE`.
     - `[ ]` Full pytest suite `0 failed` (chunked foreground runs; 0 skips/xfails added).
     - `[ ]` `orch_rm.py` neutral `0.0`/`None` + no double-addition + `0 failed` tests.
     - `[ ]` `edge=-24c` Signal PASS anomaly explained & fixed.
     - `[ ]` Kalshi `759+` consecutive dead-zone cycle root cause proven & fixed.
     - `[ ]` Poly US `429 waiting 0.0s` + `unmodelled_no_spot_strike` + readable book fixed; Poly placing verified dry-run orders.
     - `[ ]` `model_prob` Brier score / calibration curve computed on `>= 50` settled trades.
     - `[ ]` Positive net P&L, `PF > 1.10`, and rising `$/hr` sustained on a fixed cohort (`n >= 50` settled) on **each** venue under honest fill simulation.
     - `[ ]` `100%` dry/live code parity verified (zero `DRY_RUN`-only strategy branches).

---

## 7. Non-Negotiable Guardrails & Acceptance Criteria

- **`DRY_RUN=true` only** — zero live orders, zero `CONFIRM_LIVE=true`, zero relaxed live risk caps.
- **Zero secrets** printed, logged, or committed (never `.env`, `/etc/hydrogenbot/*.env`, API keys, tokens, private keys, or SQLite DBs).
- **Never alter cash/balance/ledger or erase order history.** On every 3rd cooldown: cooldown-only reset + **Diagnose & Adapt Trigger**.
- **Preserve `/etc/systemd/system/hydrogenbot-recorder-kalshi-depth.service.d/zz-l2-record.conf` verbatim** and never kill `kalshi_depth_recorder`.
- **Pyth Network permanently removed.** Do **not** pause `superbot-jobs.timer`.
- **Deterministic safety gates fail closed** (`spot`, `staleness`, `drawdown halt`, `kill switch`, `sizing exceptions`, `kelly_dollars <= 0 -> return 0.0`, `MAX_TRADE_RISK_DOLLARS`). LLM eval errors/timeouts fail open with audit logging.
- **Mandatory independent OAK Greek-letter Tier 1 `review.verdict` (`APPROVE`)** recorded in `/var/lib/superbot/mempalace/logstream.sqlite3` (707MB) for every change touching risk caps, sizing bounds, EV/gates, or LLM consensus. Never self-approve.
- **Foreground systemd stop/start/restart only (NO `&`).** No backticks inside double-quoted `git commit -m "..."`.
- **No `sleep 900`** — continuously ship verified, tested improvements. `max auto-continues = 1000000`.
- **Statistical honesty:** Hold profitability claims until `n >= 50` settled trades on a fixed cohort. Report `PF=0.00` when `gp==0, gl>0` (`inf` when `gl==0, gp>0`; `N/A` only when both `0`).

---

## 8. Advanced Microstructure, Risk, Experimentation & Reliability Upgrades

### 8.1 Counterfactual Shadow Tape for Rejected Candidates (Fixes Survivorship Bias)
- Calibration that inspects only *filled* trades cannot tell whether a gate is blocking real losers or starving profitable flow.
- Log a compact shadow row for every rejected candidate (`ts`, `venue`, `ticker_or_slug`, `primary_gate`, `model_prob`, `entry_cents`, `claimed_net_ev_cents`, `cushion_z`, `minutes_in`, `exec_mode`) and backfill its eventual binary settlement outcome (`0` or `1`).
- Use this shadow tape in Wing 3 to prove which gates have positive *value added* (average counterfactual EV of rejected candidates `< 0`) vs. gates that are unnecessarily choking volume (`> 0`).

### 8.2 Portfolio Net Crypto-Delta / BTC-Beta Cap
- Fixing the per-asset correlated cap prevents stacking multiple `BTC` bets, but sharp BTC moves simultaneously drag `ETH`, `SOL`, `DOGE`, `XRP`, `NEAR`, and `ZEC` (high cross-asset beta).
- Add a **portfolio-level directional crypto-delta cap** aggregating bullish (`YES`) vs. bearish (`NO`) notional across correlated crypto binaries weighted by trailing BTC beta, so the bot cannot hold eight correlated directional bets disguised as diversification.

### 8.3 Settlement-Index Basis Uncertainty (`spot` vs. CF Benchmarks RTI)
- Near expiry (`12.0-14.5m` elapsed), even a small basis gap between Binance/Coinbase spot and the venue's actual settlement index can flip binary probability near the strike.
- Track rolling `spot - RTI` mean and standard deviation per asset. Inside the final 3 minutes, fold that basis variance directly into GBM sigma (`sigma_eff = sqrt(sigma_price^2 + sigma_basis^2)`) rather than assuming raw spot equals settlement price.

### 8.4 Maker Quote Cancel-on-Spot-Jump Guard (Adverse-Selection Control)
- Zero maker fees only yield positive EV if resting orders aren't repeatedly picked off by faster traders after spot jumps.
- Add a fast-cancel trigger when spot moves against a resting maker quote by `> X bps` (and measure cancel-to-ack latency). Pair with `+1s`, `+5s`, and `+30s` fill markouts to separate genuine spread capture from toxic fills.

### 8.5 Cross-Venue Implied-Probability & Lead-Lag Tracker
- Compare live Kalshi vs. Polymarket US implied probabilities for identical underlying assets and expiry windows (`BTC`, `ETH`, `SOL`).
- Track (a) pure opposite-side dislocations where `ask_YES_venueA + ask_NO_venueB < $1.00 - fees`, and (b) which venue's book reprices first after a spot impulse (use the faster venue as an informative quote-placement signal for maker orders on the slower venue).

### 8.6 Sequential Early-Rollback Rule (Faster Than Waiting for `n = 50`)
- Keep `n >= 50` settled trades as the bar for **claiming profitability or promoting a parameter change**.
- Add an **early-rollback trigger** (e.g., bootstrap/Wilson lower or upper bound or SPRT on net P&L per trade) so clearly bleeding experiments auto-revert at `n = 20-30` instead of burning dry-run capital waiting for 50 trades.

### 8.7 Time-of-Day & Volatility-Regime Stratification
- Spread width, fill probability, and jump risk in 15m crypto binaries differ sharply between weekday US market hours, EU/Asia sessions, and thin weekends.
- Stratify calibration, Brier score, maker fill rates, and `PF` by **session bucket** (US / EU / Asia / Weekend) and **realized volatility tercile** so dead-weekend noise doesn't contaminate weekday parameter tuning — and vice versa.

### 8.8 L2 Depth-Walk Fill Realism & Liquidity Ceiling Toward `$1,000,000`
- At `$10k` equity, top-of-book depth often absorbs paper trades easily; on the path past `$50k-$250k`, 15m crypto binary books cannot be filled at top-of-book without severe market impact.
- Replay candidate paper orders against recorded L2 snapshots from `kalshi_depth_recorder` (full-ladder VWAP fill + conservative queue priority for maker orders) to measure true **capacity-adjusted `$/hr`**. Ensure `sizing.py` caps orders by real available depth so dry-run compounding toward `$1M` stays honest.

### 8.9 Crash-Consistency, Reconciliation & Operational Hygiene
- **Restart-persistence test:** Simulate `SIGTERM` mid-cycle with an active drawdown halt, an open position, and a queued settlement. Assert `session_high`, drawdown-halt flag, open positions, and `pnl_ledger` survive intact with zero double-counting or silent loss.
- **Orphan-order & state reconciliation:** On startup and periodically during runtime, reconcile local SQLite open orders against venue state (clearing expired ghosts and flagging mismatches loudly).
- **Config-drift sentinel:** Emit a warning event in canonical `logstream.sqlite3` if any running service's active `config_hash` diverges from `.env` or `deploy/config-fingerprint.references`.
- **SQLite concurrency discipline:** Enforce explicit WAL mode + `busy_timeout` across trader, recorder, and Orch-RM readers/writers, tracking zero dropped writes from `database is locked`.
- **Alert deduplication / noise budget:** Aggregate repetitive non-fatal warnings (e.g., ongoing dead-zone cycles or throttled 429s) into one compact heartbeat summary per window in `logstream.sqlite3` so real P0 defects are never buried.



---


## Appendix C — Legacy Master Directive Reference (`HYDROGENBOT_MASTER_DIRECTIVE.md`)


# HydrogenBot Master Directive (Consolidated Edition)

**Version:** 2026-12-27 | **Mode:** `DRY_RUN=true` ONLY | **Role:** Plan-First, 24-Agent / 4-Lane Scheduled Execution  
**Includes:** Copy-pasteable `/goal` (`3906` chars, `< 4,000`), full calibration plan, Wave 1/2 audit fixes, Orch-RM reward spec, advanced microstructure/risk upgrades, promotion ladder, and operational reliability checks.

## Copy-Pasteable `/goal` Command (3906 chars)

```text
/goal Run HydrogenBot in continuous DRY_RUN=true for high-volume, fee-adjusted net-positive flow and rising balances ($/hr, $/day, PF, low DD) toward >= $1M on BOTH Kalshi AND Polymarket US via settled trades only (never alter cash/balance/ledger/history), 0 failed e2e tests, and 100% live readiness (zero live orders).

ORCHESTRATOR (PLAN-FIRST, DELEGATE):
Plan, verify math/evidence, audit diffs, track live readiness, coordinate Tier 1 reviews. Delegate coding, debugging, forensics, pytest & calibrations to subagents; step in only for quick checks, service actions, or stalled lanes. End EVERY turn with 2 fresh, task-relevant web searches and integrate findings.

24-AGENT ROSTER & 4-LANE SCHEDULER:
Use ALL 24 Greek-letter subagents (Alpha-Omega) by specialty (full matrix in Master Directive). Run 4 active sessions at a time via scheduler (1/lane), rotating custody so all 24 run continuously. Keep sessions persistent & OAK auto-compacted; replace ONLY when truly errored out. Orchestrator & all lanes/agents use dedicated MemPalace wings. Verify MemPalace group chats & logstreams work; enable direct bi-directional agent-to-agent messages + group chats across all interfaces + canonical /var/lib/superbot/mempalace/logstream.sqlite3 (707MB; never 290KB DB):
- L1 (Kalshi/Risk/Exec): Alpha,Gamma,Theta,Omicron,Lambda,Mu — P0 `edge=-24c`; Must-fix trader.py:477-527, risk.py:173-186, trader.py:1670-1717; 14 markets/759+ dead-zone; maker & L2 fills.
- L2 (Poly/Gates/Signals): Beta,Delta,Zeta,Eta,Iota,Rho — Must-fix gates.py:840-878,290-299,339-345, sizing.py:284,570-582, poly_us_trader.py:3274-3289, signals.py:1596-1609; 429 Retry-After; RTI basis.
- L3 (Orch-RM/Calibrations): Kappa,Nu,Xi,Pi,Sigma,Psi — fix orch_rm.py (2.0/3.0 excl, None/0.0 neutral, pair-balance); gate/reward/sizing calibration; shadow tape; early-rollback & tear-sheet CLI.
- L4 (Tests/Infra/Tier 1): Epsilon,Tau,Upsilon,Phi,Chi,Omega — chunked pytest to 0 failed (no skips/xfails/weakened tests), n8n_client.py, local_db.py, packaging, NTP/disk, independent Tier 1 APPROVE.

SUB-SECOND LATENCY, CALIBRATION & ORCH-RM:
- SUB-SECOND LATENCY: prioritize event-driven WS/SHM (`tick_bus`) hot path over `--interval 15` polling for active-window quotes/entries/cancels; pre-warmed keep-alive sessions; keep SQLite/LLM/logstream writes async off the hot path; track p50/p95/p99 hop latency (`tick->signal->gates->handoff->ack` & `jump->cancel ack`).
- PERMITTED IN DRY_RUN: relaxing strategy gates, caps, sizing & params (no artificial blockers) via tracked config knobs. Log before/after P&L, PF, $/hr, vol, DD; revert if $/hr+PF worsen. Never relax LIVE caps.
- Tune EV/cushion/window/band/maker, rounded-dollar EV, reward multiplier, fractional Kelly, vol & BTC-beta delta caps, L2 depth limits (Shadow->Canary->Full) alongside the 4 Must-fix bugs.
- Reward (arXiv:2606.13598): out-of-sample fit w/ shrinkage->1.0, atomic weights, recency decay, holdout checks. Reward net_ev_cents>0 (higher if P&L>=0 & PF>=1.00), green tests, root causes, Tier 1 APPROVE, rising $/hr; neutral None/0.0; punish net_ev_cents<0, EV miscalibration, fails/timeouts, stalls, 429s; heaviest penalty for weakening tests, unlogged gaming, or balance tampering.

GUARDRAILS & PACING:
- DRY_RUN=true only; zero live orders, CONFIRM_LIVE=true, or secrets printed/logged/committed.
- Preserve zz-l2-record.conf & kalshi_depth_recorder. Pyth removed. Keep superbot-jobs.timer on.
- Live safety floors (spot/staleness/kill switch/drawdown halt/kelly<=0->0.0) intact; LLM fails open w/ logging.
- Foreground systemd only (NO &). No backticks in double-quoted git commit -m. Leave docs/RESEARCH_ROUNDS.md, recorder_retention.py, check_*.py untouched.
- Cooldown-only resets + Diagnose & Adapt every 3rd cooldown. SQLite space timestamps. PF=0.00 when gp=0,gl>0. Hold profitability claims until n>=50 settled.
- max auto-continues = 1000000. NO sleep 900.
```

---


## 0. Executive Corrections Before Touching Any Calibration Knob

Your pasted reasoning surfaces three real strategic traps that must be corrected **before** any gate, signal, or sizing multiplier is loosened:

1. **Do NOT chase volume (`>= 20/hr`) on negative-EV slices.**
   - Your own read notes that *Kalshi taker mode is negative in every bucket* and *recent Cohort C / 388-settled overall P&L is mixed or negative*. Raising trade frequency on negative-EV or uncalibrated slices multiplies losses faster and triggers `PENALTY_ANTI_GAMING` / `PENALTY_EV_CALIBRATION_GUARD`.
   - **Rule:** High volume is earned strictly from **verified fee-adjusted net-positive EV** (`net_ev_cents > 0`), primarily by shifting eligible flow into **maker execution** (zero maker fee, honest fill simulation) and unblocking real discovery/book/oracle defects — **never** by relaxing EV floors to force fills.

2. **Explicit Dry-Run Flexibility Policy (Updated 2026-12-27 User Override):**
   - **Relaxing strategy gates, caps, sizing bounds, and parameters is EXPLICITLY PERMITTED during `DRY_RUN=true` testing** — do not let artificial blockers stall progress when testing flow or EV hypotheses.
   - **How to do it cleanly:** Prefer **explicit config parameters** over hidden `if config.DRY_RUN:` code branches so dry/live parity stays auditable. Log every relaxed knob with before/after settled `P&L`, `PF`, `$/hr`, volume, and drawdown in canonical `logstream.sqlite3`, get an independent Greek-letter Tier 1 review, and **revert automatically if realized `$/hr` and `PF` worsen**.
   - **Unchanged live-safety core:** Never relax **live** risk caps, never place live orders, never alter balance/ledger/history, and keep hard safety checks (`spot`/staleness, kill switch, drawdown halt, `kelly_dollars <= 0 -> return 0.0`) intact for live readiness.

3. **Do NOT calibrate a sizing multiplier on top of broken risk caps or corrupted P&L.**
   - Four `Must fix` defects from the latest code audit directly contaminate sizing, P&L, and fail-closed safety (`gates.py:840-878`, `trader.py:477-527`, `sizing.py:284,570-582`, `risk.py:173-186`). Fix those **first**, otherwise the reward weights and calibration loop will learn from phantom edges and un-capped risk.

4. **Investigate `Signal PASS ... model_prob=0.7 edge=-24c` immediately.**
   - Your log grep flagged a signal **passing** while reporting **`edge=-24c`**. Either `edge` is logged in the wrong sign/unit/side (YES vs NO), or a signal path is bypassing the net-EV check. Treat this as a P0 diagnostic before calibrating `MODEL_MIN_EDGE_CENTS` or `MIN_EV_EDGE_PCT`.

---

## 1. Orchestrator Role, 24-Agent Roster & 4-Lane Persistent Scheduler

Maintain the **plan-first, delegate-execution** posture: you plan, decompose, verify evidence/math, enforce guardrails, audit diffs/commits, maintain live-readiness tracking, and coordinate Tier 1 reviews. End every turn with **2 fresh, task- and goal-relevant web searches** and integrate their findings into your next plan or dispatch.

### Scheduling, Persistence & Communication Rules
- **24-agent roster (`Alpha` through `Omega`):** Every agent has a defined domain specialty (6 specialists per lane).
- **4 concurrent active lanes:** Use the scheduler to run **4 sessions at a time** (1 active specialist per lane). Agents trade off custody of their lane cleanly so **all 24 agents run continuously** across rotations.
- **Persistent, OAK auto-compacted sessions:** Keep each agent's session alive across rotations and allow OAK auto-compaction. Replace an agent's session with a fresh one **only when it truly errors out** (never gratuitously wipe working context).
- **Dedicated MemPalace wings:** Both the **HydrogenBot Orchestrator** and **every subagent lane/agent** maintain and actively read/write their own dedicated MemPalace wing for durable context, handoffs, and verified learnings.
- **Bi-directional messaging & group chats:** Verify MemPalace group chats and logstreams are functional. All agents send **direct bi-directional messages to each other** AND post in **shared group chats** across all available interfaces plus the **canonical hub DB `/var/lib/superbot/mempalace/logstream.sqlite3` (707MB)** — never the stale 290KB `/home/ubuntu/.mempalace/logstream.sqlite3`.

### Full 24-Agent Specialty Matrix (6 per Lane)

| Lane | Agents (`Alpha`–`Omega`) | Domain Specialties & Responsibilities |
| :--- | :--- | :--- |
| **Lane 1 — Kalshi Discovery, Risk & Execution** | **Alpha**, **Gamma**, **Theta**, **Omicron**, **Lambda**, **Mu** | **Alpha:** Kalshi discovery & `market_finder` · **Gamma:** dead-zone & entry-window forensics (`14 available_markets`, `759+` cycles) · **Theta:** `risk.py` drawdown halt & BTC-beta delta caps · **Omicron:** Kalshi rerank, P0 `edge=-24c`, `trader.py` fail-closed sizing & atomic replay · **Lambda:** maker execution, jump-cancel & markouts · **Mu:** L2 depth-walk fill realism (`kalshi_depth_recorder`) |
| **Lane 2 — Poly US, Gates, Signals & Feeds** | **Beta**, **Delta**, **Zeta**, **Eta**, **Iota**, **Rho** | **Beta:** Poly US feeds, readable books, `unmodelled_no_spot_strike` & `429 Retry-After` · **Delta:** cross-venue arbitrage & lead-lag · **Zeta:** `gates.py` fail-closed spot/staleness & matched source age · **Eta:** `spot - RTI` basis & volatility modeling · **Iota:** `signals.py` EV, edge & exit-timing rounding · **Rho:** session/vol regime stratification & extreme-event blackout |
| **Lane 3 — Orch-RM, Gate, Reward & Sizing Calibration** | **Kappa**, **Nu**, **Xi**, **Pi**, **Sigma**, **Psi** | **Kappa:** `model_prob` calibration & Brier score · **Nu:** `sizing.py` Poly correlated cap, fractional Kelly & L2 depth limits · **Xi:** counterfactual shadow tape & reject attribution · **Pi:** fee schedules & rounded-dollar EV audits · **Sigma:** `orch_rm.py` (`2.0`/`3.0` exclusive, neutral `None`/`0.0`, pair-balancing), out-of-sample weights & atomic CLI · **Psi:** sequential early-rollback (SPRT/CI) & daily tear-sheet CLI |
| **Lane 4 — E2E Tests, Infra, Parity & Tier 1 Review** | **Epsilon**, **Tau**, **Upsilon**, **Phi**, **Chi**, **Omega** | **Epsilon:** independent Greek-letter Tier 1 `review.verdict` (`APPROVE`, never self-approve) · **Tau:** `n8n_client.py` outbox `event_id` & retry nonce rotation · **Upsilon:** `local_db.py` migrations, SQLite WAL/`busy_timeout`, disk-free floor & NTP clock sync · **Phi:** `pyproject.toml` packaging, config-drift sentinel & dry/live parity · **Chi:** chunked foreground pytest to `0 failed` & golden regression fixtures · **Omega:** `reports/live_readiness.md` synthesis, cross-lane handoffs & rotation hygiene |

---

## 2. Phase 0 — Mandatory Preflight Audit (Read-Only, Run Immediately)

Before changing any calibration threshold, collect exact ground-truth numbers (never estimate or blend cohorts; use SQLite **space timestamps** `'YYYY-MM-DD HH:MM:SS'`, not `'T'`):

1. **Exact Venue Balances & Settled Cohort Stats**
   - Kalshi: `/var/lib/hydrogenbot/kalshi-paper-state.json` (`start_balance`, `pnl`, `equity`, `ledger` count) + `/var/lib/hydrogenbot/kalshi_local_dry.db` broken down by:
     - **Execution mode:** `maker` vs `taker` (`AGGRESSIVE_FILL`).
     - **Entry price bucket:** `<15c`, `15-29c`, `30-49c`, `50-69c`, `70-84c`, `85-99c`.
     - **Asset / series:** `KXBTC15M`, `KXETH15M`, `KXSOL15M`, `KXDOGE15M`, `KXXRP15M`, `KXHYPE15M`, `KXNEAR15M`, `KXZEC15M`, vs `KXCRYPTOLEAD15M`.
     - **Cohort:** Fixed post-change cohorts only; compute `n`, `W/L`, `WR%`, `GrossW`, `GrossL`, `Net`, `PF` (`0.00` when `gp==0, gl>0`; `inf` when `gl==0, gp>0`), `$/hr`, and `max_drawdown`.
   - Polymarket US: locate active state/DB path, confirm `0` orders vs any settled/open rows, and record redacted balance + active cycle count.

2. **Full Rejection Funnel (Separate Kalshi & Poly US, `_PID`-filtered to live processes)**
   - Strip timestamps, PIDs, tickers, and trailing `(exit: ...)` annotations before counting so `(exit: Volatile regime ...)` is never miscounted as the primary rejection reason.
   - Separate standard 15M crypto markets from `KXCRYPTOLEAD15M` (ranking markets).
   - For Kalshi `available_markets`: log `(ticker, close_time, minutes_left, minutes_in, yes_bid, yes_ask, no_bid, no_ask)` across one full 15-minute window (`:00` to `:15`) to confirm whether `tradable_brackets=0` is truly market timing (`8.0-14.5m ELAPSED`) or a `market_finder.py` / `120s` cache / `no_trade_cycles` counter bug.
   - For Poly US: capture 5 raw `unmodelled_no_spot_strike` slugs (`n=174`), 1 raw HTTP 200 `get_market_book` JSON sample (keys + non-secret numerics), and exact frequency of `429 waiting 0.0s`.

3. **Active Config Snapshot (Non-Secret Keys Only)**
   - Capture current `.env` vs `config.py` defaults vs `deploy/config-fingerprint.references` (`dry` and `live`) for: `MIN_EV_EDGE_PCT`, `GATES_MIN_CUSHION_Z`, `MODEL_PROB_MIN`, `MODEL_MIN_EDGE_CENTS`, `ENTRY_WINDOW_START_MIN`, `ENTRY_WINDOW_END_MIN`, `ENTRY_BAND_MIN`, `ENTRY_BAND_MAX`, `UNDERDOG_ENTRY_MIN`, `AGGRESSIVE_FILL`, `NO_ONLY`, `MAKER_GATES_ENABLED`, `MAX_OPEN_POSITIONS`, `MAX_ORDERS_PER_CYCLE`, `MAX_ORDERS_PER_DAY`, `PER_TRADE_PCT`, `WINDOW_TRADE_PCT`, `TOTAL_CASH_TRADABLE_PCT`, `MAX_TRADE_RISK_DOLLARS`, `HEDGE_MIN_NO_ENTRY_CENTS`, `POLY_CORRELATED_EXPOSURE_PCT`.

---

## 3. Phase 1 — Close Audit Must-Fix & Critical Should-Fix Defects First

Fix **all 4 Must-fix** items alongside active dry-run calibration (and before treating any reward-conditioned sizing multiplier as live-ready):

### Must-Fix (Wave 1 — Blocking)
1. **`gates.py:840-878` — Remove fake fresh spot timestamps.**
   - Delete synthetic `spot_state["timestamp"] = time.time()` writes on quote-derived fallback prices.
   - Fail closed when a supported asset has no real spot. Keep an explicit no-feed allowlist only if non-feed markets genuinely require it.
2. **`trader.py:477-527` — Make Kalshi sizing exceptions fail closed.**
   - In `_pre_trade_check`, return `False` inside the `sizing.calculate_sizing` `except Exception` block (matching Poly US).
   - Regression test: mock `calculate_sizing` raising `RuntimeError` → assert no order is placed.
3. **`sizing.py:284,570-582` + `poly_us_trader.py:3274-3289` — Fix Poly US correlated exposure cap.**
   - Derive asset explicitly using `risk.market_asset` / `_poly_asset` and pass it in `SizingInputs` (no `KX`-only check that leaves `asset=""`).
   - Read correlated exposure percentage from config (`POLY_CORRELATED_EXPOSURE_PCT`, resolving missing definition in `config.py`).
   - Regression test: `portfolio=$1,400`, existing `BTC` exposure `$300` → remaining 20% cap `$0`, `$19.90` order blocked.
4. **`risk.py:173-186` — Remove self-clearing drawdown halt.**
   - Delete the `elif` at lines `180-186` that clears a drawdown halt and resets `session_high = cash` when `exposure <= 1e-6` and `cash >= start_balance`.
   - Regression test: `start=$1,000`, `peak=$1,300`, `cash=$1,010`, `exposure=0` (`-22.3%` DD > 15% halt) → halt remains active and `session_high` remains `$1,300`.

### High-Value Should-Fix (Wave 2 — Parallel / Immediate Follow-Up)
5. **`gates.py:290-299,339-345` — Source-matched spot age.**
   - Return `(price, age)` from `spot_for` (or read age from `_spot_cache_cb` when Coinbase supplies the price) so fallback age never comes from Binance's cache.
6. **`trader.py:1670-1717` — Atomic settlement replay.**
   - Prevent `apply_settlement_pnl` committing `pnl_ledger` while a failed `set_bot_state_batch` causes permanent loss of `session_pnl` on duplicate retry. Move `paper_mode.add_pnl` and `risk.update_daily_pnl` after state write succeeds (or execute in a single SQLite transaction). Add failure-injection test.
7. **`signals.py:1596-1609` — Exit-timing lot rounding.**
   - Replace `max(0.1, ...)` with `floor_contracts` (min `0.01`), cap at original `sig.contracts`, and recompute fee-inclusive `dollar_risk`. Add sub-`0.1` contract test (e.g. `0.05 * 0.75` must not become `0.1`).
8. **`n8n_client.py:692-713` — Preserve deterministic `event_id`.**
   - Use `event_id = str(data.get("event_id") or uuid.uuid4())` so `event_outbox.event_id UNIQUE` dedupes retries.
9. **`n8n_client.py:599-625` — Rotate nonce/timestamp inside retry loop.**
   - Move timestamp, nonce, signature, and header creation inside `for attempt`. Add `max_retries > 1` test asserting nonce changes across attempts.
10. **`local_db.py:262-275,2845-2851` — Safe schema migrations.**
    - Check `PRAGMA table_info` before `ALTER TABLE` (or catch duplicate-column `OperationalError` only; re-raise lock/disk/other errors).
11. **`pyproject.toml` + `tests/test_packaging.py` — Import graph & local `mempalace`.**
    - Add missing top-level runtime modules (or package discovery), reconcile PyPI `mempalace>=0.1.0` with `requirements.txt`, and make packaging test walk the real import graph.
12. **Poly US `429 waiting 0.0s` backoff.**
    - Honor `Retry-After` header with jittered exponential backoff and minimum sleep floor on HTTP 429s in `polymarket_us_client.py` (never `0.0s` spin-retry).

---

## 4. Phase 2 — Calibrating `scripts/orch_rm.py` & the Reward Loop

Fix the shadow reward layer so it produces clean, unhackable preference signals aligned with `arXiv:2606.13598` (*Orch-RM: Reward Modeling for Multi-Agent Orchestration*, Bradley-Terry `p*(y_1 > y_2 | x) = sigma[r*(x, y_1) - r*(x, y_2)]`):

1. **Fix double-addition & neutral-EV bugs in `scripts/orch_rm.py`:**
   - **Check duplicates first:** `grep -n -C 2 'REWARD_NET_EV\|PENALTY_NET_EV\|PENALTY_EV_CALIBRATION\|net_ev_cents' scripts/orch_rm.py`.
   - **Mutually exclusive positive reward:** Apply `REWARD_NET_EV_POSITIVE_CORROBORATED` (`3.0`, only when realized P&L `>= 0` and PF `>= 1.00`) **OR** `REWARD_NET_EV_POSITIVE` (`2.0`), **never both (`2.0 + 3.0 = 5.0`)**.
   - **Tri-state EV classification:**
     - `net_ev_cents is None` or `0.0` (non-trading engineering plans, diagnostics, reviews, or break-even): **NEUTRAL** (`0.0`, `is_bad=False`). Do **NOT** modify `test_penalty_classifier_clean_plan` to inject fake positive EV.
     - `net_ev_cents < 0`: **PENALTY** (`PENALTY_NET_EV_NEGATIVE`, scaled consistently with unit tests) and `z_l` (`is_bad=True`).
     - `net_ev_cents > 0`: **REWARD** (uncorroborated `2.0` vs corroborated `3.0`).
   - **EV calibration guard:** Keep `PENALTY_EV_CALIBRATION_GUARD` (`-8.0`) firing whenever high claimed `+EV` coincides with negative realized P&L.
   - **Align negative-EV test contract & inverted assertion** (`clean_feature > bad_feature` in `test_penalty_classifier_penalty_feature`). Run `pytest tests/test_orch_rm.py -q --tb=short` to `0 failed`.

2. **Empirical Calibration of Reward Weights (Sigma's API/Weights Loop):**
   - Fit weights across **both venues' settled trades** using **time-split out-of-sample validation** (train on earlier settled trades, evaluate on most recent holdout; never fit and score on the same window).
   - Use **Bayesian / L2 shrinkage toward `1.0` (neutral)** when a bucket has `< 50` settled trades so small-sample noise (e.g., Cohort B `15-29c` vs Cohort A `15-29c` sign flip) cannot blow up sizing.
   - **Atomic weights persistence:** Write weights to a temp file in the same directory, validate finite bounds & schema, then `os.replace()`. Record file hash + sample `n` + holdout `PF` / `Brier score` in logstream.
   - **Scheduled refresh job:** Trigger refresh only when new settled trades cross a threshold (e.g., `+20` settled) or on a calm cadence; never overwrite good weights if the new fit fails holdout validation.

3. **Safe Reward-Conditioned Sizing Multiplier (Config-Gated, Parity-Safe):**
   - **Preconditions:** All 4 Wave 1 `Must fix` items merged + Tier 1 `APPROVE`, and `orch_rm.py` tests `0 failed`.
   - **Design:** A single **config-gated multiplier** (default disabled `REWARD_SIZING_ENABLED=false` in code; enabled explicitly via config during the measured experiment) applied **only after** a candidate passes **all** deterministic gates:
     ```python
     # Pseudocode — never bypass Kelly, drawdown, staleness, cash, or MAX_TRADE_RISK_DOLLARS
     mult = clip(1.0 + k * centered_calibrated_reward, REWARD_MULT_MIN, REWARD_MULT_MAX)
     # Recommended initial conservative bounds:
     # REWARD_MULT_MIN = 0.50, REWARD_MULT_MAX = 1.25 (never jump to 2x-5x before n >= 50)
     # Shrinkage: blend mult toward 1.0 by n / (n + 50) for thin buckets
     ```
   - **Hard invariant:** `final_dollars = min(base_dollars * mult, kelly_dollars, max_trade_risk_dollars, correlated_remaining_cap, available_cash_cap)`. If `kelly_dollars <= 0`, return `0.0` unconditionally.

---

## 5. Phase 3 — Calibrating Signals, Parameters & Gates (One Isolated Lever at a Time)

Do **not** edit 10 knobs at once. Change **one isolated config lever**, run a fixed-cohort measurement window, record before/after metrics in logstream, and **rollback automatically** if `$/hr` and `PF` worsen.

### Priority Calibration Order (Highest Expected Impact First)

1. **Fix `model_prob` Calibration & `edge=-24c` Anomaly (Highest Leverage)**
   - Measure **reliability curve / Brier score / calibration slope** of `model_prob` vs actual binary settlement outcome (`0` or `1`) across settled trades by asset and price bucket.
   - If `model_prob=0.70` wins only `0.45` of the time, the **probability model** is overconfident — lowering `MIN_EV_EDGE_PCT` makes the bot lose money faster. Calibrate the probability/volatility input (`MODEL_PROB_CALIBRATION_ENABLED`, `MODEL_VOL_MAX` — also clean up the 4x duplicated assignments at `config.py:809-833`!).
   - Fix whatever caused `Signal PASS ... model_prob=0.7 edge=-24c` so no negative-edge signal prints or routes as PASS.

2. **Execution Style Shift: Maker-First Over Negative Taker Flow**
   - Since taker mode is fee-burdened and historically negative across buckets while maker has `0` fee, **prioritize unlocking safe maker flow** where spreads and fill realism support positive expectancy:
     - Validate `MAKER_GATES_ENABLED` and `honest_fill_simulator` assumptions (never assume 100% passive fills!).
     - Measure maker fill rate, markout at `+5s / +30s / expiry`, and **adverse selection** (do fills occur disproportionately right before spot moves against us?).
     - Restrict `AGGRESSIVE_FILL` (taker) strictly to high-edge dislocations where `net_ev_after_taker_fee >= hurdle`.

3. **Asset & Market-Type Filtering (Remove Structurally Unmodelled / Unprofitable Flow)**
   - Split and track `KXCRYPTOLEAD15M` (ranking markets — binary GBM inapplicable) separately from standard 15M binary crypto markets (`gates.py:828-834`). Stop burning orderbook/429 budget on markets that can never pass GBM gates.
   - On Poly US, resolve `unmodelled_no_spot_strike` (`n=174`) by verifying the exact slug format and mapping supported spot indices cleanly — do **not** bypass `spot_for()` for unmapped assets.
   - Consider expanding Poly US beyond only `92-99c` high-certainty scanning **only** once the correlated exposure cap (`sizing.py`) and readable-book / `429` backoff bugs are fixed and backtested with positive fee-adjusted EV.

4. **Entry Window & Cushion Tuning (Data-Driven, Not Guessing)**
   - Analyze settled `PnL`, `PF`, and `WR` by `minutes_in` (`8.0` to `14.5` elapsed) and by `cushion_z` decile.
   - **Hypotheses to test one at a time:**
     - If late-window entries (`12.5-14.5m`) show high pin-risk losses, tighten `ENTRY_WINDOW_END_MIN` or raise `cushion_z` in the final 2–3 minutes only.
     - If early-window (`8.0-10.0m`) has strong positive EV with wide maker spreads, keep/focus maker flow there.
     - Test `MIN_EV_EDGE_PCT` (`0.01` vs `0.03` vs `0.05`) and `GATES_MIN_CUSHION_Z` (`0.10` vs `0.25` vs `0.50`) as **paired empirical sweeps on historical settled tape + honest fill sim** before moving live `.env`.
   - Note: Reconcile `.env` (`MIN_EV_EDGE_PCT=0.01`, `GATES_MIN_CUSHION_Z=0.10`) with `deploy/config-fingerprint.references` (`0.05`, `0.50`) deliberately via Tier 1 review — never silently loosen reference fingerprints just to make a test pass.

5. **Price-Band Consistency (Avoid Sign-Flip Overfitting)**
   - Cohort A (`15-29c`: `-$222.21`, PF `0.47`) and Cohort B (`01-29c`: `+$20.78`, PF `1.08`) disagreed on sub-30c underdogs; Cohort C (`n=18`, too small!) currently shows sub-50c positive (`+$52.34`) and `>=50c` negative (`-$17.34`).
   - **Rule:** Do **not** ban or uncap a price band from `n < 50` settled trades. Compute **confidence intervals / bootstrap lower bounds** on EV per bucket before locking `ENTRY_BAND_MIN` / `UNDERDOG_ENTRY_MIN`.

6. **Dynamic Position Sizing & Compounding (After Positive Edge Is Verified)**
   - Use **fractional Kelly** (e.g., quarter-Kelly `0.25x` initially, bounded by `PER_TRADE_PCT` and `MAX_TRADE_RISK_DOLLARS`) once `model_prob` is calibrated — Kelly naturally scales balance smoothly toward `$1M` on true positive EV while keeping drawdown controlled.
   - Keep `kelly_dollars <= 0 -> return 0.0` strictly fail-closed.
   - Add **volatility-scaled sizing** (realized 15m vol shock cuts size automatically) and **per-asset correlation cap** across **both** Kalshi and Poly US combined so two simultaneous `BTC` bets cannot double-expose the account.

---

## 6. Additional Improvements & High-Leverage Suggestions

1. **Pre-Trade EV & Post-Trade Markout Attribution Dashboard (SQLite View / CLI)**
   - Guarantee every settled order records: `model_prob`, `market_implied_prob`, `fee_cents`, `claimed_net_ev_cents`, `realized_pnl_dollars`, `exec_mode` (`maker`/`taker`), `minutes_in`, `cushion_z`, `spot_source` (`shm`/`binance`/`coinbase`), `spot_age_ms`, `spread_cents`, `reward_score`, `reward_mult`, and `markout_5s`/`markout_30s`.
   - Verify `signals.outcome_pnl` backfill is actually populating on real post-`357` rows (not just unit tests).

2. **Realized-vs-Claimed EV Monitoring ("Edge Decay Alarm")**
   - Rolling window (`n=30` settled): compute `mean(realized_pnl_per_contract) - mean(claimed_net_ev_cents)`.
   - If the gap exceeds `-3c/contract` consistently, automatically shrink `REWARD_MULT_MAX` back toward `1.0`, emit a `calibration.drift` event to canonical logstream, and open a Wing 3 diagnostic — don't wait for a drawdown halt.

3. **LLM Consensus Health & Latency Gating**
   - Track LLM eval timeout/error rate and incremental lift (`PF` with LLM agree vs disagree vs timeout-fail-open). If LLM eval adds zero lift or stalls 15s cycles, keep it in shadow/logging mode until calibrated.

4. **429 Budget & Discovery Efficiency**
   - Separate discovery polling from active-window orderbook polling. Never fetch orderbooks for markets outside the `8.0-14.5m` entry window or ranking markets (`KXCRYPTOLEAD15M`).
   - Implement shared per-venue **token-bucket rate limiting** with `Retry-After` respect so 429s drop to near zero.

5. **Memory & Thread Hygiene (Deferred Safe Cleanups)**
   - Cap/TTL-evict Poly US `_bbo_ttl_cache`, `_book_ttl_cache`, and `_preview_validated` (`poly_us_trader.py:413-470,890,2254-2264`).
   - Use `with ThreadPoolExecutor(max_workers=5) as executor:` in `trader.py:1581-1596` instead of the throwaway `lru_cache` pool.
   - Harden `api/price.js:7-35` with symbol allowlist, `encodeURIComponent`, and `AbortSignal.timeout`.
   - **Hold:** Do **not** touch dirty `recorder_retention.py`, `docs/RESEARCH_ROUNDS.md`, or untracked `check_*.py` without explicit user approval. Verify zero systemd/cron/script callers before removing any of the 5 unused modules (`book_view.py`, `crossvenue_collect.py`, `probe_band.py`, `sweep_alpha.py`, `grid_latency.py`).

6. **Rolling Paper-to-Live Readiness Checklist (`reports/live_readiness.md`)**
   - Keep updated every wave with concrete pass/fail evidence:
     - `[ ]` All 4 Wave 1 `Must fix` defects closed + Tier 1 `APPROVE`.
     - `[ ]` Full pytest suite `0 failed` (chunked foreground runs; 0 skips/xfails added).
     - `[ ]` `orch_rm.py` neutral `0.0`/`None` + no double-addition + `0 failed` tests.
     - `[ ]` `edge=-24c` Signal PASS anomaly explained & fixed.
     - `[ ]` Kalshi `759+` consecutive dead-zone cycle root cause proven & fixed.
     - `[ ]` Poly US `429 waiting 0.0s` + `unmodelled_no_spot_strike` + readable book fixed; Poly placing verified dry-run orders.
     - `[ ]` `model_prob` Brier score / calibration curve computed on `>= 50` settled trades.
     - `[ ]` Positive net P&L, `PF > 1.10`, and rising `$/hr` sustained on a fixed cohort (`n >= 50` settled) on **each** venue under honest fill simulation.
     - `[ ]` `100%` dry/live code parity verified (zero `DRY_RUN`-only strategy branches).

---

## 7. Non-Negotiable Guardrails & Acceptance Criteria

- **`DRY_RUN=true` only** — zero live orders, zero `CONFIRM_LIVE=true`, zero relaxed live risk caps.
- **Zero secrets** printed, logged, or committed (never `.env`, `/etc/hydrogenbot/*.env`, API keys, tokens, private keys, or SQLite DBs).
- **Never alter cash/balance/ledger or erase order history.** On every 3rd cooldown: cooldown-only reset + **Diagnose & Adapt Trigger**.
- **Preserve `/etc/systemd/system/hydrogenbot-recorder-kalshi-depth.service.d/zz-l2-record.conf` verbatim** and never kill `kalshi_depth_recorder`.
- **Pyth Network permanently removed.** Do **not** pause `superbot-jobs.timer`.
- **Deterministic safety gates fail closed** (`spot`, `staleness`, `drawdown halt`, `kill switch`, `sizing exceptions`, `kelly_dollars <= 0 -> return 0.0`, `MAX_TRADE_RISK_DOLLARS`). LLM eval errors/timeouts fail open with audit logging.
- **Mandatory independent OAK Greek-letter Tier 1 `review.verdict` (`APPROVE`)** recorded in `/var/lib/superbot/mempalace/logstream.sqlite3` (707MB) for every change touching risk caps, sizing bounds, EV/gates, or LLM consensus. Never self-approve.
- **Foreground systemd stop/start/restart only (NO `&`).** No backticks inside double-quoted `git commit -m "..."`.
- **No `sleep 900`** — continuously ship verified, tested improvements. `max auto-continues = 1000000`.
- **Statistical honesty:** Hold profitability claims until `n >= 50` settled trades on a fixed cohort. Report `PF=0.00` when `gp==0, gl>0` (`inf` when `gl==0, gp>0`; `N/A` only when both `0`).

---

## 8. Advanced Microstructure, Risk, Experimentation & Reliability Upgrades

### 8.1 Counterfactual Shadow Tape for Rejected Candidates (Fixes Survivorship Bias)
- Calibration that inspects only *filled* trades cannot tell whether a gate is blocking real losers or starving profitable flow.
- Log a compact shadow row for every rejected candidate (`ts`, `venue`, `ticker_or_slug`, `primary_gate`, `model_prob`, `entry_cents`, `claimed_net_ev_cents`, `cushion_z`, `minutes_in`, `exec_mode`) and backfill its eventual binary settlement outcome (`0` or `1`).
- Use this shadow tape in Wing 3 to prove which gates have positive *value added* (average counterfactual EV of rejected candidates `< 0`) vs. gates that are unnecessarily choking volume (`> 0`).

### 8.2 Portfolio Net Crypto-Delta / BTC-Beta Cap
- Fixing the per-asset correlated cap prevents stacking multiple `BTC` bets, but sharp BTC moves simultaneously drag `ETH`, `SOL`, `DOGE`, `XRP`, `NEAR`, and `ZEC` (high cross-asset beta).
- Add a **portfolio-level directional crypto-delta cap** aggregating bullish (`YES`) vs. bearish (`NO`) notional across correlated crypto binaries weighted by trailing BTC beta, so the bot cannot hold eight correlated directional bets disguised as diversification.

### 8.3 Settlement-Index Basis Uncertainty (`spot` vs. CF Benchmarks RTI)
- Near expiry (`12.0-14.5m` elapsed), even a small basis gap between Binance/Coinbase spot and the venue's actual settlement index can flip binary probability near the strike.
- Track rolling `spot - RTI` mean and standard deviation per asset. Inside the final 3 minutes, fold that basis variance directly into GBM sigma (`sigma_eff = sqrt(sigma_price^2 + sigma_basis^2)`) rather than assuming raw spot equals settlement price.

### 8.4 Maker Quote Cancel-on-Spot-Jump Guard (Adverse-Selection Control)
- Zero maker fees only yield positive EV if resting orders aren't repeatedly picked off by faster traders after spot jumps.
- Add a fast-cancel trigger when spot moves against a resting maker quote by `> X bps` (and measure cancel-to-ack latency). Pair with `+1s`, `+5s`, and `+30s` fill markouts to separate genuine spread capture from toxic fills.

### 8.5 Cross-Venue Implied-Probability & Lead-Lag Tracker
- Compare live Kalshi vs. Polymarket US implied probabilities for identical underlying assets and expiry windows (`BTC`, `ETH`, `SOL`).
- Track (a) pure opposite-side dislocations where `ask_YES_venueA + ask_NO_venueB < $1.00 - fees`, and (b) which venue's book reprices first after a spot impulse (use the faster venue as an informative quote-placement signal for maker orders on the slower venue).

### 8.6 Sequential Early-Rollback Rule (Faster Than Waiting for `n = 50`)
- Keep `n >= 50` settled trades as the bar for **claiming profitability or promoting a parameter change**.
- Add an **early-rollback trigger** (e.g., bootstrap/Wilson lower or upper bound or SPRT on net P&L per trade) so clearly bleeding experiments auto-revert at `n = 20-30` instead of burning dry-run capital waiting for 50 trades.

### 8.7 Time-of-Day & Volatility-Regime Stratification
- Spread width, fill probability, and jump risk in 15m crypto binaries differ sharply between weekday US market hours, EU/Asia sessions, and thin weekends.
- Stratify calibration, Brier score, maker fill rates, and `PF` by **session bucket** (US / EU / Asia / Weekend) and **realized volatility tercile** so dead-weekend noise doesn't contaminate weekday parameter tuning — and vice versa.

### 8.8 L2 Depth-Walk Fill Realism & Liquidity Ceiling Toward `$1,000,000`
- At `$10k` equity, top-of-book depth often absorbs paper trades easily; on the path past `$50k-$250k`, 15m crypto binary books cannot be filled at top-of-book without severe market impact.
- Replay candidate paper orders against recorded L2 snapshots from `kalshi_depth_recorder` (full-ladder VWAP fill + conservative queue priority for maker orders) to measure true **capacity-adjusted `$/hr`**. Ensure `sizing.py` caps orders by real available depth so dry-run compounding toward `$1M` stays honest.

### 8.9 Crash-Consistency, Reconciliation & Operational Hygiene
- **Restart-persistence test:** Simulate `SIGTERM` mid-cycle with an active drawdown halt, an open position, and a queued settlement. Assert `session_high`, drawdown-halt flag, open positions, and `pnl_ledger` survive intact with zero double-counting or silent loss.
- **Orphan-order & state reconciliation:** On startup and periodically during runtime, reconcile local SQLite open orders against venue state (clearing expired ghosts and flagging mismatches loudly).
- **Config-drift sentinel:** Emit a warning event in canonical `logstream.sqlite3` if any running service's active `config_hash` diverges from `.env` or `deploy/config-fingerprint.references`.
- **SQLite concurrency discipline:** Enforce explicit WAL mode + `busy_timeout` across trader, recorder, and Orch-RM readers/writers, tracking zero dropped writes from `database is locked`.
- **Alert deduplication / noise budget:** Aggregate repetitive non-fatal warnings (e.g., ongoing dead-zone cycles or throttled 429s) into one compact heartbeat summary per window in `logstream.sqlite3` so real P0 defects are never buried.

---

## 9. Precision EV, Golden Fixtures, Promotion Ladder & Anti-Stale Hygiene

### 9.1 Rounded-Dollar EV Check & Fee-Schedule Audit
- Binary prediction-market fees peak near `50c` and typically round up to whole cents. On small orders, cent-rounding can turn a theoretical `+1.5c` edge into a realized negative-EV trade.
- Evaluate EV on the **actual rounded dollar fee and payout for the exact `contracts` count** being submitted, not just theoretical per-contract EV. Re-verify `fees.py` against current Kalshi and Polymarket US live fee schedules.

### 9.2 Golden Regression Fixtures from Real Historical Incidents
- Freeze anonymized market snapshots from real incidents under `tests/fixtures/` so future calibrations can never silently reintroduce them:
  - `Signal PASS ... model_prob=0.7 edge=-24c`
  - Missing-spot quote-fallback timestamp (`gates.py:840-878`)
  - Post-expiry `Missing/locked/crossed NO book`
  - Poly `series="BTC"` correlated-cap miss (`sizing.py:284,570-582`)
  - `$1,300 -> $1,010` drawdown halt self-clear (`risk.py:173-186`)

### 9.3 `Shadow -> Canary -> Full` Promotion Ladder
- Promote every new gate, signal calibration, or sizing knob in three staged steps rather than flipping all assets at once:
  1. **Shadow:** log counterfactual impact only (zero order changes).
  2. **Canary:** `0.25x` sizing cap on 1-2 liquid markets (e.g., `KXBTC15M` / `BTC`).
  3. **Full:** all eligible markets only after `n >= 50` settled trades and positive EV lower bound.

### 9.4 Extreme-Event / Spread-Blowout Blackout Breaker
- 15-minute GBM models break during flash crashes, exchange outages, and major macro releases (CPI/FOMC) when jump kurtosis spikes.
- Add an automatic 15-30 minute **entry pause** (leaving exits/risk reductions active) when `1m` spot moves exceed `k * sigma` or top-of-book spreads exceed `N x` their rolling median; auto-resume once books normalize.

### 9.5 Orch-RM Pair-Balancing & Recency Decay
- During long dead zones, 50 near-identical `dead_zone` pairs can drown out 2 subtle `ev_miscalibration` pairs in the Bradley-Terry dataset.
- Cap per-class pair counts, apply gentle recency decay to older orchestration regimes, and verify **held-out pairwise accuracy** on past `review.verdict` pairs before letting Orch-RM scores influence sizing.

### 9.6 Cool-Off Discipline (Know When *Not* to Tune)
- Enforce a minimum observation window after every parameter change. Never stack a second knob change on top of an unmeasured first change — keep attribution clean and avoid chasing 15-second noise.

---

## 10. Final Operational Safeguards

- **NTP Clock-Sync Check:** Verify `chrony`/`timedatectl` sync health; even 1-2s clock skew corrupts `8.0-14.5m` entry windows, `spot_age` staleness checks, and 60s signed webhook windows. Alert in canonical `logstream.sqlite3` if offset exceeds `250 ms`.
- **End-to-End `client_order_id` Idempotency:** Attach deterministic `client_order_id` to every order submission and verify venue order state *before* retrying after any network timeout to prevent duplicate fills.
- **Disk-Free Floor & DB Growth Guard:** Monitor free disk across 300 MB `kalshi_depth_recorder` segments, 707 MB `logstream.sqlite3`, and shadow counterfactual tables. Alert below 15% free and pause non-critical shadow logging before `ENOSPC` hits SQLite writes or recorders.
- **Single Deterministic Daily Tear-Sheet CLI:** Replace ad-hoc one-liner SQLite queries with one tested CLI script outputting exact `equity`, `$/hr`, `PF`, `WR`, `Brier score`, `claimed vs. realized EV gap`, and `_PID`-filtered top-10 rejections for both venues (eliminating manual math and `T`-vs-space timestamp bugs).

---

## 11. Sub-Second Latency & Hot-Path Engineering

Sub-second reaction time is a first-class priority for **maker quote placement, cancel-on-spot-jump protection, and active-window entry capture** (especially inside `8.0-14.5m` elapsed windows).

- **Event-driven hot path (move off `--interval 15` polling for active windows):**
  - Keep discovery on a slower calm cadence, but drive active-window quote updates, entries, and emergency cancels directly off WebSocket / SHM (`tick_bus`) spot and L1/L2 book events.
- **Keep the hot path non-blocking:**
  - Move SQLite writes, LLM eval calls, webhook/outbox sends, and verbose logstream writes **strictly off** the synchronous signal-to-order/cancel thread via bounded async queues.
- **Persistent connection reuse:**
  - Maintain pre-warmed HTTP/2 keep-alive and WebSocket sessions for both Kalshi and Polymarket US so hot-path orders and cancels never pay fresh TLS/DNS handshake overhead.
- **Per-hop latency telemetry (`p50` / `p95` / `p99`):**
  - Instrument monotonic timestamps across:
    1. `spot_tick_recv -> signal_eval_done`
    2. `signal_eval_done -> gates_and_sizing_done`
    3. `order_handoff -> venue_ack`
    4. `spot_jump_detect -> cancel_ack`
  - Target sub-second end-to-end internal overhead (`tick -> order handoff`) and track network RTT separately from local compute stalls.
- **Lane ownership:**
  - **Lambda** (Kalshi jump-cancel/maker path) & **Beta** (Poly US WS/keep-alive/429 budget) drive hot-path implementation; **Upsilon** monitors thread contention, GC pauses, and NTP offset (`< 250 ms`); **Psi** surfaces `p50/p95/p99` latency in the daily tear-sheet CLI.



---


## Appendix D — December 28 Directive Reference (`HYDROGENBOT_DIRECTIVE_20261228.md`)


# HydrogenBot Execution Directive (2026-12-28 UTC)

> **Purpose:** Copy-pasteable operational directive and updated `/goal` command for the HydrogenBot Orchestrator on OCI. Grounded in verified baseline state through commit `31b3bc8` and dry-run restart `PID 742166` / `742372`.
>
> **Safety Mode:** `DRY_RUN=true` only. Zero live orders. Zero `CONFIRM_LIVE=true`. Zero secrets printed, logged, or committed.

---

## 1. Updated `/goal` Command (`3,930` chars — under 4,000 limit)

```text
/goal Run HydrogenBot in continuous DRY_RUN=true for high-volume, fee-adjusted net-positive flow and continuously rising balances ($/hr, $/day, PF, low DD) toward >=$1,000,000 on BOTH Kalshi AND Polymarket US via settled trades only (never alter cash/balance/ledger/history), 0 failed e2e tests, and 100% live readiness (zero live orders).

CURRENT VERIFIED BASELINE (2026-12-28 UTC)
- Branch fix/gbm-volatility-and-cushion-gate synced at 31b3bc8 (moved-book fail-closed + net cash entry loop). Hermes restart approvals active.
- DRY units live: Kalshi PID 742166, Poly US PID 742372 (DRY_RUN=true, *_CONFIRM_LIVE=false, zero live orders).
- Settled tearsheet: Kalshi n=396, -$213.80, PF 0.8806, win 50.76%, DD $388.34, -$0.404/hr (ROLLBACK exit 1). Poly n=0 settled (DB 0 orders/1 fill anomaly; avg 17.42 req/cycle, burst 57, 0 429s).

ROLE & EXECUTION
- Orchestrator: plan-first, verify math/evidence/diffs, audit commits, coordinate Tier 1 reviews & Hermes restart approvals. Delegate coding, forensics, calibrations, and pytest to subagents; step in only for quick checks, commits/restarts, or stalled lanes.
- 24-agent Greek-letter roster (Alpha-Omega, 6/lane) via greek_slot_scheduler.py; keep >=4 active continuously, rotating completed hands immediately into disjoint scopes. Persistent OAK auto-compacted sessions (replace only if errored).
- Dedicated MemPalace wings + group chats + direct bi-directional agent messages. Canonical logstream: /var/lib/superbot/mempalace/logstream.sqlite3 via /usr/local/bin/mempalace logstream append --json (status=applied; NO raw SQLite inserts).
- Shared serialized pytest runner: all 24 subagents take turns on python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>.
- End EVERY turn with 2 fresh, task-relevant web searches and integrate findings into the next plan.

IMMEDIATE PRIORITY QUEUE
1. P0 Kalshi request budget: cut 54-55 req/cycle -> <=40 via caching/WS delta batching without starving active windows.
2. P0 Full-suite green: fix the 11 pre-existing tests/test_trader.py baseline failures (from af9c093) then run full repo suite serially via Chi to 0 failed.
3. P0 Poly US activation: explain DB 0 orders/1 fill discrepancy, cap burst 57 -> <=40 req/cycle, diagnose why 0 entries/settled, unlock maker-first +EV flow.
4. P1 Kalshi profitability (ROLLBACK -> PASS): diagnose -$213.80 / PF 0.8806 drag (fees, entry timing, dead zones, maker vs taker, Orch-RM rerank) and tune tracked DRY_RUN knobs (revert if $/hr + PF worsen).
5. P1 Ops & hygiene: resolve n8n webhook timeout, reconcile non-fatal dry config-hash reference warnings (keep LIVE floors conservative), keep disk >=15% free (read-only du/journal check first).

DRY_RUN FLEXIBILITY & ORCH-RM (arXiv:2606.13598)
- Relaxing DRY_RUN strategy gates/caps/sizing bounds is PERMITTED via tracked knobs; log before/after P&L, PF, $/hr, volume, DD. NEVER relax LIVE risk floors.
- Orch-RM: reward net_ev_cents>0 (higher when corroborated by realized P&L>=0 & PF>=1.00), rising $/hr, green tests, Tier 1 APPROVE; neutral on None/0.0 net_ev_cents; penalize net_ev_cents<0, losses, EV miscalibration, test failures, 429 waste, stalled $/hr; heaviest penalty for test weakening or balance tampering.

SUB-SECOND LATENCY & GUARDRAILS
- Prefer event-driven WS/SHM tick_bus over 15s polling; keep SQLite/LLM/logstream async off hot path; track p50/p95/p99 hop latency.
- Standing bans: no live orders, no CONFIRM_LIVE=true, no secrets printed/committed, preserve zz-l2-record.conf & never kill kalshi_depth_recorder, Pyth removed, superbot-jobs.timer on, LLM eval fail-open with deterministic risk/staleness fail-closed, foreground systemd only, no --no-verify, no --self-review, no backticks in -m, leave protected dirty files untouched, SQLite space timestamps, PF=0.00 when gp=0/gl>0, n>=50 before profit claims, no sleep 900, max auto-continues=1000000. Require independent Tier 1 APPROVE + Hermes restart approval/read-back before restarting DRY units.
```

---

## 2. Verified Baseline Snapshot (2026-12-28 UTC)

| Component | Verified State | Notes / IDs |
| --- | --- | --- |
| Branch / HEAD | `fix/gbm-volatility-and-cushion-gate` @ `31b3bc82c07f3b1f2fa4c1a3c56a10280da44cf1` | Synced with `origin`; staged diff sha256 `21bcd8f0ed25f33b1b12879bc5bee99a8a6cabf191e3265a48b408be8b05dea2` |
| Recent Commits | `a8b9f8e` (tearsheet CLI), `2dece2c` (Orch-RM shadow rerank), `5152f34` (Poly slug symbols), `ddcf2d2` (shadow-first YES-only Kalshi flow knob), `276b3df` (Kalshi 429 retry bound), `bcb762a` (conservative live config fingerprint floors) | Prior approvals intact |
| Tier 1 & Hermes Approvals | `Eta`: `evt_20261228T000839_10a46e97deb0` · Hermes: `evt_20261228T004929_801bd30495d4` (ACK `evt_20261228T004930_96265ce577c5`) | Result: `evt_20261228T010823_72e71a53f315` · Heartbeat: `evt_20261228T010930_c3eee0275c92` |
| Kalshi Dry Unit | **PID `742166`** (started `2026-12-28 00:55:42 UTC`, cycles `279036–279040`) | `DRY_RUN=true`, `KALSHI_CONFIRM_LIVE=false`; DB `419` orders / `49` fills |
| Poly US Dry Unit | **PID `742372`** (started `2026-12-28 00:55:57 UTC`, `Tradable Brackets 2–4`) | `DRY_RUN=true`, `POLY_CONFIRM_LIVE=false`; DB `0` orders / `1` fill; `PMUS_CYCLE_REQUESTS 0,0,57,0`, avg `17.42` / 24 cycles, `0` HTTP 429 |
| Kalshi Tearsheet | `n=396`, Net `-$213.8028`, `PF=0.880614`, Win `50.7576%`, Max DD `$388.34`, `-$0.404358/hr` | **`ROLLBACK` (exit 1)**; improved from `n=391`, `-$269.23`, `PF=0.848` |
| Poly US Tearsheet | `n=0` settled | No fee-adjusted edge proven yet |
| Pytest Status | Targeted `6/6` pass; `tests/test_trader.py` `98` pass / `11` failed / `2` skipped | All `11` reproduce at clean baseline `af9c093` |
| Disk Status | Previously measured `/dev/sda1`: `90G / 96G` (`94%` full, `6.3G` free) | Below `15%` free floor (`~14.4G`) — P0 read-only check required |

---

## 3. Immediate Priority Queue (Disjoint Lanes)

### P0 — Operational Blockers
1. **Kalshi Request Budget (`54–55 > 40 req/cycle`)**
   - Profile which endpoints consume the excess calls per cycle (discovery vs. orderbook vs. cancel/status).
   - Introduce caching, WS delta batching, and conditional polling without starving active windows.
   - **Exit criterion:** sustained cycle average `<= 40` req/cycle, burst bounded, `0` HTTP 429s, active-window freshness intact.
2. **Full-Suite Green (`11` baseline `tests/test_trader.py` failures -> `0`)**
   - Isolate and fix each of the `11` pre-existing failures reproducing at `af9c093` (root-cause fixes only — zero test weakening).
   - Run full repo suite **serially via the shared flock** under `python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`.
   - **Exit criterion:** `0 failed` across the full repo suite.
3. **Poly US Activation & Anomaly Check**
   - Explain why `poly_us_local_dry.db` shows **`0` orders / `1` fill** alongside `n=0` settled (stale fixture vs. missing order-log write).
   - Run a **synthetic dry order-to-settlement replay smoke test** to verify order logging, fill tracking, and settlement math end-to-end.
   - Enforce a hard burst cap so `PMUS_CYCLE_REQUESTS` never spikes to `57` again (`<= 40` ceiling).
   - Diagnose why live dry cycles produce `0` entries and unlock maker-first `+EV` flow.
4. **Disk Emergency Guard (`94%` full -> `>= 15%` free)**
   - Run read-only `du -sh /var/lib/hydrogenbot /var/lib/superbot/mempalace /tmp/opencode` and `journalctl --disk-usage`.
   - Never delete `logstream.sqlite3`, active DBs, or unshipped `kalshi_depth_recorder` segments.

### P1 — Profitability & Hardening
5. **Kalshi Profitability Attribution (`ROLLBACK` -> `PASS`)**
   - Decompose the `-$213.8028` / `PF=0.8806` drag by entry-price bucket, maker vs. taker, `minutes_left`, series, and fees as `%` of gross P&L.
   - Add **epoch-scoped tearsheet slices** (`--since-commit` / `--since-ts`) so legacy pre-fix losses do not mask post-`31b3bc8` performance (still report all-time alongside cohort; hold claims until `n >= 50` per cohort).
   - Tune tracked `DRY_RUN` knobs via controlled experiments; log before/after `P&L`, `PF`, `$/hr`, volume, and DD; revert immediately if `$/hr + PF` worsen.
6. **Hard Per-Cycle Request Token Bucket (Priority Lanes)**
   - Enforce a per-cycle budget ceiling on both venues with strict priority ordering:
     1. Active-window cancels / exits
     2. Active-window entry quotes
     3. Background discovery / metadata refreshes
   - Prevents discovery spikes from starving time-critical risk or exit calls.
7. **Orch-RM Chronological OOS Gate (`arXiv:2606.13598`)**
   - Initial weights used `n=388` Kalshi-only rows (`n_poly=0`).
   - Require a strict time-ordered train/OOS split before promoting Orch-RM past shadow reranking.
   - Keep Poly weights strictly neutral until `n_poly >= 50` settled Poly trades exist.
8. **Ops & Hygiene Backlog (Separate Small Commits)**
   - Resolve `n8n` webhook timeout and verify outbox retries drain cleanly.
   - Reconcile non-fatal dry config-hash reference warnings (keep `LIVE` floors conservative).
   - Fix `dry_watchdog.py` `_reset_cooldown` so it **never** clears an active drawdown halt (wrap in `try/finally`).
   - Add scheduled read-only disk & SQLite WAL-size growth alerts.
   - Clear isolated unshipped debt (each in its own small commit):
     - `local_db.py` outbox retry fix (`status='pending', claimed_at=''`)
     - `trader.py:5602` hardcoded `live=False` on mid-run `_refresh_series_fee_models`
     - `config.py:1347` `SUPERBOT_GATE_KEY` ignoring `_FILE` / derived `n8n_webhook_auth.gate_key()`
     - `tests/test_b17_exposure_fee_sites.py:143` Feb-29 `replace(year=2030)` crash
     - `tests/test_contract_granularity.py` pinned `0.01` vs `0.0018`

---

## 4. Test & Pre-Commit Hygiene Checklist

Before committing **any** change:
- **No global state leaks in tests:** Use `monkeypatch.setattr` (or explicit `try/finally` fixtures) instead of bare `config.* = ...` mutations (e.g., `tests/test_kalshi_flow_calibration.py`).
- **Prove exact fallback values:** Negative/NaN/Inf config fallback tests must assert both inside the fallback window (`True`) and just below it (`4.9 -> False`) so clamping to `0.0` fails loudly.
- **No dead test artifacts or parent-only subprocess mutations:** Remove unused variables/imports (e.g., `EOF_MARKER_NOT_USED = None` in `tests/test_binding_constraint_dist.py`), and pass CLI config overrides via `env={**os.environ, ...}` to `subprocess.run`.
- **Review markers:** Keep `# reviewed: <why>` **on** each new `if` line flagged by `tools/verify_review_marked.py` (including money-path checks in `sizing.py`, `risk.py`, `trader.py`).
- **Preflight & Approvals:**
  1. Run touched tests serially via the shared flock (`python3 scripts/run_locked_pytest.py --timeout 600 <pytest args...>`).
  2. Run `python3 tools/preflight_commit.py` (must exit `0`).
  3. Commit without `--no-verify` and without backticks inside double-quoted `git commit -m`.
  4. Issue independent Tier 1 `APPROVE` (`Eta` / `Tau`; **never** `--self-review`) via `scripts/money_approval.py issue` + `check` and official logstream CLI.
  5. Obtain Hermes restart approval + read-back before foreground-restarting dry units.

---

## 5. 24-Agent Greek-Letter Roster (`Alpha`–`Omega`, 6/Lane)

Maintain **`>= 4` active subagents continuously** via `greek_slot_scheduler.py`, rotating completed hands immediately into disjoint scopes. Sessions must remain **persistent & OAK auto-compacted** (replace only if truly errored).

| Lane | Focus | Specialists |
| --- | --- | --- |
| **Lane 1** | Kalshi / Discovery / Execution / Risk | `Alpha`, `Gamma`, `Theta`, `Omicron`, `Lambda`, `Mu` |
| **Lane 2** | Poly US / Gates / Signals / Feeds | `Beta`, `Delta`, `Zeta`, `Eta`, `Iota`, `Rho` |
| **Lane 3** | Orch-RM / Calibrations / EV / Stats | `Kappa`, `Nu`, `Xi`, `Pi`, `Sigma`, `Psi` |
| **Lane 4** | Tests / Infra / Parity / Tier 1 | `Epsilon`, `Tau`, `Upsilon`, `Phi`, `Chi` *(shared pytest flock turns)*, `Omega` |

---

## 6. Canonical Logstream & Turn-Close Protocol

- **Canonical Logstream Path:** `/var/lib/superbot/mempalace/logstream.sqlite3` (NOT `/home/ubuntu/.mempalace/logstream.sqlite3`).
- **Official Append Command (NO raw SQLite inserts):**

```bash
/usr/local/bin/mempalace logstream append \
  --type <event.type> \
  --stream project/opencode-mesh \
  --room <room> \
  --from-agent <agent> \
  --to-agent <target> \
  --status applied \
  --body "<concise evidence summary>" \
  --json
```

- **Read-Back Verification:** Always confirm event ID and `status=applied` via `mempalace logstream list --json` after posting approvals, commit statuses, or restart outcomes.
- **Every Turn Close:** Run **2 fresh, task- and goal-relevant web searches** and meaningfully integrate their findings into the next plan, calibration, or dispatch.

---

## 7. Standing Guardrails (Non-Negotiable)

- `DRY_RUN=true` only — zero live orders, zero `CONFIRM_LIVE=true`, never alter cash/balance/ledger/history.
- Zero secrets printed, logged, or committed (`.env` stays mode `600`, secret files mode `600`).
- Preserve `zz-l2-record.conf` verbatim; never kill `kalshi_depth_recorder`.
- Pyth remains permanently removed; keep `superbot-jobs.timer` enabled.
- Deterministic safety floors remain fail-closed (`spot`/staleness, kill switch, drawdown halt, `kelly_dollars <= 0 -> 0.0`, `MAX_TRADE_RISK_DOLLARS` invalid/`<=0 -> 0.0`). LLM eval fails open with logging.
- Sub-second latency priority: event-driven WS/SHM (`tick_bus`) over `--interval 15` polling; SQLite/LLM/logstream writes async off the hot path; track `p50/p95/p99` hop latency.
- Foreground systemd only (no `&`). No `--no-verify`. No `--self-review`. No backticks in double-quoted `git commit -m`.
- Leave protected dirty files untouched/unstaged (`docs/RESEARCH_ROUNDS.md`, `recorder_retention.py`, `scripts/dry_watchdog.py`, `check_*.py` unless explicitly scoped in an isolated commit).
- SQLite space timestamps (`'YYYY-MM-DD HH:MM:SS'`). `PF=0.00` when `gp=0, gl>0`. Hold profitability claims until `n >= 50` settled on a fixed cohort.
- `max auto-continues = 1000000`. No `sleep 900`.



---


## Appendix E — Next Runbook Reference (`HYDROGENBOT_NEXT_RUNBOOK.md`)


# HydrogenBot Next-Phase Runbook

Generated: 2026-12-22
Target branch: `fix/gbm-volatility-and-cushion-gate`
Mode: **DRY_RUN=true only** (low-reasoning, direct tool calls, zero fluff)

---

## 1. Verified Baseline State

| Item | Current Verified State |
| :--- | :--- |
| Repo HEAD | `fd9c067` (`research_round.py` 3600s backoff + skip report on `served==0` + reload `failure_state`) |
| Test suite | `101 passed, 0 failed` (`12.38s`) across `test_research_round.py`, `test_binance_feed.py`, `test_risk.py`, `test_llm_eval.py`, `test_model.py` |
| Kalshi dry trader | `PID 3266960`, `DRY_RUN=true`, `halted=False`, `MAX_TRADE_RISK_DOLLARS=50.0`, running `5d9cd0d` |
| Pre-restart cohort | Orders `165–176` (`12` orders, `+$32.87` under `f4a9948`) |
| Post-restart OOS cohort | Starts at **`order_id > 176`** (under `5d9cd0d` + live fail-open `insert_signal`) |
| Live telemetry verified | Order `177` (`KXDOGE15M-26DEC221445-45` NO @ `27c`) matches Signal `1427` (`spot=0.047846`, `strike=0.047759`, `min_left=6.95`, `vol=0.8`) |
| Commodity oracle | `hydrogenbot-cmdty-oracle.service` active (Pyth-free, Yahoo `futures_proxy` dry-run only; quotes currently `null` due to Yahoo 401/429) |
| MemPalace DB | `/home/ubuntu/.mempalace/logstream.sqlite3` (intact, accessible from `/opt/HydrogenBot/.venv`) |
| Reviews cleared | Gamma (`evt_20261222T152518_2f197a2bde7b`), Alpha (`evt_20261222T173515_e5875f682fe4`), Eta formal `review.verdict` (`evt_20261222T193519_c37281a8ed84`) |

---

## 2. Standing Guardrails (Non-Negotiable)

- **Dry-run only:** Keep `DRY_RUN=true`, no live orders, no `CONFIRM_LIVE`, no relaxed risk caps.
- **Secret hygiene:** Never print, log, or commit `.env`, `/etc/hydrogenbot/*.env`, API keys, webhook secrets, or SQLite DBs.
- **Preserve recorder drop-in:** Do NOT alter `/etc/systemd/system/hydrogenbot-recorder-kalshi-depth.service.d/zz-l2-record.conf` verbatim (full-ladder `orderbook_delta`, `update_interval_ms` omitted, `ROLL_MB=300`).
- **No self-review on money-path changes:** Any change to sizing, risk bounds, fee formulas, or cap/gate math requires independent review from a different-identity OAK Greek-letter subagent (`Alpha`/`Beta`/`Gamma`/`Delta`/`Epsilon`/`Zeta`/`Eta`) recorded as a formal `review.verdict` event in `/home/ubuntu/.mempalace/logstream.sqlite3`.
- **Fail-open vs. fail-closed:** LLM eval errors/timeouts/`None` fail open with audit logging + `insert_signal()`; ALL deterministic risk/safety/staleness gates stay strictly fail-closed.
- **Pyth removed:** Do NOT re-add Pyth Network / `PYTH_API_KEY` / Hermes references.
- **Research backoff:** Do NOT pause `superbot-jobs.timer` wholesale; rely on `research_round.py`'s `ROUND_BACKOFF_S=3600.0` cooldown.
- **Active services:** Do not unnecessarily restart or modify `job-bridge`, `poly-us-dry`, `n8n-tunnel`, or `jobs.timer`.

---

## 3. Execute These 5 Tasks

### Task 1 — Clean Pre-Fix Noise in `docs/RESEARCH_ROUNDS.md`
1. Inspect `git diff -- docs/RESEARCH_ROUNDS.md`.
2. If the only uncommitted diff is the pre-`fd9c067` rate-limit failure dump (`arctic-shift`/`duckduckgo` `consecutive_failures=30`, keyless `tavily` 429s), discard it:
   ```bash
   cd /opt/HydrogenBot && git checkout -- docs/RESEARCH_ROUNDS.md && git status --short
   ```
3. Confirm working tree is completely clean and `HEAD == origin/fix/gbm-volatility-and-cushion-gate`.

### Task 2 — Track Post-Restart OOS Cohort (`order_id > 176`)
1. Query settled and open trades in `/var/lib/hydrogenbot/kalshi_local_dry.db`:
   ```bash
   cd /opt/HydrogenBot && .venv/bin/python - <<'PY'
   import sqlite3
   conn = sqlite3.connect('/var/lib/hydrogenbot/kalshi_local_dry.db')
   c = conn.cursor()
   c.execute("""
       SELECT COUNT(*),
              SUM(CASE WHEN pnl_dollars > 0 THEN 1 ELSE 0 END),
              SUM(CASE WHEN pnl_dollars < 0 THEN 1 ELSE 0 END),
              SUM(CASE WHEN pnl_dollars IS NULL THEN 1 ELSE 0 END),
              COALESCE(SUM(pnl_dollars), 0.0)
       FROM orders WHERE id > 176
   """)
   print("OOS orders (id>176): total, wins, losses, open, sum_pnl =", c.fetchone())
   c.execute("SELECT COUNT(*) FROM signals WHERE ts > '2026-12-22T19:34:56'")
   print("Post-restart signals:", c.fetchone()[0])
   c.execute("""
       SELECT id, ts, ticker, side, price_cents, pnl_dollars
       FROM orders WHERE id > 176 ORDER BY id DESC LIMIT 10
   """)
   for row in c.fetchall():
       print("ORDER:", row)
   conn.close()
   PY
   ```
2. Do NOT draw strategy profitability or "market efficiency" conclusions until **`>= 50` settled OOS trades** (`id > 176`) exist on the fixed stack.
3. Compute profit factor (`gross_wins / abs(gross_losses)`) and win rate only from settled rows (`pnl_dollars IS NOT NULL`).

### Task 3 — Relocate OCI VPS `/tmp/opencode/HydrogenBot` off `/tmp`
Target host: `ubuntu@129.146.63.250` (wipe risk on reboot while under `/tmp`).
1. Check current layout, active processes, systemd units, and cron jobs referencing `/tmp/opencode/HydrogenBot` (read-only first):
   ```bash
   ssh ubuntu@129.146.63.250 'ls -ld /tmp/opencode/HydrogenBot /opt/HydrogenBot 2>&1; grep -rn "/tmp/opencode/HydrogenBot" /etc/systemd/system /etc/cron* ~/.config/systemd/user 2>/dev/null || true'
   ```
2. If `/opt/HydrogenBot` does not exist yet on OCI:
   - Create a timestamped backup tarball outside `/tmp` first (excluding `.venv` if huge or DB locks — stop any writer briefly only if needed).
   - Move or copy cleanly to `/opt/HydrogenBot` preserving ownership (`ubuntu:ubuntu`) and permissions.
   - Repoint all systemd units / cron entries from `/tmp/opencode/HydrogenBot` to `/opt/HydrogenBot`, run `sudo -n systemctl daemon-reload`.
   - Leave a temporary symlink `/tmp/opencode/HydrogenBot -> /opt/HydrogenBot` only if an unmanaged script still reads the old path; verify zero active unit references remain in `/tmp`.
3. Never copy or commit `.env` or secret files to GitHub.

### Task 4 — Wire a Reachable Commodity Spot Feed (Non-Pyth, Non-Yahoo)
Yahoo Finance currently returns HTTP 401/429 from the host, leaving `/var/lib/hydrogenbot/cmdty_spot.json` at `null` for `SILVER`, `WTI`, `CRUDE`, `NATGAS`, `BRENT`, `COPPER`, `PLATINUM`.
1. First check whether any keyed commodity provider is already configured in `.env` or `/etc/hydrogenbot/*.env` (check **variable names only**, NEVER print values!):
   ```bash
   grep -hE '^(TWELVE|METALS|OILPRICE|POLYGON|MASSIVE|IBKR|DATABENTO|ALPHAVANTAGE)' /opt/HydrogenBot/.env /etc/hydrogenbot/*.env 2>/dev/null | cut -d= -f1 | sort -u
   ```
2. Priority order for implementing a clean provider adapter in `/home/ubuntu/hydrogenbot/cmdty_stack/` (and updating `scripts/install_cmdty_stack.sh` as source of truth):
   - **Twelve Data** (`XAG/USD`, `WTI/USD`, `NG/USD`) — preferred low-cost REST/WS spot feed.
   - **Metals.dev / Metals-API** (`XAG` spot) + **OilpriceAPI** (`WTI_USD`, `NATURAL_GAS_USD`) — clean split for metals + energy.
   - **Databento / CME / ICE / Interactive Brokers** — production L1/L2 futures upgrade (do NOT purchase or configure paid tiers without operator approval).
   - Skip Alpha Vantage for WTI/NatGas if daily/weekly-only (too slow for 15m brackets).
3. Requirements for any added adapter:
   - Keep `YahooFuturesProxy` tagged `futures_proxy=True` for `DRY_RUN=true` fallback only; strictly fail closed (`None`) in live mode (`DRY_RUN=false`).
   - Short TTL cache (`15–30s`) + strict staleness check on timestamp (`publish_time` / `age_s`).
   - Log `source`, `price`, `age_s`, and `futures_proxy` flag.
   - Add 1 mocked-HTTP unit test verifying valid parse + fail-closed `None` on HTTP error/timeout/stale quote.
   - Commit & push on `fix/gbm-volatility-and-cushion-gate` (zero secrets).

### Task 5 — Fix the 2 Pre-Existing Failures in `tests/test_signal_execution_economics.py`
Known pre-existing failures at `HEAD~1`:
- `test_forced_taker_signal_is_resized_with_taker_economics`
- `test_risk_minimum_ev_dollar_boundaries_do_not_move` (observed: `kelly_size(1.0, 96, 100.0) == 25.0 != 0`)

1. Reproduce cleanly:
   ```bash
   cd /opt/HydrogenBot && .venv/bin/python -m pytest tests/test_signal_execution_economics.py -v -p no:cacheprovider
   ```
2. Determine whether each failure is:
   - A **stale test expectation / env leak** (similar to `MIN_EV_EDGE_PCT=0.01` vs `0.05` in `test_risk.py` — fix via `monkeypatch`, do NOT weaken default assertions), OR
   - A **real sizing/EV bug** in `risk.py` / `signals.py`.
3. **If production sizing/EV math changes:** do NOT self-review. Spawn a different-identity OAK Greek-letter reviewer, post and SQLite-verify a formal `review.verdict` event in `/home/ubuntu/.mempalace/logstream.sqlite3`, and only restart Kalshi after `APPROVED`.

---

## 4. Required Report-Back Format (5 Short Lines)

1. `git status --short` + `git log --oneline -3` (after `docs/RESEARCH_ROUNDS.md` cleanup + any new commits).
2. OOS cohort (`id > 176`): `total / wins / losses / open / sum_pnl_dollars / signals_count`.
3. OCI `/tmp/opencode/HydrogenBot` relocation status + remaining `/tmp` grep count.
4. Commodity feed check: available provider env var names (NO values) + live quote status in `/var/lib/hydrogenbot/cmdty_spot.json`.
5. `tests/test_signal_execution_economics.py` root cause + fix commit SHA (plus OAK `review.verdict` event ID if production sizing code changed).



---


## Appendix F — Live Telemetry Collector Source (`swarm_telemetry.py`)

```python

#!/usr/bin/env python3
"""
swarm_telemetry.py
MemPalace wing health & 24-slot HydrogenBot swarm telemetry collector.

Aggregates into a single status view (table, --json, or --append-logstream):
- Per-slot completion counts, status, locked paths, and completion rate (tasks/hr)
- HTTP 429 backoff counts & stale-heartbeat recoveries from global_vps_logstream.jsonl
- /dev/zram0 compression ratio and memory savings (from /sys/block/zram0/mm_stat)
- Host RAM / load headroom (/proc/meminfo, /proc/loadavg)
- Optional read-only canonical MemPalace logstream event count check
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
STATE_FILE = Path(os.environ.get("HBOT_SCHEDULER_STATE", BASE_DIR / "scheduler_state.json"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
MEMPALACE_DB = Path(os.environ.get("MEMPALACE_LOGSTREAM_DB", "/var/lib/superbot/mempalace/logstream.sqlite3"))
ZRAM_MM_STAT = Path("/sys/block/zram0/mm_stat")


def read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def read_zram_stats(stat_path: Path = ZRAM_MM_STAT) -> Dict[str, Any]:
    if not stat_path.is_file():
        return {"available": False, "reason": "zram0_mm_stat_absent"}
    try:
        parts = stat_path.read_text(encoding="utf-8").strip().split()
        if len(parts) < 3:
            return {"available": False, "reason": "malformed_mm_stat"}
        orig_bytes = int(parts[0])
        compr_bytes = int(parts[1])
        mem_used_bytes = int(parts[2])
        ratio = round(orig_bytes / mem_used_bytes, 2) if mem_used_bytes > 0 else None
        return {
            "available": True,
            "orig_mb": round(orig_bytes / (1024 * 1024), 2),
            "compr_mb": round(compr_bytes / (1024 * 1024), 2),
            "mem_used_mb": round(mem_used_bytes / (1024 * 1024), 2),
            "compression_ratio": ratio,
            "saved_mb": round((orig_bytes - mem_used_bytes) / (1024 * 1024), 2),
        }
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": str(exc)}


def read_host_health() -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        vals: Dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                toks = v.strip().split()
                if toks and toks[0].isdigit():
                    vals[k.strip()] = int(toks[0])
        total_kb = vals.get("MemTotal", 0)
        avail_kb = vals.get("MemAvailable", 0)
        if total_kb > 0:
            info["ram_total_gb"] = round(total_kb / (1024 * 1024), 2)
            info["ram_avail_gb"] = round(avail_kb / (1024 * 1024), 2)
            info["ram_used_pct"] = round(((total_kb - avail_kb) / total_kb) * 100.0, 1)
    loadavg = Path("/proc/loadavg")
    if loadavg.is_file():
        toks = loadavg.read_text(encoding="utf-8").strip().split()
        if len(toks) >= 3:
            info["load_1m"] = float(toks[0])
            info["load_5m"] = float(toks[1])
            info["load_15m"] = float(toks[2])
    return info


def scan_logstream(log_path: Path, window_sec: float = 3600.0) -> Dict[str, Any]:
    now = time.time()
    cutoff = now - window_sec
    event_counts: collections.Counter[str] = collections.Counter()
    backoffs_by_agent: collections.Counter[str] = collections.Counter()
    completions_by_agent: collections.Counter[str] = collections.Counter()
    recent_lines = 0
    bad_lines = 0

    if not log_path.is_file():
        return {
            "available": False,
            "window_sec": window_sec,
            "events": {},
            "backoffs_by_agent": {},
            "completions_by_agent": {},
            "bad_lines": 0,
        }

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            ts = float(rec.get("ts") or 0.0)
            if ts and ts < cutoff:
                continue
            recent_lines += 1
            ev = str(rec.get("event") or "UNKNOWN")
            agent = str(rec.get("agent") or "unknown")
            event_counts[ev] += 1
            if ev == "SLOT_429_BACKOFF":
                backoffs_by_agent[agent] += 1
            elif ev == "DELIVERABLE_COMPLETE":
                completions_by_agent[agent] += 1

    return {
        "available": True,
        "window_sec": window_sec,
        "recent_events": recent_lines,
        "bad_lines": bad_lines,
        "events": dict(event_counts),
        "backoffs_by_agent": dict(backoffs_by_agent),
        "completions_by_agent": dict(completions_by_agent),
    }


def read_mempalace_health(db_path: Path = MEMPALACE_DB) -> Dict[str, Any]:
    if not db_path.is_file():
        return {"available": False, "db_path": str(db_path), "reason": "db_absent"}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            cur = conn.cursor()
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            counts: Dict[str, int] = {}
            for t in tables:
                if t.isidentifier():
                    counts[t] = int(cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            return {"available": True, "db_path": str(db_path), "table_counts": counts}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"available": False, "db_path": str(db_path), "reason": str(exc)}


def collect_snapshot(window_sec: float = 3600.0) -> Dict[str, Any]:
    state = read_json(STATE_FILE, {})
    backlog = read_json(BACKLOG_FILE, {"tasks": []})
    tasks = backlog.get("tasks", []) if isinstance(backlog, dict) else backlog
    backlog_counts = collections.Counter(str(t.get("status", "UNKNOWN")) for t in tasks)
    ls_stats = scan_logstream(LOGSTREAM_FILE, window_sec=window_sec)
    hours = max(window_sec / 3600.0, 1e-6)

    slots_out: List[Dict[str, Any]] = []
    raw_slots = state.get("slots", {})
    status_counts: collections.Counter[str] = collections.Counter()
    now = time.time()

    for agent, rec in sorted(raw_slots.items(), key=lambda kv: int(kv[1].get("slot_id", 99))):
        st = str(rec.get("status", "IDLE"))
        status_counts[st] += 1
        hb_ts = float(rec.get("last_heartbeat_ts") or 0.0)
        hb_age = round(now - hb_ts, 1) if hb_ts > 0 else None
        recent_done = int(ls_stats["completions_by_agent"].get(agent, 0))
        recent_429 = int(ls_stats["backoffs_by_agent"].get(agent, 0))
        slots_out.append({
            "slot_id": int(rec.get("slot_id", 0)),
            "agent": agent,
            "status": st,
            "task_id": rec.get("current_task_id"),
            "locked_paths": rec.get("locked_paths", []),
            "local_exec_held": bool(rec.get("local_exec_held", False)),
            "hb_age_sec": hb_age,
            "tasks_completed_total": int(rec.get("tasks_completed", 0)),
            "tasks_per_hr_window": round(recent_done / hours, 2),
            "backoffs_429_window": recent_429,
        })

    return {
        "ts": now,
        "window_sec": window_sec,
        "summary": {
            "running": status_counts["RUNNING"],
            "idle": status_counts["IDLE"],
            "backoff": status_counts["BACKOFF"],
            "total_slots": len(slots_out),
            "local_exec_in_use": int(state.get("local_exec_in_use", 0)),
            "backlog_ready": backlog_counts["READY"],
            "backlog_in_progress": backlog_counts["IN_PROGRESS"],
            "backlog_done": backlog_counts["DONE"],
            "backlog_failed": backlog_counts["FAILED"],
            "total_429_backoffs_window": sum(ls_stats["backoffs_by_agent"].values()),
            "total_completions_window": sum(ls_stats["completions_by_agent"].values()),
            "stale_recoveries_window": int(ls_stats["events"].get("SLOT_STALE_RECOVERED", 0)),
        },
        "zram": read_zram_stats(),
        "host": read_host_health(),
        "mempalace": read_mempalace_health(),
        "logstream": ls_stats,
        "slots": slots_out,
    }


def render_table(snap: Dict[str, Any]) -> str:
    s = snap["summary"]
    z = snap["zram"]
    h = snap["host"]
    mp = snap["mempalace"]
    lines = [
        f"HydrogenBot 24-Slot Telemetry (window={int(snap['window_sec'])}s)",
        f"Slots: RUNNING={s['running']} IDLE={s['idle']} BACKOFF={s['backoff']} | LocalExec={s['local_exec_in_use']}/2",
        f"Backlog: READY={s['backlog_ready']} IN_PROGRESS={s['backlog_in_progress']} DONE={s['backlog_done']} FAILED={s['backlog_failed']}",
        f"Window Events: completions={s['total_completions_window']} | 429_backoffs={s['total_429_backoffs_window']} | stale_recoveries={s['stale_recoveries_window']}",
    ]
    if z.get("available"):
        lines.append(
            f"ZRAM /dev/zram0: orig={z['orig_mb']}MB used={z['mem_used_mb']}MB ratio={z['compression_ratio']}x saved={z['saved_mb']}MB"
        )
    else:
        lines.append(f"ZRAM /dev/zram0: unavailable ({z.get('reason')})")
    if h:
        lines.append(
            f"Host: RAM={h.get('ram_avail_gb', '?')}/{h.get('ram_total_gb', '?')}GB free ({h.get('ram_used_pct', '?')}% used) | load={h.get('load_1m', '?')}/{h.get('load_5m', '?')}/{h.get('load_15m', '?')}"
        )
    if mp.get("available"):
        lines.append(f"MemPalace RO: OK ({mp.get('table_counts')})")
    else:
        lines.append(f"MemPalace RO: unavailable ({mp.get('reason')})")
    lines.append("")
    lines.append(f"{'Slot':<4} {'Agent':<8} {'Status':<8} {'Task':<18} {'Done':>4} {'Rate/h':>6} {'429s':>4} {'HB_s':>6}")
    for row in snap["slots"]:
        hb = "-" if row["hb_age_sec"] is None else f"{row['hb_age_sec']:.0f}"
        lines.append(
            f"{row['slot_id']+1:<4} {row['agent']:<8} {row['status']:<8} {str(row['task_id'] or '-'):<18} "
            f"{row['tasks_completed_total']:>4} {row['tasks_per_hr_window']:>6.2f} {row['backoffs_429_window']:>4} {hb:>6}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="HydrogenBot 24-Slot & MemPalace Telemetry Collector")
    parser.add_argument("--window-sec", type=float, default=3600.0, help="rolling window in seconds (default: 3600)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text table")
    parser.add_argument("--append-logstream", action="store_true", help="append SWARM_TELEMETRY record to global_vps_logstream.jsonl")
    args = parser.parse_args()

    snap = collect_snapshot(window_sec=args.window_sec)
    if args.append_logstream:
        LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": snap["ts"],
            "source": "swarm_telemetry",
            "event": "SWARM_TELEMETRY",
            "summary": snap["summary"],
            "zram": snap["zram"],
            "host": snap["host"],
        }
        with LOGSTREAM_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    if args.json:
        print(json.dumps(snap, indent=2))
    else:
        print(render_table(snap))
    return 0


if __name__ == "__main__":
    sys.exit(main())

```

---


## Appendix G — Consolidated Atomic Installer Source (`install_24slot_master-v4.sh`)

```bash

#!/usr/bin/env bash
# install_24slot_master-v4.sh
# Unified, atomic, rollback-safe production installer for HydrogenBot 24-Slot v4:
#   - 4GB LZ4 ZRAM swap + sysctl tuning + opencode-headless drop-in limits
#   - Hardened v3 greek_slot_scheduler.py (PID liveness, orphan requeue, zram guard, Type=notify)
#   - Hardened v3 agent_worker_loop.py (singleton flock, jitter, cgroup cap, scope audit)
#   - Autonomous backlog_refill_watcher.py + hbot-backlog-watcher.service
#   - Zero-dependency swarm_telemetry.py collector
#   - 24-agent task_backlog.json (seeded only if missing)
#   - /etc/logrotate.d/hydrogenbot + 30s secondary failsafe audit timer
#
# Usage:
#   bash install_24slot_master-v4.sh --dry-run   # Stage & validate locally (no /etc changes)
#   sudo bash install_24slot_master-v4.sh        # Full atomic install with automatic ERR rollback
set -euo pipefail

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

TS="$(date +%s)"
if [[ "$DRY_RUN" -eq 1 ]]; then
  STAGE_ROOT="$(mktemp -d /tmp/hbot-v4-dryrun.XXXXXX)"
  INSTALL_DIR="${STAGE_ROOT}/opt/hydrogenbot"
  SYSTEMD_DIR="${STAGE_ROOT}/etc/systemd/system"
  SYSCTL_DIR="${STAGE_ROOT}/etc/sysctl.d"
  LOGROTATE_DIR="${STAGE_ROOT}/etc/logrotate.d"
  SLOT_DIR="${STAGE_ROOT}/run/hydrogenbot/slots"
  LOG_DIR="${STAGE_ROOT}/var/log/hydrogenbot"
  BACKUP_DIR="${STAGE_ROOT}/backup"
  echo "[DRY-RUN] Staging v4 bundle into ${STAGE_ROOT}"
else
  if [[ "$EUID" -ne 0 ]]; then
    echo "[ERROR] Run as root (sudo bash $0) or pass --dry-run to validate locally." >&2
    exit 1
  fi
  INSTALL_DIR="/opt/hydrogenbot"
  SYSTEMD_DIR="/etc/systemd/system"
  SYSCTL_DIR="/etc/sysctl.d"
  LOGROTATE_DIR="/etc/logrotate.d"
  SLOT_DIR="/run/hydrogenbot/slots"
  LOG_DIR="/var/log/hydrogenbot"
  BACKUP_DIR="/var/backups/hbot-v4-${TS}"
fi

declare -a CREATED_FILES=()
declare -A BACKED_UP_FILES=()

rollback() {
  local rc=$?
  trap - ERR
  echo "[ROLLBACK] Error encountered (rc=${rc}). Restoring previous files..." >&2
  for f in "${!BACKED_UP_FILES[@]}"; do
    cp -a "${BACKED_UP_FILES[$f]}" "$f" || true
  done
  for f in "${CREATED_FILES[@]}"; do
    rm -f "$f" || true
  done
  if [[ "$DRY_RUN" -eq 0 ]]; then
    systemctl daemon-reload || true
  fi
  echo "[ROLLBACK] Complete. Backup retained at ${BACKUP_DIR}." >&2
  exit "$rc"
}
trap rollback ERR

mkdir -p "$BACKUP_DIR" "$INSTALL_DIR" "$SYSTEMD_DIR/opencode-headless.service.d"   "$SYSCTL_DIR" "$LOGROTATE_DIR" "$SLOT_DIR" "$LOG_DIR"
chmod 0755 "$INSTALL_DIR" "$SLOT_DIR" "$LOG_DIR"

atomic_write() {
  local target="$1"
  local mode="$2"
  local tmp
  mkdir -p "$(dirname "$target")"
  if [[ -f "$target" ]]; then
    local bak="${BACKUP_DIR}${target}"
    mkdir -p "$(dirname "$bak")"
    cp -a "$target" "$bak"
    BACKED_UP_FILES["$target"]="$bak"
  else
    CREATED_FILES+=("$target")
  fi
  tmp="$(mktemp "$(dirname "$target")/.$(basename "$target").XXXXXX")"
  cat > "$tmp"
  chmod "$mode" "$tmp"
  mv -f "$tmp" "$target"
}

echo "[1/8] Installing ZRAM swap unit, sysctl tuning, and opencode-headless drop-in..."
atomic_write "${SYSTEMD_DIR}/zram-swap.service" 0644 <<'__HBOT_ZRAM__'
[Unit]
Description=Configure 4GB LZ4 ZRAM Compressed Swap Device for 24-Slot OpenCode Swarm
DefaultDependencies=no
After=local-fs.target
Before=swap.target opencode-headless.service greek-slot-scheduler.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'modprobe zram && zramctl /dev/zram0 --algorithm lz4 --size 4G && mkswap /dev/zram0 && swapon --priority 100 /dev/zram0'
ExecStop=/bin/sh -c 'swapoff /dev/zram0 && zramctl --reset /dev/zram0'

[Install]
WantedBy=swap.target multi-user.target
__HBOT_ZRAM__

atomic_write "${SYSCTL_DIR}/99-hbot-zram.conf" 0644 <<'__HBOT_SYSCTL__'
vm.swappiness=60
vm.page-cluster=0
vm.vfs_cache_pressure=50
__HBOT_SYSCTL__

atomic_write "${SYSTEMD_DIR}/opencode-headless.service.d/20-24slot-swarm.conf" 0644 <<'__HBOT_OC_DROPIN__'
[Service]
TasksMax=512
LimitNOFILE=65535
MemoryHigh=16G
MemoryMax=18G
CPUAccounting=true
MemoryAccounting=true
Environment="NODE_OPTIONS=--max-old-space-size=6144"
Environment="OMP_NUM_THREADS=1"
Environment="OPENBLAS_NUM_THREADS=1"
Environment="ORT_INTRA_OP_NUM_THREADS=1"
__HBOT_OC_DROPIN__

echo "[2/8] Installing hardened v3 greek_slot_scheduler.py..."
atomic_write "${INSTALL_DIR}/greek_slot_scheduler.py" 0755 <<'__HBOT_SCHED_PY__'
#!/usr/bin/env python3
"""
greek_slot_scheduler.py (v3 - Hardened Production Release)
24-Active-Slot Concurrent Pool, Zram Pressure Throttle, Auto-Requeue on Stale,
and Systemd Type=notify Watchdog Daemon for HydrogenBot.
"""

import argparse
import fcntl
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Dict, Any, Optional, List

GREEK_AGENTS = [
    "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
    "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
    "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
    "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega"
]

MAX_ACTIVE_SLOTS = 24
STATE_DIR = Path(os.environ.get("HBOT_SLOT_DIR", "/run/hydrogenbot/slots"))
LOCK_FILE = STATE_DIR / ".scheduler.lock"
BACKLOG_PATH = Path(os.environ.get("HBOT_BACKLOG", "/opt/hydrogenbot/task_backlog.json"))
BACKLOG_LOCK = BACKLOG_PATH.with_suffix(".lock")
LOGSTREAM_PATH = Path(os.environ.get("HBOT_LOGSTREAM", "/var/log/hydrogenbot/logstream.jsonl"))
RESPAWN_QUEUE_PATH = Path(os.environ.get("HBOT_RESPAWN_QUEUE", "/run/hydrogenbot/respawn_queue.json"))

RAM_AVAIL_FLOOR_MB = int(os.environ.get("HBOT_RAM_FLOOR_MB", "1536"))
ZRAM_USED_PCT_CEILING = float(os.environ.get("HBOT_ZRAM_CEILING_PCT", "82.0"))
HEARTBEAT_STALE_SEC = int(os.environ.get("HBOT_HEARTBEAT_STALE_SEC", "90"))
TASK_ORPHAN_SEC = int(os.environ.get("HBOT_TASK_ORPHAN_SEC", "300"))


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOGSTREAM_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESPAWN_QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)


def log_event(event: str, agent: str = "SCHEDULER", extra: Optional[Dict[str, Any]] = None) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "epoch": int(time.time()),
        "component": "greek_slot_scheduler",
        "agent": agent,
        "event": event,
    }
    if extra:
        record.update(extra)
    try:
        with open(LOGSTREAM_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def get_memory_pressure() -> Dict[str, Any]:
    meminfo: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    meminfo[key] = int(parts[1])
    except OSError:
        return {"throttled": False, "reason": "meminfo_unavailable"}

    avail_mb = meminfo.get("MemAvailable", 0) // 1024
    swap_total_kb = meminfo.get("SwapTotal", 0)
    swap_free_kb = meminfo.get("SwapFree", 0)
    zram_used_pct = 0.0
    if swap_total_kb > 0:
        zram_used_pct = round(((swap_total_kb - swap_free_kb) / swap_total_kb) * 100.0, 2)

    zram_orig_mb = 0
    zram_compr_mb = 0
    mm_stat = Path("/sys/block/zram0/mm_stat")
    if mm_stat.exists():
        try:
            vals = [int(x) for x in mm_stat.read_text().split()]
            if len(vals) >= 3:
                zram_orig_mb = vals[0] // (1024 * 1024)
                zram_compr_mb = vals[2] // (1024 * 1024)
        except (OSError, ValueError):
            pass

    reasons = []
    if avail_mb < RAM_AVAIL_FLOOR_MB:
        reasons.append(f"MemAvailable={avail_mb}MB<{RAM_AVAIL_FLOOR_MB}MB")
    if swap_total_kb > 0 and zram_used_pct > ZRAM_USED_PCT_CEILING:
        reasons.append(f"ZramSwapUsed={zram_used_pct}%>{ZRAM_USED_PCT_CEILING}%")

    return {
        "throttled": len(reasons) > 0,
        "reasons": reasons,
        "mem_available_mb": avail_mb,
        "zram_used_pct": zram_used_pct,
        "zram_orig_mb": zram_orig_mb,
        "zram_compr_mb": zram_compr_mb,
    }


def slot_index_for(agent: str) -> int:
    if agent not in GREEK_AGENTS:
        raise ValueError(f"Unknown agent '{agent}'. Must be one of: {', '.join(GREEK_AGENTS)}")
    return GREEK_AGENTS.index(agent) + 1


def state_path_for(agent: str) -> Path:
    return STATE_DIR / f"{agent}.state.json"


def pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 1:
        return False
    return Path(f"/proc/{pid}").exists()


def read_agent_state(agent: str) -> Dict[str, Any]:
    p = state_path_for(agent)
    if not p.exists():
        return {
            "agent": agent,
            "slot_id": slot_index_for(agent),
            "state": "UNSPAWNED",
            "pid": None,
            "task_id": None,
            "last_heartbeat": 0,
            "tasks_completed": 0,
        }
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "agent": agent,
            "slot_id": slot_index_for(agent),
            "state": "CORRUPT",
            "pid": None,
            "task_id": None,
            "last_heartbeat": 0,
            "tasks_completed": 0,
        }


def write_agent_state(agent: str, data: Dict[str, Any]) -> None:
    p = state_path_for(agent)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


class FileLock:
    def __init__(self, path: Path):
        self.path = path
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = open(self.path, "w")
        fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.fd:
            fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
            self.fd.close()


def requeue_orphaned_tasks(stale_agents: List[str]) -> List[str]:
    """Resets IN_PROGRESS tasks belonging to stale/dead agents back to READY."""
    if not stale_agents or not BACKLOG_PATH.exists():
        return []

    requeued: List[str] = []
    now_epoch = int(time.time())
    with FileLock(BACKLOG_LOCK):
        try:
            data = json.loads(BACKLOG_PATH.read_text(encoding="utf-8"))
            modified = False
            for t in data.get("tasks", []):
                if t.get("status") == "IN_PROGRESS" and t.get("assigned_agent") in stale_agents:
                    started_epoch = int(t.get("started_epoch", 0))
                    if started_epoch == 0 or (now_epoch - started_epoch) >= TASK_ORPHAN_SEC:
                        t["status"] = "READY"
                        t["requeued_count"] = int(t.get("requeued_count", 0)) + 1
                        t["last_requeued_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        t.pop("started_at", None)
                        t.pop("started_epoch", None)
                        requeued.append(t.get("task_id", "UNKNOWN"))
                        modified = True
            if modified:
                tmp_b = BACKLOG_PATH.with_suffix(".tmp")
                tmp_b.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp_b, BACKLOG_PATH)
        except (OSError, json.JSONDecodeError) as exc:
            log_event("ORPHAN_REQUEUE_ERROR", "SCHEDULER", {"error": str(exc)})
    return requeued


def cmd_claim(agent: str, pid: int, task_id: Optional[str]) -> int:
    slot_id = slot_index_for(agent)
    pressure = get_memory_pressure()

    with FileLock(LOCK_FILE):
        st = read_agent_state(agent)
        now = int(time.time())
        st["agent"] = agent
        st["slot_id"] = slot_id
        st["pid"] = pid
        st["last_heartbeat"] = now
        if task_id:
            st["task_id"] = task_id

        if pressure["throttled"]:
            st["state"] = "THROTTLED_ZRAM"
            write_agent_state(agent, st)
            log_event("SLOT_THROTTLED_ZRAM", agent, {"slot_id": slot_id, **pressure})
            print(json.dumps({"granted": False, "state": "THROTTLED_ZRAM", "slot_id": slot_id, "pressure": pressure}))
            return 2

        st["state"] = "ACTIVE"
        write_agent_state(agent, st)
        log_event("ACTIVE_SLOT_CLAIMED", agent, {"slot_id": slot_id, "pid": pid, "task_id": st.get("task_id")})
        print(json.dumps({"granted": True, "state": "ACTIVE", "slot_id": slot_id, "pressure": pressure}))
        return 0


def cmd_heartbeat(agent: str, pid: Optional[int], task_id: Optional[str], completed_inc: int) -> int:
    slot_id = slot_index_for(agent)
    pressure = get_memory_pressure()

    with FileLock(LOCK_FILE):
        st = read_agent_state(agent)
        st["agent"] = agent
        st["slot_id"] = slot_id
        if pid:
            st["pid"] = pid
        if task_id is not None:
            st["task_id"] = task_id
        if completed_inc > 0:
            st["tasks_completed"] = int(st.get("tasks_completed", 0)) + completed_inc
        st["last_heartbeat"] = int(time.time())
        st["state"] = "THROTTLED_ZRAM" if pressure["throttled"] else "ACTIVE"
        write_agent_state(agent, st)

    print(json.dumps({"ok": True, "agent": agent, "slot_id": slot_id, "state": st["state"], "pressure": pressure}))
    return 2 if pressure["throttled"] else 0


def evaluate_roster() -> Dict[str, Any]:
    now = int(time.time())
    pressure = get_memory_pressure()
    agents_report = []
    active_count = 0
    missing_or_stale: List[str] = []

    with FileLock(LOCK_FILE):
        for agent in GREEK_AGENTS:
            st = read_agent_state(agent)
            age = now - int(st.get("last_heartbeat", 0)) if st.get("last_heartbeat") else None
            proc_ok = pid_alive(st.get("pid"))
            is_alive = (
                age is not None
                and age <= HEARTBEAT_STALE_SEC
                and st.get("state") in ("ACTIVE", "THROTTLED_ZRAM")
                and proc_ok
            )
            if is_alive:
                active_count += 1
            else:
                if st.get("state") in ("ACTIVE", "THROTTLED_ZRAM"):
                    st["state"] = "STALE"
                    write_agent_state(agent, st)
                missing_or_stale.append(agent)
            agents_report.append({
                "slot_id": st["slot_id"],
                "agent": agent,
                "state": st.get("state", "UNSPAWNED"),
                "alive": is_alive,
                "pid": st.get("pid"),
                "pid_alive": proc_ok,
                "heartbeat_age_sec": age,
                "task_id": st.get("task_id"),
                "tasks_completed": st.get("tasks_completed", 0),
            })

    requeued_tasks = requeue_orphaned_tasks(missing_or_stale)
    if requeued_tasks:
        log_event("ORPHANED_TASKS_REQUEUED", "SCHEDULER", {"requeued_tasks": requeued_tasks})

    summary = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "max_active_slots": MAX_ACTIVE_SLOTS,
        "alive_wrappers": active_count,
        "missing_or_stale_count": len(missing_or_stale),
        "missing_or_stale_agents": missing_or_stale,
        "requeued_tasks": requeued_tasks,
        "pressure": pressure,
        "slots": agents_report,
    }

    tmp_q = RESPAWN_QUEUE_PATH.with_suffix(".tmp")
    tmp_q.write_text(json.dumps({
        "updated_at": summary["ts"],
        "alive_wrappers": summary["alive_wrappers"],
        "missing_or_stale_agents": missing_or_stale,
        "requeued_tasks": requeued_tasks,
        "pressure": summary["pressure"],
    }, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_q, RESPAWN_QUEUE_PATH)

    return summary


def cmd_status() -> int:
    summary = evaluate_roster()
    print(json.dumps(summary, indent=2))
    return 0 if summary["missing_or_stale_count"] == 0 else 1


def sd_notify(msg: bytes) -> None:
    notify_sock = os.environ.get("NOTIFY_SOCKET")
    if not notify_sock:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            addr = "\0" + notify_sock[1:] if notify_sock.startswith("@") else notify_sock
            sock.sendto(msg, addr)
    except OSError:
        pass


def cmd_watch(interval: int) -> int:
    log_event("WATCHDOG_STARTED", "SCHEDULER", {"interval_sec": interval, "max_slots": MAX_ACTIVE_SLOTS})
    sd_notify(b"READY=1")
    last_missing: Optional[list] = None

    while True:
        summary = evaluate_roster()
        missing = summary["missing_or_stale_agents"]

        if missing != last_missing:
            if missing:
                log_event("WRAPPERS_MISSING_OR_STALE", "SCHEDULER", {
                    "alive_wrappers": summary["alive_wrappers"],
                    "missing_or_stale_agents": missing,
                })
            else:
                log_event("ALL_24_SLOTS_HEALTHY", "SCHEDULER", {"alive_wrappers": 24})
            last_missing = list(missing)

        if summary["pressure"]["throttled"]:
            log_event("ZRAM_PRESSURE_WARNING", "SCHEDULER", summary["pressure"])

        sd_notify(b"WATCHDOG=1")
        time.sleep(interval)


def main() -> int:
    ensure_dirs()
    parser = argparse.ArgumentParser(description="HydrogenBot 24-Active-Slot Scheduler & Watchdog (v3)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_claim = sub.add_parser("claim", help="Claim dedicated 1:1 active slot (1..24)")
    p_claim.add_argument("agent", help="Greek agent name (Alpha..Omega)")
    p_claim.add_argument("--pid", type=int, default=os.getpid())
    p_claim.add_argument("--task-id", default=None)

    p_hb = sub.add_parser("heartbeat", help="Refresh heartbeat and check zram throttle state")
    p_hb.add_argument("agent", help="Greek agent name (Alpha..Omega)")
    p_hb.add_argument("--pid", type=int, default=None)
    p_hb.add_argument("--task-id", default=None)
    p_hb.add_argument("--completed", type=int, default=0, help="Increment completed tasks counter")

    sub.add_parser("status", help="Inspect all 24 slots, requeue orphaned tasks, and refresh respawn queue")

    p_watch = sub.add_parser("watch", help="Run continuous systemd Type=notify watchdog daemon")
    p_watch.add_argument("--interval", type=int, default=15, help="Audit interval in seconds")

    args = parser.parse_args()
    if args.cmd == "claim":
        return cmd_claim(args.agent, args.pid, args.task_id)
    if args.cmd == "heartbeat":
        return cmd_heartbeat(args.agent, args.pid, args.task_id, args.completed)
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "watch":
        return cmd_watch(args.interval)
    return 1


if __name__ == "__main__":
    sys.exit(main())
__HBOT_SCHED_PY__

echo "[3/8] Installing hardened v3 agent_worker_loop.py..."
atomic_write "${INSTALL_DIR}/agent_worker_loop.py" 0755 <<'__HBOT_WORKER_PY__'
#!/usr/bin/env python3
"""
agent_worker_loop.py (v3 - Hardened Production Release)
Persistent Zero-Finish Worker Loop for HydrogenBot 24-Active-Slot Subagents.
"""

import argparse
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Dict, Any

GREEK_AGENTS = [
    "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
    "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
    "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
    "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega"
]

STATE_DIR = Path(os.environ.get("HBOT_SLOT_DIR", "/run/hydrogenbot/slots"))
SCHEDULER_PATH = Path(os.environ.get("HBOT_SCHEDULER", "/opt/hydrogenbot/greek_slot_scheduler.py"))
BACKLOG_PATH = Path(os.environ.get("HBOT_BACKLOG", "/opt/hydrogenbot/task_backlog.json"))
BACKLOG_LOCK = BACKLOG_PATH.with_suffix(".lock")
LOGSTREAM_PATH = Path(os.environ.get("HBOT_LOGSTREAM", "/var/log/hydrogenbot/logstream.jsonl"))
STOP_FLAG = Path(os.environ.get("HBOT_STOP_FLAG", "/run/hydrogenbot/STOP_ALL_AGENTS"))

IDLE_POLL_SEC = int(os.environ.get("HBOT_IDLE_POLL_SEC", "10"))
THROTTLE_SLEEP_SEC = int(os.environ.get("HBOT_THROTTLE_SLEEP_SEC", "10"))
CGROUP_MEM_MAX = os.environ.get("HBOT_SLOT_CGROUP_MEM_MAX", "512M")


def log_event(agent: str, event: str, extra: Optional[Dict[str, Any]] = None) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "epoch": int(time.time()),
        "component": "agent_worker_loop",
        "agent": agent,
        "event": event,
    }
    if extra:
        record.update(extra)
    try:
        LOGSTREAM_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOGSTREAM_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def acquire_singleton_pid_lock(agent: str) -> Any:
    """Ensures only one worker loop runs per Greek agent; terminates stale duplicate PIDs."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_DIR / f"{agent}.pid.lock"
    state_path = STATE_DIR / f"{agent}.state.json"

    fd = open(lock_path, "w")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if state_path.exists():
            try:
                old_st = json.loads(state_path.read_text(encoding="utf-8"))
                old_pid = int(old_st.get("pid") or 0)
                if old_pid > 1 and old_pid != os.getpid():
                    log_event(agent, "TERMINATING_STALE_WORKER_PID", {"old_pid": old_pid, "new_pid": os.getpid()})
                    os.kill(old_pid, signal.SIGTERM)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX)

    fd.write(f"{os.getpid()}\n")
    fd.flush()
    return fd


def call_scheduler(args: list[str]) -> int:
    if not SCHEDULER_PATH.exists():
        return 0
    proc = subprocess.run(
        [sys.executable, str(SCHEDULER_PATH), *args],
        capture_output=True,
        text=True,
    )
    return proc.returncode


def claim_next_task(agent: str) -> Optional[Dict[str, Any]]:
    if not BACKLOG_PATH.exists():
        return None

    BACKLOG_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(BACKLOG_LOCK, "w") as lock_fd:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(BACKLOG_PATH.read_text(encoding="utf-8"))
            tasks = data.get("tasks", [])
            candidates = [
                t for t in tasks
                if t.get("status") == "READY" and t.get("assigned_agent") == agent
            ]
            if not candidates:
                candidates = [
                    t for t in tasks
                    if t.get("status") == "READY" and not t.get("assigned_agent")
                ]
            if not candidates:
                return None

            candidates.sort(key=lambda t: int(t.get("priority", 99)))
            chosen = candidates[0]
            chosen["status"] = "IN_PROGRESS"
            chosen["assigned_agent"] = agent
            chosen["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            chosen["started_epoch"] = int(time.time())

            tmp_path = BACKLOG_PATH.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, BACKLOG_PATH)
            return chosen
        except (OSError, json.JSONDecodeError) as exc:
            log_event(agent, "BACKLOG_READ_ERROR", {"error": str(exc)})
            return None
        finally:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)


def complete_task(agent: str, task_id: str, summary: str) -> None:
    if not BACKLOG_PATH.exists():
        return

    with open(BACKLOG_LOCK, "w") as lock_fd:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(BACKLOG_PATH.read_text(encoding="utf-8"))
            for t in data.get("tasks", []):
                if t.get("task_id") == task_id:
                    t["status"] = "COMPLETED"
                    t["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    t["result_summary"] = summary
                    break

            tmp_path = BACKLOG_PATH.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, BACKLOG_PATH)
        except (OSError, json.JSONDecodeError) as exc:
            log_event(agent, "BACKLOG_WRITE_ERROR", {"task_id": task_id, "error": str(exc)})
        finally:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)


def verify_path_scope(agent: str, allowed_paths: list[str]) -> bool:
    """Checks git modified files if inside a git repo to ensure zero cross-lane violations."""
    if not allowed_paths or not Path(".git").exists():
        return True
    res = subprocess.run(["git", "diff", "--name-only"], capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return True
    changed = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    violations = [
        f for f in changed
        if not any(f == ap or f.startswith(ap.rstrip("/") + "/") for ap in allowed_paths)
    ]
    if violations:
        log_event(agent, "PATH_SCOPE_VIOLATION_DETECTED", {"violations": violations, "allowed": allowed_paths})
        return False
    return True


def run_scoped_command(agent: str, cmd: str) -> subprocess.CompletedProcess:
    """Runs command inside a per-slot systemd cgroup memory slice when systemd-run is available."""
    if os.geteuid() == 0 and shutil.which("systemd-run"):
        wrapped = [
            "systemd-run",
            "--scope",
            "--quiet",
            f"--unit=hbot-{agent.lower()}-{os.getpid()}-{int(time.time())}",
            "-p", f"MemoryMax={CGROUP_MEM_MAX}",
            "/bin/bash", "-lc", cmd
        ]
        return subprocess.run(wrapped, capture_output=True, text=True, timeout=300)
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300)


def execute_task_slice(agent: str, task: Dict[str, Any]) -> str:
    task_id = task.get("task_id", "UNKNOWN")
    cmd = task.get("cmd")
    allowed_paths = task.get("allowed_paths", [])

    log_event(agent, "TASK_STARTED", {"task_id": task_id, "domain": task.get("domain")})

    if cmd:
        try:
            res = run_scoped_command(agent, cmd)
            scope_ok = verify_path_scope(agent, allowed_paths)
            status_tag = "ok" if res.returncode == 0 else f"exit_{res.returncode}"
            if not scope_ok:
                status_tag += "_scope_warn"
            return f"cmd_{status_tag}: {(res.stdout or res.stderr).strip()[:200]}"
        except subprocess.TimeoutExpired:
            log_event(agent, "TASK_TIMEOUT_BACKOFF", {"task_id": task_id})
            time.sleep(15)
            return "timeout_recovered"
        except Exception as exc:
            log_event(agent, "TASK_EXEC_ERROR", {"task_id": task_id, "error": str(exc)})
            time.sleep(15)
            return f"error_recovered: {exc}"

    existing = [p for p in allowed_paths if Path(p).exists()]
    time.sleep(2)
    return f"audited_paths={len(existing)}/{len(allowed_paths)}"


def run_forever(agent: str) -> None:
    if agent not in GREEK_AGENTS:
        raise ValueError(f"Unknown agent '{agent}'. Must be one of: {', '.join(GREEK_AGENTS)}")

    slot_id = GREEK_AGENTS.index(agent) + 1
    jitter_sec = slot_id % 5
    _singleton_lock_fd = acquire_singleton_pid_lock(agent)

    pid = os.getpid()
    backoff_sec = 15

    rc = call_scheduler(["claim", agent, "--pid", str(pid), "--task-id", "INIT"])
    log_event(agent, "WRAPPER_LOOP_ONLINE", {"slot_id": slot_id, "pid": pid, "jitter_sec": jitter_sec, "initial_claim_rc": rc})

    while not STOP_FLAG.exists():
        try:
            hb_rc = call_scheduler(["heartbeat", agent, "--pid", str(pid)])
            if hb_rc == 2:
                log_event(agent, "PAUSED_ZRAM_THROTTLE", {"sleep_sec": THROTTLE_SLEEP_SEC + jitter_sec})
                time.sleep(THROTTLE_SLEEP_SEC + jitter_sec)
                continue

            task = claim_next_task(agent)
            if task:
                task_id = task["task_id"]
                call_scheduler(["heartbeat", agent, "--pid", str(pid), "--task-id", task_id])
                summary = execute_task_slice(agent, task)
                complete_task(agent, task_id, summary)
                call_scheduler(["heartbeat", agent, "--pid", str(pid), "--task-id", "IDLE", "--completed", "1"])
                log_event(agent, "TASK_COMPLETED_ROTATING", {"task_id": task_id, "summary": summary})
                backoff_sec = 15
                continue

            call_scheduler(["heartbeat", agent, "--pid", str(pid), "--task-id", "IDLE"])
            time.sleep(IDLE_POLL_SEC + jitter_sec)
            backoff_sec = 15

        except KeyboardInterrupt:
            if STOP_FLAG.exists():
                break
            time.sleep(5)
        except Exception as exc:
            log_event(agent, "LOOP_EXCEPTION_BACKOFF", {"error": str(exc), "backoff_sec": backoff_sec})
            time.sleep(backoff_sec + jitter_sec)
            backoff_sec = min(backoff_sec * 2, 300)

    log_event(agent, "STOP_ALL_AGENTS_CLEAN_EXIT", {"pid": pid})


def main() -> int:
    parser = argparse.ArgumentParser(description="HydrogenBot Persistent Zero-Finish Worker Loop (v3)")
    parser.add_argument("agent", help="Greek agent name (Alpha..Omega)")
    args = parser.parse_args()
    run_forever(args.agent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
__HBOT_WORKER_PY__

echo "[4/8] Installing backlog_refill_watcher.py and swarm_telemetry.py..."
atomic_write "${INSTALL_DIR}/backlog_refill_watcher.py" 0755 <<'__HBOT_WATCHER_PY__'
#!/usr/bin/env python3
"""
backlog_refill_watcher.py
Tails global_vps_logstream.jsonl for BACKLOG_REFILL_NEEDED events and
automatically triggers HydrogenBot Orchestrator (with cooldown & deduplication)
to decompose and enqueue new non-overlapping tasks for the 24 Greek slots.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
SCHEDULER_SCRIPT = Path(os.environ.get("HBOT_SCHEDULER_SCRIPT", BASE_DIR / "greek_slot_scheduler.py"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096")
ORCHESTRATOR_SESSION = os.environ.get("HBOT_ORCHESTRATOR_SESSION", "hbot-orchestrator")
REFILL_COOLDOWN_SEC = float(os.environ.get("HBOT_REFILL_COOLDOWN_SEC", "45.0"))
POLL_SEC = 1.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [backlog-watcher] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("backlog_refill_watcher")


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
    subprocess.Popen(
        [
            "opencode",
            "run",
            "--attach",
            OPENCODE_URL,
            "--session",
            ORCHESTRATOR_SESSION,
            prompt,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    log.info("Triggered orchestrator backlog refill (ready=%d/%d, deficit=%d)", ready_tasks, target_depth, deficit)


def watch() -> None:
    LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOGSTREAM_FILE.touch(exist_ok=True)
    last_trigger_ts = 0.0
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
                        if evt.get("event") == "BACKLOG_REFILL_NEEDED":
                            now = time.time()
                            if (now - last_trigger_ts) >= REFILL_COOLDOWN_SEC:
                                last_trigger_ts = now
                                trigger_orchestrator_refill(
                                    int(evt.get("ready_tasks", 0)),
                                    int(evt.get("target_depth", 24)),
                                )
                    offset = f.tell()
        except Exception as exc:
            log.warning("Watcher loop error: %s", exc)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    watch()
__HBOT_WATCHER_PY__

atomic_write "${INSTALL_DIR}/swarm_telemetry.py" 0755 <<'__HBOT_TELEM_PY__'
#!/usr/bin/env python3
"""
swarm_telemetry.py
MemPalace wing health & 24-slot HydrogenBot swarm telemetry collector.

Aggregates into a single status view (table, --json, or --append-logstream):
- Per-slot completion counts, status, locked paths, and completion rate (tasks/hr)
- HTTP 429 backoff counts & stale-heartbeat recoveries from global_vps_logstream.jsonl
- /dev/zram0 compression ratio and memory savings (from /sys/block/zram0/mm_stat)
- Host RAM / load headroom (/proc/meminfo, /proc/loadavg)
- Optional read-only canonical MemPalace logstream event count check
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
STATE_FILE = Path(os.environ.get("HBOT_SCHEDULER_STATE", BASE_DIR / "scheduler_state.json"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
MEMPALACE_DB = Path(os.environ.get("MEMPALACE_LOGSTREAM_DB", "/var/lib/superbot/mempalace/logstream.sqlite3"))
ZRAM_MM_STAT = Path("/sys/block/zram0/mm_stat")


def read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def read_zram_stats(stat_path: Path = ZRAM_MM_STAT) -> Dict[str, Any]:
    if not stat_path.is_file():
        return {"available": False, "reason": "zram0_mm_stat_absent"}
    try:
        parts = stat_path.read_text(encoding="utf-8").strip().split()
        if len(parts) < 3:
            return {"available": False, "reason": "malformed_mm_stat"}
        orig_bytes = int(parts[0])
        compr_bytes = int(parts[1])
        mem_used_bytes = int(parts[2])
        ratio = round(orig_bytes / mem_used_bytes, 2) if mem_used_bytes > 0 else None
        return {
            "available": True,
            "orig_mb": round(orig_bytes / (1024 * 1024), 2),
            "compr_mb": round(compr_bytes / (1024 * 1024), 2),
            "mem_used_mb": round(mem_used_bytes / (1024 * 1024), 2),
            "compression_ratio": ratio,
            "saved_mb": round((orig_bytes - mem_used_bytes) / (1024 * 1024), 2),
        }
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": str(exc)}


def read_host_health() -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        vals: Dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                toks = v.strip().split()
                if toks and toks[0].isdigit():
                    vals[k.strip()] = int(toks[0])
        total_kb = vals.get("MemTotal", 0)
        avail_kb = vals.get("MemAvailable", 0)
        if total_kb > 0:
            info["ram_total_gb"] = round(total_kb / (1024 * 1024), 2)
            info["ram_avail_gb"] = round(avail_kb / (1024 * 1024), 2)
            info["ram_used_pct"] = round(((total_kb - avail_kb) / total_kb) * 100.0, 1)
    loadavg = Path("/proc/loadavg")
    if loadavg.is_file():
        toks = loadavg.read_text(encoding="utf-8").strip().split()
        if len(toks) >= 3:
            info["load_1m"] = float(toks[0])
            info["load_5m"] = float(toks[1])
            info["load_15m"] = float(toks[2])
    return info


def scan_logstream(log_path: Path, window_sec: float = 3600.0) -> Dict[str, Any]:
    now = time.time()
    cutoff = now - window_sec
    event_counts: collections.Counter[str] = collections.Counter()
    backoffs_by_agent: collections.Counter[str] = collections.Counter()
    completions_by_agent: collections.Counter[str] = collections.Counter()
    recent_lines = 0
    bad_lines = 0

    if not log_path.is_file():
        return {
            "available": False,
            "window_sec": window_sec,
            "events": {},
            "backoffs_by_agent": {},
            "completions_by_agent": {},
            "bad_lines": 0,
        }

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            ts = float(rec.get("ts") or 0.0)
            if ts and ts < cutoff:
                continue
            recent_lines += 1
            ev = str(rec.get("event") or "UNKNOWN")
            agent = str(rec.get("agent") or "unknown")
            event_counts[ev] += 1
            if ev == "SLOT_429_BACKOFF":
                backoffs_by_agent[agent] += 1
            elif ev == "DELIVERABLE_COMPLETE":
                completions_by_agent[agent] += 1

    return {
        "available": True,
        "window_sec": window_sec,
        "recent_events": recent_lines,
        "bad_lines": bad_lines,
        "events": dict(event_counts),
        "backoffs_by_agent": dict(backoffs_by_agent),
        "completions_by_agent": dict(completions_by_agent),
    }


def read_mempalace_health(db_path: Path = MEMPALACE_DB) -> Dict[str, Any]:
    if not db_path.is_file():
        return {"available": False, "db_path": str(db_path), "reason": "db_absent"}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            cur = conn.cursor()
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            counts: Dict[str, int] = {}
            for t in tables:
                if t.isidentifier():
                    counts[t] = int(cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            return {"available": True, "db_path": str(db_path), "table_counts": counts}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"available": False, "db_path": str(db_path), "reason": str(exc)}


def collect_snapshot(window_sec: float = 3600.0) -> Dict[str, Any]:
    state = read_json(STATE_FILE, {})
    backlog = read_json(BACKLOG_FILE, {"tasks": []})
    tasks = backlog.get("tasks", []) if isinstance(backlog, dict) else backlog
    backlog_counts = collections.Counter(str(t.get("status", "UNKNOWN")) for t in tasks)
    ls_stats = scan_logstream(LOGSTREAM_FILE, window_sec=window_sec)
    hours = max(window_sec / 3600.0, 1e-6)

    slots_out: List[Dict[str, Any]] = []
    raw_slots = state.get("slots", {})
    status_counts: collections.Counter[str] = collections.Counter()
    now = time.time()

    for agent, rec in sorted(raw_slots.items(), key=lambda kv: int(kv[1].get("slot_id", 99))):
        st = str(rec.get("status", "IDLE"))
        status_counts[st] += 1
        hb_ts = float(rec.get("last_heartbeat_ts") or 0.0)
        hb_age = round(now - hb_ts, 1) if hb_ts > 0 else None
        recent_done = int(ls_stats["completions_by_agent"].get(agent, 0))
        recent_429 = int(ls_stats["backoffs_by_agent"].get(agent, 0))
        slots_out.append({
            "slot_id": int(rec.get("slot_id", 0)),
            "agent": agent,
            "status": st,
            "task_id": rec.get("current_task_id"),
            "locked_paths": rec.get("locked_paths", []),
            "local_exec_held": bool(rec.get("local_exec_held", False)),
            "hb_age_sec": hb_age,
            "tasks_completed_total": int(rec.get("tasks_completed", 0)),
            "tasks_per_hr_window": round(recent_done / hours, 2),
            "backoffs_429_window": recent_429,
        })

    return {
        "ts": now,
        "window_sec": window_sec,
        "summary": {
            "running": status_counts["RUNNING"],
            "idle": status_counts["IDLE"],
            "backoff": status_counts["BACKOFF"],
            "total_slots": len(slots_out),
            "local_exec_in_use": int(state.get("local_exec_in_use", 0)),
            "backlog_ready": backlog_counts["READY"],
            "backlog_in_progress": backlog_counts["IN_PROGRESS"],
            "backlog_done": backlog_counts["DONE"],
            "backlog_failed": backlog_counts["FAILED"],
            "total_429_backoffs_window": sum(ls_stats["backoffs_by_agent"].values()),
            "total_completions_window": sum(ls_stats["completions_by_agent"].values()),
            "stale_recoveries_window": int(ls_stats["events"].get("SLOT_STALE_RECOVERED", 0)),
        },
        "zram": read_zram_stats(),
        "host": read_host_health(),
        "mempalace": read_mempalace_health(),
        "logstream": ls_stats,
        "slots": slots_out,
    }


def render_table(snap: Dict[str, Any]) -> str:
    s = snap["summary"]
    z = snap["zram"]
    h = snap["host"]
    mp = snap["mempalace"]
    lines = [
        f"HydrogenBot 24-Slot Telemetry (window={int(snap['window_sec'])}s)",
        f"Slots: RUNNING={s['running']} IDLE={s['idle']} BACKOFF={s['backoff']} | LocalExec={s['local_exec_in_use']}/2",
        f"Backlog: READY={s['backlog_ready']} IN_PROGRESS={s['backlog_in_progress']} DONE={s['backlog_done']} FAILED={s['backlog_failed']}",
        f"Window Events: completions={s['total_completions_window']} | 429_backoffs={s['total_429_backoffs_window']} | stale_recoveries={s['stale_recoveries_window']}",
    ]
    if z.get("available"):
        lines.append(
            f"ZRAM /dev/zram0: orig={z['orig_mb']}MB used={z['mem_used_mb']}MB ratio={z['compression_ratio']}x saved={z['saved_mb']}MB"
        )
    else:
        lines.append(f"ZRAM /dev/zram0: unavailable ({z.get('reason')})")
    if h:
        lines.append(
            f"Host: RAM={h.get('ram_avail_gb', '?')}/{h.get('ram_total_gb', '?')}GB free ({h.get('ram_used_pct', '?')}% used) | load={h.get('load_1m', '?')}/{h.get('load_5m', '?')}/{h.get('load_15m', '?')}"
        )
    if mp.get("available"):
        lines.append(f"MemPalace RO: OK ({mp.get('table_counts')})")
    else:
        lines.append(f"MemPalace RO: unavailable ({mp.get('reason')})")
    lines.append("")
    lines.append(f"{'Slot':<4} {'Agent':<8} {'Status':<8} {'Task':<18} {'Done':>4} {'Rate/h':>6} {'429s':>4} {'HB_s':>6}")
    for row in snap["slots"]:
        hb = "-" if row["hb_age_sec"] is None else f"{row['hb_age_sec']:.0f}"
        lines.append(
            f"{row['slot_id']+1:<4} {row['agent']:<8} {row['status']:<8} {str(row['task_id'] or '-'):<18} "
            f"{row['tasks_completed_total']:>4} {row['tasks_per_hr_window']:>6.2f} {row['backoffs_429_window']:>4} {hb:>6}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="HydrogenBot 24-Slot & MemPalace Telemetry Collector")
    parser.add_argument("--window-sec", type=float, default=3600.0, help="rolling window in seconds (default: 3600)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text table")
    parser.add_argument("--append-logstream", action="store_true", help="append SWARM_TELEMETRY record to global_vps_logstream.jsonl")
    args = parser.parse_args()

    snap = collect_snapshot(window_sec=args.window_sec)
    if args.append_logstream:
        LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": snap["ts"],
            "source": "swarm_telemetry",
            "event": "SWARM_TELEMETRY",
            "summary": snap["summary"],
            "zram": snap["zram"],
            "host": snap["host"],
        }
        with LOGSTREAM_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    if args.json:
        print(json.dumps(snap, indent=2))
    else:
        print(render_table(snap))
    return 0


if __name__ == "__main__":
    sys.exit(main())
__HBOT_TELEM_PY__

echo "[5/8] Seeding task_backlog.json (preserving existing backlog if present)..."
if [[ ! -f "${INSTALL_DIR}/task_backlog.json" ]]; then
  atomic_write "${INSTALL_DIR}/task_backlog.json" 0644 <<'__HBOT_BACKLOG__'
{
  "schema_version": "1.0.0",
  "generated_at": "2026-12-30T10:55:00Z",
  "pool_config": {
    "max_active_slots": 24,
    "execution_mode": "concurrent_1_to_1",
    "zero_finish_policy": true,
    "idle_poll_interval_sec": 10
  },
  "tasks": [
    {"task_id": "TASK-01-INIT", "slot_id": 1, "assigned_agent": "Alpha", "domain": "Architecture & Core Orchestration", "title": "Audit AGENTS.md and enforce 24-slot zero-finish wrapper invariants", "status": "READY", "priority": 1, "allowed_paths": ["AGENTS.md", "docs/architecture/"], "mempalace_wing": "Alpha", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-02-INIT", "slot_id": 2, "assigned_agent": "Beta", "domain": "Slot Scheduler & Watchdog", "title": "Verify greek_slot_scheduler.py 1:1 slot state transitions and systemd notify heartbeats", "status": "READY", "priority": 1, "allowed_paths": ["scripts/greek_slot_scheduler.py", "systemd/"], "mempalace_wing": "Beta", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-03-INIT", "slot_id": 3, "assigned_agent": "Gamma", "domain": "MemPalace Shared-Brain Sync", "title": "Consolidate individual Greek-letter MemPalace wings into shared-brain topology", "status": "READY", "priority": 1, "allowed_paths": ["mempalace/wings/", "mempalace/shared/"], "mempalace_wing": "Gamma", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-04-INIT", "slot_id": 4, "assigned_agent": "Delta", "domain": "Logstream & Telemetry", "title": "Validate structured JSONL schema and rotation on /var/log/hydrogenbot/logstream.jsonl", "status": "READY", "priority": 1, "allowed_paths": ["logs/", "scripts/logstream_watcher.py"], "mempalace_wing": "Delta", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-05-INIT", "slot_id": 5, "assigned_agent": "Epsilon", "domain": "MCP Bridge & Tooling", "title": "Verify bidirectional GitHub Copilot MCP bridge connectivity and tool schema registration", "status": "READY", "priority": 1, "allowed_paths": ["mcp/copilot_bridge/", "config/mcp.json"], "mempalace_wing": "Epsilon", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-06-INIT", "slot_id": 6, "assigned_agent": "Zeta", "domain": "Cross-Venue Market Ingestion", "title": "Benchmark sub-second WebSocket ingestion latency for Kalshi and Polymarket orderbooks", "status": "READY", "priority": 1, "allowed_paths": ["src/ingestion/kalshi/", "src/ingestion/polymarket/"], "mempalace_wing": "Zeta", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-07-INIT", "slot_id": 7, "assigned_agent": "Eta", "domain": "Local SQLite & State DB", "title": "Run WAL checkpointing, index health checks, and schema validation on local cross-venue DB", "status": "READY", "priority": 1, "allowed_paths": ["data/sqlite/", "src/db/"], "mempalace_wing": "Eta", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-08-INIT", "slot_id": 8, "assigned_agent": "Theta", "domain": "Arbitrage & Spread Engine", "title": "Profile cross-venue spread calculation and fee-adjusted edge thresholds in dry-run mode", "status": "READY", "priority": 1, "allowed_paths": ["src/strategy/arbitrage/", "configs/strategy/"], "mempalace_wing": "Theta", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-09-INIT", "slot_id": 9, "assigned_agent": "Iota", "domain": "Risk & Position Guardrails", "title": "Audit max-exposure limits, circuit breakers, and frozen strategy lock hashes", "status": "READY", "priority": 1, "allowed_paths": ["src/risk/", "hooks/pre-commit"], "mempalace_wing": "Iota", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-10-INIT", "slot_id": 10, "assigned_agent": "Kappa", "domain": "Execution & Order Routing", "title": "Verify idempotent order client-ID generation and retry backoff on venue rate limits", "status": "READY", "priority": 1, "allowed_paths": ["src/execution/", "src/routing/"], "mempalace_wing": "Kappa", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-11-INIT", "slot_id": 11, "assigned_agent": "Lambda", "domain": "Bounty Poller & Tracker", "title": "Run poll_bounties.py delta sync and validate rejection reason codes in dbb.json", "status": "READY", "priority": 1, "allowed_paths": ["bounties/poll_bounties.py", "bounties/dbb.json"], "mempalace_wing": "Lambda", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-12-INIT", "slot_id": 12, "assigned_agent": "Mu", "domain": "Secrets & Bitwarden Discovery", "title": "Audit Bitwarden CLI secret resolution paths ensuring zero raw credential leakage in logs", "status": "READY", "priority": 1, "allowed_paths": ["scripts/secrets/", "config/env.template"], "mempalace_wing": "Mu", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-13-INIT", "slot_id": 13, "assigned_agent": "Nu", "domain": "Rate-Limit & 429 Resilience", "title": "Test exponential backoff (15s-300s) and free-tier model fallback routing under 429 bursts", "status": "READY", "priority": 1, "allowed_paths": ["src/llm/router/", "configs/providers.json"], "mempalace_wing": "Nu", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-14-INIT", "slot_id": 14, "assigned_agent": "Xi", "domain": "Zram & ARM64 Memory Tuning", "title": "Monitor /sys/block/zram0/mm_stat compression ratios and per-slot RSS memory ceilings", "status": "READY", "priority": 1, "allowed_paths": ["scripts/system/zram_guard.py"], "mempalace_wing": "Xi", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-15-INIT", "slot_id": 15, "assigned_agent": "Omicron", "domain": "Git Worktree Isolation", "title": "Verify non-overlapping worktree locks and clean branch hygiene across all 24 agent lanes", "status": "READY", "priority": 1, "allowed_paths": [".git/worktrees/", "scripts/worktree_manager.py"], "mempalace_wing": "Omicron", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-16-INIT", "slot_id": 16, "assigned_agent": "Pi", "domain": "Headless OpenCode Service", "title": "Audit opencode-headless.service linger persistence and disconnected-client session recovery", "status": "READY", "priority": 1, "allowed_paths": ["systemd/opencode-headless.service"], "mempalace_wing": "Pi", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-17-INIT", "slot_id": 17, "assigned_agent": "Rho", "domain": "State Snapshot & Rollback", "title": "Create timestamped .bak snapshots of critical configs, SQLite state, and scheduler metadata", "status": "READY", "priority": 1, "allowed_paths": ["backups/", "scripts/snapshot_rho.py"], "mempalace_wing": "Rho", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-18-INIT", "slot_id": 18, "assigned_agent": "Sigma", "domain": "Unit & Integration Testing", "title": "Execute deterministic test suites for non-overlapping modules and log async test reports", "status": "READY", "priority": 1, "allowed_paths": ["tests/unit/", "tests/integration/"], "mempalace_wing": "Sigma", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-19-INIT", "slot_id": 19, "assigned_agent": "Tau", "domain": "Static Analysis & Linting", "title": "Run ruff/mypy type checks and JSON schema validation across modified repository files", "status": "READY", "priority": 1, "allowed_paths": ["pyproject.toml", "src/"], "mempalace_wing": "Tau", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-20-INIT", "slot_id": 20, "assigned_agent": "Upsilon", "domain": "Dependency & Environment Lock", "title": "Verify Python virtualenvs, local ONNX minilm embeddings, and pinned package hashes", "status": "READY", "priority": 1, "allowed_paths": ["requirements.txt", "models/minilm/"], "mempalace_wing": "Upsilon", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-21-INIT", "slot_id": 21, "assigned_agent": "Phi", "domain": "API & GraphQL Query Hygiene", "title": "Optimize external provider pagination, ETag caching, and payload pruning", "status": "READY", "priority": 1, "allowed_paths": ["src/connectors/", "bounties/queries/"], "mempalace_wing": "Phi", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-22-INIT", "slot_id": 22, "assigned_agent": "Chi", "domain": "Security & Pre-Commit Audit", "title": "Scan staged diffs for prohibited edits to frozen paths and accidental token exposure", "status": "READY", "priority": 1, "allowed_paths": [".githooks/", "scripts/security_audit.py"], "mempalace_wing": "Chi", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-23-INIT", "slot_id": 23, "assigned_agent": "Psi", "domain": "Documentation & Runbooks", "title": "Keep operational runbooks, architecture diagrams, and changelog entries synchronized", "status": "READY", "priority": 1, "allowed_paths": ["docs/", "README.md"], "mempalace_wing": "Psi", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}},
    {"task_id": "TASK-24-INIT", "slot_id": 24, "assigned_agent": "Omega", "domain": "End-to-End Verification & QA", "title": "Perform final cross-lane integration checks, respawn queue audits, and readiness sign-off", "status": "READY", "priority": 1, "allowed_paths": ["qa/", "reports/e2e/"], "mempalace_wing": "Omega", "loop_behavior": {"on_complete": "ROTATE_NEXT_OR_POLL_IDLE", "allow_wrapper_exit": false}}
  ]
}
__HBOT_BACKLOG__
  echo "  [OK] Seeded 24-task starter backlog."
else
  echo "  [SKIP] Existing task_backlog.json preserved."
fi

echo "[6/8] Installing logrotate policy and systemd service/timer units..."
atomic_write "${LOGROTATE_DIR}/hydrogenbot" 0644 <<'__HBOT_LOGROTATE__'
/var/log/hydrogenbot/*.jsonl /var/log/hydrogenbot/*.log {
    daily
    rotate 7
    size 50M
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
__HBOT_LOGROTATE__

atomic_write "${SYSTEMD_DIR}/greek-slot-scheduler.service" 0644 <<'__HBOT_SCHED_UNIT__'
[Unit]
Description=HydrogenBot 24-Active-Slot Scheduler & Zram Watchdog Daemon (v3)
After=network.target local-fs.target
Wants=network-online.target

[Service]
Type=notify
NotifyAccess=main
User=root
Group=root
WorkingDirectory=/opt/hydrogenbot

Environment="HBOT_SLOT_DIR=/run/hydrogenbot/slots"
Environment="HBOT_BACKLOG=/opt/hydrogenbot/task_backlog.json"
Environment="HBOT_LOGSTREAM=/var/log/hydrogenbot/logstream.jsonl"
Environment="HBOT_RESPAWN_QUEUE=/run/hydrogenbot/respawn_queue.json"
Environment="HBOT_RAM_FLOOR_MB=1536"
Environment="HBOT_ZRAM_CEILING_PCT=82.0"
Environment="HBOT_HEARTBEAT_STALE_SEC=90"
Environment="HBOT_TASK_ORPHAN_SEC=300"

RuntimeDirectory=hydrogenbot hydrogenbot/slots
RuntimeDirectoryMode=0755
LogsDirectory=hydrogenbot
LogsDirectoryMode=0755

ExecStart=/usr/bin/python3 /opt/hydrogenbot/greek_slot_scheduler.py watch --interval 15

WatchdogSec=45s
Restart=always
RestartSec=3s
StartLimitIntervalSec=60
StartLimitBurst=10

OOMScoreAdjust=-500
MemoryMax=128M
CPUQuota=15%

[Install]
WantedBy=multi-user.target
__HBOT_SCHED_UNIT__

atomic_write "${SYSTEMD_DIR}/greek-slot-scheduler-audit.service" 0644 <<'__HBOT_AUDIT_SVC__'
[Unit]
Description=HydrogenBot 24-Slot Secondary Failsafe Audit (v3)
After=greek-slot-scheduler.service

[Service]
Type=oneshot
User=root
Group=root
WorkingDirectory=/opt/hydrogenbot
Environment="HBOT_SLOT_DIR=/run/hydrogenbot/slots"
Environment="HBOT_BACKLOG=/opt/hydrogenbot/task_backlog.json"
Environment="HBOT_LOGSTREAM=/var/log/hydrogenbot/logstream.jsonl"
Environment="HBOT_RESPAWN_QUEUE=/run/hydrogenbot/respawn_queue.json"
ExecStart=/usr/bin/python3 /opt/hydrogenbot/greek_slot_scheduler.py status
SuccessExitStatus=0 1
__HBOT_AUDIT_SVC__

atomic_write "${SYSTEMD_DIR}/greek-slot-scheduler-audit.timer" 0644 <<'__HBOT_AUDIT_TMR__'
[Unit]
Description=Run HydrogenBot 24-Slot Failsafe Audit Every 30 Seconds

[Timer]
OnBootSec=15s
OnUnitActiveSec=30s
AccuracySec=2s
Unit=greek-slot-scheduler-audit.service

[Install]
WantedBy=timers.target
__HBOT_AUDIT_TMR__

atomic_write "${SYSTEMD_DIR}/hbot-backlog-watcher.service" 0644 <<'__HBOT_WATCHER_UNIT__'
[Unit]
Description=HydrogenBot Autonomous Backlog Refill Watcher
After=network-online.target greek-slot-scheduler.service opencode-headless.service
Wants=greek-slot-scheduler.service
StartLimitIntervalSec=300
StartLimitBurst=6

[Service]
Type=simple
User=root
Group=root
EnvironmentFile=-/etc/hydrogenbot/hydrogenbot.env
Environment="HBOT_SCHEDULER_DIR=/opt/hydrogenbot"
Environment="HBOT_GLOBAL_LOGSTREAM=/var/log/hydrogenbot/logstream.jsonl"
Environment="HBOT_SCHEDULER_SCRIPT=/opt/hydrogenbot/greek_slot_scheduler.py"
Environment="HBOT_TASK_BACKLOG=/opt/hydrogenbot/task_backlog.json"
Environment="OPENCODE_SERVER_URL=http://127.0.0.1:4096"
Environment="HBOT_REFILL_COOLDOWN_SEC=45"
WorkingDirectory=/opt/hydrogenbot
ExecStart=/usr/bin/python3 /opt/hydrogenbot/backlog_refill_watcher.py
Restart=always
RestartSec=3
MemoryHigh=256M
MemoryMax=512M

[Install]
WantedBy=multi-user.target
__HBOT_WATCHER_UNIT__

echo "[7/8] Validating Python syntax and backlog JSON..."
python3 -m py_compile   "${INSTALL_DIR}/greek_slot_scheduler.py"   "${INSTALL_DIR}/agent_worker_loop.py"   "${INSTALL_DIR}/backlog_refill_watcher.py"   "${INSTALL_DIR}/swarm_telemetry.py"

python3 - "${INSTALL_DIR}/task_backlog.json" <<'__HBOT_JCHK__'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
tasks = d.get("tasks", [])
assert len(tasks) >= 24, f"Expected >=24 tasks, got {len(tasks)}"
print(f"  [OK] task_backlog.json valid ({len(tasks)} tasks).")
__HBOT_JCHK__

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[8/8] Dry-run verification complete (telemetry smoke check)..."
  HBOT_SCHEDULER_DIR="$INSTALL_DIR" HBOT_TASK_BACKLOG="${INSTALL_DIR}/task_backlog.json"     HBOT_GLOBAL_LOGSTREAM="${LOG_DIR}/logstream.jsonl"     python3 "${INSTALL_DIR}/swarm_telemetry.py"
  trap - ERR
  rm -rf "$STAGE_ROOT"
  echo "[DRY-RUN OK] Consolidated v4 installer validated cleanly."
  exit 0
fi

echo "[8/8] Applying sysctl, reloading systemd, enabling services, and verifying..."
sysctl --system >/dev/null
systemctl daemon-reload
systemctl enable --now zram-swap.service
systemctl enable --now greek-slot-scheduler.service greek-slot-scheduler-audit.timer
systemctl enable --now hbot-backlog-watcher.service

swapon --show
systemctl is-active --quiet greek-slot-scheduler.service && echo "  [OK] greek-slot-scheduler.service active"
systemctl is-active --quiet greek-slot-scheduler-audit.timer && echo "  [OK] greek-slot-scheduler-audit.timer active"
systemctl is-active --quiet hbot-backlog-watcher.service && echo "  [OK] hbot-backlog-watcher.service active"
python3 "${INSTALL_DIR}/greek_slot_scheduler.py" status | head -n 20 || true
HBOT_SCHEDULER_DIR="$INSTALL_DIR" HBOT_TASK_BACKLOG="${INSTALL_DIR}/task_backlog.json"   HBOT_GLOBAL_LOGSTREAM="${LOG_DIR}/logstream.jsonl"   python3 "${INSTALL_DIR}/swarm_telemetry.py"

trap - ERR
echo "[DONE] HydrogenBot 24-Slot v4 master stack deployed. Backups at ${BACKUP_DIR}."

```

---


## Appendix H — Base 24-Slot Swarm Installer Reference (`install_24slot_swarm.sh`)

```bash

#!/usr/bin/env bash
# install_24slot_swarm.sh
# One-shot, atomic installer & verifier for the HydrogenBot 24-slot Greek swarm:
#   - /etc/systemd/system/zram-swap.service (4GB LZ4 compressed RAM swap)
#   - /etc/sysctl.d/99-hbot-zram.conf
#   - /etc/systemd/system/opencode-headless.service.d/20-24slot-swarm.conf
#   - <SCHED_DIR>/greek_slot_scheduler.py + /etc/systemd/system/greek-slot-scheduler.service
#   - <SCHED_DIR>/backlog_refill_watcher.py + /etc/systemd/system/hbot-backlog-watcher.service
#   - <SCHED_DIR>/swarm_telemetry.py
#   - <SCHED_DIR>/task_backlog.json (seeded only if missing or <24 READY tasks)
#
# Supports --dry-run to stage & validate everything in a temp dir without touching /etc.
# Automatically rolls back modified/created files on any failure.
set -euo pipefail

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

SCHED_DIR="${HBOT_SCHEDULER_DIR:-/home/ubuntu/hydrogenbot/scheduler}"
RUN_USER="${HBOT_USER:-ubuntu}"
RUN_GROUP="${HBOT_GROUP:-ubuntu}"
TS="$(date +%s)"
BACKUP_DIR="/var/backups/hbot-24slot-${TS}"

if [[ "$DRY_RUN" -eq 1 ]]; then
  STAGE_ROOT="$(mktemp -d /tmp/hbot-24slot-dryrun.XXXXXX)"
  SCHED_DIR="${STAGE_ROOT}/scheduler"
  ETC_DIR="${STAGE_ROOT}/etc"
  BACKUP_DIR="${STAGE_ROOT}/backup"
  echo "[DRY-RUN] Staging into ${STAGE_ROOT} (no system units modified)."
else
  if [[ "$EUID" -ne 0 ]]; then
    echo "ERROR: Run with sudo (or pass --dry-run to validate locally)." >&2
    exit 1
  fi
  ETC_DIR="/etc"
fi

declare -a CREATED_FILES=()
declare -A BACKED_UP_FILES=()

rollback() {
  local rc=$?
  trap - ERR
  echo "[ROLLBACK] Failure detected (rc=${rc}). Restoring previous state..." >&2
  for f in "${!BACKED_UP_FILES[@]}"; do
    cp -a "${BACKED_UP_FILES[$f]}" "$f" || true
  done
  for f in "${CREATED_FILES[@]}"; do
    rm -f "$f" || true
  done
  if [[ "$DRY_RUN" -eq 0 ]]; then
    systemctl daemon-reload || true
  fi
  echo "[ROLLBACK] Complete. Backup retained at ${BACKUP_DIR}." >&2
  exit "$rc"
}
trap rollback ERR

mkdir -p "$BACKUP_DIR" "$SCHED_DIR"   "${ETC_DIR}/systemd/system/opencode-headless.service.d"   "${ETC_DIR}/sysctl.d"

atomic_write() {
  local target="$1"
  local mode="$2"
  local tmp
  mkdir -p "$(dirname "$target")"
  if [[ -f "$target" ]]; then
    local bak="${BACKUP_DIR}${target}"
    mkdir -p "$(dirname "$bak")"
    cp -a "$target" "$bak"
    BACKED_UP_FILES["$target"]="$bak"
  else
    CREATED_FILES+=("$target")
  fi
  tmp="$(mktemp "$(dirname "$target")/.$(basename "$target").XXXXXX")"
  cat > "$tmp"
  chmod "$mode" "$tmp"
  mv -f "$tmp" "$target"
}

echo "[1/6] Writing zram-swap.service, sysctl tuning, and opencode-headless drop-in..."
atomic_write "${ETC_DIR}/systemd/system/zram-swap.service" 0644 <<'__HBOT_ZRAM_UNIT__'
[Unit]
Description=Configure 4GB LZ4 ZRAM Compressed Swap Device for 24-Slot OpenCode Swarm
DefaultDependencies=no
After=local-fs.target
Before=swap.target opencode-headless.service greek-slot-scheduler.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'modprobe zram && zramctl /dev/zram0 --algorithm lz4 --size 4G && mkswap /dev/zram0 && swapon --priority 100 /dev/zram0'
ExecStop=/bin/sh -c 'swapoff /dev/zram0 && zramctl --reset /dev/zram0'

[Install]
WantedBy=swap.target multi-user.target
__HBOT_ZRAM_UNIT__

atomic_write "${ETC_DIR}/sysctl.d/99-hbot-zram.conf" 0644 <<'__HBOT_SYSCTL__'
vm.swappiness=60
vm.page-cluster=0
vm.vfs_cache_pressure=50
__HBOT_SYSCTL__

atomic_write "${ETC_DIR}/systemd/system/opencode-headless.service.d/20-24slot-swarm.conf" 0644 <<'__HBOT_OC_DROPIN__'
[Service]
TasksMax=512
LimitNOFILE=65535
MemoryHigh=16G
MemoryMax=18G
CPUAccounting=true
MemoryAccounting=true
Environment="NODE_OPTIONS=--max-old-space-size=6144"
Environment="OMP_NUM_THREADS=1"
Environment="OPENBLAS_NUM_THREADS=1"
Environment="ORT_INTRA_OP_NUM_THREADS=1"
__HBOT_OC_DROPIN__

echo "[2/6] Writing scheduler, backlog watcher, and telemetry collector..."
atomic_write "${SCHED_DIR}/greek_slot_scheduler.py" 0755 <<'__HBOT_SCHED_PY__'
#!/usr/bin/env python3
"""
greek_slot_scheduler.py
24-Slot Continuous Parallel Scheduler for HydrogenBot Orchestrator.
Tuned for ARM64 (4 vCPU / 23 GB RAM + zram) running on a single shared
opencode-headless.service instance with zero-idle deliverable chaining.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

GREEK_AGENTS: List[str] = [
    "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
    "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
    "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma",
    "Tau", "Upsilon", "Phi", "Chi", "Psi", "Omega",
]

MAX_ACTIVE_SLOTS = 24
MAX_LOCAL_EXEC_CONCURRENCY = 2
WAVE_SIZE = 4
WAVE_INTERVAL_SEC = 1.5
POLL_INTERVAL_SEC = 0.25
HEARTBEAT_STALE_SEC = 180.0
DEFAULT_BACKOFF_MIN_SEC = 15.0
DEFAULT_BACKOFF_MAX_SEC = 300.0

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
STATE_FILE = Path(os.environ.get("HBOT_SCHEDULER_STATE", BASE_DIR / "scheduler_state.json"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
LOCK_FILE = Path(os.environ.get("HBOT_SCHEDULER_LOCK", "/tmp/greek_slot_scheduler.lock"))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096")
DISPATCH_CMD_TEMPLATE = os.environ.get("HBOT_DISPATCH_CMD", "")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [greek-scheduler] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("greek_slot_scheduler")


@dataclass
class SlotRecord:
    slot_id: int
    agent: str
    status: str = "IDLE"  # IDLE | RUNNING | BACKOFF
    session_id: Optional[str] = None
    current_task_id: Optional[str] = None
    locked_paths: List[str] = field(default_factory=list)
    last_heartbeat_ts: float = 0.0
    started_ts: float = 0.0
    backoff_until_ts: float = 0.0
    backoff_sec: float = DEFAULT_BACKOFF_MIN_SEC
    tasks_completed: int = 0
    local_exec_held: bool = False


@dataclass
class TaskItem:
    task_id: str
    title: str
    prompt: str
    priority: int = 50
    preferred_agent: Optional[str] = None
    target_paths: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    status: str = "READY"  # READY | IN_PROGRESS | DONE | FAILED
    assigned_agent: Optional[str] = None
    created_ts: float = field(default_factory=time.time)
    updated_ts: float = field(default_factory=time.time)
    attempts: int = 0


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        log.error("Failed reading %s: %s", path, exc)
        return default


def emit_logstream(event: str, agent: Optional[str] = None, **fields: Any) -> None:
    record = {
        "ts": time.time(),
        "source": "greek_slot_scheduler",
        "event": event,
        "agent": agent,
        **fields,
    }
    try:
        LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOGSTREAM_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Logstream append failed: %s", exc)


@contextlib.contextmanager
def scheduler_lock():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def normalize_path(p: str) -> str:
    return os.path.normpath(p.strip())


def paths_overlap(paths_a: List[str], paths_b: List[str]) -> bool:
    norm_a = [normalize_path(p) for p in paths_a if p.strip()]
    norm_b = [normalize_path(p) for p in paths_b if p.strip()]
    for a in norm_a:
        for b in norm_b:
            if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
                return True
    return False


class GreekSlotScheduler:
    def __init__(self) -> None:
        self.slots: Dict[str, SlotRecord] = {}
        self.tasks: List[TaskItem] = []
        self.backlog_alert_ts: float = 0.0
        self.running: bool = True

    def load(self) -> None:
        raw_state = read_json(STATE_FILE, {})
        raw_slots = raw_state.get("slots", {})
        self.slots = {}
        for idx, agent in enumerate(GREEK_AGENTS[:MAX_ACTIVE_SLOTS]):
            if agent in raw_slots:
                data = raw_slots[agent]
                self.slots[agent] = SlotRecord(
                    slot_id=idx,
                    agent=agent,
                    status=data.get("status", "IDLE"),
                    session_id=data.get("session_id"),
                    current_task_id=data.get("current_task_id"),
                    locked_paths=list(data.get("locked_paths", [])),
                    last_heartbeat_ts=float(data.get("last_heartbeat_ts", 0.0)),
                    started_ts=float(data.get("started_ts", 0.0)),
                    backoff_until_ts=float(data.get("backoff_until_ts", 0.0)),
                    backoff_sec=float(data.get("backoff_sec", DEFAULT_BACKOFF_MIN_SEC)),
                    tasks_completed=int(data.get("tasks_completed", 0)),
                    local_exec_held=bool(data.get("local_exec_held", False)),
                )
            else:
                self.slots[agent] = SlotRecord(slot_id=idx, agent=agent)

        raw_tasks = read_json(BACKLOG_FILE, {"tasks": []})
        task_list = raw_tasks["tasks"] if isinstance(raw_tasks, dict) else raw_tasks
        self.tasks = []
        for item in task_list:
            self.tasks.append(
                TaskItem(
                    task_id=str(item["task_id"]),
                    title=str(item.get("title", item["task_id"])),
                    prompt=str(item.get("prompt", "")),
                    priority=int(item.get("priority", 50)),
                    preferred_agent=item.get("preferred_agent"),
                    target_paths=list(item.get("target_paths", [])),
                    depends_on=list(item.get("depends_on", [])),
                    status=str(item.get("status", "READY")),
                    assigned_agent=item.get("assigned_agent"),
                    created_ts=float(item.get("created_ts", time.time())),
                    updated_ts=float(item.get("updated_ts", time.time())),
                    attempts=int(item.get("attempts", 0)),
                )
            )

    def save(self) -> None:
        active_count = sum(1 for s in self.slots.values() if s.status == "RUNNING")
        local_exec_count = sum(1 for s in self.slots.values() if s.local_exec_held)
        state_payload = {
            "updated_ts": time.time(),
            "max_active_slots": MAX_ACTIVE_SLOTS,
            "active_running_slots": active_count,
            "local_exec_in_use": local_exec_count,
            "max_local_exec_concurrency": MAX_LOCAL_EXEC_CONCURRENCY,
            "slots": {agent: asdict(rec) for agent, rec in self.slots.items()},
        }
        atomic_write_json(STATE_FILE, state_payload)
        atomic_write_json(BACKLOG_FILE, {"tasks": [asdict(t) for t in self.tasks]})

    def active_locked_paths(self, exclude_agent: Optional[str] = None) -> List[str]:
        locked: List[str] = []
        for agent, slot in self.slots.items():
            if agent == exclude_agent:
                continue
            if slot.status == "RUNNING":
                locked.extend(slot.locked_paths)
        return locked

    def completed_task_ids(self) -> Set[str]:
        return {t.task_id for t in self.tasks if t.status == "DONE"}

    def select_next_task(self, agent: str) -> Optional[TaskItem]:
        done_ids = self.completed_task_ids()
        busy_paths = self.active_locked_paths(exclude_agent=agent)
        candidates: List[TaskItem] = []

        for task in self.tasks:
            if task.status != "READY":
                continue
            if any(dep not in done_ids for dep in task.depends_on):
                continue
            if task.preferred_agent and task.preferred_agent != agent:
                continue
            if paths_overlap(task.target_paths, busy_paths):
                continue
            candidates.append(task)

        if not candidates:
            for task in self.tasks:
                if task.status != "READY":
                    continue
                if any(dep not in done_ids for dep in task.depends_on):
                    continue
                if paths_overlap(task.target_paths, busy_paths):
                    continue
                candidates.append(task)

        if not candidates:
            return None

        candidates.sort(
            key=lambda t: (
                0 if t.preferred_agent == agent else 1,
                t.priority,
                t.created_ts,
            )
        )
        return candidates[0]

    def dispatch_to_opencode(self, slot: SlotRecord, task: TaskItem) -> None:
        now = time.time()
        slot.status = "RUNNING"
        slot.current_task_id = task.task_id
        slot.locked_paths = list(task.target_paths)
        slot.started_ts = now
        slot.last_heartbeat_ts = now
        slot.backoff_sec = DEFAULT_BACKOFF_MIN_SEC

        task.status = "IN_PROGRESS"
        task.assigned_agent = slot.agent
        task.attempts += 1
        task.updated_ts = now

        full_prompt = (
            f"[AGENT: {slot.agent} | SLOT: {slot.slot_id + 1}/{MAX_ACTIVE_SLOTS} | TASK: {task.task_id}]\n"
            f"TITLE: {task.title}\n"
            f"LOCKED_PATHS: {json.dumps(task.target_paths)}\n"
            f"DIRECTIVE:\n{task.prompt}\n\n"
            f"MANDATORY COMPLETION HOOK: Immediately upon completing this deliverable and logging to "
            f"MemPalace + global logstream, execute `python3 {Path(__file__).resolve()} complete "
            f"--agent {slot.agent} --task-id {task.task_id}` so your warm session immediately chains "
            f"into the next queued task without stopping."
        )

        if DISPATCH_CMD_TEMPLATE:
            cmd = DISPATCH_CMD_TEMPLATE.format(
                agent=slot.agent,
                session_id=slot.session_id or f"hbot-{slot.agent.lower()}",
                task_id=task.task_id,
                server_url=OPENCODE_URL,
            )
            subprocess.Popen(
                cmd,
                shell=True,
                env={**os.environ, "HBOT_AGENT_NAME": slot.agent, "HBOT_TASK_PROMPT": full_prompt},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            session_name = slot.session_id or f"hbot-{slot.agent.lower()}"
            slot.session_id = session_name
            subprocess.Popen(
                [
                    "opencode",
                    "run",
                    "--attach",
                    OPENCODE_URL,
                    "--session",
                    session_name,
                    full_prompt,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        emit_logstream(
            "SLOT_DISPATCH",
            agent=slot.agent,
            slot_id=slot.slot_id,
            task_id=task.task_id,
            locked_paths=task.target_paths,
        )
        log.info("Dispatched task %s -> %s (slot %d)", task.task_id, slot.agent, slot.slot_id)

    def complete_and_chain(self, agent: str, task_id: Optional[str] = None) -> None:
        slot = self.slots[agent]
        finished_id = task_id or slot.current_task_id
        for task in self.tasks:
            if task.task_id == finished_id:
                task.status = "DONE"
                task.updated_ts = time.time()
                break

        slot.tasks_completed += 1
        slot.current_task_id = None
        slot.locked_paths = []
        slot.local_exec_held = False
        slot.status = "IDLE"

        emit_logstream(
            "DELIVERABLE_COMPLETE",
            agent=agent,
            task_id=finished_id,
            tasks_completed=slot.tasks_completed,
        )

        next_task = self.select_next_task(agent)
        if next_task is not None:
            emit_logstream("SLOT_CONTINUE", agent=agent, next_task_id=next_task.task_id)
            self.dispatch_to_opencode(slot, next_task)
        else:
            emit_logstream("SLOT_WAITING_FOR_BACKLOG", agent=agent)

    def mark_rate_limited(self, agent: str, retry_after: Optional[float] = None) -> None:
        slot = self.slots[agent]
        now = time.time()
        delay = retry_after if retry_after is not None else slot.backoff_sec
        jitter = random.uniform(0.5, 2.5)
        slot.status = "BACKOFF"
        slot.backoff_until_ts = now + delay + jitter
        slot.backoff_sec = min(slot.backoff_sec * 2.0, DEFAULT_BACKOFF_MAX_SEC)
        slot.local_exec_held = False

        if slot.current_task_id:
            for task in self.tasks:
                if task.task_id == slot.current_task_id and task.status == "IN_PROGRESS":
                    task.status = "READY"
                    task.assigned_agent = None
                    task.updated_ts = now
                    break
        slot.current_task_id = None
        slot.locked_paths = []

        emit_logstream(
            "SLOT_429_BACKOFF",
            agent=agent,
            backoff_until_ts=slot.backoff_until_ts,
            next_backoff_sec=slot.backoff_sec,
        )

    def acquire_local_exec(self, agent: str) -> bool:
        slot = self.slots[agent]
        if slot.local_exec_held:
            return True
        in_use = sum(1 for s in self.slots.values() if s.local_exec_held)
        if in_use >= MAX_LOCAL_EXEC_CONCURRENCY:
            return False
        slot.local_exec_held = True
        emit_logstream("LOCAL_EXEC_ACQUIRED", agent=agent, in_use=in_use + 1)
        return True

    def release_local_exec(self, agent: str) -> None:
        slot = self.slots[agent]
        if slot.local_exec_held:
            slot.local_exec_held = False
            emit_logstream("LOCAL_EXEC_RELEASED", agent=agent)

    def tick(self, max_launches: int = MAX_ACTIVE_SLOTS) -> int:
        now = time.time()
        launched = 0

        for slot in self.slots.values():
            if slot.status == "BACKOFF" and now >= slot.backoff_until_ts:
                slot.status = "IDLE"
                emit_logstream("SLOT_BACKOFF_RECOVERED", agent=slot.agent)

            if (
                slot.status == "RUNNING"
                and slot.last_heartbeat_ts > 0
                and (now - slot.last_heartbeat_ts) > HEARTBEAT_STALE_SEC
            ):
                log.warning("Stale heartbeat on %s; re-queuing task %s", slot.agent, slot.current_task_id)
                if slot.current_task_id:
                    for task in self.tasks:
                        if task.task_id == slot.current_task_id and task.status == "IN_PROGRESS":
                            task.status = "READY"
                            task.assigned_agent = None
                            task.updated_ts = now
                slot.status = "IDLE"
                slot.current_task_id = None
                slot.locked_paths = []
                slot.local_exec_held = False
                emit_logstream("SLOT_STALE_RECOVERED", agent=slot.agent)

        idle_slots = sorted(
            [s for s in self.slots.values() if s.status == "IDLE"],
            key=lambda s: (s.tasks_completed, s.slot_id),
        )

        for slot in idle_slots:
            if launched >= max_launches:
                break
            next_task = self.select_next_task(slot.agent)
            if next_task is None:
                continue
            self.dispatch_to_opencode(slot, next_task)
            launched += 1

        ready_depth = sum(1 for t in self.tasks if t.status == "READY")
        if ready_depth < MAX_ACTIVE_SLOTS and (now - self.backlog_alert_ts) > 15.0:
            self.backlog_alert_ts = now
            emit_logstream(
                "BACKLOG_REFILL_NEEDED",
                ready_tasks=ready_depth,
                target_depth=MAX_ACTIVE_SLOTS,
            )

        return launched

    def run_daemon(self) -> None:
        def _stop(_signum: int, _frame: Any) -> None:
            self.running = False

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        log.info(
            "Starting 24-slot staggered wave bootstrap (%d waves x %d agents)...",
            MAX_ACTIVE_SLOTS // WAVE_SIZE,
            WAVE_SIZE,
        )
        for wave in range(0, MAX_ACTIVE_SLOTS, WAVE_SIZE):
            if not self.running:
                break
            with scheduler_lock():
                self.load()
                self.tick(max_launches=WAVE_SIZE)
                self.save()
            log.info("Wave %d/%d dispatched", (wave // WAVE_SIZE) + 1, MAX_ACTIVE_SLOTS // WAVE_SIZE)
            time.sleep(WAVE_INTERVAL_SEC)

        while self.running:
            try:
                with scheduler_lock():
                    self.load()
                    self.tick(max_launches=MAX_ACTIVE_SLOTS)
                    self.save()
            except Exception as exc:
                log.exception("Scheduler tick error: %s", exc)
            time.sleep(POLL_INTERVAL_SEC)


def main() -> int:
    parser = argparse.ArgumentParser(description="24-Slot Greek Agent Continuous Scheduler")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("daemon", help="Run continuous 24-slot scheduler daemon")

    p_done = sub.add_parser("complete", help="Mark deliverable complete and immediately chain next task")
    p_done.add_argument("--agent", required=True, choices=GREEK_AGENTS)
    p_done.add_argument("--task-id", default=None)

    p_hb = sub.add_parser("heartbeat", help="Update slot heartbeat timestamp")
    p_hb.add_argument("--agent", required=True, choices=GREEK_AGENTS)

    p_429 = sub.add_parser("backoff", help="Isolate slot on HTTP 429 rate limit")
    p_429.add_argument("--agent", required=True, choices=GREEK_AGENTS)
    p_429.add_argument("--retry-after", type=float, default=None)

    p_exec = sub.add_parser("local-exec", help="Acquire or release 2-slot ARM64 CPU semaphore")
    p_exec.add_argument("action", choices=["acquire", "release"])
    p_exec.add_argument("--agent", required=True, choices=GREEK_AGENTS)

    p_add = sub.add_parser("enqueue", help="Add a task to the shared backlog")
    p_add.add_argument("--task-id", required=True)
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--prompt", required=True)
    p_add.add_argument("--priority", type=int, default=50)
    p_add.add_argument("--preferred-agent", default=None)
    p_add.add_argument("--paths", nargs="*", default=[])

    sub.add_parser("status", help="Print JSON summary of all 24 slots")

    args = parser.parse_args()
    sched = GreekSlotScheduler()

    if args.cmd == "daemon":
        sched.run_daemon()
        return 0

    with scheduler_lock():
        sched.load()
        if args.cmd == "complete":
            sched.complete_and_chain(args.agent, args.task_id)
        elif args.cmd == "heartbeat":
            sched.slots[args.agent].last_heartbeat_ts = time.time()
        elif args.cmd == "backoff":
            sched.mark_rate_limited(args.agent, args.retry_after)
        elif args.cmd == "local-exec":
            if args.action == "acquire":
                ok = sched.acquire_local_exec(args.agent)
                sched.save()
                return 0 if ok else 2
            sched.release_local_exec(args.agent)
        elif args.cmd == "enqueue":
            sched.tasks.append(
                TaskItem(
                    task_id=args.task_id,
                    title=args.title,
                    prompt=args.prompt,
                    priority=args.priority,
                    preferred_agent=args.preferred_agent,
                    target_paths=args.paths,
                )
            )
            sched.tick(max_launches=MAX_ACTIVE_SLOTS)
        elif args.cmd == "status":
            running = [s.agent for s in sched.slots.values() if s.status == "RUNNING"]
            print(json.dumps({"running_count": len(running), "running_agents": running}, indent=2))
        sched.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
__HBOT_SCHED_PY__

atomic_write "${SCHED_DIR}/backlog_refill_watcher.py" 0755 <<'__HBOT_WATCHER_PY__'
#!/usr/bin/env python3
"""
backlog_refill_watcher.py
Tails global_vps_logstream.jsonl for BACKLOG_REFILL_NEEDED events and
automatically triggers HydrogenBot Orchestrator (with cooldown & deduplication)
to decompose and enqueue new non-overlapping tasks for the 24 Greek slots.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
SCHEDULER_SCRIPT = Path(os.environ.get("HBOT_SCHEDULER_SCRIPT", BASE_DIR / "greek_slot_scheduler.py"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:4096")
ORCHESTRATOR_SESSION = os.environ.get("HBOT_ORCHESTRATOR_SESSION", "hbot-orchestrator")
REFILL_COOLDOWN_SEC = float(os.environ.get("HBOT_REFILL_COOLDOWN_SEC", "45.0"))
POLL_SEC = 1.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [backlog-watcher] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("backlog_refill_watcher")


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
    subprocess.Popen(
        [
            "opencode",
            "run",
            "--attach",
            OPENCODE_URL,
            "--session",
            ORCHESTRATOR_SESSION,
            prompt,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    log.info("Triggered orchestrator backlog refill (ready=%d/%d, deficit=%d)", ready_tasks, target_depth, deficit)


def watch() -> None:
    LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOGSTREAM_FILE.touch(exist_ok=True)
    last_trigger_ts = 0.0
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
                        if evt.get("event") == "BACKLOG_REFILL_NEEDED":
                            now = time.time()
                            if (now - last_trigger_ts) >= REFILL_COOLDOWN_SEC:
                                last_trigger_ts = now
                                trigger_orchestrator_refill(
                                    int(evt.get("ready_tasks", 0)),
                                    int(evt.get("target_depth", 24)),
                                )
                    offset = f.tell()
        except Exception as exc:
            log.warning("Watcher loop error: %s", exc)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    watch()
__HBOT_WATCHER_PY__

atomic_write "${SCHED_DIR}/swarm_telemetry.py" 0755 <<'__HBOT_TELEM_PY__'
#!/usr/bin/env python3
"""
swarm_telemetry.py
MemPalace wing health & 24-slot HydrogenBot swarm telemetry collector.

Aggregates into a single status view (table, --json, or --append-logstream):
- Per-slot completion counts, status, locked paths, and completion rate (tasks/hr)
- HTTP 429 backoff counts & stale-heartbeat recoveries from global_vps_logstream.jsonl
- /dev/zram0 compression ratio and memory savings (from /sys/block/zram0/mm_stat)
- Host RAM / load headroom (/proc/meminfo, /proc/loadavg)
- Optional read-only canonical MemPalace logstream event count check
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
STATE_FILE = Path(os.environ.get("HBOT_SCHEDULER_STATE", BASE_DIR / "scheduler_state.json"))
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
LOGSTREAM_FILE = Path(os.environ.get("HBOT_GLOBAL_LOGSTREAM", BASE_DIR / "global_vps_logstream.jsonl"))
MEMPALACE_DB = Path(os.environ.get("MEMPALACE_LOGSTREAM_DB", "/var/lib/superbot/mempalace/logstream.sqlite3"))
ZRAM_MM_STAT = Path("/sys/block/zram0/mm_stat")


def read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def read_zram_stats(stat_path: Path = ZRAM_MM_STAT) -> Dict[str, Any]:
    if not stat_path.is_file():
        return {"available": False, "reason": "zram0_mm_stat_absent"}
    try:
        parts = stat_path.read_text(encoding="utf-8").strip().split()
        if len(parts) < 3:
            return {"available": False, "reason": "malformed_mm_stat"}
        orig_bytes = int(parts[0])
        compr_bytes = int(parts[1])
        mem_used_bytes = int(parts[2])
        ratio = round(orig_bytes / mem_used_bytes, 2) if mem_used_bytes > 0 else None
        return {
            "available": True,
            "orig_mb": round(orig_bytes / (1024 * 1024), 2),
            "compr_mb": round(compr_bytes / (1024 * 1024), 2),
            "mem_used_mb": round(mem_used_bytes / (1024 * 1024), 2),
            "compression_ratio": ratio,
            "saved_mb": round((orig_bytes - mem_used_bytes) / (1024 * 1024), 2),
        }
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": str(exc)}


def read_host_health() -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        vals: Dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                toks = v.strip().split()
                if toks and toks[0].isdigit():
                    vals[k.strip()] = int(toks[0])
        total_kb = vals.get("MemTotal", 0)
        avail_kb = vals.get("MemAvailable", 0)
        if total_kb > 0:
            info["ram_total_gb"] = round(total_kb / (1024 * 1024), 2)
            info["ram_avail_gb"] = round(avail_kb / (1024 * 1024), 2)
            info["ram_used_pct"] = round(((total_kb - avail_kb) / total_kb) * 100.0, 1)
    loadavg = Path("/proc/loadavg")
    if loadavg.is_file():
        toks = loadavg.read_text(encoding="utf-8").strip().split()
        if len(toks) >= 3:
            info["load_1m"] = float(toks[0])
            info["load_5m"] = float(toks[1])
            info["load_15m"] = float(toks[2])
    return info


def scan_logstream(log_path: Path, window_sec: float = 3600.0) -> Dict[str, Any]:
    now = time.time()
    cutoff = now - window_sec
    event_counts: collections.Counter[str] = collections.Counter()
    backoffs_by_agent: collections.Counter[str] = collections.Counter()
    completions_by_agent: collections.Counter[str] = collections.Counter()
    recent_lines = 0
    bad_lines = 0

    if not log_path.is_file():
        return {
            "available": False,
            "window_sec": window_sec,
            "events": {},
            "backoffs_by_agent": {},
            "completions_by_agent": {},
            "bad_lines": 0,
        }

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad_lines += 1
                continue
            ts = float(rec.get("ts") or 0.0)
            if ts and ts < cutoff:
                continue
            recent_lines += 1
            ev = str(rec.get("event") or "UNKNOWN")
            agent = str(rec.get("agent") or "unknown")
            event_counts[ev] += 1
            if ev == "SLOT_429_BACKOFF":
                backoffs_by_agent[agent] += 1
            elif ev == "DELIVERABLE_COMPLETE":
                completions_by_agent[agent] += 1

    return {
        "available": True,
        "window_sec": window_sec,
        "recent_events": recent_lines,
        "bad_lines": bad_lines,
        "events": dict(event_counts),
        "backoffs_by_agent": dict(backoffs_by_agent),
        "completions_by_agent": dict(completions_by_agent),
    }


def read_mempalace_health(db_path: Path = MEMPALACE_DB) -> Dict[str, Any]:
    if not db_path.is_file():
        return {"available": False, "db_path": str(db_path), "reason": "db_absent"}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            cur = conn.cursor()
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            counts: Dict[str, int] = {}
            for t in tables:
                if t.isidentifier():
                    counts[t] = int(cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            return {"available": True, "db_path": str(db_path), "table_counts": counts}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"available": False, "db_path": str(db_path), "reason": str(exc)}


def collect_snapshot(window_sec: float = 3600.0) -> Dict[str, Any]:
    state = read_json(STATE_FILE, {})
    backlog = read_json(BACKLOG_FILE, {"tasks": []})
    tasks = backlog.get("tasks", []) if isinstance(backlog, dict) else backlog
    backlog_counts = collections.Counter(str(t.get("status", "UNKNOWN")) for t in tasks)
    ls_stats = scan_logstream(LOGSTREAM_FILE, window_sec=window_sec)
    hours = max(window_sec / 3600.0, 1e-6)

    slots_out: List[Dict[str, Any]] = []
    raw_slots = state.get("slots", {})
    status_counts: collections.Counter[str] = collections.Counter()
    now = time.time()

    for agent, rec in sorted(raw_slots.items(), key=lambda kv: int(kv[1].get("slot_id", 99))):
        st = str(rec.get("status", "IDLE"))
        status_counts[st] += 1
        hb_ts = float(rec.get("last_heartbeat_ts") or 0.0)
        hb_age = round(now - hb_ts, 1) if hb_ts > 0 else None
        recent_done = int(ls_stats["completions_by_agent"].get(agent, 0))
        recent_429 = int(ls_stats["backoffs_by_agent"].get(agent, 0))
        slots_out.append({
            "slot_id": int(rec.get("slot_id", 0)),
            "agent": agent,
            "status": st,
            "task_id": rec.get("current_task_id"),
            "locked_paths": rec.get("locked_paths", []),
            "local_exec_held": bool(rec.get("local_exec_held", False)),
            "hb_age_sec": hb_age,
            "tasks_completed_total": int(rec.get("tasks_completed", 0)),
            "tasks_per_hr_window": round(recent_done / hours, 2),
            "backoffs_429_window": recent_429,
        })

    return {
        "ts": now,
        "window_sec": window_sec,
        "summary": {
            "running": status_counts["RUNNING"],
            "idle": status_counts["IDLE"],
            "backoff": status_counts["BACKOFF"],
            "total_slots": len(slots_out),
            "local_exec_in_use": int(state.get("local_exec_in_use", 0)),
            "backlog_ready": backlog_counts["READY"],
            "backlog_in_progress": backlog_counts["IN_PROGRESS"],
            "backlog_done": backlog_counts["DONE"],
            "backlog_failed": backlog_counts["FAILED"],
            "total_429_backoffs_window": sum(ls_stats["backoffs_by_agent"].values()),
            "total_completions_window": sum(ls_stats["completions_by_agent"].values()),
            "stale_recoveries_window": int(ls_stats["events"].get("SLOT_STALE_RECOVERED", 0)),
        },
        "zram": read_zram_stats(),
        "host": read_host_health(),
        "mempalace": read_mempalace_health(),
        "logstream": ls_stats,
        "slots": slots_out,
    }


def render_table(snap: Dict[str, Any]) -> str:
    s = snap["summary"]
    z = snap["zram"]
    h = snap["host"]
    mp = snap["mempalace"]
    lines = [
        f"HydrogenBot 24-Slot Telemetry (window={int(snap['window_sec'])}s)",
        f"Slots: RUNNING={s['running']} IDLE={s['idle']} BACKOFF={s['backoff']} | LocalExec={s['local_exec_in_use']}/2",
        f"Backlog: READY={s['backlog_ready']} IN_PROGRESS={s['backlog_in_progress']} DONE={s['backlog_done']} FAILED={s['backlog_failed']}",
        f"Window Events: completions={s['total_completions_window']} | 429_backoffs={s['total_429_backoffs_window']} | stale_recoveries={s['stale_recoveries_window']}",
    ]
    if z.get("available"):
        lines.append(
            f"ZRAM /dev/zram0: orig={z['orig_mb']}MB used={z['mem_used_mb']}MB ratio={z['compression_ratio']}x saved={z['saved_mb']}MB"
        )
    else:
        lines.append(f"ZRAM /dev/zram0: unavailable ({z.get('reason')})")
    if h:
        lines.append(
            f"Host: RAM={h.get('ram_avail_gb', '?')}/{h.get('ram_total_gb', '?')}GB free ({h.get('ram_used_pct', '?')}% used) | load={h.get('load_1m', '?')}/{h.get('load_5m', '?')}/{h.get('load_15m', '?')}"
        )
    if mp.get("available"):
        lines.append(f"MemPalace RO: OK ({mp.get('table_counts')})")
    else:
        lines.append(f"MemPalace RO: unavailable ({mp.get('reason')})")
    lines.append("")
    lines.append(f"{'Slot':<4} {'Agent':<8} {'Status':<8} {'Task':<18} {'Done':>4} {'Rate/h':>6} {'429s':>4} {'HB_s':>6}")
    for row in snap["slots"]:
        hb = "-" if row["hb_age_sec"] is None else f"{row['hb_age_sec']:.0f}"
        lines.append(
            f"{row['slot_id']+1:<4} {row['agent']:<8} {row['status']:<8} {str(row['task_id'] or '-'):<18} "
            f"{row['tasks_completed_total']:>4} {row['tasks_per_hr_window']:>6.2f} {row['backoffs_429_window']:>4} {hb:>6}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="HydrogenBot 24-Slot & MemPalace Telemetry Collector")
    parser.add_argument("--window-sec", type=float, default=3600.0, help="rolling window in seconds (default: 3600)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text table")
    parser.add_argument("--append-logstream", action="store_true", help="append SWARM_TELEMETRY record to global_vps_logstream.jsonl")
    args = parser.parse_args()

    snap = collect_snapshot(window_sec=args.window_sec)
    if args.append_logstream:
        LOGSTREAM_FILE.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": snap["ts"],
            "source": "swarm_telemetry",
            "event": "SWARM_TELEMETRY",
            "summary": snap["summary"],
            "zram": snap["zram"],
            "host": snap["host"],
        }
        with LOGSTREAM_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    if args.json:
        print(json.dumps(snap, indent=2))
    else:
        print(render_table(snap))
    return 0


if __name__ == "__main__":
    sys.exit(main())
__HBOT_TELEM_PY__

echo "[3/6] Writing systemd service units..."
atomic_write "${ETC_DIR}/systemd/system/greek-slot-scheduler.service" 0644 <<'__HBOT_SCHED_UNIT__'
[Unit]
Description=HydrogenBot 24-Slot Greek Agent Continuous Parallel Scheduler
After=network-online.target zram-swap.service opencode-headless.service
Wants=network-online.target opencode-headless.service
StartLimitIntervalSec=300
StartLimitBurst=6

[Service]
Type=simple
User=ubuntu
Group=ubuntu
EnvironmentFile=-/etc/hydrogenbot/hydrogenbot.env
Environment="HBOT_SCHEDULER_DIR=/home/ubuntu/hydrogenbot/scheduler"
Environment="OPENCODE_SERVER_URL=http://127.0.0.1:4096"
Environment="OMP_NUM_THREADS=1"
Environment="OPENBLAS_NUM_THREADS=1"
Environment="ORT_INTRA_OP_NUM_THREADS=1"
WorkingDirectory=/home/ubuntu/hydrogenbot
ExecStart=/usr/bin/python3 /home/ubuntu/hydrogenbot/scheduler/greek_slot_scheduler.py daemon
Restart=always
RestartSec=3
TasksMax=256
LimitNOFILE=65535
MemoryHigh=1G
MemoryMax=2G

[Install]
WantedBy=multi-user.target
__HBOT_SCHED_UNIT__

atomic_write "${ETC_DIR}/systemd/system/hbot-backlog-watcher.service" 0644 <<'__HBOT_WATCHER_UNIT__'
[Unit]
Description=HydrogenBot Autonomous Backlog Refill Watcher
After=network-online.target greek-slot-scheduler.service opencode-headless.service
Wants=greek-slot-scheduler.service
StartLimitIntervalSec=300
StartLimitBurst=6

[Service]
Type=simple
User=ubuntu
Group=ubuntu
EnvironmentFile=-/etc/hydrogenbot/hydrogenbot.env
Environment="HBOT_SCHEDULER_DIR=/home/ubuntu/hydrogenbot/scheduler"
Environment="OPENCODE_SERVER_URL=http://127.0.0.1:4096"
Environment="HBOT_REFILL_COOLDOWN_SEC=45"
WorkingDirectory=/home/ubuntu/hydrogenbot
ExecStart=/usr/bin/python3 /home/ubuntu/hydrogenbot/scheduler/backlog_refill_watcher.py
Restart=always
RestartSec=3
MemoryHigh=256M
MemoryMax=512M

[Install]
WantedBy=multi-user.target
__HBOT_WATCHER_UNIT__

echo "[4/6] Seeding starter task_backlog.json (only if missing or <24 READY tasks)..."
SEED_NEEDED=0
if [[ ! -f "${SCHED_DIR}/task_backlog.json" ]]; then
  SEED_NEEDED=1
else
  READY_COUNT="$(python3 - "${SCHED_DIR}/task_backlog.json" <<'__HBOT_CHK__'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    tasks = d.get("tasks", []) if isinstance(d, dict) else d
    print(sum(1 for t in tasks if t.get("status") == "READY"))
except Exception:
    print(0)
__HBOT_CHK__
)"
  if [[ "$READY_COUNT" -lt 24 ]]; then
    SEED_NEEDED=1
  fi
fi

if [[ "$SEED_NEEDED" -eq 1 ]]; then
  atomic_write "${SCHED_DIR}/task_backlog.json" 0644 <<'__HBOT_BACKLOG_JSON__'
{
  "schema_version": "1.0",
  "generated_for": "ARM64_4CPU_23GB_24SLOTS",
  "tasks": [
    {
      "task_id": "SEED-01-ALPHA",
      "title": "Core Runtime & Event Loop Audit",
      "prompt": "Audit core async event loop latency and verify non-blocking I/O paths across active modules.",
      "priority": 10,
      "preferred_agent": "Alpha",
      "target_paths": [
        "core/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-02-BETA",
      "title": "Cross-Venue L2 Feed Integrity Check",
      "prompt": "Validate L2 orderbook ingestion sequence numbers, staleness thresholds, and SQLite WAL checkpoints.",
      "priority": 15,
      "preferred_agent": "Beta",
      "target_paths": [
        "feeds/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-03-GAMMA",
      "title": "Shared-Memory Spot Bus Latency Benchmark",
      "prompt": "Measure read/write jitter on /dev/shm/hbot_cfb_spot and verify zero-copy struct alignment.",
      "priority": 15,
      "preferred_agent": "Gamma",
      "target_paths": [
        "core/shm_spot_bus.py"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-04-DELTA",
      "title": "Polymarket & Kalshi Fair-Value Precision Audit",
      "prompt": "Verify tick-size rounding, dynamic precision rules, and cross-venue spread bounds.",
      "priority": 20,
      "preferred_agent": "Delta",
      "target_paths": [
        "adapters/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-05-EPSILON",
      "title": "Risk Gate & Haircut Policy Verification",
      "prompt": "Verify Adjust-or-Veto 3,000 ms TTL enforcement and 0.75 Fail-Open Haircut fallback edge cases.",
      "priority": 20,
      "preferred_agent": "Epsilon",
      "target_paths": [
        "risk/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-06-ZETA",
      "title": "Unit & Integration Test Suite Expansion",
      "prompt": "Expand pytest coverage for edge-case order states and scheduler state transitions (acquire 2-slot CPU lock before pytest).",
      "priority": 25,
      "preferred_agent": "Zeta",
      "target_paths": [
        "tests/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-07-ETA",
      "title": "MemPalace Shared-Brain Wing Sync Audit",
      "prompt": "Verify all 24 Greek agent MemPalace wings index cleanly into the shared-brain topology with OMP_NUM_THREADS=1.",
      "priority": 25,
      "preferred_agent": "Eta",
      "target_paths": [
        "mempalace/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-08-THETA",
      "title": "Global VPS Logstream Schema Validator",
      "prompt": "Validate JSONL schema consistency and logrotate retention rules on global_vps_logstream.jsonl.",
      "priority": 30,
      "preferred_agent": "Theta",
      "target_paths": [
        "logs/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-09-IOTA",
      "title": "GitHub Copilot MCP Bridge Health & Sync",
      "prompt": "Verify outbound GitHub MCP connectivity and monitor open Copilot draft PRs and review threads.",
      "priority": 20,
      "preferred_agent": "Iota",
      "target_paths": [
        ".github/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-10-KAPPA",
      "title": "Systemd Watchdog & Circuit-Breaker Audit",
      "prompt": "Verify restart rate limits, SIGTERM graceful shutdown hooks, and linger state across HydrogenBot services.",
      "priority": 25,
      "preferred_agent": "Kappa",
      "target_paths": [
        "deploy/systemd/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-11-LAMBDA",
      "title": "Provider Fallback & HTTP 429 Resilience Check",
      "prompt": "Audit NVIDIA NIM, Kilo Auto Free, and OpenRouter Free fallback routing and per-slot backoff recovery.",
      "priority": 30,
      "preferred_agent": "Lambda",
      "target_paths": [
        "config/providers/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-12-MU",
      "title": "SQLite Registry Query & Index Optimization",
      "prompt": "Analyze EXPLAIN QUERY PLAN on SQLite registry tables and verify sub-millisecond read latency.",
      "priority": 30,
      "preferred_agent": "Mu",
      "target_paths": [
        "db/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-13-NU",
      "title": "Replayer & Historical Tick Determinism Test",
      "prompt": "Run deterministic replay validation against recorded L2 snapshots (acquire 2-slot CPU lock before running).",
      "priority": 35,
      "preferred_agent": "Nu",
      "target_paths": [
        "replayer/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-14-XI",
      "title": "Secret Isolation & Bitwarden Lookup Audit",
      "prompt": "Verify zero raw credentials exist in git-tracked files, configs, or logs; validate env var injection.",
      "priority": 20,
      "preferred_agent": "Xi",
      "target_paths": [
        "scripts/secrets/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-15-OMICRON",
      "title": "Bounty Tracker & Rejection Code Schema Sync",
      "prompt": "Audit dbb.json schema validation and poll_bounties.py atomic file locking.",
      "priority": 40,
      "preferred_agent": "Omicron",
      "target_paths": [
        "bounties/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-16-PI",
      "title": "Telemetry & Latency Histogram Exporter",
      "prompt": "Verify p50/p95/p99 ingestion-to-decision latency metrics export without blocking hot paths.",
      "priority": 35,
      "preferred_agent": "Pi",
      "target_paths": [
        "telemetry/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-17-RHO",
      "title": "Snapshot Backup & Rollback Verification",
      "prompt": "Verify timestamped .bak.* config backups and test dry-run rollback integrity.",
      "priority": 30,
      "preferred_agent": "Rho",
      "target_paths": [
        "backups/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-18-SIGMA",
      "title": "CI/CD Workflow & Linter Guardrail Check",
      "prompt": "Validate GitHub Actions workflows and static analysis rules for ARM64 compatibility.",
      "priority": 35,
      "preferred_agent": "Sigma",
      "target_paths": [
        ".github/workflows/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-19-TAU",
      "title": "Rate-Limit & Token Budget Efficiency Audit",
      "prompt": "Analyze per-agent prompt token footprint and verify free-tier supervisor routing efficiency.",
      "priority": 40,
      "preferred_agent": "Tau",
      "target_paths": [
        "metrics/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-20-UPSILON",
      "title": "Network & Socket Keepalive Tuning Check",
      "prompt": "Audit WebSocket ping/pong intervals, reconnect jitter, and TCP socket buffers on OCI.",
      "priority": 35,
      "preferred_agent": "Upsilon",
      "target_paths": [
        "net/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-21-PHI",
      "title": "Documentation & Runbook Synchronization",
      "prompt": "Ensure operational docs and architecture diagrams reflect 24-slot concurrency and zram config.",
      "priority": 45,
      "preferred_agent": "Phi",
      "target_paths": [
        "docs/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-22-CHI",
      "title": "Dead-Code & Unused Dependency Hygiene",
      "prompt": "Scan non-critical utility modules for unused imports or stale temporary artifacts.",
      "priority": 50,
      "preferred_agent": "Chi",
      "target_paths": [
        "utils/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-23-PSI",
      "title": "Chaos & Stale-Heartbeat Recovery Drill",
      "prompt": "Simulate stale slot heartbeat recovery in an isolated test state file (acquire 2-slot CPU lock).",
      "priority": 40,
      "preferred_agent": "Psi",
      "target_paths": [
        "tests/chaos/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    },
    {
      "task_id": "SEED-24-OMEGA",
      "title": "24-Slot Saturation & ZRAM Telemetry Report",
      "prompt": "Verify all 24 slots are RUNNING, check /dev/zram0 compression ratio, and emit health summary.",
      "priority": 10,
      "preferred_agent": "Omega",
      "target_paths": [
        "ops/health/"
      ],
      "depends_on": [],
      "status": "READY",
      "assigned_agent": null,
      "attempts": 0
    }
  ]
}
__HBOT_BACKLOG_JSON__
  echo "  -> Seeded 24 non-overlapping starter tasks."
else
  echo "  -> Existing backlog already has >=24 READY tasks; preserved."
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  chown -R "${RUN_USER}:${RUN_GROUP}" "$SCHED_DIR"
fi

echo "[5/6] Verifying Python syntax and JSON integrity..."
python3 -m py_compile   "${SCHED_DIR}/greek_slot_scheduler.py"   "${SCHED_DIR}/backlog_refill_watcher.py"   "${SCHED_DIR}/swarm_telemetry.py"

python3 - "${SCHED_DIR}/task_backlog.json" <<'__HBOT_JSON_CHK__'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
tasks = data["tasks"]
assert len(tasks) >= 24, f"Expected >=24 tasks, got {len(tasks)}"
print(f"  -> Backlog JSON valid ({len(tasks)} tasks).")
__HBOT_JSON_CHK__

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[6/6] Dry-run telemetry check..."
  HBOT_SCHEDULER_DIR="$SCHED_DIR" python3 "${SCHED_DIR}/swarm_telemetry.py"
  trap - ERR
  rm -rf "$STAGE_ROOT"
  echo "[DRY-RUN OK] All files, syntax, JSON, and telemetry checks passed."
  exit 0
fi

echo "[6/6] Applying sysctl, reloading systemd, enabling services, and verifying..."
sysctl --system >/dev/null
systemctl daemon-reload
systemctl enable --now zram-swap.service
systemctl enable --now greek-slot-scheduler.service
systemctl enable --now hbot-backlog-watcher.service

swapon --show
python3 "${SCHED_DIR}/greek_slot_scheduler.py" status
HBOT_SCHEDULER_DIR="$SCHED_DIR" python3 "${SCHED_DIR}/swarm_telemetry.py"

trap - ERR
echo "[OK] 24-slot swarm deployed cleanly. Backups stored at ${BACKUP_DIR}."

```

---


## Appendix I — Commodity & Research Stack Installer Reference (`install_cmdty_stack.sh`)

```bash

#!/usr/bin/env bash
# scripts/install_cmdty_stack.sh
# Self-contained, atomic, idempotent bootstrap installer for the HydrogenBot
# 15m commodity spot-oracle stack (dry-run Yahoo Finance futures proxy,
# fail-closed in live mode).
#
# Usage:
#   sudo bash scripts/install_cmdty_stack.sh
#
# Optional env overrides:
#   BASE_DIR=/home/ubuntu/hydrogenbot   Install target directory
#   RUN_USER=ubuntu                     Service owner user
#   RUN_GROUP=ubuntu                    Service owner group
#   DATA_DIR=/var/lib/hydrogenbot       Runtime snapshot/state directory
#   LOG_DIR=/var/log/hydrogenbot        Runtime log directory
#   ENV_DIR=/etc/hydrogenbot            Env file directory (zero secrets baked in)
#   SKIP_SYSTEM=0                       Set 1 to skip /etc writes & systemctl
#   NO_ACTIVATE=0                       Set 1 to install units without starting them
#   SKIP_VERIFY=0                       Set 1 to skip verify_cmdty_15m.sh at the end

set -euo pipefail
IFS=$'\n\t'

BASE_DIR="${BASE_DIR:-/home/ubuntu/hydrogenbot}"
RUN_USER="${RUN_USER:-ubuntu}"
RUN_GROUP="${RUN_GROUP:-ubuntu}"
DATA_DIR="${DATA_DIR:-/var/lib/hydrogenbot}"
LOG_DIR="${LOG_DIR:-/var/log/hydrogenbot}"
ENV_DIR="${ENV_DIR:-/etc/hydrogenbot}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
SYSCTL_FILE="${SYSCTL_FILE:-/etc/sysctl.d/90-hydrogenbot-cmdty.conf}"
LOGROTATE_FILE="${LOGROTATE_FILE:-/etc/logrotate.d/hydrogenbot-cmdty}"
SKIP_SYSTEM="${SKIP_SYSTEM:-0}"
NO_ACTIVATE="${NO_ACTIVATE:-0}"
SKIP_VERIFY="${SKIP_VERIFY:-0}"

log() { printf '[install_cmdty_stack] %s\n' "$*"; }
die() { printf '[install_cmdty_stack] ERROR: %s\n' "$*" >&2; exit 1; }

# Atomic file writer: writes stdin to a temp file in the destination directory,
# sets mode (and optional owner), then atomically renames into place.
write_atomic() {
  local dest="$1"
  local mode="$2"
  local owner="${3:-}"
  local dir tmp
  dir="$(dirname "$dest")"
  mkdir -p "$dir"
  tmp="$(mktemp "${dir}/.$(basename "$dest").tmp.XXXXXX")"
  cat > "$tmp"
  chmod "$mode" "$tmp"
  if [[ -n "$owner" && "$EUID" -eq 0 ]]; then
    chown "$owner" "$tmp"
  fi
  mv -f "$tmp" "$dest"
}

if [[ "$SKIP_SYSTEM" != "1" && "$EUID" -ne 0 ]]; then
  die "Run as root (sudo) to write systemd/sysctl/logrotate configs, or set SKIP_SYSTEM=1."
fi

OWNER_SPEC=""
if [[ "$EUID" -eq 0 ]] && id "$RUN_USER" >/dev/null 2>&1; then
  OWNER_SPEC="${RUN_USER}:${RUN_GROUP}"
fi

log "Installing commodity stack to ${BASE_DIR}"
mkdir -p \
  "${BASE_DIR}/cmdty_stack" \
  "${BASE_DIR}/tests" \
  "${BASE_DIR}/benchmarks" \
  "${BASE_DIR}/scripts" \
  "${DATA_DIR}" \
  "${LOG_DIR}"

if [[ -n "$OWNER_SPEC" ]]; then
  chown "$OWNER_SPEC" "$BASE_DIR" "${BASE_DIR}/cmdty_stack" "${BASE_DIR}/tests" \
    "${BASE_DIR}/benchmarks" "${BASE_DIR}/scripts" "$DATA_DIR" "$LOG_DIR"
fi
chmod 0755 "$BASE_DIR" "${BASE_DIR}/cmdty_stack" "${BASE_DIR}/tests" \
  "${BASE_DIR}/benchmarks" "${BASE_DIR}/scripts"
chmod 0750 "$DATA_DIR" "$LOG_DIR"

# Remove deprecated Pyth module if present from an earlier install.
rm -f "${BASE_DIR}/cmdty_stack/pyth_feed.py"

# ---------------------------------------------------------------------------
# 1. Python package: cmdty_stack/
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/cmdty_stack/__init__.py" 0644 "$OWNER_SPEC" <<'EOF'
"""HydrogenBot 15m commodity spot-oracle package."""

from .oracle import CommodityOracle, DEFAULT_SYMBOLS, SpotQuote
from .yahoo_proxy import YahooFuturesProxy

__all__ = [
    "CommodityOracle",
    "DEFAULT_SYMBOLS",
    "SpotQuote",
    "YahooFuturesProxy",
]
EOF

write_atomic "${BASE_DIR}/cmdty_stack/yahoo_proxy.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Dry-run-only Yahoo Finance futures proxy for commodity brackets.

WARNING: SI=F, CL=F, NG=F, HG=F, PL=F, BZ=F are front-month futures proxies,
NOT cash spot. Basis and contract-roll jumps can exceed tight 15m bracket edges.
Always tag quotes with `futures_proxy=True` and never use this as a live-trading
settlement oracle.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

log = logging.getLogger("cmdty_stack.yahoo_proxy")

YAHOO_TICKERS: Dict[str, str] = {
    "SILVER": "SI=F",
    "WTI": "CL=F",
    "CRUDE": "CL=F",
    "NATGAS": "NG=F",
    "BRENT": "BZ=F",
    "COPPER": "HG=F",
    "PLATINUM": "PL=F",
}


@dataclass(frozen=True)
class YahooProxyPrice:
    symbol: str
    yahoo_ticker: str
    price: float
    publish_time: int
    age_s: float
    source: str = "yahoo_chart"
    futures_proxy: bool = True


def parse_chart_response(
    symbol: str,
    yahoo_ticker: str,
    payload: object,
    *,
    now_ts: Optional[float] = None,
    max_age_s: float = 300.0,
) -> Optional[YahooProxyPrice]:
    """Parse Yahoo Finance chart JSON with strict fail-closed validation."""
    now = time.time() if now_ts is None else now_ts
    try:
        result = payload["chart"]["result"][0]  # type: ignore[index]
        meta = result["meta"]
        price = float(meta["regularMarketPrice"])
        publish_time = int(meta["regularMarketTime"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    if price <= 0.0 or publish_time <= 0:
        return None

    age_s = max(0.0, now - float(publish_time))
    if age_s > max_age_s:
        log.warning("yahoo_proxy stale symbol=%s ticker=%s age_s=%.1f", symbol, yahoo_ticker, age_s)
        return None

    return YahooProxyPrice(
        symbol=symbol,
        yahoo_ticker=yahoo_ticker,
        price=price,
        publish_time=publish_time,
        age_s=age_s,
    )


class YahooFuturesProxy:
    """Stdlib-only Yahoo Finance chart proxy with TTL cache (dry-run only)."""

    def __init__(self, *, timeout_s: float = 5.0, ttl_s: float = 20.0, max_age_s: float = 300.0) -> None:
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self._cache: Dict[str, Tuple[float, YahooProxyPrice]] = {}

    def get_latest_price(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[YahooProxyPrice]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        ticker = YAHOO_TICKERS.get(sym)
        if not ticker:
            return None

        now = time.time() if now_ts is None else now_ts
        cached = self._cache.get(sym)
        if cached is not None and (now - cached[0]) <= self.ttl_s:
            return cached[1]

        encoded = urllib.parse.quote(ticker, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1d&interval=1m"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "HydrogenBot-CmdtyOracle/1.0"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            log.warning("yahoo_proxy http error symbol=%s ticker=%s err=%s", sym, ticker, exc)
            return None

        parsed = parse_chart_response(sym, ticker, payload, now_ts=now, max_age_s=self.max_age_s)
        if parsed is not None:
            self._cache[sym] = (now, parsed)
        return parsed
EOF

write_atomic "${BASE_DIR}/cmdty_stack/oracle.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Unified commodity spot oracle with fail-closed semantics & atomic JSON snapshot."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Optional

from .yahoo_proxy import YahooFuturesProxy

DEFAULT_SYMBOLS = ("SILVER", "WTI", "CRUDE", "NATGAS", "BRENT", "COPPER", "PLATINUM")


@dataclass(frozen=True)
class SpotQuote:
    symbol: str
    price: float
    source: str
    publish_time: int
    age_s: float
    futures_proxy: bool


class CommodityOracle:
    """Dry-run Yahoo Finance futures proxy oracle; strictly fail-closed in live mode."""

    def __init__(
        self,
        *,
        yahoo: Optional[YahooFuturesProxy] = None,
        dry_run: bool = True,
    ) -> None:
        self.yahoo = yahoo if yahoo is not None else YahooFuturesProxy()
        self.dry_run = bool(dry_run)

    def get_spot(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[SpotQuote]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")

        if self.dry_run:
            yahoo_q = self.yahoo.get_latest_price(sym, now_ts=now_ts)
            if yahoo_q is not None:
                return SpotQuote(
                    symbol=sym,
                    price=yahoo_q.price,
                    source=yahoo_q.source,
                    publish_time=yahoo_q.publish_time,
                    age_s=yahoo_q.age_s,
                    futures_proxy=True,
                )

        return None

    def snapshot(self, symbols: Iterable[str] = DEFAULT_SYMBOLS, *, now_ts: Optional[float] = None) -> Dict[str, dict]:
        ts = time.time() if now_ts is None else now_ts
        quotes: Dict[str, Optional[dict]] = {}
        for sym in symbols:
            q = self.get_spot(sym, now_ts=ts)
            quotes[sym] = asdict(q) if q is not None else None
        return {
            "generated_at": ts,
            "dry_run": self.dry_run,
            "quotes": quotes,
        }


def write_snapshot_atomic(path: str, payload: dict) -> None:
    """Atomically write snapshot JSON to path via temp file + os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cmdty_snap_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
EOF

write_atomic "${BASE_DIR}/cmdty_stack/daemon.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Long-running commodity spot-oracle daemon writing atomic JSON snapshots."""

from __future__ import annotations

import logging
import os
import signal
import sys
import time

from .oracle import CommodityOracle, DEFAULT_SYMBOLS, write_snapshot_atomic

logging.basicConfig(
    level=os.getenv("CMDTY_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
log = logging.getLogger("cmdty_stack.daemon")

_STOP = False


def _handle_stop(signum: int, _frame: object) -> None:
    global _STOP
    log.info("received signal %s, shutting down cleanly", signum)
    _STOP = True


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    dry_run = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")
    poll_s = float(os.getenv("CMDTY_POLL_SECONDS", "15"))
    snapshot_path = os.getenv("CMDTY_SNAPSHOT_PATH", "/var/lib/hydrogenbot/cmdty_spot.json")
    raw_symbols = os.getenv("CMDTY_SYMBOLS", ",".join(DEFAULT_SYMBOLS))
    symbols = tuple(s.strip().upper() for s in raw_symbols.split(",") if s.strip())

    oracle = CommodityOracle(dry_run=dry_run)
    log.info(
        "cmdty_oracle started dry_run=%s poll_s=%.1f symbols=%s snapshot=%s",
        dry_run,
        poll_s,
        ",".join(symbols),
        snapshot_path,
    )

    while not _STOP:
        t0 = time.monotonic()
        snap = oracle.snapshot(symbols)
        write_snapshot_atomic(snapshot_path, snap)
        ok = sum(1 for v in snap["quotes"].values() if v is not None)
        log.info("snapshot updated ok=%d/%d path=%s", ok, len(symbols), snapshot_path)

        elapsed = time.monotonic() - t0
        sleep_for = max(1.0, poll_s - elapsed)
        deadline = time.monotonic() + sleep_for
        while not _STOP and time.monotonic() < deadline:
            time.sleep(min(0.5, deadline - time.monotonic()))

    return 0


if __name__ == "__main__":
    sys.exit(main())
EOF

# ---------------------------------------------------------------------------
# 2. Unit tests: tests/test_cmdty_stack.py
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/tests/test_cmdty_stack.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Unit tests for cmdty_stack (Yahoo futures proxy + atomic oracle)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from cmdty_stack.oracle import CommodityOracle, write_snapshot_atomic
from cmdty_stack.yahoo_proxy import YahooFuturesProxy, parse_chart_response


class TestCmdtyStack(unittest.TestCase):
    def test_yahoo_parse_valid_and_stale(self) -> None:
        payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 70.42, "regularMarketTime": 2000}}]}}
        ok = parse_chart_response("WTI", "CL=F", payload, now_ts=2010.0, max_age_s=300.0)
        self.assertIsNotNone(ok)
        assert ok is not None
        self.assertTrue(ok.futures_proxy)
        self.assertAlmostEqual(ok.price, 70.42, places=6)
        self.assertIsNone(parse_chart_response("WTI", "CL=F", payload, now_ts=2600.0, max_age_s=300.0))

    def test_yahoo_parse_malformed_fails_closed(self) -> None:
        self.assertIsNone(parse_chart_response("SILVER", "SI=F", {}, now_ts=1000.0))
        self.assertIsNone(
            parse_chart_response(
                "SILVER",
                "SI=F",
                {"chart": {"result": [{"meta": {"regularMarketPrice": -1.0, "regularMarketTime": 1000}}]}},
                now_ts=1001.0,
            )
        )

    def test_oracle_dry_run_vs_live_fail_closed(self) -> None:
        yahoo = YahooFuturesProxy()
        sample = parse_chart_response(
            "SILVER",
            "SI=F",
            {"chart": {"result": [{"meta": {"regularMarketPrice": 31.1, "regularMarketTime": 1000}}]}},
            now_ts=1005.0,
        )
        with patch.object(yahoo, "get_latest_price", return_value=sample):
            dry_oracle = CommodityOracle(yahoo=yahoo, dry_run=True)
            dry_q = dry_oracle.get_spot("SILVERUSDT", now_ts=1005.0)
            self.assertIsNotNone(dry_q)
            assert dry_q is not None
            self.assertTrue(dry_q.futures_proxy)
            self.assertEqual(dry_q.source, "yahoo_chart")

            live_oracle = CommodityOracle(yahoo=yahoo, dry_run=False)
            self.assertIsNone(live_oracle.get_spot("SILVERUSDT", now_ts=1005.0))

    def test_write_snapshot_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cmdty_spot.json")
            payload = {"generated_at": 1234.0, "dry_run": True, "quotes": {"SILVER": None}}
            write_snapshot_atomic(path, payload)
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.assertEqual(loaded, payload)


if __name__ == "__main__":
    unittest.main()
EOF

# ---------------------------------------------------------------------------
# 3. Benchmark: benchmarks/bench_cmdty_15m.py
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/benchmarks/bench_cmdty_15m.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Microbenchmark for cmdty_stack parse + atomic snapshot latency."""

from __future__ import annotations

import json
import os
import statistics
import tempfile
import time

from cmdty_stack.oracle import write_snapshot_atomic
from cmdty_stack.yahoo_proxy import parse_chart_response


def percentile(values: list[float], pct: float) -> float:
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def main() -> int:
    sample = {"chart": {"result": [{"meta": {"regularMarketPrice": 31.25, "regularMarketTime": 1000}}]}}

    parse_ms: list[float] = []
    for _ in range(5000):
        t0 = time.perf_counter()
        assert parse_chart_response("SILVER", "SI=F", sample, now_ts=1005.0) is not None
        parse_ms.append((time.perf_counter() - t0) * 1000.0)

    snap_ms: list[float] = []
    payload = {"generated_at": 1005.0, "dry_run": True, "quotes": {"SILVER": {"price": 31.25}}}
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cmdty_spot.json")
        for _ in range(50):
            t0 = time.perf_counter()
            write_snapshot_atomic(path, payload)
            with open(path, "r", encoding="utf-8") as fh:
                _ = json.load(fh)
            snap_ms.append((time.perf_counter() - t0) * 1000.0)

    print(
        f"BENCH parse_p50={statistics.median(parse_ms):.4f}ms "
        f"parse_p95={percentile(parse_ms, 95):.4f}ms "
        f"snap_rt_p50={statistics.median(snap_ms):.3f}ms "
        f"snap_rt_p95={percentile(snap_ms, 95):.3f}ms"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
EOF

# ---------------------------------------------------------------------------
# 4. Verification script: scripts/verify_cmdty_15m.sh
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/scripts/verify_cmdty_15m.sh" 0755 "$OWNER_SPEC" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="${BASE_DIR:-/home/ubuntu/hydrogenbot}"
PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "${BASE_DIR}/.venv/bin/python" ]]; then
    PYTHON_BIN="${BASE_DIR}/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3)"
  fi
fi

export PYTHONPATH="${BASE_DIR}:${PYTHONPATH:-}"

echo "[verify] 1/4 py_compile"
"$PYTHON_BIN" -m py_compile \
  "${BASE_DIR}/cmdty_stack/__init__.py" \
  "${BASE_DIR}/cmdty_stack/yahoo_proxy.py" \
  "${BASE_DIR}/cmdty_stack/oracle.py" \
  "${BASE_DIR}/cmdty_stack/daemon.py"

echo "[verify] 2/4 unit tests"
"$PYTHON_BIN" -m unittest discover -s "${BASE_DIR}/tests" -p "test_cmdty_stack.py" -v

echo "[verify] 3/4 microbenchmark"
"$PYTHON_BIN" "${BASE_DIR}/benchmarks/bench_cmdty_15m.py"

if [[ "${SKIP_SYSTEM:-0}" != "1" ]]; then
  echo "[verify] 4/4 systemd / sysctl / logrotate checks"
  systemctl status hydrogenbot-cmdty-oracle.service --no-pager -n 10 || true
  if command -v logrotate >/dev/null 2>&1; then
    logrotate -d /etc/logrotate.d/hydrogenbot-cmdty >/dev/null 2>&1 && echo "[verify] logrotate config OK"
  fi
  test -f /etc/sysctl.d/90-hydrogenbot-cmdty.conf && echo "[verify] sysctl profile present"
else
  echo "[verify] 4/4 system checks skipped (SKIP_SYSTEM=1)"
fi

echo "[verify] COMPLETE"
EOF

# ---------------------------------------------------------------------------
# 5. System configs: env template, systemd unit, sysctl, logrotate
# ---------------------------------------------------------------------------
if [[ "$SKIP_SYSTEM" != "1" ]]; then
  mkdir -p "$ENV_DIR"
  chmod 0750 "$ENV_DIR"

  if [[ ! -f "${ENV_DIR}/cmdty.env" ]]; then
    write_atomic "${ENV_DIR}/cmdty.env" 0640 "root:${RUN_GROUP}" <<EOF
# Zero secrets baked in by installer.
DRY_RUN=true
CMDTY_POLL_SECONDS=15
CMDTY_SNAPSHOT_PATH=${DATA_DIR}/cmdty_spot.json
CMDTY_SYMBOLS=SILVER,WTI,CRUDE,NATGAS,BRENT,COPPER,PLATINUM
EOF
  fi

  write_atomic "${SYSTEMD_DIR}/hydrogenbot-cmdty-oracle.service" 0644 "root:root" <<EOF
[Unit]
Description=HydrogenBot 15m Commodity Spot Oracle (Dry-Run Futures Proxy)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${BASE_DIR}
Environment=PYTHONPATH=${BASE_DIR}
EnvironmentFile=-${ENV_DIR}/cmdty.env
ExecStart=/usr/bin/env python3 -m cmdty_stack.daemon
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${DATA_DIR} ${LOG_DIR}
StandardOutput=append:${LOG_DIR}/cmdty-oracle.log
StandardError=append:${LOG_DIR}/cmdty-oracle.log

[Install]
WantedBy=multi-user.target
EOF

  write_atomic "$SYSCTL_FILE" 0644 "root:root" <<'EOF'
# HydrogenBot commodity oracle network tuning
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.ipv4.tcp_fastopen = 3
net.ipv4.tcp_tw_reuse = 1
net.ipv4.tcp_keepalive_time = 60
EOF

  write_atomic "$LOGROTATE_FILE" 0644 "root:root" <<EOF
${LOG_DIR}/cmdty-oracle.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF

  sysctl --system >/dev/null 2>&1 || sysctl -p "$SYSCTL_FILE" >/dev/null 2>&1 || true
  systemctl daemon-reload

  if [[ "$NO_ACTIVATE" != "1" ]]; then
    systemctl enable --now hydrogenbot-cmdty-oracle.service
  else
    log "NO_ACTIVATE=1 — unit installed but not started"
  fi
else
  log "SKIP_SYSTEM=1 — skipped /etc/hydrogenbot, systemd, sysctl, and logrotate writes"
fi

if [[ "$SKIP_VERIFY" != "1" ]]; then
  log "Running verify_cmdty_15m.sh"
  BASE_DIR="$BASE_DIR" SKIP_SYSTEM="$SKIP_SYSTEM" "${BASE_DIR}/scripts/verify_cmdty_15m.sh"
fi

log "Done."

```
