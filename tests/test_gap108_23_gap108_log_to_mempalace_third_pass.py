"""GAP108-23: third-pass edge audit of log_to_mempalace.py.

No existing suite references log_to_mempalace (grep over tests/: zero hits),
so this file is the only coverage. Pure/mocked: subprocess.run is replaced by
a fake; the real /usr/local/bin/mempalace is never invoked, no network, no
keys, ASCII-only, no production edits.

PINNED GAPS / EDGE BEHAVIOUR (documented, not fixed)
G1  A non-zero returncode of any kind (1, -15/SIGTERM, 99999, NaN, inf) is
    treated as failure: returns 1 and prints "ERROR: <stderr>". Fail-closed,
    but non-finite codes only reach the failure branch because `nan != 0`.
G2  subprocess.run returning None (or any object without returncode) raises
    AttributeError inside the try block, which the broad except swallows:
    returns 1 and prints the AttributeError text.
G3  Empty stderr on a non-zero returncode still returns 1 and prints
    "ERROR: " with an empty suffix - no crash, but a useless message.
G4  None stderr on failure prints "ERROR: None" - the f-string renders the
    null as the literal text "None" instead of reporting "no stderr".
G5  subprocess.TimeoutExpired (timeout=30) is swallowed by the broad
    `except Exception` and returns 1; the timeout text is printed.
G6  FileNotFoundError (mempalace binary missing) returns 1 with the
    FileNotFoundError text; no retry and no fallback binary.
G7  subprocess.run stdout is ignored on both paths: on success only the
    "SUCCESS: Logged to MemPalace" line prints; on failure stdout is not
    echoed, only stderr is - stderr is the sole failure channel.
G8  The command is fully hardcoded: /usr/local/bin/mempalace, --from-agent
    Xi, --correlation-id GAP13-03 and a fixed body string. The script takes
    no arguments and cannot log for any other lane or task.
G9  timeout=30 is passed verbatim (off-by-one boundary: not 29/31).
G10 Any exception type from subprocess.run (e.g. RuntimeError) is caught by
    the broad `except Exception` and returns 1.

BOUNDARY PINS (correct behaviour, not gaps)
B1  returncode 0 is the only success; 1 is failure (exact boundary).
B2  capture_output=True and text=True are both passed.
B3  __main__ exits 0 on success and 1 on failure (sys.exit plumbing).
"""
from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import log_to_mempalace as ltm  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / "log_to_mempalace.py"

EXPECTED_CMD = [
    "/usr/local/bin/mempalace",
    "logstream",
    "append",
    "--json",
    "--type",
    "status.update",
    "--stream",
    "project/hydrogenbot",
    "--room",
    "coordination",
    "--from-agent",
    "Xi",
    "--correlation-id",
    "GAP13-03",
    "--body",
    "Slot SLO scorecard metrics and missing data tests completed successfully",
]


class FakeSubprocess:
    """Stand-in for the subprocess module: records the call, returns or raises."""

    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.exc is not None:
            raise self.exc
        return self.result


@pytest.fixture
def fake(monkeypatch):
    """Install a fake subprocess module on the log_to_mempalace namespace."""

    def _install(result=None, exc=None):
        f = FakeSubprocess(result=result, exc=exc)
        monkeypatch.setattr(ltm, "subprocess", SimpleNamespace(run=f.run))
        return f

    return _install


class TestSuccessPath:
    def test_success_prints_success_and_returns_zero(self, fake, capsys):
        # B1
        f = fake(SimpleNamespace(returncode=0, stdout="", stderr=""))
        assert ltm.log_to_mempalace() == 0
        out = capsys.readouterr().out
        assert "SUCCESS: Logged to MemPalace" in out
        assert "ERROR" not in out

    def test_success_ignores_subprocess_stdout(self, fake, capsys):
        # G7
        fake(SimpleNamespace(returncode=0, stdout="IGNORED STDOUT\n", stderr=""))
        assert ltm.log_to_mempalace() == 0
        out = capsys.readouterr().out
        assert "IGNORED STDOUT" not in out
        assert "SUCCESS: Logged to MemPalace" in out


class TestFailurePaths:
    def test_failure_returns_one_and_prints_stderr_only(self, fake, capsys):
        # G7, B1
        f = fake(SimpleNamespace(returncode=1, stdout="IGNORED STDOUT\n", stderr="boom"))
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "ERROR: boom" in out
        assert "IGNORED STDOUT" not in out
        assert "SUCCESS" not in out
        assert len(f.calls) == 1

    def test_failure_with_empty_stderr_still_returns_one(self, fake, capsys):
        # G3
        fake(SimpleNamespace(returncode=1, stdout="", stderr=""))
        assert ltm.log_to_mempalace() == 1
        assert capsys.readouterr().out.strip() == "ERROR:"

    def test_failure_with_none_stderr_prints_literal_none(self, fake, capsys):
        # G4
        fake(SimpleNamespace(returncode=2, stdout=None, stderr=None))
        assert ltm.log_to_mempalace() == 1
        assert "ERROR: None" in capsys.readouterr().out

    def test_none_returncode_treated_as_failure(self, fake, capsys):
        # G2 boundary: None != 0, so a null returncode fails closed
        fake(SimpleNamespace(returncode=None, stdout="", stderr="bad"))
        assert ltm.log_to_mempalace() == 1
        assert "ERROR: bad" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "rc",
        [float("nan"), float("inf"), -15, 99999],
        ids=["nan", "inf", "negative", "huge"],
    )
    def test_non_finite_and_out_of_range_returncodes_fail_closed(self, fake, capsys, rc):
        # G1
        fake(SimpleNamespace(returncode=rc, stdout="", stderr="boom"))
        assert ltm.log_to_mempalace() == 1
        assert "ERROR: boom" in capsys.readouterr().out

    def test_subprocess_run_returning_none_returns_one(self, fake, capsys):
        # G2
        fake(None)
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "ERROR:" in out
        assert "NoneType" in out

    def test_missing_binary_returns_one(self, fake, capsys):
        # G6
        fake(exc=FileNotFoundError(2, "No such file or directory"))
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "ERROR:" in out
        assert "No such file or directory" in out

    def test_timeout_expired_returns_one(self, fake, capsys):
        # G5
        fake(exc=subprocess.TimeoutExpired(EXPECTED_CMD, 30))
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "ERROR:" in out
        assert "timed out" in out

    def test_unexpected_exception_from_run_returns_one(self, fake, capsys):
        # G10
        fake(exc=RuntimeError("kaboom"))
        assert ltm.log_to_mempalace() == 1
        assert "ERROR: kaboom" in capsys.readouterr().out


class TestCommandShape:
    def test_timeout_argument_is_exactly_30_seconds(self, fake):
        # G9
        f = fake(SimpleNamespace(returncode=0, stdout="", stderr=""))
        ltm.log_to_mempalace()
        _cmd, kwargs = f.calls[0]
        assert kwargs["timeout"] == 30

    def test_command_is_hardcoded_expected_argv(self, fake):
        # G8, B2
        f = fake(SimpleNamespace(returncode=0, stdout="", stderr=""))
        ltm.log_to_mempalace()
        cmd, kwargs = f.calls[0]
        assert cmd == EXPECTED_CMD
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True


class TestMainEntryPoint:
    def _fake_run(self, recorder, result):
        def run(cmd, **kwargs):
            recorder.append((cmd, kwargs))
            return result

        return run

    def test_main_exit_zero_on_success(self, monkeypatch, capsys):
        # B3
        calls = []
        monkeypatch.setattr(
            subprocess,
            "run",
            self._fake_run(calls, SimpleNamespace(returncode=0, stdout="", stderr="")),
        )
        with pytest.raises(SystemExit) as ei:
            runpy.run_path(str(SCRIPT), run_name="__main__")
        assert ei.value.code == 0
        out = capsys.readouterr().out
        assert "SUCCESS: Logged to MemPalace" in out
        assert len(calls) == 1
        assert calls[0][0] == EXPECTED_CMD

    def test_main_exit_one_on_failure(self, monkeypatch, capsys):
        # B3
        calls = []
        monkeypatch.setattr(
            subprocess,
            "run",
            self._fake_run(calls, SimpleNamespace(returncode=1, stdout="", stderr="bad")),
        )
        with pytest.raises(SystemExit) as ei:
            runpy.run_path(str(SCRIPT), run_name="__main__")
        assert ei.value.code == 1
        out = capsys.readouterr().out
        assert "ERROR: bad" in out
        assert "SUCCESS" not in out
        assert len(calls) == 1