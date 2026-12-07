#!/usr/bin/env python3
"""Preserve work that exists nowhere else: copy it out before anything can clear it.

Why this exists: Lane AQ's collision audit (2026-12-07) counted 101 worktrees, 69 at-risk
dirty ones, and 298 FILES THAT EXIST NOWHERE ELSE. Their only other copies live in the git
object DB, which survives only until the next `git gc --prune`. A plain `git stash` in a
shared worktree had already swept one lane's uncommitted edit into stash@{0}; recovery worked
only because stash writes the tree before clearing it. So the durable form of a worktree's
uncommitted work is a COPY OUTSIDE THE TREE, with its sha256 recorded.

This tool does exactly that and nothing else. It NEVER writes to a worktree, NEVER runs a
destructive git command (no stash, reset, checkout --, clean, gc or prune), and NEVER deletes
anything. It copies:

  * the tracked diff of each worktree (HEAD vs working tree), and
  * every untracked file, which is single-copy by definition,

into an evidence directory, and writes SHA256SUMS plus a manifest. Re-running it is safe and
idempotent: it overwrites the destination for the same worktree name and reports what it
copied.

What it does NOT decide: whether the preserved work is wanted. That is the Orchestrator's
consolidation decision (AGENTS.md 4c), and preserving bytes is not the same as wanting them.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

# Derived from this file's own location, so the tool works from any checkout and
# carries no hardcoded scratch path. REPO is the repo root (tools/ is one level
# down); DEST_ROOT is the task-reports evidence archive beside it.
REPO = Path(__file__).resolve().parents[1]
DEST_ROOT = REPO.parent / "HydrogenBot-task-reports" / "evidence"


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git"] + list(args), cwd=str(cwd),
                          capture_output=True, text=True, errors="replace")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy(src: Path, dest: Path) -> int:
    """Copy src to dest, creating parents. Returns bytes copied."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return src.stat().st_size


def preserve_worktree(wt: Path, dest: Path) -> dict:
    """Copy a worktree's uncommitted work out. Read-only on the worktree itself."""
    if not wt.is_dir():
        return {"worktree": str(wt), "skipped": "missing"}
    name = wt.name or "root"
    base = dest / name
    if base.exists():
        shutil.rmtree(base)  # the DESTINATION, never a worktree
    copied: list[str] = []
    total = 0

    d = _git("diff", "HEAD", cwd=wt)
    if d.returncode == 0 and d.stdout.strip():
        (base / "tracked.diff").parent.mkdir(parents=True, exist_ok=True)
        (base / "tracked.diff").write_text(d.stdout, encoding="utf-8")
        copied.append("tracked.diff")
        total += len(d.stdout.encode("utf-8"))

    st = _git("status", "--porcelain", cwd=wt)
    untracked = [l[3:] for l in st.stdout.splitlines() if l.startswith("?? ")]
    for rel in untracked:
        src = wt / rel
        if not src.is_file() or src.is_symlink():
            continue  # directories are handled below; symlinks are not evidence
        try:
            total += _copy(src, base / "untracked" / rel)
            copied.append("untracked/" + rel)
        except OSError as exc:
            print("  ! could not copy %s: %s" % (rel, exc), file=sys.stderr)

    # Untracked DIRECTORIES hold single-copy files too (lane logs, evidence).
    for rel in untracked:
        src = wt / rel
        if not src.is_dir():
            continue
        for f in sorted(src.rglob("*")):
            if f.is_file() and not f.is_symlink():
                target = base / "untracked" / rel / f.relative_to(src)
                try:
                    total += _copy(f, target)
                    copied.append(str(target.relative_to(base)))
                except OSError as exc:
                    print("  ! could not copy %s: %s" % (f, exc), file=sys.stderr)

    manifest = base / "MANIFEST.txt"
    lines = ["worktree: %s" % wt, "files_copied: %d" % len(copied), "bytes: %d" % total, ""]
    lines += copied
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sums = base / "SHA256SUMS.txt"
    rows = []
    for rel in sorted(copied):
        p = base / rel
        if p.is_file():
            rows.append("%s  %s" % (_sha256(p), rel))
    sums.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
    return {"worktree": str(wt), "files": len(copied), "bytes": total,
            "dest": str(base)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("worktrees", nargs="*",
                    help="worktree paths to preserve (default: every worktree git knows)")
    ap.add_argument("--dest", default=str(DEST_ROOT / "preserved_worktrees"),
                    help="destination root (default: the evidence archive)")
    ap.add_argument("--include-clean", action="store_true",
                    help="also copy clean worktrees' HEAD (default: dirty only)")
    args = ap.parse_args(argv)

    listing = _git("worktree", "list", "--porcelain", cwd=REPO)
    paths: list[Path] = [Path(l.split(" ", 1)[1]) for l in listing.stdout.splitlines()
                         if l.startswith("worktree ")]
    if args.worktrees:
        paths = [Path(p) for p in args.worktrees]

    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    print("Preserving uncommitted work for %d worktree(s) into %s" % (len(paths), dest))
    print("Read-only on every worktree: no stash, reset, checkout --, clean, gc or prune.")

    kept = 0
    for wt in paths:
        st = _git("status", "--porcelain", cwd=wt)
        dirty = bool(st.stdout.strip())
        if not dirty and not args.include_clean:
            continue
        r = preserve_worktree(wt, dest)
        if r.get("files"):
            print("  %-42s %3d files %8d bytes" % (wt.name, r["files"], r["bytes"]))
            kept += r["files"]
        else:
            print("  %-42s nothing to preserve" % wt.name)
    print("Preserved %d file(s). Destination root: %s" % (kept, dest))
    print("NOTE: preservation is not a consolidation decision (AGENTS.md 4c).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())