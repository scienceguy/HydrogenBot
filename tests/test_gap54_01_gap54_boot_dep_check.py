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
"""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys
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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
