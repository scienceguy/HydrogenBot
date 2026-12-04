"""Focused runtime tests for the Kalshi depth recorder: key-id resolution
order (AUDIT 6) and the windowed roll-cap size check (AUDIT 10).
Delta lane, 2026-12-04. Deterministic; writes only to tmp_path; never logs a
key value (only equality against literal test fixtures).
"""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

SCRIPT = REPO / "scripts" / "kalshi_depth_recorder.py"
SPEC = importlib.util.spec_from_file_location("kalshi_depth_recorder_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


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
    rotates, compresses (real zstd) and is verified before the raw is gone."""
    monkeypatch.setattr(MOD, "OUT_DIR", str(tmp_path))
    monkeypatch.setattr(MOD, "ROLL_BYTES", 1)  # any byte rotates
    rec = MOD.Recorder()
    fp = rec._fh("KXBTC15M", "book")
    fp.write('{"x":1}\n')
    fp.flush()
    rec._size_checked[("KXBTC15M", "book")] = 0  # window long elapsed
    fp2 = rec._fh("KXBTC15M", "book")
    assert Path(str(tmp_path / "book_kxbtc15m.jsonl")).samefile(fp2.name)
    assert (tmp_path / "book_kxbtc15m.jsonl.1.zst").exists()
    assert not (tmp_path / "book_kxbtc15m.jsonl.1").exists()  # verified, unlinked