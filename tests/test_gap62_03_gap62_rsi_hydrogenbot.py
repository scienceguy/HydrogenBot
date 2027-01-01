#!/usr/bin/env python3
"""GAP62-03: Unit tests for scripts/rsi_hydrogenbot.py.

Tests cover:
  * missing checkout (HB_PY or HB_SCRIPT absent) -> alert JSON, rc 0,
    inner process never started
  * scope resolution: default 8 paths in order, HYDROGENBOT_CRSI_PYTEST
    override, empty string -> default, whitespace-only -> no --pytest at all
    (pinned quirk: whitespace-only silently drops the scope instead of
    falling back to default)
  * argv and kwargs passed to the inner rsi_loop.py (--auto --topic
    hydrogenbot --json --pytest <scope>, cwd=HB_ROOT, capture/text/timeout 600)
  * timeout -> alert JSON "hydrogenbot CRSI timed out", rc 0
  * non-JSON stdout -> alert with rc and stderr[-500:], rc 0
  * valid JSON passthrough re-serialized (not raw), including list/null
    values, with non-ASCII escaped (ensure_ascii default)
  * inner returncode ignored when stdout is JSON -> still rc 0
  * HYDROGENBOT_ROOT env override recomputed on import

Pure/mocked fixtures, no live network/keys/services. DRY-only, ASCII,
compile-clean.
"""

import importlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rsi_hydrogenbot as r  # noqa: E402

DEFAULT_SCOPE = [
    "tests/test_config.py",
    "tests/test_config_consistency.py",
    "tests/test_decision.py",
    "tests/test_dry_live_parity.py",
    "tests/test_fees.py",
    "tests/test_gates.py",
    "tests/test_risk.py",
    "tests/test_signals.py",
]

# real files so HB_PY/HB_SCRIPT.exists() passes; missing variants point at
# absent paths under the same root so the checkout-missing branch stays testable
_FAKE_ROOT = Path(tempfile.mkdtemp(prefix="rsi_fake_"))
(_FAKE_ROOT / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
(_FAKE_ROOT / "scripts").mkdir(parents=True, exist_ok=True)
(_FAKE_ROOT / ".venv" / "bin" / "python3").write_text("")
(_FAKE_ROOT / "scripts" / "rsi_loop.py").write_text("")


def _fake_run(monkeypatch, stdout="", rc=0, stderr=""):
    """Replace subprocess.run; record argv/kwargs, return a CompletedProcess."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(r.subprocess, "run", run)
    return calls


def _patched_paths(monkeypatch, py=True, script=True):
    py_path = _FAKE_ROOT / ".venv" / "bin" / "python3" if py else _FAKE_ROOT / "absent_python3"
    script_path = _FAKE_ROOT / "scripts" / "rsi_loop.py" if script else _FAKE_ROOT / "absent_rsi_loop.py"
    monkeypatch.setattr(r, "HB_PY", py_path)
    monkeypatch.setattr(r, "HB_SCRIPT", script_path)
    return py_path, script_path


def _out(capsys):
    return capsys.readouterr().out


def _no_scope_env(monkeypatch):
    monkeypatch.delenv("HYDROGENBOT_CRSI_PYTEST", raising=False)


# --- missing checkout ------------------------------------------------------

def test_missing_python_alerts_and_never_runs(monkeypatch, capsys):
    calls = _fake_run(monkeypatch)
    _patched_paths(monkeypatch, py=False, script=True)
    rc = r.main()
    assert rc == 0
    assert json.loads(_out(capsys)) == {
        "alert": True, "error": "hydrogenbot checkout missing"}
    assert calls == []


def test_missing_script_alerts_and_never_runs(monkeypatch, capsys):
    calls = _fake_run(monkeypatch)
    _patched_paths(monkeypatch, py=True, script=False)
    rc = r.main()
    assert rc == 0
    assert json.loads(_out(capsys)) == {
        "alert": True, "error": "hydrogenbot checkout missing"}
    assert calls == []


# --- success path ----------------------------------------------------------

def test_success_passthrough_and_argv(monkeypatch, capsys):
    calls = _fake_run(monkeypatch, stdout='{"ok": true, "n": 2}\n', rc=0)
    py, script = _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    rc = r.main()
    out = json.loads(_out(capsys))
    assert rc == 0
    assert out == {"ok": True, "n": 2}
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [
        str(py), str(script), "--auto", "--topic", "hydrogenbot", "--json",
        "--pytest", *DEFAULT_SCOPE,
    ]
    assert kwargs["cwd"] == str(r.HB_ROOT)
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 600


def test_success_reserializes_not_raw(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout='{"a":  1, "b": [1, 2]}\n')
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    assert _out(capsys) == json.dumps({"a": 1, "b": [1, 2]}) + "\n"


def test_success_ignores_stderr(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout='{"ok": true}', stderr="noise on stderr")
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": True}
    assert captured.err == ""


# --- scope resolution ------------------------------------------------------

def test_default_scope_is_eight_paths_in_order(monkeypatch):
    calls = _fake_run(monkeypatch, stdout="{}")
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    argv = calls[0][0]
    assert argv[argv.index("--pytest") + 1:] == DEFAULT_SCOPE


def test_env_scope_overrides_default(monkeypatch):
    calls = _fake_run(monkeypatch, stdout="{}")
    _patched_paths(monkeypatch)
    monkeypatch.setenv("HYDROGENBOT_CRSI_PYTEST", "tests/a.py tests/b.py")
    r.main()
    argv = calls[0][0]
    assert argv[argv.index("--pytest") + 1:] == ["tests/a.py", "tests/b.py"]


def test_empty_env_falls_back_to_default(monkeypatch):
    calls = _fake_run(monkeypatch, stdout="{}")
    _patched_paths(monkeypatch)
    monkeypatch.setenv("HYDROGENBOT_CRSI_PYTEST", "")
    r.main()
    argv = calls[0][0]
    assert argv[argv.index("--pytest") + 1:] == DEFAULT_SCOPE


def test_whitespace_only_env_drops_pytest_quirk(monkeypatch):
    # pinned quirk: "   " is truthy so scope == [] and no --pytest is appended;
    # it does NOT fall back to the default scope
    calls = _fake_run(monkeypatch, stdout="{}")
    _patched_paths(monkeypatch)
    monkeypatch.setenv("HYDROGENBOT_CRSI_PYTEST", "   ")
    r.main()
    argv = calls[0][0]
    assert "--pytest" not in argv


# --- failure alerts --------------------------------------------------------

def test_timeout_alerts(monkeypatch, capsys):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        raise subprocess.TimeoutExpired(cmd=argv, timeout=600)

    monkeypatch.setattr(r.subprocess, "run", run)
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    rc = r.main()
    assert rc == 0
    assert json.loads(_out(capsys)) == {
        "alert": True, "error": "hydrogenbot CRSI timed out"}
    assert calls[0][1]["timeout"] == 600


def test_non_json_alerts_with_rc_and_stderr_tail(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout="not json", rc=3, stderr="x" * 600)
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    rc = r.main()
    alert = json.loads(_out(capsys))
    assert rc == 0
    assert alert["alert"] is True
    assert "non-JSON rc=3" in alert["error"]
    assert alert["stderr"] == "x" * 500  # last 500 chars only


def test_non_json_empty_stdout_alerts(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout="", rc=0)
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    rc = r.main()
    alert = json.loads(_out(capsys))
    assert rc == 0
    assert alert["alert"] is True
    assert "non-JSON rc=0" in alert["error"]


def test_nonzero_inner_rc_with_json_still_exits_zero(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout='{"ok": false}', rc=1)
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    rc = r.main()
    assert rc == 0
    assert json.loads(_out(capsys)) == {"ok": False}


# --- JSON shapes -----------------------------------------------------------

def test_json_array_passthrough(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout="[1, 2]")
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    assert json.loads(_out(capsys)) == [1, 2]


def test_json_null_passthrough(monkeypatch, capsys):
    _fake_run(monkeypatch, stdout="null")
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    assert _out(capsys).strip() == "null"


def test_non_ascii_output_escaped(monkeypatch, capsys):
    # wire carries a real non-ASCII char; output must be ASCII-escaped (ensure_ascii)
    expected = {"name": chr(0xE9)}
    _fake_run(monkeypatch, stdout=json.dumps(expected))
    _patched_paths(monkeypatch)
    _no_scope_env(monkeypatch)
    r.main()
    out = _out(capsys)
    out.encode("ascii")  # ensure_ascii default -> pure ASCII on the wire
    assert json.loads(out) == expected


# --- root env override -----------------------------------------------------

def test_root_env_override_recomputes_paths(monkeypatch, tmp_path):
    root = tmp_path / "hb"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / ".venv" / "bin" / "python3").write_text("")
    (root / "scripts" / "rsi_loop.py").write_text("")
    calls = _fake_run(monkeypatch, stdout="{}")
    monkeypatch.setenv("HYDROGENBOT_ROOT", str(root))
    try:
        mod = importlib.reload(r)
        assert mod.HB_ROOT == root
        assert mod.HB_PY == root / ".venv" / "bin" / "python3"
        assert mod.HB_SCRIPT == root / "scripts" / "rsi_loop.py"
        _no_scope_env(monkeypatch)
        mod.main()
        argv = calls[0][0]
        assert argv[0] == str(root / ".venv" / "bin" / "python3")
        assert argv[1] == str(root / "scripts" / "rsi_loop.py")
        assert argv[2:] == ["--auto", "--topic", "hydrogenbot", "--json",
                           "--pytest", *DEFAULT_SCOPE]
    finally:
        monkeypatch.delenv("HYDROGENBOT_ROOT", raising=False)
        importlib.reload(r)
