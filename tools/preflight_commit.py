#!/usr/bin/env python3
"""Pre-flight the commit path: run exactly what .githooks/pre-commit runs, BEFORE it runs.

Why this exists: the pre-commit hook is the authority, and rejecting a commit is correct
behaviour. But a rejection costs a full cycle - stage, attempt, read the error, fix, re-stage
- and the NH3 marker rule in particular is precise about PLACEMENT (the marker goes on the
`if` line, not on the following `return`), which is not discoverable until the hook says so.
This tool runs the same checks against the same staged diff and prints each failure with its
remedy, so the Orchestrator rectifies before the hook ever sees it.

It runs NO new logic: every check delegates to the script the hook already calls, in the same
order, so a divergence between this tool and the hook is a bug in this tool and not a second
opinion. It never edits a file, never stages, and never bypasses anything - a clean run here
means the hook should pass, and a failure here means the hook would have failed.

Usage (from the repo root, with the candidate already staged):
    python3 tools/preflight_commit.py            # run every check, in hook order
    python3 tools/preflight_commit.py --quiet    # only failures
Exit status 0 means the hook's checks should pass.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# The filename block from the hook, verbatim.
SECRET_FILENAMES = re.compile(
    r"(^|/)(\.env|\*\.env|\*\.pem|\*\.key|\*\.key\.txt|id_rsa|id_ed25519|credentials\.json|\*_rsa)$")
# The content-scan pattern from the hook, verbatim.
CONTENT_PATTERN = (
    r"sb_secret_[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*MII[A-Za-z0-9+/]{30,}"
    r"|eyJhbGciOi[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
MAX_STAGED_SIZE_KB = 1024


def _run(label, argv, remedy, quiet=False):
    try:
        p = subprocess.run(argv, cwd=str(REPO), capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        print("[TIMEOUT] %s" % label)
        return False
    if p.returncode == 0:
        if not quiet:
            print("[  ok  ] %s" % label)
        return True
    print("[ FAIL ] %s" % label)
    print("         %s" % remedy)
    detail = (p.stdout or "") + (p.stderr or "")
    for line in detail.splitlines():
        if line.strip():
            print("         | %s" % line[:160])
    return False


def _staged():
    p = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=str(REPO),
                       capture_output=True, text=True)
    return [f for f in p.stdout.split() if f.strip()] if p.returncode == 0 else []


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quiet", action="store_true", help="print only failures")
    args = ap.parse_args(argv)

    staged = _staged()
    if not staged:
        print("Nothing is staged: stage the candidate first (git add -- <paths>).")
        return 1
    staged_py = [f for f in staged if f.endswith(".py")]
    ok = True

    # --- 0. Author spelling guard -------------------------------------------
    ok &= _run("verify_author (S-23 author spelling)",
               ["python3", "scripts/verify_author.py"],
               "git config user.name kalshi_deebbot", args.quiet)

    # --- 1. Filename block ---------------------------------------------------
    bad = [f for f in staged if SECRET_FILENAMES.search(f)]
    if bad:
        ok = False
        print("[ FAIL ] secret filenames staged: %s" % ", ".join(bad))
        print("         git reset HEAD -- <path>")
    elif not args.quiet:
        print("[  ok  ] no secret filenames staged")

    # --- 2/3. Content scan + gitleaks ----------------------------------------
    hits = []
    for f in staged:
        try:
            text = Path(REPO / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(CONTENT_PATTERN, text):
            hits.append(f)
    if hits:
        ok = False
        print("[ FAIL ] content scan matched: %s" % ", ".join(hits))
        print("         Move secrets to ~/.secrets/ and load them at runtime.")
    elif not args.quiet:
        print("[  ok  ] content scan clean")

    if subprocess.run(["sh", "-c", "command -v gitleaks"], capture_output=True).returncode == 0:
        ok &= _run("gitleaks protect --staged",
                   ["gitleaks", "protect", "--staged", "--verbose", "--no-banner"],
                   "Move secrets to ~/.secrets/ and load them at runtime.", args.quiet)
    elif not args.quiet:
        print("[ note ] gitleaks not installed; the hook skips it too")

    # --- 4. The four source gates + NH3 + the money-path test check ----------
    if staged_py:
        ok &= _run("verify_source (token corruption)",
                   ["python3", "scripts/verify_source.py"] + staged_py,
                   "Fix the flagged lines. Do NOT bypass with --no-verify.", args.quiet)
        ok &= _run("verify_compiles",
                   ["python3", "scripts/verify_compiles.py"] + staged_py,
                   "Fix the parse failure. Do NOT bypass with --no-verify.", args.quiet)
        ok &= _run("verify_undefined",
                   ["python3", "scripts/verify_undefined.py"] + staged_py,
                   "Name the undefined token or remove it.", args.quiet)
    ok &= _run("verify_operators (comparison/boolean drift)",
               ["python3", "scripts/verify_operators.py"],
               "Restore the intended operator. Do NOT bypass with --no-verify.", args.quiet)
    ok &= _run("verify_review_marked (NH3 markers + the money-path test)",
               ["python3", "scripts/verify_review_marked.py"],
               "Put '# reviewed: <why>' ON THE NEW `if` LINE (not the following return), "
               "and add/point a tests/test_*.py at the changed function.", args.quiet)
    ok &= _run("check_tmp_writes", ["python3", "scripts/check_tmp_writes.py"],
               "Use $TMPDIR or /tmp/opencode.", args.quiet)

    # --- 5. Large-file guard ------------------------------------------------
    oversized = []
    for f in staged:
        try:
            kb = (REPO / f).stat().st_size // 1024
        except OSError:
            continue
        if kb > MAX_STAGED_SIZE_KB:
            oversized.append("%s (%d kB)" % (f, kb))
    if oversized:
        ok = False
        print("[ FAIL ] staged files over %d kB: %s" % (MAX_STAGED_SIZE_KB, ", ".join(oversized)))
        print("         Split the change or add the path to .gitignore-allowlist.")
    elif not args.quiet:
        print("[  ok  ] no oversized staged files")

    # --- 6. Zero duplicate top-level constant assignments in config.py via AST ---
    ok &= _run("config no duplicate constants",
               ["python3", "scripts/verify_config_dupes.py", str(REPO / "config.py")],
               "Remove duplicate top-level constant assignment in config.py.",
               args.quiet)

    # --- 7. bash -n syntax check for scripts/retrain_ml.sh ---
    ok &= _run("retrain_ml.sh syntax",
               ["bash", "-n", str(REPO / "scripts/retrain_ml.sh")],
               "Fix bash syntax error in scripts/retrain_ml.sh.",
               args.quiet)

    print()
    if ok:
        print("PRE-FLIGHT CLEAN: the pre-commit hook's checks should pass.")
        return 0
    print("PRE-FLIGHT FAILED: rectify the above, re-stage (git add -- <paths>), re-run.")
    print("Rectify the code, never the gate: do NOT use --no-verify.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())