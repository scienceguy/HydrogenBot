#!/usr/bin/env python3
"""GAP103-18: extended audit tests for scripts/e2e_smoke.py.

Covers the six dispatch symbols' edge behavior and integration paths that
GAP63-09 (mocked pillars 2/3/4/6/7) and GAP52-05 (helpers + pillar 1 shape)
do not reach:

  * check_pillar_1_webhook_auth: every refusal branch with a patched
    verify_request (valid rejected, tampered body verified, bad signature
    verified, replay verified twice) plus the real sign/verify happy path.
  * check_pillar_2_outbox: a real LocalDB roundtrip (insert -> pending ->
    mark sent -> depth 0 -> sent:critical) rather than a mock.
  * check_pillar_3_control_lane: a real LocalDB + real control.drain_and_apply
    with signed pause/resume rows, plus the finally-restore path when the
    drain raises (STATE and emit restored, exception propagates).
  * check_pillar_4_agent_bus: the real loopback BusServer/BusReceiver/
    post_envelope (unique delivery twice, message_id dedup, wrong recipient
    rejected without a handler call).
  * check_pillar_5_local_db: a real LocalDB order+signal roundtrip and the
    non-dict sync-status failure branch.
  * check_pillar_6_kalshi_e2e: the control/status and mock-event failure
    branches (drain not applied, missing control.applied, malformed
    request_status result) with the same mocked scaffold GAP63-09 uses.

Pure/mocked fixtures: temporary LocalDBs and a 127.0.0.1 bus only. No live
network, keys, services, or production source edits. The only loopback socket
is the agent bus the pillar itself uses.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "e2e_smoke.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import e2e_smoke as es  # noqa: E402

TICKER = "KXBTC15M-26NOV15-45"
ORDER_ID = "sb_e2e_kalshi_1"


@pytest.fixture(autouse=True)
def _webhook_secret(monkeypatch):
    """The smoke's own secret, wired the same way run_all() wires it."""
    monkeypatch.setattr(es.config, "SUPERBOT_WEBHOOK_SECRET", es.WEBHOOK_SECRET)
    monkeypatch.setenv("SUPERBOT_WEBHOOK_SECRET_OPERATOR", es.WEBHOOK_SECRET)
    yield


def _real_db(tmp_path):
    from local_db import LocalDB

    return LocalDB(db_path=str(tmp_path / "smoke.db"), auto_sync=False)


# =====================================================================
# Pillar 1: webhook auth envelope refusal branches
# =====================================================================

class TestPillar1AuthEdges:
    def test_happy_path_real_sign_and_replay_refusal(self):
        name, ok, detail = es.check_pillar_1_webhook_auth()
        assert ok is True, detail
        assert name == "1 webhook auth envelope"
        assert "replay refused" in detail

    def test_valid_request_rejected(self, monkeypatch):
        real = es.n8n_webhook_auth.verify_request

        def fake(ts, nonce, body, sig, store=None):
            return False, "forced reject"

        monkeypatch.setattr(es.n8n_webhook_auth, "verify_request", fake)
        name, ok, detail = es.check_pillar_1_webhook_auth()
        assert ok is False
        assert "valid request rejected" in detail

    def test_tampered_body_verified(self, monkeypatch):
        def fake(ts, nonce, body, sig, store=None):
            return True, ""

        monkeypatch.setattr(es.n8n_webhook_auth, "verify_request", fake)
        name, ok, detail = es.check_pillar_1_webhook_auth()
        assert ok is False
        assert "tampered body verified" in detail

    def test_invalid_signature_verified(self, monkeypatch):
        real = es.n8n_webhook_auth.verify_request

        def fake(ts, nonce, body, sig, store=None):
            if sig == "0" * 64:
                return True, ""
            return real(ts, nonce, body, sig)

        monkeypatch.setattr(es.n8n_webhook_auth, "verify_request", fake)
        name, ok, detail = es.check_pillar_1_webhook_auth()
        assert ok is False
        assert "invalid signature verified" in detail

    def test_replay_verified_twice(self, monkeypatch):
        real = es.n8n_webhook_auth.verify_request

        def fake(ts, nonce, body, sig, store=None):
            if store is not None:
                # simulate a broken dedup: the second verify passes
                return True, ""
            return real(ts, nonce, body, sig)

        monkeypatch.setattr(es.n8n_webhook_auth, "verify_request", fake)
        name, ok, detail = es.check_pillar_1_webhook_auth()
        assert ok is False
        assert "replayed nonce verified twice" in detail


# =====================================================================
# Pillar 2: durable signed outbox on a real LocalDB
# =====================================================================

class TestPillar2OutboxRealDB:
    def test_roundtrip_marks_the_event_sent(self, tmp_path):
        db = _real_db(tmp_path)
        name, ok, detail = es.check_pillar_2_outbox(db)
        assert ok is True, detail
        assert "pending -> sent roundtrip ok" in detail
        assert db.get_pending_outbox_events() == []
        stats = db.get_outbox_stats()
        assert stats.get("sent:critical", 0) >= 1
        assert db.get_outbox_depth_stats().get("outbox_depth", -1) == 0


# =====================================================================
# Pillar 3: control lane with the real drain
# =====================================================================

class TestPillar3ControlLaneRealDB:
    def test_signed_pause_and_resume_apply_and_persist(self, tmp_path):
        db = _real_db(tmp_path)
        saved_pause = es.control.STATE.pause_entries
        es.control.STATE.pause_entries = False
        try:
            name, ok, detail = es.check_pillar_3_control_lane(db)
            assert ok is True, detail
            assert "pause -> applied + persisted; resume -> applied" in detail
            assert es.control.STATE.pause_entries is False
            assert (db.get_control_state("pause_entries") or {}).get("paused") is False
            rows = es._control_inbox_rows(db)
            assert [r[0] for r in rows] == ["pause_entries", "resume_entries"]
            assert all(r[1] == "applied" for r in rows)
        finally:
            es.control.STATE.pause_entries = saved_pause

    def test_drain_raises_and_state_is_restored(self, tmp_path, monkeypatch):
        db = _real_db(tmp_path)
        saved_pause = es.control.STATE.pause_entries
        saved_emit = es.emit.emit_event
        es.control.STATE.pause_entries = False

        def fake_drain(db, risk_halted=False, **kwargs):
            es.control.STATE.pause_entries = True
            db.set_control_state("pause_entries", {"paused": True})
            raise RuntimeError("injected drain failure")

        monkeypatch.setattr(es.control, "drain_and_apply", fake_drain)
        with pytest.raises(RuntimeError, match="injected drain failure"):
            es.check_pillar_3_control_lane(db)
        # the finally block must restore the process-global pause flag and the
        # emit hook even though the drain blew up
        assert es.control.STATE.pause_entries is saved_pause
        assert es.emit.emit_event is saved_emit


# =====================================================================
# Pillar 4: the real loopback agent bus
# =====================================================================

class TestPillar4AgentBusRealLoopback:
    def _serve(self, identity):
        import agent_bus

        fired = []
        receiver = agent_bus.BusReceiver(identity, lambda env: fired.append(env))
        server = agent_bus.BusServer(receiver, port=0)
        port = server.start()
        return agent_bus, fired, receiver, server, port

    def test_unique_messages_deliver_in_order(self):
        import agent_bus

        agent_bus, fired, _receiver, server, port = self._serve("gap103-18-a")
        try:
            for i in range(2):
                env = agent_bus.envelope(
                    to_agent="gap103-18-a", body={"n": i},
                    from_agent="gap103-18-a",
                    message_id=f"gap103-18-{uuid.uuid4().hex}")
                resp = agent_bus.post_envelope(env, port=port, timeout=2.0)
                assert resp.get("ok") is True, resp
            assert [e["body"]["n"] for e in fired] == [0, 1]
        finally:
            server.stop()

    def test_duplicate_message_id_is_not_reprocessed(self):
        import agent_bus

        agent_bus, fired, _receiver, server, port = self._serve("gap103-18-b")
        try:
            env = agent_bus.envelope(
                to_agent="gap103-18-b", body={"n": 1},
                from_agent="gap103-18-b",
                message_id="gap103-18-dup-fixed")
            assert agent_bus.post_envelope(env, port=port, timeout=2.0).get("ok")
            resp2 = agent_bus.post_envelope(env, port=port, timeout=2.0)
            assert resp2.get("duplicate") is True, resp2
            assert len(fired) == 1
        finally:
            server.stop()

    def test_wrong_recipient_is_rejected_without_firing(self):
        import agent_bus

        agent_bus, fired, _receiver, server, port = self._serve("gap103-18-c")
        try:
            env = agent_bus.envelope(
                to_agent="gap103-18-other", body={"n": 1},
                from_agent="gap103-18-c",
                message_id=f"gap103-18-wrong-{uuid.uuid4().hex}")
            resp = agent_bus.post_envelope(env, port=port, timeout=2.0)
            assert resp.get("ok") is False, resp
            assert fired == []
        finally:
            server.stop()


# =====================================================================
# Pillar 5: local SQLite persistence on a real LocalDB
# =====================================================================

class TestPillar5LocalDBRealDB:
    def test_order_and_signal_roundtrip(self, tmp_path):
        db = _real_db(tmp_path)
        name, ok, detail = es.check_pillar_5_local_db(db)
        assert ok is True, detail
        assert "order+signal roundtrip ok" in detail
        tickers = [r.get("ticker") for r in db.get_unsynced_orders()]
        assert "X1-SMOKE" in tickers
        assert "X1-SMOKE" in [r.get("ticker") for r in db.get_unsynced_signals()]
        status = db.get_sync_status()
        assert isinstance(status, dict)
        assert isinstance(status.get("orders"), int)
        assert isinstance(status.get("signals"), int)

    def test_non_dict_sync_status_fails_the_pillar(self, tmp_path, monkeypatch):
        db = _real_db(tmp_path)
        monkeypatch.setattr(db, "get_sync_status", lambda: ["orders", "signals"])
        name, ok, detail = es.check_pillar_5_local_db(db)
        assert ok is False
        assert "legacy flag counts missing table keys" in detail


# =====================================================================
# Pillar 6: kalshi e2e control/status and event-type branches
# =====================================================================

class _MockDB:
    """Minimal LocalDB stand-in for the pillar-6 scaffold (as GAP63-09)."""

    def __init__(self):
        self.events = []
        self.sent = set()
        self._next_id = 1
        self.control_state = {}

    def insert_outbox_event(self, event_type, payload, delivery_class="critical",
                            event_id=None):
        row_id = self._next_id
        self._next_id += 1
        self.events.append({"id": row_id, "event_type": event_type,
                            "payload": payload, "event_id": event_id})
        return row_id

    def get_pending_outbox_events(self):
        return [e for e in self.events if e["id"] not in self.sent]

    def get_outbox_depth_stats(self):
        pending = self.get_pending_outbox_events()
        return {"outbox_depth": len(pending),
                "pending:critical": sum(1 for e in pending
                                        if e["delivery_class"] == "critical")}

    def mark_outbox_sent(self, row_id):
        self.sent.add(row_id)
        return True

    def get_outbox_stats(self):
        return {"sent:critical": 1}

    def set_control_state(self, key, value):
        self.control_state[key] = value

    def upsert_venue_snapshot(self, venue, mode, cash, exposure, exposures,
                              source_ts, written_at):
        pass

    def get_control_state(self, key):
        return self.control_state.get(key)

    def enqueue_control_command(self, command, agent_id, nonce, ts, body, sig):
        return len(self.control_state) + 1

    @property
    def db_path(self):
        return "/tmp/gap103_18_smoke.db"


class _FakeN8n:
    def __init__(self, envelopes):
        self._envelopes = envelopes
        self.received = []

    def __enter__(self):
        self.received = list(self._envelopes)
        return self

    def __exit__(self, *exc):
        return False


class _Pillar6Edge:
    """Mock scaffold for check_pillar_6_kalshi_e2e failure branches."""

    def __init__(self, *, envelopes, drain_result, pnl_rows, inbox_rows,
                 scalars, pending_counts):
        self.envelopes = envelopes
        self.drain_result = drain_result
        self.pnl_rows = pnl_rows
        self.inbox_rows = inbox_rows
        self.scalars = list(scalars)
        self.pending_counts = list(pending_counts)
        self._saved_modules = {}
        self._saved_attrs = {}
        self.db = _MockDB()
        self.st = SimpleNamespace(
            positions={}, position_risk={}, resting_value={}, resting_tickers=set(),
            live_resting_orders=[], risk=None,
            window={"id": None, "start_cash": 0.0, "budget": 0.0, "used": 0.0,
                    "reserved_cash": 0.0, "entered": set()},
            cycles=0, orders_today=0, last_order_time=0.0, trades_placed=0,
            consecutive_no_trade_cycles=0, session_pnl=0.0, settled_since={},
            today=time.strftime("%Y-%m-%d"))

    def __enter__(self):
        trader_mock = MagicMock()
        trader_mock.PAPER_POSITIONS_FILE = Path("/tmp/gap103_18_paper.json")
        trader_mock.state = self.st
        trader_mock._MARKET_DISCOVERY_CACHE = {}
        counter = [0]
        pnl_state = [False]

        def fake_cycle(client):
            counter[0] += 1
            if counter[0] == 1:
                self.st.positions = {TICKER: {"side": "no", "contracts": 1,
                                              "cost": 0.93}}
                self.db.insert_outbox_event("order.placed", "{}")
                self.db.insert_outbox_event("order.filled", "{}")
            elif counter[0] == 2:
                es.control.STATE.pause_entries = True
                self.db.set_control_state("pause_entries", {"paused": True})
                pnl_state[0] = True
                self.st.positions = {}
                self.db.insert_outbox_event("position.settled", "{}")

        trader_mock.cycle = MagicMock(side_effect=fake_cycle)
        signals_mock = MagicMock()
        mf_mock = MagicMock()
        risk_mock = MagicMock()
        risk_mock.RiskManager = MagicMock
        for name, mod in (("trader", trader_mock), ("signals", signals_mock),
                         ("market_finder", mf_mock), ("risk", risk_mock)):
            self._saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = mod

        self._saved_attrs["drain"] = (es.control, "drain_and_apply",
                                   es.control.drain_and_apply)
        self._saved_attrs["mockn8n"] = (es, "_MockN8n", es._MockN8n)
        self._saved_attrs["signed_row"] = (es, "_signed_row", es._signed_row)
        self._saved_attrs["pnl_keys"] = (es, "_pnl_ledger_keys", es._pnl_ledger_keys)
        self._saved_attrs["scalar"] = (es, "_scalar", es._scalar)
        self._saved_attrs["pending"] = (es, "_pending_outbox_count",
                                       es._pending_outbox_count)
        self._saved_attrs["inbox"] = (es, "_control_inbox_rows",
                                     es._control_inbox_rows)

        def fake_drain(db, risk_halted=False, positions=None, source=None):
            if any(r.get("status") == "applied" for r in self.drain_result):
                # a real applied resume lifts the pause flag and its persisted row
                es.control.STATE.pause_entries = False
                db.set_control_state("pause_entries", {"paused": False})
            return list(self.drain_result)

        def fake_pnl_keys(db, like):
            return self.pnl_rows if pnl_state[0] else []

        def fake_scalar(db, sql, params=()):
            return self.scalars.pop(0) if self.scalars else 0

        def fake_pending(db):
            return self.pending_counts.pop(0) if self.pending_counts else 0

        es.control.drain_and_apply = fake_drain
        es._MockN8n = lambda: _FakeN8n(self.envelopes)
        es._signed_row = lambda db, command, agent_id="operator", payload=None, \
            nonce=None, ts_offset_ms=0: \
            (1, int(time.time() * 1000), nonce or uuid.uuid4().hex, "{}")
        es._pnl_ledger_keys = fake_pnl_keys
        es._scalar = fake_scalar
        es._pending_outbox_count = fake_pending
        es._control_inbox_rows = lambda db, nonces=None: list(self.inbox_rows)
        return self

    def __exit__(self, exc_type, exc, tb):
        for name, mod in self._saved_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        for obj, name, value in self._saved_attrs.values():
            setattr(obj, name, value)
        return False

    def run(self):
        return es.check_pillar_6_kalshi_e2e(self.db)


def _envelope(type, payload=None, action=None, order_id=None):
    """Helper to construct envelope dict for testing."""
    body = {"type": type}
    if payload is not None:
        body["payload"] = payload
    if action is not None:
        body["action"] = action
    if order_id is not None:
        body["order_id"] = order_id
    return ("/api/events", json.dumps(body), "k")


class TestPillar6KalshiEdges:
    def _env(self, **kwargs):
        return _Pillar6Edge(**kwargs)

    def test_final_drain_not_applied_fails(self):
        with self._env(
            envelopes=[_envelope("order.placed", {"order_id": ORDER_ID}),
                       _envelope("order.filled", {"order_id": ORDER_ID}),
                       _envelope("position.settled", {"order_id": ORDER_ID}),
                       _envelope("control.applied", {"order_id": ORDER_ID})],
            drain_result=[{"status": "rejected"}],
            pnl_rows=[(f"settle:{TICKER}:{ORDER_ID}", 1.5)],
            inbox_rows=[("pause_entries", "applied", "{}"),
                        ("resume_entries", "applied", "{}"),
                        ("request_status", "applied", "{}")],
            scalars=[1, 1, "confirmed"],
            pending_counts=[2, 0, 0, 0],
        ) as env:
            name, ok, detail = env.run()
        assert ok is False
        assert "resume/status not applied" in detail

    def test_missing_control_applied_event_fails(self):
        status_json = json.dumps({
            "status": {"positions_open": 0, "risk_halted": False,
                       "caps": {"max_trade_dollars": 50.0},
                       "control": {"pause_entries": False}},
        })
        with self._env(
            envelopes=[_envelope("order.placed", {"order_id": ORDER_ID}),
                       _envelope("order.filled", {"order_id": ORDER_ID}),
                       _envelope("position.settled", {"order_id": ORDER_ID})],
            drain_result=[{"status": "applied"}],
            pnl_rows=[(f"settle:{TICKER}:{ORDER_ID}", 1.5)],
            inbox_rows=[("pause_entries", "applied", "{}"),
                        ("resume_entries", "applied", "{}"),
                        ("request_status", "applied", status_json)],
            scalars=[1, 1, "confirmed"],
            pending_counts=[2, 0, 0, 0],
        ) as env:
            name, ok, detail = env.run()
        assert ok is False
        assert "mock n8n missing event types" in detail
        assert "control.applied" in detail

    def test_malformed_request_status_result_fails(self):
        with self._env(
            envelopes=[_envelope("order.placed", {"order_id": ORDER_ID}),
                       _envelope("order.filled", {"order_id": ORDER_ID}),
                       _envelope("position.settled", {"order_id": ORDER_ID}),
                       _envelope("control.applied", {"order_id": ORDER_ID})],
            drain_result=[{"status": "applied"}],
            pnl_rows=[(f"settle:{TICKER}:{ORDER_ID}", 1.5)],
            inbox_rows=[("pause_entries", "applied", "{}"),
                        ("resume_entries", "applied", "{}"),
                        ("request_status", "applied", "not json")],
            scalars=[1, 1, "confirmed"],
            pending_counts=[2, 0, 0, 0],
        ) as env:
            name, ok, detail = env.run()
        assert ok is False
        assert "request_status result malformed" in detail