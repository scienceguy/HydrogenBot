#!/usr/bin/env python3
"""
greek_slot_scheduler.py
24-Slot continuous parallel scheduler for HydrogenBot Greek agent pool.

- Staggered wave bootstrap (6 agents / 8s intervals) to avoid thundering herd.
- Path-based isolation so no two RUNNING slots touch the same files.
- Heartbeat staleness detection with auto-requeue.
- Exponential backoff + jitter on HTTP 429.
- 2-slot local CPU semaphore (ARM64 4-core host).
- Atomic JSON state + backlog persistence (fcntl lock).
- HTTP dispatch to OpenCode server (no subprocess storms).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import json
import logging
import os
import random
import signal
import socket
import subprocess
import threading
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# Worktree lifecycle (scoped to /opt/HydrogenBot + /tmp/hb-worktrees)
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    from worktree_lifecycle import prepare_lane_worktree, cleanup_lane_worktree
except ImportError:
    prepare_lane_worktree = None
    cleanup_lane_worktree = None

# --- Constants ---------------------------------------------------------------
WT_ROOT = Path("/tmp/hb-worktrees")
GREEK_AGENTS = [
    "Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta",
    "Eta", "Theta", "Iota", "Kappa", "Lambda", "Mu",
    "Nu", "Xi", "Omicron", "Pi", "Rho", "Sigma", "Tau",
    "Upsilon", "Phi", "Chi", "Psi", "Omega",
]

# Persistent OpenCode session IDs for each Greek agent (24 preexisting child sessions
# under HydrogenBot Orchestrator ses_d4f23dba9ffemF3CHza2E4C7dM, full history intact)
PERSISTENT_SESSIONS = {
    "Alpha": "ses_d3bdb1493ffe1QoBXVppGDHXt6",
    "Beta": "ses_d3bdb132dffe0zWMuyID686UMd",
    "Gamma": "ses_d3bd87a13ffeQ4HVIe6EH2NXIv",
    "Delta": "ses_d3bdb12b0ffegD8lSN7RJhQB0F",
    "Epsilon": "ses_d3bd69bb7fferrUwbStIyYCPYS",
    "Zeta": "ses_d3bd30c94ffe1FqOETfj7nC7zw",
    "Eta": "ses_d3c149e82ffebnIaLSzcluAL33",
    "Theta": "ses_d3bd69aeeffelYk37gS4EIybbQ",
    "Iota": "ses_d3bd30c18ffejnT5eI6FIAX1yv",
    "Kappa": "ses_d3bd69d8dffes1GzTFRwBVJS5d",
    "Lambda": "ses_d3c11bce8ffee2X0VmZAyBwNL0",
    "Mu": "ses_d3c11bc33ffeQu3Q67hjv4u3mJ",
    "Nu": "ses_d3bd30bbeffeT5BMuH3mUKEhId",
    "Xi": "ses_d2a98f3c2ffedIFO1jK8M5jeva",
    "Omicron": "ses_d3bd6972effe9BaaRH1j9otCPf",
    "Pi": "ses_d3bd69cfeffeLAjXfPJaj1vg71",
    "Rho": "ses_d2ab312adffe7FHMO87ACTQkju",
    "Sigma": "ses_d3bd69c4fffeWkueQCXOcqZ3Vw",
    "Tau": "ses_d3c0ec4f2ffeLY77Qqutzmtzef",
    "Upsilon": "ses_d3c0dde28ffeeKAIt1EJahGAMd",
    "Phi": "ses_d2a98f245ffeG3uUTFxkELJGX5",
    "Chi": "ses_d2ab3135bffecxwdNfNLodglnT",
    "Psi": "ses_d3c0ec48cffedniskM2YRmmggr",
    "Omega": "ses_d3c0dddcaffe0mhHAiwPv5Ew5n",
}

MAX_ACTIVE_SLOTS = 24
WAVE_SIZE = 6
WAVE_INTERVAL_SEC = 8
POLL_INTERVAL_SEC = 5
MAX_LOCAL_EXEC_CONCURRENCY = 2
MAX_PER_PROVIDER = 2
PROVIDER_CONCURRENCY_OVERRIDES = {
    "hyperspace": 1,
}
HEARTBEAT_STALE_SEC = int(os.environ.get("HBOT_HEARTBEAT_STALE_SEC", "90"))
TASK_ORPHAN_SEC = int(os.environ.get("HBOT_TASK_ORPHAN_SEC", "300"))
STALE_REQUEUE_CONFIRM_POLLS = 2
MAX_TASK_REQUEUES = int(os.environ.get("HBOT_MAX_TASK_REQUEUES", "1"))
SESSION_IDLE_GRACE_SEC = int(os.environ.get("HBOT_SESSION_IDLE_GRACE_SEC", "1800"))
DEFAULT_BACKOFF_MIN_SEC = 5.0
DEFAULT_BACKOFF_MAX_SEC = 300.0

BASE_DIR = Path(os.environ.get("HBOT_SCHEDULER_DIR", Path(__file__).resolve().parent))
STATE_FILE = Path(os.environ.get("HBOT_SCHEDULER_STATE", BASE_DIR / "scheduler_state.json"))
ORCHESTRATOR_SESSION_ID_FILE = Path("/run/hydrogenbot/orchestrator_session_id")
ORCHESTRATOR_SESSION_ID = "ses_d4f23dba9ffemF3CHza2E4C7dM"

def _read_orchestrator_session_id() -> str:
    """Read the pinned Orchestrator session ID from /run/hydrogenbot/orchestrator_session_id.
    Falls back to the hardcoded value if the file is missing or unreadable."""
    try:
        val = ORCHESTRATOR_SESSION_ID_FILE.read_text(encoding="utf-8").strip()
        if val:
            return val
    except (OSError, IOError):
        pass
    return ORCHESTRATOR_SESSION_ID
BACKLOG_FILE = Path(os.environ.get("HBOT_TASK_BACKLOG", BASE_DIR / "task_backlog.json"))
LOCK_FILE = Path(os.environ.get("HBOT_SCHEDULER_LOCK", "/run/hydrogenbot/scheduler.lock"))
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
    worktree_path: Optional[str] = None
    stale_polls: int = 0


def sd_notify(msg: bytes) -> None:
    """Send a systemd readiness/watchdog notification when NOTIFY_SOCKET is set."""
    notify_sock = os.environ.get("NOTIFY_SOCKET")
    if not notify_sock:
        return
    try:
        addr = "\0" + notify_sock[1:] if notify_sock.startswith("@") else notify_sock
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(msg, addr)
    except OSError:
        pass


@dataclass
class TaskItem:
    task_id: str
    title: str
    prompt: str
    priority: int = 50
    preferred_agent: Optional[str] = None
    target_paths: List[str] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    status: str = "READY"  # READY | IN_PROGRESS | DONE | FAILED | BLOCKED
    assigned_agent: Optional[str] = None
    owner_agent: Optional[str] = None  # sticky first agent; prevents cross-agent reassignment
    requeue_count: int = 0  # bounded orphan/stale retries per task
    created_ts: float = field(default_factory=time.time)
    updated_ts: float = field(default_factory=time.time)
    attempts: int = 0


# --- Cloud Yield Manager (SLOT_YIELD / SLOT_WAKE / SLOT_RESUME) ---------------
CLOUD_YIELD_STATE_FILE = Path("/var/run/hydrogenbot/cloud_yield_lanes.json")

PERMANENT_MONO_PROVIDERS = {
    "kappa": "copilot-cli",   # Permanent Local Repo Steward & Copilot CLI mono-provider
    "gamma": "github-mcp",    # Permanent Remote Repo Steward & GitHub MCP mono-provider
}

from dataclasses import dataclass as _dc, asdict as _asdict
import tempfile as _tempfile


@_dc
class CloudYieldEntry:
    agent: str
    provider: str
    ref: str
    yielded_at: float
    last_checked: float = 0.0
    status: str = "ASYNC_CLOUD_PENDING"


class CloudYieldManager:
    def __init__(self, state_file: Path = CLOUD_YIELD_STATE_FILE) -> None:
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict:
        if not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _atomic_save(self, data: dict) -> None:
        fd, tmp_path = _tempfile.mkstemp(dir=str(self.state_file.parent), prefix=".yield_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, self.state_file)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def validate_provider_for_agent(self, agent: str, provider: str) -> str:
        normalized = agent.lower()
        if normalized in PERMANENT_MONO_PROVIDERS:
            return PERMANENT_MONO_PROVIDERS[normalized]
        return provider

    def record_slot_yield(self, agent: str, provider: str, ref: str) -> CloudYieldEntry:
        enforced_provider = self.validate_provider_for_agent(agent, provider)
        now = time.time()
        entry = CloudYieldEntry(
            agent=agent.lower(),
            provider=enforced_provider,
            ref=ref,
            yielded_at=now,
            last_checked=now,
        )
        state = self._load()
        state[entry.agent] = _asdict(entry)
        self._atomic_save(state)
        return entry

    def check_github_ref_ready(self, ref: str) -> bool:
        if "#" not in ref:
            return False
        repo, num = ref.rsplit("#", 1)
        num = num.strip()
        if not num.isdigit():
            return False

        pr_cmd = ["gh", "pr", "view", num, "--repo", repo, "--json", "state,isDraft,statusCheckRollup"]
        try:
            res = subprocess.run(pr_cmd, capture_output=True, text=True, timeout=15)
            if res.returncode == 0 and res.stdout.strip():
                pr = json.loads(res.stdout)
                if pr.get("state") in ("MERGED", "CLOSED"):
                    return True
                if pr.get("state") == "OPEN" and pr.get("isDraft") is False:
                    return True
                return False
        except Exception:
            pass

        issue_cmd = ["gh", "issue", "view", num, "--repo", repo, "--json", "state"]
        try:
            res_i = subprocess.run(issue_cmd, capture_output=True, text=True, timeout=15)
            if res_i.returncode == 0 and res_i.stdout.strip():
                issue = json.loads(res_i.stdout)
                return issue.get("state") == "CLOSED"
        except Exception:
            pass

        return False

    def poll_and_collect_wake_candidates(self, min_interval_sec: int = 45) -> list:
        state = self._load()
        now = time.time()
        ready_lanes = []
        changed = False

        for agent, raw in list(state.items()):
            if raw.get("status") != "ASYNC_CLOUD_PENDING":
                continue
            if now - float(raw.get("last_checked", 0.0)) < min_interval_sec:
                continue

            raw["last_checked"] = now
            changed = True
            if self.check_github_ref_ready(raw["ref"]):
                raw["status"] = "WAKE_QUEUED"
                ready_lanes.append(CloudYieldEntry(**raw))

        if changed:
            self._atomic_save(state)
        return ready_lanes

    def clear_resumed_lane(self, agent: str) -> None:
        state = self._load()
        if state.pop(agent.lower(), None) is not None:
            self._atomic_save(state)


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


_lock_state = threading.local()


@contextlib.contextmanager
def scheduler_lock():
    """Reentrant per-thread flock (nested load/save inside daemon tick must not self-deadlock)."""
    depth = getattr(_lock_state, "depth", 0)
    if depth > 0:
        _lock_state.depth = depth + 1
        try:
            yield
        finally:
            _lock_state.depth -= 1
        return
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        _lock_state.depth = 1
        try:
            yield
        finally:
            _lock_state.depth = 0
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def normalize_path(p: str, repo_root: str = "/opt/HydrogenBot") -> str:
    raw = os.path.normpath(p.strip().rstrip("/"))
    if not os.path.isabs(raw):
        raw = os.path.normpath(os.path.join(repo_root, raw))
    return os.path.realpath(raw)


def paths_overlap(paths_a: List[str], paths_b: List[str]) -> bool:
    """True if any normalized symlink-resolved path in paths_a equals, contains,
    or is inside any path in paths_b."""
    if not paths_a or not paths_b:
        return False
    norm_a = [normalize_path(p) for p in paths_a if p.strip()]
    norm_b = [normalize_path(p) for p in paths_b if p.strip()]
    for a in norm_a:
        for b in norm_b:
            if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
                return True
    return False


_AUTH_HEADER: Optional[str] = None


def _opencode_auth() -> Optional[str]:
    """Basic auth for the local OpenCode v2 service (credentials from state service.json)."""
    global _AUTH_HEADER
    if _AUTH_HEADER is not None:
        return _AUTH_HEADER
    candidates = [
        Path("/home/ubuntu/.local/state/opencode/service.json"),
        Path("/home/ubuntu/.config/opencode/service.json"),
    ]
    for path in candidates:
        try:
            data = json.loads(path.read_text())
            pw = data.get("password")
            if pw:
                token = base64.b64encode(f"opencode:{pw}".encode()).decode()
                _AUTH_HEADER = f"Basic {token}"
                return _AUTH_HEADER
        except Exception:
            continue
    _AUTH_HEADER = ""
    return _AUTH_HEADER


def http_request(method: str, path: str, body: Optional[Dict] = None, timeout: float = 10.0) -> Any:
    """Make HTTP request to OpenCode v2 API (Basic auth)."""
    base = OPENCODE_URL.rstrip("/")
    url = f"{base}{path}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    auth = _opencode_auth()
    if auth:
        headers["Authorization"] = auth
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        log.error("HTTP %s %s failed: %s %s", method, path, e.code, detail)
        raise
    except Exception as exc:
        log.error("HTTP %s %s error: %s", method, path, exc)
        raise


def ensure_session_titled(session_id: str, agent: str, slot_num: int, task_id: str) -> None:
    """Set the session title to '<Greek> [<slot>/24] -- <TASK_ID>'."""
    title = f"{agent} [{slot_num}/24] -- {task_id}"
    try:
        http_request("PATCH", f"/api/session/{session_id}", {"title": title})
    except Exception as exc:
        log.warning("Failed to set title for %s (%s): %s", agent, session_id, exc)


def _dispatch_task(slot: SlotRecord, task: TaskItem) -> None:
    """Dispatch task to agent's persistent OpenCode session via HTTP."""
    if task.status != "READY":
        log.warning("Refusing duplicate dispatch of %s to %s (status=%s, owner=%s)",
                    task.task_id, slot.agent, task.status, task.owner_agent)
        emit_logstream("SLOT_DISPATCH_BLOCKED", agent=slot.agent, task_id=task.task_id,
                       reason="task_not_ready")
        return
    if task.owner_agent and task.owner_agent != slot.agent:
        log.warning("Refusing dispatch of %s to %s (owned by %s)",
                    task.task_id, slot.agent, task.owner_agent)
        emit_logstream("SLOT_DISPATCH_BLOCKED", agent=slot.agent, task_id=task.task_id,
                       reason="owned_by_other_agent", owner_agent=task.owner_agent)
        return
    now = time.time()
    slot.status = "RUNNING"
    slot.current_task_id = task.task_id
    slot.locked_paths = list(task.target_paths)
    slot.started_ts = now
    slot.last_heartbeat_ts = now
    slot.backoff_sec = DEFAULT_BACKOFF_MIN_SEC

    # Prepare worktree on dispatch if not already present
    if slot.worktree_path is None and prepare_lane_worktree is not None:
        try:
            wt = prepare_lane_worktree(slot.agent)
            slot.worktree_path = str(wt)
        except Exception as exc:
            log.warning("Worktree prepare failed for %s: %s", slot.agent, exc)

    task.status = "IN_PROGRESS"
    task.assigned_agent = slot.agent
    task.owner_agent = slot.agent
    task.attempts += 1
    task.updated_ts = now

    persistent_sid = PERSISTENT_SESSIONS.get(slot.agent)
    if not persistent_sid:
        log.error("No persistent session ID for agent %s", slot.agent)
        return

    # Ensure session is titled correctly and top-level
    ensure_session_titled(persistent_sid, slot.agent, slot.slot_id + 1, task.task_id)

    full_prompt = (
        f"[AGENT: {slot.agent} | SLOT: {slot.slot_id + 1}/{MAX_ACTIVE_SLOTS} | TASK: {task.task_id}]\n"
        f"TITLE: {task.title}\n"
        f"LOCKED_PATHS: {json.dumps(task.target_paths)}\n"
        f"WORKTREE: {slot.worktree_path or '/tmp/hb-worktrees/' + slot.agent.lower()}\n"
        f"DIRECTIVE:\n{task.prompt}\n\n"
        f"SHARED PYTEST RUNNER: run focused pytest ONLY via "
        f"`python3 scripts/run_locked_pytest.py --timeout 600 -q <test path>` "
        f"(24-slot sharded pool so lanes run concurrently, per-file dedupe cache; "
        f"never `flock -n`, never bypass the runner, never start retry loops; "
        f"on exit 75 wait and re-run once later).\n"
        f"MANDATORY GIT COMMIT & PUSH: after tests pass, from /opt/HydrogenBot run "
        f"`python3 tools/subagent_commit_push.py --agent {slot.agent} --task-id {task.task_id} --paths <locked path(s)>` "
        f"to stage only your locked paths, commit through the normal hook, fast-forward push origin HEAD:main, "
        f"and verify ls-remote equality. Never stage other lanes' files, never --no-verify, never force-push.\n"
        f"MANDATORY MEMPALACE COMMUNICATION (all agents):\n"
        f"- At start run `python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent {slot.agent.lower()}` and read group chat with "
        f"`python3 /opt/HydrogenBot/scripts/mp_chat.py inbox --agent {slot.agent.lower()} --stream project/opencode-mesh --room chat`.\n"
        f"- Post a claimed/start `status.update` on correlation_id `{task.task_id}` to room `coordination`; "
        f"report blockers/questions/findings immediately and reply on the SAME correlation_id (`mp_chat.py reply`).\n"
        f"- Post concise lane status/findings to the collective group chat via `--stream project/opencode-mesh --room chat --type chat.message` "
        f"(use chat-harness/chat-gpu for task sub-threads).\n"
        f"- On completion post a final `status.update` (and `log-kg` when applicable) to `coordination`, include the exact event id "
        f"with `grep -F \"<exact_event_id>\"` read-back in your summary, then fire the completion hook.\n"
        f"- Append only through MemPalace CLI/mp_chat.py; never raw SQLite; never post raw secrets; bodies <= 4 KB.\n\n"
        f"MANDATORY COMPLETION HOOK: Immediately upon completing this deliverable and logging to "
        f"MemPalace + global logstream, execute `python3 {Path(__file__).resolve()} complete "
        f"--agent {slot.agent} --task-id {task.task_id}` so your warm session immediately chains "
        f"into the next queued task without stopping."
    )

    # Dispatch via OpenCode v2 API: POST /api/session/{id}/prompt
    try:
        http_request("POST", f"/api/session/{persistent_sid}/prompt", {"text": full_prompt})
        slot.session_id = persistent_sid

        emit_logstream(
            "SLOT_DISPATCH",
            agent=slot.agent,
            slot_id=slot.slot_id,
            task_id=task.task_id,
            locked_paths=task.target_paths,
        )
        log.info("Dispatched task %s -> %s (slot %d, session %s)", task.task_id, slot.agent, slot.slot_id, persistent_sid[:12])
    except Exception as exc:
        log.error("Failed to dispatch to %s: %s", slot.agent, exc)
        task.status = "READY"
        task.assigned_agent = None
        task.updated_ts = time.time()
        slot.status = "IDLE"
        slot.current_task_id = None
        slot.locked_paths = []
        slot.stale_polls = 0
        emit_logstream("SLOT_DISPATCH_FAILED", agent=slot.agent, task_id=task.task_id)


class GreekSlotScheduler:
    def __init__(self) -> None:
        self.slots: Dict[str, SlotRecord] = {}
        self.tasks: List[TaskItem] = []
        self.backlog_alert_ts: float = 0.0
        self.running: bool = True

    def load(self) -> None:
        with scheduler_lock():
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
                        worktree_path=data.get("worktree_path"),
                        stale_polls=int(data.get("stale_polls", 0)),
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
                        owner_agent=item.get("owner_agent") or item.get("assigned_agent"),
                        requeue_count=int(item.get("requeue_count", 0)),
                        created_ts=float(item.get("created_ts", time.time())),
                        updated_ts=float(item.get("updated_ts", time.time())),
                        attempts=int(item.get("attempts", 0)),
                    )
                )
            self._dedupe_tasks()
            self._heal_done_slots()

    def _dedupe_tasks(self) -> None:
        """Collapse duplicate task_id records, keeping the most advanced status."""
        rank = {"DONE": 3, "IN_PROGRESS": 2, "READY": 1, "BLOCKED": 0}
        by_id: Dict[str, TaskItem] = {}
        order: List[str] = []
        for task in self.tasks:
            current = by_id.get(task.task_id)
            if current is None:
                by_id[task.task_id] = task
                order.append(task.task_id)
            elif rank.get(task.status, 0) > rank.get(current.status, 0):
                by_id[task.task_id] = task
        self.tasks = [by_id[task_id] for task_id in order]

    def _heal_done_slots(self) -> None:
        """Release slots stuck on a task that is already DONE."""
        done_ids = {t.task_id for t in self.tasks if t.status == "DONE"}
        for slot in self.slots.values():
            if slot.status == "RUNNING" and slot.current_task_id in done_ids:
                log.warning("Clearing finished task %s from RUNNING slot %s",
                            slot.current_task_id, slot.agent)
                slot.status = "IDLE"
                slot.current_task_id = None
                slot.locked_paths = []
                slot.local_exec_held = False
                slot.stale_polls = 0

    def save(self) -> None:
        with scheduler_lock():
            active_count = sum(1 for s in self.slots.values() if s.status == "RUNNING")
            local_exec_count = sum(1 for s in self.slots.values() if s.local_exec_held)
            orch_sid = ""
            try:
                p = Path("/run/hydrogenbot/orchestrator_session_id")
                if p.exists():
                    orch_sid = p.read_text(encoding="utf-8").strip()
            except OSError:
                pass
            if not orch_sid:
                orch_sid = _read_orchestrator_session_id()
            state_payload = {
                "updated_ts": time.time(),
                "max_active_slots": MAX_ACTIVE_SLOTS,
                "orchestrator_session_id": orch_sid,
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

    def select_next_task(self, agent: str,
                         exclude_ids: Optional[Set[str]] = None) -> Optional[TaskItem]:
        done_ids = self.completed_task_ids()
        busy_paths = self.active_locked_paths(exclude_agent=agent)

        # Completion tracking: collect ALL task_ids that are DONE or currently
        # IN_PROGRESS (assigned to any slot, regardless of slot state). This
        # prevents the same task from being dispatched twice even if the owning
        # slot has moved to BACKOFF/IDLE while the task is still IN_PROGRESS.
        assigned_task_ids = set()
        assigned_paths = []
        for slot in self.slots.values():
            if slot.current_task_id:
                assigned_task_ids.add(slot.current_task_id)
                if slot.status == "RUNNING":
                    assigned_paths.extend(slot.locked_paths)
        # Also track tasks marked IN_PROGRESS in the backlog (survives slot resets)
        in_progress_ids = {t.task_id for t in self.tasks if t.status == "IN_PROGRESS"}
        assigned_task_ids |= in_progress_ids

        candidates: List[TaskItem] = []

        for task in self.tasks:
            if task.task_id in done_ids:
                continue
            # Completion tracking: never re-assign a task that is DONE or IN_PROGRESS
            if task.status not in ("READY",):
                continue
            # Never re-assign a task that has an outstanding assignment (assigned_agent set)
            if task.assigned_agent is not None:
                continue
            # Sticky ownership: a dispatched task is retried only by its first agent
            if task.owner_agent and task.owner_agent != agent:
                continue
            if exclude_ids and task.task_id in exclude_ids:
                continue
            # Dedupe: skip if task_id already assigned to any slot or still IN_PROGRESS
            if task.task_id in assigned_task_ids:
                continue
            # Skip paths held by another in-progress task, even across slot status changes
            if paths_overlap(task.target_paths, [
                p for t in self.tasks if t.status == "IN_PROGRESS" for p in t.target_paths
            ]):
                continue
            # Never run two queued tasks for the same path: earlier READY wins
            if any(
                other.task_id != task.task_id
                and other.status in ("IN_PROGRESS", "READY")
                and paths_overlap(task.target_paths, other.target_paths)
                and (
                    other.status == "IN_PROGRESS"
                    or (other.created_ts, other.task_id) < (task.created_ts, task.task_id)
                )
                for other in self.tasks
            ):
                continue
            # Dedupe: skip if paths overlap with any RUNNING slot
            if paths_overlap(task.target_paths, assigned_paths):
                continue
            if any(dep not in done_ids for dep in task.depends_on):
                continue
            # preferred_agent is a priority hint only; any idle agent may take a READY task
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

    def _release_sticky_owner_if_busy_elsewhere(self, task: TaskItem) -> None:
        """Release sticky owner_agent when the owner slot is RUNNING on a different task.

        Keeps sticky ownership when the owner is idle or still holds the same task,
        so the owner can retry it. Releases when the owner is busy elsewhere so any
        idle slot can pick up the requeued task, preventing READY-work starvation
        while idle slots sit empty.
        """
        owner = task.owner_agent
        if not owner:
            return
        owner_slot = self.slots.get(owner)
        if owner_slot is None:
            return
        if owner_slot.status == "RUNNING" and owner_slot.current_task_id != task.task_id:
            task.owner_agent = None

    def complete_and_chain(self, agent: str, task_id: Optional[str] = None) -> None:
        slot = self.slots[agent]
        current_id = slot.current_task_id
        finished_id = task_id or current_id
        if not finished_id:
            return
        matched_current = finished_id == current_id
        for task in self.tasks:
            if task.task_id == finished_id:
                task.status = "DONE"
                task.updated_ts = time.time()

        if not matched_current and current_id:
            log.warning("Late completion for %s by %s; keeping current task %s RUNNING",
                        finished_id, agent, current_id)
            emit_logstream("LATE_TASK_COMPLETE", agent=agent, task_id=finished_id,
                           current_task_id=current_id)
            return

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
                    task.owner_agent = task.owner_agent or agent
                    task.status = "READY"
                    task.assigned_agent = None
                    task.updated_ts = now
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

    def dispatch_to_opencode(self, slot: SlotRecord, task: TaskItem) -> None:
        _dispatch_task(slot, task)

    def poll_session_liveness(self) -> Optional[int]:
        """One lightweight HTTP poll of /api/session/active; refreshes heartbeats for live sessions.
        A session with recent busy activity (< SESSION_IDLE_GRACE_SEC) is also treated as
        alive so an agent waiting on a background shell is not stale-requeued every 5 min.
        Returns None when liveness is unknown (server timeout) so tick skips stale requeue."""
        live = 0
        try:
            payload = http_request("GET", "/api/session/active", timeout=15.0)
            active = payload.get("data", payload) if isinstance(payload, dict) else {}
            recent_ids: Set[str] = set()
            try:
                lp = http_request("GET", "/api/session", timeout=15.0)
                items = lp.get("data", lp) if isinstance(lp, dict) else lp
                if isinstance(items, list):
                    now_ms = time.time() * 1000.0
                    for item in items:
                        if not isinstance(item, dict) or not item.get("id"):
                            continue
                        t = item.get("time") or {}
                        busy_ms = float(t.get("busy") or 0)
                        if busy_ms > 0 and (now_ms - busy_ms) <= SESSION_IDLE_GRACE_SEC * 1000.0:
                            recent_ids.add(str(item["id"]))
            except Exception as exc:
                log.warning("Session list poll failed: %s", exc)
            if isinstance(active, dict):
                now = time.time()
                for slot in self.slots.values():
                    if slot.status != "RUNNING" or not slot.session_id:
                        continue
                    state = active.get(slot.session_id)
                    if state is not None or slot.session_id in recent_ids:
                        slot.last_heartbeat_ts = now
                        slot.stale_polls = 0
                        live += 1
                return live
            return None
        except Exception as exc:
            log.warning("Active-session poll failed (liveness unknown): %s", exc)
            return None

    def reconcile_claim_races(self) -> int:
        """Fix the READY-vs-lane-progress race: a lane claims a task (dispatch sets
        IN_PROGRESS + slot.current_task_id), then a concurrent requeue/stale-copy
        write marks the task READY with assigned_agent cleared while the lane keeps
        working. select_next_task would then re-dispatch the same task/path to
        another idle slot -> duplicate work (GAP107-01 incident). Trust live lane
        progress: restore IN_PROGRESS with the claiming slot as assignee. Returns
        the number of reconciled tasks."""
        claiming = {}
        for slot in self.slots.values():
            if slot.status == "RUNNING" and slot.current_task_id:
                claiming[slot.current_task_id] = slot
        fixed = 0
        for task in self.tasks:
            if task.status != "READY" or task.task_id not in claiming:
                continue
            slot = claiming[task.task_id]
            task.status = "IN_PROGRESS"
            task.assigned_agent = slot.agent
            if not task.owner_agent:
                task.owner_agent = slot.agent
            task.updated_ts = time.time()
            fixed += 1
            log.warning(
                "Reconciled claim race on %s: READY -> IN_PROGRESS for %s",
                task.task_id, slot.agent,
            )
            emit_logstream("TASK_CLAIM_RACE_RECONCILED",
                           task_id=task.task_id, agent=slot.agent)
        return fixed

    def tick(self, max_launches: int = MAX_ACTIVE_SLOTS) -> int:
        now = time.time()
        launched = 0
        self.reconcile_claim_races()
        running_task_ids = {
            s.current_task_id for s in self.slots.values()
            if s.status == "RUNNING" and s.current_task_id
        }
        done_ids = {t.task_id for t in self.tasks if t.status == "DONE"}
        requeued_ids: Set[str] = set()
        for task in self.tasks:
            if task.status == "IN_PROGRESS" and task.task_id not in running_task_ids and task.task_id not in done_ids:
                task.assigned_agent = None
                if task.requeue_count >= MAX_TASK_REQUEUES:
                    task.status = "BLOCKED"
                    task.updated_ts = now
                    self._release_sticky_owner_if_busy_elsewhere(task)
                    log.warning("Blocked orphaned task %s after %d requeues",
                                task.task_id, task.requeue_count)
                    emit_logstream("TASK_BLOCKED_MAX_REQUEUES", task_id=task.task_id)
                    continue
                task.requeue_count += 1
                task.status = "READY"
                task.assigned_agent = None
                task.updated_ts = now
                self._release_sticky_owner_if_busy_elsewhere(task)
                requeued_ids.add(task.task_id)
                log.warning("Re-queued orphaned IN_PROGRESS task %s", task.task_id)
                emit_logstream("TASK_ORPHAN_REQUEUED", task_id=task.task_id)

        live = self.poll_session_liveness()
        liveness_known = live is not None

        for slot in self.slots.values():
            if slot.status == "BACKOFF" and now >= slot.backoff_until_ts:
                slot.status = "IDLE"
                emit_logstream("SLOT_BACKOFF_RECOVERED", agent=slot.agent)

            if (
                liveness_known
                and slot.status == "RUNNING"
                and slot.last_heartbeat_ts > 0
                and (now - slot.last_heartbeat_ts) > HEARTBEAT_STALE_SEC
                and (now - slot.started_ts) > TASK_ORPHAN_SEC
            ):
                slot.stale_polls += 1
                if slot.stale_polls < STALE_REQUEUE_CONFIRM_POLLS:
                    continue
                log.warning("Stale heartbeat on %s; re-queuing task %s", slot.agent, slot.current_task_id)
                if slot.current_task_id:
                    for task in self.tasks:
                        if task.task_id == slot.current_task_id and task.status == "IN_PROGRESS":
                            if task.requeue_count >= MAX_TASK_REQUEUES:
                                task.status = "BLOCKED"
                                task.assigned_agent = None
                                task.updated_ts = now
                                self._release_sticky_owner_if_busy_elsewhere(task)
                                emit_logstream("TASK_BLOCKED_MAX_REQUEUES", task_id=task.task_id)
                            else:
                                task.requeue_count += 1
                                task.status = "READY"
                                task.assigned_agent = None
                                task.updated_ts = now
                                self._release_sticky_owner_if_busy_elsewhere(task)
                                requeued_ids.add(task.task_id)
                slot.status = "IDLE"
                slot.current_task_id = None
                slot.locked_paths = []
                slot.local_exec_held = False
                slot.stale_polls = 0
                emit_logstream("SLOT_STALE_RECOVERED", agent=slot.agent)

        idle_slots = sorted(
            [s for s in self.slots.values() if s.status == "IDLE"],
            key=lambda s: (s.tasks_completed, s.slot_id),
        )

        for slot in idle_slots:
            if launched >= max_launches:
                break
            next_task = self.select_next_task(slot.agent, exclude_ids=requeued_ids)
            if next_task is None:
                continue
            self.dispatch_to_opencode(slot, next_task)
            launched += 1
            # Jittered staggering to avoid thundering herd
            time.sleep(random.uniform(0.15, 0.40))

        idle_depth = sum(1 for s in self.slots.values() if s.status == "IDLE")
        ready_depth = sum(1 for t in self.tasks if t.status == "READY")
        # Only alert when idle slots actually have no ready work, and at most once
        # per 10 minutes, so busy saturated swarms do not spam refill requests.
        if idle_depth > 0 and ready_depth < idle_depth and (now - self.backlog_alert_ts) > 600.0:
            self.backlog_alert_ts = now
            emit_logstream(
                "BACKLOG_REFILL_NEEDED",
                ready_tasks=ready_depth,
                target_depth=MAX_ACTIVE_SLOTS,
                idle_slots=idle_depth,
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
        ready_sent = False
        for wave in range(0, MAX_ACTIVE_SLOTS, WAVE_SIZE):
            if not self.running:
                break
            with scheduler_lock():
                self.load()
                self.tick(max_launches=WAVE_SIZE)
                self.save()
            log.info("Wave %d/%d dispatched", (wave // WAVE_SIZE) + 1, MAX_ACTIVE_SLOTS // WAVE_SIZE)
            if not ready_sent:
                sd_notify(b"READY=1")
                ready_sent = True
            sd_notify(b"WATCHDOG=1")
            time.sleep(WAVE_INTERVAL_SEC)

        while self.running:
            try:
                with scheduler_lock():
                    self.load()
                    self.tick(max_launches=MAX_ACTIVE_SLOTS)
                    self.save()
            except Exception as exc:
                log.exception("Scheduler tick error: %s", exc)
            sd_notify(b"WATCHDOG=1")
            time.sleep(POLL_INTERVAL_SEC)
        sd_notify(b"STOPPING=1")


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

    # SLOT_YIELD: agent yields its VPS slot (async cloud dispatch)
    p_yield = sub.add_parser("yield", help="Yield active slot for async cloud dispatch (SLOT_YIELD)")
    p_yield.add_argument("--agent", required=True, choices=GREEK_AGENTS)
    p_yield.add_argument("--provider", default="github-mcp")
    p_yield.add_argument("--ref", required=True, help="Cloud ref e.g. scienceguy/HydrogenBot#42")

    # SLOT_WAKE: wake a yielded lane when cloud PR is ready
    p_wake = sub.add_parser("wake", help="Poll cloud yield state and wake ready lanes (SLOT_WAKE)")
    p_wake.add_argument("--agent", default=None, choices=GREEK_AGENTS, help="Specific agent to wake; omit to poll all")

    # SLOT_RESUME: resume a yielded lane (prepare worktree + slot)
    p_resume = sub.add_parser("resume", help="Resume a yielded lane: prepare worktree + slot (SLOT_RESUME)")
    p_resume.add_argument("--agent", required=True, choices=GREEK_AGENTS)

    # SLOT_COMPACT: cleanup worktree on compaction
    p_compact = sub.add_parser("compact", help="Cleanup worktree on compaction (SLOT_COMPACT)")
    p_compact.add_argument("--agent", required=True, choices=GREEK_AGENTS)

    # SLOT_RELEASE: full cleanup including branch deletion
    p_release = sub.add_parser("release", help="Full worktree + branch cleanup (SLOT_RELEASE)")
    p_release.add_argument("--agent", required=True, choices=GREEK_AGENTS)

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
            if any(t.task_id == args.task_id for t in sched.tasks):
                log.warning("Duplicate task_id %s ignored; not appending", args.task_id)
            elif any(
                any(normalize_path(p) == normalize_path(q)
                    for p in t.target_paths for q in args.paths)
                or (t.status in ("READY", "IN_PROGRESS")
                    and paths_overlap(t.target_paths, args.paths))
                for t in sched.tasks
            ):
                log.warning("Duplicate/overlapping task paths for %s ignored; not appending", args.task_id)
            else:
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
        elif args.cmd == "yield":
            # SLOT_YIELD: cleanup worktree + record cloud yield + release slot
            cym = CloudYieldManager()
            entry = cym.record_slot_yield(args.agent, args.provider, args.ref)
            if cleanup_lane_worktree is not None:
                cleanup_lane_worktree(args.agent, delete_branch=False)
            slot = sched.slots[args.agent]
            slot.status = "IDLE"
            slot.current_task_id = None
            slot.locked_paths = []
            slot.local_exec_held = False
            slot.worktree_path = None
            emit_logstream("SLOT_YIELD", agent=args.agent, provider=entry.provider, ref=args.ref)
            print(json.dumps({"yielded": True, "agent": args.agent, "provider": entry.provider, "ref": args.ref}, indent=2))
        elif args.cmd == "wake":
            # SLOT_WAKE: poll cloud yield state, prepare worktrees for ready lanes
            cym = CloudYieldManager()
            ready = cym.poll_and_collect_wake_candidates()
            if args.agent:
                ready = [r for r in ready if r.agent.lower() == args.agent.lower()]
            woken = []
            for entry in ready:
                agent = entry.agent.capitalize() if entry.agent in [a.lower() for a in GREEK_AGENTS] else entry.agent
                # Find the properly capitalized agent name
                agent_cap = None
                for a in GREEK_AGENTS:
                    if a.lower() == entry.agent.lower():
                        agent_cap = a
                        break
                if agent_cap is None:
                    continue
                if prepare_lane_worktree is not None:
                    wt = prepare_lane_worktree(agent_cap)
                    sched.slots[agent_cap].worktree_path = str(wt)
                cym.clear_resumed_lane(entry.agent)
                emit_logstream("SLOT_WAKE", agent=agent_cap, ref=entry.ref)
                woken.append({"agent": agent_cap, "ref": entry.ref, "worktree": str(WT_ROOT / entry.agent)})
            print(json.dumps({"woken": woken}, indent=2))
        elif args.cmd == "resume":
            # SLOT_RESUME: prepare worktree + resume slot
            agent_cap = None
            for a in GREEK_AGENTS:
                if a.lower() == args.agent.lower():
                    agent_cap = a
                    break
            if agent_cap is None:
                agent_cap = args.agent
            if prepare_lane_worktree is not None:
                wt = prepare_lane_worktree(agent_cap)
                sched.slots[agent_cap].worktree_path = str(wt)
            sched.slots[agent_cap].status = "IDLE"
            cym = CloudYieldManager()
            cym.clear_resumed_lane(agent_cap)
            emit_logstream("SLOT_RESUME", agent=agent_cap, worktree=str(WT_ROOT / args.agent.lower()))
            print(json.dumps({"resumed": True, "agent": agent_cap, "worktree": str(WT_ROOT / args.agent.lower())}, indent=2))
        elif args.cmd == "compact":
            # SLOT_COMPACT: cleanup worktree on compaction
            if cleanup_lane_worktree is not None:
                cleanup_lane_worktree(args.agent, delete_branch=False)
            slot = sched.slots[args.agent]
            slot.worktree_path = None
            emit_logstream("SLOT_COMPACT", agent=args.agent)
            print(json.dumps({"compacted": True, "agent": args.agent}, indent=2))
        elif args.cmd == "release":
            # SLOT_RELEASE: full cleanup including branch deletion
            if cleanup_lane_worktree is not None:
                cleanup_lane_worktree(args.agent, delete_branch=True)
            slot = sched.slots[args.agent]
            slot.worktree_path = None
            slot.status = "IDLE"
            slot.current_task_id = None
            slot.locked_paths = []
            slot.local_exec_held = False
            emit_logstream("SLOT_RELEASE", agent=args.agent)
            print(json.dumps({"released": True, "agent": args.agent}, indent=2))
        sched.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())