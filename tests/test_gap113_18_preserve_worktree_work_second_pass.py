"""GAP113-18: second-pass edge audit of tools/preserve_worktree_work.py.

GAP65-17 pinned the happy path (tracked.diff, untracked files, nested
directories), the symlink-to-FILE skip, the rerun replace of the destination
base, the two crash/partial gaps (GAP-A clean worktree FileNotFoundError,
GAP-B silent OSError partial copy) and the CLI wiring (default/explicit dest,
--include-clean, missing path, never writing into the worktree).

This pass pins the edges that pass left open. Every test is a characterization
of CURRENT behavior, reported to MemPalace and deliberately NOT fixed: this is
a test-only task, production edits are out of scope.

  G1  A non-ASCII untracked path comes back from `git status --porcelain`
      quoted by core.quotePath, e.g. ?? "caf\\303\\251.txt". The naive
      line[3:] parse yields a name that is not on disk (quotes and octal
      escapes included), so the file is SKIPPED SILENTLY - no warning, no
      incomplete flag, exit 0 - and the manifest/sums inventory omits it.
      With other files copied the run still reports success.
  G2  An untracked SYMLINK TO A DIRECTORY is not skipped: only symlinks to
      FILES are excluded (src.is_symlink() in the file loop), while the
      directory loop follows the link and copies the TARGET's contents into
      the evidence archive, including files from OUTSIDE the worktree, and
      counts them as preserved work. The archive can therefore hold bytes
      that are not part of the worktree at all.
  G3  A non-directory left at the per-worktree destination (dest/<name>)
      makes shutil.rmtree(base) raise NotADirectoryError, which propagates
      out of main: a traceback, nonzero exit, and the remaining worktrees
      are not processed.
  G4  `git status --porcelain` is not checked for a nonzero rc. A failing git
      (rc 128, e.g. "not a git repository") is indistinguishable from a
      clean worktree, so the result is the GAP-A FileNotFoundError on the
      MANIFEST write - with no diagnostic naming git.
  G5  `git worktree list --porcelain` is not checked either. A failing
      listing is reported as "0 worktree(s)" and "Preserved 0 file(s)" with
      exit 0: a total silent no-op that looks like success. This is the
      default invocation (no worktree args), so a broken/foreign REPO
      silently preserves nothing.
  G6  A nonzero rc on `git diff HEAD` silently drops tracked.diff while
      still copying untracked files and reporting success: the tracked
      changes are lost and the manifest/sums inventory only the untracked
      copies.
  G7  There is no guard that the destination is not the worktree. With
      --dest equal to the worktree's parent, base == the worktree and
      shutil.rmtree(base) DELETES THE WORKTREE before anything is copied
      (then FileNotFoundError), so an operator typo destroys exactly the
      work this tool exists to protect. The comment "the DESTINATION, never
      a worktree" is not enforced.

G1 uses a real local git repo inside tmp_path (core.quotePath forced on, no
network/keys/services) because the porcelain quoting is the fact under test;
G7 uses a real filesystem because rmtree is the fact under test. Everything
else is mocked with FakeGit. No production edits, no live network.
"""

import hashlib
import importlib.util
import subprocess
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "preserve_worktree_work.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("pww_gap113_18", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TOOL = _load_tool()


class FakeGit:
    """Stand-in for the module's `_git`.

    Each command has its own rc/stdout/stderr so a single failing call can be
    simulated without making every call fail.
    """

    def __init__(self, diff="", diff_rc=0, status="", status_rc=0,
                 listing="", listing_rc=0, status_by_path=None):
        self.diff = diff
        self.diff_rc = diff_rc
        self.status = status
        self.status_rc = status_rc
        self.listing = listing
        self.listing_rc = listing_rc
        self.status_by_path = status_by_path or {}
        self.calls = []

    def __call__(self, *args, cwd):
        self.calls.append((tuple(args), Path(cwd)))
        a = tuple(args)
        if a[:3] == ("worktree", "list", "--porcelain"):
            return subprocess.CompletedProcess(a, self.listing_rc, self.listing, "")
        if a[:2] == ("diff", "HEAD"):
            return subprocess.CompletedProcess(a, self.diff_rc, self.diff, "")
        if a[:2] == ("status", "--porcelain"):
            out = self.status_by_path.get(str(cwd), self.status)
            rc = self.status_rc if str(cwd) in self.status_by_path else 0
            return subprocess.CompletedProcess(a, rc, out, "")
        return subprocess.CompletedProcess(a, 0, "", "")


@pytest.fixture
def tool(monkeypatch):
    """The loaded tool with _git replaced by a fake; overrides per test."""
    monkeypatch.setattr(TOOL, "_git", FakeGit())
    return TOOL


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _sums_map(base: Path) -> dict:
    out = {}
    for line in (base / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        digest, rel = line.split("  ", 1)
        out[rel] = digest
    return out


def _make_repo(tmp_path: Path, name: str = "wt") -> Path:
    """A real git repo with one committed file and no uncommitted work."""
    wt = tmp_path / name
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@e.st"], check=True)
    subprocess.run(["git", "-C", str(wt), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(wt), "config", "core.quotePath", "true"], check=True)
    (wt / "tracked.txt").write_text("t\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "init"], check=True)
    return wt


# ---------------------------------------------------------------------------
# G1: porcelain-quoted untracked path is skipped silently
# ---------------------------------------------------------------------------

def test_g1_quoted_non_ascii_untracked_path_is_skipped_silently(tmp_path, capsys):
    # G1: real git quotes the non-ASCII name (core.quotePath on, forced
    # locally so the test does not depend on ambient config), the tool parses
    # the quoted string verbatim, finds no such file, and says nothing.
    wt = _make_repo(tmp_path)
    (wt / "caf\u00e9.txt").write_text("caf\n", encoding="utf-8")
    (wt / "plain.txt").write_text("P\n", encoding="utf-8")

    status = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"],
                           capture_output=True, text=True, check=True).stdout
    assert '?? "caf\\303\\251.txt"' in status  # the quoted form the tool must not mishandle

    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"
    err = capsys.readouterr().err

    assert "could not copy" not in err  # the skip prints nothing at all
    assert r["files"] == 1
    assert r["bytes"] == len(b"P\n")
    assert (base / "untracked" / "plain.txt").read_text(encoding="utf-8") == "P\n"
    # the non-ASCII file is absent from the archive and from the inventory
    assert not (base / "untracked" / "caf\u00e9.txt").exists()
    assert not any("caf" in p.name for p in (base / "untracked").rglob("*"))
    assert list(_sums_map(base)) == ["untracked/plain.txt"]
    manifest = (base / "MANIFEST.txt").read_text(encoding="utf-8")
    assert "caf" not in manifest
    # and the call still reports a clean success for an incomplete copy
    assert r["files"] == 1


# ---------------------------------------------------------------------------
# G2: untracked symlink to a directory copies files from OUTSIDE the worktree
# ---------------------------------------------------------------------------

def test_g2_symlink_to_directory_copies_outside_worktree_contents(tool, tmp_path):
    # G2: only symlink-to-FILE is skipped; the directory loop follows the link
    # and copies the target's files into the archive as if they were the
    # worktree's untracked work.
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("S\n", encoding="utf-8")
    (wt / "linkdir").symlink_to(outside, target_is_directory=True)
    tool._git = FakeGit(diff="", status="?? linkdir\n")

    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"

    assert r["files"] == 1
    assert r["bytes"] == len(b"S\n")
    assert (base / "untracked" / "linkdir" / "secret.txt").read_text(encoding="utf-8") == "S\n"
    assert list(_sums_map(base)) == ["untracked/linkdir/secret.txt"]
    # the copied bytes came from outside the worktree and are recorded as if
    # they were worktree content (manifest + sums both list the link path)
    manifest = (base / "MANIFEST.txt").read_text(encoding="utf-8")
    assert "untracked/linkdir/secret.txt" in manifest


# ---------------------------------------------------------------------------
# G3: non-directory at the per-worktree destination aborts the run
# ---------------------------------------------------------------------------

def test_g3_non_directory_at_destination_raises_and_aborts(tool, tmp_path):
    # G3: base is rmtree'd without checking it is a directory; a stray FILE
    # at dest/<name> raises NotADirectoryError out of main (no per-tree note,
    # no skip), so the remaining worktrees would not be processed either.
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n")
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "wt").write_text("i am a file, not a directory\n", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        TOOL.preserve_worktree(wt, dest)

    # the stray file is untouched and nothing was copied
    assert (dest / "wt").read_text(encoding="utf-8").startswith("i am a file")
    assert not (dest / "untracked" / "a.txt").exists()


# ---------------------------------------------------------------------------
# G4: failing git status is indistinguishable from clean (then GAP-A)
# ---------------------------------------------------------------------------

def test_g4_git_status_failure_is_reported_as_clean_then_crash(tool, tmp_path, capsys):
    # G4: no rc check on `git status --porcelain`; a failing git looks clean,
    # so nothing is copied and the manifest write raises FileNotFoundError
    # (GAP-A) with no diagnostic naming git. A clean worktree also gives 0
    # files, so the operator cannot tell the two apart from the exit path.
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="", status_rc=128)

    with pytest.raises(FileNotFoundError):
        TOOL.preserve_worktree(wt, tmp_path / "dest")

    err = capsys.readouterr().err
    assert "not a git repository" not in err  # the tool never surfaces git's error
    assert "could not copy" not in err
    # the destination base was never created: no manifest, no partial inventory
    assert not (tmp_path / "dest" / "wt" / "MANIFEST.txt").exists()


# ---------------------------------------------------------------------------
# G5: failing git worktree list is a silent rc-0 no-op
# ---------------------------------------------------------------------------

def test_g5_git_worktree_list_failure_is_a_silent_zero_exit(tool, tmp_path, capsys):
    # G5: main does not check the listing rc, so a broken/foreign REPO is
    # reported as "0 worktree(s)" and exits 0 - a total no-op that looks like
    # success. This is also the default invocation (no worktree arguments).
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n", listing_rc=128)

    rc = TOOL.main(["--dest", str(tmp_path / "out")])
    out = capsys.readouterr().out

    assert rc == 0
    assert "for 0 worktree(s)" in out
    assert "Preserved 0 file(s)" in out
    assert not (tmp_path / "out" / "wt").exists()
    assert "could not copy" not in out and "not a git repository" not in out


# ---------------------------------------------------------------------------
# G6: failing git diff silently drops tracked.diff
# ---------------------------------------------------------------------------

def test_g6_git_diff_failure_drops_tracked_diff_silently(tool, tmp_path, capsys):
    # G6: no rc check on `git diff HEAD`; with a failing diff the tracked
    # changes vanish while untracked files are still copied, and the run
    # returns success with an inventory that has no tracked.diff.
    wt = tmp_path / "wt"
    _write(wt / "tracked_change.py", "c = 1\n")
    _write(wt / "new.txt", "N\n")
    tool._git = FakeGit(diff="", diff_rc=128, status="?? new.txt\n")

    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"
    err = capsys.readouterr().err

    assert "could not copy" not in err
    assert r["files"] == 1
    assert r["bytes"] == len(b"N\n")
    assert not (base / "tracked.diff").exists()
    assert list(_sums_map(base)) == ["untracked/new.txt"]
    manifest = (base / "MANIFEST.txt").read_text(encoding="utf-8")
    assert "tracked.diff" not in manifest
    # the tracked change is simply absent: no warning, no incomplete flag
    assert "tracked_change.py" not in manifest


# ---------------------------------------------------------------------------
# G7: --dest equal to the worktree's parent deletes the worktree via rmtree
# ---------------------------------------------------------------------------

def test_g7_destination_equal_to_worktree_parent_deletes_the_worktree(tool, tmp_path):
    # G7: base == dest/<name> == the worktree itself when --dest is the
    # worktree's parent, so shutil.rmtree(base) deletes the worktree BEFORE
    # the copy; the untracked file is then gone and the manifest write raises
    # FileNotFoundError. No guard stops this. Control: the same worktree with
    # a normal destination preserves it fine.
    wt = tmp_path / "wt"
    _write(wt / "x.txt", "X\n")
    tool._git = FakeGit(diff="", status="?? x.txt\n")

    # control: a normal destination outside the worktree is safe
    good = TOOL.preserve_worktree(wt, tmp_path / "good")
    assert good["files"] == 1
    assert (tmp_path / "good" / "wt" / "untracked" / "x.txt").read_text(encoding="utf-8") == "X\n"

    # now point the destination at the worktree's parent
    _write(wt / "x.txt", "X\n")  # recreate: the control run did not modify it
    with pytest.raises(FileNotFoundError):
        TOOL.preserve_worktree(wt, tmp_path)  # base == tmp_path/"wt" == wt
    assert not wt.exists(), "the worktree was deleted before anything was copied"
    assert not (tmp_path / "untracked" / "x.txt").exists()