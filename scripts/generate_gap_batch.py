#!/usr/bin/env python3
"""Generate path-isolated GAP audit tasks and optionally enqueue them.

Selects tracked Python modules that still have public top-level symbols not
referenced by any test file, emits one unique test-path task per module, and
refuses any task whose id or target path is already present or overlaps a
RUNNING slot's locked paths.

Usage:
    python3 scripts/generate_gap_batch.py --count 24            # dry-run JSON
    python3 scripts/generate_gap_batch.py --count 24 --enqueue  # append+sched
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO))

EXCLUDE_DIRS = {
    "tests", ".git", ".venv", "venv", "node_modules", "data",
    "local_data", "docs", "deploy", ".opencode", "legacy",
    "research_prototypes",
}


def _tracked_py_files() -> list[Path]:
    r = subprocess.run(["git", "ls-files", "*.py"], cwd=str(REPO),
                       capture_output=True, text=True)
    files = []
    for line in r.stdout.splitlines():
        p = Path(line.strip())
        if not p.name or p.name == "__init__.py":
            continue
        if p.name.startswith("test_") or p.name.endswith("_test.py"):
            continue
        if any(part in EXCLUDE_DIRS for part in p.parts):
            continue
        if p.exists():
            files.append(p)
    return files


def _public_symbols(src: str) -> list[str]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                out.append(node.name)
    return out


def _normalize(path: str) -> str:
    raw = os.path.normpath(path.strip().rstrip("/"))
    if not os.path.isabs(raw):
        raw = os.path.normpath(os.path.join(str(REPO), raw))
    return os.path.realpath(raw)


def _overlaps(paths_a: list[str], paths_b: list[str]) -> bool:
    na = [_normalize(p) for p in paths_a if p.strip()]
    nb = [_normalize(p) for p in paths_b if p.strip()]
    for a in na:
        for b in nb:
            if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
                return True
    return False


def _next_batch(tasks: list[dict]) -> int:
    nums = []
    for t in tasks:
        m = re.match(r"GAP(\d+)-", str(t.get("task_id", "")))
        if m:
            nums.append(int(m.group(1)))
    return (max(nums) + 1) if nums else 1


def _agent_order() -> list[str]:
    from scheduler.greek_slot_scheduler import GREEK_AGENTS
    idle_first: list[str] = []
    state_path = REPO / "scheduler" / "scheduler_state.json"
    try:
        slots = json.loads(state_path.read_text(encoding="utf-8")).get("slots", {})
        idle = {a for a, s in slots.items() if s.get("status") == "IDLE"}
        idle_first = [a for a in GREEK_AGENTS if a in idle]
    except (OSError, json.JSONDecodeError):
        pass
    rest = [a for a in GREEK_AGENTS if a not in idle_first]
    return idle_first + rest


def generate(count: int, batch: int | None = None) -> list[dict]:
    backlog = json.loads((REPO / "scheduler" / "task_backlog.json").read_text(encoding="utf-8"))
    tasks = backlog.get("tasks", []) if isinstance(backlog, dict) else backlog
    existing_ids = {str(t.get("task_id")) for t in tasks}
    existing_paths = [p for t in tasks for p in (t.get("target_paths") or [])]
    active_paths = [
        p for t in tasks if t.get("status") in ("READY", "IN_PROGRESS")
        for p in (t.get("target_paths") or [])
    ]
    active_sources = set()
    for t in tasks:
        if t.get("status") in ("READY", "IN_PROGRESS", "BLOCKED"):
            for m in re.finditer(r"Target scope:\s*(\S+)", t.get("prompt", "")):
                active_sources.add(m.group(1).rstrip("."))
    try:
        state = json.loads((REPO / "scheduler" / "scheduler_state.json").read_text(encoding="utf-8"))
        for s in state.get("slots", {}).values():
            if s.get("status") == "RUNNING":
                active_paths.extend(s.get("locked_paths") or [])
    except (OSError, json.JSONDecodeError):
        pass

    tests_text = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in (REPO / "tests").glob("test_*.py")
    )

    ranked = []
    for p in _tracked_py_files():
        try:
            src = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        symbols = _public_symbols(src)
        missing = [s for s in symbols if s not in tests_text]
        if missing:
            ranked.append((len(missing), str(p), missing))
    ranked.sort(key=lambda x: (-x[0], x[1]))

    batch = batch or _next_batch(tasks)
    agents = _agent_order()
    out: list[dict] = []
    seq = 1
    used_sources: set[str] = set()
    for _, src, missing in ranked:
        if len(out) >= count:
            break
        if src in used_sources or src in active_sources:
            continue
        stem = Path(src).stem.lower()
        slug = re.sub(r"[^a-z0-9]+", "_", stem).strip("_") or "module"
        tid = f"GAP{batch:02d}-{seq:02d}"
        test_path = f"tests/test_gap{batch:02d}_{seq:02d}_gap{batch:02d}_{slug}.py"
        if (
            tid in existing_ids
            or any(_normalize(test_path) == _normalize(p) for p in existing_paths)
            or (REPO / test_path).exists()
            or _overlaps([test_path], active_paths)
        ):
            continue
        agent = agents[(seq - 1) % len(agents)]
        symbols = ", ".join(missing[:6])
        prompt = (
            f"{tid} DRY-only audit task. Author unit tests verifying {src}: "
            f"focus on public symbols not yet referenced by tests ({symbols}). "
            f"Cover core logic, boundaries, malformed/empty input, pure/mocked fixtures. "
            f"Target scope: {src}. Write only {test_path} (unique isolated path). "
            f"Use pure/mocked fixtures; no live network, keys, services, or production source edits. "
            f"Run via python3 scripts/run_locked_pytest.py --timeout 600 -q {test_path}; "
            f"commit/push only that path via python3 tools/subagent_commit_push.py "
            f"--agent {agent} --task-id {tid} --paths {test_path}. "
            f"Post claimed/finding/completion status.update to MemPalace coordination with "
            f"exact event-id read-back via grep -F, then fire the scheduler completion hook."
        )
        out.append({
            "task_id": tid,
            "title": f"Gap{batch:02d} audit test: {slug}",
            "prompt": prompt,
            "priority": 50,
            "preferred_agent": agent,
            "target_paths": [test_path],
        })
        existing_ids.add(tid)
        existing_paths.append(test_path)
        active_paths.append(test_path)
        used_sources.add(src)
        seq += 1
    return out


def enqueue(tasks: list[dict]) -> dict:
    sys.path.insert(0, str(REPO / "scheduler"))
    import greek_slot_scheduler as gss

    added, skipped = [], []
    with gss.scheduler_lock():
        sched = gss.GreekSlotScheduler()
        sched.load()
        for t in tasks:
            if any(x.task_id == t["task_id"] for x in sched.tasks):
                skipped.append(t["task_id"])
                continue
            if any(_normalize(p) == _normalize(q)
                   for x in sched.tasks for p in x.target_paths
                   for q in t["target_paths"]):
                skipped.append(t["task_id"])
                continue
            if any(x.status in ("READY", "IN_PROGRESS")
                   and _overlaps(x.target_paths, t["target_paths"])
                   for x in sched.tasks):
                skipped.append(t["task_id"])
                continue
            sched.tasks.append(gss.TaskItem(
                task_id=t["task_id"], title=t["title"], prompt=t["prompt"],
                priority=t.get("priority", 50),
                preferred_agent=t.get("preferred_agent"),
                target_paths=list(t["target_paths"]),
            ))
            added.append(t["task_id"])
        sched.tick(max_launches=gss.MAX_ACTIVE_SLOTS)
        sched.save()
    return {"added": added, "skipped": skipped}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--count", type=int, default=24)
    ap.add_argument("--batch", type=int, default=None)
    ap.add_argument("--enqueue", action="store_true")
    ap.add_argument("--self-check", action="store_true",
                    help="verify unique ids/paths/non-overlap and exit")
    a = ap.parse_args(argv)
    tasks = generate(a.count, a.batch)
    if a.self_check:
        ids = [t["task_id"] for t in tasks]
        paths = [p for t in tasks for p in t["target_paths"]]
        ok = (len(ids) == len(set(ids)) == len(paths) == len(set(paths))
              and not any(_overlaps([p], paths[:i]) for i, p in enumerate(paths)))
        print(json.dumps({"self_check": bool(ok), "count": len(tasks)}, indent=2))
        return 0 if ok else 3
    if a.enqueue:
        print(json.dumps(enqueue(tasks), indent=2))
    else:
        print(json.dumps({"count": len(tasks), "tasks": tasks}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
