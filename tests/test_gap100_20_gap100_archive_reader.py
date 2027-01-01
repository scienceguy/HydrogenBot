#!/usr/bin/env python3
"""GAP100-20: tools/archive_reader.py - public symbols and edge behaviour (DRY-only).

Covers max_cache_bytes, ArchiveError, read_manifest, row_fields, select and
cache_name. All tests are pure/mocked: manifests are tmp_path files, no network,
no drive, no zstd. Production source is not modified.

Pinned behaviour (all measured, not assumed):
  * max_cache_bytes: blank/unparseable/non-positive ARCHIVE_CACHE_MAX_BYTES
    falls back to DEFAULT_MAX_CACHE_BYTES (never unbounded); a positive int is
    used verbatim; whitespace around a valid int is accepted by int().
  * ArchiveError subclasses RuntimeError and carries its message.
  * read_manifest: missing file -> []; blank lines, invalid JSON, non-dict
    rows and rows with a falsy "remote" are skipped; valid rows keep order.
  * row_fields parses l2_data/<venue>/<series>/<date>/<kind>_<stem>.zst and
    returns the kind (text before the first "_") plus the full filename minus
    .zst (which still includes the kind prefix); the date is NOT
    calendar-validated; an unparseable remote raises
    ArchiveError (a row without "remote" counts as unparseable).
  * select filters venue/series/kind (string or list/tuple)/since/until in
    manifest order and DEFAULTS venue="kalshi" (pass venue=None to match any);
    remote= is an exact path match and skips path parsing.
    select calls row_fields on EVERY row before applying venue/series/kind
    filters, so one unparseable row raises even when a later filter would
    have excluded it. No match raises ArchiveError.
  * cache_name is "<series>_<date>_<stem>_<zst_sha256[:12]>.zst"; a missing
    digest yields an empty 12-char prefix (trailing underscore) rather than
    raising; different digests never collide.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "archive_reader.py"
_spec = importlib.util.spec_from_file_location(
    "_gap100_20_archive_reader", TOOL_PATH)
ar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ar)  # __name__ != "__main__": no side effects

ENV = "ARCHIVE_CACHE_MAX_BYTES"
DIGEST = "a" * 64


def _row(remote, **extra):
    row = {"remote": remote, "zst_sha256": DIGEST, "sha256": "b" * 64,
           "bytes": 10, "lines": 3, "ts": "2026-12-05T00:00:00Z"}
    row.update(extra)
    return row


# ---------------------------------------------------------------------------
# max_cache_bytes
# ---------------------------------------------------------------------------
def test_max_cache_bytes_default_when_env_unset(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert ar.max_cache_bytes() == ar.DEFAULT_MAX_CACHE_BYTES


def test_max_cache_bytes_env_override(monkeypatch):
    monkeypatch.setenv(ENV, "12345")
    assert ar.max_cache_bytes() == 12345


def test_max_cache_bytes_env_dict_values(monkeypatch):
    # env= takes precedence over os.environ; an empty dict falls back to it.
    monkeypatch.setenv(ENV, "777")
    assert ar.max_cache_bytes({ENV: "4242"}) == 4242
    assert ar.max_cache_bytes({}) == 777
    assert ar.max_cache_bytes({ENV: ""}) == ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ENV: "not-a-number"}) == ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ENV: "0"}) == ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ENV: "-5"}) == ar.DEFAULT_MAX_CACHE_BYTES
    assert ar.max_cache_bytes({ENV: " 999 "}) == 999  # int() tolerates spaces


def test_default_cache_budget_is_two_gib():
    assert ar.DEFAULT_MAX_CACHE_BYTES == 2 * 1024 * 1024 * 1024


# ---------------------------------------------------------------------------
# ArchiveError
# ---------------------------------------------------------------------------
def test_archive_error_is_runtime_error_with_message():
    assert issubclass(ar.ArchiveError, RuntimeError)
    assert str(ar.ArchiveError("boom")) == "boom"


# ---------------------------------------------------------------------------
# read_manifest
# ---------------------------------------------------------------------------
def test_read_manifest_missing_file_returns_empty(tmp_path):
    assert ar.read_manifest(str(tmp_path / "absent.jsonl")) == []


def test_read_manifest_skips_bad_lines_and_rows_without_remote(tmp_path):
    manifest = tmp_path / "manifest.jsonl"
    good1 = _row("l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst")
    good2 = _row("l2_data/kalshi/KXETH15M/2026-12-05/trade_0002.zst")
    manifest.write_text("\n".join([
        json.dumps(good1),
        "",
        "not json at all",
        json.dumps([1, 2, 3]),
        json.dumps({}),
        json.dumps({"remote": ""}),
        json.dumps(good2),
    ]) + "\n")
    rows = ar.read_manifest(str(manifest))
    assert rows == [good1, good2]  # order preserved, 3 bad lines skipped


# ---------------------------------------------------------------------------
# row_fields
# ---------------------------------------------------------------------------
def test_row_fields_parses_typical_name():
    assert ar.row_fields(
        {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"}
    ) == ("kalshi", "KXBTC15M", "2026-12-05", "book", "book_0001")


def test_row_fields_kind_prefix_and_stem_keeps_underscores():
    assert ar.row_fields(
        {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/"
                   "tape_20261205T000000Z_part1.zst"}
    ) == ("kalshi", "KXETH15M", "2026-12-05", "tape",
          "tape_20261205T000000Z_part1")


@pytest.mark.parametrize("remote", [
    "s3://bucket/key.zst",
    "l2_data/kalshi/KXBTC15M/2026-12-05/notazst",
    "l2_data//KXBTC15M/2026-12-05/x.zst",
    "",
])
def test_row_fields_unparseable_remote_raises(remote):
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.row_fields({"remote": remote})


def test_row_fields_missing_remote_key_raises():
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.row_fields({})


def test_row_fields_does_not_validate_calendar_date():
    # The regex only checks \d{4}-\d{2}-\d{2}; 2026-13-99 still parses.
    assert ar.row_fields(
        {"remote": "l2_data/kalshi/KXBTC15M/2026-13-99/book_0001.zst"}
    )[2] == "2026-13-99"


# ---------------------------------------------------------------------------
# select
# ---------------------------------------------------------------------------
def _rows():
    return [
        _row("l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst"),
        _row("l2_data/kalshi/KXBTC15M/2026-12-02/trade_0002.zst"),
        _row("l2_data/kalshi/KXETH15M/2026-12-01/book_0003.zst"),
        _row("l2_data/polyus/KXBTC15M/2026-12-03/book_0004.zst"),
    ]


def test_select_filters_venue_series_kind_and_window():
    rows = _rows()
    got = ar.select(rows, venue="kalshi", series="KXBTC15M", kind="book",
                    since="2026-12-01", until="2026-12-01")
    assert [r["remote"] for r in got] == [
        "l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst"
    ]


def test_select_kind_accepts_list_or_tuple_and_is_or_semantics():
    rows = _rows()
    as_list = ar.select(rows, series="KXBTC15M", kind=["book", "trade"])
    as_tuple = ar.select(rows, series="KXBTC15M", kind=("book", "trade"))
    assert [r["remote"] for r in as_list] == [
        "l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst",
        "l2_data/kalshi/KXBTC15M/2026-12-02/trade_0002.zst",
    ]
    assert as_list == as_tuple


def test_select_empty_kind_list_filters_nothing():
    rows = _rows()
    assert len(ar.select(rows, series="KXBTC15M", kind=[])) == 2


def test_select_inclusive_window_boundaries():
    rows = _rows()
    got = ar.select(rows, series="KXBTC15M", since="2026-12-02", until="2026-12-02")
    assert [r["remote"] for r in got] == [
        "l2_data/kalshi/KXBTC15M/2026-12-02/trade_0002.zst"
    ]


def test_select_returns_manifest_order():
    rows = _rows()
    got = ar.select(rows, series="KXBTC15M")
    assert [r["remote"] for r in got] == [
        "l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst",
        "l2_data/kalshi/KXBTC15M/2026-12-02/trade_0002.zst",
    ]


def test_select_defaults_to_kalshi_venue():
    rows = _rows()
    got = ar.select(rows)
    assert [r["remote"] for r in got] == [
        "l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst",
        "l2_data/kalshi/KXBTC15M/2026-12-02/trade_0002.zst",
        "l2_data/kalshi/KXETH15M/2026-12-01/book_0003.zst",
    ]


def test_select_all_rows_when_no_filters_and_no_venue():
    rows = _rows()
    assert ar.select(rows, venue=None) == rows


def test_select_no_match_raises_archive_error():
    with pytest.raises(ar.ArchiveError, match="no manifest row"):
        ar.select(_rows(), venue="kalshi", series="NOPE15M", kind="book",
                  since="2026-12-01", until="2026-12-31", remote="nope.zst")


def test_select_remote_exact_match_skips_path_parsing():
    # A remote that row_fields cannot parse is still usable with remote=.
    rows = [_row("custom/opaque/path.zst"), _row("l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst")]
    got = ar.select(rows, remote="custom/opaque/path.zst")
    assert [r["remote"] for r in got] == ["custom/opaque/path.zst"]


def test_select_remote_mismatch_raises():
    with pytest.raises(ar.ArchiveError, match="no manifest row"):
        ar.select(_rows(), remote="not/in/the/manifest.zst")


def test_select_parses_every_row_before_filtering_so_bad_remote_raises():
    # row_fields runs before the venue filter, so an unparseable row raises
    # even though the requested series would not have matched it.
    rows = [_row("l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst"),
            _row("not/a/remote/path.zst")]
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.select(rows, venue="kalshi", series="KXETH15M")


# ---------------------------------------------------------------------------
# cache_name
# ---------------------------------------------------------------------------
def test_cache_name_uses_series_date_stem_and_digest_prefix():
    name = ar.cache_name(_row("l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"))
    assert name == "KXBTC15M_2026-12-05_book_0001_" + DIGEST[:12] + ".zst"


def test_cache_name_differs_with_digest_same_path():
    base = "l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"
    older = _row(base, zst_sha256="c" * 64)
    newer = _row(base, zst_sha256="d" * 64)
    assert ar.cache_name(older) != ar.cache_name(newer)
    assert ar.cache_name(older).startswith("KXBTC15M_2026-12-05_book_0001_")


def test_cache_name_missing_digest_uses_empty_prefix():
    name = ar.cache_name({"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_0001.zst"})
    assert name == "KXBTC15M_2026-12-05_book_0001_.zst"


def test_cache_name_propagates_archive_error():
    with pytest.raises(ar.ArchiveError, match="unparseable manifest remote"):
        ar.cache_name({"remote": "not/a/remote/path.zst"})


def test_select_then_cache_name_pipeline_is_unique():
    manifest_rows = [
        _row("l2_data/kalshi/KXBTC15M/2026-12-01/book_0001.zst"),
        _row("l2_data/kalshi/KXBTC15M/2026-12-01/book_0002.zst",
             zst_sha256="e" * 64),
    ]
    selected = ar.select(manifest_rows, series="KXBTC15M", kind="book")
    names = [ar.cache_name(r) for r in selected]
    assert len(names) == len(set(names)) == 2
    assert all(n.endswith(".zst") for n in names)