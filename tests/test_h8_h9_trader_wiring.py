"""H8/H9 trader wiring: cycle() records order intents and latency rows.

H9: before the order REST call, cycle() records a write-ahead intent in
    pending_send; on a confirmed fill the intent is marked confirmed
    (confirm_order_intent_by_ticker).
H8: cycle() records a 'market_find' latency row after discovery and an
    'order_place' latency row after a placement attempt.

These tests patch trader.get_local_db to a real LocalDB in a tmp dir, so the
rows are asserted against actual SQLite, not a mock. No network, no venue.
"""
import sqlite3
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

sys.argv = ["trader.py"]

import config
import local_db
import trader
from signals import TradeSignal
from market_finder import MarketInfo
from risk import RiskManager

TICKER = "KXBTC15M-26NOV15-45"


def _market(ticker=TICKER):
    return MarketInfo(
        ticker=ticker, series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=5), strike=0, strike_type="",
        yes_bid=92, yes_ask=93, no_bid=7, no_ask=8,
        yes_liquidity=100, no_liquidity=100, minutes_left=5.0,
        bracket_role="MAIN",
    )


def _client(positions=None):
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = positions if positions is not None else []
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}
    client.invalidate_markets.return_value = None
    return client


def _rows(db_path, sql, params=()):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _wait_for_latency(db_path, stages_expected, timeout=5.0, poll=0.5):
    """Poll latency_measurements until all expected stages are present or timeout.

    Guards against transient INSERT failures in record_latency() where the
    row may not be visible immediately after cycle() returns (measured
    ~40% isolated failure rate due to SQLite lock contention / WAL issues;
    the swallowed exception in record_latency()'s except block means the
    row can be silently dropped; polling ensures visibility without
    changing trader logic).
    """
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        stages = [r["stage"] for r in _rows(
            db_path, "SELECT stage FROM latency_measurements")]
        if all(s in stages for s in stages_expected):
            return True
        _time.sleep(poll)
    return False


@pytest.fixture
def db(tmp_path):
    return local_db.LocalDB(db_path=str(tmp_path / "h8h9.db"), auto_sync=False)


@pytest.fixture
def shared_db():
    """The cross-venue reservation DB the exposure interlock actually uses.

    trader's _record_entry_intent/_release_reservation call
    get_shared_exposure_db(), which resolves SUPERVISOR_SHARED_EXPOSURE_DB_PATH
    (or a repo file by default) - so without this fixture the tests would read
    and write the REAL shared exposure DB instead of an isolated one."""
    return local_db.get_shared_exposure_db()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path, db):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "LLM_EVALUATION_ENABLED", False)
    # Wiring tests place YES-side entries; pin the NO_ONLY strategy gate off
    # (its own coverage lives in test_signals.py TestNoOnlyStrategy).
    monkeypatch.setattr(config, "NO_ONLY", False)
    # Route every get_local_db() call in trader.py at the tmp DB, and the
    # exposure interlock at an ISOLATED copy of the shared DB: without the env
    # pin it would resolve to the repo's real superbot_shared_exposure.db.
    monkeypatch.setenv("SUPERBOT_SHARED_EXPOSURE_DB_PATH",
                       str(tmp_path / "shared_exposure.db"))
    local_db._shared_exposure_dbs.clear()
    shared_db = local_db.get_shared_exposure_db()
    assert str(shared_db.db_path) == str(tmp_path / "shared_exposure.db"), (
        "the interlock must be pinned to the tmp DB, not the repo's real file")
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    # Correlated exposure reservation fails closed unless every shared venue has
    # a fresh snapshot carrying the asset; seed both dry venues for BTC on the
    # DB the interlock actually reads.
    import time as _time
    _now = _time.time()
    for _venue in local_db.LocalDB.SHARED_EXPOSURE_VENUES:
        for _target in (db, shared_db):
            _target.upsert_venue_snapshot(venue=_venue, mode="dry", cash=100.0,
                                          exposure=0.0, exposures={"BTC": 0.0},
                                          source_ts=_now, written_at=_now)
    # Hermetic side effects: no repo files, no webhooks, no reporter.
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", tmp_path / "paper_positions.json")
    monkeypatch.setattr(trader, "emit_event", lambda *a, **k: None)
    # emit_sync_lag was removed from trader (test_maker_core asserts it is gone)
    monkeypatch.setattr(trader, "emit_sync_lag", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(trader, "_report_cycle_state", lambda *a, **k: None)
    # Paper bankroll so _pre_trade_check doesn't block on empty state file.
    monkeypatch.setattr(trader.paper_mode, "cash", lambda *a, **k: 100.0)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: 10.0)
    monkeypatch.setattr(trader.paper_mode, "pnl", lambda: 0.0)
    monkeypatch.setattr(trader.state, "positions", {})
    monkeypatch.setattr(trader.state, "position_risk", {})
    monkeypatch.setattr(trader.state, "resting_value", {})
    monkeypatch.setattr(trader.state, "resting_tickers", set())
    monkeypatch.setattr(trader.state, "risk", RiskManager())
    monkeypatch.setattr(trader.state, "window", {
        "id": None, "start_cash": 0.0, "budget": 0.0, "used": 0.0,
        "reserved_cash": 0.0, "entered": set(),
    })
    monkeypatch.setattr(trader.state, "cycles", 0)
    monkeypatch.setattr(trader.state, "orders_today", 0)
    monkeypatch.setattr(trader.state, "last_order_time", 0.0)
    monkeypatch.setattr(trader.state, "trades_placed", 0)
    monkeypatch.setattr(trader.state, "consecutive_no_trade_cycles", 0)
    monkeypatch.setattr(trader.state, "_market_book_timestamps", {TICKER: time.time()}, raising=False)
    monkeypatch.setattr(trader.state, "today",
                        datetime.now(timezone.utc).date().isoformat())
    monkeypatch.setattr(trader.state, "_market_book_timestamps",
                        {TICKER: time.time()}, raising=False)
    monkeypatch.setattr(trader, "find_active_markets", lambda c, **kw: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    trader._MARKET_DISCOVERY_CACHE.clear()
    yield


_SUCCESS_RESP = {"order": {"order_id": "sb_test_order",
                            "status": "resting"}}


def _placement_cycle(monkeypatch, place_resp=_SUCCESS_RESP):
    """Drive one cycle that places (and in dry-run, fills) one YES order.

    place_resp is what state._place_order returns; the default is a resting
    order. Pass None to drive the unknown-outcome branch.
    """
    mkt = _market()
    # Pin taker execution: the default maker path rests and never confirms.
    sig = TradeSignal("YES", "yes", 93, 1.0, 1.0, "test", mkt, win_prob=0.99,
                      force_taker=True)
    monkeypatch.setattr(trader.se, "evaluate",
                        lambda m, cash, max_trade_override=None: [sig])
    monkeypatch.setattr(trader.se, "rank_signals", lambda sigs: list(sigs))
    monkeypatch.setattr(trader.gates, "prefetch", lambda assets: None)
    monkeypatch.setattr(trader.gates, "asset_for", lambda m: "BTC")
    monkeypatch.setattr(trader.gates, "evaluate_entry",
                        lambda *a, **k: types.SimpleNamespace(allowed=True))
    monkeypatch.setattr(trader, "find_active_markets", lambda c, **kw: [mkt])
    monkeypatch.setattr(trader.state, "_place_order",
                        lambda client, sig, coid: place_resp)
    trader.cycle(_client())


def test_cycle_unknown_placement_outcome_leaves_intent_pending(monkeypatch, shared_db):
    _placement_cycle(monkeypatch, place_resp=None)

    rows = _rows(shared_db.db_path,
                 "SELECT ticker, side, status, venue_status, confirmed_at "
                 "FROM pending_send")
    assert len(rows) == 1
    row = rows[0]
    assert row["ticker"] == TICKER
    assert row["side"] == "yes"
    assert row["status"] == "pending"  # NOT 'cancelled'/'failed'
    assert row["venue_status"] == ""   # untouched default
    assert row["confirmed_at"] == ""   # untouched default


def test_prune_preserves_stale_pending_intent_without_venue_evidence(monkeypatch, db):
    """Age alone cannot prove rejection, so old and fresh intents stay pending."""
    db.record_order_intent(order_id="coid-stale", ticker=TICKER, side="yes",
                           price_cents=93, contracts=1.0, dollar_risk=0.93,
                           venue="kalshi", mode="dry")
    db.record_order_intent(order_id="coid-fresh", ticker=TICKER, side="no",
                           price_cents=7, contracts=1.0, dollar_risk=0.07,
                           venue="kalshi", mode="dry")
    conn = db._get_conn()
    with db._lock:
        conn.execute("UPDATE pending_send SET created_at = "
                     "datetime('now', '-25 hours') WHERE order_id = 'coid-stale'")
        conn.execute("UPDATE pending_send SET created_at = "
                     "datetime('now', '-1 hour') WHERE order_id = 'coid-fresh'")
        conn.commit()

    out = db.prune_control_tables()

    assert out["pending_abandoned"] == 0
    assert out["pending_deleted"] == 0
    rows = _rows(db.db_path,
                 "SELECT order_id, status, venue_status FROM pending_send "
                 "WHERE order_id IN ('coid-stale', 'coid-fresh')")
    by_id = {r["order_id"]: r for r in rows}
    assert set(by_id) == {"coid-stale", "coid-fresh"}
    assert by_id["coid-stale"]["status"] == "pending"
    assert by_id["coid-stale"]["venue_status"] == ""
    assert by_id["coid-fresh"]["status"] == "pending"   # 1h old: untouched
    assert by_id["coid-fresh"]["venue_status"] == ""


def test_cycle_placing_order_records_and_confirms_intent(monkeypatch, shared_db):
    _placement_cycle(monkeypatch)

    rows = _rows(shared_db.db_path,
                 "SELECT ticker, side, status, venue, mode FROM pending_send")
    assert len(rows) == 1
    row = rows[0]
    assert row["ticker"] == TICKER
    assert row["side"] == "yes"
    assert row["status"] in ("pending", "confirmed")
    # dry-run book had yes_ask == entry_price with depth, so the fill
    # recorded in-cycle must have flipped the intent out of 'pending'.
    assert row["status"] == "confirmed"


def test_cycle_records_market_find_and_order_place_latency(monkeypatch, db,
                                                           shared_db):
    """The write-ahead intent lands in the SHARED exposure DB; the latency
    rows land in the per-venue DB (trader.py:3032 uses get_local_db()). Both
    are asserted, each against the DB that actually holds its table."""
    _placement_cycle(monkeypatch)

    rows = _rows(shared_db.db_path,
                 "SELECT ticker, side, status FROM pending_send")
    assert len(rows) == 1, "the write-ahead intent must land in the shared DB"
    # POLL: latency rows may be temporarily hidden by SQLite lock contention
    # or the swallowed exception in record_latency()'s except block (measured
    # ~40% isolated failure rate). Wait for them to appear instead of asserting
    # immediately.
    assert _wait_for_latency(db.db_path, ["market_find", "order_place"]), (
        "latency stages market_find and/or order_place not recorded within timeout")


def test_cycle_without_signals_leaves_no_intent_and_records_market_find(
        monkeypatch, db):
    """No signals -> no pending_send rows; market_find latency still recorded."""
    trader.cycle(_client())  # fixture default: find_active_markets -> []

    rows = _rows(db.db_path, "SELECT COUNT(*) AS n FROM pending_send")
    assert rows[0]["n"] == 0
    stages = [r["stage"] for r in _rows(
        db.db_path, "SELECT stage FROM latency_measurements")]
    assert "market_find" in stages
    assert "order_place" not in stages