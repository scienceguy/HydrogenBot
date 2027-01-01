"""GAP101-19: tools/archive_reader.py - extended audit of edge behaviour (DRY-only).

Focused on the six named symbols (max_cache_bytes, ArchiveError, read_manifest,
row_fields, select, cache_name) plus fetch_segment's download/cache paths,
targeting boundaries the base suites (GAP53-06, GAP100-20) do not pin:
  * max_cache_bytes: whitespace-only / leading +/- / leading zeros / huge values
    / a dict argument overriding the process env.
  * ArchiveError: select's message carries every filter; cache_name's message
    names the offending remote.
  * read_manifest: Path argument, CRLF + padded lines, null/list/str JSON lines,
    falsy remote "", all-invalid file -> [], duplicate rows kept.
  * row_fields: stem with dots, series with dashes, uppercase .ZST rejected,
    leading "./" rejected, non-dict row raises AttributeError (not ArchiveError).
  * select: venue="" and series="" disable that filter (falsy), since="" and
    until="" are no bounds, remote="" is an exact match that matches nothing,
    since > until raises, duplicate rows are kept, kind="" is a filter that
    matches nothing.
  * cache_name: 12-char digest unchanged, uppercase digest preserved, series
    case preserved, non-string digest raises TypeError.
  * fetch_segment: force=True re-downloads a warm cache, a corrupted cache
    raises instead of silently re-fetching, and chunked downloads are
    accumulated and verified before the file is moved into the cache.

Pure/mocked fixtures: tmp_path manifests and cache dirs, MagicMock drives,
_zstd decompressor patched where the real binary is not needed. No network,
no keys, no services, no production edits. ASCII only.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "archive_reader.py"
_spec = importlib.util.spec_from_file_location("_gap101_19_archive_reader", TOOL_PATH)
ar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ar)  # __name__ != "__main__": no side effects

ENV = "ARCHIVE_CACHE_MAX_BYTES"
DIGEST = "a" * 64
RAW_SHA = "b" * 64


def _row(remote, **extra):
    row = {"remote": remote, "zst_sha256": DIGEST, "sha256": RAW_SHA,
           "bytes": 10, "lines": 3, "ts": "2026-12-05T00:00:00Z"}
    row.update(extra)
    return row


def _rows(*remotes, **extra):
    return [_row(r, **extra) for r in remotes]


BOOK = "l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"
BOOK2 = "l2_data/kalshi/KXBTC15M/2026-12-05/book_0002.zst"
TRADE = "l2_data/kalshi/KXBTC15M/2026-12-05/trade_0001.zst"


# ---------------------------------------------------------------------------
# max_cache_bytes
# ---------------------------------------------------------------------------

def test_max_cache_bytes_whitespace_only_falls_back(monkeypatch):
    monkeypatch.setenv(ENV, "   ")
    assert ar.max_cache_bytes() == ar.DEFAULT_MAX_CACHE_BYTES


def test_max_cache_bytes_huge_value_not_clamped(monkeypatch):
    # no upper clamp: a large budget is honoured verbatim
    monkeypatch.setenv(ENV, "999999999999")
    assert ar.max_cache_bytes() == 999999999999


def test_max_cache_bytes_sign_and_leading_zeros(monkeypatch):
    monkeypatch.setenv(ENV, "+42")
    assert ar.max_cache_bytes() == 42
    monkeypatch.setenv(ENV, "007")
    assert ar.max_cache_bytes() == 7


def test_max_cache_bytes_dict_arg_wins_over_process_env(monkeypatch):
    monkeypatch.setenv(ENV, "5")
    assert ar.max_cache_bytes({ENV: "9"}) == 9
    # a falsy mapping falls back to os.environ, not to the default
    assert ar.max_cache_bytes({}) == 5


# ---------------------------------------------------------------------------
# ArchiveError messages
# ---------------------------------------------------------------------------

def test_select_error_message_carries_every_filter():
    with pytest.raises(ar.ArchiveError) as exc:
        ar.select([_row(BOOK)], venue="kalshi", series="KXETH15M", kind="book",
                  since="2026-12-01", until="2026-12-02")
    msg = str(exc.value)
    assert "venue=kalshi" in msg
    assert "series=KXETH15M" in msg
    assert "kind=book" in msg
    assert "since=2026-12-01" in msg
    assert "until=2026-12-02" in msg


def test_cache_name_error_message_names_the_offending_remote():
    bad = "not/a/remote/path.zst"
    with pytest.raises(ar.ArchiveError) as exc:
        ar.cache_name(_row(bad))
    assert bad in str(exc.value)


# ---------------------------------------------------------------------------
# read_manifest
# ---------------------------------------------------------------------------

def test_read_manifest_accepts_path_object(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text(json.dumps(_row(BOOK)) + "\n")
    rows = ar.read_manifest(p)
    assert len(rows) == 1 and rows[0]["remote"] == BOOK


def test_read_manifest_crlf_and_padded_lines(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text("  %s  \r\n\r\n%s\r\n" % (json.dumps(_row(BOOK)),
                                          json.dumps(_row(BOOK2))))
    rows = ar.read_manifest(str(p))
    assert [r["remote"] for r in rows] == [BOOK, BOOK2]


def test_read_manifest_skips_null_list_and_scalar_lines(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text("\n".join(["null", "[1,2,3]", '"a string"', "42",
                           json.dumps(_row(BOOK)), ""]) + "\n")
    rows = ar.read_manifest(str(p))
    assert [r["remote"] for r in rows] == [BOOK]


def test_read_manifest_skips_falsy_remote_string(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text(json.dumps({"remote": "", "zst_sha256": DIGEST}) + "\n"
                 + json.dumps(_row(BOOK)) + "\n")
    rows = ar.read_manifest(str(p))
    assert [r["remote"] for r in rows] == [BOOK]


def test_read_manifest_only_invalid_lines_returns_empty(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text("not json\n{'quoted': true}\n[]\n")
    assert ar.read_manifest(str(p)) == []


def test_read_manifest_keeps_duplicate_rows(tmp_path):
    p = tmp_path / "manifest.jsonl"
    p.write_text(json.dumps(_row(BOOK)) + "\n" + json.dumps(_row(BOOK)) + "\n")
    rows = ar.read_manifest(str(p))
    assert len(rows) == 2
    assert rows[0] == rows[1]


# ---------------------------------------------------------------------------
# row_fields
# ---------------------------------------------------------------------------

def test_row_fields_stem_with_dots_and_underscores():
    venue, series, date, kind, stem = ar.row_fields(
        _row("l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst"))
    assert (venue, series, date, kind) == ("kalshi", "KXBTC15M", "2026-12-05", "book")
    # stem is the full filename minus .zst, so it still carries the kind
    # prefix - the same value cache_name embeds (see GAP100-20)
    assert stem == "book_1.2_part_1"


def test_row_fields_series_with_dashes_and_dots():
    _venue, series, _date, kind, stem = ar.row_fields(
        _row("l2_data/kalshi/KX-BTC-15M/2026-12-05/tape_0002.zst"))
    assert series == "KX-BTC-15M"
    assert (kind, stem) == ("tape", "tape_0002")  # stem keeps the prefix


def test_row_fields_uppercase_extension_rejected():
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.row_fields(_row("l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.ZST"))


def test_row_fields_leading_dot_slash_rejected():
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.row_fields(_row("./l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"))


def test_row_fields_non_dict_row_raises_attribute_error():
    # row_fields expects a manifest row dict; a non-dict is not an ArchiveError
    with pytest.raises(AttributeError):
        ar.row_fields([])


# ---------------------------------------------------------------------------
# select
# ---------------------------------------------------------------------------

def test_select_venue_empty_string_disables_venue_filter():
    rows = _rows(BOOK, "l2_data/coinbase/KXBTC15M/2026-12-05/book_0001.zst")
    out = ar.select(rows, venue="")
    assert len(out) == 2  # "" is falsy: no venue filter


def test_select_series_empty_string_disables_series_filter():
    rows = _rows(BOOK, "l2_data/kalshi/KXETH15M/2026-12-05/book_0001.zst")
    out = ar.select(rows, series="")
    assert len(out) == 2


def test_select_empty_since_until_are_no_bounds():
    rows = _rows(BOOK, "l2_data/kalshi/KXBTC15M/2026-11-01/book_0001.zst")
    out = ar.select(rows, since="", until="")
    assert len(out) == 2


def test_select_remote_empty_string_is_an_exact_match_not_no_filter():
    # remote="" is not None, so it is compared literally and matches nothing
    with pytest.raises(ar.ArchiveError, match="no manifest row"):
        ar.select(_rows(BOOK), remote="")


def test_select_since_after_until_raises():
    with pytest.raises(ar.ArchiveError, match="no manifest row"):
        ar.select(_rows(BOOK), since="2026-12-10", until="2026-12-01")


def test_select_keeps_duplicate_rows():
    rows = _rows(BOOK, BOOK)
    out = ar.select(rows, series="KXBTC15M", kind="book")
    assert len(out) == 2
    assert out[0] == out[1]


def test_select_kind_empty_string_is_a_filter_matching_nothing():
    with pytest.raises(ar.ArchiveError, match="no manifest row"):
        ar.select(_rows(BOOK), kind="")


# ---------------------------------------------------------------------------
# cache_name
# ---------------------------------------------------------------------------

def test_cache_name_digest_exactly_twelve_chars_unchanged():
    name = ar.cache_name(_row(BOOK, zst_sha256="deadbeef123"))
    assert name == "KXBTC15M_2026-12-05_book_0001_deadbeef123.zst"


def test_cache_name_uppercase_digest_preserved():
    name = ar.cache_name(_row(BOOK, zst_sha256="ABCDEF" + "0" * 58))
    assert "ABCDEF000000" in name
    assert name == "KXBTC15M_2026-12-05_book_0001_ABCDEF000000.zst"


def test_cache_name_series_case_preserved():
    name = ar.cache_name(_row("l2_data/kalshi/KXbtc15M/2026-12-05/book_0001.zst"))
    assert name.startswith("KXbtc15M_2026-12-05_book_0001_")


def test_cache_name_non_string_digest_raises_type_error():
    with pytest.raises(TypeError):
        ar.cache_name(_row(BOOK, zst_sha256=12345))


# ---------------------------------------------------------------------------
# fetch_segment: force, corrupted cache, chunked download
# ---------------------------------------------------------------------------

def _row_matching(content: bytes):
    return _row(BOOK, zst_sha256=__import__("hashlib").sha256(content).hexdigest(),
                sha256="b" * 64, bytes=len(content), lines=1)


def test_fetch_segment_force_refetches_a_warm_cache(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    content = b"good-bytes"
    row = _row_matching(content)
    dest = root / ar.cache_name(row)
    dest.write_bytes(content)
    drive = MagicMock()
    drive.download_bytes.return_value = [content]
    with patch.object(ar, "_decompress_proofs", return_value=(1, "b" * 64)):
        path, got = ar.fetch_segment(row, cache_root=str(root), drive=drive,
                                    force=True)
    assert drive.download_bytes.call_count == 1
    assert path == str(dest)
    assert got["source"] == "drive"


def test_fetch_segment_corrupted_cache_raises_without_refetch(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    content = b"good-bytes"
    row = _row_matching(content)
    (root / ar.cache_name(row)).write_bytes(b"corrupted")
    drive = MagicMock()
    # raw-sha and lines proofs are forced to the row so the mismatch is the
    # cached file's own zst sha/byte count: it must NOT silently re-fetch
    with patch.object(ar, "_decompress_proofs", return_value=(1, "b" * 64)):
        with pytest.raises(ar.ArchiveError):
            ar.fetch_segment(row, cache_root=str(root), drive=drive)
    assert drive.download_bytes.call_count == 0


def test_fetch_segment_chunked_download_accumulated_and_verified(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    content = b"chunk-" * 100
    row = _row_matching(content)
    drive = MagicMock()
    drive.download_bytes.return_value = [content[:5], content[5:40], content[40:]]
    with patch.object(ar, "_decompress_proofs", return_value=(1, "b" * 64)):
        path, got = ar.fetch_segment(row, cache_root=str(root), drive=drive)
    assert Path(path).read_bytes() == content
    assert got["source"] == "drive"
    assert not os.path.exists(path + ".part")



if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
