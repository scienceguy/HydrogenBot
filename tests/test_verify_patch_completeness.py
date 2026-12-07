"""Tests for tools/verify_patch_completeness.py - S-53's structural gate.

The defect class is Lane BQ's delivery defect, and it is used here as REAL data:
the published VETO landing a168012 carried five files, and the delivered
corrected.diff carried four while its PROVENANCE defined five. So the happy
path and the failure path both run against a patch that git actually produced,
and the only hand-written text is the manifest - which is the artifact S-53
says a delivery must carry.
"""
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "verify_patch_completeness.py"
sys.path.insert(0, str(TOOL.parent))

import verify_patch_completeness as vpc  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
# a168012: the real published five-file VETO landing. Its parent e64e633 is the
# tree the patch applies to; b31b4d1 (its descendant, post-landing) does not.
VETO_COMMIT = "a168012"
VETO_PARENT = "e64e63388d14169ef09183dc61fa29bc9d47089f"
VETO_HEAD = "b31b4d145ac8708bf6dca58d724133248a87c490"
VETO_FILES = [
    "config.py",
    "llm_eval.py",
    "tests/test_llm_veto_repo_q.py",
    "tests/test_trader.py",
    "trader.py",
]


def _format_patch(tmp_path, commit=VETO_COMMIT):
    """A patch git really produced, in a temp dir the repo never sees."""
    out = tmp_path / "patch.diff"
    subprocess.run(
        ["git", "format-patch", "-1", commit, "--stdout"],
        cwd=str(REPO),
        check=True,
        stdout=out.open("wb"),
    )
    return out


def _manifest(tmp_path, files, base=VETO_PARENT):
    path = tmp_path / "MANIFEST.md"
    lines = ["MANIFEST (test) - the file set the change represents", "base: " + base, "FILES:"]
    lines.extend("  " + f for f in files)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run(tmp_path, manifest, patch):
    return vpc.main(["--manifest", str(manifest), "--repo", str(REPO), str(patch)])


def test_complete_patch_and_manifest_agree_and_exit_zero(tmp_path, capsys):
    """A real published commit plus the manifest naming its five files must pass."""
    patch = _format_patch(tmp_path)
    manifest = _manifest(tmp_path, VETO_FILES)
    code = _run(tmp_path, manifest, patch)
    out = capsys.readouterr().out
    assert code == 0
    assert "OK declared=5 touched=5 missing=0 extra=0" in out


def test_missing_file_is_a_failure_named_missing(tmp_path, capsys):
    """BQ's defect: the manifest declares the test file, the patch lacks it."""
    patch = _format_patch(tmp_path)
    full = patch.read_text(encoding="utf-8", errors="replace")
    lines = full.splitlines(keepends=True)
    kept, skipping = [], False
    for line in lines:
        if line.startswith("diff --git "):
            skipping = "tests/test_llm_veto_repo_q.py" in line
        if not skipping:
            kept.append(line)
    patch.write_text("".join(kept), encoding="utf-8")
    manifest = _manifest(tmp_path, VETO_FILES)
    code = _run(tmp_path, manifest, patch)
    out = capsys.readouterr().out
    assert code == 1
    assert "missing=1" in out
    assert "MISSING" in out and "tests/test_llm_veto_repo_q.py" in out


def test_extra_file_is_a_failure_named_extra(tmp_path, capsys):
    """The reverse: the patch carries a file the manifest never names."""
    patch = _format_patch(tmp_path)
    manifest = _manifest(tmp_path, [f for f in VETO_FILES if f != "trader.py"])
    code = _run(tmp_path, manifest, patch)
    out = capsys.readouterr().out
    assert code == 1
    assert "extra=1" in out
    assert "EXTRA" in out and "trader.py" in out


def test_nonexistent_base_is_a_failure_named_base(tmp_path, capsys):
    """A manifest claiming a base that does not resolve cannot pass."""
    patch = _format_patch(tmp_path)
    manifest = _manifest(tmp_path, VETO_FILES, base="0" * 40)
    code = _run(tmp_path, manifest, patch)
    out = capsys.readouterr().out
    assert code == 1
    assert "BASE" in out and "unknown base" in out and "0" * 40 in out


def test_context_that_does_not_apply_to_the_claimed_base_fails(tmp_path, capsys):
    """Right file set, wrong base: the same patch against a post-landing tree."""
    patch = _format_patch(tmp_path)
    manifest = _manifest(tmp_path, VETO_FILES, base=VETO_HEAD)
    code = _run(tmp_path, manifest, patch)
    out = capsys.readouterr().out
    assert code == 1
    assert "BASE" in out and "does not apply" in out


def test_sha256sums_manifest_form_names_the_same_set(tmp_path, capsys):
    """The other accepted manifest form: a sibling SHA256SUMS."""
    patch = _format_patch(tmp_path)
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(
        "".join("%s  %s\n" % ("0" * 64, f) for f in VETO_FILES), encoding="utf-8"
    )
    code = _run(tmp_path, sums, patch)
    out = capsys.readouterr().out
    assert code == 0
    assert "form=SHA256SUMS" in out and "missing=0 extra=0" in out


def test_a_new_file_takes_its_path_from_the_plus_plus_line():
    """`--- /dev/null` means a new file; the manifest names what is created."""
    text = (
        "diff --git a/tests/test_brand_new.py b/tests/test_brand_new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/tests/test_brand_new.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_it():\n"
        "+    assert True\n"
    )
    assert vpc.patch_paths(text) == ["tests/test_brand_new.py"]


def test_a_manifest_that_declares_nothing_is_not_a_pass(tmp_path, capsys):
    """No declared file set means nothing was verified, so it cannot exit 0."""
    with pytest.raises(vpc.GateError):
        vpc.manifest_paths("PROVENANCE for some lane\nruns: 4 suites, all green\n")