"""Local-only session PnL reconciliation tests.

The local reference is authoritative. Correctable in-memory drift is repaired;
only unresolved local drift emits reconcile.mismatch.
"""

import json
from types import SimpleNamespace

import pytest

import config
import pnl_reconcile


class FakeLocalDB:
    def __init__(self, ledger_total=0.0, batch_error=None):
        self.ledger_total = ledger_total
        self.batch_error = batch_error
        self.batch_writes = []

    def get_total_realized_pnl(self, venue=""):
        return self.ledger_total

    def set_bot_state_batch(self, states):
        if self.batch_error is not None:
            raise self.batch_error
        self.batch_writes.append(dict(states))
        return True


class EmitRecorder:
    def __init__(self):
        self.events = []

    def __call__(self, source, event_type, payload, **kwargs):
        self.events.append({"source": source, "event_type": event_type,
                            "payload": payload, "kwargs": kwargs})


def _state(pnl):
    return SimpleNamespace(session_pnl=pnl, realized_pnl=pnl)


@pytest.fixture
def live_mode(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)


@pytest.fixture
def emit_recorder(monkeypatch):
    rec = EmitRecorder()
    monkeypatch.setattr("emit.emit_event", rec)
    return rec


def test_consistent_local_state_needs_no_repair(live_mode, emit_recorder):
    db = FakeLocalDB(ledger_total=10.0)
    st = _state(10.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=db)
    assert res.consistent is True
    assert res.corrected is False
    assert res.drift == {"local_state": 0.0}
    assert st.session_pnl == 10.0
    assert db.batch_writes == []
    assert emit_recorder.events == []


def test_local_state_drift_is_corrected_without_mismatch(live_mode, emit_recorder):
    db = FakeLocalDB(ledger_total=3.5)
    st = _state(5.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=db)
    assert st.session_pnl == 3.5
    assert st.realized_pnl == 3.5
    assert res.corrected is True
    assert res.consistent is True
    assert len(db.batch_writes) == 1
    assert db.batch_writes[0]["session_pnl"] == pytest.approx(3.5)
    assert "pnl_reconcile_ts" in db.batch_writes[0]
    assert emit_recorder.events == []


def test_ambiguous_zero_emits_only_unresolved_local_drift(live_mode, emit_recorder):
    db = FakeLocalDB(ledger_total=0.0)
    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=db)
    assert st.session_pnl == 4.0
    assert res.corrected is False
    assert res.consistent is False
    assert res.drift == {"local_state": 4.0}
    assert db.batch_writes == []
    assert any("not auto-corrected" in note for note in res.notes)
    mismatch = [event for event in emit_recorder.events
                if event["event_type"] == "reconcile.mismatch"]
    assert len(mismatch) == 1
    assert mismatch[0]["payload"]["source"] == "local_state"
    assert mismatch[0]["payload"]["reference"] == 0.0
    assert mismatch[0]["payload"]["drift"] == {"local_state": 4.0}
    assert "local_state" in mismatch[0]["kwargs"]["key"]


def test_local_reference_db_error_skips_correction_and_alert(live_mode, emit_recorder):
    class BrokenDB(FakeLocalDB):
        def get_total_realized_pnl(self, venue=""):
            raise RuntimeError("db down")

    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=BrokenDB())
    assert res.reference is None
    assert st.session_pnl == 4.0
    assert res.corrected is False
    assert res.consistent is True
    assert res.drift == {}
    assert any("reference unavailable" in note for note in res.notes)
    assert emit_recorder.events == []


def test_dry_run_reference_uses_paper_mode(monkeypatch, emit_recorder):
    monkeypatch.setattr(config, "DRY_RUN", True)
    import paper_mode
    monkeypatch.setattr(paper_mode, "pnl", lambda: 2.5)
    db = FakeLocalDB(ledger_total=99.0)
    st = _state(0.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=db)
    assert res.reference == 2.5
    assert st.session_pnl == 2.5
    assert res.consistent is True
    assert emit_recorder.events == []


def test_dry_run_paper_read_failure_skips_without_ledger_fallback(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    import paper_mode

    def _fail():
        raise RuntimeError("paper state unreadable")

    monkeypatch.setattr(paper_mode, "pnl", _fail)
    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(
        st, local_db=FakeLocalDB(ledger_total=2.0), emit=False)
    assert res.reference is None
    assert res.consistent is True
    assert res.corrected is False
    assert st.session_pnl == 4.0
    assert any("reference unavailable" in note for note in res.notes)


def test_dry_run_ambiguous_zero_does_not_zero_local_state(monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    import paper_mode
    monkeypatch.setattr(paper_mode, "pnl", lambda: 0.0)
    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(
        st, local_db=FakeLocalDB(ledger_total=0.0), emit=False)
    assert st.session_pnl == 4.0
    assert res.corrected is False
    assert res.consistent is False
    assert any("not auto-corrected" in note for note in res.notes)


def test_batch_write_failure_does_not_undo_local_correction(live_mode, emit_recorder):
    db = FakeLocalDB(ledger_total=2.0, batch_error=RuntimeError("read only"))
    st = _state(5.0)
    res = pnl_reconcile.reconcile_session_pnl(st, local_db=db)
    assert st.session_pnl == 2.0
    assert res.corrected is True
    assert res.consistent is True
    assert any("batch re-write failed" in note for note in res.notes)
    assert emit_recorder.events == []


def test_unresolved_drift_emit_failure_does_not_raise(live_mode, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("outbox down")

    monkeypatch.setattr("emit.emit_event", _boom)
    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(
        st, local_db=FakeLocalDB(ledger_total=0.0))
    assert res.consistent is False


def test_emit_false_suppresses_unresolved_drift_event(live_mode, emit_recorder):
    st = _state(4.0)
    res = pnl_reconcile.reconcile_session_pnl(
        st, local_db=FakeLocalDB(ledger_total=0.0), emit=False)
    assert res.consistent is False
    assert emit_recorder.events == []


def test_maybe_reconcile_throttles(live_mode):
    db = FakeLocalDB(ledger_total=1.0)
    st = _state(1.0)
    kwargs = dict(local_db=db, interval_s=600.0, emit=False)
    first = pnl_reconcile.maybe_reconcile_session_pnl(st, now=1000.0, **kwargs)
    assert first is not None
    assert pnl_reconcile.maybe_reconcile_session_pnl(st, now=1300.0, **kwargs) is None
    assert pnl_reconcile.maybe_reconcile_session_pnl(st, now=1700.0, **kwargs) is not None


def test_reconcile_due_gates_hot_path_and_never_raises():
    st = _state(1.0)
    assert pnl_reconcile.reconcile_due(st, interval_s=600.0, now=1000.0) is True
    st._last_pnl_reconcile_ts = 1000.0
    assert pnl_reconcile.reconcile_due(st, interval_s=600.0, now=1300.0) is False
    assert pnl_reconcile.reconcile_due(st, interval_s=600.0, now=1601.0) is True
    st._last_pnl_reconcile_ts = "junk"
    assert pnl_reconcile.reconcile_due(st, interval_s=600.0, now=1601.0) is True
    assert pnl_reconcile.reconcile_due(object(), interval_s=600.0, now=1601.0) is True


def test_to_dict_is_json_serializable(live_mode):
    st = _state(1.5)
    res = pnl_reconcile.reconcile_session_pnl(
        st, local_db=FakeLocalDB(ledger_total=1.5), emit=False)
    payload = res.to_dict()
    json.dumps(payload)
    assert set(payload) == {"reference", "local_state", "tolerance", "drift",
                            "corrected", "consistent", "notes"}
