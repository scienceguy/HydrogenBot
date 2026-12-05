"""Tests for tools/verify_capture.py (recorder tape integrity verifier).

Fixtures are tiny synthetic jsonl/.zst chains in tmp_path. The zstandard module
is NOT installed in .venv, so .zst fixtures are built with the zstd CLI and the
tool exercises its CLI decompression path (the module path is identical logic
behind one context manager).
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.verify_capture import main  # noqa: E402

PREFIX = "p"


def _zst(path, rows):
    """Write rows as a .zst segment via the zstd CLI."""
    src = path.parent / ("_src_" + path.name + ".txt")
    src.write_text("".join(json.dumps(r) + "\n" for r in rows))
    with open(path, "wb") as fh:
        subprocess.run(["zstd", "-q", "-c", str(src)], stdout=fh, check=True)
    return path


def _jsonl(path, rows, tail=""):
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + tail
    )
    return path


def _book(ts, ticker, bid=5, ask=6):
    return {
        "ts": ts,
        "ticker": ticker,
        "yes_bid": bid,
        "yes_bid_size": 10.0,
        "yes_ask": ask,
        "yes_ask_size": 12.0,
    }


def _run(tmp_path, capsys, *prefixes):
    rc = main(["--dir", str(tmp_path)] + list(prefixes))
    out = capsys.readouterr().out
    return rc, out


def test_clean_chain_passes(tmp_path, capsys):
    # Two tickers sharing one ts is legitimate (multi-market tape).
    _zst(
        tmp_path / (PREFIX + ".jsonl.1.zst"),
        [_book(1000, "T1"), _book(1000, "T2"), _book(1001, "T1")],
    )
    _jsonl(tmp_path / (PREFIX + ".jsonl"), [_book(2000, "T1"), _book(2001, "T2")])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_OK rows=5 segments=2" in out
    assert "span_ms=1001" in out
    assert "max_boundary_gap_ms=999" in out
    assert "SEG p.jsonl.1.zst rows=3 bytes=" in out
    assert "first_ts=1000 last_ts=1001" in out
    assert "SEG p.jsonl rows=2 bytes=" in out
    assert "gap_ms=999" in out


def test_backwards_boundary_fails(tmp_path, capsys):
    _zst(tmp_path / (PREFIX + ".jsonl.1.zst"), [_book(1000, "T1")])
    _jsonl(tmp_path / (PREFIX + ".jsonl"), [_book(500, "T1")])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL boundary_order" in out
    assert "live first_ts=500 < rolled last_ts=1000" in out


def test_an_identical_L1_re_log_is_informational(tmp_path, capsys):
    """An L1 row is re-logged on every APPLIED delta, so a delta that moves a
    deeper level (not L1) produces a byte-identical adjacent row. That is this
    row shape's normal behaviour: 13.2 M such rows on the real tape are
    redundancy, and failing them would bury real defects."""
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [_book(1000, "T1"), _book(1000, "T1")],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "identical_rows=1" in out


def test_a_truncated_rolled_tail_fails_loudly(tmp_path, capsys):
    """The one genuine duplicate/truncation defect the real tape has: a rolled
    segment whose final line is cut mid-token. Only the LIVE writer's tail may
    warn; a rolled segment must fail."""
    # a ROLLED generation (not the live writer), so the cut tail must fail.
    # The bytes are compressed as they are - zstd has no notion of "invalid
    # JSON" - which is exactly how a real roll hands off a cut last line.
    path = tmp_path / (PREFIX + ".jsonl.1.zst")
    src = tmp_path / "cut_source.jsonl"
    src.write_bytes(b'{"ts": 1000, "ticker": "T1", "yes_bid": 1, "yes_ask": 2}\n'
                    b'{"ts": 1001, "ticker": "T1", "yes_bid": 2, "yes_a')
    with open(path, "wb") as fh:
        subprocess.run(["zstd", "-q", "-c", str(src)], stdout=fh, check=True)
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL parse_error" in out


def test_zero_segments_fails(tmp_path, capsys):
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL no_segments" in out
    assert "VERIFY_OK" not in out


def test_truncated_tail_warns_but_passes(tmp_path, capsys):
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [_book(1000, "T1"), _book(1001, "T1")],
        tail='{"ts": 1002, "ticker": "T1", "yes_b',
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_WARN truncated_tail" in out
    assert "VERIFY_OK rows=2 segments=1" in out


def test_ts_decrease_inside_segment_fails(tmp_path, capsys):
    _jsonl(tmp_path / (PREFIX + ".jsonl"), [_book(1000, "T1"), _book(999, "T1")])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL ts_order" in out
    assert "prev_ts=1000 ts=999" in out


def test_a_wholly_empty_book_fails_but_a_one_sided_book_passes(
        tmp_path, capsys):
    """An empty SIDE is a real market state (a one-sided book); only a book
    with neither bid nor ask is a capture defect. The old check failed 1.63 M
    legitimate one-sided rows on the real tape and would have buried the
    defects that matter."""
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [_book(1000, "T1", bid=None), _book(1001, "T1", bid=None, ask=None)],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL book_empty" in out
    assert "yes_bid=None yes_ask=None" in out
    assert out.count("VERIFY_FAIL book_empty") == 1


def test_a_one_sided_book_is_reported_not_failed(tmp_path, capsys):
    _jsonl(tmp_path / (PREFIX + ".jsonl"), [_book(1000, "T1", bid=None)])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "one_sided_rows=1" in out


def test_crossed_or_locked_book_not_flagged(tmp_path, capsys):
    # Kalshi orderbook_delta conflation: best bid >= best ask between flushes
    # is documented venue behaviour, never a capture defect.
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [_book(1000, "T1", bid=90, ask=80), _book(1001, "T1", bid=50, ask=50)],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_FAIL" not in out
    assert "VERIFY_OK rows=2 segments=1" in out


def test_zst_only_chain_and_offpattern_file_ignored(tmp_path, capsys):
    # No live file at all; ordering is proven by ts, not by N. A
    # <prefix>.jsonl.pre_intfix.zst file does not match the roll pattern and
    # must not join the chain even though its ts is out of range.
    _zst(tmp_path / (PREFIX + ".jsonl.2.zst"), [_book(2000, "T1")])
    _zst(tmp_path / (PREFIX + ".jsonl.0.zst"), [_book(3000, "T1")])
    _zst(tmp_path / (PREFIX + ".jsonl.pre_intfix.zst"), [_book(10, "T1")])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_OK rows=2 segments=2" in out
    assert "pre_intfix" not in out
    assert "SEG p.jsonl.2.zst rows=1" in out
    assert "SEG p.jsonl.0.zst rows=1" in out
    assert "gap_ms=1000" in out


def test_same_ms_distinct_book_rows_not_flagged(tmp_path, capsys):
    # Several deltas for one ticker processed inside the same millisecond are
    # distinct snapshots (different sizes), not a double-logged row.
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [
            _book(1000, "T1", bid=50),
            {
                "ts": 1000,
                "ticker": "T1",
                "yes_bid": 50,
                "yes_bid_size": 999.0,
                "yes_ask": 51,
                "yes_ask_size": 12.0,
            },
        ],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_FAIL" not in out
    assert "same_ms_max=2" in out
    assert "NOTE same_ms_max informational" in out


def test_same_ms_max_is_informational_not_a_failure(tmp_path, capsys):
    # Fan-in (many rows per millisecond) is recorded and reported, but it must
    # never turn a clean tape red -- a recorder that collapsed to one row per
    # interval would hide multiplicity, which is why the number is surfaced.
    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [
            _book(1000, "T1", bid=50),
            _book(1000, "T1", bid=51),
            _book(1000, "T1", bid=52),
            _book(1000, "T2", bid=70),
            _book(1000, "T2", bid=71),
            _book(1001, "T1", bid=60),
        ],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_FAIL" not in out
    assert "VERIFY_OK rows=6 segments=1 span_ms=1 max_boundary_gap_ms=0 " in out
    assert "same_ms_max=3" in out


def test_same_ms_max_absent_when_failing(tmp_path, capsys):
    # A failure reports the findings and exits 1 without a VERIFY_OK line, so
    # the informational metric never appears on a red result.
    # two rows in the same millisecond are legitimate (one row per message),
    # so the failure here is the out-of-order timestamp, and the informational
    # metric must not appear on a red result.
    _jsonl(tmp_path / (PREFIX + ".jsonl"),
           [_book(1000, "T1"), _book(999, "T1")])
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL ts_order" in out
    assert "VERIFY_OK" not in out
    assert "same_ms_max=" not in out
    # Trade rows: venue ts jitters DOWN between trades while recv_ts (the
    # recorder's arrival order) is strictly increasing. That is documented
    # Kalshi behaviour, not a capture defect.
    def trade(ts, recv):
        return {"ts": ts, "recv_ts": recv, "ticker": "T1", "price": 50}

    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [trade(2000, 2001), trade(1999, 2002), trade(2005, 2003)],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 0, out
    assert "VERIFY_FAIL" not in out
    assert "VERIFY_OK rows=3 segments=1" in out


def test_recv_order_break_fails(tmp_path, capsys):
    # A decreasing recv_ts IS a capture defect (rows appended out of order).
    def trade(ts, recv):
        return {"ts": ts, "recv_ts": recv, "ticker": "T1", "price": 50}

    _jsonl(
        tmp_path / (PREFIX + ".jsonl"),
        [trade(2000, 2005), trade(2001, 2004)],
    )
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL ts_order" in out
    assert "prev_ts=2005 ts=2004" in out


def test_zst_corrupt_fails(tmp_path, capsys):
    (tmp_path / (PREFIX + ".jsonl.1.zst")).write_bytes(b"not a zstd frame")
    rc, out = _run(tmp_path, capsys, PREFIX)
    assert rc == 1
    assert "VERIFY_FAIL io_error" in out