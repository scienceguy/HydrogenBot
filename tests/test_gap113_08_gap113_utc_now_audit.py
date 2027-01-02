"""GAP113-08 deep edge audit of scripts/utc_now.py (66 lines, snapshot/main).

New tests only for this file. No existing suite imports scripts.utc_now (the
only "utc_now" match elsewhere is dry_watchdog._utc_now, a different helper),
so this is a first deep audit rather than a repeat.

Filled gaps / characterization pins (each test asserts the observed behavior):
P1  Mixed precision: iso/et/utc_day come from datetime.fromtimestamp, which
    rounds to the nearest microsecond (round-half-to-even; CPython #44515 and
    the datetime docs), while epoch_s/epoch_ms use int() and truncate toward
    zero. 0.9999995 <= frac < 1 makes iso one second AHEAD of epoch_s
    (00:00:01Z with epoch_s 0 and epoch_ms 999); negative fractions make iso
    one second BEHIND epoch_s (-0.0005 -> 23:59:59Z with epoch_s 0 and
    epoch_ms 0).
P2  to_midnight_s uses round(): half-to-even ties (mid-1.5 -> 2, mid-2.5 ->
    2, mid-3.5 -> 4), 0 up to 0.5 s before the boundary, and 86400 exactly
    at midnight (the next midnight, not 0).
P3  to_midnight is UTC, not ET: at 05:00Z (ET midnight) it is 68400, not 0.
P4  Bounds: year 9999-12-31T23:59:59Z accepted; year 10000 (253402300800)
    and the float 253402300799.9999999 (rounds to year 10000) raise
    ValueError; year 0 (-62135596801) raises ValueError. Year 1 is accepted
    but et becomes "unavailable" and the year is not zero-padded ("1-01-01").
P5  Non-finite clocks: NaN -> ValueError, +/-inf -> OverflowError.
P6  Clock types: str/Path/None/Decimal/complex/object -> TypeError from
    datetime.fromtimestamp; bool is silently accepted as 0/1.
P7  A raising clock propagates (fail-closed; no catch around time.time).
P8  ET: offset derived per date (EST 07:00 / EDT 08:00), spring gap 02:30
    missing (01:30 EST -> 03:30 EDT), fall-back ambiguity visible only
    through %Z (05:30Z 01:30 EDT vs 06:30Z 01:30 EST; the string carries no
    offset), and zoneinfo missing -> et "unavailable" with the rest intact.
P9  CLI: --json is sorted-key JSON with the six fields; plain is one line
    with six labels and agrees with --json; -h exits 0; an unknown argument
    exits 2 on stderr with empty stdout; a NaN clock under --json raises
    before printing anything (fail closed).

No production edits; test-only.
"""

import datetime as dt
import decimal
import json
import pathlib
import re
import sys
import types

import pytest

from scripts import utc_now as un

UTC = dt.timezone.utc
FROZEN = 1767225600.0  # 2026-01-01T00:00:00Z
MID = dt.datetime(2026, 1, 1, tzinfo=UTC).timestamp()

PLAIN_RE = re.compile(
    r"^UTC_NOW iso=(\S+) epoch_s=(-?\d+) epoch_ms=(-?\d+) et=(.+) "
    r"utc_day=(\S+) to_midnight_s=(-?\d+)$"
)


def _freeze(monkeypatch, value):
    monkeypatch.setattr(un, "time", types.SimpleNamespace(time=lambda: value))
    return value


def _call_cli(monkeypatch, argv, clock):
    _freeze(monkeypatch, clock)
    monkeypatch.setattr(sys, "argv", ["utc_now.py"] + argv)
    return un.main()


def _run_cli(monkeypatch, capsys, argv, clock):
    assert _call_cli(monkeypatch, argv, clock) == 0
    out, err = capsys.readouterr()
    return out, err


def _run_cli_exit(monkeypatch, capsys, argv, clock):
    _freeze(monkeypatch, clock)
    monkeypatch.setattr(sys, "argv", ["utc_now.py"] + argv)
    with pytest.raises(SystemExit) as exc:
        un.main()
    out, err = capsys.readouterr()
    return exc.value.code, out, err


# --- snapshot structure -----------------------------------------------------


def test_snapshot_returns_exactly_six_fields_with_expected_types(monkeypatch):
    _freeze(monkeypatch, FROZEN)
    snap = un.snapshot()
    assert set(snap) == {"iso", "epoch_s", "epoch_ms", "et", "utc_day", "to_midnight_s"}
    assert isinstance(snap["iso"], str)
    assert isinstance(snap["et"], str)
    assert isinstance(snap["utc_day"], str)
    assert isinstance(snap["epoch_s"], int)
    assert isinstance(snap["epoch_ms"], int)
    assert isinstance(snap["to_midnight_s"], int)


def test_snapshot_is_deterministic_and_returns_a_fresh_dict(monkeypatch):
    _freeze(monkeypatch, FROZEN)
    first = un.snapshot()
    second = un.snapshot()
    assert first == second
    first["iso"] = "MUTATED"
    assert un.snapshot()["iso"] == "2026-01-01T00:00:00Z"


def test_snapshot_whole_second_baseline(monkeypatch):
    _freeze(monkeypatch, FROZEN)
    assert un.snapshot() == {
        "iso": "2026-01-01T00:00:00Z",
        "epoch_s": 1767225600,
        "epoch_ms": 1767225600000,
        "et": "2025-12-31 19:00:00 EST",
        "utc_day": "2026-01-01",
        "to_midnight_s": 86400,
    }


# --- P1: mixed rounding precision -------------------------------------------


@pytest.mark.parametrize(
    "clock, iso, epoch_s, epoch_ms",
    [
        (-0.0005, "1969-12-31T23:59:59Z", 0, 0),
        (-1.5, "1969-12-31T23:59:58Z", -1, -1500),
        (0.5, "1970-01-01T00:00:00Z", 0, 500),
        (1.5, "1970-01-01T00:00:01Z", 1, 1500),
    ],
)
def test_epoch_fields_truncate_toward_zero_while_iso_rounds(
    monkeypatch, clock, iso, epoch_s, epoch_ms
):
    _freeze(monkeypatch, clock)
    snap = un.snapshot()
    assert snap["iso"] == iso
    assert snap["epoch_s"] == epoch_s
    assert snap["epoch_ms"] == epoch_ms


@pytest.mark.parametrize(
    "clock, iso",
    [
        (0.9999994, "1970-01-01T00:00:00Z"),
        (0.9999995, "1970-01-01T00:00:01Z"),
        (0.9999999, "1970-01-01T00:00:01Z"),
        (-0.9999994, "1969-12-31T23:59:59Z"),
        (-0.9999995, "1969-12-31T23:59:59Z"),
        (-0.9999999, "1969-12-31T23:59:59Z"),
    ],
)
def test_iso_microsecond_rounding_boundary(monkeypatch, clock, iso):
    _freeze(monkeypatch, clock)
    snap = un.snapshot()
    assert snap["iso"] == iso
    assert snap["epoch_s"] == int(clock)
    assert snap["epoch_ms"] == int(clock * 1000)


def test_iso_and_epoch_s_disagree_by_one_second_at_the_rounding_boundary(monkeypatch):
    _freeze(monkeypatch, 0.9999995)
    snap = un.snapshot()
    assert snap["iso"] == "1970-01-01T00:00:01Z"
    assert snap["epoch_s"] == 0
    assert snap["epoch_ms"] == 999
    iso_epoch = dt.datetime.fromisoformat(snap["iso"].replace("Z", "+00:00")).timestamp()
    assert iso_epoch == 1.0
    assert iso_epoch - snap["epoch_s"] == 1.0


def test_iso_and_epoch_s_disagree_by_one_second_for_a_negative_fraction(monkeypatch):
    _freeze(monkeypatch, -0.0005)
    snap = un.snapshot()
    assert snap["iso"] == "1969-12-31T23:59:59Z"
    assert snap["epoch_s"] == 0
    assert snap["epoch_ms"] == 0
    iso_epoch = dt.datetime.fromisoformat(snap["iso"].replace("Z", "+00:00")).timestamp()
    assert iso_epoch == -1.0
    assert snap["epoch_ms"] == 0  # truncated toward zero, not floored to -1


# --- P2/P3: to_midnight rounding and UTC basis ------------------------------


def test_exactly_midnight_reports_the_next_midnight_not_zero(monkeypatch):
    _freeze(monkeypatch, MID)
    snap = un.snapshot()
    assert snap["to_midnight_s"] == 86400
    assert snap["utc_day"] == "2026-01-01"
    assert snap["iso"] == "2026-01-01T00:00:00Z"


@pytest.mark.parametrize(
    "offset, expected",
    [
        (-0.4, 0),
        (-0.5, 0),
        (-0.6, 1),
        (-1.5, 2),
        (-2.5, 2),
        (-3.5, 4),
    ],
)
def test_to_midnight_rounds_half_to_even(monkeypatch, offset, expected):
    _freeze(monkeypatch, MID + offset)
    assert un.snapshot()["to_midnight_s"] == expected


@pytest.mark.parametrize("micros, expected", [(400000, 1), (500000, 0), (600000, 0)])
def test_to_midnight_within_the_last_second(monkeypatch, micros, expected):
    _freeze(monkeypatch, dt.datetime(2026, 1, 1, 23, 59, 59, micros, tzinfo=UTC).timestamp())
    assert un.snapshot()["to_midnight_s"] == expected


def test_to_midnight_is_utc_not_et(monkeypatch):
    _freeze(monkeypatch, dt.datetime(2026, 1, 1, 5, 0, tzinfo=UTC).timestamp())
    snap = un.snapshot()
    assert snap["et"] == "2026-01-01 00:00:00 EST"  # local midnight in ET
    assert snap["utc_day"] == "2026-01-01"
    assert snap["to_midnight_s"] == 68400  # 20 h to the next UTC midnight


# --- P4: year bounds --------------------------------------------------------


def test_upper_bound_year_9999_is_accepted(monkeypatch):
    _freeze(monkeypatch, 253402300799)
    snap = un.snapshot()
    assert snap["iso"] == "9999-12-31T23:59:59Z"
    assert snap["utc_day"] == "9999-12-31"
    assert snap["epoch_s"] == 253402300799
    assert snap["to_midnight_s"] == 1


def test_year_10000_is_rejected(monkeypatch):
    _freeze(monkeypatch, 253402300800)
    with pytest.raises(ValueError, match="year 10000"):
        un.snapshot()


def test_max_subsecond_that_rounds_into_year_10000_is_rejected(monkeypatch):
    _freeze(monkeypatch, 253402300799.9999999)
    with pytest.raises(ValueError, match="year 10000"):
        un.snapshot()


def test_just_below_that_boundary_is_accepted(monkeypatch):
    _freeze(monkeypatch, 253402300799.9)
    snap = un.snapshot()
    assert snap["iso"] == "9999-12-31T23:59:59Z"
    assert snap["to_midnight_s"] == 0


def test_year_1_is_accepted_but_et_degrades_and_the_year_is_not_padded(monkeypatch):
    _freeze(monkeypatch, -62135596800)
    snap = un.snapshot()
    assert snap["iso"] == "1-01-01T00:00:00Z"
    assert snap["utc_day"] == "1-01-01"
    assert snap["et"] == "unavailable"
    assert snap["epoch_s"] == -62135596800
    assert snap["to_midnight_s"] == 86400


def test_year_zero_is_rejected(monkeypatch):
    _freeze(monkeypatch, -62135596801)
    with pytest.raises(ValueError, match="year 0"):
        un.snapshot()


# --- P5/P6/P7: non-finite, clock types, clock failure ------------------------


@pytest.mark.parametrize(
    "clock, exc",
    [
        (float("nan"), ValueError),
        (float("inf"), OverflowError),
        (float("-inf"), OverflowError),
    ],
)
def test_non_finite_clock_raises(monkeypatch, clock, exc):
    _freeze(monkeypatch, clock)
    with pytest.raises(exc):
        un.snapshot()


@pytest.mark.parametrize(
    "clock",
    ["0", pathlib.Path("/x"), None, decimal.Decimal("0"), 1 + 0j, object()],
)
def test_non_numeric_clock_raises_type_error(monkeypatch, clock):
    _freeze(monkeypatch, clock)
    with pytest.raises(TypeError):
        un.snapshot()


def test_bool_clock_is_silently_accepted_as_int(monkeypatch):
    _freeze(monkeypatch, True)
    assert un.snapshot()["epoch_s"] == 1
    _freeze(monkeypatch, False)
    assert un.snapshot()["epoch_s"] == 0


def test_clock_error_propagates_instead_of_being_swallowed(monkeypatch):
    def boom():
        raise OSError("clock dead")

    monkeypatch.setattr(un, "time", types.SimpleNamespace(time=boom))
    with pytest.raises(OSError, match="clock dead"):
        un.snapshot()


# --- P8: ET offsets, DST gap/fold, tzinfo fallback ---------------------------


def test_et_offset_is_derived_per_date(monkeypatch):
    _freeze(monkeypatch, dt.datetime(2026, 1, 15, 12, 0, tzinfo=UTC).timestamp())
    assert un.snapshot()["et"] == "2026-01-15 07:00:00 EST"
    _freeze(monkeypatch, dt.datetime(2026, 7, 15, 12, 0, tzinfo=UTC).timestamp())
    assert un.snapshot()["et"] == "2026-07-15 08:00:00 EDT"


def test_spring_forward_skips_the_nonexistent_0230(monkeypatch):
    _freeze(monkeypatch, dt.datetime(2026, 3, 8, 6, 30, tzinfo=UTC).timestamp())
    assert un.snapshot()["et"] == "2026-03-08 01:30:00 EST"
    _freeze(monkeypatch, dt.datetime(2026, 3, 8, 7, 30, tzinfo=UTC).timestamp())
    assert un.snapshot()["et"] == "2026-03-08 03:30:00 EDT"


def test_fall_back_ambiguity_shows_only_through_the_zone_abbreviation(monkeypatch):
    _freeze(monkeypatch, dt.datetime(2026, 11, 1, 5, 30, tzinfo=UTC).timestamp())
    first = un.snapshot()["et"]
    _freeze(monkeypatch, dt.datetime(2026, 11, 1, 6, 30, tzinfo=UTC).timestamp())
    second = un.snapshot()["et"]
    assert first == "2026-11-01 01:30:00 EDT"
    assert second == "2026-11-01 01:30:00 EST"
    # The %Z abbreviation is the only disambiguator: the string carries no offset.
    assert first.split()[:2] == second.split()[:2]
    assert first.split()[2] == "EDT"
    assert second.split()[2] == "EST"


def test_et_degrades_to_unavailable_when_zoneinfo_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "zoneinfo", None)
    _freeze(monkeypatch, FROZEN)
    snap = un.snapshot()
    assert snap["et"] == "unavailable"
    assert snap["iso"] == "2026-01-01T00:00:00Z"
    assert snap["epoch_s"] == 1767225600
    assert snap["to_midnight_s"] == 86400


# --- P9: CLI ---------------------------------------------------------------


def test_json_output_is_sorted_key_json_with_exactly_six_fields(monkeypatch, capsys):
    out, err = _run_cli(monkeypatch, capsys, ["--json"], FROZEN)
    assert err == ""
    assert out.count("\n") == 1
    payload = json.loads(out)
    assert list(payload) == sorted(payload)
    assert set(payload) == {"iso", "epoch_s", "epoch_ms", "et", "utc_day", "to_midnight_s"}
    assert isinstance(payload["iso"], str)
    assert isinstance(payload["et"], str)
    assert isinstance(payload["utc_day"], str)
    assert isinstance(payload["epoch_s"], int)
    assert isinstance(payload["epoch_ms"], int)
    assert isinstance(payload["to_midnight_s"], int)
    assert payload["iso"] == "2026-01-01T00:00:00Z"
    assert payload["epoch_s"] == 1767225600
    assert payload["epoch_ms"] == 1767225600000
    assert payload["et"] == "2025-12-31 19:00:00 EST"
    assert payload["utc_day"] == "2026-01-01"
    assert payload["to_midnight_s"] == 86400


def test_plain_output_is_one_line_with_six_labels_matching_json(monkeypatch, capsys):
    plain, err = _run_cli(monkeypatch, capsys, [], FROZEN)
    assert err == ""
    match = PLAIN_RE.match(plain.strip())
    assert match, plain
    iso, epoch_s, epoch_ms, et, utc_day, to_midnight = match.groups()
    assert (iso, int(epoch_s), int(epoch_ms), et, utc_day, int(to_midnight)) == (
        "2026-01-01T00:00:00Z",
        1767225600,
        1767225600000,
        "2025-12-31 19:00:00 EST",
        "2026-01-01",
        86400,
    )
    payload = json.loads(_run_cli(monkeypatch, capsys, ["--json"], FROZEN)[0])
    assert payload["iso"] == iso
    assert payload["epoch_s"] == int(epoch_s)
    assert payload["epoch_ms"] == int(epoch_ms)
    assert payload["et"] == et
    assert payload["utc_day"] == utc_day
    assert payload["to_midnight_s"] == int(to_midnight)


def test_plain_output_uses_the_same_rounded_instant_as_json(monkeypatch, capsys):
    plain, _ = _run_cli(monkeypatch, capsys, [], 0.9999995)
    match = PLAIN_RE.match(plain.strip())
    assert match, plain
    assert match.group(1) == "1970-01-01T00:00:01Z"
    assert int(match.group(2)) == 0
    assert int(match.group(3)) == 999


def test_help_exits_zero_and_documents_json(monkeypatch, capsys):
    code, out, err = _run_cli_exit(monkeypatch, capsys, ["-h"], FROZEN)
    assert code == 0
    assert "authoritative UTC clock" in out
    assert "--json" in out
    assert err == ""


def test_unknown_argument_exits_two_with_usage_on_stderr(monkeypatch, capsys):
    code, out, err = _run_cli_exit(monkeypatch, capsys, ["--bogus"], FROZEN)
    assert code == 2
    assert out == ""
    assert "usage: utc_now.py" in err
    assert "unrecognized arguments" in err


def test_json_with_nan_clock_raises_before_printing(monkeypatch, capsys):
    with pytest.raises(ValueError):
        _call_cli(monkeypatch, ["--json"], float("nan"))
    out, err = capsys.readouterr()
    assert out == ""