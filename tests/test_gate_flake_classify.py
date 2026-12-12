"""Tests for scripts/gate_flake_classify.py.

The four verdicts are facts about a pass/fail sequence, so they are tested
against synthetic sequences rather than by running pytest inside pytest
(the way the source project's own classification test drives its harness
with a counter file: the expected verdict must be a fact, not a judgement).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import gate_flake_classify as gfc  # noqa: E402


def _classify_with(idle_results, loaded_results):
    """Drive classify() with canned run outcomes and no real subprocesses."""
    seq = {"idle": list(idle_results), "loaded": list(loaded_results)}

    def fake_run(_test_id):
        return seq["idle"].pop(0) if seq["idle"] else seq["loaded"].pop(0)

    orig_run, orig_burners = gfc._run_once, gfc._spawn_burners
    gfc._run_once = fake_run
    gfc._spawn_burners = lambda n: []      # no real CPU burners in a test
    try:
        return gfc.classify("tests/test_fake.py::test_x", runs=2)
    finally:
        gfc._run_once, gfc._spawn_burners = orig_run, orig_burners


def test_all_pass_is_clean():
    r = _classify_with([True, True], [True, True])
    assert r["verdict"] == "clean"


def test_all_fail_is_broken():
    """Load cannot fix a real defect; failing everywhere is broken."""
    r = _classify_with([False, False], [False, False])
    assert r["verdict"] == "broken"


def test_fails_only_under_load_is_load_sensitive():
    r = _classify_with([True, True], [False, False])
    assert r["verdict"] == "load-sensitive"


def test_failing_idle_while_loaded_passes_is_broken_not_load():
    """A test that fails when idle and passes when loaded is not a load
    artifact - it is broken, and the loaded passes are the accident."""
    r = _classify_with([False, False], [True, True])
    assert r["verdict"] == "broken"


def test_intermittent_at_idle_is_order_or_state():
    r = _classify_with([True, False], [True, True])
    assert r["verdict"] == "intermittent"


def test_burner_processes_are_released():
    """A leaked burner would pin a core after the script exits."""
    class FakeProc:
        def __init__(self):
            self.terminated = False
        def terminate(self):
            self.terminated = True
        def wait(self, timeout=None):
            return 0
    procs = [FakeProc(), FakeProc()]
    gfc._release(procs)
    assert all(p.terminated for p in procs)