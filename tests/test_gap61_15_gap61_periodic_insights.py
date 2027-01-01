"""GAP61-15: contract tests for scripts/periodic_insights.py.

DRY-only: every external call is mocked (urllib for web_search, the MemPalace
bridge for the drawer/heartbeat/checkpoint/inbox, and local_db/config for the
checkpoint). No network, no keys, no live state.

Contract under test:
  * web_search: URL-encodes the query, sends a browser UA and timeout=10,
    extracts result__snippet text, strips tags, truncates each to 200 chars,
    caps at max_results, returns [] when the fetch fails or nothing matches
    (never raises).
  * post_insight_to_mempalace: one drawer with content "Web search: <query>
    \n\nResults:\n- <r>..." and metadata {query, source, ts}; default source
    "periodic_insights"; swallows bridge errors.
  * send_heartbeat: bridge.heartbeat(cycles_completed=N); swallows errors.
  * checkpoint_state: Kalshi balance/session_pnl/cycles as floats/ints from
    the DB (None -> 0.0/0), Poly equity = cash + sum(mtm_value) and pnl =
    realized_pnl from the dry poly state, defaults 35.0/0.0 with no state,
    accepts a JSON-string poly state, and always checkpoints + draws exactly
    one checkpoint and one drawer; swallows bridge errors.
  * sweep_inbox: drains tasks and logs task.request/status; swallows errors.
  * run_cycle: heartbeat, inbox sweep, one search (rotated query), posts when
    results exist, checkpoints; calls heartbeat with the given cycle count.
  * main: heartbeat every 300s, search every 600s with
    SEARCH_QUERIES[int(now/600) % 6], sleeps 30s, and stops on KeyboardInterrupt.
"""

from __future__ import annotations

import json
import random
import sys
import types
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if not (REPO / "scripts" / "periodic_insights.py").exists():
    REPO = Path("/opt/HydrogenBot")
sys.path.insert(0, str(REPO / "scripts"))

import periodic_insights as p  # noqa: E402


class FakeBridge:
    def __init__(self):
        self.heartbeats = []
        self.drawers = []
        self.checkpoints = []
        self.tasks = []
        self.raise_on = None

    def _maybe_raise(self):
        if self.raise_on is not None:
            raise self.raise_on

    def heartbeat(self, cycles_completed=0):
        self._maybe_raise()
        self.heartbeats.append(cycles_completed)

    def drawer(self, content="", metadata=None):
        self._maybe_raise()
        self.drawers.append((content, metadata))

    def checkpoint(self, checkpoint):
        self._maybe_raise()
        self.checkpoints.append(checkpoint)

    def drain_tasks(self):
        self._maybe_raise()
        return self.tasks


@pytest.fixture
def bridge(monkeypatch):
    b = FakeBridge()
    monkeypatch.setattr(p.mempalace_bridge, "get_default_bridge",
                        lambda agent: b)
    return b


# --- web_search -------------------------------------------------------------


HTML = b"""<html><body>
<div class="result"><a class="result__snippet">First <b>result</b> text</a></div>
<div class="result"><a class="result__snippet">Second result</a></div>
</body></html>"""


def _fake_urlopen(html, captured=None, exc=None):
    def fake(req, timeout=None):
        if captured is not None:
            captured["url"] = req.full_url
            captured["ua"] = req.get_header("User-agent")
            captured["timeout"] = timeout
        if exc is not None:
            raise exc
        resp = types.SimpleNamespace(read=lambda: html)
        return resp
    return fake


def test_web_search_extracts_strips_and_truncates(monkeypatch):
    long_snippet = "x" * 500
    html = ("<a class=\"result__snippet\">one <b>bold</b> two</a>"
            "<a class=\"result__snippet\">" + long_snippet + "</a>").encode()
    monkeypatch.setattr(urllib.request, "urlopen",
                        _fake_urlopen(html))
    out = p.web_search("a query")
    assert out[0] == "one bold two"
    assert out[1] == "x" * 200
    assert len(out) == 2


def test_web_search_respects_max_results(monkeypatch):
    html = b"".join(b"<a class=\"result__snippet\">r%d</a>" % i for i in range(10))
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen(html))
    assert len(p.web_search("q", max_results=3)) == 3
    assert len(p.web_search("q")) == p.MAX_SEARCH_RESULTS == 5


def test_web_search_url_encodes_query_and_timeout(monkeypatch):
    captured = {}
    monkeypatch.setattr(urllib.request, "urlopen",
                        _fake_urlopen(b"", captured))
    p.web_search("BTC & ETH 15m")
    assert "q=BTC%20%26%20ETH%2015m" in captured["url"]
    assert captured["ua"] == "Mozilla/5.0"
    assert captured["timeout"] == 10


def test_web_search_returns_empty_on_fetch_failure(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        _fake_urlopen(b"", exc=OSError("net down")))
    assert p.web_search("q") == []


def test_web_search_returns_empty_when_no_snippets(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
                        _fake_urlopen(b"<html>nothing</html>"))
    assert p.web_search("q") == []


# --- post_insight_to_mempalace ----------------------------------------------


def test_post_insight_payload(bridge):
    p.post_insight_to_mempalace("q1", ["r1", "r2"], source="src")
    assert len(bridge.drawers) == 1
    content, meta = bridge.drawers[0]
    assert content == "Web search: q1\n\nResults:\n- r1\n- r2"
    assert meta["query"] == "q1"
    assert meta["source"] == "src"
    assert "ts" in meta


def test_post_insight_default_source(bridge):
    p.post_insight_to_mempalace("q", ["r"])
    assert bridge.drawers[0][1]["source"] == "periodic_insights"


def test_post_insight_empty_results_still_posts(bridge):
    p.post_insight_to_mempalace("q", [])
    assert bridge.drawers[0][0] == "Web search: q\n\nResults:\n"


def test_post_insight_swallows_bridge_errors(bridge):
    bridge.raise_on = RuntimeError("bridge down")
    assert p.post_insight_to_mempalace("q", ["r"]) is None


# --- send_heartbeat ----------------------------------------------------------


def test_send_heartbeat_passes_cycle_count(bridge):
    p.send_heartbeat(cycles_completed=7)
    assert bridge.heartbeats == [7]


def test_send_heartbeat_default_zero(bridge):
    p.send_heartbeat()
    assert bridge.heartbeats == [0]


def test_send_heartbeat_swallows_errors(bridge):
    bridge.raise_on = RuntimeError("down")
    assert p.send_heartbeat(1) is None


# --- checkpoint_state --------------------------------------------------------


class FakeDB:
    def __init__(self, states):
        self.states = states

    def get_bot_state(self, key):
        return self.states.get(key)


def _install_dbs(monkeypatch, kalshi_states, poly_state):
    kalshi_db = FakeDB(kalshi_states)
    poly_db = FakeDB({"poly_us_state:dry": poly_state})
    monkeypatch.setitem(sys.modules, "local_db",
                       _mod(get_local_db=lambda: kalshi_db,
                            get_poly_db=lambda env: poly_db))
    monkeypatch.setitem(sys.modules, "config", types.ModuleType("config"))
    return kalshi_db, poly_db


def _mod(**attrs):
    m = types.ModuleType("m")
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def test_checkpoint_state_kalshi_and_poly_equity(bridge, monkeypatch):
    _install_dbs(monkeypatch,
                {"balance": "123.45", "session_pnl": "-12.5", "cycles": "42"},
                {"cash": 10.0, "positions": [{"mtm_value": 5.0},
                                            {"mtm_value": 2.5}],
                 "realized_pnl": 3.0})
    p.checkpoint_state()
    assert len(bridge.checkpoints) == 1
    ck = bridge.checkpoints[0]
    assert ck["kalshi"] == {"balance": 123.45, "session_pnl": -12.5, "cycles": 42}
    assert ck["polymarket_us"] == {"equity": 17.5, "realized_pnl": 3.0}
    assert "ts" in ck
    # one checkpoint + one drawer with the same JSON
    assert len(bridge.drawers) == 1
    content, meta = bridge.drawers[0]
    assert json.loads(content) == ck
    assert meta["type"] == "periodic_checkpoint"
    assert "ts" in meta


def test_checkpoint_state_none_values_default_to_zero(bridge, monkeypatch):
    _install_dbs(monkeypatch, {"balance": None, "session_pnl": None,
                              "cycles": None}, None)
    p.checkpoint_state()
    ck = bridge.checkpoints[0]
    assert ck["kalshi"] == {"balance": 0.0, "session_pnl": 0.0, "cycles": 0}
    assert ck["polymarket_us"] == {"equity": 35.0, "realized_pnl": 0.0}


def test_checkpoint_state_poly_json_string(bridge, monkeypatch):
    _install_dbs(monkeypatch, {"balance": "10", "session_pnl": "1",
                              "cycles": "1"},
                json.dumps({"cash": 4.0, "positions": [{"mtm_value": 1.0}],
                            "realized_pnl": 2.0}))
    p.checkpoint_state()
    ck = bridge.checkpoints[0]
    assert ck["polymarket_us"] == {"equity": 5.0, "realized_pnl": 2.0}


def test_checkpoint_state_poly_positions_empty(bridge, monkeypatch):
    _install_dbs(monkeypatch, {"balance": "1", "session_pnl": "0",
                              "cycles": "0"},
                {"cash": 7.0, "positions": [], "realized_pnl": 0.0})
    p.checkpoint_state()
    assert bridge.checkpoints[0]["polymarket_us"]["equity"] == 7.0


def test_checkpoint_state_swallows_bridge_errors(bridge, monkeypatch):
    _install_dbs(monkeypatch, {"balance": "1", "session_pnl": "0",
                              "cycles": "0"}, None)
    bridge.raise_on = RuntimeError("bridge down")
    assert p.checkpoint_state() is None


def test_checkpoint_state_swallows_db_errors(bridge, monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setitem(sys.modules, "local_db", _mod(get_local_db=boom,
                                                     get_poly_db=boom))
    monkeypatch.setitem(sys.modules, "config", types.ModuleType("config"))
    assert p.checkpoint_state() is None


# --- sweep_inbox -------------------------------------------------------------


def test_sweep_inbox_logs_and_no_raise(bridge, caplog):
    bridge.tasks = [{"type": "task.request", "from_agent": "x",
                     "correlation_id": "c1", "body": "do it"},
                    {"type": "status", "from_agent": "y",
                     "correlation_id": "c2", "body": "ok"}]
    with caplog.at_level("INFO", logger=p.log.name):
        assert p.sweep_inbox() is None
    assert "Inbox task: type=task.request from=x correlation=c1" in caplog.text
    assert "Task request received: do it" in caplog.text
    assert "Status update from y: ok" in caplog.text


def test_sweep_inbox_empty_is_fine(bridge):
    assert p.sweep_inbox() is None


def test_sweep_inbox_swallows_errors(bridge):
    bridge.raise_on = RuntimeError("down")
    assert p.sweep_inbox() is None


# --- run_cycle ---------------------------------------------------------------


def test_run_cycle_order_and_effects(bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(p, "send_heartbeat",
                        lambda cycles_completed=0: calls.append(("heartbeat", cycles_completed)))
    monkeypatch.setattr(p, "sweep_inbox", lambda: calls.append(("inbox",)))
    monkeypatch.setattr(p, "web_search",
                        lambda query, max_results=p.MAX_SEARCH_RESULTS: calls.append(("search", query)) or ["r1"])
    monkeypatch.setattr(p, "post_insight_to_mempalace",
                        lambda q, r, source="periodic_insights": calls.append(("post", q, r)))
    monkeypatch.setattr(p, "checkpoint_state", lambda: calls.append(("checkpoint",)))
    monkeypatch.setattr(random, "choice", lambda seq: "Q")
    p.run_cycle(cycles_completed=3)
    assert calls[0] == ("heartbeat", 3)
    assert calls[1] == ("inbox",)
    assert ("search", "Q") in calls
    assert ("post", "Q", ["r1"]) in calls
    assert calls[-1] == ("checkpoint",)
    assert [c[0] for c in calls] == ["heartbeat", "inbox", "search", "post", "checkpoint"]


def test_run_cycle_skips_post_when_no_results(bridge, monkeypatch):
    calls = []
    monkeypatch.setattr(p, "send_heartbeat", lambda cycles_completed=0: None)
    monkeypatch.setattr(p, "sweep_inbox", lambda: None)
    monkeypatch.setattr(p, "web_search", lambda query, max_results=p.MAX_SEARCH_RESULTS: [])
    monkeypatch.setattr(p, "post_insight_to_mempalace",
                        lambda *a, **k: calls.append("post"))
    monkeypatch.setattr(p, "checkpoint_state", lambda: calls.append("checkpoint"))
    monkeypatch.setattr(random, "choice", lambda seq: "Q")
    p.run_cycle()
    assert calls == ["checkpoint"]


# --- main cadence ------------------------------------------------------------


class FakeClock:
    def __init__(self, start=0.0, step=30.0, iterations=61):
        self.t = start
        self.step = step
        self.remaining = iterations
        self.searches = []

    def time(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds
        self.remaining -= 1
        if self.remaining <= 0:
            raise KeyboardInterrupt


def test_main_cadence_heartbeat_300s_search_600s(monkeypatch):
    clock = FakeClock(start=0.0, step=30.0, iterations=61)
    monkeypatch.setattr(p.time, "time", clock.time)
    monkeypatch.setattr(p.time, "sleep", clock.sleep)
    heartbeats = []
    searches = []
    monkeypatch.setattr(p, "send_heartbeat",
                        lambda cycles_completed=0: heartbeats.append(cycles_completed))
    monkeypatch.setattr(p, "sweep_inbox", lambda: None)
    monkeypatch.setattr(p, "web_search",
                        lambda query, max_results=p.MAX_SEARCH_RESULTS: searches.append(query))
    monkeypatch.setattr(p, "post_insight_to_mempalace", lambda *a, **k: None)
    monkeypatch.setattr(p, "checkpoint_state", lambda: None)
    monkeypatch.setattr(p, "setup_logging", lambda: None)

    with pytest.raises(KeyboardInterrupt):
        p.main()

    # t=0,30,...,1800: heartbeats at 300..1800 (6), searches at 600/1200/1800 (3)
    assert len(heartbeats) == 6
    assert searches == [p.SEARCH_QUERIES[1], p.SEARCH_QUERIES[2], p.SEARCH_QUERIES[3]]
    assert len(searches) == 3


def test_main_no_search_before_first_interval(monkeypatch):
    clock = FakeClock(start=0.0, step=30.0, iterations=11)  # 0..300
    monkeypatch.setattr(p.time, "time", clock.time)
    monkeypatch.setattr(p.time, "sleep", clock.sleep)
    searches = []
    heartbeats = []
    monkeypatch.setattr(p, "send_heartbeat",
                        lambda cycles_completed=0: heartbeats.append(1))
    monkeypatch.setattr(p, "sweep_inbox", lambda: None)
    monkeypatch.setattr(p, "web_search",
                        lambda query, max_results=p.MAX_SEARCH_RESULTS: searches.append(query))
    monkeypatch.setattr(p, "post_insight_to_mempalace", lambda *a, **k: None)
    monkeypatch.setattr(p, "checkpoint_state", lambda: None)
    monkeypatch.setattr(p, "setup_logging", lambda: None)

    with pytest.raises(KeyboardInterrupt):
        p.main()

    assert len(searches) == 0
    assert len(heartbeats) == 1  # t=300 only