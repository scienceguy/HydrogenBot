"""H12 acceptance: bus replay protection — required message_id + TTL dedup."""
import json
import time
import urllib.error
import urllib.request

import pytest

import agent_bus
import agent_identity
import config


def _secret(monkeypatch, value="h12-test-secret"):
    monkeypatch.setattr(config, "SUPERBOT_WEBHOOK_SECRET", value)
    monkeypatch.delenv("SUPERBOT_WEBHOOK_SECRET_FILE", raising=False)


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, env):
        self.calls.append(env)


def test_missing_message_id_rejected(monkeypatch):
    _secret(monkeypatch)
    rec = _Recorder()
    receiver = agent_bus.BusReceiver(agent_identity.KALSHI_TRADER, rec)
    env = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                             body="no id", type="task.request")
    del env["message_id"]
    res = receiver.receive(env)
    assert res["ok"] is False
    assert "message_id" in res["reason"]
    assert rec.calls == []


def test_push_without_message_id_is_400(monkeypatch):
    """The HTTP push path rejects a missing message_id before dispatch."""
    _secret(monkeypatch)
    rec = _Recorder()
    server = agent_bus.BusServer(
        agent_bus.BusReceiver(agent_identity.POLY_TRADER, rec), port=0)
    port = server.start()
    try:
        env = agent_bus.envelope(to_agent=agent_identity.POLY_TRADER,
                                 body="no id", type="task.request")
        del env["message_id"]
        data = json.dumps(env).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/message", data=data, method="POST",
            headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=1.0)
        assert exc_info.value.code == 400
        assert rec.calls == []
    finally:
        server.stop()


def test_first_push_dispatched(monkeypatch):
    _secret(monkeypatch)
    rec = _Recorder()
    receiver = agent_bus.BusReceiver(agent_identity.KALSHI_TRADER, rec)
    env = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                             body="first", type="task.request")
    res = receiver.receive(env)
    assert res["ok"] is True
    assert res.get("duplicate") is not True
    assert len(rec.calls) == 1
    assert rec.calls[0]["body"] == "first"


def test_second_identical_push_not_dispatched(monkeypatch):
    _secret(monkeypatch)
    rec = _Recorder()
    receiver = agent_bus.BusReceiver(agent_identity.KALSHI_TRADER, rec)
    env = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                             body="replay me", type="task.request")
    r1 = receiver.receive(env)
    r2 = receiver.receive(dict(env))
    assert r1["ok"] is True
    assert r2["ok"] is True
    assert r2.get("duplicate") is True
    assert r2["message_id"] == env["message_id"]
    assert len(rec.calls) == 1


def test_distinct_message_ids_both_dispatched(monkeypatch):
    _secret(monkeypatch)
    rec = _Recorder()
    receiver = agent_bus.BusReceiver(agent_identity.KALSHI_TRADER, rec)
    env1 = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                              body="one", type="task.request")
    env2 = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                              body="two", type="task.request")
    assert env1["message_id"] != env2["message_id"]
    r1 = receiver.receive(env1)
    r2 = receiver.receive(env2)
    assert r1["ok"] is True and r2["ok"] is True
    assert r2.get("duplicate") is not True
    assert [c["body"] for c in rec.calls] == ["one", "two"]


def test_replay_allowed_again_after_ttl(monkeypatch):
    _secret(monkeypatch)
    monkeypatch.setattr(agent_bus, "MESSAGE_ID_TTL_MS", 1_000)
    rec = _Recorder()
    receiver = agent_bus.BusReceiver(agent_identity.KALSHI_TRADER, rec)
    t0 = int(time.time() * 1000)
    fake_now = [t0]
    receiver.now_ms = lambda: fake_now[0]

    env = agent_bus.envelope(to_agent=agent_identity.KALSHI_TRADER,
                             body="ttl check", type="task.request",
                             now_ms=t0)
    r1 = receiver.receive(env)
    assert r1["ok"] is True and r1.get("duplicate") is not True
    assert len(rec.calls) == 1

    fake_now[0] += 1_001  # past the 1s de-dup window; still within 60s nonce window
    r2 = receiver.receive(dict(env))
    assert r2["ok"] is True
    assert r2.get("duplicate") is not True
    assert len(rec.calls) == 2


class TestCounterfactualReplayTool:
    """tools/counterfactual_replay.py: the repeatable knob-decision arithmetic.

    Mutation-verified: the side-aware payoff is the part that was wrong in the
    first draft (a NO entry's payoff is the complement of a YES entry's), so
    both directions are pinned.
    """
    def _rows(self):
        return [
            # YES entry at 70c that settles YES: +30c
            {"ticker": "A", "side": "yes", "entry_price_cents": 70, "cushion_z": 0.55, "fee": 0.0},
            # YES entry at 85c that settles NO: -85c
            {"ticker": "B", "side": "yes", "entry_price_cents": 85, "cushion_z": 0.20, "fee": 0.0},
            # NO entry at 20c that settles NO: +80c (the complement case)
            {"ticker": "C", "side": "no", "entry_price_cents": 20, "cushion_z": 0.03, "fee": 0.0},
        ]

    def test_side_aware_payoff(self):
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import counterfactual_replay as cr
        rows = self._rows()
        assert cr.pnl_cents(rows[0], "yes") == 30.0
        assert cr.pnl_cents(rows[1], "no") == -85.0
        assert cr.pnl_cents(rows[2], "no") == 80.0
        assert cr.pnl_cents(rows[2], "yes") == -20.0, "a NO entry loses its entry price when YES settles"
        # a fee is charged on the executed grid (fee is a dollar fraction)
        assert cr.pnl_cents({"side": "yes", "entry_price_cents": 70, "fee": 0.02}, "yes") == 28.0

    def test_floor_split_and_buckets(self):
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import counterfactual_replay as cr
        rows = self._rows()
        settlements = {"A": "yes", "B": "no", "C": "no"}
        res = cr.replay(rows, settlements, floor=0.50)
        b, a = res["blocked_by_floor"], res["admitted_by_floor"]
        assert b["n"] == 2 and a["n"] == 1, "floor 0.50 blocks B and C, admits A"
        assert b["wins"] == 1 and b["losses"] == 1
        assert b["net_cents"] == -85.0 + 80.0 == -5.0
        assert a["net_cents"] == 30.0
        assert res["buckets"]["<0.05"]["n"] == 1 and res["buckets"]["0.05-0.50"]["n"] == 1

    def test_unsettled_is_never_estimated(self):
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import counterfactual_replay as cr
        rows = [{"ticker": "Z", "side": "yes", "entry_price_cents": 70, "cushion_z": 0.55}]
        res = cr.replay(rows, {})  # no settlement record
        assert res["analyzed"]["unsettled"] == 1
        assert res["analyzed"]["net_cents"] == 0.0, "an unsettled window contributes nothing"

    def test_wilson_interval(self):
        """Ledger 252's honest-reading rule: the interval brackets the rate and
        matches published reference values; edges stay in [0, 1]."""
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
        import counterfactual_replay as cr
        # published reference values (codegolf/wikipedia cases)
        assert cr.wilson(0, 10) == (0.0, cr.wilson(0, 10)[1])
        assert abs(cr.wilson(0, 10)[1] - 0.2775328) < 1e-5, "0/10 upper ~0.2775"
        assert abs(cr.wilson(50, 100)[0] - 0.4038315) < 1e-5, "50/100 lower ~0.4038"
        assert abs(cr.wilson(5, 10)[0] - 0.2365800) < 1e-4, "5/10 lower ~0.2366 (symmetric case)"
        # edges
        assert cr.wilson(7, 7) == (cr.wilson(7, 7)[0], 1.0), "all-wins upper pinned at 1"
        assert cr.wilson(3, 0) is None, "no settled rows -> no interval"
        lo, hi = cr.wilson(333, 427)
        assert lo < 0.78 < hi, "the 0.50-floor population's rate sits inside its interval"
        assert 0.0 <= lo < hi <= 1.0
        # the report carries the interval text
        rows = [{"ticker": "A", "side": "yes", "entry_price_cents": 70,
                 "cushion_z": 0.55, "fee": 0.0}]
        text = cr.report(cr.replay(rows, {"A": "yes"}, floor=0.50), None)
        assert "Wilson95" in text and "[" in text
