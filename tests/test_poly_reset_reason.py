"""
Regression tests for hardened poly_us_trader.py reset/auto-reset changes.

Tests verify:
  1. reset_state(reason="auto_reset") forfeit ledger rows carry reason "auto_reset"
     (and default "manual_reset" when no reason given)
  2. reset_state sets epoch_max_drawdown=0.0 while preserving lifetime max_drawdown
  3. _try_auto_reset passes reason="auto_reset" when dry gate holds
"""

from pathlib import Path
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone, timedelta

import pytest
import json

from poly_us_trader import PolyUSPaperTrader
import config


@pytest.fixture(autouse=True)
def _paper_model_default(monkeypatch):
    monkeypatch.setattr(config, "PM_PAPER_FILL_MODEL", "taker")


@pytest.fixture
def temp_trader(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    monkeypatch.setattr("poly_us_trader.get_shared_exposure_db", lambda: db)
    with patch("poly_us_trader.STATE_FILE", state_file), patch(
        "poly_us_trader.LEDGER_FILE", ledger_file
    ):
        trader = PolyUSPaperTrader(initial_cash=35.0, reset=True)
        yield trader


@pytest.fixture(autouse=True)
def _no_only_off(monkeypatch):
    monkeypatch.setattr(config, "NO_ONLY", False)


@pytest.fixture(autouse=True)
def _machinery_per_trade_cap(monkeypatch):
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)


@pytest.fixture(autouse=True)
def _shared_exposure_ok(monkeypatch):
    import poly_us_trader as put

    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = []
    db.upsert_venue_snapshot.return_value = True
    db.record_order_intent.return_value = True
    db.confirm_order_intent.return_value = True
    db.release_correlated_reservation.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(
        put.polymarket_us_client, "find_fill_by_client_order_id",
        lambda client_id, slug: None)
    monkeypatch.setattr(put.polymarket_us_client, "health_check", lambda: True)
    return db


# ──────────────────────────────────────────────────────────────────────
# Forfeit reason tests
# ──────────────────────────────────────────────────────────────────────


def test_reset_state_forfeit_reason_auto_reset(temp_trader):
    """reset_state(reason="auto_reset") forfeit ledger rows carry reason
    "auto_reset" (per S-44 / R5 hardening)."""
    temp_trader.state["positions"] = [
        {"slug": "test-slug", "side": "yes", "price": 0.50, "qty": 2, "cost": 1.0}
    ]
    state = temp_trader.reset_state(35.0, reason="auto_reset")

    ledger = temp_trader.ledger_file.read_text()
    forfeit_rows = [line for line in ledger.splitlines() if '"event": "forfeit"' in line]
    assert len(forfeit_rows) >= 1, "forfeit event must be in ledger"

    # Each forfeit row must carry reason="auto_reset"
    for row in forfeit_rows:
        rec = json.loads(row)
        assert rec.get("reason") == "auto_reset", (
            f"forfeit reason must be 'auto_reset', got '{rec.get('reason')}'"
        )


def test_reset_state_forfeit_reason_manual_reset_default(temp_trader):
    """reset_state() with default reason="manual_reset" forfeit rows carry
    reason "manual_reset"."""
    temp_trader.state["positions"] = [
        {"slug": "test-slug", "side": "yes", "price": 0.50, "qty": 2, "cost": 1.0}
    ]
    state = temp_trader.reset_state(35.0)  # default reason

    ledger = temp_trader.ledger_file.read_text()
    forfeit_rows = [line for line in ledger.splitlines() if '"event": "forfeit"' in line]
    assert len(forfeit_rows) >= 1, "forfeit event must be in ledger"

    for row in forfeit_rows:
        rec = json.loads(row)
        assert rec.get("reason") == "manual_reset", (
            f"forfeit reason must be 'manual_reset' (default), got '{rec.get('reason')}'"
        )


# ──────────────────────────────────────────────────────────────────────
# epoch_max_drawdown preservation tests
# ──────────────────────────────────────────────────────────────────────


def test_reset_state_preserves_lifetime_max_drawdown_and_resets_epoch(
    temp_trader,
):
    """reset_state sets epoch_max_drawdown=0.0 while preserving lifetime
    max_drawdown (R4: losing runs are not erased)."""
    # Arrange: set prior state with lifetime max_drawdown and epoch max_drawdown
    temp_trader.state["lifetime_realized_pnl"] = -5.5
    temp_trader.state["max_drawdown"] = 8.0
    temp_trader.state["epoch_max_drawdown"] = 4.0
    temp_trader.state["positions"] = [
        {"slug": "old", "cost": 10.0, "current_price": 0.6}
    ]

    temp_trader.reset_state(35.0)

    # Lifetime max_drawdown must be preserved (not zeroed)
    assert temp_trader.state["max_drawdown"] == 8.0, (
        f"lifetime max_drawdown must be preserved at 8.0, got {temp_trader.state['max_drawdown']}"
    )

    # epoch_max_drawdown must be reset to 0.0 (new epoch starts fresh)
    assert temp_trader.state["epoch_max_drawdown"] == 0.0, (
        f"epoch_max_drawdown must be 0.0 after reset, got {temp_trader.state['epoch_max_drawdown']}"
    )

    # Lifetime stats must survive (verified via ledger)
    ledger = temp_trader.ledger_file.read_text()
    assert '"event": "reset"' in ledger
    assert '"event": "forfeit"' in ledger


# ──────────────────────────────────────────────────────────────────────
# _try_auto_reset reason propagation test
# ──────────────────────────────────────────────────────────────────────


def test_try_auto_reset_passes_auto_reset_reason_when_gate_holds(
    temp_trader, monkeypatch
):
    """_try_auto_reset passes reason="auto_reset" to reset_state when the
    dry-run gate holds (DRY_RUN=True, POLY_CONFIRM_LIVE=False, etc.)."""
    # Arrange: drive the trader into ruin halt with a large realized loss.
    temp_trader.state["realized_pnl"] = -20.0   # beyond POLY_RUIN_REALIZED_LOSS_DOLLARS=10
    temp_trader.state["cash"] = 50.0
    temp_trader.state["trades_count"] = 3
    temp_trader.state["max_drawdown"] = 5.0
    temp_trader.state["positions"] = [{
        "slug": "forfeit-test", "side": "yes", "price": 0.5,
        "current_price": 0.5, "qty": 10, "cost": 5.0, "event_slug": "ev-forfeit",
    }]
    # Ensure epoch_id is absent so it gets derived from the state default (0 -> 1).
    temp_trader.state.pop("epoch_id", None)

    # Act: call the auto-reset path directly with the dry-run gate holding.
    monkeypatch.delenv("KALSHI_CONFIRM_LIVE", raising=False)
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "POLY_CONFIRM_LIVE", False)
    monkeypatch.setattr(temp_trader, "live_mode", False)
    assert temp_trader._try_auto_reset() is True

    # Assert: auto-reset fired — state is fresh for the new epoch.
    assert temp_trader.state.get("ruin_halted") is False, "ruin_halted should be False after auto-reset"
    assert temp_trader.state.get("cash") == 10000.0, f"cash should be 10000.0 after auto-reset, got {temp_trader.state.get('cash')}"
    # epoch_id should have been incremented (0 -> 1 since it was absent).
    assert temp_trader.state.get("epoch_id") is not None, "epoch_id should be set after auto-reset"

    # The auto_reset ledger event must carry halt_reason and the forfeit events
    # from reset_state must carry reason="auto_reset".
    temp_trader.flush_ledger()
    ledger = temp_trader.ledger_file.read_text()

    # Verify auto_reset snapshot is present
    auto_reset_rows = [line for line in ledger.splitlines() if '"event": "auto_reset"' in line]
    assert len(auto_reset_rows) >= 1, "auto_reset snapshot event must be in the ledger"

    # Verify forfeit events from reset_state carry reason="auto_reset"
    forfeit_rows = [line for line in ledger.splitlines() if '"event": "forfeit"' in line]
    assert len(forfeit_rows) >= 1, "forfeit events must be in the ledger after auto-reset"
    for row in forfeit_rows:
        rec = json.loads(row)
        assert rec.get("reason") == "auto_reset", (
            f"forfeit reason must be 'auto_reset' from auto-reset path, got '{rec.get('reason')}'"
        )

    # Verify epoch_max_drawdown was reset to 0.0 in the new state
    assert temp_trader.state.get("epoch_max_drawdown") == 0.0, (
        f"epoch_max_drawdown must be 0.0 after auto-reset, got {temp_trader.state.get('epoch_max_drawdown')}"
    )