#!/usr/bin/env python3
"""GAP54-01: tools/boot_dep_check.py audit (DRY only, pure/mocked fixtures).

Covers the boot dependency & environment lock check:
  * check_python_version: (pass, detail) tuple, passes on >=3.10
  * check_numpy_version: (pass, detail), ImportError -> (False, "numpy not
    installed"), version >= 1.26 passes
  * check_qlib_offline_commit: no Qlib git repo -> (False, "no Qlib git repo
    found in common locations"); commit >= 5435523 prefix/int passes; old
    commit fails; git failure recorded as not ok; all-repos must pass
  * check_qlib_contamination: no qlib -> (True, ...); qlib 0.9.7 -> (False,
    ...); other qlib version -> (True, ...); exception -> (False, error)
  * main: exits 0 when all checks pass, exits 1 when any fails; prints
    OVERALL STATUS

Pure/mocked: subprocess, os.path.isdir, importlib.metadata, and the check
functions of main are mocked. No network, no keys, no live services.
Production module read-only.

SECOND-PASS EDGES ADDED HERE (2027-01-02, each probed first):
  * Python boundary: 3.9.0 fails / 3.10.0 passes (the original only tested
    this interpreter's pass).
  * numpy 2.0.0 passes, two-part "1.26" parses, and 1.26.0rc1 (a prerelease
    of the minimum) passes because only major/minor are compared.
  * Malformed numpy version "unknown" raises ValueError out of the check
    (only ImportError is caught) - pinned as characterization.
  * Qlib commit past the minimum ("5435524...") passes via the int fallback,
    not the prefix; a non-hex commit fails closed with an "error:" detail
    instead of crashing.
  * Contamination is exact version equality: "0.9.7.post1" passes clean, and
    a distribution with no "Name" fails closed with "error checking qlib".
  * main runs all four checks and prints all four labels even when the first
    fails (no short-circuit).
  * A non-zero git exit (CalledProcessError) from the offline commit probe is
    recorded as (False, 'error: ...') by the broad except - fail closed, not a
    crash.
"""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")
import boot_dep_check as bdc  # noqa: E402


class TestCheckPythonVersion:
    def test_returns_tuple(self):
        ok, detail = bdc.check_python_version()
        assert isinstance(ok, bool)
        assert isinstance(detail, str)
        assert "." in detail

    def test_passes_on_this_interpreter(self):
        ok, _detail = bdc.check_python_version()
        # test interpreter is 3.12 (>= 3.10)
        assert ok is True


class TestCheckNumpyVersion:
    def test_import_error_fail_closed(self):
        with patch.dict("sys.modules", {"numpy": None}):
            ok, detail = bdc.check_numpy_version()
        assert ok is False
        assert "not installed" in detail

    def test_parses_version_and_threshold(self):
        fake = MagicMock()
        fake.__version__ = "1.26.4"
        with patch.dict("sys.modules", {"numpy": fake}):
            ok, detail = bdc.check_numpy_version()
        assert ok is True
        assert detail == "1.26.4"

    def test_old_numpy_fails(self):
        fake = MagicMock()
        fake.__version__ = "1.25.2"
        with patch.dict("sys.modules", {"numpy": fake}):
            ok, detail = bdc.check_numpy_version()
        assert ok is False
        assert detail == "1.25.2"


class TestCheckQlibOfflineCommit:
    def test_no_repo_found(self, tmp_path):
        # point every candidate dir at a non-existent path so no .git exists
        dirs = ["/nonexistent/qlib", "/nonexistent/Qlib"]
        with patch.object(bdc.os.path, "isdir", return_value=False), \
             patch.object(bdc.os.path, "expanduser",
                          lambda p: p.replace("~", "/nonexistent")):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is False
        assert "no Qlib git repo found" in detail

    def test_commit_meets_minimum(self):
        good = "5435523abcdef1234567890"
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          return_value=good + "\n"):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is True
        assert good[:7] in detail

    def test_old_commit_fails(self):
        old = "1234567"
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          return_value=old + "\n"):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is False

    def test_git_error_recorded_as_not_ok(self):
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          side_effect=subprocess.CalledProcessError(1, "git")):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is False
        assert "error:" in detail

    def test_all_repos_must_pass(self):
        good = "5435523abcdef1234567890"
        old = "1234567"
        calls = {"n": 0}

        def fake_check(*_a, **_k):
            calls["n"] += 1
            # first repo good, second repo old
            return (good if calls["n"] == 1 else old) + "\n"

        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          side_effect=fake_check):
            ok, _detail = bdc.check_qlib_offline_commit()
        assert ok is False  # one old repo fails the all() check


class TestCheckQlibContamination:
    def _dist(self, name, version, locate="/"):
        d = MagicMock()
        d.metadata = {"Name": name}
        d.version = version
        d.locate_file = lambda _p="": locate
        return d

    def test_no_qlib_clean(self):
        with patch.object(importlib.metadata, "distributions",
                          return_value=[]):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is True
        assert "clean" in detail.lower() or "no PyPI qlib" in detail

    def test_qlib_097_contamination_fails(self):
        with patch.object(importlib.metadata, "distributions",
                          return_value=[self._dist("qlib", "0.9.7")]):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is False
        assert "0.9.7" in detail

    def test_qlib_other_version_ok(self):
        with patch.object(importlib.metadata, "distributions",
                          return_value=[self._dist("qlib", "0.9.8")]):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is True
        assert "0.9.8" in detail

    def test_multiple_qlib_dists_097_wins(self):
        with patch.object(importlib.metadata, "distributions",
                          return_value=[self._dist("qlib", "0.9.8"),
                                        self._dist("qlib", "0.9.7")]):
            ok, _detail = bdc.check_qlib_contamination()
        assert ok is False

    def test_name_is_case_insensitive(self):
        with patch.object(importlib.metadata, "distributions",
                          return_value=[self._dist("Qlib", "0.9.7")]):
            ok, _detail = bdc.check_qlib_contamination()
        assert ok is False

    def test_exception_fails_closed(self):
        with patch.object(importlib.metadata, "distributions",
                          side_effect=RuntimeError("boom")):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is False
        assert "error checking qlib" in detail


class TestMainExitCode:
    def _patch_checks(self, results):
        # results: list of (ok, detail) in order py, numpy, qlib-commit, contam
        order = ["check_python_version", "check_numpy_version",
                 "check_qlib_offline_commit", "check_qlib_contamination"]

        def make(ok, detail):
            return MagicMock(return_value=(ok, detail))

        mocks = [make(*r) for r in results]
        return [patch.object(bdc, name, m) for name, m in zip(order, mocks)]

    def test_all_pass_exit_zero(self, capsys):
        patches = self._patch_checks([(True, "ok")] * 4)
        for p in patches:
            p.start()
        try:
            with pytest.raises(SystemExit) as exc:
                bdc.main()
            assert exc.value.code == 0
        finally:
            for p in patches:
                p.stop()
        out = capsys.readouterr().out
        assert "OVERALL STATUS: PASS" in out

    def test_any_fail_exit_one(self, capsys):
        patches = self._patch_checks([(True, "ok"), (True, "ok"),
                                     (False, "old commit"), (True, "ok")])
        for p in patches:
            p.start()
        try:
            with pytest.raises(SystemExit) as exc:
                bdc.main()
            assert exc.value.code == 1
        finally:
            for p in patches:
                p.stop()
        out = capsys.readouterr().out
        assert "OVERALL STATUS: FAIL" in out

    def test_python_fail_exit_one(self, capsys):
        patches = self._patch_checks([(False, "old python"), (True, "ok"),
                                     (True, "ok"), (True, "ok")])
        for p in patches:
            p.start()
        try:
            with pytest.raises(SystemExit) as exc:
                bdc.main()
            assert exc.value.code == 1
        finally:
            for p in patches:
                p.stop()


class TestConstants:
    def test_qlib_min_commit(self):
        assert bdc.QLIB_MIN_COMMIT == "5435523"

    def test_contaminating_version(self):
        assert bdc.CONTAMINATING_QLIB_VERSION == "0.9.7"

    def test_minimums(self):
        assert bdc.PYTHON_MIN == "3.10"
        assert bdc.NUMPY_MIN == "1.26.0"


# --- second-pass edges (probed; not in the original 22) ----------------------


def _dist(name, version, locate="/"):
    d = MagicMock()
    d.metadata = {"Name": name}
    d.version = version
    d.locate_file = lambda _p="": locate
    return d


class _NoNameDist:
    metadata = {}
    version = "0.9.8"

    def locate_file(self, p=""):
        return "/"


class TestPythonVersionBoundary:
    def test_python_39_fails_and_310_passes(self):
        with patch.object(sys, "version_info",
                          SimpleNamespace(major=3, minor=9, micro=0)):
            assert bdc.check_python_version() == (False, "3.9.0")
        with patch.object(sys, "version_info",
                          SimpleNamespace(major=3, minor=10, micro=0)):
            assert bdc.check_python_version() == (True, "3.10.0")


class TestNumpyVersionEdges:
    def test_numpy_2_passes(self):
        fake = MagicMock()
        fake.__version__ = "2.0.0"
        with patch.dict(sys.modules, {"numpy": fake}):
            assert bdc.check_numpy_version() == (True, "2.0.0")

    def test_numpy_two_part_version_parses(self):
        fake = MagicMock()
        fake.__version__ = "1.26"
        with patch.dict(sys.modules, {"numpy": fake}):
            assert bdc.check_numpy_version() == (True, "1.26")

    def test_numpy_prerelease_of_minimum_passes(self):
        fake = MagicMock()
        fake.__version__ = "1.26.0rc1"
        with patch.dict(sys.modules, {"numpy": fake}):
            assert bdc.check_numpy_version() == (True, "1.26.0rc1")


class TestNumpyMalformedVersionIsNotFailClosed:
    def test_malformed_version_raises_value_error(self):
        # Only ImportError is caught; a non-numeric version string raises
        # ValueError out of the check instead of returning (False, ...).
        fake = MagicMock()
        fake.__version__ = "unknown"
        with patch.dict(sys.modules, {"numpy": fake}):
            with pytest.raises(ValueError, match="invalid literal"):
                bdc.check_numpy_version()


class TestQlibCommitIntComparisonAndMalformedOutput:
    def test_commit_past_minimum_passes_via_int_comparison(self):
        commit = "5435524deadbeef"
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          return_value=commit + "\n"):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is True
        assert commit in detail

    def test_non_hex_commit_fails_closed_with_error_detail(self):
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          return_value="nothex\n"):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is False
        assert "error:" in detail
        assert "invalid literal" in detail


class TestQlibCommitGitFailureFailsClosed:
    def test_nonzero_git_exit_is_recorded_as_error_not_raised(self):
        # check_output raises CalledProcessError on a non-zero exit; the
        # broad except turns that into (False, 'error: ...') instead of
        # propagating, so a broken git invocation fails the boot check.
        err = subprocess.CalledProcessError(
            128, ["git", "-C", "/x", "rev-parse", "--short", "HEAD"])
        with patch.object(bdc.os.path, "isdir",
                          side_effect=lambda p: p.endswith("/.git")), \
             patch.object(bdc.subprocess, "check_output",
                          side_effect=err):
            ok, detail = bdc.check_qlib_offline_commit()
        assert ok is False
        assert "error:" in detail
        assert "128" in detail


class TestQlibContaminationVersionEqualityAndMetadata:
    def test_post_release_of_097_passes_clean_exact_equality(self):
        # The check compares version == "0.9.7" exactly, so 0.9.7.post1 is
        # treated as clean (characterization, not a requirement).
        with patch("importlib.metadata.distributions",
                   return_value=[_dist("qlib", "0.9.7.post1")]):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is True
        assert "no 0.9.7 contamination" in detail

    def test_distribution_without_name_fails_closed(self):
        with patch("importlib.metadata.distributions",
                   return_value=[_NoNameDist()]):
            ok, detail = bdc.check_qlib_contamination()
        assert ok is False
        assert "error checking qlib" in detail


class TestMainNoShortCircuit:
    def test_all_four_checks_run_when_first_fails(self, capsys):
        order = ["check_python_version", "check_numpy_version",
                 "check_qlib_offline_commit", "check_qlib_contamination"]
        mocks = {n: MagicMock(return_value=(True, "ok")) for n in order}
        mocks["check_python_version"].return_value = (False, "old python")
        patches = [patch.object(bdc, n, m) for n, m in mocks.items()]
        for p in patches:
            p.start()
        try:
            with pytest.raises(SystemExit) as exc:
                bdc.main()
            assert exc.value.code == 1
        finally:
            for p in patches:
                p.stop()
        out = capsys.readouterr().out
        assert all(m.call_count == 1 for m in mocks.values())
        for label in ["Python version", "numpy version",
                      "Qlib offline commit",
                      "PyPI qlib 0.9.7 contamination"]:
            assert label in out
        assert "OVERALL STATUS: FAIL" in out


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
