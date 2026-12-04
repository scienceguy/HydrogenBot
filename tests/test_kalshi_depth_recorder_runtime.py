"""Focused runtime tests for the Kalshi depth recorder: key-id resolution
order (AUDIT 6) and the windowed roll-cap size check (AUDIT 10).
Delta lane, 2026-12-04. Deterministic; writes only to tmp_path; never logs a
key value (only equality against literal test fixtures).
"""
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