"""L2 recorder upgrade tests (recorded fixtures, no network, no credentials).

The upgrade records the FULL reconstructed ladder per applied message instead
of the top-of-book summary, behind the KALSHI_L2_RECORD env knob whose default
is OFF, so the existing L1 tape and every recorded figure are unchanged by
default. The recorder already maintains the whole book in memory
(apply_snapshot/apply_delta); this is a storage change, not a subscription
change.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "kalshi_depth_recorder.py"

SPEC = importlib.util.spec_from_file_location("kalshi_depth_recorder_l2_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

SNAP = {
    "market_ticker": "KXBTC15M-26DEC041200-00",
    "yes_dollars_fp": [["0.6000", "300.00"], ["0.5800", "120.00"]],
    "no_dollars_fp": [["0.3900", "80.00"], ["0.4100", "40.00"]],
}
DELTA = {
    "market_ticker": "KXBTC15M-26DEC041200-00",
    "price_dollars": "0.6000",
    "delta_fp": "-50.00",
    "side": "yes",
    "client_order_id": "hb-abc-123",
    "ts_ms": 1764840000000,
}


def _recorder(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    return MOD.Recorder()


def test_subscribe_payload_never_uses_market_ids():
    # the silent-empty trap: an id-only subscribe is acknowledged then streams
    # nothing. market_tickers is the only selector that works on this channel.
    p = MOD.subscribe_payload({"KXBTC15M-26DEC041200-00"})
    params = p["params"]
    assert params["market_tickers"] == ["KXBTC15M-26DEC041200-00"]
    assert "market_ids" not in params and "market_id" not in params
    assert params["channels"] == ["orderbook_delta", "trade"]
    assert p["cmd"] == "subscribe"


def test_l2_row_carries_the_full_ladder_and_our_fill_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "L2_RECORD", True)
    rec = _recorder(tmp_path, monkeypatch)
    rec.apply_snapshot(SNAP)
    rec.apply_delta(DELTA)  # 300 - 50 = 250 left at the 60c yes level
    rec.log_l2(dict(DELTA, market_ticker=SNAP["market_ticker"]), 1764840001000)
    rows = [json.loads(l) for l in
            (tmp_path / "l2_kxbtc15m.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    r = rows[0]
    assert r["type"] == "l2"
    assert [60, 58] == [lvl[0] for lvl in r["yes"]]      # bid-ordered
    assert [59, 61] == [lvl[0] for lvl in r["no"]]       # YES-ask mapping,
    # best-ask-first - the same direction _top's summarized ask ladder uses
    assert r["yes"][0] == [60, 25000]    # the delta applied; sizes are
                                         # fixed-point (x100) as in the book
    assert r["client_order_id"] == "hb-abc-123"          # our own fill is tagged
    assert r["delta_fp"] == "-50.00"
    assert rec.l2_logged == 1


def test_l2_default_off_writes_only_the_l1_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "L2_RECORD", False)
    rec = _recorder(tmp_path, monkeypatch)
    rec.apply_snapshot(SNAP)
    rec.log_book(SNAP["market_ticker"], 1764840001000)
    assert not (tmp_path / "l2_kxbtc15m.jsonl").exists()
    rows = [json.loads(l) for l in
            (tmp_path / "book_kxbtc15m.jsonl").read_text().splitlines()]
    assert rows[0]["yes_bid"] == 60 and rows[0]["yes_bid_size"] == 300


def test_write_failure_accounting_is_unchanged_in_l2_mode(tmp_path, monkeypatch):
    """A full volume must not change the accounting: _write counts the failure
    and returns False, log_book neither raises into the event loop nor counts
    the row (the 4h22m gap's root cause was the opposite of both)."""
    monkeypatch.setattr(MOD, "L2_RECORD", True)
    rec = _recorder(tmp_path, monkeypatch)
    rec.apply_snapshot(SNAP)

    class _FullFH:
        def write(self, *_a):
            raise OSError(28, "No space left on device")

        def flush(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(rec, "_fh", lambda *a, **kw: _FullFH())
    rec.log_l2({"market_ticker": SNAP["market_ticker"]}, 1764840001000)
    assert rec.write_fails == 1     # counted once, at the write site
    assert rec.books_logged == 0    # the row never landed
    # the heartbeat still reports it (d9f26cc) and the loop is never interrupted
    assert "write_fails=1" in MOD.heartbeat_fields(rec, 0, 0)


def test_disk_rate_shape_is_what_the_estimate_assumed(tmp_path, monkeypatch):
    """The estimate behind real-time mode: an L2 row is the full ladder plus
    five delta fields; the L1 row is eight scalars. Pin the ratio on a
    realistic ladder so a future change that makes L2 rows unbounded (or
    silently truncates the ladder) fails here."""
    deep = dict(SNAP)
    deep["yes_dollars_fp"] = [["%.4f" % (0.60 - 0.01 * i), "300.00"]
                              for i in range(12)]
    deep["no_dollars_fp"] = [["%.4f" % (0.39 - 0.01 * i), "80.00"]
                             for i in range(12)]
    monkeypatch.setattr(MOD, "L2_RECORD", True)
    rec = _recorder(tmp_path, monkeypatch)
    rec.apply_snapshot(deep)
    rec.log_l2({"market_ticker": SNAP["market_ticker"]}, 1764840001000)
    l2 = (tmp_path / "l2_kxbtc15m.jsonl").read_text()
    monkeypatch.setattr(MOD, "L2_RECORD", False)
    rec2 = _recorder(tmp_path, monkeypatch)
    rec2.apply_snapshot(deep)
    rec2.log_book(SNAP["market_ticker"], 1764840001000)
    l1 = (tmp_path / "book_kxbtc15m.jsonl").read_text()
    assert 1.5 < len(l2) / len(l1) < 8.0   # measured ~3x on a realistic ladder

# ------------- the standby-twin guard (GAP 2026-12-10) -------------
def _lock(tmp_path, monkeypatch, pid_text):
    """Point the recorder's lock at a tmp file containing pid_text."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "LOCK_PATH", str(tmp_path / ".recorder.lock"))
    (tmp_path / ".recorder.lock").write_text(pid_text + "\n")


def test_foreign_live_lock_makes_a_writer_yield(tmp_path, monkeypatch):
    """A takeover is noticed: a foreign live PID in the lock file adopts
    standby, so a process that started as primary cannot keep appending to a
    rolled inode (the 1772 MB segment against a 300 MB cap)."""
    _lock(tmp_path, monkeypatch, "12345")
    monkeypatch.setattr(MOD, "_pid_alive", lambda pid: True)
    rec = MOD.Recorder()
    rec._lock_regime = True   # what main() establishes before the loop starts
    assert rec.standby is False
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is False
    assert rec.standby is True, "the yield must be permanent, not per-call"


def test_own_pid_in_the_lock_does_not_yield(tmp_path, monkeypatch):
    _lock(tmp_path, monkeypatch, str(os.getpid()))
    monkeypatch.setattr(MOD, "_pid_alive", lambda pid: True)
    rec = MOD.Recorder()
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is not False


def test_dead_foreign_pid_does_not_yield(tmp_path, monkeypatch):
    """A stale lock must not stop the surviving standby from taking over."""
    _lock(tmp_path, monkeypatch, "12345")
    monkeypatch.setattr(MOD, "_pid_alive", lambda pid: False)
    rec = MOD.Recorder()
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is not False
    assert rec.standby is False


def test_the_takeover_check_is_throttled(tmp_path, monkeypatch):
    """_write runs per record (~1500/s), so the lock read is throttled: a
    writer that just checked keeps writing for up to a second even if a foreign
    lock appears in between. Bounding duplicate-writer damage to one second of
    rows is the trade; a syscall on every record is not."""
    import time
    _lock(tmp_path, monkeypatch, "12345")
    monkeypatch.setattr(MOD, "_pid_alive", lambda pid: True)
    rec = MOD.Recorder()
    rec._lock_regime = True
    rec._lock_checked_at = time.monotonic()      # "just checked"
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is not False, \
        "within the throttle window the write must proceed"
    rec._lock_checked_at = 0.0                   # window elapsed
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is False, \
        "once the window elapses the takeover is noticed"


def test_the_guard_is_not_armed_outside_the_lock_regime(tmp_path, monkeypatch):
    """A Recorder built outside main()'s lock regime has no lock to lose, so it
    must not yield to an unrelated process that owns the path's lock file. This
    is the isolation a test run (or a one-off probe) depends on."""
    _lock(tmp_path, monkeypatch, "12345")
    monkeypatch.setattr(MOD, "_pid_alive", lambda pid: True)
    rec = MOD.Recorder()
    assert rec._lock_regime is False
    assert rec._write("KXBTC15M", "l2", {"market_ticker": "T"}) is not False
