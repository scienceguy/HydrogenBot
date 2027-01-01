#!/usr/bin/env python3
"""GAP102-14 DRY-only extended audit: tests/test_gap102_14_gap102_archive_reader.py

Tests for tools/archive_reader.py: verify public symbols and edge behavior.

Target scope: tools/archive_reader.py
Locked path: tests/test_gap102_14_gap102_archive_reader.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

import tools.archive_reader as ar


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def sample_manifest_row():
    """Sample manifest row for testing."""
    return {
        "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst",
        "zst_sha256": "abc123" * 8 + "ab",
        "sha256": "def456" * 8 + "de",
        "bytes": 1000000,
        "lines": 50000,
        "ts": 1704067200
    }


@pytest.fixture
def sample_manifest(tmp_path):
    """Create a sample manifest file."""
    manifest_path = tmp_path / "manifest.jsonl"
    rows = [
        {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst",
            "zst_sha256": "a" * 64,
            "sha256": "b" * 64,
            "bytes": 1000000,
            "lines": 50000
        },
        {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/trade_1.2_part_1.zst",
            "zst_sha256": "c" * 64,
            "sha256": "d" * 64,
            "bytes": 500000,
            "lines": 10000
        }
    ]
    with open(manifest_path, "w") as f:
        for row in rows:
            f.write(row | {"zst_sha256": row["zst_sha256"][:64]}).__add__("\n").__add__(row | {"sha256": row["sha256"][:64]}).__add__("\n").__add__(json.dumps(row)).__add__("\n")
    return manifest_path


# ============================================================================
# imports
# ============================================================================

import json


# ============================================================================
# max_cache_bytes tests
# ============================================================================

class TestMaxCacheBytes:
    """Tests for max_cache_bytes()."""

    def test_returns_default_when_env_not_set(self):
        """Returns DEFAULT_MAX_CACHE_BYTES when env var not set."""
        result = ar.max_cache_bytes(env={})
        assert result == ar.DEFAULT_MAX_CACHE_BYTES

    def test_returns_default_when_env_is_empty(self):
        """Returns DEFAULT_MAX_CACHE_BYTES when env var is empty."""
        result = ar.max_cache_bytes(env={ar.CACHE_BUDGET_ENV: ""})
        assert result == ar.DEFAULT_MAX_CACHE_BYTES

    def test_parses_valid_integer(self):
        """Returns parsed integer when valid."""
        result = ar.max_cache_bytes(env={ar.CACHE_BUDGET_ENV: "1073741824"})  # 1 GB
        assert result == 1073741824

    def test_returns_default_on_invalid_value(self):
        """Returns DEFAULT_MAX_CACHE_BYTES on invalid value."""
        result = ar.max_cache_bytes(env={ar.CACHE_BUDGET_ENV: "invalid"})
        assert result == ar.DEFAULT_MAX_CACHE_BYTES

    def test_returns_default_on_negative_value(self):
        """Returns DEFAULT_MAX_CACHE_BYTES on negative value."""
        result = ar.max_cache_bytes(env={ar.CACHE_BUDGET_ENV: "-1000"})
        assert result == ar.DEFAULT_MAX_CACHE_BYTES

    def test_uses_env_instance(self):
        """Uses provided env dict, not os.environ."""
        # Save original
        orig = os.environ.get(ar.CACHE_BUDGET_ENV)
        try:
            os.environ[ar.CACHE_BUDGET_ENV] = "999999"
            # Should use the provided env, not os.environ
            result = ar.max_cache_bytes(env={"ARCHIVE_CACHE_MAX_BYTES": "1073741824"})
            assert result == 1073741824
        finally:
            if orig is None:
                os.environ.pop(ar.CACHE_BUDGET_ENV, None)
            else:
                os.environ[ar.CACHE_BUDGET_ENV] = orig


# ============================================================================
# ArchiveError tests
# ============================================================================

class TestArchiveError:
    """Tests for ArchiveError exception class."""

    def test_is_runtime_error_subclass(self):
        """ArchiveError is a RuntimeError subclass."""
        assert issubclass(ar.ArchiveError, RuntimeError)

    def test_can_be_raised(self):
        """ArchiveError can be raised and caught."""
        with pytest.raises(ar.ArchiveError):
            raise ar.ArchiveError("test error")

    def test_preserves_message(self):
        """ArchiveError preserves error message."""
        try:
            raise ar.ArchiveError("test error message")
        except ar.ArchiveError as e:
            assert str(e) == "test error message"


# ============================================================================
# read_manifest tests
# ============================================================================

class TestReadManifest:
    """Tests for read_manifest()."""

    def test_returns_empty_list_for_missing_file(self, tmp_path):
        """Returns [] when manifest file doesn't exist."""
        result = ar.read_manifest(str(tmp_path / "nonexistent.jsonl"))
        assert result == []

    def test_returns_empty_list_for_empty_file(self, tmp_path):
        """Returns [] when manifest file is empty."""
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text("")
        result = ar.read_manifest(str(manifest))
        assert result == []

    def test_returns_rows_from_valid_file(self, tmp_path):
        """Returns list of rows from valid manifest."""
        manifest = tmp_path / "manifest.jsonl"
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst", "zst_sha256": "a" * 64, "bytes": 1000, "lines": 50},
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/trade_1.zst", "zst_sha256": "b" * 64, "bytes": 500, "lines": 10}
        ]
        manifest.write_text("\n".join(json.dumps(r) for r in rows))
        
        result = ar.read_manifest(str(manifest))
        assert len(result) == 2
        assert all(isinstance(r, dict) for r in result)

    def test_filters_to_only_dicts_with_remote(self, tmp_path):
        """Only includes rows with 'remote' key."""
        manifest = tmp_path / "manifest.jsonl"
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst", "bytes": 1000},
            {"no_remote": "data", "bytes": 500},  # no remote key
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/trade_1.zst", "bytes": 2000}
        ]
        manifest.write_text("\n".join(json.dumps(r) for r in rows))
        
        result = ar.read_manifest(str(manifest))
        assert len(result) == 2

    def test_skips_malformed_lines(self, tmp_path):
        """Skips malformed JSON lines."""
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(
            '{"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst", "bytes": 1000}\n'
            'not valid json\n'
            '{"remote": "l2_data/kalshi/KXETH15M/2026-12-05/trade_1.zst", "bytes": 2000}\n'
        )
        
        result = ar.read_manifest(str(manifest))
        assert len(result) == 2

    def test_skips_blank_lines(self, tmp_path):
        """Skips blank lines."""
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(
            '{"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst", "bytes": 1000}\n'
            '\n'
            '\n'
            '{"remote": "l2_data/kalshi/KXETH15M/2026-12-05/trade_1.zst", "bytes": 2000}\n'
        )
        
        result = ar.read_manifest(str(manifest))
        assert len(result) == 2


# ============================================================================
# row_fields tests
# ============================================================================

class TestRowFields:
    """Tests for row_fields()."""

    def test_parses_valid_path(self):
        """Parses a valid manifest path."""
        row = {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst"}
        result = ar.row_fields(row)
        assert result == ("kalshi", "KXBTC15M", "2026-12-05", "book", "book_1.2_part_1")

    def test_parses_trade_kind(self):
        """Parses trade kind paths."""
        row = {"remote": "l2_data/kalshi/KXETH15M/2026-12-06/trade_1.0.zst"}
        result = ar.row_fields(row)
        assert result == ("kalshi", "KXETH15M", "2026-12-06", "trade", "trade_1.0")

    def test_parses_tape_kind(self):
        """Parses tape kind paths."""
        row = {"remote": "l2_data/polymarket_us/BTCUSDT/2026-12-07/tape_1.1.zst"}
        result = ar.row_fields(row)
        assert result == ("polymarket_us", "BTCUSDT", "2026-12-07", "tape", "tape_1.1")

    def test_parses_l2_kind(self):
        """Parses l2 kind paths."""
        row = {"remote": "l2_data/kalshi/KXBTC15M/2026-12-08/l2_1.0.zst"}
        result = ar.row_fields(row)
        assert result == ("kalshi", "KXBTC15M", "2026-12-08", "l2", "l2_1.0")

    def test_raises_on_unparseable_remote(self):
        """Raises ArchiveError for unparseable remote."""
        row = {"remote": "invalid_path.jsonl"}
        with pytest.raises(ar.ArchiveError):
            ar.row_fields(row)

    def test_raises_on_missing_remote(self):
        """Raises ArchiveError when remote is missing."""
        row = {"bytes": 1000}
        with pytest.raises(ar.ArchiveError):
            ar.row_fields(row)

    def test_raises_on_none_remote(self):
        """Raises ArchiveError when remote is None."""
        row = {"remote": None}
        with pytest.raises(ar.ArchiveError):
            ar.row_fields(row)

    def test_handles_complex_stem(self):
        """Handles complex segment names - stem is full name without .zst."""
        row = {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst"}
        result = ar.row_fields(row)
        assert result[4] == "book_1.2_part_1"  # stem is full name minus .zst


# ============================================================================
# select tests
# ============================================================================

class TestSelect:
    """Tests for select()."""

    def test_returns_all_when_no_filters(self):
        """Returns all rows when no filters provided."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/book_1.zst"}
        ]
        result = ar.select(rows)
        assert len(result) == 2

    def test_filters_by_venue(self):
        """Filters by venue."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/polymarket_us/BTCUSDT/2026-12-05/book_1.zst"}
        ]
        result = ar.select(rows, venue="kalshi")
        assert len(result) == 1
        assert "KXBTC15M" in result[0]["remote"]

    def test_filters_by_series(self):
        """Filters by series."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/book_1.zst"}
        ]
        result = ar.select(rows, series="KXBTC15M")
        assert len(result) == 1

    def test_filters_by_kind_string(self):
        """Filters by kind as string."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/trade_1.zst"}
        ]
        result = ar.select(rows, kind="book")
        assert len(result) == 1
        assert "book" in result[0]["remote"]

    def test_filters_by_kind_list(self):
        """Filters by kind as list."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/trade_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/tape_1.zst"}
        ]
        result = ar.select(rows, kind=["book", "trade"])
        assert len(result) == 2

    def test_filters_by_since(self):
        """Filters by since date."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-04/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-06/book_1.zst"}
        ]
        result = ar.select(rows, since="2026-12-05")
        assert len(result) == 2

    def test_filters_by_until(self):
        """Filters by until date."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-06/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-07/book_1.zst"}
        ]
        result = ar.select(rows, until="2026-12-06")
        assert len(result) == 2

    def test_filters_by_remote_exact(self):
        """Filters by exact remote path."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_2.zst"}
        ]
        result = ar.select(rows, remote="l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst")
        assert len(result) == 1

    def test_raises_on_no_matches(self):
        """Raises ArchiveError when nothing matches."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"}
        ]
        with pytest.raises(ar.ArchiveError):
            ar.select(rows, series="UNKNOWN")

    def test_combines_filters(self):
        """Combines multiple filters."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-06/book_1.zst"},
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/trade_1.zst"}
        ]
        result = ar.select(rows, venue="kalshi", series="KXBTC15M", since="2026-12-05", until="2026-12-06", kind="book")
        assert len(result) == 2


# ============================================================================
# cache_name tests
# ============================================================================

class TestCacheName:
    """Tests for cache_name()."""

    def test_generates_valid_cache_name(self):
        """Generates a valid cache filename."""
        row = {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.2_part_1.zst",
            "zst_sha256": "a" * 64
        }
        result = ar.cache_name(row)
        assert "KXBTC15M" in result
        assert "2026-12-05" in result
        assert "book" in result
        assert result.endswith(".zst")

    def test_includes_sha256_prefix(self):
        """Includes first 12 chars of zst_sha256."""
        row = {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst",
            "zst_sha256": "abcdef1234567890" + "x" * 47
        }
        result = ar.cache_name(row)
        assert "abcdef123456" in result

    def test_handles_missing_sha256(self):
        """Handles missing zst_sha256 - uses empty string prefix."""
        row = {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"
        }
        result = ar.cache_name(row)
        # When sha256 missing, prefix is empty string, result ends with .zst
        assert result == "KXBTC15M_2026-12-05_book_1_.zst"

    def test_handles_none_sha256(self):
        """Handles None zst_sha256 - uses empty string prefix."""
        row = {
            "remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst",
            "zst_sha256": None
        }
        result = ar.cache_name(row)
        # (None or "")[:12] = "" so prefix is empty
        assert result == "KXBTC15M_2026-12-05_book_1_.zst"


# ============================================================================
# Module constants verification
# ============================================================================

def test_module_constants_defined():
    """Verify module has expected constants."""
    assert hasattr(ar, "MANIFEST")
    assert hasattr(ar, "CACHE_ROOT")
    assert hasattr(ar, "DEFAULT_MAX_SEGMENTS")
    assert hasattr(ar, "DEFAULT_MAX_CACHE_BYTES")
    assert hasattr(ar, "CACHE_BUDGET_ENV")
    assert hasattr(ar, "_ROW_PATH_RE")


def test_default_constants():
    """Verify default constant values."""
    assert ar.DEFAULT_MAX_SEGMENTS == 8
    assert ar.DEFAULT_MAX_CACHE_BYTES == 2 * 1024 * 1024 * 1024  # 2 GB
    assert ar.CACHE_BUDGET_ENV == "ARCHIVE_CACHE_MAX_BYTES"


# ============================================================================
# Edge cases
# ============================================================================

class TestEdgeCases:
    """Edge case tests."""

    def test_row_fields_with_special_chars_in_series(self):
        """Handles series with special characters."""
        row = {"remote": "l2_data/kalshi/KXBTC-15M/2026-12-05/book_1.zst"}
        result = ar.row_fields(row)
        assert result[1] == "KXBTC-15M"

    def test_read_manifest_with_whitespace_only_lines(self, tmp_path):
        """Skips whitespace-only lines."""
        manifest = tmp_path / "manifest.jsonl"
        manifest.write_text(
            '{"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst", "bytes": 1000}\n'
            '   \n'
            '\t\n'
            '\n'
            '{"remote": "l2_data/kalshi/KXETH15M/2026-12-05/trade_1.zst", "bytes": 2000}\n'
        )
        
        result = ar.read_manifest(str(manifest))
        assert len(result) == 2

    def test_select_with_all_filters_none(self):
        """Handles all filters being None."""
        rows = [
            {"remote": "l2_data/kalshi/KXBTC15M/2026-12-05/book_1.zst"},
            {"remote": "l2_data/kalshi/KXETH15M/2026-12-05/book_1.zst"}
        ]
        result = ar.select(rows, venue=None, series=None, kind=None, since=None, until=None, remote=None)
        assert len(result) == 2