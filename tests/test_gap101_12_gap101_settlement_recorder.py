"""DRY-only unit tests for scripts/settlement_recorder.py (GAP101-12).

Focus: the six named public symbols - settlement_key, try_primary,
promote_if_primary, seed_settled_keys, note_last_row_ts, note_gap - plus the
pure heartbeat_fields and the append_row dedupe contract the seeding exists
to serve.

Fixtures are pure/mocked: the module's only side effects are the tape file
under OUT_DIR (redirected to tmp_path), the flock file, and the two
retention/roll hooks (no-op'd so no background thread touches the fixture).
No live network, keys, services, or production source edits. The recorder's
real OUT_DIR is never written.

Note: this file pins CURRENT behavior, including where it looks surprising
(try_primary returns the fd and stores it in _lock_fd; seed_settled_keys
returns the number of rows seen, not the size of the key set).
"""

import fcntl
import importlib.util
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "scripts" / "settlement_recorder.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("settlement_recorder_gap101_12",
                                                  TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TOOL = _load_tool()


def _utc_epoch(y, m, d, h=12, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc).timestamp()


def _reset_globals(mod):
    mod._standby = False
    mod._lock_fd = None
    mod._promoted_ms = None
    mod._settled_keys = set()
    mod._dup_skips = 0
    mod._quotes = 0
    mod._settlements = 0
    mod._trade_rows = 0
    mod._write_fails = 0
    mod._seed_fails = 0
    mod._last_write_ms = 0
    mod._gaps = 0
    mod._gap_max_ms = 0
    mod._last_loop_tick = 0.0
    mod._last_roll_check = 0.0


@pytest.fixture
def tool(monkeypatch, tmp_path):
    """The loaded recorder with OUT_DIR redirected and retention hooks inert.

    LOCK_PATH is bound at import from the real OUT_DIR, so it must be redirected
    too or the flock tests would race the real recorder's lock file (they did:
    four failures, all lock-path related).
    """
    monkeypatch.setattr(TOOL, "OUT_DIR", tmp_path / "settlement")
    monkeypatch.setattr(TOOL, "LOCK_PATH",
                        str(tmp_path / "settlement" / ".recorder.lock"))
    monkeypatch.setattr(TOOL, "_retire_closed_days_async", lambda now: None)
    monkeypatch.setattr(TOOL, "_roll_and_retain", lambda path: None)
    _reset_globals(TOOL)
    yield TOOL
    # release any lock the test took so the next test starts clean
    fd = TOOL._lock_fd
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
        TOOL._lock_fd = None


def _write_day(mod, name, lines):
    path = mod.OUT_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def _settlement_row(ticker="KXBTC15M-261204120000", close_ts=1764878400,
                    result="yes"):
    return {"record_type": "settlement", "ticker": ticker,
            "close_ts": close_ts, "result": result}


def test_settlement_key_basic():
    assert TOOL.settlement_key({"ticker": "KXBTC15M-1", "close_ts": 1764878400}) == \
        "KXBTC15M-1|1764878400"


def test_settlement_key_stringifies_numeric_and_string_equally():
    # the idempotency key must treat a numeric close_ts and its string form as
    # the same market, or a replayed settlement would slip past the dedupe
    assert TOOL.settlement_key({"ticker": "X", "close_ts": 1764878400}) == \
        TOOL.settlement_key({"ticker": "X", "close_ts": "1764878400"})


def test_settlement_key_missing_fields_is_deterministic():
    assert TOOL.settlement_key({}) == "None|None"
    assert TOOL.settlement_key({"ticker": "X"}) == "X|None"
    assert TOOL.settlement_key({"close_ts": 5}) == "None|5"


def test_settlement_key_distinct_per_ticker_and_close():
    keys = {
        TOOL.settlement_key({"ticker": "A", "close_ts": 1}),
        TOOL.settlement_key({"ticker": "B", "close_ts": 1}),
        TOOL.settlement_key({"ticker": "A", "close_ts": 2}),
    }
    assert len(keys) == 3


def test_try_primary_creates_out_dir_and_lock_path(tool, tmp_path):
    fd = TOOL.try_primary()
    assert fd is not None
    assert TOOL._lock_fd == fd
    assert (tmp_path / "settlement").is_dir()
    assert (tmp_path / "settlement" / ".recorder.lock").is_file()
    os.close(fd)
    TOOL._lock_fd = None


def test_try_primary_returns_none_when_lock_held(tool, tmp_path):
    tool.OUT_DIR.mkdir(parents=True, exist_ok=True)  # try_primary creates it; the
    # holder must pre-create it to open the same lock path first
    holder = os.open(str(tmp_path / "settlement" / ".recorder.lock"),
                     os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert TOOL.try_primary() is None
        assert TOOL._lock_fd is None
    finally:
        os.close(holder)


def test_try_primary_returns_none_when_lock_open_fails(tool, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError(13, "permission denied")
    monkeypatch.setattr(TOOL.os, "makedirs", boom)
    assert TOOL.try_primary() is None
    assert TOOL._lock_fd is None


def test_promote_if_primary_not_standby_does_not_touch_lock(tool, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("try_primary must not be called when not standby")
    monkeypatch.setattr(TOOL, "try_primary", boom)
    TOOL._standby = False
    assert TOOL.promote_if_primary(1000) is False


def test_promote_if_primary_throttled_within_100ms(tool, monkeypatch):
    monkeypatch.setattr(TOOL, "try_primary", lambda: 0)
    TOOL._standby = True
    TOOL._promoted_ms = 1000
    assert TOOL.promote_if_primary(1050) is False  # 50ms < 100ms throttle
    assert TOOL._standby is True
    assert TOOL.promote_if_primary(1100) is True   # exactly 100ms
    assert TOOL._standby is False
    assert TOOL._promoted_ms == 1100


def test_promote_if_primary_lock_held_stays_standby(tool):
    tool.OUT_DIR.mkdir(parents=True, exist_ok=True)
    holder = os.open(str(tool.OUT_DIR / ".recorder.lock"),
                     os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        TOOL._standby = True
        TOOL._promoted_ms = 0
        assert TOOL.promote_if_primary(10_000) is False
        assert TOOL._standby is True
        assert TOOL._promoted_ms == 0
    finally:
        os.close(holder)


def test_promote_if_primary_success_takes_lock(tool):
    TOOL._standby = True
    TOOL._promoted_ms = 0
    assert TOOL.promote_if_primary(20_000) is True
    assert TOOL._standby is False
    assert TOOL._promoted_ms == 20_000
    assert TOOL._lock_fd is not None
    os.close(TOOL._lock_fd)
    TOOL._lock_fd = None


def test_seed_settled_keys_counts_and_keys_settlement_rows(tool):
    _write_day(TOOL, "2026-12-04.jsonl", [
        '{"record_type":"quote","ticker":"A","recv_ts":1}',
        json.dumps(_settlement_row("KXBTC15M-1", 100)),
        json.dumps(_settlement_row("KXETH15M-2", 200, result="no")),
        "not json at all",
        '{"record_type":"quote","ticker":"B","note":"settlement in a quote"}',
    ])
    seeded = TOOL.seed_settled_keys(now=_utc_epoch(2026, 12, 4, 12))
    assert seeded == 2
    assert TOOL._settled_keys == {"KXBTC15M-1|100", "KXETH15M-2|200"}
    assert TOOL._seed_fails == 0


def test_seed_settled_keys_missing_file_counts_failure(tool):
    seeded = TOOL.seed_settled_keys(now=_utc_epoch(2026, 12, 4, 12))
    assert seeded == 0
    assert TOOL._seed_fails == 1
    assert TOOL._settled_keys == set()


def test_seed_settled_keys_twice_does_not_duplicate_keys(tool):
    _write_day(TOOL, "2026-12-04.jsonl",
               [json.dumps(_settlement_row("KXBTC15M-1", 100))])
    first = TOOL.seed_settled_keys(now=_utc_epoch(2026, 12, 4, 12))
    second = TOOL.seed_settled_keys(now=_utc_epoch(2026, 12, 4, 12))
    assert first == 1
    assert second == 1
    assert len(TOOL._settled_keys) == 1  # a set, not a list


def test_note_last_row_ts_returns_last_valid_recv_ts(tool):
    _write_day(TOOL, "2026-12-04.jsonl", [
        '{"record_type":"quote","recv_ts":111.0}',
        "garbage",
        '{"record_type":"quote","recv_ts":222.5}',
        "also garbage",
    ])
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) == 222.5


def test_note_last_row_ts_none_for_missing_empty_or_keyless(tool):
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) is None
    _write_day(TOOL, "2026-12-04.jsonl", [])
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) is None
    _write_day(TOOL, "2026-12-04.jsonl",
               ['{"record_type":"quote","ticker":"X"}'])
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) is None


def test_note_gap_counts_positive_and_tracks_max(tool):
    TOOL.note_gap(0)
    TOOL.note_gap(-5)
    assert TOOL._gaps == 0
    assert TOOL._gap_max_ms == 0
    TOOL.note_gap(1000)
    assert TOOL._gaps == 1
    assert TOOL._gap_max_ms == 1000
    TOOL.note_gap(250)
    assert TOOL._gaps == 2
    assert TOOL._gap_max_ms == 1000  # max, not last


def test_note_last_row_ts_reads_the_file_not_memory(tool, tmp_path):
    # a previous process's rows are the only evidence of the inherited hole
    _write_day(TOOL, "2026-12-04.jsonl",
               ['{"record_type":"quote","recv_ts":999.0}'])
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) == 999.0
    _write_day(TOOL, "2026-12-04.jsonl",
               ['{"record_type":"quote","recv_ts":1000.0}',
                '{"record_type":"quote","recv_ts":1001.0}'])
    assert TOOL.note_last_row_ts(now=_utc_epoch(2026, 12, 4, 12)) == 1001.0


def test_heartbeat_fields_pure_defaults(tool):
    text = TOOL.heartbeat_fields()
    assert text.startswith("HEARTBEAT mode=primary")
    assert "quotes=0 settlements=0 trades=0 gaps=0" in text
    assert "gap_max_ms=0" in text
    assert "row_age_s=-1.0" in text  # no writes yet
    assert "write_fails=0 dup_skips=0 seed_fails=0" in text


def test_heartbeat_fields_reflects_counters_and_standby(tool):
    TOOL._standby = True
    TOOL._quotes = 3
    TOOL._settlements = 4
    TOOL._trade_rows = 5
    TOOL._gaps = 6
    TOOL._gap_max_ms = 7000
    TOOL._last_write_ms = 1234.0
    text = TOOL.heartbeat_fields()
    assert "mode=standby" in text
    assert "quotes=3 settlements=4 trades=5 gaps=6" in text
    assert "gap_max_ms=7000" in text
    age = (TOOL.time.time() * 1000.0 - 1234.0) / 1000.0
    assert "row_age_s=%.1f" % age in text


def test_append_row_seeded_settlement_is_deduped(tool):
    # the end-to-end contract of seeding: a market already settled at startup
    # must not be written a second time by the promoted primary
    now = time.time()
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    row = _settlement_row("KXBTC15M-1", 1764878400)
    _write_day(TOOL, day + ".jsonl", [json.dumps(row)])
    assert TOOL.seed_settled_keys(now=now) == 1
    assert TOOL.append_row(TOOL._output_path(now), row) is False
    assert TOOL._dup_skips == 1
    lines = (TOOL.OUT_DIR / (day + ".jsonl")).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert len(TOOL._settled_keys) == 1


def test_append_row_repairs_missing_trailing_newline(tool, tmp_path):
    # a prior process killed mid-write leaves a fragment with no newline; the
    # next append must stay its own line (research: terminate, do not truncate)
    path = tmp_path / "today.jsonl"
    path.write_text('{"record_type":"quote","ticker":"OLD"}', encoding="utf-8")
    assert TOOL.append_row(path, {"record_type": "quote", "ticker": "NEW"}) is True
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["ticker"] == "OLD"
    assert json.loads(lines[1])["ticker"] == "NEW"


def test_append_row_writes_compact_json_and_counts(tool, tmp_path):
    row = {"record_type": "quote", "ticker": "KXBTC15M-1",
           "yes_bid": 0.5, "recv_ts": 1.0}
    path = tmp_path / "today.jsonl"
    assert TOOL.append_row(path, row) is True
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert " " not in text.splitlines()[0]  # compact separators
    assert TOOL._quotes == 1
    assert TOOL._last_write_ms > 0


def test_append_row_standby_discards_without_writing(tool, tmp_path):
    TOOL._standby = True
    path = tmp_path / "today.jsonl"
    assert TOOL.append_row(path, {"record_type": "quote", "ticker": "X"}) is False
    assert not path.exists()
    assert TOOL._quotes == 0


def test_append_row_write_failure_returns_false_and_counts(tool, tmp_path, monkeypatch):
    path = tmp_path / "no" / "such" / "dir" / "today.jsonl"
    # make the parent unwritable by replacing it with a regular file
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    path = blocked / "today.jsonl"
    assert TOOL.append_row(path, {"record_type": "quote", "ticker": "X"}) is False
    assert TOOL._write_fails == 1


def test_output_path_is_utc_date(tool):
    assert TOOL._output_path(_utc_epoch(2026, 12, 4, 23, 30)).name == "2026-12-04.jsonl"
    # 23:30 UTC is still the 4th; 00:30 UTC is the 5th
    assert TOOL._output_path(_utc_epoch(2026, 12, 5, 0, 30)).name == "2026-12-05.jsonl"
