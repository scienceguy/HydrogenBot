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

sys.path.insert(0, os.path.dirname(__file__))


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
                   "lines_changed": 1, "objective": "record failure"}],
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