#!/usr/bin/env python3
"""GAP57-03: tools/s12_rejection_funnel.py per-class rejection funnel.

Contract under test (pure fixtures: in-memory lines / tmp_path files; no live
journal, no network, no writes):

  * scan(lines) is pure and counts: cycles + admitted brackets, paper orders,
    and every rejection class (one class per reason string, never merged),
    with rejected_in_total = sum over classes.
  * book_unreadable_maker / book_unreadable_generic / edge_check_at_fill_price /
    no_executable_depth are the four feasibility classes; unknown_poly_asset,
    shared_exposure_unavailable, exposure_db_failed and budget_or_cash_blocked
    are "other" classes counted for an honest total but never merged into a
    feasibility class.
  * evidence pairing: a /bbo poll for the same slug inside PAIR_WINDOW_MS
    (2000ms) yields sub="read_<status>"; outside the window, without a poll, or
    without a parseable timestamp yields "no_recent_read" (never guessed).
  * _band(n): n >= MIN_N (30) is "significant", else "too_few_rows" and is
    never called a finding.
  * format_funnel: FUNNEL_EMPTY when there are no classes; classes sorted by
    descending n; every bucket prints its band; the legend states the MIN_N
    threshold; the total line sums classes.
  * main: --json emits the funnel + source; text default prints the funnel;
    exit 2 on an empty tape (zero cycles and zero rejections); non-zero exit
    with a message on a missing file, on files+--unit together, and on no
    tape at all.

DRY-only audit. No production source edits, no live orders. Tests are
committed per the lane protocol.

This pass adds edges the committed set left open (new, not restatements):
pairing is per-slug; the window is inclusive at exactly PAIR_WINDOW_MS
(2000ms) and exclusive at 2001ms; an unparseable or timestamp-less /bbo
line overwrites the last good poll and shadows it (current behavior,
recovered by a later good poll); a poll later in the tape but timestamped
after the rejection still pairs because a negative delta is not rejected
(clock skew); ISO-T/ISO-dot timestamps are not extracted by TS_RE even
though _parse_ts accepts them, so they pair as no_recent_read; the exit
rule is zero cycles AND zero rejections, so an orders-only tape still
exits 2; sub buckets are banded with the same MIN_N as the class, so a
significant class can have too_few_rows subs; the mocked --unit/journalctl
path passes --no-pager --since and exits non-zero on a non-zero rc or a
missing binary.
"""
import json
import pathlib
import types

import pytest

TOOL_PATH = (pathlib.Path(__file__).resolve().parent.parent
             / "tools/s12_rejection_funnel.py")

EM = "\u2014"  # the recorded em dash; written as an escape so this file stays ASCII


def _load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("s12_gap57", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def funnel():
    return _load_tool()


# ------------------------------------------------------------------ helpers

def _cycle(brackets=5):
    return "PolyUS Cycle: slot=1 Tradable Brackets: %d" % brackets


def _order(variant="PAPER ORDER"):
    return "poly_us_trader - %s recorded for SLUG0" % variant


def _a3(slug="SLUG1", side="yes", sep="-"):
    return ("poly_us_trader %s A3 unreadable book for %s %s %s skipping "
            "paper maker order" % (sep, slug, side, sep))


def _a2generic(slug="SLUG2", sep="-"):
    return ("poly_us_trader %s A2 unreadable book for %s no %s skipping "
            "trade" % (sep, slug, sep))


def _edge(slug="FILL1", sep="-"):
    return ("poly_us_trader %s A2 edge check failed at fill price 12.34 %s "
            "skipping %s" % (sep, sep, slug))


def _depth(slug="SLUG9", sep="-"):
    return ("poly_us_trader %s No executable depth for %s %s skipping entry"
            % (sep, slug, sep))


def _ts(ms):
    """Timestamp ms after 2026-12-06 05:47:00, in the journal's comma format."""
    import datetime
    t = datetime.datetime(2026, 12, 6, 5, 47, 0) + datetime.timedelta(
        milliseconds=ms)
    return t.strftime("%Y-%m-%d %H:%M:%S,") + "%03d" % (t.microsecond // 1000)


def _iso(ms, sep="T"):
    """ISO-8601 timestamp with milliseconds, sep between date and time."""
    import datetime
    t = datetime.datetime(2026, 12, 6, 5, 47, 0) + datetime.timedelta(
        milliseconds=ms)
    return t.strftime("%Y-%m-%d") + sep + t.strftime("%H:%M:%S.") + "%03d" % (
        t.microsecond // 1000)


def _bbo(slug, status, ts):
    return ('%s INFO httpx HTTP Request: GET '
            'http://10.0.0.5:8000/v1/markets/%s/bbo "HTTP/1.1 %s"'
            % (ts, slug, status))


def _rejection(slug, ts):
    return "%s INFO poly_us_trader %s" % (ts, _a3(slug))


# --------------------------------------------------------------------- scan

def test_scan_empty_lines(funnel):
    out = funnel.scan([])
    assert out["rows_in_cycles"] == 0
    assert out["admitted_brackets"] == 0
    assert out["orders_recorded"] == 0
    assert out["classes"] == {}
    assert out["rejected_in_total"] == 0
    assert out["min_n"] == 30
    assert out["pair_window_ms"] == 2000.0


def test_scan_cycles_and_orders(funnel):
    out = funnel.scan([_cycle(7), _order(), _order("paper order"),
                       _order("order filled"), _order("filled paper")])
    assert out["rows_in_cycles"] == 1
    assert out["admitted_brackets"] == 7
    # all four order phrasings count exactly once each
    assert out["orders_recorded"] == 4
    assert out["rejected_in_total"] == 0


def test_scan_book_unreadable_maker_class(funnel):
    out = funnel.scan([_a3("SLUG1")])
    assert "book_unreadable_maker" in out["classes"]
    rec = out["classes"]["book_unreadable_maker"]
    assert rec["n"] == 1
    assert rec["first_line"] == 1
    assert rec["sub"] == {"no_recent_read": 1}
    assert out["rejected_in_total"] == 1
    # the generic class is separate, never merged
    assert "book_unreadable_generic" not in out["classes"]


def test_scan_book_unreadable_generic_class(funnel):
    out = funnel.scan([_a2generic("SLUG2")])
    assert out["classes"]["book_unreadable_generic"]["n"] == 1
    assert out["rejected_in_total"] == 1


def test_scan_edge_check_at_fill_price_class(funnel):
    out = funnel.scan([_edge("FILL1")])
    assert out["classes"]["edge_check_at_fill_price"]["n"] == 1
    assert out["rejected_in_total"] == 1


def test_scan_no_executable_depth_class(funnel):
    out = funnel.scan([_depth("SLUG9")])
    assert out["classes"]["no_executable_depth"]["n"] == 1
    assert out["rejected_in_total"] == 1


def test_scan_other_classes_counted_but_separate(funnel):
    lines = [
        "poly_us_trader - Unknown Poly asset for SLUG2",
        "Shared exposure API unavailable for SLUG3",
        "Reservation lookup failed for SLUG4",
        "poly_us_trader - cost above 5.00 for SLUG5",
        _a3("SLUG1"),
    ]
    out = funnel.scan(lines)
    assert set(out["classes"]) == {
        "unknown_poly_asset", "shared_exposure_unavailable",
        "exposure_db_failed", "budget_or_cash_blocked",
        "book_unreadable_maker"}
    assert out["classes"]["unknown_poly_asset"]["n"] == 1
    assert out["classes"]["budget_or_cash_blocked"]["n"] == 1
    # the total sums every class, feasibility or not
    assert out["rejected_in_total"] == 5


def test_scan_em_and_plain_separators_same_class(funnel):
    out = funnel.scan([_a3("S1", sep="-"), _a3("S2", sep=EM),
                      _a2generic("S3", sep=EM), _depth("S4", sep=EM)])
    assert out["classes"]["book_unreadable_maker"]["n"] == 2
    assert out["classes"]["book_unreadable_generic"]["n"] == 1
    assert out["classes"]["no_executable_depth"]["n"] == 1


def test_scan_pairing_within_window_read_status(funnel):
    lines = [
        _bbo("SLUG1", "200", _ts(0)),
        _rejection("SLUG1", _ts(1000)),          # 1000ms after the poll
        _bbo("SLUG1", "429", _ts(2000)),
        _rejection("SLUG1", _ts(2500)),          # 500ms after the 429
    ]
    out = funnel.scan(lines)
    sub = out["classes"]["book_unreadable_maker"]["sub"]
    assert sub == {"read_200": 1, "read_429": 1}


def test_scan_pairing_outside_window_and_missing_ts(funnel):
    lines = [
        _bbo("SLUG1", "200", _ts(0)),
        _rejection("SLUG1", _ts(2500)),          # 2500ms > 2000ms window
        _rejection("SLUG2", "no timestamp here"),  # no ts and no poll
        _rejection("SLUG3", _ts(999999999)),     # ts but the poll is unreadable
    ]
    # the poll for SLUG3 arrives with an unparseable timestamp, so the pairing
    # must fall back to no_recent_read instead of guessing
    lines.append(_bbo("SLUG3", "200", "not-a-timestamp"))
    out = funnel.scan(lines)
    sub = out["classes"]["book_unreadable_maker"]["sub"]
    assert sub == {"no_recent_read": 3}


def test_scan_poll_without_rejection_does_not_invent_classes(funnel):
    out = funnel.scan([_bbo("SLUG1", "200", _ts(0))])
    assert out["classes"] == {}
    assert out["rejected_in_total"] == 0
    assert out["rows_in_cycles"] == 0


def test_scan_first_line_numbers(funnel):
    out = funnel.scan(["noise", "noise2", _a3("S1"), _cycle(1)])
    assert out["classes"]["book_unreadable_maker"]["first_line"] == 3
    assert out["rows_in_cycles"] == 1
    assert out["admitted_brackets"] == 1


def test_scan_rejected_in_total_sums_classes(funnel):
    out = funnel.scan([_a3("S1"), _a2generic("S2"), _edge("F1"),
                       _depth("S3"), _order()])
    assert out["rejected_in_total"] == 4
    assert out["orders_recorded"] == 1


# -------------------------------------------------------------------- bands

def test_band_boundaries(funnel):
    assert funnel._band(29) == "too_few_rows"
    assert funnel._band(30) == "significant"
    assert funnel._band(0) == "too_few_rows"


def test_format_funnel_empty(funnel):
    out = funnel.format_funnel(funnel.scan([]), "test")
    assert "FUNNEL_EMPTY" in out
    assert "class=" not in out
    assert "rows_rejected_in_total=0 across 0 classes" in out


def test_format_funnel_sorted_desc_and_legend(funnel):
    f = funnel.scan([_a3("S1"), _a3("S2"), _a2generic("S3")])
    out = funnel.format_funnel(f, "test")
    lines = out.splitlines()
    class_lines = [ln for ln in lines if ln.startswith("class=")]
    assert class_lines[0].startswith("class=book_unreadable_maker n=2")
    assert class_lines[1].startswith("class=book_unreadable_generic n=1")
    assert "band=too_few_rows" in out
    assert "band=significant means n>=30" in out
    assert "rows_rejected_in_total=3 across 2 classes" in out


def test_format_funnel_band_at_min_n(funnel):
    lines = []
    for i in range(30):
        lines.append(_a3("S%d" % i))
    out = funnel.format_funnel(funnel.scan(lines), "test")
    assert "class=book_unreadable_maker n=30 band=significant" in out


# --------------------------------------------------------------------- main

def _write(tmp_path, text, name="tape.log"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_main_json_contract(tmp_path, capsys, funnel):
    tape = _write(tmp_path, _cycle(4) + "\n" + _a3("SLUG1") + "\n")
    rc = funnel.main([str(tape), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows_in_cycles"] == 1
    assert payload["admitted_brackets"] == 4
    assert payload["rejected_in_total"] == 1
    assert payload["classes"]["book_unreadable_maker"]["n"] == 1
    assert "tape.log" in payload["source"]


def test_main_text_default(tmp_path, capsys, funnel):
    tape = _write(tmp_path, _cycle(2) + "\n" + _a3("SLUG1") + "\n")
    rc = funnel.main([str(tape)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "FUNNEL_SOURCE" in out
    assert "class=book_unreadable_maker n=1" in out
    assert "rows_in_cycles=1 admitted_brackets=2" in out


def test_main_empty_tape_exits_2(tmp_path, capsys, funnel):
    tape = _write(tmp_path, "nothing usable here\n")
    with pytest.raises(SystemExit) as exc:
        funnel.main([str(tape)])
    assert exc.value.code == 2
    assert "FUNNEL_EMPTY" in capsys.readouterr().out


def test_main_missing_file_exits_nonzero(tmp_path, capsys, funnel):
    with pytest.raises(SystemExit) as exc:
        funnel.main([str(tmp_path / "absent.log")])
    assert exc.value.code != 0
    assert "not a file" in str(exc.value.code)  # SystemExit carries it; CLI prints to stderr


def test_main_files_and_unit_together_exits(tmp_path, capsys, funnel):
    tape = _write(tmp_path, _cycle(1) + "\n")
    with pytest.raises(SystemExit) as exc:
        funnel.main([str(tape), "--unit", "hydrogenbot-poly-us-dry.service"])
    assert exc.value.code != 0
    assert "not both" in str(exc.value.code)  # SystemExit carries it; CLI prints to stderr


def test_main_no_tape_exits(capsys, funnel):
    with pytest.raises(SystemExit) as exc:
        funnel.main([])
    assert exc.value.code != 0
    assert "no tape" in str(exc.value.code)  # SystemExit carries it; CLI prints to stderr


def test_main_reads_multiple_files(tmp_path, capsys, funnel):
    a = _write(tmp_path, _cycle(3) + "\n" + _a3("S1") + "\n", "a.log")
    b = _write(tmp_path, _a2generic("S2") + "\n", "b.log")
    rc = funnel.main([str(a), str(b), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows_in_cycles"] == 1
    assert payload["rejected_in_total"] == 2
    assert set(payload["classes"]) == {"book_unreadable_maker",
                                      "book_unreadable_generic"}


def test_main_does_not_modify_the_tape(tmp_path, funnel):
    tape = _write(tmp_path, _cycle(2) + "\n" + _a3("S1") + "\n")
    before = tape.read_bytes()
    funnel.main([str(tape), "--json"])
    assert tape.read_bytes() == before


# ------------------------------------------------------------------ new edges
# Not restating the committed coverage above: each pins a boundary or a
# current behavior the committed set left open.

def test_scan_pairing_is_per_slug(funnel):
    """A /bbo poll for one slug never evidences a rejection for another."""
    lines = [_bbo("SLUG1", "200", _ts(0)), _rejection("SLUG2", _ts(1000))]
    out = funnel.scan(lines)
    assert out["classes"]["book_unreadable_maker"]["sub"] == {"no_recent_read": 1}


def test_pairing_window_boundary_exact_2000_pairs_2001_does_not(funnel):
    """PAIR_WINDOW_MS is inclusive at 2000ms and exclusive at 2001ms."""
    at_window = [_bbo("SLUG1", "200", _ts(0)), _rejection("SLUG1", _ts(2000))]
    past_window = [_bbo("SLUG1", "200", _ts(0)), _rejection("SLUG1", _ts(2001))]
    assert funnel.scan(at_window)["classes"]["book_unreadable_maker"]["sub"] == {
        "read_200": 1
    }
    assert funnel.scan(past_window)["classes"]["book_unreadable_maker"]["sub"] == {
        "no_recent_read": 1
    }


def test_unparseable_poll_shadows_valid_poll_current_behavior(funnel):
    """Characterization: a later poll with an unparseable ts overwrites the last good poll, so the next rejection is no_recent_read even though a valid recent read exists; a later good poll recovers."""
    lines = [
        _bbo("SLUG1", "200", _ts(0)),
        _bbo("SLUG1", "200", "not-a-timestamp"),
        _rejection("SLUG1", _ts(1000)),
    ]
    assert funnel.scan(lines)["classes"]["book_unreadable_maker"]["sub"] == {
        "no_recent_read": 1
    }
    # A fresh scan that still contains the shadowing poll but ends on a good
    # poll: the last poll before the rejection is the good ts2000 one, so the
    # single rejection pairs read_200.
    recovered = [
        _bbo("SLUG1", "200", _ts(0)),
        _bbo("SLUG1", "200", "not-a-timestamp"),
        _bbo("SLUG1", "200", _ts(2000)),
        _rejection("SLUG1", _ts(2500)),
    ]
    assert funnel.scan(recovered)["classes"]["book_unreadable_maker"]["sub"] == {
        "read_200": 1
    }


def test_no_timestamp_poll_shadows_valid_poll_current_behavior(funnel):
    """A /bbo line with no machine timestamp stores (None, status) and shadows the last good poll."""
    lines = [
        _bbo("SLUG1", "200", _ts(0)),
        'INFO httpx HTTP Request: GET http://10.0.0.5:8000/v1/markets/SLUG1/bbo "HTTP/1.1 200"',
        _rejection("SLUG1", _ts(1000)),
    ]
    assert funnel.scan(lines)["classes"]["book_unreadable_maker"]["sub"] == {
        "no_recent_read": 1
    }


def test_poll_after_rejection_in_order_with_later_ts_pairs_current_behavior(funnel):
    """Characterization: pairing uses line order for the latest poll and rejects only deltas > window, never a negative delta, so a poll later in the tape but timestamped after the rejection still pairs (clock skew)."""
    lines = [_bbo("SLUG1", "200", _ts(2000)), _rejection("SLUG1", _ts(1000))]
    assert funnel.scan(lines)["classes"]["book_unreadable_maker"]["sub"] == {
        "read_200": 1
    }


def test_scan_ignores_iso_t_timestamps_for_pairing_current_behavior(funnel):
    """Characterization: TS_RE extracts only the comma journalctl form, so an ISO-T rejection pairs as no_recent_read even though _parse_ts accepts the T form."""
    lines = [_bbo("SLUG1", "200", _ts(0)), _rejection("SLUG1", _iso(1000, "T"))]
    assert funnel.scan(lines)["classes"]["book_unreadable_maker"]["sub"] == {
        "no_recent_read": 1
    }


@pytest.mark.parametrize(
    "text,expected_rc,expect_empty",
    [
        ("PolyUS Cycle: slot=1 Tradable Brackets: 3\n", 0, True),
        (
            "poly_us_trader - PAPER ORDER recorded for S\n",
            2,
            True,
        ),
        (
            "poly_us_trader - A3 unreadable book for S yes - skipping paper maker order\n",
            0,
            False,
        ),
    ],
)
def test_main_exit_condition_requires_zero_cycles_and_zero_rejections(
    tmp_path, capsys, funnel, text, expected_rc, expect_empty
):
    """Exit 2 needs zero cycles AND zero rejections; an orders-only tape still exits 2."""
    tape = _write(tmp_path, text)
    try:
        rc = funnel.main([str(tape)])
    except SystemExit as exc:
        rc = exc.code
    assert rc == expected_rc
    assert ("FUNNEL_EMPTY" in capsys.readouterr().out) is expect_empty


def test_sub_buckets_are_banded_independently_of_class(funnel):
    """A 30-row class is significant while each sub bucket is banded with the same MIN_N."""
    lines = [_bbo("SLUG1", "200", _ts(0)), _rejection("SLUG1", _ts(1000))]
    lines += [_rejection("S%d" % i, _ts(2000 + i)) for i in range(29)]
    out = funnel.scan(lines)
    rec = out["classes"]["book_unreadable_maker"]
    assert rec["n"] == 30
    assert funnel._band(rec["n"]) == "significant"
    assert rec["sub"] == {"read_200": 1, "no_recent_read": 29}
    text = funnel.format_funnel(out, "test")
    assert "class=book_unreadable_maker n=30 band=significant" in text
    assert "sub=no_recent_read n=29 band=too_few_rows" in text
    assert "sub=read_200 n=1 band=too_few_rows" in text


def test_parse_ts_accepts_supported_formats_and_rejects_invalid(funnel):
    """The three TS_FORMATS denote the same instant; garbage is None."""
    comma = funnel._parse_ts("2026-12-06 05:47:01,514")
    iso_t = funnel._parse_ts("2026-12-06T05:47:01.514")
    iso_dot = funnel._parse_ts("2026-12-06 05:47:01.514")
    assert comma == iso_t == iso_dot
    assert comma > 0
    assert funnel._parse_ts("not-a-timestamp") is None


def test_main_unit_passes_since_to_journalctl_and_scans_output(
    tmp_path, capsys, funnel, monkeypatch
):
    """The --unit path builds the read-only journalctl command with --since and scans its stdout."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return types.SimpleNamespace(
            returncode=0,
            stdout=_cycle(4) + "\n" + _rejection("S1", _ts(0)) + "\n",
            stderr="",
        )

    monkeypatch.setattr(
        funnel, "subprocess", types.SimpleNamespace(run=fake_run)
    )
    rc = funnel.main(["--unit", "u.service", "--since", "-6 hours", "--json"])
    assert rc == 0
    assert calls == [
        ["journalctl", "-u", "u.service", "--no-pager", "--since", "-6 hours"]
    ]
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "journalctl:u.service since=-6 hours"
    assert payload["rows_in_cycles"] == 1
    assert payload["admitted_brackets"] == 4
    assert payload["rejected_in_total"] == 1


def test_main_unit_journalctl_failure_exits_with_message(funnel, monkeypatch):
    """A non-zero journalctl rc is a SystemExit carrying the rc and stderr."""

    def fake_run(cmd, **kw):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(funnel, "subprocess", types.SimpleNamespace(run=fake_run))
    with pytest.raises(SystemExit) as exc:
        funnel.main(["--unit", "u.service"])
    assert "journalctl failed (1)" in str(exc.value.code)
    assert "boom" in str(exc.value.code)


def test_main_unit_missing_journalctl_exits_with_message(funnel, monkeypatch):
    """A missing journalctl binary is a SystemExit, not a traceback."""

    def fake_run(cmd, **kw):
        raise FileNotFoundError("journalctl")

    monkeypatch.setattr(funnel, "subprocess", types.SimpleNamespace(run=fake_run))
    with pytest.raises(SystemExit) as exc:
        funnel.main(["--unit", "u.service"])
    assert "journalctl not found" in str(exc.value.code)
