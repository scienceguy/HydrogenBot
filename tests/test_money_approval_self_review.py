"""Tests for the 2026-12-06 self-review path in scripts/money_approval.py.

The operator directive (2026-12-06) lets the ORCHESTRATOR issue a money-path
approval on its own comprehensive self-review, because a fix otherwise
serialises behind a free reviewer slot while the three rolling lanes are busy.
These tests pin the shape of that narrow grant, and - just as importantly -
that the DEFAULT refusal survives for everyone and every other case:

  * a self-review without --directive is refused (it must name its authority);
  * a self-review by a NON-Orchestrator identity is refused;
  * --self-review with different author/reviewer is refused (it is not a
    general bypass of the different-identity rule);
  * a self-review RECORD whose stamp was edited afterwards fails check();
  * a lane's self-approval still fails, unchanged.

The default rule is the one the repo lives by: no subagent approves its own
work. This file must never become the place that quietly weakens it.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "money_approval.py"
ORCH = "kalshi_deebbot"


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "trader.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", "trader.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


def run(repo, *args):
    env = dict(os.environ, MONEY_APPROVAL_ROOT=str(repo))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo, capture_output=True, text=True, env=env,
    )


def head(repo):
    return git(repo, "rev-parse", "HEAD")


DIRECTIVE = "operator directive 2026-12-06: self-review permitted after comprehensive review"


def _record_path(repo, sha, kind="money-path"):
    return repo / ".opencode" / "approvals" / ("%s.%s.json" % (kind, sha))


def test_orchestrator_self_review_roundtrip(repo):
    """The grant itself: issue with --self-review --directive, then check passes."""
    sha = head(repo)
    issued = run(repo, "issue", "--commit", sha, "--author", ORCH,
                 "--reviewer", ORCH, "--tests", "pytest -q: 17 passed",
                 "--self-review", "--directive", DIRECTIVE)
    assert issued.returncode == 0, issued.stderr
    ok = run(repo, "check", "--commit", sha)
    assert ok.returncode == 0, ok.stdout
    rec = json.loads(_record_path(repo, sha).read_text())
    # the record names who granted it and on what authority
    assert rec["self_review"] is True
    assert rec["directive"] == DIRECTIVE
    assert rec["reviewer"].startswith("%s (self-review per AGENTS.md" % ORCH)
    assert rec["author"] == ORCH


def test_self_review_without_directive_is_refused(repo):
    sha = head(repo)
    bad = run(repo, "issue", "--commit", sha, "--author", ORCH,
              "--reviewer", ORCH, "--tests", "pytest -q",
              "--self-review")
    assert bad.returncode == 1
    assert "directive" in bad.stderr


def test_self_review_by_a_lane_identity_is_refused(repo):
    """The grant is the Orchestrator's alone - a lane cannot self-approve."""
    sha = head(repo)
    bad = run(repo, "issue", "--commit", sha, "--author", "beta",
              "--reviewer", "beta", "--tests", "pytest -q",
              "--self-review", "--directive", DIRECTIVE)
    assert bad.returncode == 1
    assert "Orchestrator identity" in bad.stderr


def test_self_review_flag_with_two_identities_is_refused(repo):
    """--self-review is not a bypass for the normal path: with different
    author/reviewer the flag is a usage error, not an upgrade."""
    sha = head(repo)
    bad = run(repo, "issue", "--commit", sha, "--author", "beta",
              "--reviewer", "gamma", "--tests", "pytest -q",
              "--self-review", "--directive", DIRECTIVE)
    assert bad.returncode == 1
    assert "same identity" in bad.stderr


def test_a_tampered_self_review_record_fails_check(repo):
    """Someone editing the stamp or dropping the directive after the fact
    must fail closed - the authority is part of the record."""
    sha = head(repo)
    run(repo, "issue", "--commit", sha, "--author", ORCH,
        "--reviewer", ORCH, "--tests", "pytest -q: 17 passed",
        "--self-review", "--directive", DIRECTIVE)
    # 1. drop the directive
    p = _record_path(repo, sha)
    rec = json.loads(p.read_text())
    rec.pop("directive")
    p.write_text(json.dumps(rec))
    out = run(repo, "check", "--commit", sha)
    assert out.returncode == 1 and "directive" in out.stdout
    # 2. restore it, then tamper the reviewer stamp
    run(repo, "issue", "--commit", sha, "--author", ORCH,
        "--reviewer", ORCH, "--tests", "pytest -q: 17 passed",
        "--self-review", "--directive", DIRECTIVE)
    rec = json.loads(p.read_text())
    rec["reviewer"] = "someone-else-entirely"
    p.write_text(json.dumps(rec))
    out = run(repo, "check", "--commit", sha)
    assert out.returncode == 1 and "stamp is malformed" in out.stdout
    # 3. and a self-review attributed to a non-Orchestrator identity fails
    run(repo, "issue", "--commit", sha, "--author", ORCH,
        "--reviewer", ORCH, "--tests", "pytest -q: 17 passed",
        "--self-review", "--directive", DIRECTIVE)
    rec = json.loads(p.read_text())
    rec["author"] = "beta"
    p.write_text(json.dumps(rec))
    out = run(repo, "check", "--commit", sha)
    assert out.returncode == 1 and "non-Orchestrator" in out.stdout


def test_the_default_refusal_is_unchanged(repo):
    """The rule the repo lives by, still refusing without any flag."""
    sha = head(repo)
    bad = run(repo, "issue", "--commit", sha, "--author", "beta",
              "--reviewer", "Beta", "--tests", "pytest -q")
    assert bad.returncode == 1
    assert "author" in bad.stderr


def test_a_self_review_still_binds_the_exact_diff(repo):
    """Self-review grants WHO may approve, not a weaker binding: the diff hash
    and the base still fail closed exactly as for a different-identity review."""
    sha = head(repo)
    run(repo, "issue", "--commit", sha, "--author", ORCH,
        "--reviewer", ORCH, "--tests", "pytest -q: 17 passed",
        "--self-review", "--directive", DIRECTIVE)
    (repo / "trader.py").write_text("VALUE = 2\n")
    git(repo, "commit", "-q", "-a", "--amend", "-m", "one")
    out = run(repo, "check", "--commit", head(repo))
    assert out.returncode == 1
    assert "diff content" in out.stdout or "no money-path approval" in out.stdout