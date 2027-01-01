#!/usr/bin/env python3
"""Gap58-13 audit: scripts/gate_flake_classify.py single-test flake classifier.

Pure/mocked fixtures; the script's two I/O primitives (_run_once,
_spawn_burners) and the verdict logic are exercised with stubs. No real
pytest subprocess, no CPU burners, no live services. DRY-only.

Contracts under test (verified against the shipped script at repo root):

  1. _run_once(test_id): runs `[sys.executable, "-m", "pytest", test_id, "-q",
     "--no-header", "-p", "no:cacheprovider"]` with cwd=REPO, capture_output,
     text, timeout=900; returns True iff returncode == 0 (1/2/3 -> False).
  2. _spawn_burners(n): n x Popen([sys.executable, "-c", "while True: pass"]),
     returns the handles in order.
  3. _release(burners): terminate() every handle, wait(timeout=10) every one,
     and kill() any whose wait raised (TimeoutExpired or any Exception).
     Empty list is a no-op.
  4. classify(test_id, runs=3, burners=None): default burners =
     max(1, (os.cpu_count() or 2) - 1); runs idle iterations, spawns burners,
     sleeps 2s, runs loaded iterations, then releases in a finally (so a load
     phase exception still releases). Verdict: all idle and all loaded ->
     clean; no idle and no loaded -> broken; no idle and all loaded -> broken
     (load cannot fix a real defect); all idle and no loaded ->
     load-sensitive; anything else -> intermittent. Result dict keys: test,
     idle, loaded, burners, runs, verdict.
  5. main(): takes NO parameters and reads sys.argv directly (ap.parse_args()
     with no argv - pinned gap/test_main_takes_no_positional_args_pinned_gap);
     it parses a positional test_id, --runs int (default 3), --burners int
     (default None), --json flag; prints the formatted one-line report or the
     JSON dict; returns 0 iff verdict == "clean" else 1 (no sys.exit here).
  6. Gaps pinned: a load-phase _run_once exception propagates but the finally
     still releases the burners; --burners 0 spawns nothing (pass-through,
     not clamped in main/classify when explicit).

If a contract is not testable or the file does not carry it, the exact gap is
reported by a failing assertion -- not silently weakened.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import gate_flake_classify as scc  # noqa: E402


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _Handle:
    def __init__(self, name, wait_raises=None):
        self.name = name
        self.wait_raises = wait_raises
        self.terminated = 0
        self.waits = []
        self.killed = 0

    def terminate(self):
        self.terminated += 1

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_raises is not None:
            raise self.wait_raises
        return 0

    def kill(self):
        self.killed += 1


# ---------------------------------------------------------------------------
# _run_once
# ---------------------------------------------------------------------------

def test_run_once_pass_returns_true(monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _Proc(returncode=0)

    monkeypatch.setattr(scc.subprocess, "run", fake_run)
    assert scc._run_once("tests/test_x.py::test_y") is True
    assert captured["cmd"] == [
        sys.executable, "-m", "pytest", "tests/test_x.py::test_y",
        "-q", "--no-header", "-p", "no:cacheprovider",
    ]
    assert captured["kwargs"]["cwd"] == scc.REPO
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["text"] is True
    assert captured["kwargs"]["timeout"] == 900


@pytest.mark.parametrize("code", [1, 2, 3])
def test_run_once_nonzero_returns_false(monkeypatch, code):
    monkeypatch.setattr(
        scc.subprocess, "run",
        lambda cmd, **kwargs: _Proc(returncode=code),
    )
    assert scc._run_once("tests/test_x.py::test_y") is False


# ---------------------------------------------------------------------------
# _spawn_burners / _release
# ---------------------------------------------------------------------------

def test_spawn_burners_returns_handles_in_order(monkeypatch):
    cmds = []
    handles = []

    def fake_popen(cmd):
        cmds.append(cmd)
        h = _Handle("h%d" % len(handles))
        handles.append(h)
        return h

    monkeypatch.setattr(scc.subprocess, "Popen", fake_popen)
    out = scc._spawn_burners(3)

    assert len(out) == 3
    assert out[0] is handles[0] and out[2] is handles[2]
    assert cmds == [[sys.executable, "-c", "while True: pass"]] * 3


def test_spawn_burners_zero(monkeypatch):
    calls = []

    def fake_popen(cmd):
        calls.append(cmd)
        return _Handle("x")

    monkeypatch.setattr(scc.subprocess, "Popen", fake_popen)
    assert scc._spawn_burners(0) == []
    assert calls == []


def test_release_terminates_and_waits_all(monkeypatch):
    handles = [_Handle("a"), _Handle("b")]
    scc._release(handles)
    for h in handles:
        assert h.terminated == 1
        assert h.waits == [10]
        assert h.killed == 0


def test_release_kills_when_wait_times_out(monkeypatch):
    import subprocess as sp

    h = _Handle("slow", wait_raises=sp.TimeoutExpired("cmd", 10))
    scc._release([h])
    assert h.terminated == 1
    assert h.killed == 1


def test_release_kills_on_any_wait_exception(monkeypatch):
    h = _Handle("boom", wait_raises=RuntimeError("boom"))
    scc._release([h])
    assert h.killed == 1


def test_release_empty_is_noop(monkeypatch):
    # no handles: must not raise and must not touch anything
    scc._release([])


# ---------------------------------------------------------------------------
# classify: verdict matrix
# ---------------------------------------------------------------------------

def _fake_runner(records, idle_seq, loaded_seq):
    state = {"idle_i": 0, "loaded_i": 0}

    def _run_once(test_id):
        if state["idle_i"] < len(idle_seq):
            v = idle_seq[state["idle_i"]]
            state["idle_i"] += 1
        else:
            v = loaded_seq[state["loaded_i"]]
            state["loaded_i"] += 1
        records.append(v)
        return v

    return _run_once


def _classify_stubbed(monkeypatch, idle_seq, loaded_seq, runs=None,
                      burners=2):
    records = []
    monkeypatch.setattr(
        scc, "_run_once", _fake_runner(records, idle_seq, loaded_seq),
    )
    spawned = ["p1", "p2", "p3"]

    def fake_spawn(n):
        return spawned[:n]

    monkeypatch.setattr(scc, "_spawn_burners", fake_spawn)
    released = []
    monkeypatch.setattr(scc, "_release", lambda ps: released.append(list(ps)))
    sleeps = []
    monkeypatch.setattr(scc.time, "sleep", lambda s: sleeps.append(s))

    kwargs = {} if runs is None else {"runs": runs}
    result = scc.classify("tests/test_x.py::test_y", burners=burners, **kwargs)
    return result, records, released, sleeps


@pytest.mark.parametrize("idle_seq,loaded_seq,expected", [
    ([True, True, True], [True, True, True], "clean"),
    ([False, False, False], [False, False, False], "broken"),
    ([False, False, False], [True, True, True], "broken"),   # load cannot fix
    ([True, True, True], [False, False, False], "load-sensitive"),
    ([True, False, True], [True, True, True], "intermittent"),
    ([True, True, True], [True, False, True], "intermittent"),
    ([False, False, True], [False, True, False], "intermittent"),
])
def test_classify_verdict_matrix(monkeypatch, idle_seq, loaded_seq, expected):
    result, records, released, sleeps = _classify_stubbed(
        monkeypatch, idle_seq, loaded_seq,
    )

    assert result["verdict"] == expected
    assert result["idle"] == idle_seq
    assert result["loaded"] == loaded_seq
    assert result["burners"] == 2
    assert result["runs"] == 3
    assert result["test"] == "tests/test_x.py::test_y"
    assert records == idle_seq + loaded_seq
    assert len(released) == 1
    assert released[0] == ["p1", "p2"]
    assert sleeps == [2]


def test_classify_runs_param_controls_iterations(monkeypatch):
    result, records, released, sleeps = _classify_stubbed(
        monkeypatch, [True, False], [True, True], runs=2,
    )
    assert result["runs"] == 2
    assert result["idle"] == [True, False]
    assert result["loaded"] == [True, True]
    assert len(records) == 4
    assert len(released) == 1


def test_classify_default_burners_cpu_count_minus_one(monkeypatch):
    monkeypatch.setattr(scc.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(scc, "_run_once", lambda test_id: True)
    monkeypatch.setattr(scc, "_spawn_burners", lambda n: ["p"] * n)
    monkeypatch.setattr(scc, "_release", lambda ps: None)
    monkeypatch.setattr(scc.time, "sleep", lambda s: None)

    result = scc.classify("t")
    assert result["burners"] == 7
    assert result["runs"] == 3


def test_classify_default_burners_cpu_count_none(monkeypatch):
    monkeypatch.setattr(scc.os, "cpu_count", lambda: None)
    monkeypatch.setattr(scc, "_run_once", lambda test_id: True)
    monkeypatch.setattr(scc, "_spawn_burners", lambda n: ["p"] * n)
    monkeypatch.setattr(scc, "_release", lambda ps: None)
    monkeypatch.setattr(scc.time, "sleep", lambda s: None)

    result = scc.classify("t")
    assert result["burners"] == 1


def test_classify_explicit_burners_zero_spawns_nothing(monkeypatch):
    spawned = []
    monkeypatch.setattr(scc, "_run_once", lambda test_id: True)
    monkeypatch.setattr(scc, "_spawn_burners", lambda n: spawned.append(n) or [])
    monkeypatch.setattr(scc, "_release", lambda ps: None)
    monkeypatch.setattr(scc.time, "sleep", lambda s: None)

    result = scc.classify("t", burners=0)
    assert spawned == [0]
    assert result["burners"] == 0


def test_classify_releases_burners_when_load_run_raises(monkeypatch):
    """finally release: a load-phase failure propagates but burners go away."""
    calls = {"n": 0}

    def flaky(test_id):
        calls["n"] += 1
        if calls["n"] > 3:  # 3 idle ok, first loaded raises
            raise RuntimeError("load run exploded")
        return True

    monkeypatch.setattr(scc, "_run_once", flaky)
    monkeypatch.setattr(scc, "_spawn_burners", lambda n: ["p1", "p2"])
    released = []
    monkeypatch.setattr(scc, "_release", lambda ps: released.append(list(ps)))
    monkeypatch.setattr(scc.time, "sleep", lambda s: None)

    with pytest.raises(RuntimeError, match="load run exploded"):
        scc.classify("t", runs=3, burners=2)
    assert released == [["p1", "p2"]]


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def _run_main(monkeypatch, argv):
    """Call the script's argv-less main() with a patched sys.argv.

    Gap pinned: scripts/gate_flake_classify.py defines main() with no
    parameters and calls ap.parse_args() with no argv, so the CLI contract is
    process argv, not a function argument.
    """
    monkeypatch.setattr(sys, "argv", ["gate_flake_classify", *argv])
    return scc.main()


def _result(verdict, idle=None, loaded=None, burners=2, runs=1, test="t"):
    return {
        "test": test,
        "idle": [True] if idle is None else idle,
        "loaded": [True] if loaded is None else loaded,
        "burners": burners,
        "runs": runs,
        "verdict": verdict,
    }


def test_main_clean_prints_formatted_line_and_returns_zero(monkeypatch, capsys):
    monkeypatch.setattr(scc, "classify", lambda *a, **k: _result("clean"))
    assert _run_main(monkeypatch, ["t"]) == 0
    out = capsys.readouterr().out
    assert out == "%-16s idle=%s loaded=%s burners=%d -> %s\n" % (
        "clean", [True], [True], 2, "t",
    )


@pytest.mark.parametrize("verdict", ["broken", "load-sensitive", "intermittent"])
def test_main_nonclean_returns_one_and_prints_verdict(
    monkeypatch, capsys, verdict,
):
    monkeypatch.setattr(scc, "classify", lambda *a, **k: _result(verdict))
    assert _run_main(monkeypatch, ["t"]) == 1
    out = capsys.readouterr().out
    assert "%-16s" % verdict in out
    assert "burners=2 -> t" in out


def test_main_json_emits_the_result_dict(monkeypatch, capsys):
    res = _result("broken", idle=[False, False], loaded=[False, False],
                  burners=4, runs=2, test="t")
    monkeypatch.setattr(scc, "classify", lambda *a, **k: res)
    assert _run_main(monkeypatch, ["t", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == res


def test_main_passes_runs_and_burners_to_classify(monkeypatch):
    captured = {}

    def fake_classify(test_id, runs=3, burners=None):
        captured.update(test_id=test_id, runs=runs, burners=burners)
        return _result("clean")

    monkeypatch.setattr(scc, "classify", fake_classify)
    assert _run_main(monkeypatch, ["t1", "--runs", "5", "--burners", "4"]) == 0
    assert captured == {"test_id": "t1", "runs": 5, "burners": 4}


def test_main_defaults_runs_three_and_burners_none(monkeypatch):
    captured = {}

    def fake_classify(test_id, runs=3, burners=None):
        captured.update(test_id=test_id, runs=runs, burners=burners)
        return _result("clean")

    monkeypatch.setattr(scc, "classify", fake_classify)
    assert _run_main(monkeypatch, ["t1"]) == 0
    assert captured == {"test_id": "t1", "runs": 3, "burners": None}


def test_main_missing_test_id_exits_two(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, [])
    assert exc.value.code == 2
    assert "test_id" in capsys.readouterr().err


def test_main_takes_no_positional_args_pinned_gap():
    """Gap pinned: main() has no parameters and calls ap.parse_args() with no
    argv, so it is a process-argv CLI, not a callable taking a list."""
    import inspect

    assert list(inspect.signature(scc.main).parameters) == []
    with pytest.raises(TypeError):
        scc.main(["t1"])