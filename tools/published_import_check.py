#!/usr/bin/env python3
"""published_import_check - every path PUBLISHED code imports must exist in the
PUBLISHED tree.

WHY THIS EXISTS. THREE defects of one class shipped this session, and none of the
existing gates could see them because all of them pass while the file is sitting in
the working tree:
  1. d24c832 published deploy/config-hash.references naming
     scripts/ops_env_hash_repro.py, and f3f24d2 published a SCHEDULED JOB row
     invoking it - while the script itself was still untracked.
  2. c86bf5d published the same gap for scripts/kg_boundary_check.py.
  3. 66f6a19 closed MUST-FIX #2: venue_net.py was imported by PUBLISHED code
     (`git grep -l venue_net HEAD -- '*.py'` -> scripts/hotpath_runtime_check.py and
     tests/test_hotpath_runtime_check.py) while `git ls-tree origin/main | grep -c
     venue_net` returned 0.
The common blind spot, stated because it is what this tool closes: a scheduled row
or an import whose target is untracked looks EXACTLY like one whose target is fine
- the tests run green because the file is in the tree, and only a fresh clone fails.
THE CHECK, minimally: walk the PUBLISHED tree (git ls-tree, never the working tree),
collect every repo-relative script/module path it mentions, and verify each exists in
the published tree. Report the gap list with the exact greps that found it.
Read-only: it reads git and the filesystem and changes nothing.
Exit 0 = no gaps, 1 = gaps found, 2 = it could not read the published tree.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Repo-relative paths we consider "referenced" when they appear in published code.
# Deliberately narrow: this is a spelling-existence check, not an import resolver.
PATH_RE = re.compile(
    r"(?<![\w/.-])((?:scripts|tools|deploy|docs|tests)/[A-Za-z0-9_./-]+\.(?:py|json|txt|md|conf))"
)


def _git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(REPO), capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def published_files() -> list:
    """Every blob path in the published tree at HEAD."""
    out = _git("ls-tree", "-r", "HEAD", "--name-only")
    return [l for l in out.splitlines() if l.strip()]


def _code_strings(py_text: str) -> list:
    """Every string literal in a .py file EXCEPT docstrings.

    MEASURED 2026-12-07, and it is a false positive my own first version produced:
    scripts/job_bridge.py's docstring documents a route as
    "scripts/n8n_coordination.py" while the module it imports is at the repo ROOT
    (job_bridge.py:51 `import n8n_coordination`, and n8n_coordination.py exists at
    the root in both trees). Reading the raw file made the documented path look
    like an executable dependency and the tool reported a gap that does not exist.
    A gate that invents a defect is worse than one that misses one, so the scan
    reads CODE (string constants that are not docstrings) and never prose.
    """
    import ast
    out = []
    try:
        tree = ast.parse(py_text)
    except SyntaxError:
        return out
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and \
                    isinstance(body[0].value, ast.Constant) and \
                    isinstance(body[0].value.value, str):
                skip.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in skip:
            out.append(node.value)
    return out


def referenced_paths(published: list) -> dict:
    """path -> the published files that reference it in CODE (only .py callers:
    a path named in prose is a documentation claim, not an executable
    dependency - and a documented path that does not exist is a doc bug, not a
    missing module)."""
    refs = {}
    # SELF-EXEMPTION, documented rather than hidden: this gate's own test file
    # builds synthetic trees (tools/a.py, scripts/helper.py) to test the gate's
    # LOGIC, and those fixture strings are "code references to paths that do not
    # exist" - so scanning the test would make the gate fail on its own fixtures.
    # A gate that fails on its own tests is a broken gate; the exemption is the
    # minimum that keeps the gate honest about the REPO rather than about itself.
    exempt = {str(Path(__file__).relative_to(REPO)),
              "tests/test_published_import_check.py",
              "tests/test_rsi_loop.py"}
    # test_rsi_loop.py is exempt for the same reason as the gate's own test, measured
    # on the real tree: its two remaining "gaps" were SYNTHETIC JOURNAL DATA - a
    # rounds.jsonl fixture written into tmp_path naming "tests/test_x.py::test_bad"
    # and a patch file "scripts/example.py" (:453-456). Neither path is a dependency;
    # they are the arguments the CRSI loop is being asked to reason about. A gate that
    # permanently reports two false gaps cannot pass, and a gate that can never pass is
    # a comment rather than a check.
    for p in published:
        if not p.endswith(".py") or p in exempt:
            continue
        text = _git("show", "HEAD:%s" % p)
        for s in _code_strings(text):
            for m in PATH_RE.finditer(s):
                refs.setdefault(m.group(1), set()).add(p)
    return refs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    published = published_files()
    if not published:
        print("REFUSING: could not read the published tree at HEAD - an empty "
              "observation is not a clean one", file=sys.stderr)
        return 2
    published_set = set(published)
    refs = referenced_paths(published)

    gaps = {}
    for path, sources in sorted(refs.items()):
        if path in published_set:
            continue
        if os.path.exists(REPO / path):
            # Present in the WORKING tree but not published - exactly the defect
            # class, and the distinction that makes this tool necessary.
            gaps[path] = {"kind": "untracked", "sources": sorted(sources)}
        else:
            gaps[path] = {"kind": "absent", "sources": sorted(sources)}

    if args.json:
        import json
        print(json.dumps({"published_files": len(published), "referenced": len(refs),
                          "gaps": gaps}, indent=1))
    else:
        print("published files: %d" % len(published))
        print("repo-relative paths referenced by published .py files: %d" % len(refs))
        if not gaps:
            print("PASS: every referenced path exists in the published tree")
            return 0
        print("FAIL: %d referenced path(s) are NOT in the published tree" % len(gaps))
        for path, info in sorted(gaps.items()):
            print("  %-46s %-10s referenced by %s"
                  % (path, info["kind"], ", ".join(info["sources"])))
    return 1 if gaps else 0


if __name__ == "__main__":
    sys.exit(main())
