#!/usr/bin/env python3
"""GAP64-19: unit tests for book_view.py, focused on get_book_view().

get_book_view() is the module-level singleton accessor: it returns the cached
BookView, creating it once on first use. These tests pin that contract and the
default instance's behaviour (empty books, None queries, {} venue prices), plus
end-to-end consolidation through the default view so the singleton is shown to
hold state and survive repeated calls.

DRY-only: no network, keys or services; the view is populated only through the
public update_kalshi_orderbook/update_poly_orderbook methods with pure dict
fixtures, and nothing outside the process is touched.

REPORTED GAPS: none in get_book_view. (book_view.py's separate crossed-book
non-rejection and the int-strike TypeError in consolidate() are already pinned
by tests/test_gap46_03_gap46_book_view_crossed_book.py; they are not re-pinned
here and production is untouched. The int-strike TypeError is why the
consolidation tests below pass a string strike - a test-side workaround, not a
contract change.)
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path("/opt/HydrogenBot")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOOL_PATH = ROOT / "book_view.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "book_view_gap64_19", str(TOOL_PATH)
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


CM = _load_tool()


def _reset_default(monkeypatch):
    """Force the singleton back to None so each test starts clean."""
    monkeypatch.setattr(CM, "_default_book_view", None)


def _kalshi_ob():
    return {
        "yes_bids": [{"price": 0.51, "size": 5}, {"price": 0.49, "size": 7}],
        "yes_asks": [{"price": 0.53, "size": 3}],
        "no_bids": [{"price": 0.47, "size": 2}],
        "no_asks": [{"price": 0.49, "size": 4}],
    }


def _poly_ob():
    return {
        "yes_bids": [{"price": 0.40, "size": 1}],
        "yes_asks": [{"price": 0.60, "size": 2}],
    }


# ---------------------------------------------------------------------------
# get_book_view(): singleton contract
# ---------------------------------------------------------------------------

class TestGetBookView:
    def test_get_book_view_returns_book_view(self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        assert isinstance(view, CM.BookView)

    def test_get_book_view_is_a_singleton(self, monkeypatch):
        _reset_default(monkeypatch)
        first = CM.get_book_view()
        second = CM.get_book_view()
        assert first is second

    def test_get_book_view_recreates_after_reset_and_caches(self, monkeypatch):
        _reset_default(monkeypatch)
        first = CM.get_book_view()
        monkeypatch.setattr(CM, "_default_book_view", None)
        second = CM.get_book_view()
        assert second is not first
        assert CM.get_book_view() is second  # cached again

    def test_get_book_view_returns_existing_instance_unchanged(self, monkeypatch):
        sentinel = object()
        monkeypatch.setattr(CM, "_default_book_view", sentinel)
        assert CM.get_book_view() is sentinel

    def test_default_book_view_starts_without_feeds(self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        assert view._kalshi_ws is None
        assert view._poly_stream is None
        assert view._binance_feed is None
        assert view._coinbase_feed is None

    def test_default_book_view_queries_are_empty(self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        assert view.get_book("ANY") is None
        assert view.best_yes_bid("ANY") is None
        assert view.best_yes_ask("ANY") is None
        assert view.best_no_bid("ANY") is None
        assert view.best_no_ask("ANY") is None
        assert view.cross_venue_spread("ANY") is None
        assert view.venue_prices("ANY") == {}

    def test_default_view_consolidates_kalshi_and_singleton_survives(
            self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        # String strike: consolidate() only accepts a string (numeric strikes
        # raise TypeError - pinned by test_gap46_03). Workaround here, not a
        # weakening of the get_book_view contract.
        view.update_kalshi_orderbook("KXBTCD-100000-26NOV0521", _kalshi_ob())

        book = view.consolidate("M1", "100000")
        assert book is not None
        assert set(book.venue_books) == {"kalshi"}
        assert book.best_yes_bid().price == 0.51
        assert book.best_yes_ask().price == 0.53
        assert book.best_no_bid().price == 0.47
        assert book.best_no_ask().price == 0.49

        # The singleton holds the consolidated book and returns it.
        assert CM.get_book_view() is view
        assert view.get_book("M1") is book
        assert view.best_yes_bid("M1").price == 0.51
        assert view.cross_venue_spread("M1")["yes_spread"] == pytest.approx(0.02)
        assert view.venue_prices("M1")["kalshi"]["yes_bid"] == 0.51

    def test_default_view_consolidates_poly_with_no_complement(self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        view.update_poly_orderbook("cpc-btc-above-day-200000", _poly_ob())

        book = view.consolidate("M2", "200000")
        assert book is not None
        assert set(book.venue_books) == {"polymarket_us"}
        # NO bid = YES ask complement, NO ask = YES bid complement.
        assert book.best_no_bid().price == pytest.approx(0.40)
        assert book.best_no_ask().price == pytest.approx(0.60)
        assert CM.get_book_view() is view

    def test_default_view_consolidate_no_match_returns_none(self, monkeypatch):
        _reset_default(monkeypatch)
        view = CM.get_book_view()
        view.update_kalshi_orderbook("KXBTCD-100000-26NOV0521", _kalshi_ob())
        assert view.consolidate("M3", "999999") is None
        assert view.get_book("M3") is None