"""Focused regressions for HEDGE_NO passive-maker classification.

HEDGE_NO brackets are always passive (signals.py:930), even under
AGGRESSIVE_FILL=true. Before the fix, trader.py classified them as taker/IOC
at placement (post_only=None -> kalshi_client sent a taker IOC) and at fill
time (_is_taker=True -> _entry_ioc=True -> released as "IOC unfilled"), so
every HEDGE_NO order leaked with 0 fills while TAKER_FAVOURITE filled.

These tests pin the shared _is_passive_maker_signal helper and both call
sites (placement + fill classification) so they cannot diverge.
"""
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import config
import local_db
import trader
from market_finder import MarketInfo
from signals import TradeSignal


@pytest.fixture(autouse=True)
def _reservation_db(monkeypatch, tmp_path):
    """Keep control and shared-exposure state real and isolated per test."""
    db = local_db.LocalDB(db_path=str(tmp_path / "shared_exposure.db"),
                          auto_sync=False)
    now = time.time()
    for venue in local_db.LocalDB.SHARED_EXPOSURE_VENUES:
        db.upsert_venue_snapshot(venue=venue, mode="dry", cash=100.0,
                                 exposure=0.0, exposures={"BTC": 0.0},
                                 source_ts=now, written_at=now)
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(trader.control.STATE, "pause_entries", False)
    return db


def _market(ticker="KXBTC15M-TEST", bracket_role="MAIN", yes_bid=94, yes_ask=95,
            no_bid=None, no_ask=None, minutes_left=8.0):
    # Mirror the repo convention: NO = complement of YES.
    if no_bid is None:
        no_bid = 100 - yes_ask
    if no_ask is None:
        no_ask = 100 - yes_bid
    return MarketInfo(
        ticker=ticker,
        series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=minutes_left),
        strike=90000.0,
        strike_type="greater",
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=no_bid,
        no_ask=no_ask,
        yes_liquidity=100,
        no_liquidity=100,
        minutes_left=minutes_left,
        bracket_role=bracket_role,
    )


def _signal(market, side="no", entry_price=41, force_taker=False):
    return TradeSignal(
        direction="NO" if side == "no" else "YES",
        side=side,
        entry_price=entry_price,
        contracts=2.0,
        dollar_risk=entry_price * 2.0 / 100.0,
        reason="passive maker test",
        market=market,
        strength=10,
        win_prob=0.99,
        force_taker=force_taker,
    )


def _cycle_harness(monkeypatch, market, sig):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(config, "ORDER_TIME_IN_FORCE", "immediate_or_cancel")
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "EXIT_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_GATES_ENABLED", False)
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    monkeypatch.setattr(config, "LLM_EVALUATION_ENABLED", False)
    monkeypatch.setattr(config, "KALSHI_RESTING_GUARD_ENABLED", False)
    monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 3)
    monkeypatch.setattr(config, "MAX_ORDERS_PER_CYCLE", 1)
    monkeypatch.setattr(config, "MIN_ORDER_GAP_SECONDS", 0)
    monkeypatch.setattr(config, "BOOTSTRAP_MAJOR_ONLY", False)
    monkeypatch.setattr(trader.paper_mode, "cash", lambda *a: 100.0)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: 100.0)
    monkeypatch.setattr(trader.paper_mode, "pnl", lambda: 0.0)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(trader, "_save_paper_positions", lambda positions: None)
    monkeypatch.setattr(trader, "find_active_markets",
                        lambda client, target_series=None: [market])
    monkeypatch.setattr(trader.se, "evaluate",
                        lambda m, cash=None, max_trade_override=None, ws=None: [sig])
    monkeypatch.setattr(trader, "_ml_model", None)
    # Cross-test isolation: the discovery cache (trader.py:2605) keyed by series
    # survives between tests, so a prior test's mutated market object would be
    # returned instead of this test's patched find_active_markets.
    trader._MARKET_DISCOVERY_CACHE.clear()

    state = trader.BotState()
    state.positions = {}
    state.position_risk = {}
    state.resting_value = {}
    state.resting_tickers = set()
    state.live_resting_orders = []
    state.last_order_time = 0.0
    state.today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(state, "_pre_trade_check", lambda *args: True)
    monkeypatch.setattr(trader, "state", state)

    client = MagicMock()
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_balance.return_value = 100.0
    client.get_market.return_value = {"expiration_value": None}
    client.place_order.return_value = {"order": {"order_id": "paper-1"}}
    return state, client


# (c) helper returns expected bools
def test_helper_hedge_no_passive_under_aggressive_fill(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    hedge = _market(bracket_role="HEDGE_NO")
    sig = _signal(hedge, side="no", entry_price=41, force_taker=False)
    assert trader._is_passive_maker_signal(sig) is True


def test_helper_non_hedge_aggressive_is_taker(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    main = _market(bracket_role="MAIN")
    sig = _signal(main, side="yes", entry_price=95, force_taker=False)
    assert trader._is_passive_maker_signal(sig) is False


def test_helper_forced_taker_is_never_passive(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    hedge = _market(bracket_role="HEDGE_NO")
    sig = _signal(hedge, side="no", entry_price=41, force_taker=True)
    assert trader._is_passive_maker_signal(sig) is False


def test_helper_maker_mode_every_non_forced_is_passive():
    main = _market(bracket_role="MAIN")
    sig = _signal(main, side="yes", entry_price=95, force_taker=False)
    old = config.AGGRESSIVE_FILL
    config.AGGRESSIVE_FILL = False
    try:
        assert trader._is_passive_maker_signal(sig) is True
    finally:
        config.AGGRESSIVE_FILL = old


# (a) HEDGE_NO under AGGRESSIVE_FILL rests as maker (post_only/GTC), never IOC-released
def test_hedge_no_aggressive_rests_as_maker_not_ioc(monkeypatch):
    # YES 55/60 -> NO 40/45; our passive NO bid at 41 rests inside the spread.
    hedge = _market(bracket_role="HEDGE_NO", yes_bid=55, yes_ask=60)
    sig = _signal(hedge, side="no", entry_price=41, force_taker=False)
    state, client = _cycle_harness(monkeypatch, hedge, sig)

    trader.cycle(client)

    # Placement used post_only=True + good_till_canceled (maker), not taker IOC.
    kwargs = client.place_order.call_args.kwargs
    assert kwargs["post_only"] is True
    assert kwargs["time_in_force"] == "good_till_canceled"

    # It rests: non-empty resting_value, no IOC release, no position yet.
    assert state.positions == {}
    assert "paper-1" in state.resting_value
    assert state.resting_value["paper-1"]["paper_maker"] is True
    assert state.resting_value["paper-1"]["entry_taker"] is False
    assert hedge.ticker in state.resting_tickers


# (a2) resting HEDGE_NO fills later when the book crosses (no fill economics change)
def test_hedge_no_resting_fills_on_cross(monkeypatch):
    hedge = _market(bracket_role="HEDGE_NO", yes_bid=55, yes_ask=60)
    sig = _signal(hedge, side="no", entry_price=41, force_taker=False)
    state, client = _cycle_harness(monkeypatch, hedge, sig)

    trader.cycle(client)
    assert "paper-1" in state.resting_value

    # Force a fresh market discovery on the next cycle so it picks up the
    # crossed book (the cycle caches markets in state.latest_markets; without
    # this reset it would reconcile against the stale pre-mutation market and
    # never see the crossing).
    state._cached_markets_ts = 0.0

    # NO ask drops to 40, crossing our resting NO bid at 41 -> fill as a maker.
    hedge.no_ask = 40
    trader.cycle(client)
    assert hedge.ticker in state.positions
    assert state.positions[hedge.ticker]["contracts"] == 2
    assert "paper-1" not in state.resting_value


# (b) non-hedge aggressive signal still takes the IOC path exactly as before
def test_non_hedge_aggressive_still_ioc_unfilled_released(monkeypatch):
    main = _market(bracket_role="MAIN", yes_bid=94, yes_ask=96)
    sig = _signal(main, side="yes", entry_price=95, force_taker=False)
    state, client = _cycle_harness(monkeypatch, main, sig)

    trader.cycle(client)

    # Placement keeps the current None defaults -> venue sends taker IOC.
    kwargs = client.place_order.call_args.kwargs
    assert kwargs["post_only"] is None
    assert kwargs["time_in_force"] is None

    # Unfilled aggressive IOC is released (not left resting).
    assert state.positions == {}
    assert state.resting_value == {}
    assert state.resting_tickers == set()