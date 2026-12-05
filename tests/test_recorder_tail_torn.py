"""A torn tail must be loud when retention freezes the segment."""
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import recorder_retention as R  # noqa: E402


def test_a_torn_last_line_is_detected(tmp_path):
    p = tmp_path / "seg.jsonl"
    p.write_bytes(b'{"ts": 1}\n{"ts": 2}\n{"ts": 3}')
    assert R._ends_with_newline(str(p)) is False


def test_a_clean_file_ends_with_newline(tmp_path):
    p = tmp_path / "seg.jsonl"
    p.write_bytes(b'{"ts": 1}\n{"ts": 2}\n')
    assert R._ends_with_newline(str(p)) is True


def test_an_empty_file_is_not_torn(tmp_path):
    p = tmp_path / "seg.jsonl"
    p.write_bytes(b"")
    assert R._ends_with_newline(str(p)) is True


def test_compress_segment_logs_a_torn_tail_loudly(tmp_path, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    raw = tmp_path / "seg.jsonl"
    raw.write_bytes(b'{"ts": 1}\n{"ts": 2}\n{"ts": 3}')
    lines = []
    ret = R.compress_segment(str(raw), log=lines.append, zstd_bin="zstd")
    assert ret is True   # the compressed copy verifies, the raw is pruned
    assert any("RETENTION_TAIL_TORN" in l for l in lines)
