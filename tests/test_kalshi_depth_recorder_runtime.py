"""Focused runtime tests for the Kalshi depth recorder: key-id resolution
order (AUDIT 6) and the windowed roll-cap size check (AUDIT 10).
Delta lane, 2026-12-04. Deterministic; writes only to tmp_path; never logs a
key value (only equality against literal test fixtures).
"""
import errno
import importlib.util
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


def test_key_id_environment_beats_every_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KALSHI_KEY_ID", "unit-env-id")
    legacy = tmp_path / "superbot.env"
    _write_env(legacy, "legacy-file-id")
    operative = tmp_path / "kalshi.env"
    _write_env(operative, "operative-file-id")
    monkeypatch.setattr(MOD, "KEY_ID_ENV_FILES", (str(operative), str(legacy)))
    assert MOD.kalshi_key_id() == "unit-env-id"


def test_key_id_operative_file_beats_legacy(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    legacy = tmp_path / "superbot.env"
    _write_env(legacy, "legacy-file-id")
    operative = tmp_path / "kalshi.env"
    _write_env(operative, "operative-file-id")
    monkeypatch.setattr(MOD, "KEY_ID_ENV_FILES", (str(operative), str(legacy)))
    assert MOD.kalshi_key_id() == "operative-file-id"


def test_key_id_falls_back_to_the_legacy_file(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    legacy = tmp_path / "superbot.env"
    _write_env(legacy, "legacy-file-id")
    monkeypatch.setattr(MOD, "KEY_ID_ENV_FILES",
                        (str(tmp_path / "missing.env"), str(legacy)))
    assert MOD.kalshi_key_id() == "legacy-file-id"


def test_key_id_none_when_nothing_is_readable(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    monkeypatch.setattr(
        MOD, "KEY_ID_ENV_FILES",
        (str(tmp_path / "missing.env"), str(tmp_path / "also-missing.env")))
    assert MOD.kalshi_key_id() is None


def test_shipped_key_id_chain_is_operative_first_legacy_last():
    """Guard the decision itself: the foregone tree must be a last resort,
    never the only source."""
    paths = MOD.KEY_ID_ENV_FILES
    assert paths[0] == "/etc/hydrogenbot/kalshi.env"
    assert paths[-1] == "/opt/superbot/.env"
    assert len(paths) >= 2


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
