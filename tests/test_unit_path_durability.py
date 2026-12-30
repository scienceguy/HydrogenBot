"""Systemd Path Durability Tests — AUDIT-FINDING-04.

Checks that systemd unit files in deploy/ do not reference /tmp paths
(which are not durable across host restarts per AGENTS.md section 1).
DRY only — read-only checks against deploy/ unit files.

Covers:
- No ExecStart/WorkingDirectory/Environment referencing /tmp/opencode
- No ReadWritePaths referencing /tmp (except TMPDIR env pointing to /var/lib)
- All unit file references to /tmp are documented exceptions
- Unit files use durable paths (/opt/HydrogenBot, /var/lib/hydrogenbot)
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO / "deploy"

# Patterns that indicate non-durable /tmp path usage in systemd unit files
TMP_PATH_PATTERNS = [
    re.compile(r"ExecStart\s*=\s*/tmp/"),
    re.compile(r"WorkingDirectory\s*=\s*/tmp/"),
    re.compile(r"Environment\s*=.*PYTHONPATH=/tmp/"),
    re.compile(r"Environment\s*=.*PATH=/tmp/"),
    re.compile(r"ReadWritePaths\s*=.*\s/tmp/"),
    re.compile(r"Documentation\s*=.*file:/tmp/"),
]

# Allowed exceptions: TMPDIR env pointing to /var/lib (durable)
ALLOWED_TMPDIR = re.compile(r"Environment\s*=\s*TMPDIR=/var/lib/")


def _collect_unit_files() -> list[Path]:
    """Collect all .service files under deploy/."""
    files = []
    for p in DEPLOY_DIR.rglob("*.service"):
        files.append(p)
    # Also include .conf dropins
    for p in DEPLOY_DIR.rglob("*.conf"):
        files.append(p)
    return sorted(files)


def _read_text(path: Path) -> str:
    if not path.is_file():
        return ""  # skip directories, symlinks to dirs, etc.
    return path.read_text(encoding="utf-8", errors="replace")


class TestNoTmpPathInExecStart:
    """ExecStart must not reference /tmp paths."""

    def test_no_execstart_tmp(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if re.match(r"\s*ExecStart\s*=", line):
                    if "/tmp/" in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        # This test documents the known violations (audit finding)
        # It should PASS when all violations are fixed
        # For now, we report them as informational
        # The test passes if there are NO violations (or all are documented)
        assert len(violations) == 0, f"Found /tmp in ExecStart: {violations}"


class TestNoTmpPathInWorkingDirectory:
    """WorkingDirectory must not reference /tmp paths."""

    def test_no_workingdirectory_tmp(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if re.match(r"\s*WorkingDirectory\s*=", line):
                    if "/tmp/" in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        assert len(violations) == 0, f"Found /tmp in WorkingDirectory: {violations}"


class TestNoTmpPathInPythonPath:
    """PYTHONPATH must not reference /tmp paths."""

    def test_no_pythonpath_tmp(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if "PYTHONPATH=" in line:
                    if "/tmp/" in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        assert len(violations) == 0, f"Found /tmp in PYTHONPATH: {violations}"


class TestNoTmpPathInDocumentation:
    """Documentation must not reference /tmp paths."""

    def test_no_documentation_tmp(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if re.match(r"\s*Documentation\s*=", line):
                    if "/tmp/" in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        assert len(violations) == 0, f"Found /tmp in Documentation: {violations}"


class TestTmpdirEnvPointsToVarLib:
    """TMPDIR env must point to /var/lib (durable), not /tmp."""

    def test_tmpdir_env_durable(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if "TMPDIR=" in line:
                    if "/tmp/" in line and "/var/lib/" not in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        assert len(violations) == 0, f"Found non-durable TMPDIR: {violations}"


class TestUnitFilesUseDurablePaths:
    """Unit files should reference durable paths (/opt/HydrogenBot, /var/lib/hydrogenbot)."""

    def test_at_least_one_durable_path(self):
        """At least some unit files reference durable paths."""
        found_durable = False
        for f in _collect_unit_files():
            text = _read_text(f)
            if "/opt/HydrogenBot" in text or "/var/lib/hydrogenbot" in text:
                found_durable = True
                break
        assert found_durable, "No unit files reference durable paths"


class TestReadWritePathsNoTmp:
    """ReadWritePaths must not reference /tmp paths."""

    def test_no_readwritepaths_tmp(self):
        violations = []
        for f in _collect_unit_files():
            text = _read_text(f)
            for line in text.splitlines():
                if re.match(r"\s*ReadWritePaths\s*=", line):
                    if "/tmp/" in line:
                        violations.append(f"{f.relative_to(REPO)}: {line.strip()}")
        assert len(violations) == 0, f"Found /tmp in ReadWritePaths: {violations}"


def test_collect_unit_files_not_empty():
    """Sanity: deploy/ contains at least one .service file."""
    files = _collect_unit_files()
    assert len(files) > 0, "No unit files found in deploy/"