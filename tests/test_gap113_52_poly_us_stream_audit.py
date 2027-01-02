#!/usr/bin/env python3
"""GAP113-52: poly_us_stream.py deep edge audit (DRY, test-only, pure/mocked).

Existing coverage (do not duplicate):
  * tests/test_gap111_01_gap111_poly_us_stream_audit.py (14) - get_orderbook_depth
    edges (None -> default 10, zero levels, negative levels drop from the end,
    bool coercion, non-integer TypeError), subscribe_slug/send_group budget
    edges, on_market_data non-list bids/offers raise, on_trade failed write
    dedupe replay, track_batch truthy non-string, on_ws_close/on_ws_error.
  * tests/test_gap108_13_gap108_poly_us_stream_third_pass.py (69) - ordered slugs,
    track_batch/send_group/subscribe_balance/subscribe_slug/resubscribe edges,
    private reads, depth bounds, callback/order/position/balance parsing,
    market_data lite/full edges, amount/safe_float, trade edges, book copy and
    lifecycle, singleton, reconnect backoff (including the seen-cap eviction at
    line 796 and stop() being safe twice).
  * tests/test_gap64_22_gap64_poly_us_stream.py (71) - constants, request ids,
    dataclasses, init, track, reads, private reads, stats, singleton, trade dedup
    (including get_balance("XYZ") is None and get_order(7) vs get_order("7")).
  * tests/test_gap100_11_gap100_poly_us_recorder.py and
    tests/test_gap46_03_gap46_book_view_crossed_book.py assert the same
    no_bids/no_asks empty invariant in their own tools.

This file pins ONLY the edges those leave open:
  * get_orderbook_depth on a ONE-SIDED book: spread/mid must be None (no
    crash, no zero), with the empty side returned as [] - gap111_01 only
    exercises the full-book and empty-levels paths, never a missing side.
  * get_orderbook_depth with levels larger than the book returns every level
    (slicing must not truncate or raise).
  * PolyStream._on_market_data populates YES sides but never derives NO sides:
    no_bids/no_asks stay [] even with a full two-sided book, and the BBO still
    comes from the YES side. The OrderBook docstring promises both sides; the
    handler documents "NO side not directly provided", so this pins the
    documented asymmetry.
  * _on_market_data with empty bids/offers yields an empty book and a BBO with
    both prices None rather than an exception or a stale entry.

Pure/mocked fixtures: no network, no credentials, no websockets, no production
edits. DRY_RUN untouched by the tests themselves.
"""

from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import poly_us_stream as p  # noqa: E402


def _stream() -> p.PolyStream:
    """A PolyStream with no credentials; handlers only write caches."""
    return p.PolyStream()


def _px(value: str) -> dict:
    """The SDK's Amount object for a price level (polymarket-us types.py)."""
    return {"value": value}


def _feed_book(stream: p.PolyStream, slug: str, bids, offers) -> None:
    stream._on_market_data({
        "marketData": {
            "marketSlug": slug,
            "bids": bids,
            "offers": offers,
        }
    })


def _book(stream: p.PolyStream, slug: str) -> p.OrderBook:
    ob = stream.get_orderbook(slug)
    assert ob is not None
    return ob


class TestOneSidedDepth:
    """get_orderbook_depth must report no spread/mid when one side is missing."""

    def test_bids_only_has_no_spread_or_mid(self):
        s = _stream()
        _feed_book(s, "s-bids-only", [{"px": _px("0.30"), "qty": "5"}], [])
        d = s.get_orderbook_depth("s-bids-only", 10)
        assert d is not None
        assert d["yes_bids"] == [(0.30, 5)]
        assert d["yes_asks"] == []
        assert d["spread"] is None
        assert d["mid"] is None

    def test_asks_only_has_no_spread_or_mid(self):
        s = _stream()
        _feed_book(s, "s-asks-only", [], [{"px": _px("0.70"), "qty": "4"}])
        d = s.get_orderbook_depth("s-asks-only", 10)
        assert d is not None
        assert d["yes_bids"] == []
        assert d["yes_asks"] == [(0.70, 4)]
        assert d["spread"] is None
        assert d["mid"] is None


class TestDepthLargerThanBook:
    def test_levels_larger_than_book_returns_every_level(self):
        s = _stream()
        _feed_book(s, "s-small", [{"px": _px("0.20"), "qty": "1"},
                                 {"px": _px("0.25"), "qty": "2"}],
                                 [{"px": _px("0.40"), "qty": "3"}])
        d = s.get_orderbook_depth("s-small", 100)
        assert d is not None
        assert len(d["yes_bids"]) == 2
        assert len(d["yes_asks"]) == 1
        # spread/mid still computed from the top of a short book
        # (bids sorted descending: best bid 0.25, best ask 0.40)
        assert d["spread"] == pytest.approx(0.15)
        assert d["mid"] == pytest.approx(0.325)


class TestNoSideIsNeverDerived:
    """_on_market_data documents NO side as not directly provided.

    The OrderBook dataclass carries no_bids/no_asks, but the handler only maps
    "bids"->YES bids and "offers"->YES asks. Pinning the asymmetry so a future
    "derive NO from complement" change is a visible behaviour change rather
    than a silent one.
    """

    def test_two_sided_book_leaves_no_sides_empty(self):
        s = _stream()
        _feed_book(s, "s-both",
                   [{"px": _px("0.30"), "qty": "5"}, {"px": _px("0.35"), "qty": "6"}],
                   [{"px": _px("0.55"), "qty": "7"}, {"px": _px("0.60"), "qty": "8"}])
        ob = _book(s, "s-both")
        assert [(l.price, l.size) for l in ob.yes_bids] == [(0.35, 6), (0.30, 5)]
        assert [(l.price, l.size) for l in ob.yes_asks] == [(0.55, 7), (0.60, 8)]
        assert ob.no_bids == []
        assert ob.no_asks == []
        # BBO still comes from the YES side
        bbo = s.get_bbo("s-both")
        assert bbo is not None
        assert bbo.yes_bid == 0.35
        assert bbo.yes_ask == 0.55

    def test_market_data_with_no_levels_yields_empty_book_and_none_bbo(self):
        s = _stream()
        _feed_book(s, "s-empty", [], [])
        ob = _book(s, "s-empty")
        assert ob.yes_bids == [] and ob.yes_asks == []
        assert ob.no_bids == [] and ob.no_asks == []
        bbo = s.get_bbo("s-empty")
        assert bbo is not None
        assert bbo.yes_bid is None and bbo.yes_ask is None
        d = s.get_orderbook_depth("s-empty", 10)
        assert d is not None
        assert d["yes_bids"] == [] and d["yes_asks"] == []
        assert d["spread"] is None and d["mid"] is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])