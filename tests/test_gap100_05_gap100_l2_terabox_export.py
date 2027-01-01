#!/usr/bin/env python3
"""GAP100-05: scripts/l2_terabox_export.py audit (DRY-only, pure/mocked).

DELTA, not a duplicate: tests/test_gap50_11_gap50_l2_terabox_export.py already
pins the basics of all six named symbols (roll generations, perps prefixes,
default-chunk digests, zstd failure -> ExportError, the four remote_path_for
layouts, mutating/content-addressed, manifest statuses). This file therefore
covers only the edges that file does NOT reach, all against the same six
symbols:

  * sha256_and_lines / sha256_file - the `chunk` parameter: chunk sizes from
    1 byte to larger-than-file must all agree with hashlib (the streaming loop
    is the core logic and was only exercised at the default 1 MiB). CRLF counts
    "\n" only, not "\r".
  * sha256_and_lines_zst - decompressed edge streams: empty (0 lines), no
    trailing newline (counts newlines, not rows), and a stream larger than the
    1 MiB read chunk (multi-chunk read loop). A missing zstd binary raises
    FileNotFoundError from Popen, not ExportError - pinned as the current
    error contract (ExportError covers a nonzero exit, not a missing binary).
  * remote_path_for - a missing file raises FileNotFoundError from getmtime,
    not ExportError; uppercase extensions are not segments; the FIRST venue
    path component wins; and the date component is the UTC date of MTIME, not
    ATIME (exact full-path equality with hardcoded dates).
  * segment_series - case sensitivity (uppercase name/ext -> None), the empty
    series result ("" not None) for "l2_"/"perps_" with empty series, and that
    the perps .json markers are SUBSTRING matches, so a non-perps name such as
    "notes_funding_2026.json" classifies as "NOTES" (the module comment claims
    the markers are unique to the perps tree; they are not name-scoped).
  * ExportError - is a RuntimeError, not an OSError, and a missing file's
    FileNotFoundError is not an ExportError.

Pure/mocked fixtures: tmp_path files only, real zstd for the .zst cases, no
network, no keys, no services, no production edits.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import l2_terabox_export as l2e  # noqa: E402

# Fixed mtimes: 2026-12-04T23:30:00Z and 2026-12-09T01:00:00Z (UTC).
MTIME_DEC4 = 1796427000
ATIME_DEC9 = 1796778000
DATE_DEC4 = "2026-12-04"
DATE_DEC9 = "2026-12-09"


def _write(path: Path, data: bytes, *, mtime: float | None = None,
           atime: float | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None or atime is not None:
        os.utime(str(path), (atime if atime is not None else mtime,
                             mtime if mtime is not None else atime))
    return str(path)


def _zst(raw: bytes) -> bytes:
    import zstandard
    return zstandard.ZstdCompressor().compress(raw)


# --- chunk parameter: streaming loop correctness ------------------------------

BINARY = bytes(range(256)) * 40 + b"\n{" + b"x" * 9999 + b"\n"


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 4096, 1 << 20, 1 << 24])
def test_sha256_and_lines_chunk_sizes_agree(tmp_path, chunk):
    f = tmp_path / "data.jsonl"
    f.write_bytes(BINARY)
    h, n = l2e.sha256_and_lines(str(f), chunk=chunk)
    assert h == hashlib.sha256(BINARY).hexdigest()
    assert n == BINARY.count(b"\n")


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 4096, 1 << 20, 1 << 24])
def test_sha256_file_chunk_sizes_agree(tmp_path, chunk):
    f = tmp_path / "data.zst"
    f.write_bytes(BINARY)
    assert l2e.sha256_file(str(f), chunk=chunk) == hashlib.sha256(BINARY).hexdigest()


def test_chunk_larger_than_file(tmp_path):
    f = tmp_path / "small.jsonl"
    f.write_bytes(b'{"a":1}\n{"b":2}\n')
    h, n = l2e.sha256_and_lines(str(f), chunk=1 << 24)
    assert (h, n) == (hashlib.sha256(b'{"a":1}\n{"b":2}\n').hexdigest(), 2)


def test_crlf_counts_lf_only(tmp_path):
    f = tmp_path / "crlf.jsonl"
    f.write_bytes(b'{"a":1}\r\n{"b":2}\r\n')
    h, n = l2e.sha256_and_lines(str(f))
    assert n == 2                      # two "\n", the "\r" is not a line break
    assert h == hashlib.sha256(b'{"a":1}\r\n{"b":2}\r\n').hexdigest()

    lone_cr = tmp_path / "lone_cr.jsonl"
    lone_cr.write_bytes(b"a\rb\rc")
    assert l2e.sha256_and_lines(str(lone_cr))[1] == 0


# --- sha256_and_lines_zst: decompressed edge streams --------------------------

def test_empty_decompressed_stream(tmp_path):
    zst = tmp_path / "empty.zst"
    zst.write_bytes(_zst(b""))
    h, n = l2e.sha256_and_lines_zst(str(zst))
    assert h == hashlib.sha256(b"").hexdigest()
    assert n == 0


def test_no_trailing_newline_counts_newlines_not_rows(tmp_path):
    # The count is newline occurrences, so a final line without "\n" is not
    # counted: 2 lines, 1 newline. Pinned so a future change to "rows" is a
    # visible decision, not a silent count change.
    raw = b'{"a":1}\n{"b":2}'
    zst = tmp_path / "nonl.zst"
    zst.write_bytes(_zst(raw))
    h, n = l2e.sha256_and_lines_zst(str(zst))
    assert h == hashlib.sha256(raw).hexdigest()
    assert n == 1


def test_decompressed_stream_larger_than_read_chunk(tmp_path):
    # Multi-MB decompressed payload crosses the 1 << 20 read loop several times.
    raw = b"".join(b'{"i":%d}\n' % i for i in range(120000))
    assert len(raw) > (1 << 20)
    zst = tmp_path / "big.zst"
    zst.write_bytes(_zst(raw))
    h, n = l2e.sha256_and_lines_zst(str(zst))
    assert h == hashlib.sha256(raw).hexdigest()
    assert n == 120000


def test_missing_zstd_binary_raises_filenotfound(tmp_path):
    """Characterization: a missing zstd binary surfaces as FileNotFoundError from
    Popen, not ExportError. ExportError is documented for a nonzero exit; a
    missing binary is a different failure and is not converted. When that is
    fixed (wrap Popen in ExportError) this test should be flipped."""
    zst = tmp_path / "any.zst"
    zst.write_bytes(b"whatever")
    with pytest.raises(FileNotFoundError):
        l2e.sha256_and_lines_zst(str(zst), zstd="/nonexistent/zstd-binary")


# --- remote_path_for: error types, venue precedence, date source ---------------

def test_missing_file_raises_filenotfound_not_export_error(tmp_path):
    # A valid segment name but no file: the series resolves, then getmtime
    # raises. Callers that catch ExportError only would NOT see this.
    missing = tmp_path / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst"
    with pytest.raises(FileNotFoundError):
        l2e.remote_path_for(str(missing))


@pytest.mark.parametrize("name", [
    "L2_KXBTC15M.JSONL",
    "l2_kxbtc15m.JSONL.1.ZST",
    "BOOK_KXETH15M.JSONL",
])
def test_uppercase_extension_is_not_a_segment(tmp_path, name):
    path = _write(tmp_path / "kalshi_depth" / name, b"x")
    with pytest.raises(l2e.ExportError, match="not an l2 segment"):
        l2e.remote_path_for(path)


def test_first_venue_component_wins(tmp_path):
    # The venue is the FIRST path component in _VENUE_BY_DIR, not a preferred
    # one: a nested mis-placed directory still wins by position.
    a = _write(tmp_path / "poly_us" / "kalshi_depth" / "l2_kxbtc15m.jsonl", b"x",
               mtime=MTIME_DEC4)
    assert l2e.remote_path_for(a).startswith("l2_data/polymarket_us/KXBTC15M/")

    b = _write(tmp_path / "kalshi_depth" / "poly_us" / "l2_kxbtc15m.jsonl", b"x",
               mtime=MTIME_DEC4)
    assert l2e.remote_path_for(b).startswith("l2_data/kalshi/KXBTC15M/")


def test_date_is_mtime_utc_not_atime(tmp_path):
    # Exact full path: date comes from MTIME (2026-12-04), while ATIME is a
    # different day (2026-12-09). Proves mtime, not atime, and UTC formatting.
    path = _write(tmp_path / "kalshi_depth" / "l2_kxbtc15m.jsonl.1.zst", b"zst",
                  mtime=MTIME_DEC4, atime=ATIME_DEC9)
    assert l2e.remote_path_for(path) == (
        "l2_data/kalshi/KXBTC15M/%s/l2_kxbtc15m.jsonl.1.zst" % DATE_DEC4
    )


def test_exact_paths_for_jsonl_and_perps_json(tmp_path):
    jsonl = _write(tmp_path / "poly_us" / "book_kxeth15m.jsonl", b'{"t":"x"}\n',
                   mtime=MTIME_DEC4)
    assert l2e.remote_path_for(jsonl) == (
        "l2_data/polymarket_us/KXETH15M/%s/book_kxeth15m.zst" % DATE_DEC4
    )

    funding = _write(tmp_path / "perps" / "forward"
                     / "kxbtc15m_funding_20261204.json", b'{"t":"x"}\n',
                     mtime=MTIME_DEC4)
    assert l2e.remote_path_for(funding) == (
        "l2_data/kalshi_perps/KXBTC15M/%s/kxbtc15m_funding_20261204.zst"
        % DATE_DEC4
    )


def test_remote_path_uses_mtime_date_of_roll_generation(tmp_path):
    # A roll generation keeps its generation digits in the remote NAME but the
    # DATE still comes from the file's mtime.
    path = _write(tmp_path / "kalshi_depth" / "book_kxeth15m.jsonl.3.zst", b"z",
                  mtime=ATIME_DEC9)
    assert l2e.remote_path_for(path) == (
        "l2_data/kalshi/KXETH15M/%s/book_kxeth15m.jsonl.3.zst" % DATE_DEC9
    )


# --- segment_series: case, empty series, substring markers --------------------

@pytest.mark.parametrize("name", [
    "L2_KXBTC15M.JSONL",
    "BOOK_KXETH15M.JSONL.1.ZST",
    "Perps_KXBTc15M.JSONL",
])
def test_uppercase_names_are_not_segments(name):
    # Prefixes/extensions are matched case-sensitively; an uppercased name is
    # not a segment (None), so it would not be shipped.
    assert l2e.segment_series(name) is None


@pytest.mark.parametrize("name", ["l2_.jsonl", "perps_.jsonl"])
def test_empty_series_is_empty_string_not_none(name):
    # "" is falsy but not None: a caller testing `is None` would treat it as a
    # valid series and build a remote path with an empty series component.
    assert l2e.segment_series(name) == ""


def test_json_markers_are_substring_matches_not_name_scoped():
    # The perps .json markers are matched anywhere in the name, not restricted
    # to the perps tree the comment describes. Current behavior, pinned: a
    # non-perps name containing a marker classifies as that prefix.
    assert l2e.segment_series("notes_funding_2026.json") == "NOTES"
    assert l2e.segment_series("my_hourly_data.json") == "MY"
    # the marker split also keeps any preceding prefix in the series
    assert l2e.segment_series("perps_notes_funding_2026.json") == "PERPS_NOTES"


# --- ExportError contract -----------------------------------------------------

def test_export_error_is_runtime_error_not_oserror():
    assert issubclass(l2e.ExportError, RuntimeError)
    assert not issubclass(l2e.ExportError, OSError)
    err = l2e.ExportError("boom")
    assert str(err) == "boom"
    assert err.args == ("boom",)
    # a missing file raises FileNotFoundError (an OSError), which is NOT an
    # ExportError: the two failure classes must not be confusable
    assert not issubclass(FileNotFoundError, l2e.ExportError)