"""Unit tests for the direct public symbols of tools/verify_capture.py (GAP63-13).

Focus: the symbols the end-to-end test_verify_capture.py never calls directly -
VerifyError, open_segment, scan_segment and verify_prefix - plus the Findings
line format and the Seg defaults. Everything uses synthetic jsonl/.zst tapes in
tmp_path with mocked/monkeypatched boundaries: no network, no keys, no services,
no production source edits.

The zstandard module IS installed in .venv (0.26.0), so open_segment normally
takes the in-memory _ZstdModule path; the CLI fallback is pinned by hiding the
module (sys.modules entry None makes `import zstandard` raise ImportError) and
letting the real zstd CLI do the work.

Pinned behaviors:
  * VerifyError is an Exception carrying its message; discover() raises it for
    an unreadable directory (OSError) instead of crashing.
  * open_segment yields the raw bytes for a plain segment and the exact same
    lines for a .zst segment, on whichever backend is available; a corrupt
    .zst on the CLI path raises VerifyError on exit.
  * scan_segment fills rows/nbytes/first_ts/last_ts/same_ms_max/zero_price_rows/
    one_sided_rows/identical_rows/truncated_tail_rows and reports ts_order,
    ts_missing, book_empty, parse_error and truncated_tail exactly.
  * verify_prefix returns False for a clean tape and True for no_segments,
    discover errors, boundary_order and io_error, printing the matching lines.
  * main() returns 0/1 and exits 2 when no prefix is given.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import verify_capture as vc  # noqa: E402


def _book(ts, ticker, bid=5, ask=6):
    return {"ts": ts, "ticker": ticker, "yes_bid": bid, "yes_ask": ask}


def _jsonl(path: Path, rows, tail=""):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail)
    return path


def _zst(path: Path, rows):
    """Write rows as a .zst segment via the zstd CLI (deterministic)."""
    src = path.parent / ("_src_" + path.name + ".txt")
    src.write_text("".join(json.dumps(r) + "\n" for r in rows))
    with open(path, "wb") as fh:
        subprocess.run(["zstd", "-q", "-c", str(src)], stdout=fh, check=True)
    return path


def _seg(path: Path, compressed: bool) -> vc.Seg:
    return vc.Seg(path.name, str(path), compressed)


def _lines(seg):
    with vc.open_segment(seg) as fh:
        return fh.read()


# ------------------------------------------------------------------ VerifyError


def test_verify_error_is_an_exception_carrying_its_message():
    assert issubclass(vc.VerifyError, Exception)
    with pytest.raises(vc.VerifyError, match="boom"):
        raise vc.VerifyError("boom")
    assert str(vc.VerifyError("boom")) == "boom"


def test_discover_unreadable_directory_raises_verifyerror(tmp_path):
    blocker = tmp_path / "afile"
    blocker.write_text("not a directory")
    with pytest.raises(vc.VerifyError):
        vc.discover(str(blocker), "p")


# ------------------------------------------------------------------- open_segment


def test_open_segment_plain_yields_the_raw_bytes(tmp_path):
    path = _jsonl(tmp_path / "p.jsonl", [_book(1000, "T1"), _book(1001, "T1")])
    seg = _seg(path, False)
    assert vc.open_segment(seg) is not None
    assert _lines(seg) == path.read_bytes()


def test_open_segment_zst_roundtrips_to_identical_lines(tmp_path):
    rows = [_book(1000, "T1"), _book(1000, "T2"), _book(1001, "T1")]
    path = _zst(tmp_path / "p.jsonl.1.zst", rows)
    seg = _seg(path, True)
    assert _lines(seg) == "".join(
        json.dumps(r) + "\n" for r in rows
    ).encode()


def test_open_segment_chooses_backend_by_availability(tmp_path):
    path = _jsonl(tmp_path / "p.jsonl", [_book(1000, "T1")])
    plain = _seg(path, False)
    assert hasattr(vc.open_segment(plain), "readline")
    zpath = _zst(tmp_path / "p.jsonl.1.zst", [_book(1000, "T1")])
    zseg = _seg(zpath, True)
    try:
        import zstandard  # noqa: F401
    except ImportError:
        expected = vc._ZstdCli
    else:
        expected = vc._ZstdModule
    assert isinstance(vc.open_segment(zseg), expected)


def test_open_segment_zst_cli_fallback_decompresses(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "zstandard", None)  # force the CLI path
    rows = [_book(1000, "T1"), _book(1001, "T1")]
    path = _zst(tmp_path / "p.jsonl.1.zst", rows)
    seg = _seg(path, True)
    assert isinstance(vc.open_segment(seg), vc._ZstdCli)
    assert _lines(seg) == "".join(
        json.dumps(r) + "\n" for r in rows
    ).encode()


def test_open_segment_corrupt_zst_cli_raises_verifyerror(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "zstandard", None)
    path = tmp_path / "p.jsonl.1.zst"
    path.write_bytes(b"not a zstd frame")
    seg = _seg(path, True)
    with pytest.raises(vc.VerifyError):
        with vc.open_segment(seg) as fh:
            fh.read()


# ------------------------------------------------------------------ scan_segment


def test_scan_segment_counts_bounds_and_informational_metrics(tmp_path):
    path = _jsonl(
        tmp_path / "p.jsonl",
        [
            _book(1000, "T1", 5, 6),
            _book(1000, "T1", 5, 6),      # byte-identical re-log in the same ms
            _book(1001, "T1", None, 6),   # one-sided (empty bid)
            _book(1002, "T1", 0, 0),      # locked at $0.00: measured, not failed
        ],
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 4
    assert seg.first_ts == 1000 and seg.last_ts == 1002
    assert seg.nbytes == path.stat().st_size
    assert seg.same_ms_max == 2
    assert seg.identical_rows == 1
    assert seg.one_sided_rows == 1
    assert seg.zero_price_rows == 1
    assert seg.truncated_tail_rows == 0
    assert findings.lines == []


def test_scan_segment_uses_recv_ts_for_order_and_bounds(tmp_path):
    # Venue ts jitters down between trades; recv_ts is the recorder order.
    rows = [
        {"ts": 2000, "recv_ts": 2001, "ticker": "T1", "price": 50},
        {"ts": 1999, "recv_ts": 2002, "ticker": "T1", "price": 51},
        {"ts": 2005, "recv_ts": 2003, "ticker": "T1", "price": 52},
    ]
    path = _jsonl(tmp_path / "p.jsonl", rows)
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 3
    assert seg.first_ts == 2001 and seg.last_ts == 2003  # recv_ts bounds, not ts
    assert findings.lines == []


def test_scan_segment_non_numeric_recv_ts_falls_back_to_ts(tmp_path):
    rows = [
        {"ts": 1000, "recv_ts": "not-a-number", "ticker": "T1", "price": 1},
        {"ts": 1001, "recv_ts": True, "ticker": "T1", "price": 2},  # bool -> ts
        {"ts": 1002, "ticker": "T1", "price": 3},                   # no recv_ts
    ]
    path = _jsonl(tmp_path / "p.jsonl", rows)
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 3
    assert seg.first_ts == 1000 and seg.last_ts == 1002  # fell back to ts
    assert findings.lines == []


def test_scan_segment_ts_missing_fails_for_string_and_bool(tmp_path):
    path = _jsonl(
        tmp_path / "p.jsonl",
        [
            {"ts": "1000", "ticker": "T1", "price": 1},   # string ts
            {"ts": True, "ticker": "T1", "price": 2},      # bool ts
        ],
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 0  # both rejected before counting
    lines = "\n".join(findings.lines)
    assert lines.count("VERIFY_FAIL ts_missing") == 2
    assert "ts='1000'" in lines
    assert "ts=True" in lines


def test_scan_segment_book_empty_fails_on_bool_price_but_zero_is_valid(tmp_path):
    path = _jsonl(
        tmp_path / "p.jsonl",
        [
            _book(1000, "T1", 1, 2),           # 1 is a real number: fine
            _book(1001, "T1", True, 5),        # bool is not a price: fails
            _book(1002, "T1", 0, 0),           # 0.00 resting level: fine
        ],
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 3
    assert seg.zero_price_rows == 1
    assert len(findings.lines) == 1
    assert "VERIFY_FAIL book_empty" in findings.lines[0]
    assert "yes_bid=True ticker='T1'" in findings.lines[0]


def test_scan_segment_truncated_final_line_warns_and_is_counted(tmp_path):
    path = _jsonl(
        tmp_path / "p.jsonl",
        [_book(1000, "T1"), _book(1001, "T1")],
        tail='{"ts": 1002, "ticker": "T1", "yes_b',  # cut mid-line, last line
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 2
    assert seg.truncated_tail_rows == 1
    assert len(findings.lines) == 1
    line = findings.lines[0]
    assert line.startswith("VERIFY_WARN truncated_tail")
    assert str(path) in line and ":3 " in line
    assert "live writer flush cut the final line" in line


def test_scan_segment_zst_cli_backend_scans_correctly(tmp_path, monkeypatch):
    """The .zst FORMAT is fine: on the CLI backend (a real pipe, line-iterable)
    scan_segment reads a rolled segment and counts it exactly like a plain one."""
    monkeypatch.setitem(sys.modules, "zstandard", None)  # force _ZstdCli
    path = _zst(tmp_path / "p.jsonl.1.zst", [_book(1000, "T1"), _book(1001, "T1")])
    seg = _seg(path, True)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=False)
    assert seg.rows == 2
    assert seg.first_ts == 1000 and seg.last_ts == 1001
    assert seg.nbytes == path.stat().st_size
    assert findings.lines == []


@pytest.mark.xfail(
    strict=True,
    reason=("KNOWN PRODUCTION DEFECT (reported, not fixed here): with the zstandard "
            "module importable, open_segment returns _ZstdModule whose reader is not "
            "line-iterable (__iter__/__next__ raise io.UnsupportedOperation), so "
            "scan_segment's `for ... in enumerate(fh, 1)` raises and verify_prefix "
            "reports io_error for every .zst segment. zstandard is not in "
            "requirements.txt but is installed in .venv (0.26.0), which flips the "
            "path. Fix: read the stream and split lines (or force the CLI backend). "
            "Strict xfail: if this is fixed it XPASSes and fails the suite, forcing "
            "this test to be updated to assert the successful scan."),
)
def test_scan_segment_zst_module_backend_scans_correctly(tmp_path):
    pytest.importorskip("zstandard")
    path = _zst(tmp_path / "p.jsonl.1.zst", [_book(1000, "T1"), _book(1001, "T1")])
    seg = _seg(path, True)
    assert isinstance(vc.open_segment(seg), vc._ZstdModule)  # module backend, not CLI
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=False)  # contract: must not raise
    assert seg.rows == 2
    assert seg.first_ts == 1000 and seg.last_ts == 1001
    assert findings.lines == []


def test_scan_segment_midfile_parse_error_fails_and_last_line_still_parses(tmp_path):
    path = _jsonl(
        tmp_path / "p.jsonl",
        [_book(1000, "T1")],
        tail='{"ts": 1001, "ticker": "T1", "yes_b\n'
        '{"ts": 1002, "ticker": "T1", "yes_bid": 3, "yes_ask": 4}\n',
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    # the partial middle line is a parse_error; the final line still parses
    assert len(findings.lines) == 1
    assert findings.lines[0].startswith("VERIFY_FAIL parse_error")
    assert "%s:2 " % str(path) in findings.lines[0]
    assert "unparseable line" in findings.lines[0]
    assert seg.rows == 2
    assert seg.truncated_tail_rows == 0


def test_scan_segment_blank_lines_are_skipped(tmp_path):
    path = tmp_path / "p.jsonl"
    path.write_text(
        json.dumps(_book(1000, "T1")) + "\n"
        "\n"
        "   \n"
        + json.dumps(_book(1001, "T1")) + "\n"
    )
    seg = _seg(path, False)
    findings = vc.Findings()
    vc.scan_segment(seg, findings, is_live=True)
    assert seg.rows == 2
    assert seg.first_ts == 1000 and seg.last_ts == 1001
    assert findings.lines == []


def test_findings_fail_and_warn_format(tmp_path):
    f = vc.Findings()
    f.fail("ts_order", "/x/p.jsonl", 7, "prev_ts=1 ts=0 delta_ms=-1")
    f.warn("truncated_tail", "/x/p.jsonl", 9, "cut line")
    assert f.lines == [
        "VERIFY_FAIL ts_order /x/p.jsonl:7 prev_ts=1 ts=0 delta_ms=-1",
        "VERIFY_WARN truncated_tail /x/p.jsonl:9 cut line",
    ]
    assert vc.Findings().lines == []


def test_seg_dataclass_defaults():
    seg = vc.Seg("p.jsonl.1.zst", "/tmp/p.jsonl.1.zst", True)
    assert seg.rows == 0 and seg.nbytes == 0
    assert seg.first_ts is None and seg.last_ts is None
    assert seg.same_ms_max == 0 and seg.zero_price_rows == 0
    assert seg.truncated_tail_rows == 0


# ---------------------------------------------------------------- verify_prefix


def _run_prefix(directory, prefix):
    return vc.verify_prefix(str(directory), prefix)


def test_verify_prefix_clean_returns_false_and_prints_ok(tmp_path, capsys):
    _jsonl(tmp_path / "p.jsonl", [_book(1000, "T1"), _book(1001, "T1")])
    assert _run_prefix(tmp_path, "p") is False
    out = capsys.readouterr().out
    assert "SEG p.jsonl rows=2" in out
    assert "VERIFY_OK rows=2 segments=1" in out
    assert "NOTE same_ms_max informational" in out
    assert "VERIFY_FAIL" not in out


def test_verify_prefix_no_segments_returns_true(tmp_path, capsys):
    assert _run_prefix(tmp_path, "p") is True
    out = capsys.readouterr().out
    assert "VERIFY_FAIL no_segments" in out
    assert "VERIFY_OK" not in out


def test_verify_prefix_unreadable_dir_prints_discover_fail(tmp_path, capsys):
    blocker = tmp_path / "afile"
    blocker.write_text("x")
    assert _run_prefix(blocker, "p") is True
    out = capsys.readouterr().out
    assert "VERIFY_FAIL discover" in out
    assert str(blocker) in out


def test_verify_prefix_boundary_order_returns_true(tmp_path, capsys, monkeypatch):
    # The rolled segment is read on the CLI backend: the zstandard module path
    # cannot be iterated (see the strict xfail below), so this test pins the
    # boundary logic on the backend that actually reads .zst correctly.
    monkeypatch.setitem(sys.modules, "zstandard", None)
    _zst(tmp_path / "p.jsonl.1.zst", [_book(1000, "T1")])
    _jsonl(tmp_path / "p.jsonl", [_book(500, "T1")])
    assert _run_prefix(tmp_path, "p") is True
    out = capsys.readouterr().out
    assert "VERIFY_FAIL boundary_order" in out
    assert "live first_ts=500 < rolled last_ts=1000" in out


def test_verify_prefix_corrupt_zst_returns_true_io_error(tmp_path, capsys):
    (tmp_path / "p.jsonl.1.zst").write_bytes(b"not a zstd frame")
    assert _run_prefix(tmp_path, "p") is True
    out = capsys.readouterr().out
    assert "VERIFY_FAIL io_error" in out


def test_verify_prefix_empty_live_file_passes_with_zero_rows(tmp_path, capsys):
    # An existing but empty live tape is a real (if useless) segment: 0 rows,
    # span 0, still a PASS. Contrast with no_segments (no files at all).
    (tmp_path / "p.jsonl").write_text("")
    assert _run_prefix(tmp_path, "p") is False
    out = capsys.readouterr().out
    assert "VERIFY_OK rows=0 segments=1 span_ms=0" in out


def test_verify_prefix_multi_prefix_or_semantics_via_main(tmp_path, capsys):
    from tools.verify_capture import main
    _jsonl(tmp_path / "good.jsonl", [_book(1000, "T1")])
    (tmp_path / "bad.jsonl.1.zst").write_bytes(b"not a zstd frame")
    rc = main(["--dir", str(tmp_path), "good", "bad"])
    out = capsys.readouterr().out
    assert rc == 1                       # one failing prefix fails the run
    assert "VERIFY_OK rows=1 segments=1" in out
    assert "VERIFY_FAIL io_error" in out


def test_main_no_prefixes_exits_2(capsys):
    with pytest.raises(SystemExit) as ei:
        vc.main([])
    assert ei.value.code == 2
    assert "required" in capsys.readouterr().err