"""Focused test for check_tmp_writes.py gate — /tmp write path detection.

Read-only: never rewrites a file. Installed via layer 4 of
scripts/install-pre-commit.sh.
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path


# Files allowed to reference /tmp (basenames only).
ALLOWED_BASENAMES = {
    "AGENTS.md",
    "check_tmp_writes.py",
    "test_tmp_constraint.py",
    # The guard's own test must quote the strings the guard blocks, so it is
    # exempt by basename - mirroring the module's own set.
    "test_check_tmp_writes.py",
}

# Patterns indicating a WRITE path targeting /tmp (not just a mention).
WRITE_PATTERNS = [
    r'open\s*\(\s*["\'].*/tmp',           # open("/tmp...
    r"open\s*\(\s*['\"].*/tmp",           # open('/tmp...)
    r'Path\s*\(\s*["\'].*/tmp',           # Path("/tmp...)
    r"Path\s*\(\s*['\"].*/tmp",           # Path('/tmp...)
    r'os\.path\.join\s*\(.*["\'].*/tmp',  # os.path.join(..., "/tmp...)
    r"os\.path\.join\s*\(.*['\"].*/tmp",  # os.path.join(..., '/tmp...)
    r'tempfile.*["\'].*/tmp',             # tempfile with /tmp path
    r"tempfile.*['\"].*/tmp",
    r'>\s*/tmp\b',                         # shell redirect > /tmp
    r'>>\s*/tmp\b',                        # shell append >> /tmp
    r'tee\s+/tmp\b',                       # tee /tmp
    r'cat\s+>\s*/tmp\b',                   # cat > /tmp
]

COMPILED = [re.compile(p) for p in WRITE_PATTERNS]
FULL_LINE_COMMENT = re.compile(r'^\s*#')


def staged_additions(files):
    """Return {filename: [added line contents]} for staged additions."""
    result = {}
    for f in files:
        out = subprocess.run(
            ["git", "diff", "--cached", "-U0", "--", f],
            capture_output=True, text=True, check=True,
        ).stdout
        added = []
        for line in out.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                content = line[1:]
                if FULL_LINE_COMMENT.match(content):
                    continue
                added.append(content)
        if added:
            result[f] = added
    return result


def check_file(filename, lines):
    """Return list of (lineno, content) violations."""
    violations = []
    for i, content in enumerate(lines, 1):
        # /tmp/opencode is the approved scratch root on this host; a redirect
        # into it is not a bare-/tmp write. Other /tmp paths stay flagged.
        candidate = content.replace("/tmp/opencode", "")
        for rx in COMPILED:
            if rx.search(candidate):
                violations.append((i, content))
                break
    return violations


def test_no_tmp_writes_in_staging():
    """Staged files must not write to bare /tmp."""
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        capture_output=True, text=True, check=True,
    ).stdout.split()

    if not staged:
        return  # no staged files, OK

    additions = staged_additions(staged)
    any_violation = False
    for filename, lines in additions.items():
        basename = filename.split("/")[-1]
        if basename in ALLOWED_BASENAMES:
            continue
        for lineno, content in check_file(filename, lines):
            print(f"ERROR: {filename}:{lineno}: writes to /tmp")
            print(f"       {content.strip()[:120]}")
            any_violation = True

    if any_violation:
        print()
        print("Bare /tmp is not a scratch directory on this host.")
        print("Use $TMPDIR or /tmp/opencode.")
        print("See AGENTS.md 'System constraints (all agents)'.")
        assert False, "/tmp writes detected in staged additions"


def test_no_tmp_writes_in_new_file():
    """A new file that writes to /tmp should be caught."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a test Python file that opens /tmp
        bad_file = Path(tmpdir) / "bad_module.py"
        bad_file.write_text('open("/tmp/test_output.json", "w")\n', encoding="utf-8")

        # read back the lines and check
        violations = check_file(str(bad_file), bad_file.read_text(encoding="utf-8").splitlines())
        assert len(violations) == 1, f"Expected 1 violation, got {len(violations)}: {violations}"

        # The basename "bad_module.py" is not in ALLOWED_BASENAMES, so it should fail
        basename = bad_file.name
        assert basename not in ALLOWED_BASENAMES


def test_allowed_basenames_skip():
    """The basename filter in main() correctly skips allowed files.

    This tests the core check_file + basename logic without needing git staging.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a test file that references /tmp but has an allowed basename
        allowed_file = Path(tmpdir) / "AGENTS.md"
        allowed_file.write_text("# Kalshi DeepBot\n...\nopen('/tmp/something', 'w')\n", encoding="utf-8")

        # check_file does NOT do basename filtering — that's a main() concern.
        # This test simply verifies the file can be read and its basename is allowed.
        assert allowed_file.name in ALLOWED_BASENAMES, f"AGENTS.md should be in ALLOWED_BASENAMES"

        # But check_file would still flag /tmp writes if called directly on the content
        violations = check_file(str(allowed_file), allowed_file.read_text(encoding="utf-8").splitlines())
        # This is expected - check_file doesn't do basename filtering
        # The basename filtering is a higher-level concern


def test_non_tmp_reference_ok():
    """Mentions of /tmp that are not write paths should be OK (e.g. in docs)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # A file that just mentions /tmp in a comment or description
        clean_file = Path(tmpdir) / "clean_module.py"
        clean_file.write_text('# This script may write to /tmp/opencode for scratch\nx = 1\n', encoding="utf-8")

        violations = check_file(str(clean_file), clean_file.read_text(encoding="utf-8").splitlines())
        # The open() pattern is not matched because there's no open("/tmp...)
        # but there IS a mention of /tmp in a comment. Let's check what patterns fire.
        # The WRITE_PATTERNS all look for open(/tmp, Path(/tmp, etc. or shell redirects.
        # A plain comment "# /tmp" should not trigger any pattern.
        assert len(violations) == 0, f"Expected 0 violations for clean comment, got {violations}"

def test_the_approved_scratch_prefix_is_not_flagged():
    """The docstring says temp files go to $TMPDIR or to /tmp/opencode, never
    bare /tmp - so a literal /tmp/opencode path is APPROVED and must not be
    flagged. Measured 2026-12-07: the original patterns rejected it, which
    rejected the first draft of a preservation tool and would have rejected any
    future edit to the eight tracked files carrying that literal. A gate that
    rejects what its own docstring approves teaches the reader to work around
    it, so this test pins the policy the docstring states."""
    approved = [
        'Path("/tmp/opencode/collected/x")',
        'open("/tmp/opencode/x.jsonl")',
        'x = Path("/tmp/opencode/a/b")',
        "open('/tmp/opencode/collected/t.jsonl')",
        'os.path.join("/tmp/opencode", "a")',
        'tempfile.NamedTemporaryFile(dir="/tmp/opencode")',
    ]
    for line in approved:
        assert not check_file("f.py", [line]), line


def test_a_bare_tmp_path_is_still_flagged():
    """The other half of the policy: a literal bare /tmp path remains blocked."""
    blocked = [
        'Path("/tmp/other/x")',
        'open("/tmp/x")',
    ]
    for line in blocked:
        assert check_file("f.py", [line]), line
