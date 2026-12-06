"""stage_for_review.py -- stage EXACTLY one logical change, proving what is staged.

WHY THIS TOOL EXISTS (operator-directed 2026-12-05: "edit all relevant files to
allow the Orchestrator to commit uncommitted files after review"):

The Orchestrator ALREADY holds the authorization - AGENTS.md section 9 rule 4
("The Orchestrator stages at review time and runs the operators gate") and the
goal's ORCHESTRATOR COMMIT/PUBLISH/WORKTREE AUTHORIZATION clause both permit
committing after exact-diff independent review. What did not exist was the
MECHANISM, and without it the authorization is unusable: this repo's main tree
carries 137 modified and 83 untracked files, so a bare `git add` (or `git add -A`)
would sweep another lane's uncommitted lines into an unrelated commit - the exact
failure rule 4 exists to prevent, and it has happened here.

The tool makes the safe path the only path:
  * It stages ONLY the paths named on the command line, with `git add -- <path>`,
    which is path-scoped and cannot pull in a neighbouring file.
  * It REFUSES to proceed if anything outside the named set is already staged -
    a dirty index is the state that produces a swept commit.
  * It prints the exact staged diff, its sha256, and the four source gates run
    against the STAGED diff specifically (verify_operators reads
    `git diff --cached`, so it must be run after staging, never before).
  * It never commits, never pushes, and never touches the working tree.

USAGE
    .venv/bin/python tools/stage_for_review.py -- <path> [<path> ...]
    .venv/bin/python tools/stage_for_review.py --list      # show the dirty tree
    .venv/bin/python tools/stage_for_review.py --reset     # unstage everything

The output's sha256 is the value an approval record binds, per the goal's
MONEY-PATH APPROVAL clause: "Approval must bind the exact diff/content hash, base
HEAD, independent review verdict, test evidence, and expiration."
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(os.environ.get("HYDROGENBOT_REPO") or os.getcwd())
GATES = ("scripts/verify_source.py", "scripts/verify_compiles.py",
         "scripts/verify_undefined.py")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(REPO), capture_output=True, text=True)


def _staged_paths() -> list[str]:
    out = _git("diff", "--cached", "--name-only").stdout
    return [l for l in out.splitlines() if l.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="*", help="exact paths to stage for review")
    ap.add_argument("--list", action="store_true", help="list the dirty tree only")
    ap.add_argument("--reset", action="store_true", help="unstage everything")
    ap.add_argument("--no-gates", action="store_true",
                    help="skip the source gates (they still run before a commit)")
    ap.add_argument("--allow-other-lanes", action="store_true",
                    help="explicit opt-in to NAMING another lane's files in this "
                         "staging set (AGENTS.md rule 4a). It permits a mixed NAMED "
                         "set; it does NOT and must not add anything unnamed.")
    ap.add_argument("--sweep-tree", action="store_true",
                    help="the rule-4a tree-wide sweep: also stage EVERY dirty path "
                         "in the tree, enumerated for the commit message and the "
                         "ledger. This is the only flag that may stage a path the "
                         "caller did not name - MEASURED 2026-12-06, --allow-other-"
                         "lanes used to do this and staged 144 files / 37,238 "
                         "insertions from a five-path request.")
    args = ap.parse_args(argv)

    base = _git("rev-parse", "--short", "HEAD").stdout.strip()
    print("base HEAD: %s" % base)

    if args.reset:
        r = _git("reset", "--", ".")
        print("unstaged everything (rc=%d)" % r.returncode)
        return r.returncode

    if args.list:
        st = _git("status", "--porcelain").stdout.splitlines()
        mod = [l[3:] for l in st if l.startswith(" M") or l.startswith("M ")]
        unt = [l[3:] for l in st if l.startswith("??")]
        print("modified: %d   untracked: %d" % (len(mod), len(unt)))
        for l in st:
            print("  %s %s" % (l[:2], l[3:]))
        return 0

    if not args.paths:
        print("no paths given; use -- to separate them from this tool's flags", file=sys.stderr)
        return 2

    # 1. A dirty index is the state that produces a swept commit. Refuse unless
    #    the operator's sweep authorization (rule 4a) was invoked explicitly.
    already = set(_staged_paths())
    wanted = {p for p in args.paths}
    swept = set()
    if args.sweep_tree:
        # The sweep is a DECISION, so it is recorded rather than silent: every
        # path staged beyond the requested set is enumerated for the commit
        # message and the ledger, per rule 4a(c).
        st = _git("status", "--porcelain").stdout.splitlines()
        lane_dirty = {l[3:] for l in st if l.startswith(" M") or l.startswith("??")}
        swept = lane_dirty - wanted
        if swept:
            print("SWEEP AUTHORISED (rule 4a): %d additional lane-owned paths would"
                  " be included" % len(swept))
            for p in sorted(swept)[:50]:
                print("   swept: %s" % p)
            if len(swept) > 50:
                print("   ... and %d more" % (len(swept) - 50))
    elif args.allow_other_lanes:
        # A mixed NAMED set is permitted; nothing unnamed is added. This branch
        # used to compute `swept` itself and add it - which is how a five-path
        # request staged the whole 144-file backlog. MEASURED, and the reason
        # this branch now only WARNS.
        st = _git("status", "--porcelain").stdout.splitlines()
        lane_dirty = {l[3:] for l in st if l.startswith(" M") or l.startswith("??")}
        outside = lane_dirty - wanted
        if outside:
            print("NOTE (--allow-other-lanes): %d dirty path(s) are OUTSIDE the"
                  " named set and are NOT staged. Name them to include them, or use"
                  " --sweep-tree to sweep the tree." % len(outside))
    if already and not already <= wanted and not args.sweep_tree:
        # Unconditional for the non-sweep path, and that is the fix: this refusal
        # used to be disabled by --allow-other-lanes, so a dirty index's foreign
        # paths were committed silently. --allow-other-lanes now only permits a
        # mixed NAMED set; only --sweep-tree may proceed with a dirty index.
        print("REFUSING: the index already holds paths outside the requested set:", file=sys.stderr)
        for p in sorted(already - wanted):
            print("   staged-but-not-requested: %s" % p, file=sys.stderr)
        print("Run with --reset first, then re-stage the intended set.", file=sys.stderr)
        return 3

    # 2. Stage the named paths, plus the swept set when 4a was invoked.
    to_stage = list(args.paths) + sorted(swept)
    for p in to_stage:
        if not (REPO / p).exists() and not _git("ls-files", "--", p).stdout.strip():
            print("REFUSING: %s is neither a working-tree file nor tracked" % p, file=sys.stderr)
            return 4
    r = _git("add", "--", *to_stage)
    if r.returncode != 0:
        print("git add failed: %s" % r.stderr.strip()[:300], file=sys.stderr)
        return r.returncode

    staged = _staged_paths()
    print("staged (%d):" % len(staged))
    for p in staged:
        print("   %s" % p)
    extra = set(staged) - wanted
    if extra:
        # Warned unconditionally now: git can resolve a DIRECTORY named on the
        # command line into more paths than the caller listed, and that is the
        # other half of the silent-sweep risk. --allow-other-lanes no longer
        # suppresses this warning.
        print("WARNING: paths staged beyond the request (git resolved a directory):", file=sys.stderr)
        for p in sorted(extra):
            print("   %s" % p, file=sys.stderr)
    if swept:
        print()
        print("SWEPT SET (record this in the commit message and TASK_LEDGER.MD):")
        for p in sorted(swept):
            print("   %s" % p)

    # 3. The exact staged diff and its hash - the value an approval binds.
    diff = _git("diff", "--cached").stdout
    if not diff.strip():
        print("NOTHING STAGED: the requested paths have no staged change", file=sys.stderr)
        return 5
    sha = subprocess.run(["sha256sum"], input=diff, capture_output=True, text=True)
    digest = sha.stdout.split()[0] if sha.stdout else "?"
    print("staged diff sha256: %s" % digest)
    print("staged diff lines:  %d" % len(diff.splitlines()))
    stat = _git("diff", "--cached", "--stat").stdout.strip().splitlines()
    if stat:
        print("stat: %s" % stat[-1])

    # 4. The gates, run against the STAGED diff (verify_operators reads --cached).
    if not args.no_gates:
        ok = True
        for g in GATES:
            gr = subprocess.run([str(REPO / ".venv/bin/python"), g, "--all"],
                                cwd=str(REPO), capture_output=True, text=True)
            # A finding line is one that is NOT one of the per-file clean verdicts.
            # Matching on the words "error"/"fail" alone false-positives on
            # filenames such as tests/test_b8_auth_errors.py, which made this tool
            # report FINDINGS on a clean tree and block every commit.
            bad = []
            for l in (gr.stdout + gr.stderr).splitlines():
                low = l.strip().lower()
                if not low:
                    continue
                if low.endswith(": clean") or low.endswith(": parses"):
                    continue
                if low.endswith(": no undefined names"):
                    continue
                if "file(s) with findings" in low or "findings" in low:
                    bad.append(l)
                elif "error" in low and not low.startswith(("tests/", "tools/", "scripts/")):
                    bad.append(l)
            status = "clean" if not bad else "FINDINGS"
            if bad:
                ok = False
            print("gate %-32s %s" % (Path(g).name, status))
            for l in bad[:3]:
                print("      %s" % l.strip()[:160])
        op = subprocess.run([str(REPO / ".venv/bin/python"), "scripts/verify_operators.py"],
                            cwd=str(REPO), capture_output=True, text=True,
                            input=diff)
        obad = [l for l in (op.stdout + op.stderr).splitlines()
                if "finding" in l.lower() or "fail" in l.lower()]
        print("gate %-32s %s" % ("verify_operators (staged diff)",
                                 "clean" if not obad else "FINDINGS"))
        if obad:
            ok = False
            for l in obad[:5]:
                print("      %s" % l.strip()[:160])
        print("GATES: %s" % ("all clean" if ok else "FINDINGS ABOVE - do not commit"))
        return 0 if ok else 6

    print("gates skipped by request; run them before any commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())