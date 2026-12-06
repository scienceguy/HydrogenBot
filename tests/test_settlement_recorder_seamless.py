"""Seamless settlement recorder: one writer, no duplicate settlements, a loud
gap signal. The kalshi_depth_recorder.py patterns (35db102) applied to the
settlement recorder, whose measured defects were NRestarts=7, a 165.5-minute
quote-capture hole (2026-12-04T23:59:59Z -> 2026-12-05T02:45:30Z), 13 duplicate
settlement rows (2026-12-02: same ticker+close_ts+result written up to 3x
within 1.65s) and 4 markets captured but never settled.

Deterministic; writes only to tmp_path. No credentials, no network.
"""
import importlib.util
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "settlement_recorder.py"
SPEC = importlib.util.spec_from_file_location("settlement_recorder_seam", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def _settlement_row(ticker="KXBTC15M-26DEC050100-01", close_ts=1796460000.0,
                    result="no", recv_ts=None):
    return {"recv_ts": time.time() if recv_ts is None else recv_ts,
            "record_type": "settlement",
            "ticker": ticker, "close_ts": close_ts, "result": result,
            "expiration_value": "91234.5"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch, caplog):
    """Every test gets its own OUT_DIR/lock and pristine module state."""
    monkeypatch.setattr(MOD, "OUT_DIR", tmp_path)
    monkeypatch.setattr(MOD, "LOCK_PATH", str(tmp_path / ".recorder.lock"))
    MOD._settled_keys.clear()
    MOD._standby = False
    MOD._dup_skips = 0
    MOD._quotes = 0
    MOD._settlements = 0
    MOD._trade_rows = 0
    MOD._write_fails = 0
    MOD._last_write_ms = 0
    MOD._gaps = 0
    MOD._gap_max_ms = 0
    MOD._heartbeat_started = True  # never spawn a real thread from a test
    caplog.set_level(logging.WARNING, logger=MOD.log.name)
    yield


def test_only_one_process_can_hold_the_writer_lock(tmp_path):
    """The flock is what makes a second writer impossible: a standby process
    must be refused while the primary lives, and take over the moment it
    dies (the kernel releases the flock on close, so no stale lock)."""
    first = MOD.try_primary()
    assert first is not None
    assert MOD.try_primary() is None
    os.close(first)  # the "primary died" event
    second = MOD.try_primary()
    assert second is not None
    os.close(second)


def test_a_standby_writes_nothing_to_the_tape(tmp_path):
    """Discarding is what makes duplicates impossible: the standby must not
    append a row the primary may also write."""
    MOD._standby = True
    path = tmp_path / "s.jsonl"
    assert MOD.append_row(path, _settlement_row()) is False
    assert MOD.append_row(path, {"recv_ts": 1.0, "record_type": "trade",
                                 "ticker": "KXBTC15M-X"}) is False
    assert not list(tmp_path.glob("*.jsonl"))
    assert MOD._settlements == 0 and MOD._trade_rows == 0


def test_heartbeat_reports_mode_and_gap_counters():
    """The hole must be a number in the heartbeat, not a silence to infer:
    mode, gaps, gap_max_ms, row_age_s, write_fails and dup_skips."""
    MOD._last_write_ms = 0
    line = MOD.heartbeat_fields()
    for field in ("mode=primary", "gaps=0", "gap_max_ms=0", "row_age_s=-1.0",
                  "write_fails=0", "dup_skips=0"):
        assert field in line
    MOD._standby = True
    assert "mode=standby" in MOD.heartbeat_fields()
    MOD._standby = False
    MOD.note_gap(9930)
    MOD.note_gap(250)
    MOD._last_write_ms = time.time() * 1000.0 - 5_000
    MOD._write_fails = 2
    MOD._dup_skips = 1
    line = MOD.heartbeat_fields()
    assert "gaps=2" in line and "gap_max_ms=9930" in line
    assert 4.0 < float(line.split("row_age_s=")[1].split()[0]) < 15.0
    assert "write_fails=2" in line and "dup_skips=1" in line


def test_a_repeated_settlement_write_is_not_duplicated(tmp_path, caplog):
    """The idempotency key is (ticker, close_ts): a market settles once, so a
    re-entrant or restarted writer must not append it again."""
    path = tmp_path / "s.jsonl"
    row = _settlement_row()
    assert MOD.append_row(path, row) is True
    # the same market again, with different payload: the key, not the payload,
    # decides
    echo = dict(row, brti_value=99999.0, recv_ts=time.time())
    assert MOD.append_row(path, echo) is False
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["ticker"] == row["ticker"]
    assert MOD._dup_skips == 1 and MOD._settlements == 1
    assert any("SETTLEMENT_DUP_SKIPPED key=" in r.message
               for r in caplog.records)
    # a DIFFERENT market of the same ticker (next close_ts) still writes
    assert MOD.append_row(path, _settlement_row(
        close_ts=row["close_ts"] + 900)) is True
    assert len(path.read_text().splitlines()) == 2


def test_a_restart_does_not_rewrite_a_settlement_the_tape_already_holds(
        tmp_path):
    """The cross-process half of the key: a restarted writer seeds its keys
    from the day's tape first, so the 13-row class of duplicate cannot
    reappear across a RuntimeMax/systemd restart."""
    day = MOD._output_path(time.time())
    MOD.append_row(day, _settlement_row())
    MOD._settled_keys.clear()  # the new process starts empty
    seeded = MOD.seed_settled_keys()
    assert seeded == 1
    assert MOD.append_row(day, _settlement_row(recv_ts=time.time())) is False
    assert len(day.read_text().splitlines()) == 1


def test_the_startup_gap_is_measured_from_the_tape(tmp_path):
    """The 165.5-minute hole must be a loud number: the inherited hole is
    read from the tape's last row, and a stalling loop counts as a gap."""
    day = MOD._output_path(time.time())
    stale = time.time() - 9930.0
    day.write_text(json.dumps({"recv_ts": stale, "record_type": "quote",
                               "ticker": "KXBTC15M-X"}) + "\n")
    assert MOD.note_last_row_ts() == pytest.approx(stale)
    MOD.note_gap(int((time.time() - stale) * 1000.0))
    assert MOD._gaps == 1 and MOD._gap_max_ms > 9_000_000
    assert "gap_max_ms=%d" % MOD._gap_max_ms in MOD.heartbeat_fields()


def test_a_write_failure_is_counted_never_swallowed(tmp_path, caplog):
    """A full or hostile volume must show up as write_fails + row_age, which is
    what the old silent path hid: the row is already counted only on disk."""
    path = tmp_path / "s.jsonl"
    MOD.append_row(path, {"recv_ts": 1.0, "record_type": "quote",
                          "ticker": "KXBTC15M-X"})
    assert MOD._quotes == 1 and MOD._write_fails == 0
    boom = OSError(28, "No space left on device")
    original = Path.open

    def _full(self, *a, **k):
        if self.name.endswith(".jsonl"):
            raise boom
        return original(self, *a, **k)

    import unittest.mock as mock
    with mock.patch.object(Path, "open", _full):
        assert MOD.append_row(path, {"recv_ts": 2.0,
                                     "record_type": "quote",
                                     "ticker": "KXBTC15M-X"}) is False
    assert MOD._write_fails == 1
    assert any("WRITE_FAIL path=" in r.message for r in caplog.records)
    assert "write_fails=1" in MOD.heartbeat_fields()

def test_a_refused_settlement_write_never_marks_the_ticker_settled(
        tmp_path, monkeypatch, caplog):
    """Review defect 1: the settlement poll ignored append_row()'s return, so
    a standby discard or an ENOSPC failure still marked the ticker settled and
    logged success. A standby-marked ticker is never written by the promoted
    primary, so that loss is permanent and invisible."""
    monkeypatch.setattr(MOD, "OUT_DIR", tmp_path)
    before = len(MOD._settled_keys)
    settlements_before = MOD._settlements
    class _StubWS:
        def get_ticker(self, ticker):
            return None

        def get_cfb_with_age(self, index_id):
            return (None, None)

        def get_cfb_averages(self, index_id):
            return {}

    market = {"ticker": "KXBTC15M-T", "close_ts": 1.0, "yes_ask": 40}
    official = {"result": "yes"}
    for state in ("standby", "write-failure"):
        monkeypatch.setattr(MOD, "append_row", lambda path, row: False)
        monkeypatch.setattr(MOD, "_standby", state == "standby")
        assert MOD.record_settlement("KXBTC15M-T", market, official,
                                     _StubWS()) is False
    assert MOD._settlements == settlements_before
    assert len(MOD._settled_keys) == before
    assert any("SETTLEMENT_WRITE_FAILED" in r.message for r in caplog.records)


def test_an_unreadable_tape_seed_fails_loudly(tmp_path, monkeypatch, caplog):
    """Review defect 2: seed_settled_keys swallowed OSError, silently
    disabling the duplicate gate. It must log with path+errno and count."""
    day = tmp_path / "2026-12-05.jsonl"
    day.write_text('{"settlement": 1}\n', encoding="utf-8")
    monkeypatch.setattr(MOD, "_output_path", lambda now: day / "not-a-file")
    assert MOD.seed_settled_keys(now=1000.0) == 0
    assert MOD._seed_fails == 1
    assert any("SEED_FAIL path=" in r.message for r in caplog.records)
    assert "seed_fails=1" in MOD.heartbeat_fields()


def test_one_cfb_average_row_per_distinct_window(tmp_path, monkeypatch):
    """Research round 4: the market settles on the venue's own 60-second BRTI
    average, and our quotes are only written on a 15-30s poll, so the window
    that spans a cutoff can be missing. The sampler writes one row per distinct
    window, per index, and never fabricates a row for a missing average."""
    monkeypatch.setattr(MOD, "OUT_DIR", tmp_path)

    class _WS:
        def __init__(self):
            self.win = 1000

        def get_cfb_averages(self, index_id):
            if index_id != "BRTI":
                return {}
            return {"avg_60s_data": {"value": "60000.5", "window_size": 60,
                                     "window_end_ts_exclusive": self.win},
                    "last_60s_windowed_average_15min": None}

    ws = _WS()
    seen = set()
    assert MOD.sample_cfb_averages(ws, seen) == 1     # first window
    assert MOD.sample_cfb_averages(ws, seen) == 0     # same window: no duplicate
    ws.win = 2000
    assert MOD.sample_cfb_averages(ws, seen) == 1     # advanced window

    # FIXTURE NOTE (2026-12-06, Beta): the tape path used to be the literal
    # "2026-12-05.jsonl" - the day the test was written. The recorder names the
    # file from ITS OWN clock (_output_path -> the UTC day), so the day after
    # this was authored the rows went to a different file and the read returned
    # [] behind an .exists() guard, failing a passing recorder. The S-10
    # time-bomb class: derive the expected path, never hardcode a date. The
    # isolated OUT_DIR holds exactly one day's tape, and globbing it also keeps
    # this honest if a sampling call straddles the UTC midnight roll.
    tapes = sorted(tmp_path.glob("*.jsonl"))
    assert len(tapes) == 1, tapes
    rows = [json.loads(l) for l in tapes[0].read_text().splitlines() if l.strip()]
    cfb = [r for r in rows if r.get("record_type") == "cfb_average"]
    assert len(cfb) == 2 and all(r["index_id"] == "BRTI" for r in cfb)
