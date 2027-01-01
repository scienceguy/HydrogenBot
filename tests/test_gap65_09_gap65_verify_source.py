"""GAP65-09: unit tests for scripts/verify_source.py public symbol
check_numbers(path) - the symbol not yet referenced by any test.

check_numbers reads a file and returns [(lineno, col, token, text)] for every
NUMBER token immediately followed (no whitespace between them) by a NAME token.
That is the write-path splice class ("0.94laub"): the tokenizer sees two
adjacent tokens, so "1e-9" (one NUMBER token) and numbers inside strings,
docstrings or before a comment are not findings. A missing path raises
FileNotFoundError; the caller-level skip lives in main().

Covers: clean sources (exponent/underscore/int/float/operators) -> [],
ascii splice with the exact tuple (1-based column, fused text, stripped source
line), string/docstring/comment/non-adjacent/name-before-number cases -> [],
underscore/exponent/int splices, multi-line reporting, a CJK splice built from
escapes (the test source stays ASCII-only), an empty/comment-only/whitespace
file, and the main() wiring (clean -> 0, splice -> 1 with NUMERIC SPLICE,
missing path skipped without a finding).

DRY only: pure text scanning, no network/keys/services; fixtures are temp files.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
for _p in (str(REPO), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import verify_source  # noqa: E402  repo-root script; importing has no side effects


def _write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


# ---------------------------------------------------------------- clean sources


def test_check_numbers_clean_source_returns_empty(tmp_path):
    p = _write(tmp_path, "clean.py",
               "x = 1e-9\ny = 0.5\nz = 1_000\nn = 42\ns = 0.94 + 1\n")
    assert verify_source.check_numbers(p) == []


def test_check_numbers_empty_comment_only_and_whitespace_files_return_empty(tmp_path):
    for name, text in (("empty.py", ""), ("comments.py", "# 0.94laub\n\n"),
                      ("ws.py", "   \n\t\n")):
        assert verify_source.check_numbers(_write(tmp_path, name, text)) == []


# ------------------------------------------------------------------- splices found


def test_check_numbers_finds_ascii_splice_with_exact_tuple(tmp_path):
    p = _write(tmp_path, "splice.py", "x = 0.94laub\n")
    assert verify_source.check_numbers(p) == [(1, 5, "0.94laub", "x = 0.94laub")]


def test_check_numbers_finds_splice_on_indented_line_with_stripped_source(tmp_path):
    p = _write(tmp_path, "indent.py", "    y = 0.94laub\n")
    assert verify_source.check_numbers(p) == [(1, 9, "0.94laub", "y = 0.94laub")]


def test_check_numbers_finds_splice_after_underscore_number(tmp_path):
    p = _write(tmp_path, "underscore.py", "x = 1_000abc\n")
    assert verify_source.check_numbers(p) == [(1, 5, "1_000abc", "x = 1_000abc")]


def test_check_numbers_finds_splice_with_exponent_base(tmp_path):
    # "1e-9" is one NUMBER token, so the fused text keeps the exponent intact.
    p = _write(tmp_path, "exp.py", "x = 1e-9a\n")
    assert verify_source.check_numbers(p) == [(1, 5, "1e-9a", "x = 1e-9a")]


def test_check_numbers_finds_integer_splice(tmp_path):
    p = _write(tmp_path, "int.py", "n = 42x\n")
    assert verify_source.check_numbers(p) == [(1, 5, "42x", "n = 42x")]


def test_check_numbers_reports_each_line_separately(tmp_path):
    p = _write(tmp_path, "multi.py", "a = 0.94x\nb = 0.94y\n")
    assert verify_source.check_numbers(p) == [
        (1, 5, "0.94x", "a = 0.94x"),
        (2, 5, "0.94y", "b = 0.94y"),
    ]


def test_check_numbers_finds_cjk_splice_built_from_escapes(tmp_path):
    # Built at runtime with escapes so the test source stays ASCII-only; the file
    # it writes really contains CJK, exactly as a real splice would.
    p = _write(tmp_path, "cjk.py", "x = 0.94\u4e2d\u6587\n")
    findings = verify_source.check_numbers(p)
    assert len(findings) == 1
    lineno, col, fused, src = findings[0]
    assert (lineno, col) == (1, 5)
    assert fused == "0.94\u4e2d\u6587"
    assert src == "x = 0.94\u4e2d\u6587"


# ------------------------------------------------------------ non-findings (code)


def test_check_numbers_ignores_number_inside_string_literal(tmp_path):
    p = _write(tmp_path, "string.py", 'print("0.94laub")\n')
    assert verify_source.check_numbers(p) == []


def test_check_numbers_ignores_number_inside_docstring(tmp_path):
    p = _write(tmp_path, "doc.py", '"""0.94laub"""\ny = 1\n')
    assert verify_source.check_numbers(p) == []


def test_check_numbers_ignores_number_before_a_comment(tmp_path):
    p = _write(tmp_path, "comment.py", "x = 0.94  # laub\n")
    assert verify_source.check_numbers(p) == []


def test_check_numbers_ignores_tokens_across_newlines(tmp_path):
    p = _write(tmp_path, "across.py", "x = 1\nfoo\n")
    assert verify_source.check_numbers(p) == []


def test_check_numbers_ignores_name_before_number(tmp_path):
    # The rule is NUMBER-then-NAME only; a NAME before a number is prose/code,
    # not a fused number.
    p = _write(tmp_path, "order.py", "x = laub0.94\n")
    assert verify_source.check_numbers(p) == []


# ------------------------------------------------------------------- error path


def test_check_numbers_raises_file_not_found_for_missing_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        verify_source.check_numbers(str(tmp_path / "nope.py"))


# ------------------------------------------------------------------- main wiring


def test_main_returns_zero_and_reports_clean_for_ascii_source(
        tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, "ok.py", "x = 0.94\ny = 1e-9\n")
    monkeypatch.setattr(sys, "argv", ["verify_source.py", p])
    assert verify_source.main() == 0
    out = capsys.readouterr().out
    assert "clean" in out
    assert "all clean" in out


def test_main_returns_one_and_reports_numeric_splice(
        tmp_path, monkeypatch, capsys):
    p = _write(tmp_path, "bad.py", "x = 0.94laub\n")
    monkeypatch.setattr(sys, "argv", ["verify_source.py", p])
    assert verify_source.main() == 1
    out = capsys.readouterr().out
    assert "NUMERIC SPLICE" in out
    assert "0.94laub" in out


def test_main_skips_a_missing_path_without_finding(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv",
                       ["verify_source.py", str(tmp_path / "gone.py")])
    assert verify_source.main() == 0
    assert "all clean" in capsys.readouterr().out