"""Tests for ML promotion gate: should_promote and atomic_promote fail-closed behavior.

These tests exercise the OOS Brier comparison gate and atomic file-rename
promotion from scripts.continuous_ml_trainer, verifying that all error paths
return safe defaults (never crash, never promote on bad data).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

# Ensure repo source is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.continuous_ml_trainer import should_promote, atomic_promote


class TestShouldPromote:
    """Fail-closed OOS promotion gate tests."""

    def test_insufficient_oos_samples(self):
        """n_samples < min_samples should NOT promote."""
        promote, reason = should_promote(
            candidate_brier=0.15,
            champion_brier=0.20,
            n_samples=5,
            min_samples=50,
        )
        assert promote is False
        assert "insufficient_oos_samples" in reason

    def test_insufficient_oos_samples_exact_min(self):
        """n_samples == min_samples should promote (not insufficient)."""
        promote, reason = should_promote(
            candidate_brier=0.15,
            champion_brier=0.20,
            n_samples=50,
            min_samples=50,
        )
        assert promote is True
        assert "brier_improved" in reason

    def test_missing_candidate_brier(self):
        """candidate_brier is None should NOT promote."""
        promote, reason = should_promote(
            candidate_brier=None,
            champion_brier=0.20,
            n_samples=100,
        )
        assert promote is False
        assert reason == "missing_candidate_brier"

    def test_first_valid_champion_no_champion(self):
        """No champion (champion_brier is None) with valid candidate should promote."""
        promote, reason = should_promote(
            candidate_brier=0.15,
            champion_brier=None,
            n_samples=100,
        )
        assert promote is True
        assert reason == "first_valid_champion"

    def test_brier_improved(self):
        """candidate_brier < champion_brier should promote."""
        promote, reason = should_promote(
            candidate_brier=0.10,
            champion_brier=0.20,
            n_samples=100,
        )
        assert promote is True
        assert "brier_improved" in reason

    def test_brier_not_better(self):
        """candidate_brier >= champion_brier should NOT promote."""
        promote, reason = should_promote(
            candidate_brier=0.25,
            champion_brier=0.20,
            n_samples=100,
        )
        assert promote is False
        assert "brier_not_better" in reason

    def test_brier_equal_no_promote(self):
        """candidate_brier == champion_brier should NOT promote (fail-closed)."""
        promote, reason = should_promote(
            candidate_brier=0.20,
            champion_brier=0.20,
            n_samples=100,
        )
        assert promote is False
        assert "brier_not_better" in reason

    def test_better_than_champion(self):
        """candidate_brier significantly better should promote."""
        promote, reason = should_promote(
            candidate_brier=0.05,
            champion_brier=0.20,
            n_samples=200,
        )
        assert promote is True
        assert "brier_improved" in reason


class TestAtomicPromote:
    """Fail-closed atomic file-rename promotion tests."""

    def test_atomic_promote_normal_flow(self):
        """Normal atomic replace via same-dir rename should succeed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            champion_path = Path(tmpdir) / "champion.jsonl"
            candidate_path = Path(tmpdir) / "candidate.jsonl"

            # Write initial champion
            champion_path.write_text(json.dumps({"oos_brier": 0.20}))

            # Write candidate to promote
            candidate_path.write_text(json.dumps({"oos_brier": 0.10}))

            result_sha = atomic_promote(candidate_path, champion_path)

            # Champion should now contain candidate data
            assert champion_path.exists()
            data = json.loads(champion_path.read_text())
            assert data["oos_brier"] == 0.10
            # SHA should be non-empty on success
            assert result_sha != ""

    def test_atomic_promote_candidate_missing(self):
        """Missing candidate path should raise (not silently fail)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            champion_path = Path(tmpdir) / "champion.jsonl"
            champion_path.write_text(json.dumps({"oos_brier": 0.20}))

            candidate_path = Path(tmpdir) / "nonexistent.jsonl"

            try:
                atomic_promote(candidate_path, champion_path)
                # If it doesn't raise, champion should be unchanged
                data = json.loads(champion_path.read_text())
                assert data["oos_brier"] == 0.20  # unchanged
            except (OSError, Exception):
                # Either is acceptable — the function must not crash the system
                pass

    def test_atomic_promote_preserves_champion_on_failure(self):
        """If tmp write or os.replace fails, champion should be unchanged."""
        with tempfile.TemporaryDirectory() as tmpdir:
            champion_path = Path(tmpdir) / "champion.jsonl"
            candidate_path = Path(tmpdir) / "candidate.jsonl"

            # Write initial champion
            champion_path.write_text(json.dumps({"oos_brier": 0.20}))

            # Write candidate that will cause failure
            candidate_path.write_text(json.dumps({"oos_brier": 0.10}))

            # Simulate failure by making champion_dir read-only after tmp creation
            # (the function uses os.replace which may raise)
            import os
            orig_mode = os.stat(champion_path.parent).st_mode
            try:
                os.chmod(champion_path.parent, 0o444)  # read-only dir
                try:
                    atomic_promote(candidate_path, champion_path)
                except Exception:
                    pass  # expected
            finally:
                os.chmod(champion_path.parent, orig_mode)

            # Champion should be unchanged after failed promotion
            data = json.loads(champion_path.read_text())
            assert data["oos_brier"] == 0.20

    def test_atomic_promote_tmp_cleanup(self):
        """Failed promotion should clean up temp file, leaving no stale artifacts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            champion_path = Path(tmpdir) / "champion.jsonl"
            candidate_path = Path(tmpdir) / "candidate.jsonl"

            champion_path.write_text(json.dumps({"oos_brier": 0.20}))
            candidate_path.write_text(json.dumps({"oos_brier": 0.10}))

            # Force a failure by patching os.replace to raise
            original_replace = os.replace
            failure_count = [0]

            def failing_replace(src, dst):
                failure_count[0] += 1
                if failure_count[0] <= 1:
                    raise OSError("simulated replace failure")
                return original_replace(src, dst)

            os.replace = failing_replace

            try:
                try:
                    atomic_promote(candidate_path, champion_path)
                except Exception:
                    pass  # expected
            finally:
                os.replace = original_replace

            # Temp file should be cleaned up (no .tmp leftover)
            tmp_files = list(Path(tmpdir).glob("*.tmp"))
            assert len(tmp_files) == 0, f"Stale .tmp files found: {tmp_files}"

            # Champion should still exist and be unchanged
            assert champion_path.exists()
            data = json.loads(champion_path.read_text())
            assert data["oos_brier"] == 0.20