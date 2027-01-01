#!/usr/bin/env python3
"""Tests for tools/edge_search/d6_cross_venue_safe.py strict matcher (DRY)."""
from __future__ import annotations

import sys

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools/edge_search")
from d6_cross_venue_safe import (
    asset_from_ticker,
    expiry_from_ticker,
    select_best_poly_slug,
)


SLUGS = [
    "cpc-btc-updown-15m-2026-12-30-0600z",
    "cpc-btc-updown-15m-2026-12-30-0715z",
    "cpc-eth-updown-15m-2026-12-30-0600z",
]


def test_exact_match_wins():
    matched, reason = select_best_poly_slug("KXBTC15M-26DEC300600-00", SLUGS)
    assert matched == "cpc-btc-updown-15m-2026-12-30-0600z"
    assert reason == "matched"


def test_tie_break_is_shortest_then_lexical():
    slugs = ["cpc-btc-updown-15m-2026-12-30-0600z-extra", "cpc-btc-updown-15m-2026-12-30-0600z"]
    matched, reason = select_best_poly_slug("KXBTC15M-26DEC300600-00", slugs)
    assert matched == "cpc-btc-updown-15m-2026-12-30-0600z"
    assert reason == "matched"


def test_no_asset_no_match():
    matched, reason = select_best_poly_slug("SOMETHING-26DEC300600-00", SLUGS)
    assert matched is None
    assert reason == "skipped_no_asset"


def test_unknown_expiry_never_matches_asset_only():
    matched, reason = select_best_poly_slug("KXBTC15M-UNKNOWN-00", SLUGS)
    assert matched is None
    assert reason == "skipped_no_expiry"


def test_wrong_asset_no_match():
    # With no ETH slug in the candidate set, the ETH ticker cannot match.
    matched, reason = select_best_poly_slug("KXETH15M-26DEC300600-00", SLUGS[:2])
    assert matched is None
    assert reason == "skipped_no_poly"


def test_asset_and_expiry_parsers():
    assert asset_from_ticker("KXBTC15M-26DEC300600-00") == "btc"
    assert asset_from_ticker("KXETHD-26DEC300600-00") == "eth"
    assert asset_from_ticker("GARBAGE") is None
    assert expiry_from_ticker("KXBTC15M-26DEC300600-00") == "2026-12-30-0600z"
    assert expiry_from_ticker("KXBTC15M-2026-12-30T06:00-00") == "2026-12-30T06:00-0600z"
    assert expiry_from_ticker("GARBAGE") is None
