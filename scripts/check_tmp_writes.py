#!/usr/bin/env python3
"""Block staged additions that write to bare /tmp.

/tmp is shared with every other process on the VPS, and the harness wipes
/tmp/opencode on a schedule. Temp files go to ``$TMPDIR`` (for the units that
is ``/opt/superbot/local_data``) or to the approved scratch directory
``/tmp/opencode`` — never bare ``/tmp``.

See AGENTS.md "System constraints (all agents)".

This gate is read-only; it never rewrites a file. Install via layer 4 of
scripts/install-pre-commit.sh.
"""
import re
import subprocess
import sys

# Files allowed to reference /tmp (docs, the constraint test, this checker).
# Basenames exempt from the addition scan. AGENTS.md names the policy and so
# must quote it; check_tmp_writes.py names the patterns and so contains them;
# and the guard's OWN tests must contain the strings the guard blocks, which is
# what a test for a guard is. The exemption is by basename, exactly the shape
# the published-import check already carries for its own test.
ALLOWED_BASENAMES = {
    "AGENTS.md",
    "check_tmp_writes.py",
    "test_tmp_constraint.py",
    "test_check_tmp_writes.py",
}

# Patterns indicating a WRITE path targeting /tmp (not just a mention).
# The approved scratch prefix. The docstring above says temp files go to
# $TMPDIR or to the approved scratch directory /tmp/opencode - never bare
# /tmp - but the ORIGINAL patterns matched ".*/tmp" and therefore rejected
# the approved path too. MEASURED 2026-12-07: that contradiction rejected the
# first draft of tools/preserve_worktree_work.py, whose only sin was a literal
# Path("/tmp/opencode/..."), and it would reject any future edit to the eight
# tracked files that already carry that literal. A gate that rejects what its
# own docstring approves teaches the next reader to work around it, so the
# patterns now encode the policy: a literal scratch path under /tmp/opencode
# is FINE, a bare /tmp path is not.
_APPROVED = "/tmp/opencode"

WRITE_PATTERNS = [
    r'open\s*\(\s*["\'](?!' + _APPROVED + r'(?:/|["\']))[^"\']*/tmp',
    r"open\s*\(\s*['\"](?!" + _APPROVED + r"(?:/|['\"]))[^'\"]*/tmp",
    r'Path\s*\(\s*["\'](?!' + _APPROVED + r'(?:/|["\']))[^"\']*/tmp',
    r"Path\s*\(\s*['\"](?!" + _APPROVED + r"(?:/|['\"]))[^'\"]*/tmp",
    r'os\.path\.join\s*\(.*["\'](?!' + _APPROVED + r'(?:/|["\']))[^"\']*/tmp',
    r"os\.path\.join\s*\(.*['\"](?!" + _APPROVED + r"(?:/|['\"]))[^'\"]*/tmp",
    r'tempfile.*["\'](?!' + _APPROVED + r'(?:/|["\']))[^"\']*/tmp',
    r"tempfile.*['\"](?!" + _APPROVED + r"(?:/|['\"]))[^'\"]*/tmp",
    r'>\s*/tmp\b(?!opencode)',             # shell redirect to bare /tmp
    r'>>\s*/tmp\b(?!opencode)',            # shell append to bare /tmp
    r'tee\s+/tmp\b(?!opencode)',           # tee to bare /tmp
    r'cat\s+>\s*/tmp\b(?!opencode)',      # cat > bare /tmp
]

COMPILED = [re.compile(p) for p in WRITE_PATTERNS]
FULL_LINE_COMMENT = re.compile(r'^\s*#')


def staged_additions(files):
    """Return {filename: [added line contents]} for staged additions."""
    result = {}
    for f in files:
        out = subprocess.run(
            ["git", "diff", "--cached", "-U0", "--", f],
            capture_output=True, text=True, check=True,
        ).stdout
        added = []
        for line in out.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                content = line[1:]
                if FULL_LINE_COMMENT.match(content):
                    continue
                added.append(content)
        if added:
            result[f] = added
    return result


def check_file(filename, lines):
    """Return list of (lineno, content) violations."""
    violations = []
    for i, content in enumerate(lines, 1):
        for rx in COMPILED:
            if rx.search(content):
                violations.append((i, content))
                break
    return violations


def main():
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        capture_output=True, text=True, check=True,
    ).stdout.split()

    if not staged:
        print("OK: no staged files")
        return 0

    additions = staged_additions(staged)
    any_violation = False
    for filename, lines in additions.items():
        if filename.split("/")[-1] in ALLOWED_BASENAMES:
            continue
        for lineno, content in check_file(filename, lines):
            print(f"ERROR: {filename}:{lineno}: writes to /tmp")
            print(f"       {content.strip()[:120]}")
            any_violation = True

    if any_violation:
        print()
        print("Bare /tmp is not a scratch directory on this host.")
        print("Use $TMPDIR or /tmp/opencode.")
        print("See AGENTS.md 'System constraints (all agents)'.")
        return 1

    print("OK: no /tmp writes in staged additions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
