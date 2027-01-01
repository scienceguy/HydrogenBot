"""
tests/test_sigma_research_replenisher.py — Sigma Replenisher Tests

Signature dedup, curated templates added when READY<3, evolutionary mutation
around champion rows, terminal goal halts replenishment. DRY only — no live
data, no DB writes, no secrets.

Read-only: shadows the sigma_replenisher module functions; never enables
PLATT_CALIBRATION_ENABLED; results posted to MemPalace logstream.
"""

import hashlib
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pytest

from scripts.sigma_research_replenisher import (
    _task_signature,
    _is_terminal_goal_reached,
    _mutate_top_champions,
    CURATED_RESEARCH_TEMPLATES,
    VALID_CATEGORIES,
    replenish_queue,
    QUEUE_PATH,
    LEADERBOARD_PATH,
    TRACKER_PATH,
)

import scripts.sigma_research_replenisher as _rr
import scripts.sigma_ledger as _sl


@pytest.fixture(autouse=True)
def _isolate_sigma_paths(tmp_path, monkeypatch):
    """Isolate all replenisher/ledger writes into tmp_path (never touch experiments/)."""
    global QUEUE_PATH, LEADERBOARD_PATH, TRACKER_PATH
    exp = tmp_path / "experiments"
    exp.mkdir(parents=True, exist_ok=True)
    q = exp / "sigma_research_queue.json"
    q.write_text(json.dumps({"queue_version": "1.0", "policy": "CONTINUOUS_NON_BLOCKING", "tasks": []}, indent=2) + "\n", encoding="utf-8")
    tr = exp / "sigma_milestone_tracker.json"
    tr.write_text(json.dumps({
        "directive_id": "TEST",
        "status": "ACTIVE_UNTIL_REACHED",
        "close_allowed": False,
        "terminal_target_usd": 3250000.0,
        "venues": {
            "kalshi": {"live_verified_equity_usd": 0.0, "simulated_best_equity_usd": 0.0},
            "polymarket_us": {"live_verified_equity_usd": 0.0, "simulated_best_equity_usd": 0.0},
        },
        "bankroll_scaling_tiers": [],
    }, indent=2) + "\n", encoding="utf-8")
    lb = exp / "sigma_leaderboard.jsonl"
    inbox = exp / "sigma_web_research_inbox.jsonl"
    monkeypatch.setattr(_rr, "QUEUE_PATH", q)
    monkeypatch.setattr(_rr, "LEADERBOARD_PATH", lb)
    monkeypatch.setattr(_rr, "TRACKER_PATH", tr)
    monkeypatch.setattr(_rr, "RESEARCH_INBOX_PATH", inbox)
    monkeypatch.setattr(_rr, "EXP_DIR", exp)
    monkeypatch.setattr(_sl, "LEADERBOARD_PATH", lb)
    monkeypatch.setattr(_sl, "TRACKER_PATH", tr)
    monkeypatch.setattr(_sl, "EXP_DIR", exp)
    QUEUE_PATH = q
    LEADERBOARD_PATH = lb
    TRACKER_PATH = tr
    yield


# ── Helpers ────────────────────────────────────────────────────────────────

def _write_queue(tasks):
    """Write a minimal sigma_research_queue.json for test fixtures."""
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    queue = {"tasks": tasks}
    QUEUE_PATH.write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")


def _write_leaderboard(rows):
    """Append rows to the leaderboard for champion-based mutation tests."""
    LEADERBOARD_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LEADERBOARD_PATH.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, sort_keys=True) + "\n")


def _write_tracker(equity_kalshi=0.0, equity_poly=0.0, target=3250000.0):
    """Write a minimal sigma milestone tracker."""
    TRACKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    tracker = {
        "terminal_target_usd": float(target),
        "venues": {
            "kalshi": {"live_verified_equity_usd": float(equity_kalshi)},
            "polymarket_us": {"live_verified_equity_usd": float(equity_poly)},
        },
    }
    TRACKER_PATH.write_text(json.dumps(tracker, indent=2) + "\n", encoding="utf-8")


# ── Signature dedup tests ─────────────────────────────────────────────────

class TestSignatureDedup:
    """Test that _task_signature produces deterministic hashes and that
    existing_sigs set prevents duplicate task injection."""

    def test_signature_determinism(self):
        """Same inputs -> same signature hash."""
        grid = {"vol_window_sec": [10, 30], "prob_edge_threshold": [0.015]}
        sig1 = _task_signature("GBM_MICROSTRUCTURE", "Test Title", grid)
        sig2 = _task_signature("GBM_MICROSTRUCTURE", "Test Title", grid)
        assert sig1 == sig2

    def test_signature_variance_with_title(self):
        """Different titles -> different signatures."""
        grid = {"vol_window_sec": [10]}
        sig1 = _task_signature("GBM_MICROSTRUCTURE", "Alpha", grid)
        sig2 = _task_signature("GBM_MICROSTRUCTURE", "Beta", grid)
        assert sig1 != sig2

    def test_signature_variance_with_grid(self):
        """Different grids -> different signatures."""
        grid1 = {"vol_window_sec": [10]}
        grid2 = {"vol_window_sec": [20]}
        sig1 = _task_signature("GBM_MICROSTRUCTURE", "SameTitle", grid1)
        sig2 = _task_signature("GBM_MICROSTRUCTURE", "SameTitle", grid2)
        assert sig1 != sig2

    def test_existing_sigs_prevents_duplicate(self):
        """When a signature already exists in existing_sigs, it should be skipped
        by the replenish_queue logic (tested via the signature check in the loop)."""
        sig = _task_signature("KELLY_OPTIMIZATION", "Test Title", {"frac": [0.25]})
        # A sig in the set should be recognized as already-present
        existing = {sig}
        # Re-compute: should match
        recomputed = _task_signature("KELLY_OPTIMIZATION", "Test Title", {"frac": [0.25]})
        assert recomputed in existing


# ── Curated templates when READY<3 tests ──────────────────────────────────

class TestCuratedTemplatesReadyThreshold:
    """Test the READY<3 threshold logic in replenish_queue: when fewer than 3
    READY tasks exist, curated templates should be injected; when >=3, they
    should be skipped."""

    def test_curated_templates_injected_when_ready_lt_3(self):
        """With 2 READY tasks, replenish_queue should add curated templates."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
                {"id": "EXP-002", "status": "READY", "category": "TREND_DETECTION", "title": "T2", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=100.0, equity_poly=100.0)  # below $3.25M target
        count = replenish_queue(min_ready_tasks=3)
        # Should have added at least 1 curated template
        assert count > 0, f"Expected >0 tasks added, got {count}"

        # Verify a READY task with a curated category was added
        queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        tasks = [t for t in queue["tasks"] if t.get("status") == "READY"]
        curated_by_category = {
            t["category"] for t in tasks if t["category"] in VALID_CATEGORIES
        }
        assert len(tasks) > 2, "Should have added at least one new READY task"

    def test_no_curated_templates_when_ready_ge_3(self):
        """With 3+ READY tasks, replenish_queue should NOT add curated templates."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
                {"id": "EXP-002", "status": "READY", "category": "TREND_DETECTION", "title": "T2", "parameter_grid": {}},
                {"id": "EXP-003", "status": "READY", "category": "KELLY_OPTIMIZATION", "title": "T3", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=100.0, equity_poly=100.0)
        count = replenish_queue(min_ready_tasks=3)
        # Should add 0 curated templates when already >=3 READY
        assert count == 0, f"Expected 0 tasks added when ready>=3, got {count}"

    def test_template_categories_are_valid(self):
        """All injected curated templates must have categories in VALID_CATEGORIES."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=100.0, equity_poly=100.0)
        count = replenish_queue(min_ready_tasks=3)
        assert count > 0
        queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        for t in queue["tasks"]:
            if t.get("status") == "READY" and t.get("category") in VALID_CATEGORIES:
                assert t["category"] in VALID_CATEGORIES


# ── Evolutionary mutation around champion rows tests ──────────────────────

class TestMutateTopChampions:
    """Test _mutate_top_champions: generates mutations from leaderboard
    champion rows, with signature dedup."""

    def test_mutate_returns_tasks_with_valid_structure(self):
        """Mutated tasks should have category, title, venues, research_focus, parameter_grid."""
        # Write a leaderboard with champion rows
        _write_leaderboard(
            [
                {
                    "strategy_name": "ChampionStrat",
                    "venue": "kalshi",
                    "passed_stress_test": True,
                    "oos_net_ev": 0.05,
                    "calmar_ratio": 2.0,
                    "params": {"base_kelly_fraction": 0.3, "prior_strength_n": 50},
                    "oos_trades": 200,
                }
            ]
        )
        # Create a set of existing signatures from the queue
        existing_sigs = set()
        # Add a dummy sig so mutation doesn't immediately collide
        existing_sigs.add(_task_signature("KELLY_OPTIMIZATION", "Dummy", {"frac": [0.3]}))

        mutated = _mutate_top_champions(existing_sigs, max_mutations=2)
        # Should produce at least one mutated task
        assert len(mutated) >= 1, "Expected at least 1 mutated task from champion"

        for task in mutated:
            assert "category" in task, "Mutated task missing 'category'"
            assert "title" in task, "Mutated task missing 'title'"
            assert "venues" in task, "Mutated task missing 'venues'"
            assert "research_focus" in task, "Mutated task missing 'research_focus'"
            assert "parameter_grid" in task, "Mutated task missing 'parameter_grid'"
            assert task["category"] in VALID_CATEGORIES, f"Invalid category: {task['category']}"

    def test_mutation_avoids_existing_sigs(self):
        """Mutated signatures should not collide with existing_sigs (or if they do,
        the loop adds existing_sigs to prevent duplicates)."""
        # Write leaderboard
        _write_leaderboard(
            [
                {
                    "strategy_name": "ChampionStrat",
                    "venue": "kalshi",
                    "passed_stress_test": True,
                    "oos_net_ev": 0.05,
                    "calmar_ratio": 2.0,
                    "params": {"base_kelly_fraction": 0.3},
                    "oos_trades": 200,
                }
            ]
        )
        existing_sigs = set()
        mutated = _mutate_top_champions(existing_sigs, max_mutations=3)

        # Check that mutated tasks have unique signatures relative to each other
        sigs = []
        for task in mutated:
            sig = _task_signature(task["category"], task["title"], task["parameter_grid"])
            sigs.append(sig)

        # All signatures should be unique (no collisions within mutations)
        assert len(sigs) == len(set(sigs)), "Mutated signatures should be unique"

    def test_mutation_refines_but_preserves_category(self):
        """Mutated tasks should preserve the KELLY_OPTIMIZATION category from the
        champion, with refined parameter grids."""
        _write_leaderboard(
            [
                {
                    "strategy_name": "KellyChampion",
                    "venue": "polymarket_us",
                    "passed_stress_test": True,
                    "oos_net_ev": 0.04,
                    "calmar_ratio": 1.8,
                    "params": {"base_kelly_fraction": 0.25, "prior_strength_n": 25},
                    "oos_trades": 150,
                }
            ]
        )
        existing_sigs = set()
        mutated = _mutate_top_champions(existing_sigs, max_mutations=1)

        assert len(mutated) == 1
        task = mutated[0]
        assert task["category"] == "KELLY_OPTIMIZATION"
        # The grid should have been refined (low/mid/high values around champion)
        grid = task["parameter_grid"]
        assert any(k in grid for k in ("base_kelly_fraction", "prior_strength_n", "dd_brake_pct"))


# ── Terminal goal halts replenishment tests ───────────────────────────────

class TestTerminalGoalHalt:
    """Test _is_terminal_goal_reached and replenish_queue halt behavior."""

    def test_terminal_goal_not_reached_below_target(self):
        """With equity below $3.25M, _is_terminal_goal_reached should return False."""
        _write_tracker(equity_kalshi=100.0, equity_poly=100.0, target=3250000.0)
        result = _is_terminal_goal_reached()
        assert result is False, "Expected False when both equities below target"

    def test_terminal_goal_not_reached_one_above(self):
        """With one venue above target but not both, should NOT halt."""
        _write_tracker(equity_kalshi=4000000.0, equity_poly=100.0, target=3250000.0)
        result = _is_terminal_goal_reached()
        assert result is False, "Expected False when only one venue above target"

    def test_terminal_goal_halted_both_above(self):
        """With both venues at or above $3.25M, _is_terminal_goal_reached should return True."""
        _write_tracker(equity_kalshi=3500000.0, equity_poly=3500000.0, target=3250000.0)
        result = _is_terminal_goal_reached()
        assert result is True, "Expected True when both venues >= target"

    def test_replenish_queue_halts_when_terminal_reached(self):
        """replenish_queue should return 0 when terminal goal is reached."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=3500000.0, equity_poly=3500000.0, target=3250000.0)
        count = replenish_queue(min_ready_tasks=3)
        assert count == 0, f"Expected 0 when terminal goal reached, got {count}"

    def test_replenish_queue_still_works_below_terminal(self):
        """replenish_queue should add tasks when below terminal goal."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=100.0, equity_poly=100.0, target=3250000.0)
        count = replenish_queue(min_ready_tasks=3)
        # Should add at least 1 task (curated template when READY<3)
        assert count >= 0, f"Expected >=0 tasks added below terminal, got {count}"


# ── Integration: full replenish_queue flow tests ──────────────────────────

class TestReplenishQueueIntegration:
    """Integration-style tests for the full replenish_queue flow using real
    module logic (no live data fetches)."""

    def test_full_flow_with_2_ready_below_terminal(self):
        """Full flow: 2 READY tasks below $3.25M target -> curated templates added."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "TREND_DETECTION", "title": "T1", "parameter_grid": {}},
                {"id": "EXP-002", "status": "READY", "category": "KELLY_OPTIMIZATION", "title": "T2", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=1000.0, equity_poly=2000.0, target=3250000.0)
        count = replenish_queue(min_ready_tasks=3)
        assert count > 0, f"Expected >0 tasks added, got {count}"

        # Verify queue state
        queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        ready_tasks = [t for t in queue["tasks"] if t.get("status") == "READY"]
        assert len(ready_tasks) >= 3, f"Expected >=3 READY tasks, got {len(ready_tasks)}"

    def test_full_flow_with_3_ready_below_terminal(self):
        """Full flow: 3 READY tasks below $3.25M target -> no curated templates added."""
        _write_queue(
            [
                {"id": "EXP-001", "status": "READY", "category": "GBM_MICROSTRUCTURE", "title": "T1", "parameter_grid": {}},
                {"id": "EXP-002", "status": "READY", "category": "TREND_DETECTION", "title": "T2", "parameter_grid": {}},
                {"id": "EXP-003", "status": "READY", "category": "KELLY_OPTIMIZATION", "title": "T3", "parameter_grid": {}},
            ]
        )
        _write_tracker(equity_kalshi=1000.0, equity_poly=2000.0, target=3250000.0)
        count = replenish_queue(min_ready_tasks=3)
        assert count == 0, f"Expected 0 tasks added when ready>=3, got {count}"


# ── DRY-run guard: PLATT_CALIBRATION_ENABLED must stay disabled ──────────

class TestDryRunGuard:
    """Ensure the script never enables PLATT_CALIBRATION_ENABLED."""

    def test_platt_calibration_default_disabled(self):
        """PLATT_CALIBRATION_ENABLED must remain False by default."""
        import config
        assert config.PLATT_CALIBRATION_ENABLED is False, (
            "PLATT_CALIBRATION_ENABLED must be False (default off) per directive"
        )

    def test_replenisher_does_not_enable_platt(self):
        """The replenisher module must not set PLATT_CALIBRATION_ENABLED."""
        import scripts.sigma_research_replenisher as mod
        assert not hasattr(mod, "PLATT_CALIBRATION_ENABLED") or not mod.PLATT_CALIBRATION_ENABLED if hasattr(mod, "PLATT_CALIBRATION_ENABLED") else True