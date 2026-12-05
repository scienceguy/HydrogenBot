"""A tape that ends mid-row must be repaired before the next append.

Measured on this host: book_kxbtc15m.jsonl.0.zst ends mid-JSON, because the
raw file it was compressed from ended without a newline. Without the repair the
first row written after a restart glues onto that partial row and both are lost.
"""
import json
import subprocess

import recorder_retention


def test_a_missing_newline_is_repaired_and_loud(tmp_path):
    records = []
    path = tmp_path / "book_x.jsonl"
    path.write_bytes(b'{"ts": 1, "ticker": "T"}\n{"ts": 2, "ticker": "T", "yes_b')
    assert recorder_retention.ensure_line_terminated(str(path),
                                                    log=records.append) is True
    rows = path.read_bytes().split(b"\n")
    assert rows[-1] == b"" and rows[-2] == b'{"ts": 2, "ticker": "T", "yes_b'
    assert len(rows) == 3  # row1, the partial row, "" - never glued
    assert any("TRUNCATED_TAIL_REPAIRED" in r for r in records)


def test_a_clean_file_is_left_alone(tmp_path):
    records = []
    path = tmp_path / "book_x.jsonl"
    path.write_bytes(b'{"ts": 1, "ticker": "T"}\n')
    before = path.read_bytes()
    assert recorder_retention.ensure_line_terminated(str(path),
                                                    log=records.append) is False
    assert path.read_bytes() == before
    assert not any("TRUNCATED_TAIL" in r for r in records)


def test_an_absent_file_is_left_alone(tmp_path):
    assert recorder_retention.ensure_line_terminated(
        str(tmp_path / "nope.jsonl")) is False


def test_the_appended_row_survives_the_repair(tmp_path):
    """The point of the repair: the NEXT row is a parseable line, not a merge."""
    path = tmp_path / "book_x.jsonl"
    path.write_bytes(b'{"ts": 1, "ticker": "T"}\n{"ts": 2, "ticker": "T", "yes_b')
    recorder_retention.ensure_line_terminated(str(path))
    with open(path, "ab") as fh:
        fh.write(b'{"ts": 3, "ticker": "T"}\n')
    lines = [ln for ln in path.read_text().splitlines() if ln]
    assert len(lines) == 3
    assert json.loads(lines[0])["ts"] == 1
    assert json.loads(lines[2])["ts"] == 3   # the new row parses
    with __import__("pytest").raises(json.JSONDecodeError):
        json.loads(lines[1])                  # the partial row stays loud
