#!/usr/bin/env python3
"""Tests for scripts/run_audit.py - P0-4 audit wrapper with loud failure.

Pure/mocked: subprocess.run is faked (no real audit, no network/keys/services).
The module writes its result JSON to docs/audit_runs by default, so each test
that exercises run_audit() redirects AUDIT_DIR to tmp_path.

Covers:
- success: PASSED, findings parsed from "N findings", JSON written and equal to
  the returned dict, command/cwd/env/timeout construction, extra_args appended
- failure modes: non-zero exit (output preserved, error names code+stderr),
  empty/whitespace stdout, provider-error indicators (parametrized), missing
  ponytail-audit (FileNotFoundError), timeout, generic exception -> all FAILED
  with findings_count 0 and error populated
- findings parser quirks: first matching line wins; number must PRECEDE the
  keyword ("3 findings" counts, "FINDINGS: 7" does not - pinned current behavior)
- 0 findings with clean stdout is still PASSED (no findings is a pass)
- main(): exit 0/1, printed summary, --model recorded, error to stderr,
  --output writes the JSON result file
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOL_PATH = Path("/opt/HydrogenBot/scripts/run_audit.py")
_spec = importlib.util.spec_from_file_location("run_audit_under_test", TOOL_PATH)
ra = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ra)


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(
        args=["python3", "-m", "ponytail_audit"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _patch_run(monkeypatch, result=None, exc=None):
    def fake(*args, **kwargs):
        if exc is not None:
            raise exc
        return result

    monkeypatch.setattr(ra.subprocess, "run", fake)


def _redirected_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "AUDIT_DIR", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# module constants / success path
# ---------------------------------------------------------------------------

def test_module_paths_point_at_repo_audit_dir():
    assert ra.REPO_ROOT == Path("/opt/HydrogenBot")
    assert ra.AUDIT_DIR == ra.REPO_ROOT / "docs" / "audit_runs"
    assert ra.AUDIT_DIR.is_dir()


def test_success_parses_findings_writes_json_and_reports_command(
    monkeypatch, tmp_path
):
    out = _redirected_dir(monkeypatch, tmp_path)
    stdout = "3 findings from model gpt, run id abc\n"
    _patch_run(monkeypatch, _completed(stdout))

    res = ra.run_audit(model="gpt")

    assert res["status"] == "PASSED"
    assert res["findings_count"] == 3
    assert res["model"] == "gpt"
    assert res["error"] is None
    assert res["output"] == stdout
    assert res["run_id"].startswith("audit_")
    assert res["command"] == "python3 -m ponytail_audit"
    written = json.loads((out / f"{res['run_id']}.json").read_text())
    assert written == res
    assert written["timestamp"] == res["timestamp"]


def test_success_extra_args_appended_and_subprocess_kwargs(
    monkeypatch, tmp_path
):
    _redirected_dir(monkeypatch, tmp_path)
    captured = {}

    def fake(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _completed("1 finding")

    monkeypatch.setattr(ra.subprocess, "run", fake)
    res = ra.run_audit(model="auto", extra_args=["--deep", "x"])

    assert captured["cmd"] == [
        "python3",
        "-m",
        "ponytail_audit",
        "--deep",
        "x",
    ]
    kwargs = captured["kwargs"]
    assert kwargs["cwd"] == ra.REPO_ROOT
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 300
    assert kwargs["env"]["PYTHONPATH"] == str(ra.REPO_ROOT)
    assert kwargs["env"]["PATH"] == os.environ["PATH"]
    assert res["findings_count"] == 1


def test_extra_args_empty_list_is_same_as_none(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    captured = {}

    def fake(cmd, **kwargs):
        captured["cmd"] = cmd
        return _completed("2 findings")

    monkeypatch.setattr(ra.subprocess, "run", fake)
    ra.run_audit(extra_args=[])
    assert captured["cmd"] == ["python3", "-m", "ponytail_audit"]


def test_zero_findings_with_clean_stdout_is_still_passed(
    monkeypatch, tmp_path
):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed("Audit complete, no issues\n"))
    res = ra.run_audit()
    assert res["status"] == "PASSED"
    assert res["findings_count"] == 0


def test_findings_first_matching_line_wins(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(
        monkeypatch,
        _completed("nothing to see\n2 findings here\n7 findings later\n"),
    )
    assert ra.run_audit()["findings_count"] == 2


def test_findings_number_must_precede_keyword_quirk(monkeypatch, tmp_path):
    # Current behavior: the regex is (\d+)\s*finding, so a number AFTER the
    # keyword ("FINDINGS: 7") does not parse and yields 0 (still PASSED).
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed("FINDINGS: 7\n"))
    res = ra.run_audit()
    assert res["status"] == "PASSED"
    assert res["findings_count"] == 0


def test_findings_line_with_digit_but_no_pattern_does_not_count(
    monkeypatch, tmp_path
):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed("finding 3 issues\n"))
    assert ra.run_audit()["findings_count"] == 0


# ---------------------------------------------------------------------------
# failure modes
# ---------------------------------------------------------------------------

def test_non_zero_exit_is_failed_with_code_and_stderr(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    stdout, stderr = "partial output", "traceback: boom"
    _patch_run(
        monkeypatch, _completed(stdout, returncode=2, stderr=stderr)
    )
    res = ra.run_audit()

    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert res["output"] == stdout
    assert "Non-zero exit code 2" in res["error"]
    assert stderr in res["error"]


def test_empty_stdout_is_failed(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed(""))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert res["error"] == "Empty output from audit"


def test_whitespace_only_stdout_is_failed(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed("   \n\t\n"))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["error"] == "Empty output from audit"


@pytest.mark.parametrize(
    "indicator",
    [
        "provider error",
        "authentication failed",
        "rate limit",
        "quota exceeded",
        "model not available",
        "signup required",
        "api key",
        "unauthorized",
    ],
)
def test_provider_error_indicators_are_failed(
    monkeypatch, tmp_path, indicator
):
    # The wrapper returns on the FIRST matching indicator in its fixed list,
    # so the parametrize values are the exact list entries.
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed(f"Oops: {indicator}\n"))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert (
        f"Provider error detected in output: {indicator}"
        in res["error"]
    )


def test_provider_error_indicators_case_insensitive(
    monkeypatch, tmp_path
):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, _completed("RATE LIMIT HIT, retry later\n"))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert "rate limit" in res["error"]


def test_missing_ponytail_audit_is_failed(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, exc=FileNotFoundError("no such file"))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert "not found in PATH" in res["error"]
    assert "python3" in res["error"]


def test_timeout_is_failed(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(
        monkeypatch,
        exc=subprocess.TimeoutExpired(cmd=["python3"], timeout=300),
    )
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert res["error"] == "Audit timed out after 300s"


def test_generic_exception_is_failed(monkeypatch, tmp_path):
    _redirected_dir(monkeypatch, tmp_path)
    _patch_run(monkeypatch, exc=RuntimeError("kaboom"))
    res = ra.run_audit()
    assert res["status"] == "FAILED"
    assert res["findings_count"] == 0
    assert res["error"] == "Audit execution failed: kaboom"


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def _patch_main_result(monkeypatch, result):
    monkeypatch.setattr(ra, "run_audit", lambda **kwargs: dict(result))


def test_main_passed_exit_zero_prints_summary(
    monkeypatch, capsys
):
    _patch_main_result(
        monkeypatch,
        {
            "status": "PASSED",
            "findings_count": 4,
            "model": "m1",
            "run_id": "audit_1",
            "output": "4 findings",
            "error": None,
            "timestamp": 0.0,
            "command": "python3 -m ponytail_audit",
        },
    )
    monkeypatch.setattr(sys, "argv", ["run_audit.py", "--model", "m1"])
    with pytest.raises(SystemExit) as exc:
        ra.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Run ID: audit_1" in out
    assert "Status: PASSED" in out
    assert "Model: m1" in out
    assert "Findings: 4" in out


def test_main_failed_exit_one_and_error_on_stderr(
    monkeypatch, capsys
):
    _patch_main_result(
        monkeypatch,
        {
            "status": "FAILED",
            "findings_count": 0,
            "model": "auto",
            "run_id": "audit_2",
            "output": "",
            "error": "Empty output from audit",
            "timestamp": 0.0,
            "command": "python3 -m ponytail_audit",
        },
    )
    monkeypatch.setattr(sys, "argv", ["run_audit.py"])
    with pytest.raises(SystemExit) as exc:
        ra.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Status: FAILED" in captured.out
    assert "Error: Empty output from audit" in captured.err


def test_main_writes_output_file_when_given(monkeypatch, tmp_path, capsys):
    out_json = tmp_path / "result.json"
    _patch_main_result(
        monkeypatch,
        {
            "status": "PASSED",
            "findings_count": 1,
            "model": "m2",
            "run_id": "audit_3",
            "output": "1 finding",
            "error": None,
            "timestamp": 0.0,
            "command": "python3 -m ponytail_audit",
        },
    )
    monkeypatch.setattr(
        sys, "argv", ["run_audit.py", "--output", str(out_json)]
    )
    with pytest.raises(SystemExit) as exc:
        ra.main()
    assert exc.value.code == 0
    written = json.loads(out_json.read_text())
    assert written["status"] == "PASSED"
    assert written["findings_count"] == 1
    assert "Status: PASSED" in capsys.readouterr().out