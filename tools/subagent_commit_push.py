#!/usr/bin/env python3
"""Stage ONLY a subagent task's locked paths, commit, fast-forward push, verify.

Usage:
    python3 tools/subagent_commit_push.py --agent alpha --task-id GAP57-01 \
        --paths tests/test_gap57_01_foo.py [more paths...] [--message "..."]

Rules enforced here:
- The index must be clean before staging (never mix another lane's files).
- Only the given --paths are staged; if anything else is staged, abort.
- Commit runs through the normal pre-commit hook (never --no-verify).
- Push is fast-forward only (origin/main must be an ancestor of HEAD) and is
  followed by a git ls-remote equality check. Never force-push.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path("/opt/HydrogenBot")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(REPO), capture_output=True, text=True)


def _emit(payload: dict) -> int:
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload.get("ok") else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent", required=True)
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--paths", nargs="+", required=True)
    ap.add_argument("--message", default=None)
    a = ap.parse_args(argv)

    rel: list[str] = []
    for raw in a.paths:
        p = Path(raw)
        if p.is_absolute():
            try:
                p = p.resolve().relative_to(REPO)
            except ValueError:
                return _emit({"ok": False, "error": "path outside repo: %s" % raw})
        rel.append(p.as_posix().lstrip("./"))

    staged_before = [s for s in _run(["git", "diff", "--cached", "--name-only"]).stdout.splitlines() if s.strip()]
    if staged_before:
        return _emit({"ok": False, "error": "index not clean; refusing to mix staged files",
                      "staged": staged_before})

    status = _run(["git", "status", "--porcelain", "--", *rel]).stdout.strip()
    if not status:
        return _emit({"ok": True, "no_changes": True, "paths": rel})

    for p in rel:
        r = _run(["git", "add", "--", p])
        if r.returncode != 0:
            return _emit({"ok": False, "error": "git add failed: %s" % r.stderr.strip()})

    staged = [s for s in _run(["git", "diff", "--cached", "--name-only"]).stdout.splitlines() if s.strip()]
    extra = [s for s in staged if s not in rel]
    if extra or not staged:
        return _emit({"ok": False, "error": "staged set does not match locked paths",
                      "staged": staged, "paths": rel})

    msg = a.message or ("test(%s): add %s" % (a.task_id, ", ".join(rel)))
    c = _run(["git", "commit", "-m", msg])
    if c.returncode != 0:
        return _emit({"ok": False, "error": "commit failed (pre-commit hook or git error)",
                      "stdout": c.stdout[-2000:], "stderr": c.stderr[-2000:]})

    head = _run(["git", "rev-parse", "HEAD"]).stdout.strip()
    ls = _run(["git", "ls-remote", "origin", "refs/heads/main"])
    if ls.returncode != 0 or not ls.stdout.strip():
        return _emit({"ok": False, "error": "git ls-remote origin failed", "stderr": ls.stderr[-1000:],
                      "commit": head})
    remote_sha = ls.stdout.split()[0]

    if remote_sha:
        ff = _run(["git", "merge-base", "--is-ancestor", remote_sha, head])
        if ff.returncode != 0:
            return _emit({"ok": False, "error": "non-fast-forward: origin/main is not an ancestor of HEAD; pull/rebase then retry",
                          "origin_main": remote_sha, "commit": head})

    p = _run(["git", "push", "origin", "HEAD:main"])
    if p.returncode != 0:
        return _emit({"ok": False, "error": "push failed", "stderr": p.stderr[-2000:], "commit": head})

    ls2 = _run(["git", "ls-remote", "origin", "refs/heads/main"])
    remote2 = ls2.stdout.split()[0] if ls2.stdout.strip() else ""
    ok = remote2 == head
    return _emit({"ok": ok, "agent": a.agent, "task_id": a.task_id, "commit": head,
                  "origin_main": remote2, "pushed": ok, "paths": rel})


if __name__ == "__main__":
    sys.exit(main())
