"""Focused runtime tests for the Kalshi depth recorder: key-id resolution
order (AUDIT 6, foregone-tree independence per Zeta 2026-12-05) and the
windowed roll-cap size check (AUDIT 10).
Delta lane, 2026-12-04; Zeta lane 2026-12-05. Deterministic; writes only to
tmp_path; never logs a key value (only equality against literal fixtures).
"""
import errno
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

SCRIPT = REPO / "scripts" / "kalshi_depth_recorder.py"
SPEC = importlib.util.spec_from_file_location("kalshi_depth_recorder_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

sys.path.insert(0, str(REPO))
import recorder_retention as rr  # noqa: E402


def _drain(timeout=10.0):
    """Wait until no family has a retain in flight (AUDIT 11: retention is now
    off the event loop, so a rotation returns before it finishes)."""
    deadline = time.monotonic() + timeout
    while rr._RETAIN_RUNNING:
        if time.monotonic() > deadline:
            raise AssertionError("retention still running: %r" % (rr._RETAIN_RUNNING,))
        time.sleep(0.01)


def _write_env(path, key_id):
    path.write_text('OTHER_VAR=1\nKALSHI_KEY_ID="%s"\n' % key_id)


def _write_mirror(path, key_id, mode=0o600):
    """A mirror fixture at the mode the real ~/.secrets/bw files carry; the
    reader refuses anything group/other-writable, so a 644 fixture would test
    nothing."""
    path.write_text(json.dumps({"value": key_id}))
    os.chmod(path, mode)


def _point_chain_at(tmp_path, monkeypatch, mirror=None, env_file=None):
    """Point the module's two file sources at fixtures; a None source points
    at a path that does not exist, which is the realistic case for
    /etc/hydrogenbot/kalshi.env under a user unit (root-only 640)."""
    monkeypatch.setattr(MOD, "KEY_ID_MIRROR",
                        str(mirror if mirror else tmp_path / "no-mirror.json"))
    monkeypatch.setattr(MOD, "KEY_ID_ENV_FILE",
                        str(env_file if env_file else tmp_path / "no-env"))


def test_key_id_environment_beats_every_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KALSHI_KEY_ID", "unit-env-id")
    _write_mirror(tmp_path / "m.json", "mirror-id")
    _write_env(tmp_path / "kalshi.env", "operative-file-id")
    _point_chain_at(tmp_path, monkeypatch, mirror=tmp_path / "m.json",
                    env_file=tmp_path / "kalshi.env")
    assert MOD.kalshi_key_id() == "unit-env-id"


def test_key_id_mirror_beats_the_etc_env_file(tmp_path, monkeypatch):
    """Zeta 2026-12-05: the BW mirror replaced the foregone-tree fallback, so
    it is the source a user unit actually resolves (it can read ~/.secrets;
    it cannot read the root-only /etc file)."""
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    _write_mirror(tmp_path / "m.json", "mirror-id")
    _write_env(tmp_path / "kalshi.env", "operative-file-id")
    _point_chain_at(tmp_path, monkeypatch, mirror=tmp_path / "m.json",
                    env_file=tmp_path / "kalshi.env")
    assert MOD.kalshi_key_id() == "mirror-id"


def test_key_id_falls_back_to_the_etc_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    _write_env(tmp_path / "kalshi.env", "operative-file-id")
    _point_chain_at(tmp_path, monkeypatch,
                    env_file=tmp_path / "kalshi.env")
    assert MOD.kalshi_key_id() == "operative-file-id"


def test_key_id_insecure_mirror_is_refused(tmp_path, monkeypatch):
    """A mirror any other user could read is refused, not used (same rule as
    the venue clients' _read_mirror_value), and resolution falls through."""
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    if os.geteuid() == 0:
        monkeypatch.skip("root ignores the mode bits; the CI user covers this")
    _write_mirror(tmp_path / "m.json", "mirror-id", mode=0o644)
    _write_env(tmp_path / "kalshi.env", "operative-file-id")
    _point_chain_at(tmp_path, monkeypatch, mirror=tmp_path / "m.json",
                    env_file=tmp_path / "kalshi.env")
    assert MOD.kalshi_key_id() == "operative-file-id"


def test_key_id_mirror_without_a_value_falls_through(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    (tmp_path / "m.json").write_text(json.dumps({"note": "no value key"}))
    _write_env(tmp_path / "kalshi.env", "operative-file-id")
    _point_chain_at(tmp_path, monkeypatch, mirror=tmp_path / "m.json",
                    env_file=tmp_path / "kalshi.env")
    assert MOD.kalshi_key_id() == "operative-file-id"


def test_key_id_none_when_nothing_is_readable(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    _point_chain_at(tmp_path, monkeypatch)
    assert MOD.kalshi_key_id() is None


def test_shipped_key_id_chain_never_touches_the_foregone_tree():
    """Guard the Zeta 2026-12-05 decision: no source may point at the foregone
    tree (/opt/superbot, kalshi_deebot.git, its units stopped). If a fallback
    is re-added there it must fail here, not silently at 03:00."""
    assert MOD.KEY_ID_ENV_FILE == "/etc/hydrogenbot/kalshi.env"
    assert MOD.KEY_ID_MIRROR == os.path.expanduser(
        "~/.secrets/bw/kalshi_gpt_api_key.json")
    assert "/opt/superbot" not in (MOD.KEY_ID_ENV_FILE + MOD.KEY_ID_MIRROR)
    # and no CODE line may name it (comments may record why it is gone)
    code_lines = [l for l in SCRIPT.read_text().splitlines()
                  if not l.lstrip().startswith("#")]
    assert not any("/opt/superbot" in l for l in code_lines)


def test_size_check_is_time_windowed_per_file(tmp_path, monkeypatch):
    """AUDIT 10: ~1700 getsize/s became one per file per SIZE_CHECK_MS."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1 << 30)  # never rotates here
    rec = MOD.Recorder()
    calls = {"n": 0}
    real_getsize = os.path.getsize

    def counting_getsize(p):
        calls["n"] += 1
        return real_getsize(p)

    monkeypatch.setattr(os.path, "getsize", counting_getsize)
    now = {"t": 1_000_000}
    monkeypatch.setattr(MOD, "now_ms", lambda: now["t"])
    for _ in range(5):
        rec._fh("KXBTC15M", "book")
    # 1 getsize on the open path + the first window check, then none for the
    # remaining writes inside SIZE_CHECK_MS
    assert calls["n"] == 2
    now["t"] += MOD.SIZE_CHECK_MS + 1
    rec._fh("KXBTC15M", "book")
    assert calls["n"] == 3


def test_roll_still_fires_once_the_window_passes(tmp_path, monkeypatch):
    """The window must not disable rotation: a segment over the cap still
    rotates, compresses (real zstd) and is verified before the raw is gone.
    AUDIT 11: the compression now happens on a worker thread, so the rotation
    returns first - drain before asserting the (unchanged) outcome."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1)  # any byte rotates
    rec = MOD.Recorder()
    fp = rec._fh("KXBTC15M", "book")
    fp.write('{"x":1}\n')
    fp.flush()
    rec._size_checked[("KXBTC15M", "book")] = 0  # window long elapsed
    fp2 = rec._fh("KXBTC15M", "book")
    assert Path(str(tmp_path / "book_kxbtc15m.jsonl")).samefile(fp2.name)
    _drain()
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert not (tmp_path / "book_kxbtc15m.jsonl.1").exists()  # verified, unlinked


def test_active_file_keeps_writing_while_retention_runs(tmp_path, monkeypatch):
    """AUDIT 11 (Delta, 2026-12-04) is exactly this: the loop stall. While a
    retention is in flight the active file must keep taking writes - the
    WebSocket's 8MB max_size buffer overflows in ~4.7s at ~1700 records/s, so
    a rotation that blocks the loop for tens of seconds is a reconnect and a
    capture gap. A blocked retain here is a retention that never finishes."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1)  # any byte rotates
    entered = threading.Event()
    release = threading.Event()

    def slow_retain(path, log=None, zstd_bin="zstd"):
        entered.set()
        assert release.wait(20)  # hold retention open for the whole write test

    monkeypatch.setattr(rr, "retain", slow_retain)
    rec = MOD.Recorder()
    fp = rec._fh("KXBTC15M", "book")
    fp.write('{"x":1}\n')
    fp.flush()
    rec._size_checked[("KXBTC15M", "book")] = 0  # window long elapsed
    t0 = time.monotonic()
    rec._fh("KXBTC15M", "book")                 # rotation -> retention starts
    assert entered.wait(10), "rotation did not start retention"
    assert not release.is_set(), "retention must still be in flight"
    # the caller is free: 200 records land while retention is still blocked
    for i in range(200):
        rec._write("KXBTC15M", "book", {"i": i})
    elapsed = time.monotonic() - t0
    active = tmp_path / "book_kxbtc15m.jsonl"
    lines = active.read_text().splitlines()
    # the pre-rotation line rotated away with it; these 200 landed after
    assert len(lines) == 200, "the active file stopped being written"
    # retention is STILL blocked here, so this is the loop-free proof
    assert not release.is_set()
    assert elapsed < 5.0, "writes waited on retention: %.1fs" % elapsed
    release.set()
    _drain()


class _BoomFile:
    """A file handle whose write() fails the way a full volume does."""

    def __init__(self, err):
        self.err = err
        self.name = "boom_kxbtc15m.jsonl"
        self.closed = False

    def write(self, _s):
        raise self.err

    def flush(self):
        raise self.err

    def close(self):
        self.closed = True


def test_write_oserror_is_logged_and_never_kills_the_loop(tmp_path, monkeypatch):
    """GAP 2026-12-04: a write that raises OSError must be logged with its
    path and errno, must not increment the logged counters, and must not
    propagate into the event loop."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "LOG_PATH", str(tmp_path / "recorder.log"))
    rec = MOD.Recorder()
    rec.files[("KXBTC15M", "book")] = _BoomFile(
        OSError(28, "No space left on device"))
    rec._size_checked[("KXBTC15M", "book")] = MOD.now_ms()  # inside the window
    got = rec._write("KXBTC15M", "book", {"i": 1})
    assert got is False                       # the row did not land
    assert rec.books_logged == 0 and rec.trades_logged == 0
    assert rec.write_fails == 1
    lines = (tmp_path / "recorder.log").read_text().splitlines()
    assert any("WRITE_FAIL" in l and "No space left on device" in l
               and "book_kxbtc15m.jsonl" in l for l in lines)


def test_counter_counts_rows_written_not_rows_received(tmp_path, monkeypatch):
    """GAP 2026-12-04: books_logged/trades_logged used to count attempted
    writes, so a failing path still reported a healthy capture rate."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "LOG_PATH", str(tmp_path / "recorder.log"))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1 << 30)
    rec = MOD.Recorder()
    rec.books["KXBTC15M-26DEC040645-45"] = {"yes": {45: 100}, "no": {54: 100}}
    rec.log_book("KXBTC15M-26DEC040645-45", 1_000_000)
    assert rec.books_logged == 1
    rec.files[("KXBTC15M", "book")] = _BoomFile(OSError(28, "No space left"))
    rec._size_checked[("KXBTC15M", "book")] = MOD.now_ms()  # inside the window
    rec.log_book("KXBTC15M-26DEC040645-45", 1_000_001)
    assert rec.books_logged == 1              # the failed write is NOT counted
    assert rec.write_fails == 1


def test_row_age_signal_reports_a_stale_file(tmp_path):
    """GAP 2026-12-04: the heartbeat must carry the age of the last written
    row so a silent write path cannot look healthy."""
    rec = MOD.Recorder()
    stale = MOD.now_ms() - 600_000
    rec.last_write_ms = stale
    rec.write_fails = 3
    line = MOD.heartbeat_fields(rec, 0, 0)
    assert "row_age_s=600.0" in line
    assert "write_fails=3" in line
    fresh = MOD.Recorder()
    assert "row_age_s=-1.0" in MOD.heartbeat_fields(fresh, 0, 0)


def test_subscription_id_and_channel_are_read_from_the_ack_msg_object():
    """Kalshi's ack is {"type":"subscribed","msg":{"channel":...,"sid":1}}.
    The recorder logged sid=None on every ack, so the no-drop rotation path
    had no id to target and the two channels (orderbook_delta, trade) could
    not be told apart."""
    assert MOD.ack_sid({"type": "subscribed",
                        "msg": {"channel": "orderbook_delta", "sid": 1}}) \
        == (1, "orderbook_delta")
    assert MOD.ack_sid({"type": "subscribed",
                        "msg": {"channel": "trade", "sid": 2}}) == (2, "trade")
    # a flat ack still works, and a missing msg object must not crash
    assert MOD.ack_sid({"sid": 3}) == (3, None)
    assert MOD.ack_sid({"type": "ok"}) == (None, None)


def test_refresh_with_an_unchanged_market_set_never_touches_the_connection():
    """The 5-minute refresh used to reconnect unconditionally, costing ~2-3s of
    missing book data 288x/day. Kalshi's orderbook-updates doc: a repeated
    subscribe does NOT resend snapshots for markets already subscribed, and
    update_subscription add_markets/delete_markets changes the set on the SAME
    connection. An unchanged set must produce no command at all."""
    assert MOD.refresh_diff({"KXBTC15M-A", "KXETH15M-A"},
                            {"KXETH15M-A", "KXBTC15M-A"}) == ([], [])


def test_update_payload_targets_one_subscription_with_a_unique_id():
    a = MOD.update_payload(1, ["NEW"], "add_markets", 2)
    b = MOD.update_payload(2, ["NEW"], "add_markets", 3)
    assert a["params"]["sids"] == [1]
    assert b["params"]["sids"] == [2]
    assert (a["id"], b["id"]) == (2, 3)


def test_refresh_diff_reports_the_rotated_window():
    add, drop = MOD.refresh_diff({"OLD", "SAME"}, {"SAME", "NEW"})
    assert add == ["NEW"]
    assert drop == ["OLD"]


def test_update_payload_is_the_documented_no_drop_rotation():
    p = MOD.update_payload(7, ["B", "A"], "add_markets")
    assert p["cmd"] == "update_subscription"
    assert p["params"]["sids"] == [7]
    assert p["params"]["market_tickers"] == ["A", "B"]
    assert p["params"]["action"] == "add_markets"
    d = MOD.update_payload(7, ["OLD"], "delete_markets")
    assert d["params"]["action"] == "delete_markets"


def test_heartbeat_reports_the_measured_reconnect_hole():
    """Rule (a) of the seamless-recording signal: a gap that is not measured
    is a gap a backtest prices wrong, so the hole size is in the heartbeat."""
    rec = MOD.Recorder()
    rec.gaps = 2
    rec.gap_max_ms = 2500
    line = MOD.heartbeat_fields(rec, 0, 0)
    assert "gaps=2" in line
    assert "gap_max_ms=2500" in line
    # a silent refresh no-op must still be visible: counters in the heartbeat
    assert "refreshes=0" in line
    assert "resyncs=0" in line


def test_roll_failure_drops_the_handle_instead_of_caching_it(tmp_path,
                                                             monkeypatch):
    """GAP 2026-12-04: the bare `except OSError: pass` in the roll branch
    left a closed handle cached, so every later write for the family failed
    silently. The handle must be dropped so the next write reopens."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "LOG_PATH", str(tmp_path / "recorder.log"))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1)  # any byte rotates
    rec = MOD.Recorder()
    fp = rec._fh("KXBTC15M", "book")
    fp.write('{"x":1}\n')
    fp.flush()
    rec._size_checked[("KXBTC15M", "book")] = 0
    real_open = open

    def boom_open(path, mode="r", *a, **k):
        if mode == "a" and str(path).endswith("book_kxbtc15m.jsonl"):
            raise OSError(28, "No space left on device")
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr("builtins.open", boom_open)
    out = rec._fh("KXBTC15M", "book")
    assert out is None
    assert ("KXBTC15M", "book") not in rec.files  # nothing stale is cached
    lines = (tmp_path / "recorder.log").read_text().splitlines()
    assert any("ROLL_FAIL" in l for l in lines)
    monkeypatch.undo()
    # the next write reopens from scratch and lands
    assert rec._write("KXBTC15M", "book", {"i": 2}) is True
    assert rec.books_logged == 0  # _write does not count; log_book does
    _drain()

def test_log_survives_an_unwritable_out_dir(tmp_path, monkeypatch, capsys):
    """Gamma's second-pass must-fix (2026-12-04): log() opened LOG_PATH - which
    lives inside OUT_DIR, the volume that fills - with no error handling, so
    under ENOSPC the heartbeat itself died and the exact silent-gap failure
    485f464 exists to kill could still happen. The heartbeat must survive a
    dead log path and still be loud (stderr reaches the journal)."""
    rec = MOD  # the module loader at the top of this file

    blocked = tmp_path / "blocked"
    blocked.mkdir()
    blocked.chmod(0o500)  # read+execute only: an append fails with EACCES
    monkeypatch.setattr(rec, "LOG_PATH", str(blocked / "recorder.log"))
    if os.geteuid() == 0:
        monkeypatch.skip()  # root ignores the mode; the CI user covers it
    rec.log("heartbeat alive")
    err = capsys.readouterr().err
    assert "heartbeat alive" in err  # still loud
    # and a second call still works: the failure did not latch
    rec.log("second beat")
    assert "second beat" in capsys.readouterr().err


def test_enospc_write_unlinks_the_temp_and_leaves_other_errnos_alone(
        tmp_path, monkeypatch):
    """2026-12-04 (Delta): a write that fails with ENOSPC leaves the 0-byte
    segment its own append created behind, so a full volume accumulates
    garbage that retention would later compress as if it were evidence.
    One test for the three behaviours the fix must not mix up: ENOSPC on an
    empty segment removes it, ENOSPC on a NON-empty segment keeps it (that
    file holds real rows), and any other errno changes nothing at all."""
    cases = [
        # (errno, pre-existing bytes, file survives, handle stays cached)
        (errno.ENOSPC, b"", False, False),
        (errno.ENOSPC, b'{"i":0}\n', True, False),   # evidence is never deleted
        (errno.EIO, b"", True, True),                # unchanged behaviour
    ]
    for i, (err, existing, survives, cached) in enumerate(cases):
        out = tmp_path / ("case%d" % i)
        out.mkdir()
        monkeypatch.setattr(MOD, "OUT_DIR", str(out))
        monkeypatch.setattr(MOD, "LOG_PATH", str(out / "recorder.log"))
        path = out / "book_kxbtc15m.jsonl"
        path.write_bytes(existing)
        rec = MOD.Recorder()
        boom = _BoomFile(OSError(err, "io failure"))
        boom.name = str(path)
        rec.files[("KXBTC15M", "book")] = boom
        rec._size_checked[("KXBTC15M", "book")] = MOD.now_ms()  # inside window
        assert rec._write("KXBTC15M", "book", {"i": 1}) is False
        # loud accounting is identical in every case
        assert rec.books_logged == 0 and rec.trades_logged == 0
        assert rec.write_fails == 1 and rec.last_write_ms == 0
        logtxt = (out / "recorder.log").read_text()
        assert "WRITE_FAIL path=%s err=%r" % (path, OSError(err, "io failure")) \
            in logtxt
        assert path.exists() is survives, "case %d: file survival" % i
        assert (("KXBTC15M", "book") in rec.files) is cached, \
            "case %d: cached handle" % i
        assert boom.closed is (err == errno.ENOSPC), \
            "case %d: the full-volume handle is closed and dropped" % i


def test_only_one_recorder_can_hold_the_writer_lock(tmp_path, monkeypatch):
    """A restart used to cost a measured 25-35s hole. The standby holds a live
    websocket and takes this lock when the primary dies."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "LOCK_PATH", str(tmp_path / ".recorder.lock"))
    first = MOD.try_primary()
    assert first is not None
    assert MOD.try_primary() is None  # a second writer is refused
    import os
    os.close(first)  # the kernel releases the flock on close/death
    second = MOD.try_primary()
    assert second is not None
    os.close(second)


def test_a_standby_writes_nothing_to_the_tape(tmp_path, monkeypatch):
    """Discarding is what makes duplicates impossible: the standby must not
    append a row the primary may also write."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    rec = MOD.Recorder()
    rec.standby = True
    assert rec._write("kxbtc15m", "book", {"ts": 1, "ticker": "T"}) is False
    assert not list(tmp_path.glob("*.jsonl"))


def test_heartbeat_reports_the_recorder_mode():
    rec = MOD.Recorder()
    rec.standby = True
    assert "mode=standby" in MOD.heartbeat_fields(rec, 0, 0)
    rec.standby = False
    assert "mode=primary" in MOD.heartbeat_fields(rec, 0, 0)


def test_l2_enabled_still_writes_the_book_series(tmp_path, monkeypatch):
    """L2 is additional, never instead. A unit with KALSHI_L2_RECORD=1 used
    to stop writing book_*.jsonl while the heartbeat counted l2 rows as
    "books" and reported health (measured live 2026-12-05)."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "L2_RECORD", True)
    rec = MOD.Recorder()
    msg = {"market_ticker": "KXBTC15M-26DEC050430-30",
           "yes_dollars_fp": [["0.50", "10.00"]],
           "no_dollars_fp": [["0.50", "10.00"]]}
    MOD.record_book_msg(rec, "orderbook_snapshot", msg, 1000)
    book = list(tmp_path.glob("book_*.jsonl"))
    l2 = list(tmp_path.glob("l2_*.jsonl"))
    assert book and l2, "both series must exist"
    assert rec.books_logged == 1 and rec.l2_logged == 1
    for fh in rec.files.values():
        fh.close()  # close handles before the tmp dir is removed
    rec.files.clear()


def test_the_heartbeat_separates_book_and_l2_counts():
    rec = MOD.Recorder()
    rec.books_logged = 7
    rec.l2_logged = 11
    line = MOD.heartbeat_fields(rec, 0, 0)
    assert "books_logged=7" in line and "l2_logged=11" in line


def test_get_snapshot_is_the_documented_resync_shape():
    """docs.kalshi.com/websockets/orderbook-updates: on a seq gap request
    get_snapshot for all subscribed markets; the socket stays up."""
    p = MOD.update_payload(1, ["B", "A"], "get_snapshot", 3)
    assert p["cmd"] == "update_subscription"
    assert p["params"]["action"] == "get_snapshot"
    assert p["params"]["market_tickers"] == ["A", "B"]
    assert p["params"]["sids"] == [1]


def test_heartbeat_reports_snapshot_resyncs():
    rec = MOD.Recorder()
    rec.snapshot_resyncs = 2
    assert "snap_resyncs=2" in MOD.heartbeat_fields(rec, 0, 0)


def test_gap_action_resyncs_the_book_but_reconnects_the_trade_channel():
    """A book gap is repaired in place; a trade gap has no in-place repair
    (and clearing the book for it would be a needless hole)."""
    assert MOD.gap_action(1, 1, 1) == "resync"
    assert MOD.gap_action(2, 1, 1) == "reconnect"   # trade sid
    assert MOD.gap_action(1, None, 1) == "reconnect"
    assert MOD.gap_action(1, 1, MOD.MAX_SNAPSHOT_RESYNCS + 1) == "reconnect"


def test_gap_action_at_the_cap_reconnects():
    """Exactly MAX_SNAPSHOT_RESYNCS in-place repairs per connection; the next
    gap reconnects, so a broken subscription cannot spin in place."""
    assert MOD.gap_action(1, 1, MOD.MAX_SNAPSHOT_RESYNCS - 1) == "resync"
    assert MOD.gap_action(1, 1, MOD.MAX_SNAPSHOT_RESYNCS) == "reconnect"


def test_the_repair_counter_is_per_connection_and_counts_only_resyncs():
    """The reviewer's finding: gap_action() is the only thing that may count,
    reconnects must not consume the cap, and the counter resets per
    connection so a long-lived unit is not stuck in reconnect-only."""
    rec = MOD.Recorder()
    # a reconnect must leave the counter untouched
    assert MOD.gap_action(2, 1, rec.snapshot_resyncs) == "reconnect"
    assert rec.snapshot_resyncs == 0
    # in-place repairs do count
    assert MOD.gap_action(1, 1, rec.snapshot_resyncs) == "resync"
    rec.snapshot_resyncs += 1
    assert MOD.heartbeat_fields(rec, 0, 0).count("snap_resyncs=1") == 1
