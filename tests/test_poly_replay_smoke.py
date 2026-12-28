"""P0 smoke: synthetic dry order -> fill -> settlement -> idempotent replay.

Exercises the real PolyLocalDB write path (order logging, fill tracking,
settlement mirror) and the real PolyUSPaperTrader.check_settlements settlement
math against tmp_path DBs only. Both the pnl_ledger/bot_state ledger and the
poly_orders/poly_fills/poly_settlements mirror are private; STATE_FILE,
LEDGER_FILE and DATA_DIR are redirected, and the trader's _poly_db accessor is
pointed at the tmp PolyLocalDB. The live Poly DB
(/var/lib/hydrogenbot/superbot_local_poly_dry.db) is never opened.

The replay re-arms the settled position and runs the same settlement again:
the idempotency key must make it a duplicate (no second credit, no second
poly_settlements row) rather than a replay that double-counts.
"""
import pytest

pytest.importorskip("polymarket_us")

from unittest.mock import MagicMock, patch

import local_db
import poly_us_trader as put


QTY = 5
PRICE = 0.60
COST = QTY * PRICE  # 3.00


def _smoke_trader(tmp_path, monkeypatch):
    """Build the trader with every persistent path redirected to tmp_path."""
    ledger_db = local_db.LocalDB(db_path=str(tmp_path / "pnl_ledger.db"), auto_sync=False)
    poly_db = put.PolyLocalDB(db_path=str(tmp_path / "superbot_local_poly_dry.db"),
                             mode="dry", auto_sync=False)
    monkeypatch.setattr(put, "get_local_db", lambda path=None: ledger_db)
    monkeypatch.setattr(put, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    shared = MagicMock()
    shared.reconcile_correlated_reservations.return_value = []
    shared.upsert_venue_snapshot.return_value = True
    shared.record_order_intent.return_value = True
    shared.confirm_order_intent.return_value = True
    shared.release_correlated_reservation.return_value = True
    monkeypatch.setattr(put, "get_shared_exposure_db", lambda: shared)
    monkeypatch.setattr(put.polymarket_us_client, "health_check", lambda: True)
    monkeypatch.setattr(put.polymarket_us_client, "find_fill_by_client_order_id",
                        lambda client_id, slug: None)
    # Hermetic: neutralize emit_event (N3 durable outbox -> n8n client) so
    # check_settlements cannot start background senders or touch port 5678.
    monkeypatch.setattr(put, "emit_event", lambda *a, **k: None)

    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    with patch.object(put, "STATE_FILE", state_file), \
            patch.object(put, "LEDGER_FILE", ledger_file):
        trader = put.PolyUSPaperTrader(initial_cash=35.0, reset=True, live_mode=False)
    # The trader's own poly accessor -> the tmp PolyLocalDB (production path,
    # just redirected to the tmp DB the test created).
    monkeypatch.setattr(trader, "_poly_db", lambda: poly_db)
    return trader, ledger_db, poly_db


def _record_open_fill(poly_db, order_id, slug, side, qty, price, fee=0.0,
                     ts="2026-12-18T00:00:00+00:00"):
    """D2 order logging: resting order, then the fill that marks it filled."""
    assert poly_db.record_order({
        "id": order_id, "ts": ts, "slug": slug, "side": side, "action": "buy",
        "qty": qty, "price": price, "cost": qty * price, "fee": fee,
        "status": "resting",
    }) is True
    assert poly_db.record_fill({
        "order_id": order_id, "ts": ts, "slug": slug, "side": side,
        "action": "buy", "qty": qty, "price": price, "fee": fee,
    }) is True


def _assert_order_and_fill(poly_db, order_id, slug):
    conn = poly_db._get_conn()  # noqa: SLF001 - test reaches the same handle
    order = conn.execute(
        "SELECT side, qty, price, cost, status FROM poly_orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    assert order is not None
    assert order["side"] == "yes"
    assert order["qty"] == QTY
    assert order["price"] == PRICE
    assert order["cost"] == COST
    assert order["status"] == "filled"
    fill = conn.execute(
        "SELECT side, qty, price, order_id FROM poly_fills WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    assert fill is not None
    assert fill["side"] == "yes"
    assert fill["qty"] == QTY
    assert fill["price"] == PRICE
    assert fill["order_id"] == order_id


def _settle(trader, slug, settlement):
    """Run the production check_settlements path for one closed market."""
    with patch.object(put.polymarket_us_client, "get_market_settlement",
                      return_value={"slug": slug, "settlement": settlement}):
        trader.check_settlements({slug: {"closed": True}})


@pytest.mark.parametrize(
    "slug,settlement,expected_pnl,expected_outcome",
    [
        ("smoke-updown-15m-win", 0.95, round(QTY * 0.95 - COST, 4), 1),
        ("smoke-updown-15m-loss", 0.05, round(QTY * 0.05 - COST, 4), 0),
    ],
    ids=["yes_win", "yes_loss"],
)
def test_order_fill_settlement_smoke(tmp_path, monkeypatch, slug, settlement,
                                    expected_pnl, expected_outcome):
    """Order logged, fill tracked, settlement math credited once, replay idempotent."""
    trader, ledger_db, poly_db = _smoke_trader(tmp_path, monkeypatch)
    order_id = f"o-{slug}"

    _record_open_fill(poly_db, order_id, slug, "yes", QTY, PRICE)
    _assert_order_and_fill(poly_db, order_id, slug)

    position = {
        "slug": slug, "side": "yes", "price": PRICE, "qty": QTY, "cost": COST,
        "order_id": order_id, "unrealized_pnl": 0.0,
    }
    trader.state["positions"] = [position]
    trader.state["cash"] = 35.0 - COST
    trader.state["realized_pnl"] = 0.0

    _settle(trader, slug, settlement)

    # Settlement math from the production path: payout_per_contract * qty - cost.
    assert len(trader.state["positions"]) == 0
    assert trader.state["cash"] == round(35.0 - COST + QTY * settlement, 4)
    assert trader.state["realized_pnl"] == expected_pnl

    # Poly settlement mirror: payout/pnl/outcome/qty recorded exactly once.
    conn = poly_db._get_conn()  # noqa: SLF001 - test reaches the same handle
    rows = conn.execute(
        "SELECT side, qty, payout, pnl, outcome FROM poly_settlements WHERE slug = ?",
        (slug,),
    ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["side"] == "yes"
    assert row["qty"] == QTY
    assert row["payout"] == round(QTY * settlement, 4)
    assert row["pnl"] == expected_pnl
    assert row["outcome"] == expected_outcome

    # pnl_ledger: one idempotent row, venue/mode recorded, no double count.
    lconn = ledger_db._get_conn()  # noqa: SLF001 - test reaches the same handle
    ledger_rows = lconn.execute(
        "SELECT market_ticker, realized_pnl_dollars, venue, mode FROM pnl_ledger "
        "WHERE market_ticker = ?",
        (slug,),
    ).fetchall()
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["realized_pnl_dollars"] == expected_pnl
    assert ledger_rows[0]["venue"] == "polymarket_us"
    assert ledger_rows[0]["mode"] == "dry"

    # Replay: re-arm the position and run the same settlement again. The
    # idempotency key must make it a duplicate - no second credit, no second
    # poly_settlements row.
    trader.state["positions"] = [position]
    cash_before = trader.state["cash"]
    realized_before = trader.state["realized_pnl"]
    _settle(trader, slug, settlement)

    assert trader.state["cash"] == cash_before
    assert trader.state["realized_pnl"] == realized_before
    assert len(trader.state["positions"]) == 0
    assert lconn.execute(
        "SELECT COUNT(*) FROM pnl_ledger WHERE market_ticker = ?", (slug,)
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM poly_settlements WHERE slug = ?", (slug,)
    ).fetchone()[0] == 1