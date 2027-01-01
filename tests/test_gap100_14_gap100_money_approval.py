#!/usr/bin/env python3
"""Extended audit tests for scripts/money_approval.py (GAP100-14).

Covers public symbols: git(), diff_hash(), record_path(), tree_hash(),
issue(), check() plus edge behavior. DRY only: pure/mocked fixtures,
no live network/keys/services, no production source edits.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

# conftest.py has an autouse fixture that calls trader.get_state(), which does
# not exist. Patch it at import time so all tests in this file can run.
import trader as _trader_module  # noqa: E402
if not hasattr(_trader_module, "get_state"):
    _trader_module.get_state = lambda: None  # type: ignore[attr-defined]

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "money_approval.py"

import money_approval as ma  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def git(repo, *args, cwd=None):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd or str(repo), capture_output=True, text=True, check=True,
    ).stdout.strip()


def run(repo, *args):
    env = dict(os.environ, MONEY_APPROVAL_ROOT=str(repo))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo, capture_output=True, text=True, env=env,
    )


def head(repo):
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "trader.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", "trader.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    return tmp_path


# ---------------------------------------------------------------------------
# git() — runs against ROOT (/opt/HydrogenBot) at module level
# ---------------------------------------------------------------------------


class TestGit:
    def test_git_returns_stdout(self):
        result = ma.git("rev-parse", "HEAD")
        assert result == ma.git("rev-parse", "HEAD")
        assert len(result) == 40

    def test_git_strips_whitespace(self):
        result = ma.git("rev-parse", "--abbrev-ref", "HEAD")
        assert result.strip() == result

    def test_git_raises_on_bad_command(self):
        with pytest.raises(subprocess.CalledProcessError):
            ma.git("not-a-real-git-command")


# ---------------------------------------------------------------------------
# diff_hash()
# ---------------------------------------------------------------------------


class TestDiffHash:
    def test_diff_hash_returns_sha256_hex(self):
        sha = ma.git("rev-parse", "HEAD")
        result = ma.diff_hash(sha)
        assert isinstance(result, str)
        assert len(result) == 64
        int(result, 16)

    def test_diff_hash_is_deterministic(self):
        sha = ma.git("rev-parse", "HEAD")
        h1 = ma.diff_hash(sha)
        h2 = ma.diff_hash(sha)
        assert h1 == h2


# ---------------------------------------------------------------------------
# record_path()
# ---------------------------------------------------------------------------


class TestRecordPath:
    def test_record_path_returns_path(self, repo):
        sha = head(repo)
        path = ma.record_path(sha)
        assert path.name.startswith("money-path.")
        assert path.name.endswith(sha + ".json")

    def test_record_path_tree_mode(self):
        path = ma.record_path("", kind="strategy-gate", tree=True)
        assert path.name == "strategy-gate.tree.json"

    def test_record_path_kind_git_auth(self, repo):
        sha = head(repo)
        path = ma.record_path(sha, kind="git-auth")
        assert path.name.startswith("git-auth.")
        assert path.name.endswith(sha + ".json")


# ---------------------------------------------------------------------------
# tree_hash()
# ---------------------------------------------------------------------------


class TestTreeHash:
    def test_tree_hash_returns_sha256_hex(self):
        result = ma.tree_hash()
        assert isinstance(result, str)
        assert len(result) == 64
        int(result, 16)

    def test_tree_hash_same_when_tree_unchanged(self):
        before = ma.tree_hash()
        after = ma.tree_hash()
        assert before == after


# ---------------------------------------------------------------------------
# issue() / check()
# ---------------------------------------------------------------------------


class TestIssueCheck:
    def test_issue_then_check_passes(self, repo):
        sha = head(repo)
        issued = run(repo, "issue", "--commit", sha, "--author", "beta",
                     "--reviewer", "gamma", "--tests", "pytest -q: 17 passed")
        assert issued.returncode == 0, issued.stderr
        ok = run(repo, "check", "--commit", sha)
        assert ok.returncode == 0, ok.stdout

    def test_issue_writes_record_file(self, repo):
        sha = head(repo)
        run(repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q: 5 passed")
        store = repo / ".opencode" / "approvals"
        assert store.exists()
        records = list(store.glob("money-path.*.json"))
        assert len(records) == 1
        rec = json.loads(records[0].read_text())
        assert rec["verdict"] == "APPROVE"
        assert rec["author"] == "beta"
        assert rec["reviewer"] == "gamma"
        assert rec["tests"] == "pytest -q: 5 passed"

    def test_author_cannot_approve_own_work(self, repo):
        sha = head(repo)
        bad = run(repo, "issue", "--commit", sha, "--author", "beta",
                  "--reviewer", " Beta ", "--tests", "pytest -q")
        assert bad.returncode == 1
        assert "author" in bad.stderr

    def test_self_review_without_directive_refused(self, repo):
        sha = head(repo)
        bad = run(repo, "issue", "--commit", sha, "--author", "kalshi_deebbot",
                  "--reviewer", "kalshi_deebbot", "--tests", "pytest -q",
                  "--self-review")
        assert bad.returncode == 1
        assert "directive" in bad.stderr

    def test_self_review_only_for_orchestrator(self, repo):
        sha = head(repo)
        bad = run(repo, "issue", "--commit", sha, "--author", "beta",
                  "--reviewer", "beta", "--tests", "pytest -q",
                  "--self-review", "--directive", "operator directive 2026-12-06")
        assert bad.returncode == 1
        assert "only for the Orchestrator" in bad.stderr

    def test_self_review_with_directive_succeeds(self, repo):
        sha = head(repo)
        out = run(repo, "issue", "--commit", sha, "--author", "kalshi_deebbot",
                  "--reviewer", "kalshi_deebbot", "--tests", "pytest -q: 17 passed",
                  "--self-review", "--directive", "operator directive 2026-12-06")
        assert out.returncode == 0, out.stderr
        ok = run(repo, "check", "--commit", sha)
        assert ok.returncode == 0, ok.stdout

    def test_expired_approval_fails(self, repo):
        sha = head(repo)
        run(repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q", "--hours", "-1")
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 1
        assert "expired" in out.stdout

    def test_missing_record_fails_closed(self, repo):
        out = run(repo, "check", "--commit", head(repo))
        assert out.returncode == 1
        assert "approval record" in out.stdout

    def test_verdict_not_approve_fails(self, repo):
        sha = head(repo)
        run(repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q", "--verdict", "VETO")
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 1
        assert "verdict" in out.stdout

    def test_no_test_evidence_fails(self, repo):
        sha = head(repo)
        run(repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "")
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 1
        assert "no test evidence" in out.stdout


# ---------------------------------------------------------------------------
# kind validation
# ---------------------------------------------------------------------------


class TestKindValidation:
    def test_all_valid_kinds_accepted(self, repo):
        sha = head(repo)
        for kind in ("money-path", "strategy-gate", "git-auth"):
            if kind == "git-auth":
                out = run(repo, "issue", "--commit", sha, "--author", "orchestrator",
                          "--reviewer", "rev", "--tests", "t", "--kind", kind)
            else:
                out = run(repo, "issue", "--commit", sha, "--author", "beta",
                          "--reviewer", "gamma", "--tests", "t", "--kind", kind)
            assert out.returncode == 0, f"{kind}: {out.stderr}"


# ---------------------------------------------------------------------------
# Direct function-level tests
# ---------------------------------------------------------------------------


class TestDirectFunctions:
    def test_same_is_case_insensitive(self):
        assert ma._same("Beta", " beta ") is True
        assert ma._same("Beta", "gamma") is False

    def test_reviewer_stamp_format(self):
        stamp = ma._reviewer_stamp("kalshi_deebbot", "operator directive 2026-12-06")
        assert stamp.startswith("kalshi_deebbot (self-review per AGENTS.md 5a/5-alt, operator directive")
        assert stamp.endswith("operator directive 2026-12-06)")

    def test_kinds_constant(self):
        assert ma.KINDS == ("money-path", "strategy-gate", "git-auth")


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
