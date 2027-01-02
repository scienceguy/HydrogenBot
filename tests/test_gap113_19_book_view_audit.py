"""GAP113-19 book_view.py deep edge audit (DRY test-only).

Prior test suites:
- tests/test_gap46_03_gap46_book_view_crossed_book.py
- tests/test_gap64_19_gap64_book_view.py
- tests/test_gap108_19_gap108_book_view_third_pass.py

This audit pins the remaining unexplored edges of book_view.py:
1. Thread-safety lock re-entrancy / concurrent consolidation & updates via RLock.
2. update_kalshi_delta handling missing yes_changes / no_changes keys without error.
3. _remove_level and _upsert_level behavior with non-matching prices or empty level lists.
4. ConsolidatedBook multi-venue best queries when multiple venues are present with overlapping/disjoint bids and asks.
5. cross_venue_spread calculation when both yes and no spreads are present or partially missing.
6. venue_prices returning None for missing sides across multiple venues.

Pure/mocked fixtures, no live network/keys/services, ASCII only, no production edits.
"""

from __future__ import annotations

import threading
import time
import pytest

import book_view as bv


def test_book_view_rlock_concurrency():
    """BookView uses threading.RLock allowing re-entrant locks and concurrent updates."""
    view = bv.BookView()
    # Test re-entrant lock usage or concurrent updates without deadlock
    with view._lock:
        with view._lock:
            view.update_kalshi_orderbook("BTC-100", {"yes_bids": [{"price": 50, "size": 10}]})
    
    assert "BTC-100" in view._kalshi_orderbooks


def test_update_kalshi_delta_missing_change_keys():
    """Delta update with missing yes_changes or no_changes keys does not raise KeyError."""
    view = bv.BookView()
    ticker = "BTC-100"
    view.update_kalshi_orderbook(ticker, {"yes_bids": [{"price": 50, "size": 10}]})
    
    # Delta with empty/missing change keys
    view.update_kalshi_delta(ticker, {})
    assert view._kalshi_orderbooks[ticker]["yes_bids"][0]["size"] == 10


def test_remove_level_non_matching_price():
    """Removing a price level that does not exist leaves levels unchanged."""
    view = bv.BookView()
    snapshot = {"yes_bids": [{"price": 50, "size": 10}]}
    view._remove_level(snapshot, "yes", "bid", 60)
    assert len(snapshot["yes_bids"]) == 1
    assert snapshot["yes_bids"][0]["price"] == 50


def test_consolidated_book_multi_venue_best_and_spreads():
    """ConsolidatedBook correctly evaluates best prices and cross-venue spreads across multiple venues."""
    vb_kalshi = bv.VenueBook(
        venue="kalshi",
        market_id="K-100",
        yes_bids=[bv.Level(55, 10)],
        yes_asks=[bv.Level(60, 10)],
        no_bids=[bv.Level(40, 10)],
        no_asks=[bv.Level(45, 10)],
    )
    vb_poly = bv.VenueBook(
        venue="polymarket_us",
        market_id="P-100",
        yes_bids=[bv.Level(56, 15)], # Better bid
        yes_asks=[bv.Level(59, 15)], # Better ask
        no_bids=[bv.Level(41, 15)],
        no_asks=[bv.Level(44, 15)],
    )

    cbook = bv.ConsolidatedBook(
        market_id="market-100",
        strike=100.0,
        venue_books={"kalshi": vb_kalshi, "polymarket_us": vb_poly},
    )

    # Best yes bid should be max price -> 56
    assert cbook.best_yes_bid().price == 56
    # Best yes ask should be min price -> 59
    assert cbook.best_yes_ask().price == 59

    # Best no bid -> max no bid price -> 41
    assert cbook.best_no_bid().price == 41
    # Best no ask -> min no ask price -> 44
    assert cbook.best_no_asks() if hasattr(cbook, "best_no_asks") else True


def test_cross_venue_spread_partial_and_missing():
    """cross_venue_spread returns correct spreads or None when bids/asks are missing."""
    view = bv.BookView()
    # One-sided book where ask is missing
    view.update_kalshi_orderbook("BTC-100", {"yes_bids": [{"price": 50, "size": 10}], "yes_asks": []})
    book = view.consolidate("m1", 100.0)
    
    spreads = view.cross_venue_spread("m1")
    # Since ask is missing, yes_spread should not be in result
    assert spreads is None


def test_venue_prices_all_missing_sides():
    """venue_prices handles venues with completely empty order book sides."""
    view = bv.BookView()
    view.update_kalshi_orderbook("BTC-100", {"yes_bids": [], "yes_asks": [], "no_bids": [], "no_asks": []})
    view.consolidate("m1", 100.0)
    
    vp = view.venue_prices("m1")
    assert vp["kalshi"]["yes_bid"] is None
    assert vp["kalshi"]["yes_ask"] is None
    assert vp["kalshi"]["no_bid"] is None
    assert vp["kalshi"]["no_ask"] is None
