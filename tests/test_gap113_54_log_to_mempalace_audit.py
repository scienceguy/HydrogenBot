#!/usr/bin/env python3
"""GAP113-54: deep edge audit of log_to_mempalace.py.

DRY only. Pure/mocked fixtures: subprocess.run is replaced by a fake, the real
/usr/local/bin/mempalace is never invoked. No network, no keys, ASCII-only, no
production edits.

EXISTING COVERAGE (NOT duplicated here):
  * tests/test_gap108_23_gap108_log_to_mempalace_third_pass.py pins G1-G10
    (non-zero/None/non-finite returncode, AttributeError on a None result,
    empty/None stderr, TimeoutExpired, FileNotFoundError, stdout ignored, the
    hardcoded argv and timeout=30, broad except) and B1-B3 (returncode 0 is the
    only success, capture_output/text, __main__ exit 0/1).
  * tests/test_gap108_23_gap108_log_to_mempalace.py is VACUOUS: it imports
    scripts.log_to_mempalace (a different module) and its two tests pass with
    no assertions, so it contributes no coverage of this module.

GAPS LEFT OPEN BY THE THIRD PASS, pinned here (new):
  N1  The broad `except Exception` does NOT catch BaseException: a
      KeyboardInterrupt/SystemExit from subprocess.run propagates out of
      log_to_mempalace() instead of returning 1 (distinct from G10, which pins
      Exception subclasses).
  N2  The success path never touches stdout/stderr, so a result object carrying
      only returncode still returns 0 and prints SUCCESS.
  N3  The failure path evaluates result.stderr inside the print f-string, so a
      result with returncode but NO stderr attribute raises AttributeError inside
      the try, is swallowed, and returns 1 whose printed message is the
      AttributeError text (the f-string renders str(e), not the type name) - a
      narrower variant of G2: G2 pins a wholly None result, not a missing attr.
  N4  stderr is rendered by an f-string with no decoding, so bytes stderr prints
      as "b'boom'" - the code assumes the text=True str contract.
  N5  Success with None stdout/stderr still returns 0 (no attribute access).
  N6  log_to_mempalace() takes no arguments: calling it with any argument raises
      TypeError, pinning the no-parameter signature behind the hardcoded argv
      (G8 pins the argv, not the signature).

GAP (not a pass): log_to_mempalace.py is UNTRACKED in git (git status ??, not in
HEAD and not in any ref), so a clean checkout has no module to import. The
import is guarded and the module skips with that exact reason when absent; the
whole suite runs normally when the file is present. This is the same
reproducibility class as the GAP57-06 stub, and it means the file must be
committed (or removed) by its owner before this audit can be reproduced on a
clean checkout.

Also observed, recorded not tested: the argv hardcodes --from-agent Xi and
--correlation-id GAP13-03, so every call logs a retired lane/task under a fixed
identity; the tool cannot log for the current lane.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

try:
    import log_to_mempalace as ltm  # noqa: E402
except ImportError:  # GAP: the module is untracked/absent, so there is none to import
    ltm = None

# GAP: log_to_mempalace.py is not tracked in git, so the committed test cannot
# import it on a clean checkout. Skip with the exact reason instead of erroring;
# every test runs normally when the file is present.
pytestmark = pytest.mark.skipif(
    ltm is None,
    reason=("GAP: log_to_mempalace.py is untracked/absent (not in git HEAD or any "
            "ref), so there is no module to import; the logger does not exist in "
            "version control."),
)


class FakeSubprocess:
    """Stand-in for subprocess.run: records the call, returns or raises."""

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


class OnlyReturnCode:
    """Result object with no stdout/stderr attributes."""

    def __init__(self, returncode):
        self.returncode = returncode


class NoStderr:
    """Result object with returncode but no stderr attribute."""

    def __init__(self, returncode):
        self.returncode = returncode


class TestBaseExceptionNotSwallowed:
    def test_keyboard_interrupt_from_run_propagates(self, fake, capsys):
        fake(exc=KeyboardInterrupt("interrupt"))
        with pytest.raises(KeyboardInterrupt):
            ltm.log_to_mempalace()
        assert "SUCCESS" not in capsys.readouterr().out

    def test_system_exit_from_run_propagates(self, fake, capsys):
        fake(exc=SystemExit(3))
        with pytest.raises(SystemExit) as ei:
            ltm.log_to_mempalace()
        assert ei.value.code == 3
        assert "SUCCESS" not in capsys.readouterr().out


class TestSuccessPathToleratesMissingAttributes:
    def test_success_with_only_returncode_returns_zero(self, fake, capsys):
        fake(OnlyReturnCode(0))
        assert ltm.log_to_mempalace() == 0
        out = capsys.readouterr().out
        assert "SUCCESS: Logged to MemPalace" in out
        assert "ERROR" not in out

    def test_success_with_none_stdout_stderr_returns_zero(self, fake, capsys):
        fake(SimpleNamespace(returncode=0, stdout=None, stderr=None))
        assert ltm.log_to_mempalace() == 0
        assert "SUCCESS: Logged to MemPalace" in capsys.readouterr().out


class TestFailurePathMissingStderrAttribute:
    def test_failure_without_stderr_attribute_returns_one_with_attributeerror(
        self, fake, capsys
    ):
        fake(NoStderr(3))
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "ERROR:" in out
        assert "has no attribute 'stderr'" in out


class TestBytesStderrNotDecoded:
    def test_bytes_stderr_is_rendered_by_the_fstring(self, fake, capsys):
        fake(SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom"))
        assert ltm.log_to_mempalace() == 1
        out = capsys.readouterr().out
        assert "b'boom'" in out
        assert "ERROR:" in out


class TestNoArgumentSignature:
    def test_call_with_argument_raises_type_error(self, fake):
        f = fake(SimpleNamespace(returncode=0, stdout="", stderr=""))
        with pytest.raises(TypeError):
            ltm.log_to_mempalace("extra")
        # the rejected call never reaches subprocess.run: the signature is
        # fixed at zero parameters before the body executes
        assert len(f.calls) == 0