#!/usr/bin/env python3
"""GAP108-06 third-pass edge audit: mempalace_bridge.py (repo root, 734 lines).

Coverage map BEFORE writing (no duplicates):
- tests/test_mempalace_bridge.py (24 tests): start/stop + double start,
  non-blocking heartbeat/checkpoint/kg_add, writer delivery, drain_tasks,
  breaker open/recover, metrics, spill-to-durable + never-mint-missing-dir
  + writer-drains-spill, get_default_bridge instance, heartbeat task/venue/
  pid/unit tokens, _systemd_unit_name cgroup v2, flood-10x zero-loss order,
  offer_inbound dedup + bounded window, heartbeat throttle (3x).
- tests/test_gap45_13 (30 tests): every public method queues with its
  payload (cycles_completed, checkpoint payload, kg old/new/ended with an
  explicit date, drawer content, ack event_id/status), all return None,
  throttle, queue maxsize, spill-on-full, stop sets/joins, no-op fallback,
  drain_tasks, breaker, metrics snapshot copy, degraded_reason absent/healthy.
- tests/test_gap37_19 (27 tests): throttle env/default, spill durability
  (order/corrupt/missing), breaker constants/half-open/reset, metrics
  counters incl. inbound_dropped/inbound_dedupe, non-blocking timings,
  writer spill-before-queue, timeout constant, palace_dir resolution
  (MEMPALACE_DIR then MEMPALACE_PALACE_PATH then home), degraded reasons.

OPEN EDGES ADDED HERE ONLY (all new assertions):
1. _systemd_unit_name: cgroup v1 line and unreadable /proc/self/cgroup
   (existing covers v2 only).
2. degraded_reason: empty expected dir is healthy (BVA on the `if expected`
   guard) and realpath-equivalent dirs (symlink) compare equal.
3. get_default_bridge: per-identity singleton - distinct identities get
   distinct bridges, the same identity returns the cached instance.
4. heartbeat: fake-clock boundary just under vs over the interval; the
   queued payload carries cycles_completed and an auto-minted uuid corr id.
5. _enqueue: provided correlation_id preserved vs None auto-minted uuid;
   the queued payload is a top-level copy (mutating the source afterwards
   does not change what was queued).
6. _offer_inbound: an event with no id/event_id is still delivered and
   counted as received (no dedup key), not dropped.
7. read_events: passthrough of topic/from/to/order/limit; list_events
   returning None -> []; an exception -> [] (logged); library unavailable
   -> [].
8. _deliver: an unknown cmd_type is a silent no-op (no delivery, no
   breaker transition).
9. _deliver_status: a non-heartbeat body omits pid/task/venue/unit and the
   data= segment when payload is empty, includes it when non-empty, and
   forwards correlation_id/topic/status.
10. _deliver_kg: an unknown kg subtype raises ValueError (after a breaker
    failure) instead of silently no-op'ing.
11. _deliver_ack: missing status defaults to "claimed" and missing body to
    "" (delivery defaults, not just queuing).
12. _deliver_artifact: metadata defaults to {} and created_by is the agent
    identity; explicit metadata passthrough.
13. kg_invalidate: ended=None/"" normalises to "" in the queued payload
    (the `or ""` quirk) and maps to None on delivery; explicit date
    passthrough.
14. _writer_loop: an in-memory delivery failure increments NEITHER
    outbound_sent NOR outbound_failed (metric gap - recorded, no fix).
15. stop() on a bridge that was never started is a safe no-op (no threads).
16. _drain_spill: an empty/blank spill file yields [] and removes it.

DRY-only, ASCII, compile-clean. Pure/mocked fixtures; no live
network/keys/services, no real palace DB writes, no production edits.
"""

from __future__ import annotations

import time as _time
import uuid
from unittest.mock import patch

import pytest

import mempalace_bridge
from mempalace_bridge import MemPalaceBridge, get_default_bridge


@pytest.fixture(autouse=True)
def bridge(monkeypatch, tmp_path):
    """Fresh breaker and a spill path inside tmp_path (never the real palace)."""
    monkeypatch.setattr(mempalace_bridge, "_MEMPALACE_AVAILABLE", True)
    bridge = MemPalaceBridge("test:op:gap108")
    bridge._spill_path = str(tmp_path / "spill.jsonl")
    bridge._breaker_open_until = 0.0
    bridge._breaker_failures = 0
    yield bridge


class _Clock:
    """Deterministic monotonic clock for the heartbeat boundary test."""

    def __init__(self, t: float):
        self.t = t

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return _time.time()


class _FakeLogstream:
    """Captures the last append/ack/put_artifact kwargs."""

    last = None

    def __init__(self, db_path=None):
        self.db_path = db_path

    def append_event(self, **kwargs):
        _FakeLogstream.last = kwargs

    def ack_event(self, event_id, **kwargs):
        kwargs["event_id"] = event_id
        _FakeLogstream.last = kwargs

    def put_artifact(self, **kwargs):
        _FakeLogstream.last = kwargs
        return {"id": "d1", "size": 1}


# ---------------------------------------------------------------------------
# 1. _systemd_unit_name: cgroup v1 and unreadable file
# ---------------------------------------------------------------------------

def test_systemd_unit_name_parses_cgroup_v1():
    """A v1 cgroup line (colon-separated, no '::') still yields the unit."""
    line = "12:cpu,cpuacct:/system.slice/hydrogenbot-kalshi-dry.service\n"
    with patch("pathlib.Path.read_text", return_value=line):
        assert mempalace_bridge._systemd_unit_name() == \
            "hydrogenbot-kalshi-dry.service"


def test_systemd_unit_name_unreadable_returns_none():
    """An OSError reading /proc/self/cgroup degrades to 'none' (no raise)."""
    with patch("pathlib.Path.read_text", side_effect=OSError("boom")):
        assert mempalace_bridge._systemd_unit_name() == "none"


# ---------------------------------------------------------------------------
# 2. degraded_reason: empty expected and realpath equivalence
# ---------------------------------------------------------------------------

def test_degraded_reason_empty_expected_is_healthy(tmp_path):
    """An empty EXPECTED_PALACE_DIR disables the mismatch check (BVA)."""
    assert mempalace_bridge.degraded_reason(str(tmp_path / "any"), "") == ""


def test_degraded_reason_realpath_equal_dirs_healthy(tmp_path):
    """A symlinked palace path that resolves to the expected dir is healthy."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    assert mempalace_bridge.degraded_reason(str(link), str(real)) == ""


# ---------------------------------------------------------------------------
# 3. get_default_bridge: per-identity singleton
# ---------------------------------------------------------------------------

def test_get_default_bridge_per_identity_singleton(monkeypatch):
    """Distinct identities get distinct bridges; the same identity is cached."""
    monkeypatch.setattr(mempalace_bridge, "_DEFAULT_BRIDGES", {})
    a1 = get_default_bridge("a:op:x")
    a2 = get_default_bridge("a:op:x")
    b1 = get_default_bridge("b:op:y")
    assert a1 is a2
    assert a1 is not b1
    assert set(mempalace_bridge._DEFAULT_BRIDGES) == {"a:op:x", "b:op:y"}


# ---------------------------------------------------------------------------
# 4. heartbeat: clock boundary + payload/corr
# ---------------------------------------------------------------------------

def test_heartbeat_boundary_and_payload_and_uuid_corr(monkeypatch, bridge):
    """Just under the interval is throttled, at/over it fires; the queued
    5-tuple carries cycles_completed and an auto-minted uuid corr id."""
    monkeypatch.setenv("MEMPALACE_HEARTBEAT_INTERVAL_S", "0.05")
    clock = _Clock(1000.0)
    monkeypatch.setattr(mempalace_bridge, "time", clock)

    bridge.heartbeat(1)
    clock.t = 1000.049  # 0.049 < 0.05 -> throttled
    bridge.heartbeat(2)
    assert bridge._outbound.qsize() == 1

    clock.t = 1000.051  # 0.051 > 0.05 -> fires
    bridge.heartbeat(3)
    assert bridge._outbound.qsize() == 2

    item = bridge._outbound.get_nowait()
    assert item[0] == "status" and item[1] == "heartbeat"
    assert item[2]["cycles_completed"] == 1
    assert isinstance(item[3], str) and len(item[3]) == 36
    uuid.UUID(item[3])  # valid uuid4 string


# ---------------------------------------------------------------------------
# 5. _enqueue: corr preservation + payload top-level copy
# ---------------------------------------------------------------------------

def test_enqueue_corr_preserved_and_payload_copied():
    """A provided corr id is kept; None mints a uuid; the queued payload is
    a top-level copy so later mutation of the source does not leak in."""
    bridge = MemPalaceBridge("test:op:gap108")

    bridge._enqueue("status", "x", {"a": 1})
    auto = bridge._outbound.get_nowait()
    assert isinstance(auto[3], str) and len(auto[3]) == 36
    uuid.UUID(auto[3])
    assert auto[2]["a"] == 1

    payload = {"a": 1}
    bridge._enqueue("status", "y", payload)
    payload["a"] = 999  # mutate the source after enqueue
    copied = bridge._outbound.get_nowait()
    assert copied[2]["a"] == 1  # top-level copy

    bridge._enqueue("status", "z", {}, correlation_id="cid-xyz")
    kept = bridge._outbound.get_nowait()
    assert kept[3] == "cid-xyz"


# ---------------------------------------------------------------------------
# 6. _offer_inbound: no-id event is still delivered
# ---------------------------------------------------------------------------

def test_offer_inbound_no_id_still_delivered():
    """An event with no id/event_id has no dedup key but is still queued."""
    bridge = MemPalaceBridge("test:op:gap108")
    event = {"type": "status", "body": "no-id"}
    bridge._offer_inbound(event)
    assert bridge.drain_tasks() == [event]
    metrics = bridge.get_metrics()
    assert metrics["inbound_received"] == 1
    assert metrics["inbound_duplicates"] == 0


# ---------------------------------------------------------------------------
# 7. read_events: passthrough / None / exception / unavailable
# ---------------------------------------------------------------------------

def test_read_events_passthrough(monkeypatch):
    """topic/from/to/order/limit reach the library verbatim."""
    captured = {}

    class FakeLS:
        def __init__(self, db_path=None):
            pass

        def list_events(self, **kwargs):
            captured.update(kwargs)
            return ["e1"]

    monkeypatch.setattr(mempalace_bridge, "Logstream", FakeLS)
    bridge = MemPalaceBridge("test:op:gap108")
    assert bridge.read_events(topic="t", from_agent="f", to_agent="x",
                             order="asc", limit=7) == ["e1"]
    assert captured == {"topic": "t", "from_agent": "f", "to_agent": "x",
                        "order": "asc", "limit": 7}


def test_read_events_none_and_exception_return_empty(monkeypatch):
    """A None result or a raising list_events both degrade to []."""

    class NoneLS:
        def __init__(self, db_path=None):
            pass

        def list_events(self, **kwargs):
            return None

    monkeypatch.setattr(mempalace_bridge, "Logstream", NoneLS)
    bridge = MemPalaceBridge("test:op:gap108")
    assert bridge.read_events() == []

    class BoomLS:
        def __init__(self, db_path=None):
            pass

        def list_events(self, **kwargs):
            raise RuntimeError("down")

    monkeypatch.setattr(mempalace_bridge, "Logstream", BoomLS)
    assert bridge.read_events() == []


def test_read_events_unavailable_returns_empty(monkeypatch):
    """With the mempalace library absent, read_events returns []."""
    monkeypatch.setattr(mempalace_bridge, "_MEMPALACE_AVAILABLE", False)
    bridge = MemPalaceBridge("test:op:gap108")
    assert bridge.read_events() == []


# ---------------------------------------------------------------------------
# 8. _deliver: unknown cmd_type is a silent no-op
# ---------------------------------------------------------------------------

def test_deliver_unknown_cmd_type_noop(monkeypatch):
    """An unrecognised cmd_type is dropped without delivery or breaker change."""
    monkeypatch.setattr(mempalace_bridge, "_MEMPALACE_AVAILABLE", True)
    bridge = MemPalaceBridge("test:op:gap108")
    calls = []
    monkeypatch.setattr(bridge, "_breaker_success",
                        lambda: calls.append("ok"))
    monkeypatch.setattr(bridge, "_breaker_failure",
                        lambda: calls.append("fail"))
    bridge._deliver("bogus", "x", {}, "cid")  # must not raise
    assert calls == []


# ---------------------------------------------------------------------------
# 9. _deliver_status: non-heartbeat body composition
# ---------------------------------------------------------------------------

def test_deliver_status_non_heartbeat_body(monkeypatch):
    """Non-heartbeat status omits pid/task/venue/unit and the data= segment
    when payload is empty, includes it when non-empty, and forwards ids."""
    monkeypatch.setattr(mempalace_bridge, "Logstream", _FakeLogstream)
    _FakeLogstream.last = None
    bridge = MemPalaceBridge("test:op:gap108")

    bridge._deliver_status("tick", {}, "cid-1")
    kw = _FakeLogstream.last
    body = kw["body"]
    assert "status=tick" in body
    assert "agent=test:op:gap108" in body
    assert "pid=" not in body and "task=" not in body
    assert "venue=" not in body and "unit=" not in body
    assert "data=" not in body
    assert kw["correlation_id"] == "cid-1"
    assert kw["topic"] == "agent-tick"
    assert kw["status"] == "open"
    assert kw["to_agent"] == "*"

    bridge._deliver_status("tick", {"a": 1}, "cid-2")
    body2 = _FakeLogstream.last["body"]
    assert "data=" in body2 and '{"a": 1}' in body2


# ---------------------------------------------------------------------------
# 10. _deliver_kg: unknown subtype raises ValueError
# ---------------------------------------------------------------------------

def test_deliver_kg_unknown_subtype_raises(monkeypatch):
    """An unrecognised kg subtype raises ValueError and counts a failure."""

    class DummyKG:
        def __init__(self, db_path=None):
            pass

    monkeypatch.setattr(mempalace_bridge, "KnowledgeGraph", DummyKG)
    bridge = MemPalaceBridge("test:op:gap108")
    with pytest.raises(ValueError):
        bridge._deliver_kg("bogus", {})
    assert bridge.get_metrics()["outbound_failed"] == 1


# ---------------------------------------------------------------------------
# 11. _deliver_ack: delivery defaults claimed / ""
# ---------------------------------------------------------------------------

def test_deliver_ack_defaults(monkeypatch):
    """Missing status defaults to 'claimed' and missing body to ''."""
    monkeypatch.setattr(mempalace_bridge, "Logstream", _FakeLogstream)
    _FakeLogstream.last = None
    bridge = MemPalaceBridge("test:op:gap108")

    bridge._deliver_ack("ack", {"event_id": "e1"})
    assert _FakeLogstream.last["status"] == "claimed"
    assert _FakeLogstream.last["body"] == ""
    assert _FakeLogstream.last["from_agent"] == "test:op:gap108"

    bridge._deliver_ack("ack",
                        {"event_id": "e2", "status": "blocked", "body": "why"})
    assert _FakeLogstream.last["status"] == "blocked"
    assert _FakeLogstream.last["body"] == "why"


# ---------------------------------------------------------------------------
# 12. _deliver_artifact: metadata default and created_by
# ---------------------------------------------------------------------------

def test_deliver_artifact_defaults(monkeypatch):
    """Metadata defaults to {}, created_by is the identity, content verbatim."""
    monkeypatch.setattr(mempalace_bridge, "Logstream", _FakeLogstream)
    _FakeLogstream.last = None
    bridge = MemPalaceBridge("test:op:gap108")

    bridge._deliver_artifact({"content": "c"})
    kw = _FakeLogstream.last
    assert kw["metadata"] == {}
    assert kw["created_by"] == "test:op:gap108"
    assert kw["content"] == "c"
    assert kw["kind"] == "note"

    bridge._deliver_artifact({"content": "c2", "metadata": {"k": "v"}})
    assert _FakeLogstream.last["metadata"] == {"k": "v"}


# ---------------------------------------------------------------------------
# 13. kg_invalidate: ended None/"" normalise to "", delivery maps to None
# ---------------------------------------------------------------------------

def test_kg_invalidate_ended_normalisation(monkeypatch):
    """ended=None/'' queues as '' and delivers as None; explicit dates pass
    through both ways."""

    class DummyKG:
        last_ended = "unset"

        def __init__(self, db_path=None):
            pass

        def invalidate(self, subject, predicate, obj, ended=None):
            DummyKG.last_ended = ended

    monkeypatch.setattr(mempalace_bridge, "KnowledgeGraph", DummyKG)
    bridge = MemPalaceBridge("test:op:gap108")

    bridge.kg_invalidate("s", "p", "o")
    item = bridge._outbound.get_nowait()
    assert item[2]["ended"] == ""  # queued quirk: `ended or ""`
    bridge._deliver_kg("invalidate", item[2])
    assert DummyKG.last_ended is None  # delivery: `or None`

    bridge.kg_invalidate("s", "p", "o", ended="2027-01-01")
    item2 = bridge._outbound.get_nowait()
    assert item2[2]["ended"] == "2027-01-01"
    bridge._deliver_kg("invalidate", item2[2])
    assert DummyKG.last_ended == "2027-01-01"


# ---------------------------------------------------------------------------
# 14. _writer_loop: in-memory failure uncounted (metric gap, no fix)
# ---------------------------------------------------------------------------

def test_writer_loop_inmemory_failure_not_counted(bridge):
    """GAP/quirk (no production change): a failed in-memory delivery logs
    but increments neither outbound_sent nor outbound_failed - only the
    spilled path counts outbound_failed. Pinned."""
    bridge._enqueue("status", "x", {}, correlation_id="cid")
    bridge._outbound.put_nowait(None)  # shutdown sentinel after the item

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    bridge._deliver = boom
    bridge._stop.clear()
    thread = __import__("threading").Thread(target=bridge._writer_loop,
                                          daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()

    metrics = bridge.get_metrics()
    assert metrics["outbound_queued"] == 1
    assert metrics["outbound_sent"] == 0
    assert metrics["outbound_failed"] == 0  # <- the recorded gap


# ---------------------------------------------------------------------------
# 15. stop() before start() is a safe no-op
# ---------------------------------------------------------------------------

def test_stop_before_start_is_noop():
    """stop() on a never-started bridge sets the stop event and returns
    without touching missing threads."""
    bridge = MemPalaceBridge("test:op:gap108")
    assert bridge.stop(timeout=0.5) is None
    assert bridge._stop.is_set()


# ---------------------------------------------------------------------------
# 16. _drain_spill: empty/blank file yields [] and removes it
# ---------------------------------------------------------------------------

def test_drain_spill_empty_file_removes(bridge):
    """An empty or blank spill file is not an error: [] and the file is
    consumed (missing-file and corrupted-line cases are covered elsewhere)."""
    from pathlib import Path
    spill = Path(bridge._spill_path)
    spill.write_text("\n   \n")
    assert bridge._drain_spill() == []
    assert not spill.exists()