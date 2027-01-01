#!/usr/bin/env python3
"""GAP64-13: Unit tests for scripts/verify_review_marked.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover is_condition, added_test_lines,
parse_added, changed_paths, changed_function_names, test_coverage_ok,
unreviewed, main, plus constants MONEY_PATH, COND_FORMS, MARKER, MIN_REASON.
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import verify_review_marked as v  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_money_path(self):
        assert "trader.py" in v.MONEY_PATH
        assert "risk.py" in v.MONEY_PATH
        assert "signals.py" in v.MONEY_PATH
        assert "gates.py" in v.MONEY_PATH
        assert "fees.py" in v.MONEY_PATH
        assert "kalshi_client.py" in v.MONEY_PATH
        assert "market_finder.py" in v.MONEY_PATH
        assert "other.py" not in v.MONEY_PATH

    def test_cond_forms(self):
        assert "if " in v.COND_FORMS
        assert "elif " in v.COND_FORMS
        assert "while " in v.COND_FORMS
        assert "assert " in v.COND_FORMS

    def test_marker_matches(self):
        m = v.MARKER.search("# reviewed: no-trade when below floor")
        assert m is not None
        assert m.group(1) == "no-trade when below floor"

    def test_marker_too_short_reason(self):
        assert v.MARKER.search("# reviewed: abc") is None

    def test_marker_no_space(self):
        # \s* matches zero spaces, so #reviewed: DOES match
        assert v.MARKER.search("#reviewed: reason here") is not None

    def test_min_reason(self):
        assert v.MIN_REASON == 8


# =====================================================================
# is_condition
# =====================================================================

class TestIsCondition:
    def test_if(self):
        assert v.is_condition("if x > 0:") is True
        assert v.is_condition("  if x:") is True

    def test_elif(self):
        assert v.is_condition("elif x == 1:") is True

    def test_while(self):
        assert v.is_condition("while True:") is True

    def test_assert(self):
        assert v.is_condition("assert balance >= 0") is True

    def test_not_condition(self):
        assert v.is_condition("x = 1") is False
        assert v.is_condition("return balance") is False
        assert v.is_condition("def foo():") is False
        assert v.is_condition("") is False
        assert v.is_condition("   ") is False


# =====================================================================
# parse_added
# =====================================================================

class TestParseAdded:
    def test_basic_diff(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "--- a/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1,3 +1,4 @@\n"
            " x = 1\n"
            "+if balance < cash_floor:  # reviewed: no-trade\n"
            "    return\n"
        )
        out = v.parse_added(diff)
        assert len(out) == 1
        path, lineno, src = out[0]
        assert path == "trader.py"
        assert lineno == 2
        assert src == "if balance < cash_floor:  # reviewed: no-trade"

    def test_removed_lines_do_not_advance(self):
        diff = (
            "diff --git a/risk.py b/risk.py\n"
            "--- a/risk.py\n"
            "+++ b/risk.py\n"
            "@@ -1,4 +1,4 @@\n"
            "-old = 1\n"
            "+new = 2\n"
            " y = 3\n"
        )
        out = v.parse_added(diff)
        # Only added (+) lines appear in output; context lines are not added.
        # new = 2 is at new-file line 1 (after @@ +1)
        assert len(out) == 1
        assert out[0] == ("risk.py", 1, "new = 2")

    def test_non_money_path_file(self):
        diff = (
            "diff --git a/other.py b/other.py\n"
            "--- a/other.py\n"
            "+++ b/other.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
        )
        out = v.parse_added(diff)
        # parse_added returns ALL added lines regardless of file
        assert len(out) == 1
        assert out[0][0] == "other.py"

    def test_multiple_files(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
            "diff --git a/risk.py b/risk.py\n"
            "+++ b/risk.py\n"
            "@@ -1 +1 @@\n"
            "+if y:\n"
        )
        out = v.parse_added(diff)
        assert len(out) == 2
        assert out[0][0] == "trader.py"
        assert out[1][0] == "risk.py"

    def test_no_plus_lines(self):
        diff = "diff --git a/trader.py b/trader.py\n--- a/trader.py\n+++ b/trader.py\n"
        assert v.parse_added(diff) == []


# =====================================================================
# changed_paths
# =====================================================================

class TestChangedPaths:
    def test_basic(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "--- a/trader.py\n"
            "+++ b/trader.py\n"
            "diff --git a/risk.py b/risk.py\n"
            "--- a/risk.py\n"
            "+++ b/risk.py\n"
        )
        assert v.changed_paths(diff) == {"trader.py", "risk.py"}

    def test_deletion_excluded(self):
        diff = (
            "diff --git a/old.py b/old.py\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
        )
        assert v.changed_paths(diff) == set()

    def test_empty(self):
        assert v.changed_paths("") == set()


# =====================================================================
# added_test_lines
# =====================================================================

class TestAddedTestLines:
    def test_basic(self):
        diff = (
            "diff --git a/tests/test_foo.py b/tests/test_foo.py\n"
            "--- a/tests/test_foo.py\n"
            "+++ b/tests/test_foo.py\n"
            "@@ -1 +1,2 @@\n"
            " x = 1\n"
            "+assert my_func()\n"
        )
        out = v.added_test_lines(diff)
        assert out == ["assert my_func()"]

    def test_non_test_file_ignored(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+assert my_func()\n"
        )
        assert v.added_test_lines(diff) == []

    def test_multiple_lines(self):
        diff = (
            "diff --git a/tests/test_bar.py b/tests/test_bar.py\n"
            "+++ b/tests/test_bar.py\n"
            "@@ -1 +1,3 @@\n"
            " x\n"
            "+line1\n"
            "+line2\n"
        )
        out = v.added_test_lines(diff)
        assert out == ["line1", "line2"]

    def test_empty(self):
        assert v.added_test_lines("") == []


# =====================================================================
# changed_function_names
# =====================================================================

class TestChangedFunctionNames:
    def test_new_def(self):
        diff = (
            "diff --git a/signals.py b/signals.py\n"
            "+++ b/signals.py\n"
            "@@ -1 +1 @@\n"
            "+def my_new_func(cash):\n"
        )
        assert v.changed_function_names(diff) == {"my_new_func"}

    def test_def_with_space(self):
        diff = (
            "diff --git a/gates.py b/gates.py\n"
            "+++ b/gates.py\n"
            "@@ -1 +1 @@\n"
            "+def  foo_bar (x):\n"
        )
        assert v.changed_function_names(diff) == {"foo_bar"}

    def test_non_money_path(self):
        diff = (
            "diff --git a/utils.py b/utils.py\n"
            "+++ b/utils.py\n"
            "@@ -1 +1 @@\n"
            "+def helper():\n"
        )
        assert v.changed_function_names(diff) == set()

    def test_empty(self):
        assert v.changed_function_names("") == set()


# =====================================================================
# test_coverage_ok
# =====================================================================

class TestTestCoverageOk:
    def test_no_money_path(self):
        assert v.test_coverage_ok("diff --git a/README.md b/README.md\n") is True

    def test_money_path_no_test(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
        )
        assert v.test_coverage_ok(diff) is False

    def test_money_path_inline_fix_no_def(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+x = 1\n"
            "diff --git a/tests/test_x.py b/tests/test_x.py\n"
            "+++ b/tests/test_x.py\n"
            "@@ -1 +1 @@\n"
            "+assert True\n"
        )
        assert v.test_coverage_ok(diff) is True

    def test_money_path_with_def_and_test_reference(self):
        diff = (
            "diff --git a/risk.py b/risk.py\n"
            "+++ b/risk.py\n"
            "@@ -1 +1 @@\n"
            "+def check_risk():\n"
            "diff --git a/tests/test_risk.py b/tests/test_risk.py\n"
            "+++ b/tests/test_risk.py\n"
            "@@ -1 +1 @@\n"
            "+assert check_risk()\n"
        )
        assert v.test_coverage_ok(diff) is True

    def test_money_path_with_def_no_test_reference(self):
        diff = (
            "diff --git a/risk.py b/risk.py\n"
            "+++ b/risk.py\n"
            "@@ -1 +1 @@\n"
            "+def check_risk():\n"
            "diff --git a/tests/test_risk.py b/tests/test_risk.py\n"
            "+++ b/tests/test_risk.py\n"
            "@@ -1 +1 @@\n"
            "+assert True\n"
        )
        assert v.test_coverage_ok(diff) is False


# =====================================================================
# unreviewed
# =====================================================================

class TestUnreviewed:
    def test_condition_with_marker_on_line(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if balance < floor:  # reviewed: no-trade below floor\n"
        )
        assert v.unreviewed(diff) == []

    def test_condition_with_marker_above(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1,2 +1,3 @@\n"
            " x\n"
            "+# reviewed: check floor before trade\n"
            "+if balance < floor:\n"
        )
        assert v.unreviewed(diff) == []

    def test_condition_no_marker(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if balance < floor:\n"
        )
        out = v.unreviewed(diff)
        assert len(out) == 1
        assert out[0][0] == "trader.py"
        assert "if balance < floor:" in out[0][2]

    def test_marker_too_short(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if balance < floor:  # reviewed: ok\n"
        )
        out = v.unreviewed(diff)
        assert len(out) == 1  # "ok" is only 2 chars, less than MIN_REASON=8

    def test_non_condition_not_flagged(self):
        diff = (
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+x = 1\n"
        )
        assert v.unreviewed(diff) == []

    def test_non_money_path_not_flagged(self):
        diff = (
            "diff --git a/utils.py b/utils.py\n"
            "+++ b/utils.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
        )
        assert v.unreviewed(diff) == []


# =====================================================================
# main
# =====================================================================

class TestMain:
    def test_clean_diff(self, tmp_path, capsys):
        diff_file = tmp_path / "diff.txt"
        diff_file.write_text("diff --git a/README.md b/README.md\n")
        rc = v.main(["--diff-file", str(diff_file)])
        assert rc == 0
        assert "all clean" in capsys.readouterr().out

    def test_unreviewed_condition(self, tmp_path, capsys):
        diff_file = tmp_path / "diff.txt"
        diff_file.write_text(
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
        )
        rc = v.main(["--diff-file", str(diff_file)])
        assert rc == 1
        out = capsys.readouterr().out
        assert "without '# reviewed: <why>'" in out

    def test_missing_test(self, tmp_path, capsys):
        diff_file = tmp_path / "diff.txt"
        diff_file.write_text(
            "diff --git a/risk.py b/risk.py\n"
            "+++ b/risk.py\n"
            "@@ -1 +1 @@\n"
            "+def new_func():\n"
        )
        rc = v.main(["--diff-file", str(diff_file)])
        assert rc == 1
        out = capsys.readouterr().out
        assert "no test" in out.lower() or "does not reference" in out

    def test_allow_unreviewed(self, tmp_path, capsys):
        diff_file = tmp_path / "diff.txt"
        diff_file.write_text(
            "diff --git a/trader.py b/trader.py\n"
            "+++ b/trader.py\n"
            "@@ -1 +1 @@\n"
            "+if x:\n"
        )
        rc = v.main(["--diff-file", str(diff_file), "--allow-unreviewed"])
        # --allow-unreviewed is accepted but markers no longer fail the gate;
        # however B10 test coverage still applies, and there's no test
        assert rc == 1
