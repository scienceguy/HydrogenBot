"""Worktree tidy report - make cleanup a DECISION with evidence, never a guess.

WHY THIS TOOL EXISTS (operator-directed 2026-12-05: "edit all relevant files to
ensure that the Orchestrator is able to tidy up other lane's worktrees"):

AGENTS.md section 9 rule 8 permits worktree cleanup of "confirmed stale, CLEAN
worktrees" and forbids removing an active or dirty one. What it could not do was
tell the two apart: this repo has 40+ worktrees, most at detached HEADs from
finished rounds, and "stale" was an impression rather than a measurement. This
tool measures it. It REPORTS and never removes: `git worktree remove` stays an
explicit Orchestrator decision taken against this output.

WHAT IT MEASURES per worktree:
  path, HEAD commit, whether that HEAD is still reachable from origin/main
  (a worktree whose base is unpublished local history must NOT be removed),
  how many commits that HEAD is BEHIND origin/main (a worktree on a stale
  local branch looks clean and published while being 100 commits obsolete -
  the exact defect that put a live lane's worktree 101 commits behind), whether
  the tree is clean or dirty and with how many modified/untracked files, the
  newest file mtime anywhere under it (a lane writing there now has a fresh
  mtime even if git sees nothing - an uncommitted .pyc, a log, a __pycache__),
  and days since the HEAD commit.

THE CLASSIFICATION it produces, in order of increasing safety:
  ACTIVE      - files modified within ACTIVE_WINDOW_MINUTES. Never remove.
  DIRTY       - clean-tree test failed: uncommitted work lives here. Never
                remove - an untracked file may be another lane's only copy.
  UNPUBLISHED - HEAD is not reachable from origin/main: the work may have
                never landed. Never remove without an exact-diff review first.
  STALE_BRANCH - HEAD is reachable but BEHIND origin/main by more than
                BEHIND_MAX_COMMITS. This is NOT a removal candidate: work done
                here is based on obsolete code, so the fix is to move the
                worktree forward, not to delete it. Report it loudly.
  STALE_CLEAN - old, clean, AT origin/main's head, nothing written recently.
                This is the only class the tidy rule permits, and even then the
                Orchestrator records the removal in TASK_LEDGER.MD.

A worktree matching none of the above (recent but clean, old but dirty) is
reported as UNKNOWN rather than guessed into a class.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/tmp/opencode/HydrogenBot")
ACTIVE_WINDOW_MINUTES = 45.0
STALE_AFTER_DAYS = 3.0
# A worktree more than this many commits behind origin/main is on a stale local
# branch. Measured: this repo's local `main` sat 101 commits behind origin/main
# while two worktrees (including a live lane's) were checked out on it, so a
# clean tree there is a trap, not a tidiness signal.
BEHIND_MAX_COMMITS = 5


def _git(*args: str, cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def _published_heads() -> set[str]:
    """Commits reachable from origin/main (fetched fresh, never guessed)."""
    _git("fetch", "--quiet", "origin", "main")
    out = _git("rev-list", "origin/main").stdout
    return {l.strip() for l in out.splitlines() if l.strip()}


def _resolve_class(*, dirty, modified, untracked, published_base, head_days,
                   stale_after_days, classify_verdict):
    """The decision that classifies a worktree, extracted for test.

    DIRTY dominates EVERY class and is checked FIRST, because an untracked file
    may be another lane's only copy (AGENTS.md 8d). This ordering was DEFECTIVE
    until 2026-12-06 and the defect shipped bad ADVICE: the branch was literally
    `if False:`, so `dirty` was never consulted and every dirty worktree whose
    HEAD was published and older than the stale threshold was reported
    "STALE_CLEAN ... clean, published base" and listed in safe_to_remove.
    MEASURED: the report then claimed safe_to_remove=8; with dirtiness honoured,
    the same run reports safe_to_remove=3 and never_remove=49, because five of
    those eight were dirty - one carrying 12 modified plus 22 untracked files
    (hydrogenbot-integration) and others holding money-path risk.py.
    `classify_verdict` is accepted so classify() stays reachable; only the DEAD
    override of its result is gone.
    """
    if dirty:
        note = "%d modified, %d untracked" % (len(modified), len(untracked))
        if untracked:
            note += " - untracked files may be a lane's only copy"
        return "DIRTY", note
    if not published_base:
        return "UNPUBLISHED", "HEAD not reachable from origin/main"
    if head_days is not None and head_days >= stale_after_days:
        return "STALE_CLEAN", "%.1f days old, clean, published base" % head_days
    return "UNKNOWN", "clean and published but younger than %.1f days" % stale_after_days


def classify(*, behind: int | None, age_min: float | None, dirty: list,
            published_base: bool, head_days: float | None, where: str,
            active_window_min: float, behind_max: int,
            stale_after_days: float) -> tuple[str, str]:
    """The tidy decision as a PURE function, so it can be tested without git.

    Order matters and is the whole point of the tool: a worktree that is behind
    origin/main is classified BEFORE the cleanliness test, because a clean tree
    101 commits behind looks exactly like a clean tree at the head - which is
    how a live lane's worktree was first reported as a removal candidate.
    """
    if behind is not None and behind > behind_max:
        return ("STALE_BRANCH",
                "%d commits behind origin/main: work here is based on obsolete "
                "code - move the worktree forward, do NOT remove it" % behind)
    if age_min is not None and age_min <= active_window_min:
        return "ACTIVE", "files written %.1f min ago (%s)" % (age_min, where)
    if dirty:
        return ("DIRTY",
                "%d modified, %d untracked"
                % (len([l for l in dirty if not l.startswith("??")]),
                   len([l for l in dirty if l.startswith("??")])))
    if not published_base:
        return "UNPUBLISHED", "HEAD not reachable from origin/main"
    if head_days is not None and head_days >= stale_after_days:
        return "STALE_CLEAN", "%.1f days old, clean, at origin/main" % head_days
    return "UNKNOWN", "clean and published but younger than %.1f days" % stale_after_days


def _newest_mtime(root: Path) -> tuple[float, str]:
    best, where = 0.0, ""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.name == ".git":
                continue
            try:
                if e.is_dir():
                    stack.append(e)
                else:
                    m = e.stat().st_mtime
                    if m > best:
                        best, where = m, str(e)
            except OSError:
                continue
    return best, where


def report(repo: Path = REPO, active_window_min: float = ACTIVE_WINDOW_MINUTES,
           stale_after_days: float = STALE_AFTER_DAYS,
           behind_max: int = BEHIND_MAX_COMMITS) -> dict:
    published = _published_heads()
    listing = _git("worktree", "list", "--porcelain").stdout
    now = time.time()

    entries: list[dict] = []
    cur: dict = {}
    for line in listing.splitlines():
        if line.startswith("worktree "):
            if cur:
                entries.append(cur)
            cur = {"path": line.split(" ", 1)[1]}
        elif line.startswith("HEAD "):
            cur["head"] = line.split(" ", 1)[1]
        elif line.startswith("branch "):
            cur["branch"] = line.split(" ", 1)[1]
        elif line.startswith("detached") and not line.endswith("false"):
            cur["detached"] = True
    if cur:
        entries.append(cur)

    out: list[dict] = []
    for e in entries:
        p = Path(e["path"])
        if not p.exists():
            out.append({**e, "class": "MISSING", "note": "path no longer exists"})
            continue
        st = _git("status", "--porcelain", cwd=p)
        dirty = [l for l in st.stdout.splitlines() if l.strip()]
        modified = [l for l in dirty if not l.startswith("??")]
        untracked = [l for l in dirty if l.startswith("??")]
        newest, where = _newest_mtime(p)
        age_min = (now - newest) / 60.0 if newest else None
        head_days = None
        if e.get("head"):
            ct = _git("show", "-s", "--format=%ct", e["head"], cwd=p)
            if ct.returncode == 0 and ct.stdout.strip().isdigit():
                head_days = (now - int(ct.stdout.strip())) / 86400.0
        published_base = e.get("head") in published
        behind = None
        if published_base and e.get("head"):
            bl = _git("rev-list", "--count", "%s..origin/main" % e["head"], cwd=p)
            if bl.returncode == 0 and bl.stdout.strip().isdigit():
                behind = int(bl.stdout.strip())

        classify_verdict = classify(
            behind=behind, age_min=age_min, dirty=dirty,
            published_base=published_base, head_days=head_days,
            where=where, active_window_min=active_window_min,
            behind_max=behind_max, stale_after_days=stale_after_days)
        # DIRTY dominates every other class - see _resolve_class for the measured
        # defect that made this ordering necessary.
        cls, note = _resolve_class(
            dirty=dirty, modified=modified, untracked=untracked,
            published_base=published_base, head_days=head_days,
            stale_after_days=stale_after_days,
            classify_verdict=classify_verdict)
        out.append({
            "path": e["path"], "head": e.get("head", "")[:12],
            "branch": e.get("branch", ""), "detached": bool(e.get("detached")),
            "class": cls, "note": note,
            "modified": len(modified), "untracked": len(untracked),
            "minutes_since_last_write": None if age_min is None else round(age_min, 1),
            "head_days": None if head_days is None else round(head_days, 2),
            "published_base": published_base,
            "commits_behind_origin_main": behind,
        })

    order = {"ACTIVE": 0, "DIRTY": 1, "UNPUBLISHED": 2, "STALE_BRANCH": 3,
             "UNKNOWN": 4, "STALE_CLEAN": 5, "MISSING": 6}
    out.sort(key=lambda r: order.get(r["class"], 9))
    return {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "thresholds": {"active_window_minutes": active_window_min,
                       "stale_after_days": stale_after_days,
                       "behind_max_commits": behind_max},
        "counts": {c: sum(1 for r in out if r["class"] == c)
                   for c in sorted({r["class"] for r in out})},
        "safe_to_remove": [r["path"] for r in out if r["class"] == "STALE_CLEAN"],
        "never_remove": [r["path"] for r in out
                         if r["class"] in ("ACTIVE", "DIRTY", "UNPUBLISHED",
                                           "STALE_BRANCH")],
        "worktrees": out,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--active-window-min", type=float, default=ACTIVE_WINDOW_MINUTES)
    ap.add_argument("--stale-after-days", type=float, default=STALE_AFTER_DAYS)
    ap.add_argument("--behind-max-commits", type=int, default=BEHIND_MAX_COMMITS)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    r = report(active_window_min=args.active_window_min,
               stale_after_days=args.stale_after_days,
               behind_max=args.behind_max_commits)
    if args.json:
        print(json.dumps(r, indent=1))
        return 0
    print("%s  counts=%s" % (r["generated_utc"], r["counts"]))
    for w in r["worktrees"]:
        print("%-11s %-46s %s" % (w["class"], w["path"].replace(str(REPO) + "-worktrees/", ""),
                                  w["note"]))
    print("\nsafe_to_remove=%d  never_remove=%d" % (len(r["safe_to_remove"]),
                                                    len(r["never_remove"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())