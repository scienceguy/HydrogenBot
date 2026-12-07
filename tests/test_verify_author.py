"""verify_author: the author-spelling guard, proven at the commit, not in isolation.

Both directions are proven by ACTUALLY COMMITTING in a throwaway repo in
tmp_path, with the real scripts/verify_author.py installed as that repo's
pre-commit hook (the same wiring the shipped .githooks/pre-commit uses), and
reading git's exit codes:

    author kalshi_deebot  (typo, one 'b') -> git commit EXITS NONZERO, refused,
                                             and NO commit was created
    author kalshi_deebbot (exact)         -> git commit EXITS 0, commit exists

Asserting str == str inside the process would prove the comparison works; it
would not prove the hook runs before the commit and stops it. Nothing here
touches this repo's index, history or config.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_author.py"
EXPECTED = "kalshi_deebbot"  # two b's, per the defect measurement in the docstring

# A clean environment: no GIT_AUTHOR_* leakage from the runner, no host or
# system gitconfig identity bleeding into the throwaway repo.
BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": None,  # filled per-test with the tmp_path
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def _init_throwaway(repo: Path) -> dict:
    """A fresh git repo with the guard installed as its pre-commit hook."""
    env = dict(BASE_ENV, HOME=str(repo))
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, env=env,
            capture_output=True, text=True,
        )
    assert git("init", "-q", "-b", "main").returncode == 0
    (repo / "f.txt").write_text("x\n")
    assert git("add", "f.txt").returncode == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    # The wiring under test, with the script path pinned to this checkout so
    # --show-toplevel inside the throwaway repo cannot resolve elsewhere.
    hook.write_text(
        "#!/bin/sh\n"
        "if ! python3 %s; then\n"
        '    echo "ERROR: commit author is not the Orchestrator identity"\n'
        "    exit 1\n"
        "fi\n" % SCRIPT
    )
    hook.chmod(0o755)
    return env


def _commit_as(repo: Path, env: dict, author: str):
    """git commit under a given author identity, via git's own -c override."""
    return subprocess.run(
        ["git", "-c", "user.name=" + author, "-c", "user.email=t@example.test",
         "commit", "-q", "-m", "guard probe"],
        cwd=repo, env=env, capture_output=True, text=True,
    )


def _commits(repo: Path, env: dict) -> int:
    out = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    return int(out.stdout.strip() or 0)


def test_typo_author_is_refused_before_the_commit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _init_throwaway(repo)
    before = _commits(repo, env)  # 0

    r = _commit_as(repo, env, "kalshi_deebot")  # one 'b' - the measured typo

    print("author kalshi_deebot -> git commit exit %d" % r.returncode)
    print("  " + "\n  ".join((r.stdout + r.stderr).strip().splitlines()))
    assert r.returncode != 0
    combined = r.stdout + r.stderr
    assert "AUTHOR REFUSED" in combined
    assert EXPECTED in combined  # the message names the expected identity
    assert _commits(repo, env) == before  # refused BEFORE the commit existed


def test_exact_author_is_allowed_to_commit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _init_throwaway(repo)

    r = _commit_as(repo, env, EXPECTED)

    print("author kalshi_deebbot -> git commit exit %d" % r.returncode)
    print("  " + "\n  ".join((r.stdout + r.stderr).strip().splitlines()))
    assert r.returncode == 0
    assert _commits(repo, env) == 1
    author = subprocess.run(
        ["git", "log", "-1", "--format=%an"], cwd=repo, env=env,
        capture_output=True, text=True,
    ).stdout.strip()
    assert author == EXPECTED


def test_unset_identity_is_refused_not_passed(tmp_path):
    """No identity at all is 'cannot verify', which must fail closed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _init_throwaway(repo)
    env = {k: v for k, v in env.items() if k != "HOME"}

    r = subprocess.run(
        ["git", "commit", "-q", "-m", "guard probe"],
        cwd=repo, env=env, capture_output=True, text=True,
    )

    print("author <unset> -> git commit exit %d" % r.returncode)
    combined = r.stdout + r.stderr
    assert r.returncode != 0
    assert "cannot resolve an author identity" in combined or "user.name" in combined


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-s"]))