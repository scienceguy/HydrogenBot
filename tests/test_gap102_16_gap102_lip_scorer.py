#!/usr/bin/env python3
"""GAP102-16: Unit tests for tools/lip_scorer.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(kalshi_reference_price, kalshi_side, poly_adjusted_midpoint, poly_side,
score_market, rank_surface) plus supporting symbols (_ticks, _poly_visible,
visible_score_at_reference, share_at_size, payout_adjusted_per_period,
event_date_from_market_id, select_markets) and module constants
(POLY_MIN_PAYOUT_USD, MAKER_REBATE_BPS_BY_CATEGORY, HOLDING_REWARD_ANNUAL_PCT).
"""

import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import lip_scorer as ls  # noqa: E402


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_poly_min_payout(self):
        assert ls.POLY_MIN_PAYOUT_USD == 1.0

    def test_maker_rebate_bps(self):
        assert ls.MAKER_REBATE_BPS_BY_CATEGORY == {
            "crypto": 2000,
            "sports": 1500,
            "finance": 5000,
            "default": 2500,
        }

    def test_holding_reward_annual_pct(self):
        assert ls.HOLDING_REWARD_ANNUAL_PCT == (3.25, 4.00)


# =====================================================================
# kalshi_reference_price (named target)
# =====================================================================

class TestKalshiReferencePrice:
    def test_basic(self):
        bids = [(100.0, 10.0), (99.0, 20.0), (98.0, 30.0)]
        # need = target_size / 5 = 30 / 5 = 6
        # cum: 10 at price 100.0 -> already >= 6, returns 100.0
        result = ls.kalshi_reference_price(bids, 30.0)
        assert result == 100.0

    def test_walks_down(self):
        # need = 25/5 = 5, cum at 100.0 = 10 >= 5 -> returns 100.0
        bids = [(100.0, 10.0), (99.0, 100.0)]
        result = ls.kalshi_reference_price(bids, 25.0)
        assert result == 100.0

    def test_needs_second_level(self):
        # need = 50/5 = 10, cum at 100.0 = 5 < 10, cum at 99.0 = 15 >= 10 -> 99.0
        bids = [(100.0, 5.0), (99.0, 10.0)]
        result = ls.kalshi_reference_price(bids, 50.0)
        assert result == 99.0

    def test_empty_bids(self):
        assert ls.kalshi_reference_price([], 100.0) is None

    def test_zero_target(self):
        assert ls.kalshi_reference_price([(100.0, 10.0)], 0.0) is None

    def test_negative_target(self):
        assert ls.kalshi_reference_price([(100.0, 10.0)], -10.0) is None


# =====================================================================
# _ticks
# =====================================================================

class TestTicks:
    def test_at_reference(self):
        assert ls._ticks(100.0, 100.0) == 0

    def test_worse_below(self):
        # reference 100.0, price 99.50 -> 50 cents worse
        assert ls._ticks(100.0, 99.50) == 50

    def test_price_above_reference(self):
        # price better than reference -> 0 ticks
        assert ls._ticks(100.0, 101.0) == 0

    def test_none_price(self):
        assert ls._ticks(100.0, None) is None

    def test_none_reference(self):
        assert ls._ticks(None, 99.0) is None


# =====================================================================
# kalshi_side (named target)
# =====================================================================

class TestKalshiSide:
    def test_basic(self):
        bids = [(100.0, 100.0), (99.0, 100.0), (98.0, 100.0)]
        # need = 100/5 = 20, ref = 100.0 (cum at 100.0 = 100 >= 20)
        # ticks for our_price 99.50: ref 100 - 99.50 = 0.50 -> 50 cents = 50 ticks
        score, visible, ref = ls.kalshi_side(99.50, 50.0, bids, 100.0, 0.5)
        assert ref == 100.0
        assert score >= 0.0
        assert visible >= 0.0

    def test_no_bids(self):
        score, visible, ref = ls.kalshi_side(99.50, 50.0, [], 100.0, 0.5)
        assert score == 0.0
        assert visible == 0.0
        assert ref is None

    def test_zero_size(self):
        bids = [(100.0, 100.0)]
        score, visible, ref = ls.kalshi_side(99.50, 0.0, bids, 100.0, 0.5)
        assert score == 0.0
        assert visible >= 0.0
        assert ref == 100.0

    def test_insufficient_size(self):
        bids = [(100.0, 1.0)]
        score, visible, ref = ls.kalshi_side(99.50, 50.0, bids, 1000.0, 0.5)
        assert score == 0.0
        assert visible == 0.0
        assert ref is None


# =====================================================================
# poly_adjusted_midpoint (named target)
# =====================================================================

class TestPolyAdjustedMidpoint:
    def test_basic(self):
        bids = [(100.0, 10.0)]
        asks = [(101.0, 10.0)]
        mid = ls.poly_adjusted_midpoint(bids, asks, 5.0)
        assert mid == 100.5

    def test_min_size_filter(self):
        bids = [(100.0, 5.0)]
        asks = [(101.0, 5.0)]
        mid = ls.poly_adjusted_midpoint(bids, asks, 10.0)
        assert mid is None  # no size >= 10

    def test_single_side(self):
        bids = [(100.0, 10.0)]
        asks = []
        mid = ls.poly_adjusted_midpoint(bids, asks, 5.0)
        assert mid == 100.0

    def test_empty(self):
        assert ls.poly_adjusted_midpoint([], [], 5.0) is None

    def test_best_bid_highest(self):
        bids = [(99.0, 10.0), (100.0, 5.0)]
        asks = [(101.0, 10.0)]
        mid = ls.poly_adjusted_midpoint(bids, asks, 5.0)
        assert mid == 100.5


# =====================================================================
# poly_side (named target)
# =====================================================================

class TestPolySide:
    def test_basic(self):
        bids = [(100.0, 100.0)]
        asks = [(101.0, 100.0)]
        score, visible, mid = ls.poly_side(100.0, 10.0, bids, asks, 50, 5.0)
        assert mid == 100.5
        assert score >= 0.0
        assert visible >= 0.0

    def test_no_bids_asks(self):
        score, visible, mid = ls.poly_side(100.0, 10.0, [], [], 50, 5.0)
        assert score == 0.0
        assert visible == 0.0
        assert mid is None

    def test_zero_size(self):
        bids = [(100.0, 100.0)]
        asks = [(101.0, 100.0)]
        score, visible, mid = ls.poly_side(100.0, 0.0, bids, asks, 50, 5.0)
        assert score == 0.0
        assert mid == 100.5

    def test_outside_spread(self):
        # our_price far outside mid -> distance >= v -> score 0
        bids = [(100.0, 100.0)]
        asks = [(101.0, 100.0)]
        score, visible, mid = ls.poly_side(50.0, 10.0, bids, asks, 10, 5.0)
        assert score == 0.0
        assert mid == 100.5


# =====================================================================
# score_market (named target)
# =====================================================================

class TestScoreMarket:
    def test_kalshi(self):
        book = {
            "yes": [(100.0, 100.0), (99.0, 100.0)],
            "no": [(100.0, 100.0), (99.0, 100.0)],
        }
        quotes = {
            "yes": (99.50, 10.0),
            "no": (99.50, 10.0),
        }
        program = {
            "target_size_fp": 100.0,
            "discount_factor_bps": 5000,
            "reward_per_day_usd": 100.0,
        }
        result = ls.score_market("kalshi", program, book, quotes)
        assert result["venue"] == "kalshi"
        assert "sides" in result
        assert "share" in result
        assert "reward_per_day_usd" in result
        assert 0.0 <= result["share"] <= 1.0

    def test_polymarket(self):
        book = {
            "yes": {"bids": [(100.0, 100.0)], "asks": [(101.0, 100.0)]},
            "no": {"bids": [(100.0, 100.0)], "asks": [(101.0, 100.0)]},
        }
        quotes = {
            "yes": (99.50, 10.0),
            "no": (99.50, 10.0),
        }
        program = {
            "max_spread_cents": 5000,
            "target_size_fp": 100.0,
            "reward_per_day_usd": 100.0,
        }
        result = ls.score_market("polymarket", program, book, quotes)
        assert result["venue"] == "polymarket"
        assert "sides" in result
        assert "share" in result
        assert "reward_per_day_usd" in result
        assert 0.0 <= result["share"] <= 1.0

    def test_unknown_venue(self):
        with pytest.raises(ValueError, match="unknown venue"):
            ls.score_market("unknown", {}, {}, {})


# =====================================================================
# rank_surface (named target)
# =====================================================================

class TestRankSurface:
    def test_basic(self):
        rows = [
            {"market_id": "M1", "venue": "kalshi", "family": "politics"},
            {"market_id": "M2", "venue": "kalshi", "family": "sports"},
        ]
        books = {
            "M1": {"yes": [(100.0, 100.0)], "no": [(100.0, 100.0)]},
            "M2": {"yes": [(100.0, 100.0)], "no": [(100.0, 100.0)]},
        }
        quotes = {
            "yes": (99.50, 10.0),
            "no": (99.50, 10.0),
        }
        result = ls.rank_surface(rows, books, quotes)
        assert len(result) == 2
        assert result[0]["market_id"] in ("M1", "M2")
        assert result[1]["market_id"] in ("M1", "M2")
        # sorted by reward descending
        assert result[0]["reward_per_day_usd"] >= result[1]["reward_per_day_usd"]

    def test_book_missing(self):
        rows = [
            {"market_id": "M1", "venue": "kalshi", "family": "politics"},
            {"market_id": "M2", "venue": "kalshi", "family": "sports"},
        ]
        books = {"M1": {"yes": [(100.0, 100.0)], "no": [(100.0, 100.0)]}}
        quotes = {"yes": (99.50, 10.0), "no": (99.50, 10.0)}
        result = ls.rank_surface(rows, books, quotes)
        # Only M1 has book data
        assert len(result) == 1
        assert result[0]["market_id"] == "M1"


# =====================================================================
# visible_score_at_reference
# =====================================================================

class TestVisibleScoreAtReference:
    def test_basic(self):
        # share = s / (s + V) -> V = s * (1 - share) / share
        # share=0.5, size=100 -> V = 100 * 0.5 / 0.5 = 100
        v = ls.visible_score_at_reference(0.5, 100.0)
        assert v == 100.0

    def test_share_zero(self):
        assert ls.visible_score_at_reference(0.0, 100.0) is None

    def test_share_one(self):
        assert ls.visible_score_at_reference(1.0, 100.0) is None

    def test_none_share(self):
        assert ls.visible_score_at_reference(None, 100.0) is None

    def test_none_size(self):
        assert ls.visible_score_at_reference(0.5, None) is None

    def test_zero_size(self):
        assert ls.visible_score_at_reference(0.5, 0.0) is None


# =====================================================================
# share_at_size
# =====================================================================

class TestShareAtSize:
    def test_basic(self):
        v = ls.visible_score_at_reference(0.5, 100.0)  # V = 100
        # our_size = 100 -> share = 100 / (100 + 100) = 0.5
        result = ls.share_at_size(0.5, 100.0, 100.0)
        assert abs(result - 0.5) < 1e-9

    def test_none_v(self):
        assert ls.share_at_size(0.5, None, 100.0) == 0.5

    def test_none_our_size(self):
        assert ls.share_at_size(0.5, 100.0, None) == 0.5

    def test_negative_our_size(self):
        assert ls.share_at_size(0.5, 100.0, -1.0) == 0.5


# =====================================================================
# payout_adjusted_per_period
# =====================================================================

class TestPayoutAdjustedPerPeriod:
    def test_above_minimum(self):
        result = ls.payout_adjusted_per_period(10.0, min_payout_usd=1.0)
        assert result == 10.0

    def test_below_minimum(self):
        result = ls.payout_adjusted_per_period(0.5, min_payout_usd=1.0)
        assert result == 0.0

    def test_timing_haircut(self):
        result = ls.payout_adjusted_per_period(10.0, min_payout_usd=1.0, timing_haircut=0.25)
        assert abs(result - 2.5) < 1e-9

    def test_none(self):
        assert ls.payout_adjusted_per_period(None) == 0.0

    def test_negative(self):
        assert ls.payout_adjusted_per_period(-1.0) == 0.0


# =====================================================================
# event_date_from_market_id
# =====================================================================

class TestEventDateFromMarketId:
    def test_basic(self):
        import datetime
        d = ls.event_date_from_market_id("KXBTC15M-26NOV0521-48000")
        assert d == datetime.date(2026, 11, 5)

    def test_december(self):
        import datetime
        d = ls.event_date_from_market_id("KXBTC15M-26DEC31-48000")
        assert d == datetime.date(2026, 12, 31)

    def test_none(self):
        assert ls.event_date_from_market_id("") is None
        assert ls.event_date_from_market_id(None) is None

    def test_no_dash(self):
        assert ls.event_date_from_market_id("KXBTC15M") is None

    def test_invalid_month(self):
        assert ls.event_date_from_market_id("KXBTC15M-26XX0521") is None


# =====================================================================
# select_markets
# =====================================================================

class TestSelectMarkets:
    def test_basic(self):
        from datetime import date
        rows = [
            {"market_id": "M1", "venue": "kalshi", "family": "sports",
             "reward_per_day_usd": 10.0, "period_days": 1.0},
        ]
        kept, rejected = ls.select_markets(rows, now=date(2026, 11, 1))
        assert len(kept) == 1
        assert kept[0]["market_id"] == "M1"

    def test_news_family(self):
        from datetime import date
        rows = [
            {"market_id": "M1", "venue": "kalshi", "family": "politics",
             "reward_per_day_usd": 100.0, "period_days": 1.0},
        ]
        kept, rejected = ls.select_markets(rows, now=date(2026, 11, 1))
        assert len(kept) == 0
        assert len(rejected) == 1
        assert rejected[0]["reason"] == "news family"

    def test_closes_soon(self):
        from datetime import date
        rows = [
            {"market_id": "KXBTC15M-26NOV0521-48000", "venue": "kalshi", "family": "sports",
             "reward_per_day_usd": 100.0, "period_days": 1.0},
        ]
        kept, rejected = ls.select_markets(rows, now=date(2026, 11, 4))
        assert len(kept) == 0
        assert len(rejected) == 1
        assert "closes soon" in rejected[0]["reason"]

    def test_under_minimum(self):
        from datetime import date
        rows = [
            {"market_id": "M1", "venue": "kalshi", "family": "sports",
             "reward_per_day_usd": 0.001, "period_days": 1.0},
        ]
        kept, rejected = ls.select_markets(rows, now=date(2026, 11, 1),
                                           min_per_period_usd=2.0)
        assert len(kept) == 0
        assert len(rejected) == 1
        assert "under" in rejected[0]["reason"]

    def test_duplicate_event(self):
        from datetime import date
        rows = [
            {"market_id": "M1-A", "venue": "kalshi", "series_id": "S1",
             "reward_per_day_usd": 10.0, "period_days": 1.0},
            {"market_id": "M1-B", "venue": "kalshi", "series_id": "S1",
             "reward_per_day_usd": 20.0, "period_days": 1.0},
        ]
        kept, rejected = ls.select_markets(rows, now=date(2026, 11, 1))
        # Higher reward market should be kept
        kept_ids = {r["market_id"] for r in kept}
        assert "M1-B" in kept_ids
        rejected_ids = {r["market_id"] for r in rejected}
        assert "M1-A" in rejected_ids


# =====================================================================
# score_market edge cases
# =====================================================================

class TestScoreMarketEdgeCases:
    def test_kalshi_empty_queue(self):
        result = ls.score_market("kalshi", {"target_size_fp": 100.0,
                                            "discount_factor_bps": 5000,
                                            "reward_per_day_usd": 10.0},
                                 {"yes": [], "no": []},
                                 {"yes": (99.50, 10.0), "no": (99.50, 10.0)})
        assert result["share"] == 0.0
        assert result["reward_per_day_usd"] == 0.0

    def test_polymarket_empty_book(self):
        result = ls.score_market("polymarket", {"max_spread_cents": 5000,
                                                 "target_size_fp": 100.0,
                                                 "reward_per_day_usd": 10.0},
                                 {"yes": {"bids": [], "asks": []},
                                  "no": {"bids": [], "asks": []}},
                                 {"yes": (99.50, 10.0), "no": (99.50, 10.0)})
        assert result["share"] == 0.0
        assert result["reward_per_day_usd"] == 0.0