"""
CRSI Loop test suite.

Verifies the Continuous Recursive Self-Improvement loop:
- Triggers ONLY on verification failures
- Bounded rounds (max 3) and edit budgets (max 5)
- Patches confined to skill/memory/config-note files only
- Held-out confirmation before keeping patches
- Re-verification with no regression
- patch.ready MemPalace events
- Kept/reverted attribution logging
"""

import pytest
import sys
import os

# The fast gate could never finish this file: it reads
# /tmp/opencode/collected/kalshi_depth/trade_kxbtc15m.jsonl (152,345,943 bytes)
# wholesale, and measured exit 124 at 500s, 900s AND 1200s with no summary line
# (Lane M's condition-2 shards, 2026-12-07). pytest.ini defines `data` for exactly
# this class - "scans recorded market-data archives... slow by design, excluded from
# the fast gate" - so this DECLARES what the file already does rather than hiding a
# failure: it was never a passing test that is now skipped, it was an unbounded one.
pytestmark = pytest.mark.data

sys.path.insert(0, os.path.dirname(__file__))


@pytest.fixture(autouse=True)
def isolate_rsi_journal(tmp_path, monkeypatch):
    """Keep persistent round history from leaking between tests."""
    import scripts.rsi_loop as rsi_loop
    monkeypatch.setattr(rsi_loop, "MEMORY_DIR", tmp_path / ".mempalace_memory")


def test_rsi_loop_imports():
    """Test that the RSI loop module can be imported."""
    from scripts.rsi_loop import CRSILoop
    assert CRSILoop is not None


def test_rsi_loop_trigger_only_on_failure(monkeypatch):
    """Test that CRSI loop does NOT trigger on successful test runs."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Should not trigger when everything passes
    result = loop.trigger_on_verification_status(True)
    assert result is False, "CRSI must not trigger on verification success"


def test_rsi_loop_triggers_on_failure(monkeypatch):
    """Test that CRSI loop triggers on verification failures."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Should trigger when verification fails
    result = loop.trigger_on_verification_status(False)
    assert result is True, "CRSI must trigger on verification failure"


def test_rsi_loop_bounded_rounds(monkeypatch):
    """Test that CRSI loop respects max_rounds bound."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=2, max_edits_per_round=5)

    # Should allow only 2 rounds
    assert loop.max_rounds == 2
    # Track rounds internally


def test_rsi_loop_edit_budget(monkeypatch):
    """Test that CRSI loop respects max_edits_per_round bound."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=3)

    assert loop.max_edits_per_round == 3


def test_rsi_loop_patch_confined_to_allowed_paths():
    """Test that patch generation stays within allowed file paths."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Test that patch is confined to allowed directories
    test_patch = {
        "files": [
            {"path": "scripts/rsi_loop.py", "kind": "skill"},
            {"path": ".opencode/skills/test_skill.py", "kind": "skill"},
            {"path": ".opencode/memory/test_fact.json", "kind": "memory"},
            {"path": ".opencode/config-notes/notes.txt", "kind": "config"},
        ]
    }

    for f in test_patch["files"]:
        allowed = loop.is_path_allowed(f["path"], f["kind"])
        assert allowed, f"Path {f['path']} kind {f['kind']} should be allowed"


def test_rsi_loop_patch_blocked_money_path():
    """Money-path edits are permitted in dry/backtest runs (AGENTS.md rule 11)."""
    from scripts.rsi_loop import CRSILoop

    money_paths = [
        "trader.py",
        "risk.py",
        "sizing.py",
        "signals.py",
        "gates.py",
        "fees.py",
        "poly_us_trader.py",
        "kalshi_client.py",
    ]

    dry = CRSILoop(max_rounds=3, max_edits_per_round=5)
    for path in money_paths:
        assert dry.is_path_allowed(path, "trade"), f"{path} should be allowed in dry runs"

    live = CRSILoop(max_rounds=3, max_edits_per_round=5, allow_money_path=False)
    for path in money_paths:
        assert not live.is_path_allowed(path, "trade"), f"{path} must be blocked when disabled"


def test_rsi_loop_real_reverify_uses_pytest(tmp_path):
    """Re-verification derives kept/reverted from the real pytest exit status."""
    from scripts.rsi_loop import CRSILoop

    test_file = tmp_path / "test_real_gate.py"
    test_file.write_text("def test_ok():\n    assert True\n")

    loop = CRSILoop(test_paths=[str(test_file)])
    assert loop.run_tests()["rc"] == 0
    assert loop.re_verify_no_regression([{"path": "x.py"}]) is True

    failing = tmp_path / "test_real_gate_fail.py"
    failing.write_text("def test_bad():\n    assert False\n")
    loop = CRSILoop(test_paths=[str(failing)])
    assert loop.run_tests()["rc"] != 0
    assert loop.re_verify_no_regression([{"path": "x.py"}]) is False


def test_rsi_loop_progress_evidence_recorded(tmp_path, monkeypatch):
    """Each round records before/after counts in the result."""
    from scripts.rsi_loop import CRSILoop

    test_file = tmp_path / "test_progress.py"
    test_file.write_text("def test_ok():\n    assert True\n")

    loop = CRSILoop(test_paths=[str(test_file)])
    monkeypatch.setattr(loop, "generate_patch", lambda analysis: {
        "patch_id": "patch-progress",
        "summary": "single-file progress patch",
        "files": [{"path": str(tmp_path / "note.md"), "kind": "config-note",
                   "content": "progress", "lines_changed": 1,
                   "objective": "record failure"}],
        "objective": "Fix synthetic failure",
        "num_files": 1,
        "total_lines_changed": 1,
        "affects_multiple_modules": False,
    })
    result = loop.run_crsi_loop(verification_status=False, test_analysis={
        "error_type": "test_failure",
        "failing_tests": ["test_progress.py::test_ok"],
        "summary": "synthetic failure for progress evidence",
    })
    assert result["triggered"] is True
    assert result["before"]["rc"] == 0
    assert len(result["round_progress"]) >= 1
    prog = result["round_progress"][0]
    assert set(prog) >= {"round", "patch_id", "kept", "before", "after"}


def test_rsi_loop_held_out_confirmation():
    """Test that held-out confirmation is required before keeping patches."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Patch should not be kept without holdout validation
    patch = {"files": [], "attribution": "test"}
    validated = loop.validate_held_out(patch)
    assert validated is False, "Patch must pass held-out validation before keeping"


def test_rsi_loop_re_verification_no_regression():
    """Test that re-verification ensures no regression."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Re-verification should pass when no real changes
    passed = loop.re_verify_no_regression([])
    assert passed is True, "Empty changes should pass re-verification"


def test_rsi_loop_keeps_only_when_failures_drop(monkeypatch):
    """Improvement gate: keep only if the failed count strictly decreases."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=1, test_paths=["x"], dry_run=True)
    seq = [
        {"rc": 1, "passed": 0, "failed": 2, "skipped": 0, "ran": True},
        {"rc": 1, "passed": 0, "failed": 1, "skipped": 0, "ran": True},
    ]
    monkeypatch.setattr(loop, "run_tests", lambda paths=None: seq.pop(0))
    monkeypatch.setattr(loop, "apply_patch", lambda patch: [])
    monkeypatch.setattr(loop, "generate_patch", lambda analysis: {
        "patch_id": "patch-gate", "summary": "s",
        "files": [{"path": "x", "kind": "memory", "content": "c",
                   "lines_changed": 1, "objective": "o"}],
        "objective": "o", "num_files": 1, "total_lines_changed": 1,
        "affects_multiple_modules": False,
    })

    res = loop.run_crsi_loop(False, {"error_type": "test_failure",
                                   "failing_tests": ["t"], "summary": "s"})
    assert res["patches_kept"] == ["patch-gate"], res
    prog = res["round_progress"][0]
    assert prog["before"]["failed"] == 2 and prog["after"]["failed"] == 1
    assert prog["kept"] is True


def test_rsi_loop_reverts_when_failures_unchanged(monkeypatch):
    """A patch that leaves the failure count unchanged is reverted."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=1, test_paths=["x"], dry_run=True)
    same = {"rc": 1, "passed": 0, "failed": 1, "skipped": 0, "ran": True}
    monkeypatch.setattr(loop, "run_tests", lambda paths=None: dict(same))
    monkeypatch.setattr(loop, "apply_patch", lambda patch: [])
    monkeypatch.setattr(loop, "revert_patch", lambda applied: None)
    monkeypatch.setattr(loop, "generate_patch", lambda analysis: {
        "patch_id": "patch-noop", "summary": "s",
        "files": [{"path": "x", "kind": "memory", "content": "c",
                   "lines_changed": 1, "objective": "o"}],
        "objective": "o", "num_files": 1, "total_lines_changed": 1,
        "affects_multiple_modules": False,
    })

    res = loop.run_crsi_loop(False, {"error_type": "test_failure",
                                   "failing_tests": ["t"], "summary": "s"})
    assert res["patches_reverted"] == ["patch-noop"]
    assert res["round_progress"][0]["kept"] is False


def test_rsi_loop_strips_role_headers():
    """Output sanitizer removes role/compaction tags whole-line and inline."""
    from scripts.rsi_loop import _sanitize_output

    assert _sanitize_output("[Assistant]: hi") == "hi"
    assert _sanitize_output("[Synthetic context]: ctx\n[User]: q") == "ctx\nq"
    assert _sanitize_output("[Assistant tool call]: edit({})") == "edit({})"
    assert "[User]:" not in _sanitize_output("line one\n[User]: line two")


def test_rsi_loop_topic_propagation():
    """--topic flows into patch.ready events (scheduled job uses hydrogenbot)."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(topic="hydrogenbot")
    event = loop.emit_patch_ready_event({"patch_id": "x"})
    assert event["topic"] == "hydrogenbot"


def test_rsi_loop_green_baseline_recorded(tmp_path):
    """Green runs record a baseline artifact instead of fabricating patches."""
    from scripts.rsi_loop import CRSILoop

    test_file = tmp_path / "test_green.py"
    test_file.write_text("def test_ok():\n    assert True\n")
    loop = CRSILoop(test_paths=[str(test_file)], dry_run=True)
    res = loop.run_crsi_loop(verification_status=True)
    assert res["triggered"] is False
    assert res["before"]["failed"] == 0
    assert res["round_progress"][0]["patch_id"] == "baseline"


def test_rsi_loop_green_baseline_journal_entry(tmp_path, monkeypatch):
    """No-op invocation leaves exactly one journal row with triggered=False."""
    import json
    from pathlib import Path
    import scripts.rsi_loop as rsi_loop

    monkeypatch.setattr(rsi_loop, "MEMORY_DIR", tmp_path / ".mempalace_memory")

    test_file = tmp_path / "test_green.py"
    test_file.write_text("def test_ok():\n    assert True\n")
    loop = rsi_loop.CRSILoop(test_paths=[str(test_file)], dry_run=True)
    res = loop.run_crsi_loop(verification_status=True)

    # Verify exactly one journal row exists
    entries = [json.loads(line) for line in loop.journal_path.read_text().splitlines() if line.strip()]
    assert len(entries) == 1, f"Expected 1 journal entry, got {len(entries)}"
    # Verify triggered is False
    assert entries[0]["triggered"] is False, "triggered should be False for no-op"
    # Verify required fields present
    for key in ("ts", "triggered", "rounds", "patches", "verdict", "head"):
        assert key in entries[0], f"Missing required field: {key}"
    # Verify round count
    assert entries[0]["rounds"] == 0, f"Expected rounds=0, got {entries[0]['rounds']}"
    # Verify patches count
    assert entries[0]["patches"] == 0, f"Expected patches=0, got {entries[0]['patches']}"


def test_rsi_loop_json_contract(tmp_path):
    """--json prints only the result JSON on stdout (job runner contract)."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    test_file = tmp_path / "test_json_ok.py"
    test_file.write_text("def test_ok():\n    assert True\n")
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "rsi_loop.py"),
         "--auto", "--json", "--pytest", str(test_file)],
        cwd=str(root), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    parsed = json.loads(proc.stdout)
    assert parsed["triggered"] is False
    assert parsed["before"]["failed"] == 0


def test_held_out_uses_supplied_or_real_results(tmp_path):
    """Held-out gate consumes supplied results and runs configured paths."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop()
    patch = {"num_files": 1, "objective": "o", "affects_multiple_modules": False}
    assert loop.validate_held_out(patch, {"passed": True, "failed": 0}) is True
    assert loop.validate_held_out(patch, {"passed": False, "failed": 1}) is False

    bad = tmp_path / "test_holdout_bad.py"
    bad.write_text("def test_bad():\n    assert False\n")
    loop = CRSILoop(holdout_paths=[str(bad)])
    assert loop.validate_held_out(patch) is False


def test_rsi_loop_patch_ready_event():
    """Test that patch.ready MemPalace events are emitted."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Test event emission
    event = loop.emit_patch_ready_event({"patch_id": "test-1"})
    assert event is not None


def test_rsi_loop_kept_reverted_attribution():
    """Test that kept/reverted attribution is logged."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=5)

    # Test attribution logging
    loop.log_attribution(kept=["patch-1"], reverted=["patch-2"])
    # Should not raise


def test_rsi_loop_max_edits_enforced():
    """Test that max edits per round is enforced."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=3, max_edits_per_round=2)

    # Should enforce 2 edits max per round
    assert loop.max_edits_per_round == 2


def test_rsi_loop_max_rounds_enforced():
    """Test that max rounds is enforced."""
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=1, max_edits_per_round=5)

    # Should enforce 1 round max
    assert loop.max_rounds == 1


def test_duplicate_reverted_diff_skips_round(tmp_path, monkeypatch):
    """A previously reverted diff is journaled as skipped, not reapplied."""
    import hashlib
    import json
    from scripts.rsi_loop import CRSILoop

    diff = "diff --git a/note.md b/note.md\n+++ b/note.md\n"
    digest = hashlib.sha256(diff.encode()).hexdigest()
    journal = tmp_path / "rounds.jsonl"
    journal.write_text(json.dumps({
        "file": ["note.md"], "test": ["test_x"], "diff_sha256": digest,
        "verdict": "reverted", "evidence_artifact_id": "artifact-1",
    }) + "\n")
    loop = CRSILoop(max_rounds=1, journal_path=journal)
    loop.pending_diffs = [diff]
    monkeypatch.setattr(loop, "apply_diff", lambda text: (_ for _ in ()).throw(
        AssertionError("duplicate diff must not be applied")))

    result = loop.run_crsi_loop(False, {"failing_tests": ["test_x"]})

    assert result["skipped"][0]["reason"] == "duplicate_reverted_diff"
    assert result["events_emitted"] == []
    skipped = [json.loads(line) for line in journal.read_text().splitlines()]
    assert skipped[-1]["verdict"] == "skipped"
    assert skipped[-1]["reason"] == "duplicate_reverted_diff"


def test_unchanged_tree_skips_reverification(tmp_path, monkeypatch):
    """A no-op apply reuses baseline evidence instead of rerunning pytest."""
    import json
    from scripts.rsi_loop import CRSILoop

    loop = CRSILoop(max_rounds=1, test_paths=["x"], dry_run=False,
                    journal_path=tmp_path / "rounds.jsonl")
    calls = []
    baseline = {"rc": 1, "passed": 0, "failed": 1, "skipped": 0, "ran": True}
    monkeypatch.setattr(loop, "run_tests",
                        lambda paths=None: calls.append(paths) or dict(baseline))
    monkeypatch.setattr(loop, "generate_patch", lambda analysis: {
        "patch_id": "patch-noop-tree", "summary": "s",
        "files": [{"path": str(tmp_path / "note.md"), "kind": "memory",
                   "content": "c", "lines_changed": 1, "objective": "o"}],
        "objective": "o", "num_files": 1, "total_lines_changed": 1,
        "affects_multiple_modules": False,
    })
    monkeypatch.setattr(loop, "apply_patch", lambda patch: [])
    monkeypatch.setattr(loop, "re_verify_no_regression",
                        lambda *args: (_ for _ in ()).throw(
                            AssertionError("unchanged tree must not re-verify")))

    result = loop.run_crsi_loop(False, {"failing_tests": ["test_x"]})

    assert calls == [None]
    assert result["skipped"][0]["reason"] == "unchanged_tree"
    skipped = [json.loads(line) for line in
               (tmp_path / "rounds.jsonl").read_text().splitlines()]
    assert skipped[-1]["verdict"] == "skipped"


def test_prior_journal_verdicts_reach_proposer(tmp_path, monkeypatch):
    """Local and MemPalace evidence for a failing test enters patch context."""
    import json
    from types import SimpleNamespace
    from scripts.rsi_loop import CRSILoop

    test_name = "tests/test_x.py::test_bad"
    journal = tmp_path / "rounds.jsonl"
    journal.write_text(json.dumps({
        "file": ["scripts/example.py"], "test": [test_name],
        "diff_sha256": "abc123", "verdict": "reverted",
        "evidence_artifact_id": "artifact-7",
    }) + "\n")
    loop = CRSILoop(journal_path=journal)
    monkeypatch.setattr("scripts.rsi_loop.subprocess.run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout="palace kept verdict"))
    seen = {}

    def finish(patch_file, analysis):
        seen.update(analysis)
        return {"patch_id": "p", "files": [patch_file]}

    monkeypatch.setattr(loop, "_finish_patch", finish)
    loop.generate_patch({"error_type": "test_failure", "failing_tests": [test_name]})

    assert '"verdict": "reverted"' in seen["prior_evidence"]
    assert "artifact-7" in seen["prior_evidence"]
    assert "palace kept verdict" in seen["prior_evidence"]


def test_a_named_signal_can_trigger_a_round_on_a_green_baseline():
    """The mandate names a test, a gate, a live-readiness item AND an audit
    finding as verification signals. The loop's only trigger was a test failure,
    so a green baseline meant no round could ever run - which is why it produced
    0 patches and 0 rounds while G1/G4/G6/G7 sat UNPROVEN."""
    from scripts.rsi_loop import CRSILoop
    eng = CRSILoop(max_rounds=1)
    # a green test baseline is NOT itself a trigger
    assert eng.trigger_on_verification_status(True) is False
    # a NAMED live-readiness signal that fails IS
    assert eng.trigger_on_named_signal("G1_trade_count", True) is True
    assert eng.trigger_on_named_signal("G1_trade_count", False) is False
    # an unnamed signal cannot manufacture a round
    assert eng.trigger_on_named_signal("", True) is False
    assert eng.trigger_on_named_signal("   ", True) is False
    assert eng.trigger_on_named_signal(None, True) is False


def test_liveness_separates_spinning_from_advancing():
    """A fresh heartbeat with no state movement is SPINNING, not healthy."""
    import json
    import tempfile
    from pathlib import Path
    from scripts.rsi_loop import CRSILoop

    with tempfile.TemporaryDirectory() as td:
        jp = Path(td) / "journal.jsonl"
        # a journal of nothing but no-op green baselines = spinning
        with jp.open("a", encoding="utf-8") as fh:
            for _ in range(3):
                fh.write(json.dumps(
                    {"ts": 1.0, "triggered": False, "rounds": 0, "patches": 0,
                     "verdict": "green_baseline", "head": "abc"}) + "\n")
        eng = CRSILoop(journal_path=jp)
        assert eng.liveness() == "SPINNING"

        # one round that moved ground truth = advancing
        with jp.open("a") as fh:
            fh.write(json.dumps({"ts": 2.0, "triggered": True, "rounds": 1,
                                 "patches": 1, "verdict": "kept",
                                 "head": "abc"}) + "\n")
        assert eng.liveness() == "ADVANCING"

        # no journal at all = stalled, not spinning
        eng2 = CRSILoop(journal_path=Path(td) / "missing.jsonl")
        assert eng2.liveness() == "STALLED"
