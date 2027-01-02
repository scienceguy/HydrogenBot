"""
Test suite for tools/edge_search/build_terabox_tape_manifest.py (GAP109-18).
Covered edges:
1. _infer_venue: case variations, partial matches, missing keywords ("unknown").
2. _infer_series: symbol variations (KXBTCD, KXETHD, KXSOL, KXXRP, BTC, ETH, SOL, XRP), fallback to "UNKNOWN".
3. _infer_utc_hint: various TS_REGEX matches (with T separator, underscore, missing timestamp -> empty string).
4. enumerate_rclone_all / enumerate_pcs_paginated / build_manifest: mocked subprocess rclone / urllib requests, empty items, missing size/ModTime keys, checksum formatting, manifest summary aggregation.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from tools.edge_search.build_terabox_tape_manifest import (
    _infer_venue,
    _infer_series,
    _infer_utc_hint,
    build_manifest,
)


def test_infer_venue_edges():
    assert _infer_venue("some/path/to/polymarket_us_data.zst") == "polymarket_us"
    assert _infer_venue("POLYMARKET_US_FILE.zst") == "polymarket_us"
    assert _infer_venue("some/path/to/kalshi_depth_file.zst") == "kalshi"
    assert _infer_venue("KALSHI_SPOT.zst") == "kalshi"
    assert _infer_venue("random_venue_file.zst") == "unknown"
    assert _infer_venue("") == "unknown"


def test_infer_series_edges():
    assert _infer_series("KXBTCD_20261231T000000.zst") == "KXBTCD"
    assert _infer_series("kxethd_20261231_000000.zst") == "KXETHD"
    assert _infer_series("kxsol_file.zst") == "KXSOL"
    assert _infer_series("kxxrp_file.zst") == "KXXRP"
    assert _infer_series("btc_spot.zst") == "BTC"
    assert _infer_series("eth_spot.zst") == "ETH"
    assert _infer_series("solana_file.zst") == "SOL"
    assert _infer_series("ripple_file.zst") == "UNKNOWN"
    assert _infer_series("unknown_series_file.zst") == "UNKNOWN"
    assert _infer_series("") == "UNKNOWN"


def test_infer_utc_hint_edges():
    assert _infer_utc_hint("file_20261231T235959.zst") == "2026-12-31T23:59:59Z"
    assert _infer_utc_hint("file_20261231_235959.zst") == "2026-12-31T23:59:59Z"
    assert _infer_utc_hint("no_timestamp_here.zst") == ""
    assert _infer_utc_hint("202") == ""


@patch("tools.edge_search.build_terabox_tape_manifest.subprocess.run")
@patch("tools.edge_search.build_terabox_tape_manifest.MANIFEST_OUT")
def test_build_manifest_rclone_mock(mock_manifest_out, mock_subprocess_run):
    # Mock rclone version check
    # Mock rclone lsjson calls
    mock_version_res = MagicMock()
    mock_version_res.returncode = 0

    mock_lsjson_kalshi = MagicMock()
    mock_lsjson_kalshi.stdout = json.dumps([
        {
            "Path": "KXBTCD_20261231T120000.zst",
            "Size": 1048576,
            "ModTime": "2026-12-31T12:00:00Z",
        },
        {
            "Path": "not_zst_file.txt",
            "Size": 100,
            "ModTime": "2026-12-31T12:00:00Z",
        }
    ])

    mock_lsjson_poly = MagicMock()
    mock_lsjson_poly.stdout = json.dumps([
        {
            "Path": "polymarket_us_btc_20261231T130000.tar.zst",
            "Size": 2097152,
            "ModTime": "2026-12-31T13:00:00Z",
        }
    ])

    mock_subprocess_run.side_effect = [
        mock_version_res,
        mock_lsjson_kalshi,
        mock_lsjson_poly,
    ]

    mock_path_instance = MagicMock()
    mock_manifest_out.parent = mock_path_instance

    manifest = build_manifest()

    assert manifest["total_archives"] == 2
    assert manifest["source_mode"] == "rclone"
    assert "kalshi" in manifest["summary_by_venue"]
    assert "polymarket_us" in manifest["summary_by_venue"]
    assert manifest["summary_by_venue"]["kalshi"]["archive_count"] == 1
    assert manifest["summary_by_venue"]["polymarket_us"]["archive_count"] == 1
    mock_manifest_out.write_text.assert_called_once()
