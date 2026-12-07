#!/usr/bin/env python3
"""verify_patch_completeness - a patch must declare its file set, and this gate
checks that it did (S-53 in task-reports/NEXT_SIGNALS.md).

WHY THIS EXISTS. Lane BQ found that the VETO delivery (evidence
20261207_veto_rework/corrected.diff) carried FOUR files while its own PROVENANCE
defined FIVE: tests/test_llm_veto_repo_q.py, the 16-test file carrying every
R1/R2/R3 test plus the fail-safe assertion, was absent. Landing the diff alone
would have shipped UNTESTED gating code. Nothing structural caught it; a reviewer
counted. This gate makes the count automatic, so a missing file is a build
failure rather than a reviewer's diligence.

THE CHECK. Two sets must agree:
  * the patch's set of `--- a/...` paths (what the diff actually carries);
  * the manifest's declared set (what the change represents).
Three distinguishable failures, each reported by name:
  MISSING - the manifest names a file the patch never touches (BQ's defect).
  EXTRA   - the patch touches a file the manifest never names (a swept edit).
  BASE    - the patch's context does not apply to the base the manifest claims
            (a patch built for a different commit, or a stale one).
A manifest with no declared file set at all is a failure, not a pass.

MANIFEST CONVENTION (accepted forms):
  A FILES block:
      base: <rev-or-ref>            # optional; first token after the colon
      FILES:
        path/one.py                 # one repo-relative path per line
        path/two.py                 # optional leading '-'/'*' bullet
  or a SHA256SUMS file:
      <64-hex>  path/one.py
  `#` comments and blank lines are ignored. In FILES form, paths are read only
  inside the FILES block, which closes at the next ALL-CAPS section header.
  A `base:` line before the FILES block enables the BASE check; without one the
  BASE check is skipped and reported, because there is nothing to check against.
The BASE check reads the tree at the declared rev into a TEMPORARY index file
(GIT_INDEX_FILE outside the repo) and runs git's own apply against it: the
repo's real index and working tree are never touched.
MEASURED against the real SHA256SUMS in
task-reports/evidence/20261207_veto_rework/: that file also lists the lane's
EVIDENCE artifacts (PROVENANCE.md, corrected.diff, ...), so the gate reports
 disagreement on both sides. That is the correct output and it is NOT to be
"fixed" by relaxing the set comparison - the manifest must name the change's
file set, and an evidence-directory listing is a different document.
shortcut: the BASE check is git's own apply (--cached) at the declared rev, so
it is a context check, not an ownership check for files the manifest declares
but the patch never creates.

Read-only: it reads git and the filesystem and changes nothing.
Exit 0 = the sets agree (one summary line), 1 = disagreement, 2 = usage/IO.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_USAGE = 2

PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./+-]*$")
SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(\S.*?)[ \t]*$")
BASE_RE = re.compile(r"^\s*(?:base|BASE)\s*[:=]?\s+(\S+)")
FILES_RE = re.compile(r"^\s*FILES\b\s*:\s*$")
SECTION_RE = re.compile(r"^[A-Z0-9][A-Z0-9 _/()&,.-]{2,}:\s*$")


class GateError(Exception):
    """A usage or parse problem: exit 2, never a silent pass."""


# --------------------------------------------------------------------------- #
# the patch side
# --------------------------------------------------------------------------- #
def _unquote(text):
    text = text.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    return text


def _strip_prefix(path):
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def patch_paths(patch_text):
    """Repo-relative paths the patch touches, in first-seen order.

    A `--- /dev/null` line is a NEW file: its path comes from the `+++ b/...`
    line beside it, because the manifest has to name the file being created.
    """
    lines = patch_text.splitlines()
    found = []
    for i, line in enumerate(lines):
        if not line.startswith("--- "):
            continue
        src = _unquote(line[4:].split("\t")[0])
        dst = ""
        if i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            dst = _unquote(lines[i + 1][4:].split("\t")[0])
        chosen = dst if src == "/dev/null" else src
        chosen = _strip_prefix(chosen)
        if chosen and chosen != "/dev/null" and chosen not in found:
            found.append(chosen)
    return found


# --------------------------------------------------------------------------- #
# the manifest side
# --------------------------------------------------------------------------- #
def manifest_paths(manifest_text):
    """Return (base_rev_or_None, [paths], form). Raise GateError if unusable."""
    lines = manifest_text.splitlines()
    live = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    sha_paths = [m.group(2) for ln in live if (m := SHA_LINE_RE.match(ln))]
    if live and len(sha_paths) == len(live):
        return None, [_norm(p) for p in sha_paths], "SHA256SUMS"

    base = None
    paths = []
    in_files = False
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = BASE_RE.match(line)
        if m is not None and not in_files:
            base = m.group(1).rstrip(".,);")
            continue
        if FILES_RE.match(line):
            in_files = True
            continue
        if SECTION_RE.match(line):
            in_files = False
            continue
        if in_files:
            token = line.strip().lstrip("*-").strip().rstrip(",").strip()
            if token and PATH_RE.match(token) and ("." in token or "/" in token):
                token = _norm(token)
                if token not in paths:
                    paths.append(token)
    if not paths:
        raise GateError(
            "manifest declares no file set: name the paths (a FILES block, or "
            "SHA256SUMS lines) - an undeclared set cannot be verified"
        )
    return base, paths, "FILES"


def _norm(path):
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path


# --------------------------------------------------------------------------- #
# the base side
# --------------------------------------------------------------------------- #
def _git(repo, args, index=None):
    env = dict(os.environ)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        ["git"] + args,
        cwd=str(repo),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def first_errors(stderr, limit=3):
    out = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    return " | ".join(out[:limit]) if out else "git reported no detail"


def check_base(repo, base, patch_files):
    """Fail unless every patch's context applies to the tree at <base>."""
    if repo is None:
        return [
            "BASE the manifest claims base %r but no git repository was found "
            "(pass --repo): the context cannot be verified, so this is not a "
            "pass" % base
        ]
    resolved = _git(repo, ["rev-parse", "--verify", "--quiet", base + "^{commit}"])
    if resolved.returncode != 0:
        return [
            "BASE unknown base: the manifest claims %r, which does not resolve "
            "in %s" % (base, repo)
        ]
    rev = resolved.stdout.strip()
    tmp = Path(tempfile.mkdtemp(prefix="verify_patch_completeness_"))
    try:
        index = tmp / "index"
        read = _git(repo, ["read-tree", rev], index=index)
        if read.returncode != 0:
            return ["BASE could not read the tree at %s: %s" % (rev, first_errors(read.stderr))]
        problems = []
        for path in patch_files:
            applied = _git(repo, ["apply", "--check", "--cached", str(path)], index=index)
            if applied.returncode != 0:
                problems.append(
                    "BASE the patch's context does not apply to the base the "
                    "manifest claims (%s): %s" % (rev, first_errors(applied.stderr))
                )
        return problems
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_repo(start):
    for parent in [start] + list(start.parents):
        if (parent / ".git").exists():
            return parent
        if parent == Path(parent.anchor):
            break
    return None


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #
def collect_patch_files(args):
    files = []
    for raw in args.patch:
        path = Path(raw)
        if path.is_dir():
            files.extend(
                sorted(
                    p
                    for p in path.rglob("*")
                    if p.is_file() and p.suffix in (".patch", ".diff")
                )
            )
        elif path.is_file():
            files.append(path)
        else:
            raise GateError("no such patch file or directory: %s" % raw)
    seen = set()
    unique = []
    for path in files:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check that a delivered patch carries the file set its "
        "manifest declares (S-53)."
    )
    parser.add_argument("patch", nargs="+", help="a .patch/.diff file, or a directory of them")
    parser.add_argument("--manifest", required=True, help="a FILES block or a SHA256SUMS file")
    parser.add_argument("--repo", default=None, help="git repository to resolve the declared base in")
    args = parser.parse_args(argv)

    try:
        patches = collect_patch_files(args)
        if not patches:
            raise GateError("no .patch or .diff files found in %s" % " ".join(args.patch))
        manifest_path = Path(args.manifest)
        if not manifest_path.is_file():
            raise GateError("no such manifest file: %s" % args.manifest)
        manifest_text = manifest_path.read_text(encoding="utf-8", errors="replace")
        base, declared, form = manifest_paths(manifest_text)
    except GateError as exc:
        print("USAGE %s" % exc)
        return EXIT_USAGE

    touched = []
    for path in patches:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print("USAGE cannot read %s: %s" % (path, exc))
            return EXIT_USAGE
        for item in patch_paths(text):
            if item not in touched:
                touched.append(item)

    declared_set, touched_set = set(declared), set(touched)
    missing = [p for p in declared if p not in touched_set]
    extra = [p for p in touched if p not in declared_set]

    problems = []
    if missing:
        problems.append(
            "MISSING the manifest names a file the patch never touches: %s"
            % ", ".join(missing)
        )
    if extra:
        problems.append(
            "EXTRA the patch touches a file the manifest never names: %s"
            % ", ".join(extra)
        )
    if base:
        repo = Path(args.repo) if args.repo else find_repo(patches[0].resolve().parent)
        problems.extend(check_base(repo, base, patches))

    label = "OK" if not problems else "FAIL"
    print(
        "%s declared=%d touched=%d missing=%d extra=%d base=%s patches=%d "
        "manifest=%s form=%s"
        % (
            label,
            len(declared),
            len(touched),
            len(missing),
            len(extra),
            base if base else "none",
            len(patches),
            manifest_path,
            form,
        )
    )
    for line in problems:
        print("  %s" % line)
    return EXIT_OK if not problems else EXIT_DIFF


if __name__ == "__main__":
    sys.exit(main())