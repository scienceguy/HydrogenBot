#!/usr/bin/env python3
"""GAP63-09: Unit tests for scripts/e2e_smoke.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests focus on pillars 2, 3, 4, 6, 7
(check_pillar_2_outbox, check_pillar_3_control_lane, check_pillar_4_agent_bus,
check_pillar_6_kalshi_e2e, check_pillar_7_poly_e2e) plus supporting symbols
(_signed_row, _MockN8n, run_all).
"""

import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import e2e_smoke as es  # noqa: E402


# =====================================================================
# Minimal LocalDB stand-in
# =====================================================================

class _MockDB:
    """Minimal LocalDB stand-in for outbox/control roundtrip tests."""

    def __init__(self):
        self.events = []
        self.sent = set()
        self._next_id = 1
        self.control_state = {}
        self.control_rows = []

    def insert_outbox_event(self, event_type, payload, delivery_class="critical", event_id=None):
        row_id = self._next_id
        self._next_id += 1
        self.events.append({
            "id": row_id, "event_type": event_type, "payload": payload,
            "delivery_class": delivery_class, "event_id": event_id,
        })
        return row_id

    def get_pending_outbox_events(self):
        return [e for e in self.events if e["id"] not in self.sent]

    def get_outbox_depth_stats(self):
        pending = self.get_pending_outbox_events()
        return {
            "outbox_depth": len(pending),
            "pending:critical": sum(1 for e in pending if e["delivery_class"] == "critical"),
        }

    def mark_outbox_sent(self, row_id):
        self.sent.add(row_id)
        return True

    def get_outbox_stats(self):
        return {"sent:critical": 1}

    def set_control_state(self, key, value):
        self.control_state[key] = value

    def get_control_state(self, key):
        return self.control_state.get(key)

    def enqueue_control_command(self, command, agent_id, nonce, ts, body, sig):
        self.control_rows.append((command, agent_id, nonce, ts, body, sig))
        return len(self.control_rows)

    def upsert_venue_snapshot(self, venue, mode, cash, exposure, exposures,
                              source_ts, written_at):
        pass

    @property
    def db_path(self):
        return "/tmp/smoke_test.db"


# =====================================================================
# Pillar 2: durable signed outbox
# =====================================================================

class TestPillar2Outbox:
    """check_pillar_2_outbox(db): insert -> pending -> mark_sent -> depth 0."""

    def test_full_roundtrip(self):
        db = _MockDB()
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is True
        assert name == "2 durable signed outbox"
        assert "pending -> sent roundtrip ok" in detail

    def test_insert_returns_none(self):
        db = _MockDB()
        db.insert_outbox_event = lambda *a, **k: None
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is False
        assert "returned None" in detail

    def test_event_not_pending(self):
        db = _MockDB()
        db.get_pending_outbox_events = lambda: []
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is False
        assert "not returned as pending" in detail

    def test_mark_sent_fails(self):
        db = _MockDB()
        db.mark_outbox_sent = lambda row_id: False
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is False
        assert "mark_outbox_sent failed" in detail

    def test_depth_not_drained(self):
        db = _MockDB()
        db.get_outbox_depth_stats = lambda: {"outbox_depth": 1, "pending:critical": 1}
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is False
        assert "depth not drained" in detail

    def test_sent_stats_missing(self):
        db = _MockDB()
        db.get_outbox_stats = lambda: {}
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is False
        assert "sent:critical missing" in detail


# =====================================================================
# Pillar 3: control lane
# =====================================================================

class TestPillar3ControlLane:
    """check_pillar_3_control_lane(db): pause -> applied -> resume -> applied."""

    def _run_with_drain(self, db, fake_drain):
        saved_pause = es.control.STATE.pause_entries
        saved_emit = es.emit.emit_event
        saved_drain = es.control.drain_and_apply
        try:
            es.control.drain_and_apply = fake_drain
            es.emit.emit_event = lambda *a, **kw: None
            es.control.STATE.pause_entries = False
            return es.check_pillar_3_control_lane(db)
        finally:
            es.control.drain_and_apply = saved_drain
            es.control.STATE.pause_entries = saved_pause
            es.emit.emit_event = saved_emit

    def test_pause_and_resume(self):
        db = _MockDB()

        def fake_drain(db, risk_halted=False):
            if not es.control.STATE.pause_entries:
                es.control.STATE.pause_entries = True
                db.set_control_state("pause_entries", {"paused": True})
            else:
                es.control.STATE.pause_entries = False
                db.set_control_state("pause_entries", {"paused": False})
            return [{"status": "applied"}]

        name, ok, detail = self._run_with_drain(db, fake_drain)
        assert ok is True
        assert name == "3 control lane"
        assert "pause -> applied + persisted; resume -> applied" in detail

    def test_pause_not_applied(self):
        db = _MockDB()

        def fake_drain(db, risk_halted=False):
            return []

        name, ok, detail = self._run_with_drain(db, fake_drain)
        assert ok is False
        assert "pause_entries not applied" in detail

    def test_pause_state_not_persisted(self):
        db = _MockDB()

        def fake_drain(db, risk_halted=False):
            es.control.STATE.pause_entries = True
            return [{"status": "applied"}]

        name, ok, detail = self._run_with_drain(db, fake_drain)
        assert ok is False
        assert "pause state not persisted" in detail


# =====================================================================
# Pillar 4: agent bus push
# =====================================================================

class TestPillar4AgentBus:
    """check_pillar_4_agent_bus(): push -> delivered once; replay -> duplicate."""

    def _run_with_bus_mocks(self, duplicate_on_replay=True):
        fired = []
        last_id = [None]
        handler_ref = [None]

        class MockReceiver:
            def __init__(self, identity, handler):
                self.identity = identity
                self.handler = handler
                handler_ref[0] = handler

        class MockServer:
            def __init__(self, receiver, port=0):
                pass
            def start(self):
                return 12345
            def stop(self):
                pass

        def fake_envelope(to_agent, body, from_agent, message_id):
            return {"to_agent": to_agent, "body": body, "from_agent": from_agent,
                    "message_id": message_id}

        def fake_post_envelope(env, port, timeout):
            if env.get("message_id") == last_id[0]:
                if duplicate_on_replay:
                    return {"ok": True, "duplicate": True}
                return {"ok": True}
            last_id[0] = env.get("message_id")
            if handler_ref[0]:
                handler_ref[0](env)
            return {"ok": True}

        with patch.object(es.agent_bus, "BusReceiver", MockReceiver), \
             patch.object(es.agent_bus, "BusServer", MockServer), \
             patch.object(es.agent_bus, "envelope", fake_envelope), \
             patch.object(es.agent_bus, "post_envelope", fake_post_envelope):
            return es.check_pillar_4_agent_bus(), fired

    def test_first_push_delivered_once(self):
        (name, ok, detail), _ = self._run_with_bus_mocks(duplicate_on_replay=True)
        assert ok is True
        assert name == "4 agent bus push"
        assert "delivered exactly once" in detail

    def test_replay_flagged_duplicate(self):
        (name, ok, detail), _ = self._run_with_bus_mocks(duplicate_on_replay=True)
        assert ok is True
        assert "delivered exactly once" in detail

    def test_dedup_not_merged_skips(self):
        (name, ok, detail), _ = self._run_with_bus_mocks(duplicate_on_replay=False)
        assert ok is True
        assert "SKIP: H12 message_id dedup not merged" in detail

    def test_first_push_fails(self):
        class MockReceiver:
            def __init__(self, identity, handler):
                self.handler = handler

        class MockServer:
            def __init__(self, receiver, port=0):
                pass
            def start(self):
                return 12345
            def stop(self):
                pass

        def fake_envelope(to_agent, body, from_agent, message_id):
            return {"to_agent": to_agent, "body": body, "from_agent": from_agent,
                    "message_id": message_id}

        def fake_post_envelope(env, port, timeout):
            return {"ok": False, "error": "connection refused"}

        with patch.object(es.agent_bus, "BusReceiver", MockReceiver), \
             patch.object(es.agent_bus, "BusServer", MockServer), \
             patch.object(es.agent_bus, "envelope", fake_envelope), \
             patch.object(es.agent_bus, "post_envelope", fake_post_envelope):
            name, ok, detail = es.check_pillar_4_agent_bus()

        assert ok is False
        assert "first push failed" in detail


# =====================================================================
# Pillar 6: kalshi e2e
# =====================================================================

class TestPillar6Kalshi:
    """check_pillar_6_kalshi_e2e(db): 3 dry-run cycles order->fill->settle."""

    def _setup_kalshi_mocks(self):
        """Pre-populate sys.modules with mocks so pillar-6's `import trader`
        etc. get mocks instead of real modules. Returns teardown callable."""
        st = SimpleNamespace(
            positions={}, position_risk={}, resting_value={}, resting_tickers=set(),
            live_resting_orders=[], risk=None,
            window={"id": None, "start_cash": 0.0, "budget": 0.0, "used": 0.0,
                    "reserved_cash": 0.0, "entered": set()},
            cycles=0, orders_today=0, last_order_time=0.0, trades_placed=0,
            consecutive_no_trade_cycles=0, session_pnl=0.0, settled_since={},
            today=time.strftime("%Y-%m-%d"),
        )

        trader_mock = MagicMock()
        trader_mock.PAPER_POSITIONS_FILE = Path("/tmp/smoke_paper.json")
        trader_mock.state = st
        trader_mock._MARKET_DISCOVERY_CACHE = {}
        trader_mock.cycle = MagicMock()

        signals_mock = MagicMock()
        mf_mock = MagicMock()
        risk_mock = MagicMock()
        risk_mock.RiskManager = MagicMock

        for mod_name, mod in (("trader", trader_mock), ("signals", signals_mock),
                              ("market_finder", mf_mock), ("risk", risk_mock)):
            sys.modules[mod_name] = mod

        saved_drain = es.control.drain_and_apply
        saved_mockn8n = es._MockN8n
        saved_signed_row = es._signed_row
        saved_pnl_keys = es._pnl_ledger_keys
        saved_scalar = es._scalar
        saved_pending_count = es._pending_outbox_count
        saved_control_inbox_rows = es._control_inbox_rows

        def fake_drain(db, risk_halted=False, positions=None, source=None):
            es.control.STATE.pause_entries = False
            db.set_control_state("pause_entries", {"paused": False})
            return [{"status": "applied"}]

        es.control.drain_and_apply = fake_drain

        class FakeN8n:
            def __init__(self):
                self.received = []
                self.port = 12345
            def __enter__(self):
                self.received = [
                    ("/api/events", json.dumps({"type": "order.placed",
                             "payload": {"order_id": "sb_e2e_kalshi_1"}}), "k1"),
                    ("/api/events", json.dumps({"type": "order.filled",
                             "payload": {"order_id": "sb_e2e_kalshi_1"}}), "k2"),
                    ("/api/events", json.dumps({"type": "position.settled",
                             "payload": {"order_id": "sb_e2e_kalshi_1"}}), "k3"),
                    ("/api/webhook", json.dumps({"type": "control.applied",
                             "payload": {"order_id": "sb_e2e_kalshi_1"}}), "k4"),
                    ("/api/webhook", json.dumps({"action": "settlement",
                             "order_id": "sb_e2e_kalshi_1"}), "k5"),
                ]
                return self
            def __exit__(self, *a):
                return False

        es._MockN8n = FakeN8n
        es._signed_row = lambda db, command, agent_id="operator", payload=None, \
            nonce=None, ts_offset_ms=0: \
            (1, int(time.time() * 1000), nonce or uuid.uuid4().hex, "{}")

        # _pnl_ledger_keys: empty before settlement, row after
        pnl_state = [False]
        es._pnl_ledger_keys = lambda db, like: \
            ([("settle:KXBTC15M-26NOV15-45:sb_e2e_kalshi_1", 1.50)]
             if pnl_state[0] else [])

        # _scalar: mock DB query results for orders/pending_send checks
        scalar_results = [1, 1, "confirmed"]
        es._scalar = lambda db, sql, params=(): scalar_results.pop(0) if scalar_results else 0

        # _pending_outbox_count: >0 after cycle 1, 0 after drain
        pending_checks = [2, 0, 0]
        es._pending_outbox_count = lambda db: pending_checks.pop(0) if pending_checks else 0

        # _control_inbox_rows: return the three applied control commands
        es._control_inbox_rows = lambda db, nonces=None: [
            ("pause_entries", "applied", '{"paused": true}'),
            ("resume_entries", "applied", '{"paused": false}'),
            ("request_status", "applied", json.dumps({
                "status": {
                    "positions_open": 0,
                    "risk_halted": False,
                    "caps": {"max_trade_dollars": 50.0},
                    "control": {"pause_entries": False}
                }
            })),
        ]

        def teardown():
            for mod in ("trader", "signals", "market_finder", "risk"):
                sys.modules.pop(mod, None)
            es.control.drain_and_apply = saved_drain
            es._MockN8n = saved_mockn8n
            es._signed_row = saved_signed_row
            es._pnl_ledger_keys = saved_pnl_keys
            es._scalar = saved_scalar
            es._pending_outbox_count = saved_pending_count
            es._control_inbox_rows = saved_control_inbox_rows

        return trader_mock, st, teardown, pnl_state

    def _make_kalshi_fake_cycle(self, cycle_count, st, db, pnl_state):
        """Build a fake trader.cycle that simulates the 3-cycle lifecycle."""
        def fake_cycle(client):
            cycle_count[0] += 1
            if cycle_count[0] == 1:
                st.positions = {"KXBTC15M-26NOV15-45": {"side": "no",
                                                       "contracts": 1, "cost": 0.93}}
                db.insert_outbox_event("order.placed", json.dumps(
                    {"ticker": "KXBTC15M-26NOV15-45"}))
                db.insert_outbox_event("order.filled", json.dumps(
                    {"ticker": "KXBTC15M-26NOV15-45"}))
            elif cycle_count[0] == 2:
                es.control.STATE.pause_entries = True
                db.set_control_state("pause_entries", {"paused": True})
                pnl_state[0] = True  # settlement now recorded
                st.positions = {}
                db.insert_outbox_event("position.settled", json.dumps(
                    {"ticker": "KXBTC15M-26NOV15-45"}))
            # cycle 3: no change
        return fake_cycle

    def test_three_cycles_ok(self, monkeypatch, tmp_path):
        db = _MockDB()
        trader_mock, st, teardown, pnl_state = self._setup_kalshi_mocks()
        try:
            cycle_count = [0]
            trader_mock.cycle.side_effect = self._make_kalshi_fake_cycle(
                cycle_count, st, db, pnl_state)

            name, ok, detail = es.check_pillar_6_kalshi_e2e(db)
            assert ok is True, f"pillar 6 failed: {detail}"
            assert "3 cycles ok" in detail
            assert cycle_count[0] == 3
        finally:
            teardown()

    def test_cycle1_no_position(self, monkeypatch, tmp_path):
        db = _MockDB()
        trader_mock, st, teardown, _ = self._setup_kalshi_mocks()
        try:
            trader_mock.cycle = MagicMock()  # does nothing - no position booked

            name, ok, detail = es.check_pillar_6_kalshi_e2e(db)
            assert ok is False
            assert "cycle 1 did not book" in detail
        finally:
            teardown()

    def test_double_settle(self, monkeypatch, tmp_path):
        db = _MockDB()
        trader_mock, st, teardown, pnl_state = self._setup_kalshi_mocks()
        try:
            cycle_counter = [0]
            def fake_cycle(client):
                cycle_counter[0] += 1
                if cycle_counter[0] == 1:
                    st.positions = {"KXBTC15M-26NOV15-45": {"side": "no",
                                                           "contracts": 1, "cost": 0.93}}
                    db.insert_outbox_event("order.placed", json.dumps({}))
                    db.insert_outbox_event("order.filled", json.dumps({}))
                elif cycle_counter[0] == 2:
                    es.control.STATE.pause_entries = True
                    db.set_control_state("pause_entries", {"paused": True})
                    pnl_state[0] = True
                    # positions NOT cleared -> double settle detected

            trader_mock.cycle.side_effect = fake_cycle

            name, ok, detail = es.check_pillar_6_kalshi_e2e(db)
            assert ok is False
            assert "settled position still open after cycle 2" in detail
        finally:
            teardown()


# =====================================================================
# Pillar 7: poly e2e
# =====================================================================

class TestPillar7Poly:
    """check_pillar_7_poly_e2e(db): 3 dry-run cycles order->fill->settle."""

    def _setup_poly_mocks(self):
        """Pre-populate sys.modules with mocks for pillar-7's imports.
        Returns (poly_mock, pm_mock, cve_mock, teardown)."""
        poly_mock = MagicMock()
        poly_mock.DATA_DIR = None
        poly_mock.STATE_FILE = None
        poly_mock.LEDGER_FILE = None
        poly_mock._mp_bridge = None
        poly_mock._bbo_for_slug = None
        poly_mock.Path = Path

        pm_mock = MagicMock()
        pm_mock.health_check = lambda: True
        pm_mock._get_client = lambda: None
        pm_mock._get_authenticated_client = lambda: None
        pm_mock.get_market_settlement = lambda slug: {"slug": slug, "settlement": 0.0}
        pm_mock.get_market_book = lambda slug: {
            "slug": slug, "bids": [{"price": 0.15, "size": 100}],
            "asks": [{"price": 0.17, "size": 100}]}
        poly_mock.polymarket_us_client = pm_mock

        cve_mock = MagicMock()
        cve_mock.get_cached_spot = lambda symbol: 100000.0
        cve_mock.get_cached_vol = lambda symbol: 0.5

        sys.modules["poly_us_trader"] = poly_mock
        sys.modules["crossvenue_edge"] = cve_mock

        saved_drain = es.control.drain_and_apply
        saved_mockn8n = es._MockN8n
        saved_signed_row = es._signed_row
        saved_pnl_keys = es._pnl_ledger_keys
        saved_pending_count = es._pending_outbox_count

        def fake_drain(db, risk_halted=False, positions=None, source=None):
            es.control.STATE.pause_entries = False
            db.set_control_state("pause_entries", {"paused": False})
            return [{"status": "applied"}]

        es.control.drain_and_apply = fake_drain

        class FakeN8n:
            def __init__(self):
                self.received = []
                self.port = 12345
            def __enter__(self):
                self.received = [
                    ("/api/events", json.dumps({"type": "order.placed",
                             "payload": {"slug": "e2e-poly-favorite-above-50k"}}), "k1"),
                    ("/api/events", json.dumps({"type": "order.filled",
                             "payload": {"slug": "e2e-poly-favorite-above-50k"}}), "k2"),
                    ("/api/events", json.dumps({"type": "position.settled",
                             "payload": {"slug": "e2e-poly-favorite-above-50k"}}), "k3"),
                ]
                return self
            def __exit__(self, *a):
                return False

        es._MockN8n = FakeN8n
        es._signed_row = lambda db, command, agent_id="operator", payload=None, \
            nonce=None, ts_offset_ms=0: \
            (1, int(time.time() * 1000), nonce or uuid.uuid4().hex, "{}")

        # Mock _pnl_ledger_keys to return a settlement ledger row
        es._pnl_ledger_keys = lambda db, like: [
            ("poly_settle:e2e-poly-favorite-above-50k:order1", 1.50)
        ]
        # _pending_outbox_count: >0 after cycle 1, 0 after drain
        pending_checks = [2, 0]
        es._pending_outbox_count = lambda db: pending_checks.pop(0) if pending_checks else 0

        def teardown():
            for mod in ("poly_us_trader", "crossvenue_edge"):
                sys.modules.pop(mod, None)
            es.control.drain_and_apply = saved_drain
            es._MockN8n = saved_mockn8n
            es._signed_row = saved_signed_row
            es._pnl_ledger_keys = saved_pnl_keys
            es._pending_outbox_count = saved_pending_count

        return poly_mock, pm_mock, cve_mock, teardown

    def _make_trader_obj(self, cycle_count, db):
        """Create a trader object whose cycle() simulates the 3-cycle lifecycle
        and inserts outbox events so the pending-outbox check passes."""
        obj = MagicMock()
        obj.state = {"positions": [], "realized_pnl": 0.0, "cash": 35.0}

        def fake_cycle():
            cycle_count[0] += 1
            if cycle_count[0] == 1:
                obj.state["positions"] = [{"slug": "e2e-poly-favorite-above-50k"}]
                obj.state["realized_pnl"] = 0.0
                db.insert_outbox_event("order.placed", json.dumps(
                    {"slug": "e2e-poly-favorite-above-50k"}))
                db.insert_outbox_event("order.filled", json.dumps(
                    {"slug": "e2e-poly-favorite-above-50k"}))
            elif cycle_count[0] == 2:
                obj.state["positions"] = []
                obj.state["realized_pnl"] = 1.50
                db.insert_outbox_event("position.settled", json.dumps(
                    {"slug": "e2e-poly-favorite-above-50k"}))

        obj.cycle = MagicMock(side_effect=fake_cycle)
        obj.scan_markets = MagicMock(return_value=[
            {"slug": "e2e-poly-favorite-above-50k", "question": "BTC above 50k?",
             "category": "crypto", "closed": False,
             "outcomePrices": ["0.15", "0.85"],
             "assetPriceTerms": {
                 "asset": {"symbol": "BTC"},
                 "strike": {"value": 102500},
                 "windowEnd": "2027-01-01T00:00:00Z",
                 "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW"},
             "eventSlug": "e2e-poly-event"}])
        obj.preview_order = MagicMock(return_value=True)
        return obj

    def test_three_cycles_ok(self, monkeypatch, tmp_path):
        db = _MockDB()
        poly_mock, pm_mock, cve_mock, teardown = self._setup_poly_mocks()
        try:
            cycle_count = [0]
            trader_obj = self._make_trader_obj(cycle_count, db)
            poly_mock.PolyUSPaperTrader = MagicMock(return_value=trader_obj)

            name, ok, detail = es.check_pillar_7_poly_e2e(db)
            assert ok is True, f"pillar 7 failed: {detail}"
            assert "3 cycles ok" in detail
            assert cycle_count[0] == 3
        finally:
            teardown()

    def test_cycle1_no_position(self, monkeypatch, tmp_path):
        db = _MockDB()
        poly_mock, pm_mock, cve_mock, teardown = self._setup_poly_mocks()
        try:
            trader_obj = MagicMock()
            trader_obj.state = {"positions": [], "realized_pnl": 0.0, "cash": 35.0}
            trader_obj.cycle = MagicMock()  # does nothing
            trader_obj.scan_markets = MagicMock(return_value=[
                {"slug": "e2e-poly-favorite-above-50k", "closed": False,
                 "outcomePrices": ["0.15", "0.85"],
                 "assetPriceTerms": {"asset": {"symbol": "BTC"},
                                     "strike": {"value": 102500},
                                     "windowEnd": "2027-01-01T00:00:00Z",
                                     "marketType": "X"},
                 "eventSlug": "e2e-poly-event"}])
            trader_obj.preview_order = MagicMock(return_value=True)
            poly_mock.PolyUSPaperTrader = MagicMock(return_value=trader_obj)

            name, ok, detail = es.check_pillar_7_poly_e2e(db)
            assert ok is False
            assert "cycle 1 did not book" in detail
        finally:
            teardown()


# =====================================================================
# _signed_row
# =====================================================================

class TestSignedRow:
    def test_signed_row_shape(self):
        db = _MockDB()
        row_id, ts, nonce, body = es._signed_row(db, "pause_entries", agent_id="operator",
                                                 payload={"reason": "x1 smoke"})
        assert row_id == 1
        assert isinstance(ts, int)
        assert isinstance(nonce, str) and len(nonce) > 0
        assert "pause_entries" in body
        assert "x1 smoke" in body
        assert len(db.control_rows) == 1
        assert db.control_rows[0][0] == "pause_entries"


# =====================================================================
# run_all
# =====================================================================

class TestRunAll:
    def test_run_all_structure(self):
        results = es.run_all()
        assert isinstance(results, list)
        assert len(results) > 0
        for pillar, ok, detail in results:
            assert isinstance(pillar, str)
            assert isinstance(ok, bool)
            assert isinstance(detail, str)
