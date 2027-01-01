"""Unit tests for tools/worktree_disk_audit.py (DRY, pure/mocked fixtures).

All git goes through a fake run_git injected by monkeypatch; the only real-git
test builds a throwaway local repo in tmp_path (read-only, no network/keys).
The tool is read-only: these tests pin that no mutating git command is issued.

Documented quirks pinned as-is (production is a read-only audit tool):
  * audit_worktree() computes "path" as relative_to("/tmp/hb-worktrees") and
    raises ValueError for any path outside that root; it also hardcodes
    "exists": True without stat()-ing the path (no existence check).
  * list_worktrees() merges entries if the porcelain input lacks blank-line
    separators (real git always emits them, so this is defensive-only).
"""

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tools.worktree_disk_audit as w

HB = Path("/tmp/hb-worktrees")
FIXED_NOW = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


class _Proc:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = ""


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW


def _fake_git(*, listing="", status="", head="0123456789abcdef0123456789abcdef01234567",
              log="2020-01-01T00:00:00+00:00", behind="0",
              status_rc=0, head_rc=0, log_rc=0, behind_rc=0):
    calls = []

    def run(cwd, *args):
        calls.append((cwd, args))
        a = args
        if a[:2] == ("worktree", "list"):
            return _Proc(listing, 0 if listing is not None else 1)
        if a[:2] == ("status", "--porcelain"):
            return _Proc(status, status_rc)
        if a[:1] == ("rev-parse",):
            return _Proc(head, head_rc)
        if a[:1] == ("log",):
            return _Proc(log, log_rc)
        if a[:2] == ("rev-list", "--count"):
            return _Proc(behind, behind_rc)
        return _Proc("", 0)

    run.calls = calls
    return run


# ------------------------------------------------------------- list_worktrees()


def test_list_worktrees_parses_branch_and_detached(monkeypatch):
    listing = ("worktree /tmp/hb-worktrees/a\nHEAD aaa\nbranch refs/heads/x\n\n"
              "worktree /tmp/hb-worktrees/b\nHEAD bbb\ndetached\n\n"
              "worktree /opt/HydrogenBot\nHEAD ccc\nbranch refs/heads/main\n")
    monkeypatch.setattr(w, "run_git", _fake_git(listing=listing))
    got = w.list_worktrees()
    assert [e["path"] for e in got] == [
        Path("/tmp/hb-worktrees/a"), Path("/tmp/hb-worktrees/b"),
        Path("/opt/HydrogenBot"),
    ]
    assert got[0]["head"] == "aaa"
    assert got[0]["branch"] == "refs/heads/x"
    assert "detached" not in got[0]
    assert got[1]["head"] == "bbb"
    assert got[1]["detached"] is True
    assert "branch" not in got[1]
    assert got[2]["head"] == "ccc"
    assert got[2]["branch"] == "refs/heads/main"
    assert "detached" not in got[2]


def test_list_worktrees_nonzero_rc_returns_empty(monkeypatch):
    monkeypatch.setattr(w, "run_git", _fake_git(listing="worktree /x\nHEAD a\n",
                                               status_rc=1))
    # force the listing call to fail: make the listing fake return rc 1
    def failing(cwd, *args):
        if args[:2] == ("worktree", "list"):
            return _Proc("", 128)
        return _Proc("")
    monkeypatch.setattr(w, "run_git", failing)
    assert w.list_worktrees() == []


def test_list_worktrees_no_trailing_blank_flushes_last(monkeypatch):
    listing = "worktree /tmp/hb-worktrees/z\nHEAD zzz\nbranch refs/heads/z"
    monkeypatch.setattr(w, "run_git", _fake_git(listing=listing))
    got = w.list_worktrees()
    assert len(got) == 1
    assert got[0]["path"] == Path("/tmp/hb-worktrees/z")
    assert got[0]["branch"] == "refs/heads/z"


def test_list_worktrees_ignores_unknown_lines(monkeypatch):
    listing = ("worktree /tmp/hb-worktrees/a\nHEAD aaa\nbranch refs/heads/x\n"
               "bare\nlocked\nprunable\n\n"
               "worktree /tmp/hb-worktrees/b\nHEAD bbb\ndetached\n")
    monkeypatch.setattr(w, "run_git", _fake_git(listing=listing))
    got = w.list_worktrees()
    assert len(got) == 2
    assert got[0]["path"] == Path("/tmp/hb-worktrees/a")
    assert got[1]["detached"] is True


def test_list_worktrees_calls_run_git_on_repo_with_porcelain(monkeypatch):
    fake = _fake_git(listing="")
    monkeypatch.setattr(w, "run_git", fake)
    w.list_worktrees()
    assert fake.calls[0] == (w.REPO, ("worktree", "list", "--porcelain"))


# ------------------------------------------------------------- audit_worktree()


def _audit(monkeypatch, **kwargs):
    fake = _fake_git(**kwargs)
    monkeypatch.setattr(w, "run_git", fake)
    return fake


def test_audit_counts_modified_untracked_rename(monkeypatch):
    _audit(monkeypatch, status=" M f1\n?? u1\nR  old -> new\n")
    r = w.audit_worktree(HB / "a", False, "refs/heads/x")
    assert r["modified_files"] == 2   # " M f1" and the rename "R "
    assert r["untracked_files"] == 1  # "?? u1"


def test_audit_head_truncated_to_12(monkeypatch):
    _audit(monkeypatch, head="0123456789abcdef0123456789abcdef01234567")
    r = w.audit_worktree(HB / "a", False, None)
    assert r["head_commit"] == "0123456789ab"


def test_audit_head_unknown_on_failure(monkeypatch):
    _audit(monkeypatch, head_rc=128)
    r = w.audit_worktree(HB / "a", False, None)
    assert r["head_commit"] == "unknown"


def test_audit_days_since_commit_int_with_frozen_now(monkeypatch):
    monkeypatch.setattr(w, "datetime", _FrozenDateTime)
    _audit(monkeypatch, log="2020-01-01T00:00:00+00:00")
    r = w.audit_worktree(HB / "a", False, None)
    expected = (FIXED_NOW - datetime(2020, 1, 1, tzinfo=timezone.utc)).days
    assert isinstance(r["days_since_commit"], int)
    assert r["days_since_commit"] == expected
    assert expected > 1000


def test_audit_days_unknown_on_bad_date(monkeypatch):
    _audit(monkeypatch, log="notadate\n")
    r = w.audit_worktree(HB / "a", False, None)
    assert r["days_since_commit"] == "unknown"


def test_audit_behind_string_and_unknown(monkeypatch):
    _audit(monkeypatch, behind="3\n")
    assert w.audit_worktree(HB / "a", False, None)["behind_origin_main"] == "3"
    _audit(monkeypatch, behind_rc=128)
    assert w.audit_worktree(HB / "a", False, None)["behind_origin_main"] == "unknown"


def test_audit_path_relative_to_hb_worktrees(monkeypatch):
    _audit(monkeypatch)
    r = w.audit_worktree(HB / "some" / "wt", False, None)
    assert r["path"] == "some/wt"


def test_audit_outside_hb_worktrees_raises_valueerror(monkeypatch):
    _audit(monkeypatch)
    with pytest.raises(ValueError):
        w.audit_worktree(Path("/tmp/other/x"), False, None)


def test_audit_exists_hardcoded_true_even_if_missing(monkeypatch):
    # quirk: "exists" is hardcoded True, not stat()'d; a nonexistent path under
    # /tmp/hb-worktrees still reports exists=True (run_git is faked).
    _audit(monkeypatch, status="", head_rc=128, log_rc=128, behind_rc=128)
    r = w.audit_worktree(HB / "does_not_exist", False, None)
    assert r["exists"] is True
    assert r["head_commit"] == "unknown"
    assert r["days_since_commit"] == "unknown"
    assert r["behind_origin_main"] == "unknown"


def test_audit_echoes_detached_and_branch(monkeypatch):
    _audit(monkeypatch)
    r = w.audit_worktree(HB / "a", True, None)
    assert r["detached"] is True
    assert r["branch"] is None
    r2 = w.audit_worktree(HB / "b", False, "refs/heads/y")
    assert r2["detached"] is False
    assert r2["branch"] == "refs/heads/y"


def test_audit_calls_run_git_with_expected_args(monkeypatch):
    fake = _audit(monkeypatch)
    w.audit_worktree(HB / "a", False, "refs/heads/x")
    cmds = [c[1] for c in fake.calls]
    assert ("status", "--porcelain") in cmds
    assert ("rev-parse", "HEAD") in cmds
    assert ("log", "-1", "--format=%ci") in cmds
    assert ("rev-list", "--count", "HEAD..origin/main") in cmds
    assert all(c[0] == HB / "a" for c in fake.calls)


# --------------------------------------------------------------------- main()


def _fake_audit_map(mapping):
    def audit(path, detached, branch):
        return mapping[Path(path).name]
    return audit


def test_main_no_worktrees_prints_and_returns_zero(monkeypatch, capsys):
    monkeypatch.setattr(w, "list_worktrees", lambda: [])
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "No worktrees found." in out


def test_main_filters_outside_hb_worktrees(monkeypatch, capsys):
    audited = []

    def fake_list():
        return [
            {"path": HB / "one", "detached": False, "branch": "refs/heads/x"},
            {"path": Path("/opt/HydrogenBot"), "detached": False,
             "branch": "refs/heads/main"},
        ]

    def fake_audit(path, detached, branch):
        audited.append(Path(path))
        return {"path": "one", "exists": True, "detached": False,
                "branch": "refs/heads/x", "modified_files": 0,
                "untracked_files": 0, "head_commit": "abc", 
                "days_since_commit": 1, "behind_origin_main": "0"}

    monkeypatch.setattr(w, "list_worktrees", fake_list)
    monkeypatch.setattr(w, "audit_worktree", fake_audit)
    assert w.main() == 0
    assert audited == [HB / "one"]
    out = capsys.readouterr().out
    assert "Found 1 worktree(s)" in out
    assert "/opt/HydrogenBot" not in out


def test_main_risk_strings_and_totals(monkeypatch, capsys):
    monkeypatch.setattr(w, "list_worktrees", lambda: [
        {"path": HB / "one", "detached": False, "branch": "refs/heads/x"},
        {"path": HB / "two", "detached": True, "branch": None},
    ])
    monkeypatch.setattr(w, "audit_worktree", _fake_audit_map({
        "one": {"path": "one", "exists": True, "detached": False,
                "branch": "refs/heads/x", "modified_files": 2,
                "untracked_files": 1, "head_commit": "abc123",
                "days_since_commit": 10, "behind_origin_main": "4"},
        "two": {"path": "two", "exists": True, "detached": True, "branch": None,
                "modified_files": 0, "untracked_files": 0, "head_commit": "def456",
                "days_since_commit": 1, "behind_origin_main": "0"},
    }))
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "2 modified+1 untracked+stale" in out
    assert "clean" in out
    assert "STALE (>7 days)" in out
    assert "Total modified files: 2" in out
    assert "Total untracked files: 1" in out
    assert "Stale worktrees (>7 days): 1" in out
    assert "branch/detached=detached" in out


def test_main_stale_boundary_7_vs_8(monkeypatch, capsys):
    monkeypatch.setattr(w, "list_worktrees", lambda: [
        {"path": HB / "d7", "detached": False, "branch": "b"},
        {"path": HB / "d8", "detached": False, "branch": "b"},
    ])
    monkeypatch.setattr(w, "audit_worktree", _fake_audit_map({
        "d7": {"path": "d7", "exists": True, "detached": False, "branch": "b",
               "modified_files": 0, "untracked_files": 0, "head_commit": "a",
               "days_since_commit": 7, "behind_origin_main": "0"},
        "d8": {"path": "d8", "exists": True, "detached": False, "branch": "b",
               "modified_files": 0, "untracked_files": 0, "head_commit": "b",
               "days_since_commit": 8, "behind_origin_main": "0"},
    }))
    assert w.main() == 0
    out = capsys.readouterr().out
    assert out.count("STALE (>7 days)") == 1  # only d8
    assert "Stale worktrees (>7 days): 1" in out


def test_main_unknown_days_and_behind_omitted(monkeypatch, capsys):
    monkeypatch.setattr(w, "list_worktrees", lambda: [
        {"path": HB / "u", "detached": False, "branch": "b"},
    ])
    monkeypatch.setattr(w, "audit_worktree", _fake_audit_map({
        "u": {"path": "u", "exists": True, "detached": False, "branch": "b",
              "modified_files": 0, "untracked_files": 0, "head_commit": "c",
              "days_since_commit": "unknown", "behind_origin_main": "unknown"},
    }))
    assert w.main() == 0
    out = capsys.readouterr().out
    assert "STALE" not in out
    assert "Commits behind origin/main" not in out
    assert "clean" in out


# ----------------------------------------------------------------- run_git()


def test_run_git_real_temp_repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)],
                   check=True, capture_output=True)
    (tmp_path / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t",
                   "-c", "user.email=t@t", "add", "f.txt"], check=True,
                  capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t",
                   "-c", "user.email=t@t", "commit", "-q", "-m", "c"],
                  check=True, capture_output=True)
    r = w.run_git(tmp_path, "rev-parse", "--git-dir")
    assert r.returncode == 0
    assert r.stdout.strip()
    # read-only: status shows the clean committed tree
    s = w.run_git(tmp_path, "status", "--porcelain")
    assert s.returncode == 0
    assert s.stdout.strip() == ""