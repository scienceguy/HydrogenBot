"""DRY-only unit tests for tools/preserve_worktree_work.py (GAP65-17).

Focus: the public, untested `preserve_worktree` plus the `_git`/`_sha256`/
`_copy` helpers and the `main` CLI wiring.

Fixtures are pure/mocked: the module's only side effects are the `_git`
subprocess calls and the two file helpers. `_git` is replaced with an in-test
fake; file content and destination layout use tmp_path. No live network,
keys, services, or production source edits.

Two CURRENT PRODUCTION GAPS are pinned as characterization tests (not fixed -
production edits are out of scope for this task), each commented with the gap
and reported to MemPalace:

  GAP-A: a clean worktree (nothing to copy) makes preserve_worktree raise
    FileNotFoundError because the destination base is never created before
    the MANIFEST.txt write. Reached directly and via `main --include-clean`.
  GAP-B: an OSError while copying an untracked file is a stderr "!" note and
    the run still returns success with a partial file set - no incompleteness
    signal in the return value or exit code.
"""

import hashlib
import importlib.util
import subprocess
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "preserve_worktree_work.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("pww_gap65_17", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TOOL = _load_tool()


class FakeGit:
    """Stand-in for the module's `_git`: records calls, returns canned output.

    `status` may be a single string (every path) or a dict mapping the worktree
    path string to that path's `git status --porcelain` output.
    """

    def __init__(self, diff="", status="", rc=0, listing="", status_by_path=None):
        self.diff = diff
        self.status = status
        self.status_by_path = status_by_path or {}
        self.rc = rc
        self.listing = listing
        self.calls = []

    def __call__(self, *args, cwd):
        self.calls.append((tuple(args), Path(cwd)))
        a = tuple(args)
        if a[:3] == ("worktree", "list", "--porcelain"):
            return subprocess.CompletedProcess(a, 0, self.listing, "")
        if a[:2] == ("diff", "HEAD"):
            return subprocess.CompletedProcess(a, self.rc, self.diff, "")
        if a[:2] == ("status", "--porcelain"):
            out = self.status_by_path.get(str(cwd), self.status)
            return subprocess.CompletedProcess(a, 0, out, "")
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


def test_sha256_matches_hashlib(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"\x00\x01binary\x02")
    assert TOOL._sha256(f) == hashlib.sha256(b"\x00\x01binary\x02").hexdigest()
    assert len(TOOL._sha256(f)) == 64


def test_copy_preserves_binary_bytes_and_creates_parents(tmp_path):
    src = tmp_path / "src" / "a.bin"
    dst = tmp_path / "deep" / "er" / "b.bin"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"\x00\x01\x02\xff")
    n = TOOL._copy(src, dst)
    assert n == 4
    assert dst.read_bytes() == b"\x00\x01\x02\xff"


def test_preserve_missing_worktree_skips_without_writing_dest(tool, tmp_path):
    wt = tmp_path / "gone"
    dest = tmp_path / "dest"
    r = TOOL.preserve_worktree(wt, dest)
    assert r == {"worktree": str(wt), "skipped": "missing"}
    assert not dest.exists()


def test_preserve_clean_worktree_raises_file_not_found(tool, tmp_path):
    # GAP-A: nothing to copy, so the destination base is never created and
    # the MANIFEST.txt write raises FileNotFoundError. The tool should write
    # a zero-file manifest (or skip cleanly) instead of crashing.
    wt = tmp_path / "wt"
    wt.mkdir()
    tool._git = FakeGit(diff="", status="")
    with pytest.raises(FileNotFoundError):
        TOOL.preserve_worktree(wt, tmp_path / "dest")
    assert not (tmp_path / "dest" / "wt").exists()


def test_preserve_tracked_diff_copied_and_summed(tool, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    diff = "@@ -1 +1 @@\n-a\n+b\n"
    tool._git = FakeGit(diff=diff, status=" M tracked.py\n")
    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"
    assert r["files"] == 1
    assert r["bytes"] == len(diff.encode("utf-8"))
    assert (base / "tracked.diff").read_text(encoding="utf-8") == diff
    sums = _sums_map(base)
    assert list(sums) == ["tracked.diff"]
    assert sums["tracked.diff"] == hashlib.sha256(diff.encode("utf-8")).hexdigest()
    manifest = (base / "MANIFEST.txt").read_text(encoding="utf-8")
    assert "files_copied: 1" in manifest
    assert "tracked.diff" in manifest


def test_preserve_untracked_files_copied_and_summed(tool, tmp_path):
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    _write(wt / "dir" / "b.txt", "B\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n?? dir/b.txt\n")
    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"
    assert r["files"] == 2
    assert (base / "untracked" / "a.txt").read_text(encoding="utf-8") == "A\n"
    assert (base / "untracked" / "dir" / "b.txt").read_text(encoding="utf-8") == "B\n"
    sums = _sums_map(base)
    assert sums["untracked/a.txt"] == hashlib.sha256(b"A\n").hexdigest()
    assert sums["untracked/dir/b.txt"] == hashlib.sha256(b"B\n").hexdigest()


def test_preserve_untracked_symlink_skipped_not_counted(tool, tmp_path):
    wt = tmp_path / "wt"
    _write(wt / "real.txt", "R\n")
    (wt / "link").symlink_to("real.txt")
    tool._git = FakeGit(diff="", status="?? real.txt\n?? link\n")
    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    base = tmp_path / "dest" / "wt"
    # symlinks are not evidence and are skipped, not counted
    assert r["files"] == 1
    assert (base / "untracked" / "real.txt").is_file()
    assert not (base / "untracked" / "link").exists()
    assert list(_sums_map(base)) == ["untracked/real.txt"]


def test_preserve_rerun_replaces_destination_base(tool, tmp_path):
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n")
    dest = tmp_path / "dest"
    first = TOOL.preserve_worktree(wt, dest)
    _write(dest / "wt" / "stale.txt", "stale\n")
    second = TOOL.preserve_worktree(wt, dest)
    assert first["files"] == second["files"] == 1
    base = dest / "wt"
    assert not (base / "stale.txt").exists()
    assert (base / "untracked" / "a.txt").read_text(encoding="utf-8") == "A\n"


def test_preserve_partial_copy_failure_reports_partial(tool, tmp_path, capsys):
    # GAP-B: one untracked copy raises OSError; the tool prints a stderr note
    # and still returns success with a partial file set and no incompleteness
    # signal. Pinned current behavior, reported to MemPalace.
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    _write(wt / "b.txt", "B\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n?? b.txt\n")
    real_copy = TOOL._copy

    def flaky(src, dst):
        if Path(src).name == "b.txt":
            raise OSError("disk full (injected)")
        return real_copy(src, dst)

    tool._copy = flaky
    r = TOOL.preserve_worktree(wt, tmp_path / "dest")
    err = capsys.readouterr().err
    assert "could not copy" in err
    assert r["files"] == 1
    assert r["bytes"] == len(b"A\n")
    base = tmp_path / "dest" / "wt"
    assert (base / "untracked" / "a.txt").is_file()
    assert not (base / "untracked" / "b.txt").exists()
    # the manifest/sum inventory describes only what was actually copied
    assert list(_sums_map(base)) == ["untracked/a.txt"]


def test_main_default_dest_and_returns_zero(tool, tmp_path, capsys, monkeypatch):
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(
        diff="", status="?? a.txt\n",
        listing="worktree %s\n" % wt,
    )
    recorded = []

    def fake_preserve(w, d):
        recorded.append((w, d))
        return {"files": 1, "bytes": 1, "dest": str(d)}

    monkeypatch.setattr(TOOL, "preserve_worktree", fake_preserve)
    rc = TOOL.main(["--dest", str(tmp_path / "out"), str(wt)])
    assert rc == 0
    assert recorded == [(wt, tmp_path / "out")]
    out = capsys.readouterr().out
    assert "Preserved 1 file(s)" in out
    assert "preservation is not a consolidation decision" in out.lower()


def test_main_explicit_paths_override_listing(tool, tmp_path, monkeypatch):
    listed = tmp_path / "listed"
    explicit = tmp_path / "explicit"
    for p in (listed, explicit):
        _write(p / "a.txt", "A\n")
    tool._git = FakeGit(
        diff="", status="?? a.txt\n",
        listing="worktree %s\nworktree %s\n" % (listed, explicit),
    )
    recorded = []
    monkeypatch.setattr(
        TOOL, "preserve_worktree",
        lambda w, d: recorded.append((w, d)) or {"files": 1, "bytes": 1},
    )
    rc = TOOL.main(["--dest", str(tmp_path / "out"), str(explicit)])
    assert rc == 0
    assert recorded == [(explicit, tmp_path / "out")]


def test_main_include_clean_visits_clean_worktrees(tool, tmp_path, monkeypatch):
    dirty = tmp_path / "dirty"
    clean = tmp_path / "clean"
    _write(dirty / "a.txt", "A\n")
    clean.mkdir()
    tool._git = FakeGit(
        diff="", status="",
        status_by_path={str(dirty): "?? a.txt\n", str(clean): ""},
        listing="worktree %s\nworktree %s\n" % (dirty, clean),
    )
    recorded = []
    monkeypatch.setattr(
        TOOL, "preserve_worktree",
        lambda w, d: recorded.append((w, d)) or {"files": 1, "bytes": 1},
    )
    rc = TOOL.main(["--dest", str(tmp_path / "out"), str(dirty), str(clean)])
    # without --include-clean only dirty worktrees are visited
    assert rc == 0
    assert [w for w, _ in recorded] == [dirty]
    assert not (tmp_path / "out" / "clean").exists()
    recorded.clear()
    rc = TOOL.main(["--dest", str(tmp_path / "out"), "--include-clean",
                    str(dirty), str(clean)])
    assert rc == 0
    assert [w for w, _ in recorded] == [dirty, clean]


def test_main_clean_worktree_with_include_clean_raises(tool, tmp_path, monkeypatch):
    # GAP-A via the CLI: --include-clean on a clean worktree crashes before
    # any manifest is written (FileNotFoundError), not a clean skip.
    clean = tmp_path / "clean"
    clean.mkdir()
    tool._git = FakeGit(diff="", status="", listing="worktree %s\n" % clean)
    with pytest.raises(FileNotFoundError):
        TOOL.main(["--dest", str(tmp_path / "out"), "--include-clean", str(clean)])


def test_main_clean_worktree_without_include_clean_prints_nothing(tool, tmp_path, capsys):
    clean = tmp_path / "clean"
    clean.mkdir()
    tool._git = FakeGit(diff="", status="", listing="worktree %s\n" % clean)
    rc = TOOL.main(["--dest", str(tmp_path / "out"), str(clean)])
    assert rc == 0
    # a skipped clean worktree prints no per-tree line and preserves 0 files
    out = capsys.readouterr().out
    assert "Preserved 0 file(s)" in out
    assert "nothing to preserve" not in out
    assert not (tmp_path / "out" / "clean").exists()


def test_main_missing_worktree_path_is_reported_not_fatal(tool, tmp_path, capsys):
    gone = tmp_path / "gone"
    tool._git = FakeGit(diff="", status="", listing="")
    rc = TOOL.main(["--dest", str(tmp_path / "out"), str(gone)])
    assert rc == 0
    assert "Preserved 0 file(s)" in capsys.readouterr().out
    assert not (tmp_path / "out" / "gone").exists()


def test_main_default_dest_is_the_evidence_archive(tool, tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n", listing="worktree %s\n" % wt)
    # redirect DEST_ROOT into tmp: the real evidence archive is not writable
    # by the test user, and this still pins the default relative location.
    monkeypatch.setattr(TOOL, "DEST_ROOT", tmp_path / "evidence")
    recorded = []
    monkeypatch.setattr(
        TOOL, "preserve_worktree",
        lambda w, d: recorded.append((w, d)) or {"files": 1, "bytes": 1},
    )
    rc = TOOL.main([str(wt)])
    assert rc == 0
    assert recorded == [(wt, tmp_path / "evidence" / "preserved_worktrees")]


def test_preserve_never_writes_into_the_worktree(tool, tmp_path):
    wt = tmp_path / "wt"
    _write(wt / "a.txt", "A\n")
    tool._git = FakeGit(diff="", status="?? a.txt\n")
    before = sorted(p.relative_to(wt).as_posix() for p in wt.rglob("*"))
    TOOL.preserve_worktree(wt, tmp_path / "dest")
    after = sorted(p.relative_to(wt).as_posix() for p in wt.rglob("*"))
    assert before == after
