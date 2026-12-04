"""The settlement tape must be bounded (Gamma's 2026-12-04 risk: 1.90 GB/day
with no roll, ENOSPC in ~5.7 days). Rotate at the cap and hand the cold segment
to retention, loudly and never fatally.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "settlement_recorder.py"

SPEC = importlib.util.spec_from_file_location("settlement_recorder_ut", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

sys.path.insert(0, str(REPO))
import recorder_retention  # noqa: E402


def _clock(step=10.0):
    """An advancing clock: the real roll check is 5s-bounded, so a constant
    clock would let only the first append check and never see the file grow."""
    t = [1_000_000.0]

    def _now():
        t[0] += step
        return t[0]
    return _now


def _row(i):
    return {"ts": 1764840000000 + i, "ticker": "KXBTC15M-26DEC041200-00",
            "quote": "51000.0", "index": "BRTI", "index_value": "51162.0"}


def test_roll_rotates_and_retains_at_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "ROLL_BYTES", 200)  # tiny cap: one row rolls
    monkeypatch.setattr(MOD, "_last_roll_check", 0.0)
    monkeypatch.setattr(MOD.time, "time", _clock())
    seen = []
    monkeypatch.setattr(recorder_retention, "retain_async",
                        lambda p, log=None: seen.append(p))
    day = tmp_path / "2026-12-04.jsonl"
    for i in range(3):
        MOD.append_row(day, _row(i))
    assert (tmp_path / "2026-12-04.jsonl.1").exists()      # rotated
    assert day.exists() and day.stat().st_size > 0         # active file lives
    assert seen and seen[0] == str(day)                    # retention invoked
    # the rotated segment holds the earlier rows; the active file the later ones
    rotated = (tmp_path / "2026-12-04.jsonl.1").read_text().splitlines()
    assert json.loads(rotated[0])["ts"] == 1764840000000


def test_below_the_cap_nothing_rotates(tmp_path, monkeypatch):
    monkeypatch.setattr(MOD, "ROLL_BYTES", 10 ** 9)
    monkeypatch.setattr(MOD, "_last_roll_check", 0.0)
    monkeypatch.setattr(MOD.time, "time", _clock())
    called = []
    monkeypatch.setattr(recorder_retention, "retain_async",
                        lambda p, log=None: called.append(p))
    day = tmp_path / "2026-12-04.jsonl"
    MOD.append_row(day, _row(0))
    assert not (tmp_path / "2026-12-04.jsonl.1").exists()
    assert called == []


def test_a_roll_failure_is_loud_and_never_fatal(tmp_path, monkeypatch):
    """A full or hostile volume must not raise into the WS loop: the row is
    already on disk and the tape survives (the GAP 2026-12-04 lesson)."""
    day = tmp_path / "2026-12-04.jsonl"
    monkeypatch.setattr(MOD, "ROLL_BYTES", 200)
    monkeypatch.setattr(MOD, "_last_roll_check", 0.0)
    monkeypatch.setattr(MOD.time, "time", _clock())

    def _boom(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", _boom)
    warnings = []
    monkeypatch.setattr(MOD.log, "warning", lambda *a, **kw: warnings.append(a))
    for i in range(4):                     # past the cap, so the roll is tried
        MOD.append_row(day, _row(i))       # must not raise
    assert any("SETTLEMENT_ROLL_FAIL" in str(w) for w in warnings)