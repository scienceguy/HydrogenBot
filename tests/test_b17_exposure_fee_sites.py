"""B17: booked exposure is fee-inclusive and identical across a restart.

Four sites booked fee-free cash (contracts x price) while the rehydrate
(trader.py:367) and the confirmed-fill recorder (trader.py:658) book
fees.buy_cash_out. A position's booked risk therefore changed across a
restart by ~1c/contract - the order of the $10 bankroll caps - and
understated the exposure ceiling the gates read (trader.py:3747) and
paper cash (trader.py:3077).

Fixed sites:
- _manage_exits partial exit: the remaining contracts book buy_cash_out
- cycle() partial-fill booking: the filled portion books buy_cash_out
  from the recorded cent-grid entry_price (a resting order that fills was
  POSTED, so it pays the maker fee)
- _run_loop live position seeding: the rehydrate expression verbatim
- _pos_cost_basis legacy branch: the fill fee the buy actually pays

Also: the SIZE FLOOR log fires on the zero result, not only on
0 < n < 1.0 (sizing.py:534).
"""
import sys
import logging
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

import pytest

sys.argv = ["trader.py"]

import config
import fees
import sizing
import trader


TICKER = "KXBTC15M-26NOV15-45"


def _restart_risk(monkeypatch, booked_positions: dict) -> dict:
    """position_risk a fresh BotState rehydrates for the same records."""
    monkeypatch.setattr(trader, "_load_paper_positions",
                        lambda: {k: dict(v) for k, v in booked_positions.items()})
    return trader.BotState().position_risk


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Live-mode isolation: exits and adoption are live-only paths."""
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "EXIT_ENABLED", False)
    monkeypatch.setattr(config, "EXIT_MAKER_TAKE_PROFIT", False)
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


def test_partial_exit_books_fee_inclusive_risk_stable_across_restart(monkeypatch):
    """A partial exit re-books the remaining contracts at what the buy cost.

    Pre-fix the site booked contracts x price, so a taker position's booked
    risk dropped by the entry fee on the partial exit and jumped back by it
    on the next restart: ~1c/contract, the order of the $10 bankroll caps.
    """
    monkeypatch.setattr(config, "EXIT_ENABLED", True)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "EXIT_TAKE_PROFIT_CENTS", 3)
    monkeypatch.setattr(config, "EXIT_STOP_LOSS_CENTS", 25)
    monkeypatch.setattr(config, "EXIT_MIN_MINUTES_LEFT", 1.0)
    trader.state.positions[TICKER] = {
        "side": "yes", "entry_price": 90, "contracts": 10,
        "order_id": "sb_" + "a" * 32, "entry_taker": True,
    }
    trader.state.position_risk[TICKER] = fees.buy_cash_out(
        10, 0.90, taker=True, series="KXBTC15M")

    client = MagicMock()
    client.get_market.return_value = {
        "ticker": TICKER,
        "yes_bid_dollars": "0.95", "yes_ask_dollars": "0.96",
        "no_bid_dollars": "0.05", "no_ask_dollars": "0.06",
        "close_time": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    }
    client.sell_position.return_value = {
        "order": {"order_id": "exit-1", "status": "canceled", "fill_count_fp": "4"},
    }

    trader._manage_exits(client)

    remaining = trader.state.positions[TICKER]["contracts"]
    assert remaining == 6.0
    booked = trader.state.position_risk[TICKER]
    expected = fees.buy_cash_out(6, 0.90, taker=True, series="KXBTC15M")
    assert booked == pytest.approx(expected)
    assert booked != 6 * 90 / 100.0, "the taker entry fee must be booked"
    # A restart rehydrates the same record and must book the same exposure.
    assert _restart_risk(monkeypatch, trader.state.positions)[TICKER] == booked


def test_partial_fill_booking_survives_restart_unchanged(monkeypatch, tmp_path):
    """cycle()'s partial-fill booking and the rehydrate must agree exactly.

    Pre-fix the site booked filled x price, which is not the cent-grid value
    the rehydrate recomputes from the recorded entry_price: a fractional fill
    at 85c booked 3.825 pre-fix and 3.83 after a restart.
    """
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", tmp_path / "paper_positions.json")
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", tmp_path / "settlement_queue.json")
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_shard_balance.return_value = 100.0
    client.get_portfolio_value.return_value = 100.0
    client.get_positions.return_value = []
    # A resting maker partially filled: 10 placed, 5.50 still resting.
    client.get_orders.return_value = [{
        "order_id": "test_oid_partial_fill",
        "initial_count_fp": "10.00",
        "remaining_count_fp": "5.50",
        "fill_count_fp": "4.50",
        "yes_price_dollars": "0.8500",
        "outcome_side": "yes",
        "ticker": "KXBTC15M-TEST",
        "created_time": "2026-11-20T10:00:00Z",
    }]
    client.invalidate_markets.return_value = None
    client.get_market.return_value = {"expiration_value": None}

    mock_market = MagicMock()
    mock_market.ticker = "KXBTC15M-TEST"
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
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)

    trader.cycle(client)

    positions = dict(trader.state.positions)
    assert "KXBTC15M-TEST" in positions, "the fill should be booked as a position"
    assert positions["KXBTC15M-TEST"]["contracts"] == 4.5
    booked = trader.state.position_risk["KXBTC15M-TEST"]
    assert booked != 4.5 * 0.85, "the fee-free product must be replaced"
    # A restart rehydrates the same record and must book the same exposure.
    assert _restart_risk(monkeypatch, positions)["KXBTC15M-TEST"] == booked


def test_pos_cost_basis_legacy_books_the_fill_fee(monkeypatch):
    """Legacy average-price records book what the buy cost, not price x n.

    The legacy branch has no market_exposure_dollars, so it recomputed a
    fee-free basis: on a maker-fee series that understated the exposure
    ceiling by the venue's fill fee.
    """
    monkeypatch.setattr(fees, "_SERIES_FEES", {
        **fees._SERIES_FEES,
        "KXMAKE15M": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0},
    })
    p = {"ticker": "KXMAKE15M-X", "yes_position": 2, "yes_avg_price_dollars": "0.85",
         "no_position": 0, "no_avg_price_dollars": "0"}
    basis = trader._pos_cost_basis(p)
    assert basis == pytest.approx(
        fees.buy_cash_out(2, 0.85, taker=False, series="KXMAKE15M"))
    assert basis > 2 * 0.85, "the maker fill fee must be booked"
    # A standard series stays fee-free for a resting (maker) entry.
    p_std = {"ticker": "KXBTC15M-X", "yes_position": 2,
             "yes_avg_price_dollars": "0.85", "no_position": 0,
             "no_avg_price_dollars": "0"}
    assert trader._pos_cost_basis(p_std) == pytest.approx(2 * 0.85)


def test_size_floor_log_fires_on_the_zero_result(caplog):
    """A cap that buys ZERO lots must say so in the trail.

    Pre-fix the log fired only for 0 < n < 1.0, so a sub-$1 bankroll whose
    per-trade cap could not buy one lot looked like a silent no-trade cycle.
    """
    balance = sizing.VenueBalance(venue="kalshi", cash=0.01, exposure=0.0,
                                  total=0.01, timestamp=time.time())
    inputs = sizing.SizingInputs(
        win_prob=0.94, entry_price_cents=85, side="yes", series="KXBTC15M",
        ticker="KXBTC15M-TEST", depth_at_price=100.0, paper=False,
        aggressive_fill=False, kalshi_balance=balance,
    )
    with caplog.at_level(logging.INFO, logger="sizing"):
        result = sizing.calculate_sizing(inputs)
    assert result.size_contracts == 0, "the $0.01 bankroll cap buys no lot"
    assert "SIZE FLOOR" in caplog.text, "the zero result must be logged"
    assert "0.00 lot(s)" in caplog.text