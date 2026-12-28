"""Focused regressions for Kalshi maker-order lifecycle and guard wiring."""
from datetime import datetime, timedelta, timezone
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import config
import control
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
    # B22 routing fix: the interlock (snapshots/intents/reservations) reads the
    # one shared exposure DB, not the trader-state DB.
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(control.STATE, "pause_entries", False)
    return db


def _market(ticker="KXBTC15M-TEST", yes_ask=95, minutes_left=8.0):
    return MarketInfo(
        ticker=ticker,
        series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=minutes_left),
        strike=90000.0,
        strike_type="greater",
        yes_bid=94,
        yes_ask=yes_ask,
        no_bid=100 - yes_ask,
        no_ask=100 - 94,
        yes_liquidity=100,
        no_liquidity=100,
        minutes_left=minutes_left,
    )


def _signal(market, force_taker=False):
    return TradeSignal(
        direction="YES", side="yes", entry_price=95, contracts=2.0,
        dollar_risk=1.90, reason="maker core test", market=market,
        strength=10, win_prob=0.99, force_taker=force_taker,
    )


def _paper_meta(market, oid="paper-1", created_ts=None):
    return oid, {
        "dollars": 1.90,
        "ticker": market.ticker,
        "side": "yes",
        "price": 0.95,
        "contracts": 2.0,
        "symbol": "BTC",
        "spot": 90450.0,
        "strike": 90000.0,
        "above_market": True,
        "paper": True,
        "paper_maker": True,
        "created_ts": created_ts if created_ts is not None else trader.time.time(),
    }


def _cycle_harness(monkeypatch, market, sig):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "EXIT_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_GATES_ENABLED", False)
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
    trader._MARKET_DISCOVERY_CACHE.clear()
    monkeypatch.setattr(trader.se, "evaluate",
                        lambda m, cash=None, max_trade_override=None, ws=None: [sig])
    monkeypatch.setattr(trader, "_ml_model", None)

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


def test_dry_maker_rests_then_trade_through_fills_exactly_once(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)

    trader.cycle(client)
    assert state.positions == {}
    assert state.resting_value["paper-1"]["paper_maker"] is True
    assert client.place_order.call_count == 1
    client.get_positions.assert_not_called()
    client.get_orders.assert_not_called()

    market.yes_ask = 95
    trader.cycle(client)
    assert state.positions[market.ticker]["contracts"] == 2
    assert state.trades_placed == 1
    assert "paper-1" not in state.resting_value
    assert client.place_order.call_count == 1

    trader.cycle(client)
    assert state.trades_placed == 1
    assert client.place_order.call_count == 1


def test_trade_through_at_placement_does_not_fabricate_immediate_maker_fill(monkeypatch):
    market = _market(yes_ask=95)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    trader.cycle(client)
    assert state.positions == {}
    assert state.resting_value["paper-1"]["paper_maker"] is True
    assert state.trades_placed == 0


def test_unfilled_forced_taker_leaves_no_local_resting_state(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market, force_taker=True)
    state, client = _cycle_harness(monkeypatch, market, sig)

    trader.cycle(client)
    assert state.positions == {}
    assert state.resting_value == {}
    assert state.resting_tickers == set()
    assert state.live_resting_orders == []


def test_aggressive_gtc_unfilled_remainder_is_not_cleaned_as_ioc(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(config, "ORDER_TIME_IN_FORCE", "good_till_canceled")
    monkeypatch.setattr(trader.gates, "prefetch", lambda assets: None)
    monkeypatch.setattr(trader.gates, "asset_for", lambda m: "BTC")
    monkeypatch.setattr(trader.gates, "evaluate_entry", lambda *a, **k: MagicMock(allowed=True))
    trader.cycle(client)
    assert state.positions == {}
    assert state.resting_value["paper-1"]["paper_maker"] is True
    assert market.ticker in state.resting_tickers


def test_positions_plus_resting_orders_respect_position_cap(monkeypatch):
    market = _market()
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    other = _market(ticker="KXBTC15M-OTHER")
    oid, meta = _paper_meta(other, oid="paper-other")
    state.resting_value[oid] = meta
    state.resting_tickers.add(other.ticker)
    monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 1)

    trader.cycle(client)
    client.place_order.assert_not_called()
    assert oid in state.resting_value


def test_stale_dry_cancel_reenters_with_fresh_coid(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    oid, meta = _paper_meta(market, created_ts=trader.time.time() - 3600)
    original = trader._coid(market.ticker, "yes", attempt=0)
    state.resting_value[oid] = meta
    state.resting_tickers.add(market.ticker)
    client.place_order.return_value = {"order": {"order_id": "paper-new"}}
    monkeypatch.setattr(config, "STALE_ORDER_MINS", 0.001)

    trader.cycle(client)
    submitted = client.place_order.call_args.kwargs["client_order_id"]
    assert submitted != original
    assert submitted == trader._coid(market.ticker, "yes", attempt=1)


def _guard_state(market):
    state = trader.BotState()
    oid = "guard-1"
    state.live_resting_orders = [{
        "order_id": oid,
        "ticker": market.ticker,
        "side": "bid",
        "outcome_side": "yes",
        "yes_price_dollars": "0.9400",
        "remaining_count": 2,
        "initial_count": 2,
    }]
    state.resting_value[oid] = {
        "dollars": 1.88,
        "ticker": market.ticker,
        "side": "yes",
        "price": 0.94,
        "symbol": "BTC",
        "spot": 90150.0,
        "strike": 90000.0,
        "above_market": True,
        "entry_yes_bid": 94,
        "entry_yes_ask": 96,
    }
    state.resting_tickers.add(market.ticker)
    return state, oid


def test_guard_uses_real_spot_age_for_adverse_cancel():
    market = _market(minutes_left=0.8)
    state, oid = _guard_state(market)
    client = MagicMock()
    with patch("crossvenue_edge.get_spot_with_age", return_value=(90050.0, 0.1)), \
            patch.object(trader.gates, "spot_for", return_value=90150.0):
        result = trader._run_kalshi_resting_guard(client, state, [market])
    assert result["cancelled"][0]["trigger"] == "spot_move"
    client.cancel_order.assert_called_once_with(oid, market_ticker=market.ticker)


def test_guard_cancels_on_stale_real_feed():
    market = _market(minutes_left=0.8)
    state, _ = _guard_state(market)
    client = MagicMock()
    with patch("crossvenue_edge.get_spot_with_age", return_value=(90150.0, 999.0)), \
            patch.object(trader.gates, "spot_for", return_value=90150.0):
        result = trader._run_kalshi_resting_guard(client, state, [market])
    assert result["cancelled"][0]["trigger"] == "feed_stale"


def test_guard_cancels_when_entries_paused():
    market = _market(minutes_left=0.8)
    state, _ = _guard_state(market)
    client = MagicMock()
    control.STATE.pause_entries = True
    try:
        with patch("crossvenue_edge.get_spot_with_age", return_value=(90150.0, 0.1)), \
                patch.object(trader.gates, "spot_for", return_value=90150.0):
            result = trader._run_kalshi_resting_guard(client, state, [market])
    finally:
        control.STATE.pause_entries = False
    assert result["cancelled"][0]["trigger"] == "halt"


def test_guard_shares_the_state_resting_lock():
    """AUDIT should-fix 5b: the guard's lock must be the state's.

    A locally created RLock is held by nobody else, so the guard thread could
    pop state.resting_value while the cycle iterated it: RuntimeError, swallowed
    by the cycle's handler, and that cycle's paper fills never evaluated.
    """
    state = trader.BotState()
    seen = {}

    class _Capture:
        def __init__(self, **kw):
            seen.update(kw)
        def evaluate(self):
            return {"checked": 0, "cancelled": []}

    with patch("resting_guard.RestingGuard", _Capture):
        trader._run_kalshi_resting_guard(MagicMock(), state, [])
    assert seen["lock"] is state.resting_lock


def test_cycle_reads_resting_orders_under_the_shared_lock():
    """The cycle-side guarantee: _paper_resting_orders snapshots resting_value
    under the state's lock, so the guard's mutation cannot resize the dict the
    cycle is iterating. Without the fix the read is unlocked and the guard's
    pop raises RuntimeError inside it; the cycle's swallow-all handler hides
    the failure and that cycle's paper fills are never evaluated."""
    state = trader.BotState()
    meta = {"dollars": 1.88, "ticker": "KXBTC15M-TEST", "side": "yes",
            "price": 0.94, "symbol": "BTC", "paper_maker": True,
            "contracts": 2, "created_ts": time.time()}
    state.resting_value["a"] = dict(meta)
    state.resting_value["target"] = dict(meta)
    lock = state.resting_lock
    acquired = []

    class _SpyLock:
        def __enter__(self):
            acquired.append(1)
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    state.resting_lock = _SpyLock()
    orders = trader._paper_resting_orders(state)
    assert acquired                      # the read took the lock
    assert len(orders) == 2
    # and a guard-side mutation under the same lock cannot tear the read
    with lock:
        state.resting_value.pop("target", None)
    state.resting_lock = lock
    assert [o["order_id"] for o in trader._paper_resting_orders(state)] == ["a"]


def test_guard_cancel_never_pops_resting_value_in_place():
    """The read sites that hold no lock (sum over resting_value.values(), the
    resting_tickers build, the exposure snapshot) are protected because the
    guard rebinds the dict instead of popping it: a reader keeps its own object."""
    market = _market(minutes_left=0.8)
    state, oid = _guard_state(market)
    client = MagicMock()
    before = state.resting_value
    with patch("crossvenue_edge.get_spot_with_age", return_value=(90050.0, 0.1)), \
            patch.object(trader.gates, "spot_for", return_value=90150.0):
        result = trader._run_kalshi_resting_guard(client, state, [market])
    assert result["cancelled"][0]["trigger"] == "spot_move"
    assert before is not state.resting_value   # copy-on-write, not an in-place pop
    assert oid not in state.resting_value


def test_resting_metadata_survives_reconcile_merge():
    market = _market()
    state, oid = _guard_state(market)
    original = dict(state.resting_value[oid])
    order = state.live_resting_orders[0]
    merged = trader._resting_order_metadata(state, order)
    assert merged is not None
    assert merged["spot"] == original["spot"]
    assert merged["entry_yes_bid"] == 94
    assert merged["entry_yes_ask"] == 96
    assert merged["dollars"] == pytest.approx(1.88)
    order["ticker"] = ""
    assert trader._resting_order_metadata(state, order)["ticker"] == market.ticker


def test_dry_outer_minimum_cash_uses_live_limit(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    monkeypatch.setattr(trader.paper_mode, "cash", lambda *a: 10.0)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 20.0)
    trader.cycle(client)
    client.place_order.assert_not_called()


def test_dry_startup_parameters_report_live_config_names(monkeypatch):
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.31)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 0.32)
    params = trader._startup_parameters(llm_active=False)
    assert params["cash_floor_pct"] == 0.31
    assert params["exposure_ceiling_pct"] == 0.32
    assert "per_trade_pct" not in params


def test_snapshot_includes_positions_and_working_order_exposure(monkeypatch):
    state = trader.BotState()
    ticker = "KXBTC15M-TEST"
    state.positions = {ticker: {"side": "yes", "contracts": 2, "entry_price": 50}}
    state.position_risk = {ticker: 1.0}
    state.resting_value = {"working-1": {"ticker": ticker, "dollars": 0.75}}
    db = MagicMock()
    db.upsert_venue_snapshot.return_value = "written"
    monkeypatch.setattr(trader, "state", state)
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    assert trader._publish_kalshi_snapshot(100.0, 1.0, ticker) is True
    exposures = db.upsert_venue_snapshot.call_args.kwargs["exposures"]
    # Real exposure is preserved; other configured assets are zero-filled so an
    # absent asset reads as zero exposure rather than missing evidence.
    assert exposures["BTC"] == 1.75
    assert set(exposures) >= {"BTC", "ETH", "SOL"}
    assert all(value == 0.0 for key, value in exposures.items() if key != "BTC")


def test_startup_retains_unresolved_reservations_without_cancelling(monkeypatch):
    db = MagicMock()
    db.reconcile_correlated_reservations.return_value = [{"order_id": "pending-1"}]
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    assert trader._retain_startup_reservations() is True
    db.reconcile_correlated_reservations.assert_called_once()
    db.cancel_order_intent.assert_not_called()
    db.release_correlated_reservation.assert_not_called()


def test_snapshot_publish_failure_blocks_sizing(monkeypatch):
    market = _market()
    sig = _signal(market)
    state = trader.BotState()
    state.window["budget"] = 100.0
    db = MagicMock()
    db.upsert_venue_snapshot.return_value = False  # the real contract: False on failure
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    allowed = state._pre_trade_check(sig, market, 100.0, 0.0, 100.0, MagicMock())
    assert allowed is False
    db.upsert_venue_snapshot.assert_called_once()


def test_atomic_reservation_failure_blocks_order(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    db = MagicMock()
    db.record_order_intent.return_value = False
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    trader.cycle(client)
    client.place_order.assert_not_called()


def test_unknown_asset_fails_closed_before_atomic_reservation(monkeypatch):
    market = _market(ticker="UNKNOWN15M-TEST")
    sig = _signal(market)
    db = MagicMock()
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    assert trader._record_entry_intent("coid-unknown", sig) is False
    db.record_order_intent.assert_not_called()


def test_explicit_rejection_releases_but_ambiguous_failure_stays_pending(monkeypatch):
    state = trader.BotState()
    db = MagicMock()
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    client = MagicMock()
    client.place_order.return_value = None
    assert state._place_order(client, _signal(_market()), "coid-reject") is None
    db.release_correlated_reservation.assert_called_once_with(
        "coid-reject", venue_status="rejected")

    db.reset_mock()
    client.place_order.side_effect = RuntimeError("ambiguous")
    client.get_orders.return_value = []
    assert state._place_order(client, _signal(_market()), "coid-unknown") is None
    db.release_correlated_reservation.assert_not_called()


def test_ws_overlay_records_actual_timestamp_in_cents_and_subscribes(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    state._cached_markets_ts = 1000.0
    state.latest_markets = [market]
    state._market_book_timestamps = {}
    monkeypatch.setattr(trader.time, "time", lambda: 1000.0)
    monkeypatch.setattr(config, "GATES_MAX_BOOK_AGE_SECONDS", 5.0)
    tick = MagicMock(
        yes_bid=0.94, yes_ask=0.96, no_bid=0.04, no_ask=0.06,
        timestamp=999.0)
    ws = MagicMock()
    ws.is_connected.return_value = True
    ws.get_ticker.return_value = tick
    monkeypatch.setattr("kalshi_ws.get_kalshi_ws", lambda: ws)
    calls = []

    def record(ticker, yes_bid_cents, no_bid_cents=None, observed_at=None):
        calls.append((ticker, yes_bid_cents, no_bid_cents, observed_at))
        return True

    monkeypatch.setattr(trader.se, "record_ws_bbo", record)
    trader.cycle(client)
    assert calls == [(market.ticker, 94, 4, 999.0)]
    ws.subscribe_ticker.assert_called_once_with([market.ticker])
    assert state._market_book_timestamps[market.ticker] == 999.0


def _run_ws_overlay(monkeypatch, market, tick):
    """Run one cycle with a fresh WS tick; return the market the overlay mutated."""
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    state._cached_markets_ts = 1000.0
    state.latest_markets = [market]
    state._market_book_timestamps = {}
    monkeypatch.setattr(trader.time, "time", lambda: 1000.0)
    monkeypatch.setattr(config, "GATES_MAX_BOOK_AGE_SECONDS", 5.0)
    ws = MagicMock()
    ws.is_connected.return_value = True
    ws.get_ticker.return_value = tick
    monkeypatch.setattr("kalshi_ws.get_kalshi_ws", lambda: ws)
    monkeypatch.setattr(trader.se, "record_ws_bbo", MagicMock(return_value=True))
    trader.cycle(client)
    return market


def test_ws_overlay_uses_real_tick_no_not_complement(monkeypatch):
    """Overlay takes NO from the tick when the tick carries a real two-sided NO quote.

    Regression: trader.py used to synthesize no_bid/no_ask as 100-YES, discarding
    the real WS NO book (kalshi_ws MarketData.no_bid/no_ask from no_bid_dollars).
    """
    market = _market(yes_ask=96)  # REST NO = 4/6 (complement of 96/94)
    # tick YES 90/92 would complement to NO 8/10, but the tick carries real NO 15/85
    tick = MagicMock(yes_bid=0.90, yes_ask=0.92, no_bid=0.15, no_ask=0.85,
                     timestamp=999.0)
    _run_ws_overlay(monkeypatch, market, tick)
    assert market.no_bid == 15
    assert market.no_ask == 85


@pytest.mark.parametrize("no_bid,no_ask", [(0.0, 0.0), (None, None)])
def test_ws_overlay_keeps_rest_no_when_tick_no_absent(monkeypatch, no_bid, no_ask):
    """Overlay leaves REST/discovery NO untouched when the tick's NO is zero/absent.

    Regression: a missing NO must not be synthesized as a complement of YES.
    """
    market = _market(yes_ask=96)  # REST NO = 4/6
    tick = MagicMock(yes_bid=0.90, yes_ask=0.92, no_bid=no_bid, no_ask=no_ask,
                     timestamp=999.0)
    _run_ws_overlay(monkeypatch, market, tick)
    assert market.no_bid == 4
    assert market.no_ask == 6


def test_ws_overlay_complement_path_unchanged_when_flag_true(monkeypatch):
    """NO_PRICE_IS_COMPLEMENT=True keeps the legacy 100-YES complement derivation."""
    monkeypatch.setattr(config, "NO_PRICE_IS_COMPLEMENT", True)
    market = _market(yes_ask=96)  # REST NO = 4/6
    # tick carries real NO 15/85, but the flag forces the complement path: 8/10
    tick = MagicMock(yes_bid=0.90, yes_ask=0.92, no_bid=0.15, no_ask=0.85,
                     timestamp=999.0)
    _run_ws_overlay(monkeypatch, market, tick)
    assert market.no_bid == 8   # 100 - yes_ask(92)
    assert market.no_ask == 10  # 100 - yes_bid(90)


def test_stale_ws_tick_is_not_overlaid_or_recorded(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    market.yes_bid = 85
    state._cached_markets_ts = 1000.0
    state.latest_markets = [market]
    state._market_book_timestamps = {}
    monkeypatch.setattr(trader.time, "time", lambda: 1000.0)
    tick = MagicMock(yes_bid=0.94, yes_ask=0.96, no_bid=0.04, timestamp=1.0)
    ws = MagicMock()
    ws.is_connected.return_value = True
    ws.get_ticker.return_value = tick
    monkeypatch.setattr("kalshi_ws.get_kalshi_ws", lambda: ws)
    record = MagicMock(return_value=True)
    monkeypatch.setattr(trader.se, "record_ws_bbo", record)
    trader.cycle(client)
    record.assert_not_called()
    assert market.yes_bid == 85
    assert market.ticker not in state._market_book_timestamps


def test_kalshi_ws_lifecycle_helpers_start_and_stop(monkeypatch):
    ws = MagicMock()
    monkeypatch.setattr("kalshi_ws.get_kalshi_ws", lambda: ws)
    assert trader._start_kalshi_ws() is ws
    ws.start.assert_called_once_with()
    trader._stop_kalshi_ws()
    ws.stop.assert_called_once_with()


def test_gate_path_passes_real_spot_and_book_timestamps(monkeypatch):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    monkeypatch.setattr(config, "MAKER_GATES_ENABLED", True)
    monkeypatch.setattr(config, "GATES_ENABLED", False)
    state._cached_markets_ts = 1000.0
    state.latest_markets = [market]
    state._market_book_timestamps = {market.ticker: 900.0}
    monkeypatch.setattr(trader.crossvenue_edge, "get_spot_with_age",
                        lambda asset: (90450.0, 0.25))
    monkeypatch.setattr(trader.time, "time", lambda: 1000.0)
    calls = []
    real_evaluate = trader.gates.evaluate_entry

    def capture(market_arg, spot_state=None, orderbook=None, **kwargs):
        calls.append((spot_state, orderbook, kwargs))
        return real_evaluate(market_arg, spot_state, orderbook, **kwargs)

    monkeypatch.setattr(trader.gates, "evaluate_entry", capture)
    trader.cycle(client)
    assert calls
    spot_state, orderbook, _ = calls[0]
    assert spot_state["spot"] == 90450.0
    assert spot_state["timestamp"] == 999.75
    assert orderbook == {"timestamp": 900.0}


def _poly_case(monkeypatch, contracts=3.0, force_taker=False, active=True):
    market = _market(ticker="KXBTC15M-POLY")
    sig = _signal(market, force_taker=force_taker)
    sig.contracts = contracts
    client = MagicMock()
    client.get_events.return_value = [{"markets": [{
        "slug": "btc-updown-15m",
        "active": active,
        "closed": not active,
        "assetPriceTerms": {
            "asset": {"symbol": "BTC"},
            "strike": {"value": 90000.0},
            "windowEnd": market.close_time.isoformat(),
        },
    }]}]
    client.get_market_book.return_value = {"marketData": {
        "bestBid": {"value": "0.94", "quantity": "10"},
        "bestAsk": {"value": "0.96", "quantity": "10"},
    }}
    client.place_maker_order.return_value = {"order_id": "poly-1"}
    monkeypatch.setattr(trader, "_poly_client", client)
    monkeypatch.setattr(config, "POLYMARKET_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    return sig, client


def test_poly_mirror_uses_active_identity_bbo_depth_and_whole_size(monkeypatch):
    sig, client = _poly_case(monkeypatch)
    trader._place_poly_order(sig)
    client.get_market_book.assert_called_once_with("btc-updown-15m")
    client.place_maker_order.assert_called_once_with(
        slug="btc-updown-15m", side="yes", price_dollars=0.95, contracts=3)


def test_poly_mirror_skips_fractional_size_instead_of_rounding_up(monkeypatch):
    sig, client = _poly_case(monkeypatch, contracts=0.5)
    trader._place_poly_order(sig)
    client.place_maker_order.assert_not_called()


def test_poly_forced_taker_does_not_become_passive_maker(monkeypatch):
    sig, client = _poly_case(monkeypatch, force_taker=True)
    trader._place_poly_order(sig)
    client.place_maker_order.assert_not_called()


def test_poly_mirror_requires_active_market_and_real_book_depth(monkeypatch):
    sig, client = _poly_case(monkeypatch, active=False)
    trader._place_poly_order(sig)
    client.place_maker_order.assert_not_called()

    sig, client = _poly_case(monkeypatch)
    client.get_market_book.return_value = {}
    trader._place_poly_order(sig)
    client.place_maker_order.assert_not_called()


def test_dry_day0_uses_paper_state_without_balance_calls_or_exports(monkeypatch, caplog):
    canary = "12345.67"
    db = MagicMock()
    db.get_day0_balance.return_value = None
    client = MagicMock()
    bridge = MagicMock()
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: float(canary))
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    monkeypatch.setattr(trader.mempalace_bridge, "get_default_bridge", lambda *a: bridge)
    with caplog.at_level("INFO", logger="trader"):
        trader._record_day0_balance(client)
    client.get_balance.assert_not_called()
    client.get_total_equity.assert_not_called()
    db.record_day0_balance.assert_called_once_with(
        "kalshi", float(canary), "kalshi paper bankroll")
    bridge.kg_add.assert_not_called()
    assert canary not in caplog.text


def test_cycle_checkpoint_excludes_absolute_pnl():
    state = trader.BotState()
    state.session_pnl = 12345.67
    payload = trader._cycle_checkpoint_payload(state)
    assert "session_pnl" not in payload
    assert "12345.67" not in str(payload)


def test_cycle_logs_and_shared_events_exclude_cash_canary(monkeypatch, caplog):
    market = _market(yes_ask=96)
    sig = _signal(market)
    state, client = _cycle_harness(monkeypatch, market, sig)
    canary = "12345.67"
    monkeypatch.setattr(trader.paper_mode, "cash", lambda *a: float(canary))
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: float(canary))
    events = []
    monkeypatch.setattr(trader, "emit_event",
                        lambda *args, **kwargs: events.append((args, kwargs)))
    with caplog.at_level("INFO", logger="trader"):
        trader.cycle(client)
    assert canary not in caplog.text
    assert canary not in str(events)


def test_halt_report_does_not_share_cash_canary(monkeypatch):
    canary = 12345.67
    events = []
    reporter = MagicMock()
    monkeypatch.setattr(trader, "_state_reporter", reporter)
    monkeypatch.setattr(trader, "emit_event",
                        lambda *args, **kwargs: events.append((args, kwargs)))
    monkeypatch.setattr(trader, "get_local_db", lambda: MagicMock())
    monkeypatch.setattr(trader.mempalace_bridge, "degraded_reason", lambda: None)
    trader._report_cycle_state(canary, [], {"halted": True, "halt_reason": "test"})
    assert str(canary) not in str(events)
    assert str(canary) not in str(reporter.report.call_args)


def test_dry_startup_balance_and_resting_seed_avoid_portfolio_calls(monkeypatch):
    canary = 12345.67
    client = MagicMock()
    state = trader.BotState()
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(trader.paper_mode, "cash", lambda *a: canary)
    assert trader._startup_balance(client) == canary
    assert trader._seed_resting_orders(client, state) == 0
    client.get_balance.assert_not_called()
    client.get_total_equity.assert_not_called()
    client.get_positions.assert_not_called()
    client.get_orders.assert_not_called()


def test_external_halt_reason_is_stable_category(monkeypatch):
    canary = "sensitive-detail-12345.67"
    events = []
    reporter = MagicMock()
    monkeypatch.setattr(trader, "_state_reporter", reporter)
    monkeypatch.setattr(trader, "emit_event",
                        lambda *args, **kwargs: events.append((args, kwargs)))
    monkeypatch.setattr(trader, "get_local_db", lambda: MagicMock())
    monkeypatch.setattr(trader.mempalace_bridge, "degraded_reason", lambda: None)
    trader._report_cycle_state(100.0, [], {"halted": True, "halt_reason": canary})
    assert canary not in str(events)
    assert canary not in str(reporter.report.call_args)
    assert reporter.report.call_args.kwargs["risk_halt_reason"] == "risk_halt"


def test_auth_failure_event_excludes_raw_error(monkeypatch):
    canary = "sensitive-auth-response"
    state = trader.BotState()
    monkeypatch.setattr(state.resilience, "is_auth_error", lambda: True)
    events = []
    monkeypatch.setattr(trader, "emit_event",
                        lambda *args, **kwargs: events.append((args, kwargs)))
    client = MagicMock()
    client.place_order.side_effect = RuntimeError(canary)
    with pytest.raises(RuntimeError):
        state._place_order(client, _signal(_market()), "coid-auth")
    assert canary not in str(events)


def test_trader_has_no_supabase_or_sync_lag_surface():
    assert not hasattr(trader, "supabase_client")
    assert not hasattr(trader, "get_raw_supabase_client")
    assert not hasattr(trader, "emit_sync_lag")


def test_sync_status_is_local_outbox_alias(monkeypatch, capsys):
    from types import SimpleNamespace
    import n8n_client
    monkeypatch.setattr(trader, "parse_args", lambda: SimpleNamespace(
        status=False, sync_status=True))
    monkeypatch.setattr(n8n_client, "outbox_metrics", lambda: {"depth": 0})
    db = MagicMock()
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(trader, "get_shared_exposure_db", lambda: db)
    trader.main()
    assert capsys.readouterr().out.strip() == '{\n  "depth": 0\n}'
    db.get_sync_lag_stats.assert_not_called()


def test_paper_mode_seed_log_excludes_balance(monkeypatch, tmp_path, caplog):
    import paper_mode
    canary = "12345.67"
    monkeypatch.setattr(paper_mode, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_mode, "_state", None)
    monkeypatch.setattr(config, "DRY_STARTING_BALANCE", float(canary))
    with caplog.at_level("INFO", logger="paper_mode"):
        paper_mode._load()
    assert canary not in caplog.text


def test_reservation_release_runs_outside_the_cycle_lock():
    """The placement property the review's should-fix 2 fixed (2026-12-04):
    the guard's reservation release is a SQLite write, so it must NOT hold the
    cycle's resting_lock - a DB write under the lock stalls the cycle at its
    snapshot under contention. Probe: while the release runs, a waiter thread
    takes the lock in ~0s; the contrast case (an RLock held by the same thread
    across a 0.5s hold) blocks the full timeout, which is the failure mode.
    The functional suites cannot see a stall, so the placement is pinned here.
    """
    market = _market(minutes_left=0.8)
    state, oid = _guard_state(market)
    client = MagicMock()
    lock = state.resting_lock
    held = threading.Event()
    entered = threading.Event()

    def _slow_release(*a, **kw):
        # stand in for the DB write: hold the lock's absence observable
        held.set()
        entered.wait(2.0)

    with patch("crossvenue_edge.get_spot_with_age", return_value=(90050.0, 0.1)), \
            patch.object(trader.gates, "spot_for", return_value=90150.0), \
            patch.object(trader, "_release_reservation", _slow_release):
        t = threading.Thread(target=trader._run_kalshi_resting_guard,
                             args=(client, state, [market]), daemon=True)
        t.start()
        assert held.wait(2.0)                 # the release is running
        got = lock.acquire(timeout=2.0)       # the cycle can still take it
        lock.release()
        entered.set()
        t.join(5.0)
    assert got, "the reservation release held the cycle's lock"

    # contrast: a plain Lock held across the same hold DOES block the same
    # thread (a plain Lock is not reentrant, unlike the RLock this once used)
    plain = threading.Lock()
    plain.acquire()
    blocked = not plain.acquire(timeout=0.5)
    plain.release()
    assert blocked


def test_drop_post_close_markets_filters_and_preserves_marketresult():
    """Unit test for trader._drop_post_close_markets (the helper cycle calls at
    the eval-list boundary before the se.evaluate loop).

    A post-close market (close_time <= now) is dropped; a future-close market
    survives; a market with no close_time is kept (unknown, not proven past);
    a naive close_time is treated as UTC; and a _MarketResult keeps its
    total_available/tradable_count/extra attributes.
    """
    from types import SimpleNamespace

    now = datetime.now(timezone.utc)
    past = _market(ticker="PAST", minutes_left=-5)
    future = _market(ticker="FUTURE", minutes_left=10)
    naive_past = _market(ticker="NAIVE-PAST", minutes_left=-1)
    naive_past.close_time = naive_past.close_time.replace(tzinfo=None)  # naive -> UTC
    no_close = SimpleNamespace(ticker="NO-CLOSE", close_time=None)
    result = trader._MarketResult([past, future, naive_past, no_close],
                                 total_available=99, tradable_count=4,
                                 extra=["hedge-sentinel"])

    kept = trader._drop_post_close_markets(result, now_utc=now)
    tickers = [m.ticker for m in kept]
    assert "PAST" not in tickers, "post-close market was not dropped"
    assert "FUTURE" in tickers, "future-close market was dropped"
    assert "NAIVE-PAST" not in tickers, "naive post-close close_time was not treated as UTC"
    assert "NO-CLOSE" in tickers, "market with no close_time was dropped (should be kept)"
    # _MarketResult attributes preserved (extra is a list in _MarketResult.__init__)
    assert isinstance(kept, trader._MarketResult)
    assert kept.total_available == 99
    assert kept.tradable_count == 4
    assert kept.extra == ["hedge-sentinel"]
    # the drop count is reported on the tape
    assert len(kept) == 2  # FUTURE + NO-CLOSE


def test_post_close_market_dropped_before_evaluation(monkeypatch):
    """Regression: a market whose close_time has passed is dropped from the eval
    list BEFORE signal evaluation, so gate5 never sees a stale book on an
    untradeable market (measured: KXCRYPTOLEAD15M-26DEC261130-ETH lingered
    ~68s past its 16:30:00 UTC close, 16 gate5 hard blocks, zero trades lost).

    Exercises trader._drop_post_close_markets, the helper cycle calls at the
    eval-list boundary (trader.py, right after the market list is assembled and
    before the se.evaluate loop at ~4218). A post-close market must never reach
    the signal evaluator; a future-close market must.
    """
    post_close = _market(ticker="KXBTC15M-PAST", minutes_left=-5)  # close in past
    future = _market(ticker="KXBTC15M-FUTURE", minutes_left=10)     # close in future
    # _cycle_harness sets up the config/paper_mode/state plumbing; we then swap
    # in a cached eval list containing both markets with a fresh cache stamp so
    # the cycle uses it directly (no finder call, no discovery-cache interference).
    state, client = _cycle_harness(monkeypatch, future, _signal(future))
    state._cached_markets_ts = time.time()
    state.latest_markets = [post_close, future]
    calls = []

    def recording_evaluate(m, cash=None, max_trade_override=None, ws=None):
        calls.append(m.ticker)
        return []

    monkeypatch.setattr(trader.se, "evaluate", recording_evaluate)
    trader.cycle(client)
    assert "KXBTC15M-PAST" not in calls, "post-close market reached signal evaluation"
    assert "KXBTC15M-FUTURE" in calls, "future-close market was dropped from eval list"
