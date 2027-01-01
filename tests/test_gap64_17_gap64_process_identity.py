#!/usr/bin/env python3
"""GAP64-17: tools/process_identity.py - get_start_time / get_username (DRY-only).

These two public symbols are the ones no existing test references: the
gap55_16 and test_process_identity suites cover get_uid, read_cmdline,
find_holder_by_path/port/unit and main, but never call get_start_time or
get_username. Both are exercised here through their real code paths with
canned /proc text served through a patched builtins.open and a frozen
datetime, so no real process, clock or external service is touched.

KNOWN GAPS (pinned in this docstring, NOT asserted as correct behaviour):
  * get_start_time splits /proc/<pid>/stat on a single space and indexes [21].
    A comm field containing a space shifts every later field, so the tick read
    would be wrong (and could read a non-tick token -> ValueError -> ""). The
    well-formed path is tested exactly; the space-in-comm hazard is left
    unpinned so a fix is free to change it.
  * get_username catches only (ValueError, KeyError); get_username(None) raises
    TypeError (int(None)) instead of returning the input. Left unpinned for
    the same reason.
  * get_start_time anchors boot time on datetime.now() at call time, so the
    result is not reproducible across a clock step; this suite freezes datetime.
"""
from __future__ import annotations

import builtins
import io
import os
import pwd
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tools.process_identity as pi  # noqa: E402

STAT_PID = 4242
STAT_PATH = f"/proc/{STAT_PID}/stat"
UPTIME_PATH = "/proc/uptime"
FIXED_ISO = "2027-01-01T12:00:00+00:00"


class _FrozenDateTime:
    """Stand-in for the module datetime: fixed now(), records fromtimestamp()."""

    FIXED = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    calls: list = []

    @classmethod
    def now(cls, tz=None):
        cls.calls.append(("now", tz))
        return cls.FIXED

    @classmethod
    def fromtimestamp(cls, ts, tz=None):
        cls.calls.append(("fromtimestamp", ts, tz))
        return cls.FIXED


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    _FrozenDateTime.calls.clear()
    monkeypatch.setattr(pi, "datetime", _FrozenDateTime)
    yield
    _FrozenDateTime.calls.clear()


def _stat_line(ticks: str) -> str:
    """A well-formed /proc/<pid>/stat with starttime (field 22) = ticks."""
    fields = [
        "4242", "(python)", "S", "1", "1", "1", "0", "-1",
        "0", "0", "0", "0", "0", "0", "0", "0", "0",
        "20", "0", "1", "0", ticks,
    ]
    fields[-1] = ticks
    assert len(fields) == 22  # fixture self-check: index 21 must be starttime
    return " ".join(fields) + "\n"


def _uptime(seconds: float) -> str:
    return f"{seconds:.2f} 12345.67\n"


def _expected_ts(ticks: int, uptime_s: float, clock: int = 100) -> float:
    boot = _FrozenDateTime.FIXED.timestamp() - uptime_s
    return boot + ticks / clock


def _patch_proc(monkeypatch, *, stat=None, uptime=None, missing=(), clock=None):
    """Serve canned /proc/<pid>/stat + /proc/uptime; return opened paths.

    paths in `missing` raise FileNotFoundError (explicitly absent) instead of
    falling through to the real /proc, so a test never depends on a pid or
    file coincidentally existing on the host.
    """
    opened = []
    files = {}
    if stat is not None:
        files[STAT_PATH] = stat
    if uptime is not None:
        files[UPTIME_PATH] = uptime
    missing = set(missing)
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if path in missing:
            opened.append(path)
            raise FileNotFoundError(2, "No such file or directory", path)
        if path in files:
            opened.append(path)
            return io.StringIO(files[path])
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    if clock is not None:
        monkeypatch.setattr(pi.os, "sysconf", lambda what: clock)
    return opened


def _last_ts():
    return _FrozenDateTime.calls[-1][1]


# --- get_start_time: the well-formed path -----------------------------------

def test_get_start_time_normal_tick_math(monkeypatch):
    opened = _patch_proc(monkeypatch, stat=_stat_line("123456789"),
                        uptime=_uptime(12345.67))
    assert pi.get_start_time(STAT_PID) == FIXED_ISO
    assert _FrozenDateTime.calls[0][0] == "now"
    assert _FrozenDateTime.calls[-1][0] == "fromtimestamp"
    assert _FrozenDateTime.calls[-1][1] == pytest.approx(
        _expected_ts(123456789, 12345.67))
    assert _FrozenDateTime.calls[-1][2] is timezone.utc
    assert opened == [STAT_PATH, UPTIME_PATH]


def test_get_start_time_zero_ticks_is_boot_time(monkeypatch):
    _patch_proc(monkeypatch, stat=_stat_line("0"), uptime=_uptime(500.5))
    assert pi.get_start_time(STAT_PID) == FIXED_ISO
    assert _last_ts() == pytest.approx(
        _FrozenDateTime.FIXED.timestamp() - 500.5)


def test_get_start_time_hertz_250(monkeypatch):
    _patch_proc(monkeypatch, stat=_stat_line("250000"), uptime=_uptime(1000.0),
                clock=250)
    pi.get_start_time(STAT_PID)
    # 250000 ticks / 250 Hz == 1000 s after boot
    assert _last_ts() == pytest.approx(_expected_ts(250000, 1000.0, clock=250))


def test_get_start_time_zero_hertz_falls_back_to_100(monkeypatch):
    _patch_proc(monkeypatch, stat=_stat_line("100000"), uptime=_uptime(2000.0),
                clock=0)
    pi.get_start_time(STAT_PID)
    # `os.sysconf(...) or 100`: 0 is falsy, so the 100 fallback applies.
    assert _last_ts() == pytest.approx(_expected_ts(100000, 2000.0, clock=100))


# --- get_start_time: malformed / empty input --------------------------------

def test_get_start_time_short_stat_returns_empty(monkeypatch):
    short = " ".join(["x"] * 21) + "\n"  # 21 fields: no starttime
    opened = _patch_proc(monkeypatch, stat=short, uptime=_uptime(10.0))
    assert pi.get_start_time(STAT_PID) == ""
    assert _FrozenDateTime.calls == []  # never reaches the tick math
    assert opened == [STAT_PATH]        # uptime not read


def test_get_start_time_empty_stat_returns_empty(monkeypatch):
    opened = _patch_proc(monkeypatch, stat="", uptime=_uptime(10.0))
    assert pi.get_start_time(STAT_PID) == ""
    assert opened == [STAT_PATH]


def test_get_start_time_non_numeric_tick_returns_empty(monkeypatch):
    opened = _patch_proc(monkeypatch, stat=_stat_line("banana"),
                        uptime=_uptime(10.0))
    assert pi.get_start_time(STAT_PID) == ""
    assert opened == [STAT_PATH]  # ValueError before uptime is read


def test_get_start_time_empty_tick_token_returns_empty(monkeypatch):
    # trailing empty token (double space before the final field) -> int("")
    opened = _patch_proc(monkeypatch, stat=_stat_line(""),
                        uptime=_uptime(10.0))
    assert pi.get_start_time(STAT_PID) == ""
    assert opened == [STAT_PATH]


def test_get_start_time_missing_stat_returns_empty(monkeypatch):
    opened = _patch_proc(monkeypatch, stat=_stat_line("1000"),
                        uptime=_uptime(10.0), missing={STAT_PATH})
    assert pi.get_start_time(STAT_PID) == ""  # explicit absence, not host-dependent
    assert opened == [STAT_PATH]  # uptime never reached


def test_get_start_time_missing_uptime_returns_empty(monkeypatch):
    opened = _patch_proc(monkeypatch, stat=_stat_line("1000"),
                        uptime=_uptime(10.0), missing={UPTIME_PATH})
    assert pi.get_start_time(STAT_PID) == ""
    assert opened == [STAT_PATH, UPTIME_PATH]


def test_get_start_time_non_numeric_uptime_returns_empty(monkeypatch):
    _patch_proc(monkeypatch, stat=_stat_line("1000"), uptime="nope\n")
    assert pi.get_start_time(STAT_PID) == ""


# --- get_username -----------------------------------------------------------

def test_get_username_real_uid_returns_name():
    uid = os.getuid()
    expected = pwd.getpwuid(uid).pw_name
    assert pi.get_username(str(uid)) == expected
    assert pi.get_username(uid) == expected


def test_get_username_zero_uid_matches_passwd():
    try:
        expected = pwd.getpwuid(0).pw_name
    except KeyError:
        pytest.skip("no uid 0 in this account database")
    assert pi.get_username("0") == expected


def test_get_username_unknown_uid_returns_input_unchanged():
    uid = "999999999"
    if uid in {str(p.pw_uid) for p in pwd.getpwall()}:
        pytest.skip("synthetic uid collides with a real account")
    assert pi.get_username(uid) == uid


def test_get_username_non_numeric_returns_input_unchanged():
    assert pi.get_username("not-a-uid") == "not-a-uid"


def test_get_username_empty_string_returns_empty():
    assert pi.get_username("") == ""


def test_get_username_negative_uid_returns_input_unchanged():
    assert pi.get_username("-1") == "-1"