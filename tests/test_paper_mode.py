"""Integration tests for paper_mode.py paper ledger."""

import pytest
import json
from pathlib import Path
from unittest.mock import patch

import config
import paper_mode


class TestPaperModeLedger:
    """Test paper_mode ledger persistence and recovery."""

    def setup_method(self):
        """Reset paper_mode state before each test."""
        paper_mode._state = None
        # Remove any existing state file
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def teardown_method(self):
        """Clean up after each test."""
        paper_mode._state = None
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def test_start_balance_returns_configured_value(self):
        """start_balance should return DRY_STARTING_BALANCE from config."""
        with patch.object(config, 'DRY_STARTING_BALANCE', 100.0):
            assert paper_mode.start_balance() == 100.0

    def test_pnl_returns_zero_initially(self):
        """pnl should return 0.0 before any trades."""
        assert paper_mode.pnl() == 0.0

    def test_add_pnl_increments_realized_pnl(self):
        """add_pnl should increase the realized PnL."""
        paper_mode.add_pnl(10.50)
        assert paper_mode.pnl() == 10.50
        
        paper_mode.add_pnl(-2.25)
        assert paper_mode.pnl() == 8.25

    def test_ledger_bounded_accounting_complete(self):
        """AUDIT 9 (Delta, 2026-12-04): _save rewrote unbounded history on
        every settlement. The ledger keeps the newest MAX_LEDGER_ROWS rows;
        the authoritative totals (start_balance/pnl/settlement_pnl) stay
        complete, so no accounting value is ever lost."""
        rows = [{"type": "settlement", "pnl": 0.01, "ts": float(i),
                 "reason": "r%d" % i}
                for i in range(paper_mode.MAX_LEDGER_ROWS + 40)]
        Path(paper_mode.STATE_FILE).write_text(json.dumps({
            "start_balance": 10.0, "pnl": 25.0, "settlement_pnl": 25.0,
            "exit_pnl": 0.0, "ledger": rows}))
        paper_mode.add_pnl(1.0, pnl_type="settlement", reason="newest")
        data = json.loads(Path(paper_mode.STATE_FILE).read_text())
        assert len(data["ledger"]) == paper_mode.MAX_LEDGER_ROWS
        assert data["ledger"][-1]["reason"] == "newest"   # newest kept
        assert data["ledger"][0]["ts"] == 41.0  # cap re-applied after the append
        assert data["pnl"] == 26.0 and data["settlement_pnl"] == 26.0

    def test_cash_calculates_correctly(self):
        """cash should be start + pnl - open_risk."""
        paper_mode.add_pnl(5.0)
        # start=100, pnl=5, open_risk=2 -> cash=103
        assert paper_mode.cash(2.0) == 103.0

    def test_cash_can_be_negative(self):
        """cash returns actual value (including negative) so ruin is visible.
        
        M5 FIX: The old clamp to 0.0 hid the fact that the paper balance was
        negative. Now we return the actual value so risk gates can properly
        block trades when paper cash is depleted.
        """
        paper_mode.add_pnl(-50.0)  # pnl=-50, start=100
        # start=100, pnl=-50, open_risk=80 -> cash=-30 (ruin)
        assert paper_mode.cash(80.0) == -30.0
        # start=100, pnl=-50, open_risk=0 -> cash=50
        assert paper_mode.cash(0.0) == 50.0

    def test_persists_to_file(self):
        """State should persist to paper_state.json."""
        paper_mode.add_pnl(25.75)
        
        # Reload by resetting module state
        paper_mode._state = None
        assert paper_mode.pnl() == 25.75
        assert paper_mode.start_balance() == 100.0

    def test_reset_clears_state_and_file(self):
        """reset should clear state and delete state file."""
        paper_mode.add_pnl(50.0)
        new_balance = paper_mode.reset()
        
        assert new_balance == 100.0
        assert paper_mode.pnl() == 0.0
        # File is deleted, next call recreates it
        assert paper_mode.start_balance() == 100.0

    def test_recovery_from_corrupted_file(self):
        """An unreadable financial store must refuse, not silently reseed."""
        Path(paper_mode.STATE_FILE).write_text("{invalid json")
        paper_mode._state = None
        with pytest.raises(Exception):
            paper_mode.start_balance()

    def test_recovery_from_missing_file(self):
        """Should reseed when file doesn't exist."""
        paper_mode._state = None
        assert paper_mode.start_balance() == 100.0
        assert paper_mode.pnl() == 0.0

    def test_rounding_precision(self):
        """PnL should be rounded to 6 decimal places."""
        paper_mode.add_pnl(0.123456789)
        assert paper_mode.pnl() == 0.123457  # Rounded to 6 places

    def test_negative_pnl_allowed(self):
        """Should allow negative PnL (losses)."""
        paper_mode.add_pnl(-10.0)
        assert paper_mode.pnl() == -10.0
        paper_mode.add_pnl(5.0)
        assert paper_mode.pnl() == -5.0


class TestPaperModeConfig:
    """Test paper_mode configuration."""

    def setup_method(self):
        paper_mode._state = None
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def teardown_method(self):
        paper_mode._state = None
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def test_dry_starting_balance_configurable(self):
        """DRY_STARTING_BALANCE should be configurable."""
        with patch.object(config, 'DRY_STARTING_BALANCE', 500.0):
            paper_mode._state = None
            state_file = Path(paper_mode.STATE_FILE)
            if state_file.exists():
                state_file.unlink()
            
            assert paper_mode.start_balance() == 500.0


class TestPaperModeStateFile:
    """Test state file operations."""

    def setup_method(self):
        paper_mode._state = None
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def teardown_method(self):
        paper_mode._state = None
        state_file = Path(paper_mode.STATE_FILE)
        if state_file.exists():
            state_file.unlink()

    def test_file_contains_correct_structure(self):
        """State file should have start_balance and pnl keys."""
        paper_mode.add_pnl(42.5)
        
        content = json.loads(Path(paper_mode.STATE_FILE).read_text())
        assert "start_balance" in content
        assert "pnl" in content
        assert content["start_balance"] == 100.0
        assert content["pnl"] == 42.5

    def test_multiple_add_pnl_calls_accumulate(self):
        """Multiple add_pnl calls should accumulate."""
        paper_mode.add_pnl(10.0)
        paper_mode.add_pnl(20.0)
        paper_mode.add_pnl(-5.0)
        
        paper_mode._state = None
        assert paper_mode.pnl() == 25.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])