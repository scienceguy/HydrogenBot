#!/usr/bin/env python3
"""Produce the rule-4c consolidation package for a worktree's work: read-only.

Why this exists: consolidating a lane's delivered worktree into the main tree (AGENTS.md 4c)
required the Orchestrator to hand-roll the audit - diff the worktree, read it line by line,
enumerate the swept set, sha256 every file, and re-derive each piece by hand for every
consolidation. That is exactly the kind of repeated multi-step work a tool should own, and
hand-rolling it is how a swept set goes unenumerated.

This tool produces the PACKAGE and nothing else. It never stages, never commits, never writes
to either tree, and never runs a destructive git command (no stash, reset, checkout --, clean,
gc or prune). It reports, for the named worktree and paths:

  * the tree state (HEAD, whether it equals origin/main, dirty counts)
  * per file: the diff or the copy-out, with its sha256
  * the swept set, enumerated by path, exactly as a commit message needs it
  * the aggregate diff sha256, so the Orchestrator's approval record can bind it

What it deliberately does NOT decide: whether the work is wanted, or which paths belong in one
commit. That is the Orchestrator's 4c judgment, and a tool that guessed would be publishing a
decision it cannot defend.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _git(*args: str, cwd: Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run(["git"] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, errors="replace")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def worktree_state(wt: Path) -> dict:
    head = _git("rev-parse", "HEAD", cwd=wt).stdout.strip()
    remote = _git("ls-remote", "origin", "main", cwd=wt).stdout.split("\t")[0].strip()
    st = _git("status", "--porcelain", cwd=wt).stdout.splitlines()
    untracked = [l[3:] for l in st if l.startswith("?? ")]
    modified = [l[3:] for l in st if not l.startswith("?? ")]
    return {"head": head, "remote": remote, "equals_origin_main": head == remote,
            "modified": modified, "untracked": untracked,
            "dirty": len(modified) + len(untracked)}


def package(wt: Path, dest: Path, paths: list[str] | None) -> dict:
    state = worktree_state(wt)
    wanted = paths if paths else state["modified"]
    base = dest / (wt.name or "root")
    if base.exists():
        shutil.rmtree(base)  # the DESTINATION, never a worktree
    rows, total_bytes = [], 0
    for rel in wanted:
        src = wt / rel
        if not src.is_file() or src.is_symlink():
            rows.append((rel, "MISSING_OR_NOT_A_FILE", ""))
            continue
        text = src.read_text(encoding="utf-8", errors="replace")
        # The diff against the worktree's OWN HEAD is the honest shape: it says
        # what changed in this tree, not what a cherry-pick would do.
        d = _git("diff", "HEAD", "--", rel, cwd=wt)
        if d.stdout.strip():
            (base / "diffs").mkdir(parents=True, exist_ok=True)
            (base / "diffs" / (rel.replace("/", "_") + ".diff")).write_text(
                d.stdout, encoding="utf-8")
            total_bytes += len(d.stdout.encode("utf-8"))
            rows.append((rel, "MODIFIED", _sha256_text(d.stdout)))
        else:
            rows.append((rel, "UNCHANGED_IN_WORKTREE", ""))
        (base / "copies").mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, base / "copies" / rel.replace("/", "_"))
    for rel in state["untracked"]:
        src = wt / rel
        if src.is_file() and not src.is_symlink():
            (base / "untracked").mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, base / "untracked" / rel)
            total_bytes += src.stat().st_size
            rows.append((rel, "UNTRACKED", _sha256_file(src)))

    swept = "\n".join("%s  %s  %s" % r for r in rows) + "\n"
    (base / "SWEPT_SET.txt").write_text(
        "worktree: %s\nhead: %s\norigin/main: %s\nequals_origin_main: %s\n\n"
        "path  state  sha256\n%s" % (wt, state["head"], state["remote"],
                                     state["equals_origin_main"], swept),
        encoding="utf-8")
    return {"worktree": str(wt), "state": state, "rows": rows,
            "dest": str(base), "bytes": total_bytes,
            "aggregate_sha256": _sha256_text(swept)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("worktree", help="path to the lane's worktree")
    ap.add_argument("paths", nargs="*",
                    help="paths within it (default: every modified path)")
    ap.add_argument("--dest", default=str(REPO.parent /
                                          "HydrogenBot-task-reports" /
                                          "evidence" / "consolidation_packages"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    wt = Path(args.worktree)
    if not (wt / ".git").exists():
        print("Not a worktree: %s" % wt, file=sys.stderr)
        return 1
    r = package(wt, Path(args.dest), args.paths)
    if args.json:
        print(__import__("json").dumps(
            {"worktree": r["worktree"], "equals_origin_main":
             r["state"]["equals_origin_main"], "swept": len(r["rows"]),
             "bytes": r["bytes"], "aggregate_sha256": r["aggregate_sha256"],
             "dest": r["dest"]}, indent=1))
        return 0
    print("Worktree: %s" % r["worktree"])
    print("  HEAD %s origin/main %s -> equals_origin_main: %s"
          % (r["state"]["head"][:10], r["state"]["remote"][:10],
             r["state"]["equals_origin_main"]))
    print("  dirty: %d modified, %d untracked"
          % (len(r["state"]["modified"]), len(r["state"]["untracked"])))
    print("  package: %s (%d bytes)" % (r["dest"], r["bytes"]))
    print("  aggregate sha256: %s" % r["aggregate_sha256"])
    for rel, state, digest in r["rows"]:
        print("    %-42s %-22s %s" % (rel[:42], state, digest[:16]))
    print("Read-only on both trees. Nothing staged, nothing committed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())