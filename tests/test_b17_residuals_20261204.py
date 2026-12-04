"""B17 residuals: the booking side of a resting order's fill, and adoption.

Two money-path-adjacent booking sites the independent review of 8243498 filed
as non-blockers:

1. cycle()'s partial-fill booking hardcoded taker=False, so a GTC
   taker-priced order that rested and later filled understated that
   position's booked exposure by the taker fee, and the rehydrate
   (trader.py:367) read the same maker default. The booking now reads the
   priced side the order was actually placed on (the entry_taker flag the
   placement path records in resting_value) and stamps it on the position
   record and the settlement-queue payload, so booked exposure is stable
   across a restart. The path is non-default (ORDER_TIME_IN_FORCE defaults
   to immediate_or_cancel, AGGRESSIVE_FILL defaults False).
2. The adoption path (trader.py:3347) wrote no position_risk at all, so an
   adopted ticker booked 0 before a restart and the fee-inclusive value
   after one. It now books the rehydrate expression verbatim - the same
   line the live seeding site carries - so a restart cannot change it.
"""
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

import pytest

sys.argv = ["trader.py"]

import config  # noqa: E402
import fees  # noqa: E402
import trader  # noqa: E402


TICKER = "KXBTC15M-26NOV15-45"
FILL_TICKER = "KXBTC15M-RESID1"


def _restart_risk(monkeypatch, booked_positions: dict) -> dict:
    """position_risk a fresh BotState rehydrates for the same records."""
    monkeypatch.setattr(trader, "_load_paper_positions",
                        lambda: {k: dict(v) for k, v in booked_positions.items()})
    return trader.BotState().position_risk


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Live-mode isolation: adoption and resting-order reconcile are live paths."""
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "EXIT_ENABLED", False)
    monkeypatch.setattr(config, "EXIT_MAKER_TAKE_PROFIT", False)
    monkeypatch.setattr(config, "STALE_ORDER_MINS", 60)
    state = trader.BotState()
    monkeypatch.setattr(trader, "state", state)
    monkeypatch.setattr(state, "positions", {})
    monkeypatch.setattr(state, "position_risk", {})
    monkeypatch.setattr(state, "resting_value", {})
    monkeypatch.setattr(state, "resting_tickers", set())
    monkeypatch.setattr(state, "last_exit_ts", {}, raising=False)
    monkeypatch.setattr(state, "llm_trade_insights", {})
    monkeypatch.setattr(trader, "_book_exit", lambda *a, **k: None)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())


def _cycle_client(monkeypatch, tmp_path):
    """The minimum cycle() scaffolding: no tradeable market, one cycle of reads."""
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_shard_balance.return_value = 100.0
    client.get_portfolio_value.return_value = 100.0
    client.get_orders.return_value = []
    client.get_positions.return_value = []
    client.invalidate_markets.return_value = None
    client.get_market.return_value = {"expiration_value": None}
    mock_market = MagicMock()
    mock_market.ticker = "KXBTC15M-RESID1"
    mock_market.yes_bid = 85
    mock_market.yes_ask = 86
    mock_market.no_bid = 14
    mock_market.no_ask = 15
    mock_market.minutes_left = 10.0
    monkeypatch.setattr(trader, "find_active_markets",
                        lambda c, target_series=None: [mock_market])
    monkeypatch.setattr(config, "BOOTSTRAP_MAJOR_ONLY", False)
    mock_db = MagicMock()
    mock_db.get_control_state.return_value = None
    mock_db.apply_settlement_pnl.return_value = True
    mock_db.get_portfolio_value.return_value = 100.0
    mock_db.get_sync_lag_stats.return_value = {"lag_ms": 0, "healthy": True}
    mock_db.maybe_nightly_maintenance.return_value = {}
    mock_db.get_latest_order_id.return_value = ""
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", tmp_path / "paper_positions.json")
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", tmp_path / "settlement_queue.json")
    return client


def test_gtc_taker_priced_partial_fill_books_the_taker_fee(monkeypatch, tmp_path):
    """A resting aggressive order that fills must book the taker fee.

    Pre-fix the site hardcoded taker=False, so the filled portion booked
    4.5 x 0.85 while the venue charged the taker fee; the position record
    carried no entry_taker, so the rehydrate agreed with the wrong value
    and the understatement survived a restart.
    """
    client = _cycle_client(monkeypatch, tmp_path)
    oid = "test_oid_gtc_taker_fill"
    trader.state.resting_value[oid] = {
        "dollars": 10 * 0.85, "ticker": FILL_TICKER, "side": "yes",
        "price": 0.85, "contracts": 10, "client_order_id": "sb_" + "a" * 32,
        "paper": False, "paper_maker": False, "entry_taker": True,
        "created_ts": time.time(),
    }
    client.get_orders.return_value = [{
        "order_id": oid,
        "initial_count_fp": "10.00",
        "remaining_count_fp": "5.50",
        "fill_count_fp": "4.50",
        "yes_price_dollars": "0.8500",
        "outcome_side": "yes",
        "ticker": FILL_TICKER,
        "time_in_force": "good_till_canceled",
        "created_time": datetime.now(timezone.utc).isoformat(),
    }]

    trader.cycle(client)

    positions = dict(trader.state.positions)
    assert positions[FILL_TICKER]["contracts"] == 4.5
    assert positions[FILL_TICKER]["entry_taker"] is True, \
        "the record must carry the priced side so the rehydrate agrees"
    booked = trader.state.position_risk[FILL_TICKER]
    assert booked == pytest.approx(fees.buy_cash_out(
        4.5, 0.85, taker=True, series="KXBTC15M"))
    assert booked != 4.5 * 0.85, "the taker fee must be booked"
    # A restart rehydrates the same record and must book the same exposure.
    assert _restart_risk(monkeypatch, positions)[FILL_TICKER] == pytest.approx(booked)
    # The settlement replay must charge the same side of the fee.
    queue = json.loads((tmp_path / "settlement_queue.json").read_text())
    payload = [q["payload"] for q in queue
               if q.get("payload", {}).get("ticker") == FILL_TICKER][0]
    assert payload["entry_was_taker"] is True


def test_adoption_books_the_same_risk_a_restart_books(monkeypatch, tmp_path):
    """An adopted ticker must not book 0 pre-restart and fee-inclusive post-restart.

    Pre-fix the adoption path wrote no position_risk entry, so the ticker's
    booked exposure was 0 until a restart recomputed it from the position
    record - paper cash, snapshot and PnL read the two different values.
    """
    client = _cycle_client(monkeypatch, tmp_path)
    client.get_positions.return_value = [{
        "ticker": TICKER,
        "position_fp": 2,
        "market_exposure_dollars": "1.80",
        "order_id": "sb_" + "a" * 32,
    }]

    trader.cycle(client)

    positions = dict(trader.state.positions)
    assert TICKER in positions, "the bot-owned exchange position is adopted"
    booked = trader.state.position_risk[TICKER]
    assert booked == pytest.approx(fees.buy_cash_out(
        2, 0.90, taker=False, series="KXBTC15M"))
    # A restart rehydrates the same record and must book the same exposure.
    assert _restart_risk(monkeypatch, positions)[TICKER] == pytest.approx(booked)