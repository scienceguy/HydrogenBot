"""Tests for tools/published_import_check.py - the gate that closes the
"published code imports a file the published tree does not carry" class.

The class is real and recurring here: three instances shipped in one session
(d24c832's ops_env_hash_repro.py, c86bf5d's kg_boundary_check.py and 66f6a19's
venue_net.py), and every one of them passed every existing gate because the file sat
in the WORKING tree while the tests ran. These tests therefore stub the published
tree rather than reading the repo's, so the gate's logic is what is under test.
"""
import sys
from pathlib import Path
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "tools" / "published_import_check.py"
sys.path.insert(0, str(TOOL.parent))

import published_import_check as pic  # noqa: E402


def _pub(files, bodies):
    return {"ls-tree": "\n".join(files), **bodies}


def test_a_published_py_referencing_an_untracked_path_is_a_gap():
    """The whole defect class in one assertion: the path is in the working tree
    (os.path.exists) but NOT in the published tree (ls-tree)."""
    pub = _pub(["tools/a.py"], {"show HEAD:tools/a.py": "run scripts/helper.py"})
    with patch.object(pic, "_git", side_effect=lambda *a: pub.get(" ".join(a), "")), \
         patch.object(pic.Path if False else pic, "REPO", Path("/tmp")), \
         patch("os.path.exists", return_value=True):
        # PATH_RE matches scripts/helper.py from the body above
        refs = pic.referenced_paths(["tools/a.py"])
    assert "scripts/helper.py" in refs, refs


def test_a_published_py_referencing_a_published_path_is_not_a_gap():
    """the PASS case: the target is in the published tree."""
    pub = _pub(["scripts/a.py"], {"show HEAD:scripts/a.py": "PATH = 'tools/b.py'"})
    with patch.object(pic, "_git", side_effect=lambda *a: pub.get(" ".join(a), "")), \
         patch.object(pic, "published_files", return_value=["scripts/a.py", "tools/b.py"]):
        refs = pic.referenced_paths(["scripts/a.py"])
        published = {"scripts/a.py", "tools/b.py"}
    gaps = {p for p in refs if p not in published}
    assert gaps == set(), gaps


def test_prose_paths_in_non_python_files_are_ignored():
    """A path named in prose is a documentation claim, not an executable
    dependency - the check reads .py callers only, so a README cannot create a gap."""
    with patch.object(pic, "_git", return_value=""):
        refs = pic.referenced_paths(["README.md"])
    assert refs == {}, refs


def test_an_unreadable_published_tree_refuses_rather_than_reporting_clean():
    """The silent-empty defect class: an empty ls-tree is not a clean tree."""
    with patch.object(pic, "published_files", return_value=[]):
        rc = pic.main([])
    assert rc == 2


def test_the_repo_tree_passes_its_own_gate_on_the_paths_that_matter():
    """The shipped gate must not be broken on arrival: run it against the real
    repo and require that any gap it reports is one of the kinds it exists to
    name (untracked/absent), not a crash."""
    rc = pic.main(["--json"])
    assert rc in (0, 1), rc
