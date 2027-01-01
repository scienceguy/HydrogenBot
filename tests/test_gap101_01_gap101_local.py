#!/usr/bin/env python3
"""GAP101-01: local.py - artifact_get (DRY-only, pure/mocked).

`artifact_get` has ZERO references in tests/ today (verified by grep before
writing this file), so this is first coverage of the read counterpart of the
`artifact_put` path pinned in GAP65-01 (same _mp seam, same None-on-failure
contract). No production edits.

Covers:
  * exact argv: ("artifact","get","--artifact-id",<id>) and nothing else, with
    the whole returned dict (no key filtering)
  * None on: rc != 0 (even with valid JSON on stdout), unparseable stdout
    (empty / not json / null), and when the CLI is unavailable (with ZERO
    subprocess calls)
  * current behavior, pinned as characterization: valid JSON that is not an
    object (42 / "str" / [1,2] / true) is returned as-is because there is no
    dict enforcement; an empty artifact_id is passed through with no guard
  * end-to-end through the REAL _mp: a stub mempalace binary receives the id
    as ONE argv element verbatim for ids containing spaces, double quotes,
    "$(...)" and semicolons - i.e. shlex.quote keeps them intact
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local  # noqa: E402


class _FakeProc:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


class _Recorder:
    """Fake _mp: records argv, returns a canned CompletedProcess-like."""

    def __init__(self):
        self.calls = []
        self.rc = 0
        self.stdout = ""
        self.stderr = ""

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        return _FakeProc(rc=self.rc, stdout=self.stdout, stderr=self.stderr)

    def set(self, *, rc=0, stdout="", stderr=""):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(local, "_mp_available", lambda: True)
    monkeypatch.setattr(local, "_mp", rec)
    return rec


@pytest.fixture
def stub_mp(tmp_path, monkeypatch):
    """Real _mp with a stub mempalace that echoes its argv as JSON."""
    stub = tmp_path / "fake-mempalace"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "print(json.dumps(sys.argv[1:]))\n"
    )
    stub.chmod(0o755)
    monkeypatch.setattr(local, "_MP", str(stub))
    monkeypatch.setattr(local, "_MP_TMP", str(tmp_path))
    monkeypatch.setattr(local, "_mp_available", lambda: True)
    return stub


# --- core contract -----------------------------------------------------------

def test_exact_argv_and_parsed_dict(recorder):
    recorder.stdout = json.dumps({"id": "a1", "sha256": "ab" * 32, "extra": 1})

    result = local.artifact_get("a1")

    assert result == {"id": "a1", "sha256": "ab" * 32, "extra": 1}
    assert recorder.calls == [("artifact", "get", "--artifact-id", "a1")]


def test_cli_failure_returns_none_even_with_valid_json(recorder):
    recorder.set(rc=1, stdout=json.dumps({"id": "x"}), stderr="boom")
    assert local.artifact_get("a1") is None


def test_cli_failure_with_stderr_does_not_raise(recorder):
    recorder.set(rc=1, stdout="", stderr="permission denied")
    assert local.artifact_get("a1") is None


@pytest.mark.parametrize("stdout", ["", "not json", "null"])
def test_unparseable_stdout_returns_none(recorder, stdout):
    recorder.set(rc=0, stdout=stdout)
    assert local.artifact_get("a1") is None


def test_cli_unavailable_returns_none_without_calling(monkeypatch, recorder):
    monkeypatch.setattr(local, "_mp_available", lambda: False)
    assert local.artifact_get("a1") is None
    assert recorder.calls == []


# --- current behavior, pinned as characterization -----------------------------

@pytest.mark.parametrize("stdout", ["42", '"str"', "[1,2]", "true"])
def test_non_dict_json_is_returned_as_is(recorder, stdout):
    """No dict enforcement: a valid non-object JSON document is returned
    verbatim. Callers that expect a dict must validate. When that is fixed
    (return None / raise for non-objects), this test should be flipped."""
    recorder.set(rc=0, stdout=stdout)
    assert local.artifact_get("a1") == json.loads(stdout)


def test_empty_artifact_id_is_passed_through(recorder):
    """No empty/None guard: the id is forwarded as given. Current behavior,
    pinned; a validation should be a deliberate change."""
    recorder.stdout = json.dumps({"id": ""})
    assert local.artifact_get("") == {"id": ""}
    assert recorder.calls == [("artifact", "get", "--artifact-id", "")]


# --- end-to-end through the real _mp (quoting) --------------------------------

@pytest.mark.parametrize("artifact_id", [
    "plain-id",
    "a b",
    'it"s',
    "$(id)",
    "semi;colon -flag",
    "quote'single",
])
def test_id_reaches_cli_as_one_verbatim_arg(stub_mp, artifact_id):
    # The stub echoes its argv; artifact_get must forward the id as a single
    # element, and _mp must quote it so the shell cannot split/reinterpret it.
    assert local.artifact_get(artifact_id) == [
        "artifact", "get", "--artifact-id", artifact_id,
    ]