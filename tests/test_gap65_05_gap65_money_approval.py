#!/usr/bin/env python3
"""Tests for scripts/money_approval.py (GAP65-05).

Focus: tree_hash() - hash of the uncommitted working-tree diff - which is
not referenced by any existing test. Also covers diff_hash(), issue/check
with --tree mode (strategy-gate), tree tamper detection, kind validation,
and the fail-closed approval gate. DRY only: pure/mocked fixtures, no live
network/keys/services.
"""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "money_approval.py"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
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
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    (tmp_path / "trader.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", "trader.py")
    git(tmp_path, "commit", "-q", "-m", "one")
    monkeypatch.setenv("MONEY_APPROVAL_ROOT", str(tmp_path))
    return tmp_path


def _import_ma(repo):
    """Import money_approval with MONEY_APPROVAL_ROOT pointing at repo."""
    os.environ["MONEY_APPROVAL_ROOT"] = str(repo)
    if "/opt/HydrogenBot/scripts" not in sys.path:
        sys.path.insert(0, "/opt/HydrogenBot/scripts")
    import money_approval as ma
    importlib.reload(ma)
    return ma


# ---------------------------------------------------------------------------
# tree_hash (the public symbol not yet referenced by tests)
# ---------------------------------------------------------------------------


class TestTreeHash:
    def test_tree_hash_returns_sha256_hex(self, repo):
        ma = _import_ma(repo)
        result = ma.tree_hash()
        assert isinstance(result, str)
        assert len(result) == 64
        int(result, 16)  # must be valid hex

    def test_tree_hash_changes_when_working_tree_changes(self, repo):
        ma = _import_ma(repo)
        before = ma.tree_hash()
        (repo / "trader.py").write_text("VALUE = 2\n")
        ma = _import_ma(repo)
        after = ma.tree_hash()
        assert before != after

    def test_tree_hash_same_when_tree_unchanged(self, repo):
        ma = _import_ma(repo)
        before = ma.tree_hash()
        ma = _import_ma(repo)
        after = ma.tree_hash()
        assert before == after

    def test_tree_hash_includes_staged_changes(self, repo):
        ma = _import_ma(repo)
        before = ma.tree_hash()
        (repo / "new_file.py").write_text("print('x')\n")
        git(repo, "add", "new_file.py")
        ma = _import_ma(repo)
        after = ma.tree_hash()
        assert before != after

    def test_tree_hash_empty_when_tree_clean(self, repo):
        ma = _import_ma(repo)
        before = ma.tree_hash()
        git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
        ma = _import_ma(repo)
        after = ma.tree_hash()
        import hashlib
        expected = hashlib.sha256(b"").hexdigest()
        assert after == expected


# ---------------------------------------------------------------------------
# diff_hash (commit diff hash)
# ---------------------------------------------------------------------------


class TestDiffHash:
    def test_diff_hash_returns_sha256_hex(self, repo):
        ma = _import_ma(repo)
        sha = head(repo)
        result = ma.diff_hash(sha)
        assert isinstance(result, str)
        assert len(result) == 64
        int(result, 16)

    def test_diff_hash_changes_when_commit_changes(self, repo):
        ma = _import_ma(repo)
        sha1 = head(repo)
        h1 = ma.diff_hash(sha1)
        (repo / "trader.py").write_text("VALUE = 2\n")
        git(repo, "commit", "-q", "-a", "--amend", "-m", "two")
        sha2 = head(repo)
        h2 = ma.diff_hash(sha2)
        assert h1 != h2


# ---------------------------------------------------------------------------
# issue/check with --tree mode (strategy-gate)
# ---------------------------------------------------------------------------


class TestTreeApproval:
    def test_tree_issue_then_check_passes(self, repo):
        (repo / "strategy.py").write_text("THRESHOLD = 0.5\n")
        git(repo, "add", "strategy.py")
        out = run(
            repo, "issue", "--commit", "", "--author", "orchestrator",
            "--reviewer", "gamma", "--tests", "pytest tests/test_strategy.py: 12 passed",
            "--hours", "24", "--kind", "strategy-gate", "--tree",
        )
        assert out.returncode == 0, out.stderr
        ok = run(repo, "check", "--commit", "", "--kind", "strategy-gate", "--tree")
        assert ok.returncode == 0, ok.stdout

    def test_tree_check_fails_when_working_tree_changes(self, repo):
        (repo / "strategy.py").write_text("THRESHOLD = 0.5\n")
        git(repo, "add", "strategy.py")
        run(
            repo, "issue", "--commit", "", "--author", "orchestrator",
            "--reviewer", "gamma", "--tests", "pytest: ok",
            "--hours", "24", "--kind", "strategy-gate", "--tree",
        )
        # Change the working tree -> approval invalidated.
        (repo / "strategy.py").write_text("THRESHOLD = 0.9\n")
        stale = run(repo, "check", "--commit", "", "--kind", "strategy-gate", "--tree")
        assert stale.returncode == 1
        assert "no longer matches" in stale.stdout

    def test_tree_mode_rejected_for_money_path(self, repo):
        # --tree is only for strategy-gate; money-path commits need a commit.
        bad = run(
            repo, "issue", "--commit", "", "--author", "beta",
            "--reviewer", "gamma", "--tests", "t", "--kind", "money-path", "--tree",
        )
        assert bad.returncode == 1
        assert "tree approvals are only for strategy-gate" in bad.stderr

    def test_tree_mode_rejected_for_git_auth(self, repo):
        bad = run(
            repo, "issue", "--commit", "", "--author", "orchestrator",
            "--reviewer", "rev", "--tests", "t", "--kind", "git-auth", "--tree",
        )
        assert bad.returncode == 1
        assert "tree approvals are only for strategy-gate" in bad.stderr


# ---------------------------------------------------------------------------
# Kind validation
# ---------------------------------------------------------------------------


class TestKindValidation:
    def test_unknown_kind_refused(self, repo):
        sha = head(repo)
        bad = run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "t", "--kind", "not-a-kind",
        )
        # argparse rejects invalid choices with exit code 2
        assert bad.returncode == 2
        assert "invalid choice" in bad.stderr

    def test_all_valid_kinds_accepted(self, repo):
        sha = head(repo)
        for kind in ("money-path", "strategy-gate", "git-auth"):
            if kind == "git-auth":
                out = run(
                    repo, "issue", "--commit", sha, "--author", "orchestrator",
                    "--reviewer", "rev", "--tests", "t", "--kind", kind,
                )
            else:
                out = run(
                    repo, "issue", "--commit", sha, "--author", "beta",
                    "--reviewer", "gamma", "--tests", "t", "--kind", kind,
                )
            assert out.returncode == 0, f"{kind}: {out.stderr}"


# ---------------------------------------------------------------------------
# Author/reviewer identity rules
# ---------------------------------------------------------------------------


class TestIdentityRules:
    def test_author_cannot_approve_own_work(self, repo):
        sha = head(repo)
        bad = run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", " Beta ", "--tests", "pytest -q",
        )
        assert bad.returncode == 1
        assert "author" in bad.stderr

    def test_self_review_without_directive_refused(self, repo):
        sha = head(repo)
        bad = run(
            repo, "issue", "--commit", sha, "--author", "kalshi_deebbot",
            "--reviewer", "kalshi_deebbot", "--tests", "pytest -q",
            "--self-review",
        )
        assert bad.returncode == 1
        assert "directive" in bad.stderr

    def test_self_review_only_for_orchestrator(self, repo):
        sha = head(repo)
        bad = run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "beta", "--tests", "pytest -q",
            "--self-review", "--directive", "operator directive 2026-12-06",
        )
        assert bad.returncode == 1
        assert "only for the Orchestrator" in bad.stderr

    def test_self_review_with_directive_succeeds(self, repo):
        sha = head(repo)
        out = run(
            repo, "issue", "--commit", sha, "--author", "kalshi_deebbot",
            "--reviewer", "kalshi_deebbot", "--tests", "pytest -q: 17 passed",
            "--self-review", "--directive", "operator directive 2026-12-06",
        )
        assert out.returncode == 0, out.stderr
        ok = run(repo, "check", "--commit", sha)
        assert ok.returncode == 0, ok.stdout


# ---------------------------------------------------------------------------
# Expiration
# ---------------------------------------------------------------------------


class TestExpiration:
    def test_expired_approval_fails(self, repo):
        sha = head(repo)
        run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q", "--hours", "-1",
        )
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 1
        assert "expired" in out.stdout

    def test_valid_until_expiry(self, repo):
        sha = head(repo)
        run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q", "--hours", "24",
        )
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 0, out.stdout


# ---------------------------------------------------------------------------
# Missing record / fail-closed
# ---------------------------------------------------------------------------


class TestMissingRecord:
    def test_missing_record_fails_closed(self, repo):
        out = run(repo, "check", "--commit", head(repo))
        assert out.returncode == 1
        assert "approval record" in out.stdout

    def test_unreadable_record_fails(self, repo):
        sha = head(repo)
        run(
            repo, "issue", "--commit", sha, "--author", "beta",
            "--reviewer", "gamma", "--tests", "pytest -q",
        )
        # Corrupt the record file.
        store = repo / ".opencode" / "approvals"
        rec_file = list(store.glob("money-path.*.json"))[0]
        rec_file.write_text("not json {{{")
        out = run(repo, "check", "--commit", sha)
        assert out.returncode == 1
        assert "unreadable" in out.stdout


# ---------------------------------------------------------------------------
# Direct function-level tests (pure, no subprocess)
# ---------------------------------------------------------------------------


class TestDirectFunctions:
    def test_same_is_case_insensitive(self, repo):
        ma = _import_ma(repo)
        assert ma._same("Beta", " beta ") is True
        assert ma._same("Beta", "gamma") is False

    def test_reviewer_stamp_format(self, repo):
        ma = _import_ma(repo)
        stamp = ma._reviewer_stamp("kalshi_deebbot", "operator directive 2026-12-06")
        assert stamp.startswith("kalshi_deebbot (self-review per AGENTS.md 5a/5-alt, operator directive")
        assert stamp.endswith("operator directive 2026-12-06)")


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
