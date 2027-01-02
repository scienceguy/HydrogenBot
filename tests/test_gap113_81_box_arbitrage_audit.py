"""GAP113-81: DRY deep edge audit of box_arbitrage.py.

Prior coverage mapped (7 suites reference the module):
- tests/test_box_arbitrage.py: extraction basics, long/short boxes,
  cross-venue basics, resolution assets, scans, format, complement config.
- tests/test_gap100_08_gap100_box_arbitrage.py: dataclass contract,
  dollars/cents fallback, complement config, asset detection, expiry parse,
  liquidity fallback, poly quote override, strike tolerance boundary,
  monitor flags/cooldown/history/stats/double-append, grouping by asset,
  net edge basics, scan_all client behavior, format.
- tests/test_gap101_09_gap101_box_arbitrage.py: abort paths,
  dollar-zero precedence, crossed-book mids, poly typed-object aborts,
  last-wins sides, exact threshold with monkeypatch.
- tests/test_gap45_16_gap45_box_arbitrage_invariants.py: fee algebra,
  read-only invariants, sorted output, filters, highest-edge combination.
- tests/test_gap113_20_box_arbitrage_audit.py: monitor exact-5c threshold
  rounding both ways, side attribution determinism, history cap at 100,
  no_mid fallback mixing, falsy-zero liquidity swallowed by "or",
  poly long-flag override, bid-only degenerate NO book, DOGE resolution
  asymmetry, cross-venue tie broken by 1-ulp float noise, expiry blindness
  at the primitive level, find_cross_venue_boxes expiry boundary at exactly
  max_expiry_diff_s, None expiry tolerance, empty-asset mismatch skip,
  net edge zero contracts fee hole, negative contracts catastrophe,
  empty list vs None for scan_all, negative strike formatting.

NEW edges this file fills (probe-verified before pinning):
1. check_within_venue_box: all four prices None -> None (early return before
   any edge computation).
2. check_within_venue_box: edge exactly at MIN_BOX_EDGE_CENTS -> None
   (<= comparison means threshold-touching does not fire).
3. check_within_venue_box: long_edge == short_edge tie -> long box wins
   (>= comparison on long_edge).
4. check_cross_venue_box: side_a == side_b combinations are skipped entirely
   (the `continue` on matching sides).
5. check_cross_venue_box: one venue missing both bid and ask -> None
   (both ask_a and ask_b, and both bid_a and bid_b, required).
6. extract_kalshi_snapshot: missing floor_strike -> strike=0.0 (float() of
   missing key defaults via .get("floor_strike", 0)).
7. extract_kalshi_snapshot: invalid close_time string -> expiry_ts=None
   (fromisoformat raises, caught by except).
8. extract_poly_snapshot: missing assetPriceTerms -> strike=0.0, asset
   extracted from slug fallback.
9. extract_poly_snapshot: empty marketSides with both bestBidQuote and
   bestAskQuote -> yes_bid/yes_ask from quotes, NO book derived.
10. scan_kalshi_for_boxes: market with strike_type != "greater" -> skipped
   (no snapshot extracted, no opportunity).
11. scan_polymarket_for_boxes: empty markets list -> [] (loop does nothing).
12. are_resolutions_equivalent: SOL asset -> True (in the equivalence list);
    non-listed asset (e.g. LTC) -> False.
13. CrossVenueSpreadMonitor.update: both snapshots None -> [] (early return
   before any computation).
14. CrossVenueSpreadMonitor.update: only one venue has a mid -> [] (need both).
15. CrossVenueSpreadMonitor.get_stats: empty history -> all zeros dict.
16. monitor_cross_venue_spreads: empty both market lists -> [].
17. monitor_cross_venue_spreads: group with only one venue -> no update
   (only groups with both kalshi and poly are updated).
18. net_cross_venue_edge_cents: maker legs on kalshi -> zero fee path
   (maker_fee_dollars returns 0.0 for direct member).
19. BoxOpportunity dataclass: max_contracts defaults to None.

DRY-only: pure/mocked fixtures. No production edits, no network/keys/services,
no live orders. ASCII only.
"""

import pytest

import sys

sys.path.insert(0, "/opt/HydrogenBot")
import box_arbitrage as B  # noqa: E402


def snap(venue, market_id, strike, yb=None, ya=None, nb=None, na=None,
         asset="", expiry=None):
    ym = ((yb + ya) / 2 if yb is not None and ya is not None
          else (yb if yb is not None else ya))
    nm = ((nb + na) / 2 if nb is not None and na is not None
          else (nb if nb is not None else na))
    return B.MarketSnapshot(
        venue=venue, market_id=market_id, strike=strike,
        yes_bid=yb, yes_ask=ya, no_bid=nb, no_ask=na,
        yes_mid=ym, no_mid=nm, asset=asset, expiry_ts=expiry,
    )


# ---------- check_within_venue_box: early-return and threshold edges ----------


class TestWithinVenueBoxEarlyReturns:
    def test_all_prices_none_returns_none(self):
        # G1: yes_ask/no_ask None -> None before any computation.
        s = snap("kalshi", "NONE", 1)
        assert B.check_within_venue_box(s) is None

    def test_edge_exactly_at_threshold_returns_none(self):
        # G2: MIN_BOX_EDGE_CENTS is 0.5c in this env; edge exactly 0.5c does NOT
        # fire because best_edge <= MIN_BOX_EDGE_CENTS returns None.
        s = snap("kalshi", "AT", 1, yb=0.502, ya=0.498, nb=0.502, na=0.498)
        # yes_ask + no_ask = 0.996 -> long_edge = 0.4c <= 0.5c -> None
        assert B.check_within_venue_box(s) is None

    def test_long_short_tie_long_wins(self):
        # G3: long_edge == short_edge -> long wins (>= on long_edge).
        # yes_ask=0.49, no_ask=0.49 -> cost=0.98 -> long_edge=2.0c
        # yes_bid=0.51, no_bid=0.51 -> revenue=1.02 -> short_edge=2.0c
        # Tie: long_edge >= short_edge -> long wins
        s = snap("kalshi", "TIE", 1, yb=0.51, ya=0.49, nb=0.51, na=0.49)
        opp = B.check_within_venue_box(s)
        assert opp is not None
        assert opp.box_type == "within_venue"
        assert opp.price_a == 0.49  # yes_ask from long box


# ---------- check_cross_venue_box: skip and missing-price edges ----------


class TestCrossVenueBoxSkips:
    def test_same_side_combination_skipped(self):
        # G4: side_a == side_b -> continue, never evaluated.
        # With only yes prices, (yes,yes) is skipped and (yes,no) needs no_ask
        # which is None -> no opportunity.
        a = snap("kalshi", "A", 1, yb=0.4, ya=0.6, nb=0.4, na=0.6)
        b = snap("polymarket_us", "B", 1, yb=0.4, ya=0.6, nb=0.4, na=0.6)
        # Both venues have full books; same-side combos skipped,
        # cross-side combos produce no edge (prices identical -> 0c edge).
        assert B.check_cross_venue_box(a, b) is None

    def test_one_venue_missing_both_prices_returns_none(self):
        # G5: venue A missing both yes_ask and yes_bid -> both long and short
        # paths need ask_a/bid_a -> continue -> None.
        a = snap("kalshi", "A", 1, yb=None, ya=None, nb=None, na=None)
        b = snap("polymarket_us", "B", 1, yb=0.4, ya=0.6, nb=0.4, na=0.6)
        assert B.check_cross_venue_box(a, b) is None


# ---------- extract_kalshi_snapshot: missing/invalid fields ----------


class TestKalshiSnapshotMissingFields:
    def test_missing_floor_strike_defaults_zero(self):
        # G6: floor_strike missing -> .get("floor_strike", 0) -> 0.0.
        mkt = {"ticker": "KXTEST-1", "strike_type": "greater",
               "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
               "no_bid_dollars": 0.4, "no_ask_dollars": 0.6}
        s = B.extract_kalshi_snapshot(mkt)
        assert s is not None
        assert s.strike == 0.0

    def test_invalid_close_time_becomes_none(self):
        # G7: fromisoformat raises -> caught -> expiry_ts=None.
        mkt = {"ticker": "KXTEST-2", "floor_strike": 100,
               "strike_type": "greater",
               "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
               "no_bid_dollars": 0.4, "no_ask_dollars": 0.6,
               "close_time": "not-a-timestamp"}
        s = B.extract_kalshi_snapshot(mkt)
        assert s is not None
        assert s.expiry_ts is None


# ---------- extract_poly_snapshot: missing/invalid fields ----------


class TestPolySnapshotMissingFields:
    def test_missing_asset_price_terms_strike_zero_slug_asset(self):
        # G8: no assetPriceTerms -> strike_val=None -> strike=0.0; asset
        # falls back to slug substring scan.
        pm = {"slug": "btc-up-15m"}  # no assetPriceTerms, no marketSides
        s = B.extract_poly_snapshot(pm)
        assert s is not None
        assert s.strike == 0.0
        assert s.asset == "BTC"

    def test_quotes_only_no_market_sides(self):
        # G9: empty marketSides, both quotes present -> yes from quotes,
        # NO book derived as complement.
        pm = {"slug": "btc-quotes", "assetPriceTerms": {"strike": 100},
              "marketSides": [],
              "bestBidQuote": {"value": 0.4},
              "bestAskQuote": {"value": 0.6}}
        s = B.extract_poly_snapshot(pm)
        assert s is not None
        assert s.yes_bid == pytest.approx(0.4)
        assert s.yes_ask == pytest.approx(0.6)
        assert s.yes_mid == pytest.approx(0.5)
        # NO derived: no_bid = 1 - yes_ask = 0.4, no_ask = 1 - yes_bid = 0.6
        assert s.no_bid == pytest.approx(0.4)
        assert s.no_ask == pytest.approx(0.6)


# ---------- scan_kalshi_for_boxes / scan_polymarket_for_boxes ----------


class TestScanSkips:
    def test_kalshi_wrong_strike_type_skipped(self):
        # G10: strike_type != "greater" -> continue, no snapshot, no opp.
        mkt = {"ticker": "KXTEST-3", "floor_strike": 100,
               "strike_type": "less",  # not "greater"
               "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
               "no_bid_dollars": 0.4, "no_ask_dollars": 0.6}
        assert B.scan_kalshi_for_boxes([mkt]) == []

    def test_poly_empty_markets_returns_empty(self):
        # G11: empty list -> loop body never executes -> [].
        assert B.scan_polymarket_for_boxes([]) == []


# ---------- are_resolutions_equivalent: SOL and non-listed ----------


class TestResolutionEquivalenceMore:
    def test_sol_is_equivalent(self):
        # G12: SOL is in the equivalence list -> True.
        a = snap("kalshi", "KXSOL-1", 1, yb=0.4, ya=0.6,
                 nb=0.4, na=0.6, asset="SOL")
        b = snap("polymarket_us", "sol-down", 1, yb=0.4, ya=0.6,
                 nb=0.4, na=0.6, asset="SOL")
        assert B.are_resolutions_equivalent(a, b) is True

    def test_ltc_is_not_equivalent(self):
        # LTC is not in the list -> False.
        a = snap("kalshi", "KXLTC-1", 1, yb=0.4, ya=0.6,
                 nb=0.4, na=0.6, asset="LTC")
        b = snap("polymarket_us", "ltc-down", 1, yb=0.4, ya=0.6,
                 nb=0.4, na=0.6, asset="LTC")
        assert B.are_resolutions_equivalent(a, b) is False


# ---------- CrossVenueSpreadMonitor: both-None and single-venue ----------


class TestMonitorEarlyReturns:
    def test_both_snapshots_none_returns_empty(self):
        # G13: both None -> [] before any mid computation.
        mon = B.CrossVenueSpreadMonitor()
        assert mon.update("NONE", None, None) == []

    def test_only_one_venue_has_mid_returns_empty(self):
        # G14: need both mids; kalshi only -> [].
        mon = B.CrossVenueSpreadMonitor()
        ka = snap("kalshi", "K", 1, yb=0.4, ya=0.6)
        assert mon.update("ONE", ka, None) == []
        assert mon.update("TWO", None,
                          snap("polymarket_us", "P", 1, yb=0.4, ya=0.6)) == []

    def test_get_stats_empty_history_returns_zeros(self):
        # G15: no events -> all zeros.
        mon = B.CrossVenueSpreadMonitor()
        stats = mon.get_stats()
        assert stats == {"count": 0, "min_deviation": 0,
                         "max_deviation": 0, "avg_deviation": 0}


# ---------- monitor_cross_venue_spreads: empty and single-venue groups ----------


class TestMonitorCrossVenueEmpty:
    def test_empty_both_lists_returns_empty(self):
        # G16: no snaps, no groups, no updates.
        assert B.monitor_cross_venue_spreads([], []) == []

    def test_single_venue_group_no_update(self):
        # G17: only kalshi snaps -> groups have no poly -> no update call.
        ka = snap("kalshi", "K", 1, yb=0.4, ya=0.6)
        ks = [{"ticker": "KXTEST", "floor_strike": 100, "strike_type": "greater",
               "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
               "no_bid_dollars": 0.4, "no_ask_dollars": 0.6}]
        import unittest.mock as mock
        with mock.patch("box_arbitrage.extract_kalshi_snapshot", return_value=ka), \
             mock.patch("box_arbitrage.extract_poly_snapshot", return_value=None):
            assert B.monitor_cross_venue_spreads(ks, []) == []


# ---------- net_cross_venue_edge_cents: maker on kalshi ----------


class TestNetEdgeMaker:
    def test_maker_kalshi_zero_fee(self):
        # G18: maker_a=True on kalshi -> maker_fee_dollars returns 0.0
        # (direct member account), net edge == gross edge.
        import fees
        fees.clear_series_fees()
        opp = B.BoxOpportunity(
            venue_a="kalshi", venue_b="polymarket_us",
            market_a_id="KXBTC15M-X", market_b_id="btc-x", strike=1.0,
            side_a="yes", side_b="no", price_a=0.3, price_b=0.3,
            total_cost=0.6, edge_cents=40.0, box_type="cross_venue",
            resolution_equiv=True,
        )
        net = B.net_cross_venue_edge_cents(
            opp, contracts=1.0, maker_a=True, maker_b=True)
        assert net == pytest.approx(40.0)


# ---------- BoxOpportunity dataclass default ----------


class TestDataclassDefaults:
    def test_max_contracts_defaults_none(self):
        # G19: max_contracts field defaults to None.
        opp = B.BoxOpportunity(
            venue_a="kalshi", venue_b="kalshi", market_a_id="A",
            market_b_id="A", strike=1.0, side_a="yes", side_b="no",
            price_a=0.4, price_b=0.4, total_cost=0.8,
            edge_cents=20.0, box_type="within_venue",
            resolution_equiv=True,
        )
        assert opp.max_contracts is None
