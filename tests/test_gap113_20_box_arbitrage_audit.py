#!/usr/bin/env python3
"""GAP113-20 deep edge audit: box_arbitrage.py.

Prior coverage mapped first (7 suites referencing the module):
- tests/test_box_arbitrage.py (26 tests): extraction basics, long/short
  boxes, cross-venue basics, resolution assets, scans, format, complement
  config.
- tests/test_gap100_08_gap100_box_arbitrage.py (47 tests): dataclass
  contract, dollars/cents fallback, complement config, asset detection,
  expiry parse, liquidity fallback, poly quote override, strike tolerance
  boundary, monitor flags/cooldown/history/stats/double-append, grouping
  by asset, net edge basics, scan_all client behavior, format.
- tests/test_gap101_09_gap101_box_arbitrage.py (24 tests): abort paths,
  dollar-zero precedence, crossed-book mids, poly typed-object aborts,
  last-wins sides, exact threshold with monkeypatch.
- tests/test_gap45_16_gap45_box_arbitrage_invariants.py (39 tests):
  fee algebra, read-only invariants, sorted output, filters, highest-edge
  combination.

PRE-EXISTING RED at HEAD (verified via locked runner before writing this
file: tests/test_gap45_16_...py -k "mismatched or out_of_range" -> 3
failed / 24 deselected): the TestCrossedInvalidRejected class asserts
crossed/out-of-range/mismatched-asset inputs return None, while its own
comments state the module "reports a 20.0c long box" for exactly those
inputs. The module has NO crossed-book, [0,1] range, or asset validation;
those assertions are stale aspirational pins that fail at HEAD. This file
pins the module's TRUE behavior for those inputs (they produce
opportunities) so the contract is recorded honestly; fixing either the
module or the stale tests is out of scope here (test-only audit).

NEW edges this file fills (all probe-verified on 2027-01-02 before
pinning). DRY-only, no production edits, no network/keys/services.

1. CrossVenueSpreadMonitor exact-5c threshold rounds BOTH ways: deviation
   (1.0-0.40)-0.55 = 4.9999...c does NOT flag while (1.0-0.45)-0.50 =
   5.0000...c DOES - two mathematically identical 5-cent deviations
   straddle the fixed 5.0 threshold on float rounding alone.
2. Monitor side attribution is deterministic float noise: kalshi and poly
   deviations are the same expression (1-k-p)*100, so the abs() branch
   picks "kalshi" for (0.10, 0.30) and "polymarket" for (0.05, 0.45) -
   both outcomes pinned; the label carries no venue information.
3. Monitor history is capped at SPREAD_HISTORY_SIZE (100) keeping the
   NEWEST records: 150 updates leave exactly 100.
4. Monitor falls back to no_mid when yes_mid is missing and then mixes a
   NO mid from one venue with a YES mid from the other (fires at -5.0c
   for kalshi no_mid=0.50 vs poly yes_mid=0.55).
5. extract_kalshi_snapshot liquidity: yes_liquidity=0 is swallowed by the
   falsy "or" and replaced by the "liquidity" fallback (reports 500.0 for
   a zero-liquidity book); zero with no fallback key becomes None, not
   0.0.
6. extract_poly_snapshot: a side with long=True is classified YES even
   when marketSideType says "NO" (the long flag short-circuits the type
   check).
7. extract_poly_snapshot bid-only quote (no marketSides, bestBidQuote
   only) leaves yes_ask None and derives a degenerate one-price NO book
   (no_bid == no_ask == 1-bid).
8. are_resolutions_equivalent asymmetry: DOGE+DOGE (same asset) is False
   because DOGE is absent from the equivalence list, while mixed
   DOGE+BTC is True via the OR - a cross-asset pair passes where the
   same-asset pair fails.
9. check_cross_venue_box combination ties are broken by 1-ulp float
   rounding, not semantics: a symmetric book where long (yes,no) and
   short (no,yes) are both mathematically 10.0c picks the (no,yes) SHORT
   box (10.000000000000009 beats 9.999999999999998).
10. check_cross_venue_box ignores expiry entirely: snapshots one YEAR
    apart still produce an opportunity (only find_cross_venue_boxes
    filters expiry).
11. find_cross_venue_boxes expiry boundary: a diff of exactly
    max_expiry_diff_s (120.0s) is ALLOWED (strict >).
12. find_cross_venue_boxes tolerates a None expiry on either side: a
    snapshot with no parseable expiry pairs with one that has one,
    regardless of the actual gap.
13. find_cross_venue_boxes asset-mismatch filter is skipped when either
    side's asset is empty: an assetless Kalshi ticker pairs with a BTC
    Polymarket market.
14. net_cross_venue_edge_cents fee hole at contracts=0: with taker legs
    the function returns the GROSS edge (fees compute to zero and the
    1e-9 denominator guard hides them) instead of erroring.
15. net_cross_venue_edge_cents with negative contracts is catastrophic:
    the returned net edge is ~-1.4e11 cents for contracts=-5 (negative
    sizes are unvalidated; pinned by inequality, not exact value, to
    avoid coupling to fees internals).
16. scan_all_venues_for_boxes treats kalshi_markets=[] as "supplied": an
    empty list suppresses the client fetch (the check is `is None`, not
    falsiness).
17. format_opportunity renders a negative strike as "-50,000" and the
    non-equivalent resolution label as "diff-res".
18. Module truth for the stale-red gap45-16 inputs: crossed books fire
    (within-venue 4c box on bid>ask), out-of-range prices fire (short
    box with yes_bid=1.20), and a BTC-vs-XRP primitive pair fires a 58c
    box (only the wrapper filters assets).
"""

import pytest

import sys

sys.path.insert(0, "/opt/HydrogenBot")
import box_arbitrage as B  # noqa: E402
import fees  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_fee_cache():
    # Hermetic fee state: gap45-16's fixture does the same around its tests.
    fees.clear_series_fees()
    yield
    fees.clear_series_fees()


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


# ---------- monitor: threshold rounding, attribution noise, cap ----------


def test_monitor_exact_five_cents_rounds_both_ways():
    # Both deviations are mathematically exactly 5 cents.
    just_below = B.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "K", 1, yb=0.39, ya=0.41, nb=0.56, na=0.58)  # mid 0.40
    pa = snap("polymarket_us", "P", 1, yb=0.54, ya=0.56, nb=0.44, na=0.46)  # 0.55
    # (1.0-0.40)-0.55 = 0.04999999999999993 -> 4.9999c: no flag
    assert just_below.update("EXACT5A", ka, pa) == []
    assert len(just_below.get_history()) == 1  # observation still recorded

    just_above = B.CrossVenueSpreadMonitor()
    ka2 = snap("kalshi", "K", 1, yb=0.44, ya=0.46, nb=0.51, na=0.53)  # 0.45
    pa2 = snap("polymarket_us", "P", 1, yb=0.49, ya=0.51, nb=0.49, na=0.51)  # 0.50
    # (1.0-0.45)-0.50 = 0.050000000000000044 -> 5.0000c: flags
    ev = just_above.update("EXACT5B", ka2, pa2)
    assert len(ev) == 1
    assert ev[0]["deviation_cents"] == pytest.approx(5.0, abs=1e-9)


def test_monitor_side_attribution_is_deterministic_float_noise():
    # Both deviations are the same expression (1-k-p)*100; the branch
    # outcome flips on 1-ulp rounding and the label carries no venue
    # information. Complements GAP100-08, which pinned only the magnitude
    # and hedged the side as epsilon-dependent: here both concrete
    # outcomes are pinned deterministically.
    mon_k = B.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "K", 1, yb=0.09, ya=0.11, nb=0.89, na=0.91)  # mid 0.10
    pa = snap("polymarket_us", "P", 1, yb=0.29, ya=0.31, nb=0.69, na=0.71)  # 0.30
    ev_k = mon_k.update("SIDE-K", ka, pa)
    assert len(ev_k) == 1
    assert ev_k[0]["our_side"] == "kalshi"  # 1-ulp: kalshi dev larger here

    mon_p = B.CrossVenueSpreadMonitor()
    ka2 = snap("kalshi", "K", 1, yb=0.04, ya=0.06, nb=0.94, na=0.96)  # 0.05
    pa2 = snap("polymarket_us", "P", 1, yb=0.44, ya=0.46, nb=0.54, na=0.56)  # 0.45
    ev_p = mon_p.update("SIDE-P", ka2, pa2)
    assert len(ev_p) == 1
    assert ev_p[0]["our_side"] == "polymarket"


def test_monitor_history_capped_at_100_newest_kept():
    mon = B.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "K", 1, yb=0.40, ya=0.42, nb=0.55, na=0.58)  # 1c dev
    pa = snap("polymarket_us", "P", 1, yb=0.57, ya=0.59, nb=0.41, na=0.44)
    for _ in range(150):
        mon.update("CAP", ka, pa)
    hist = mon.get_history()
    assert len(hist) == B.SPREAD_HISTORY_SIZE == 100
    timestamps = [e["timestamp"] for e in hist]
    assert timestamps == sorted(timestamps)  # newest kept at the tail
    assert len({e["market_id"] for e in hist}) == 1


def test_monitor_no_mid_fallback_mixes_sides():
    # kalshi has ONLY a no_mid; the monitor uses it as "the" kalshi mid and
    # compares it against poly's YES mid: mixed-side spread that fires at
    # exactly the threshold with a NEGATIVE deviation.
    mon = B.CrossVenueSpreadMonitor()
    ka = B.MarketSnapshot(venue="kalshi", market_id="K", strike=1, no_mid=0.50)
    pa = B.MarketSnapshot(venue="polymarket_us", market_id="P", strike=1,
                          yes_mid=0.55)
    ev = mon.update("NOFALLBACK", ka, pa)
    assert len(ev) == 1
    assert ev[0]["kalshi_mid"] == pytest.approx(0.50)
    assert ev[0]["poly_mid"] == pytest.approx(0.55)
    assert ev[0]["deviation_cents"] == pytest.approx(-5.0, abs=1e-9)


# ---------- extract_kalshi_snapshot: falsy-zero liquidity ----------


def test_kalshi_zero_liquidity_swallowed_by_falsy_or():
    # yes_liquidity=0 is falsy -> the "liquidity" fallback (500) wins, so a
    # zero-liquidity book is reported with 500.0 of liquidity.
    mkt = {"ticker": "KXBTC-Z", "floor_strike": 100, "strike_type": "greater",
           "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
           "no_bid_dollars": 0.4, "no_ask_dollars": 0.6,
           "yes_liquidity": 0, "no_liquidity": 0, "liquidity": 500}
    s = B.extract_kalshi_snapshot(mkt)
    assert s is not None
    assert s.yes_liquidity == 500.0
    assert s.no_liquidity == 500.0


def test_kalshi_zero_liquidity_without_fallback_becomes_none():
    # With no fallback key the zero is dropped entirely: the snapshot
    # carries None, not 0.0.
    mkt = {"ticker": "KXBTC-Z2", "floor_strike": 100, "strike_type": "greater",
           "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.6,
           "no_bid_dollars": 0.4, "no_ask_dollars": 0.6,
           "yes_liquidity": 0, "no_liquidity": 0}
    s = B.extract_kalshi_snapshot(mkt)
    assert s is not None
    assert s.yes_liquidity is None
    assert s.no_liquidity is None


# ---------- extract_poly_snapshot: long flag, one-sided quote ----------


def test_poly_long_flag_overrides_side_type():
    # long=True short-circuits the marketSideType check: a NO-typed side
    # with long=True is classified as YES.
    pm = {"slug": "btc-up", "assetPriceTerms": {"strike": 100},
          "marketSides": [{"long": True, "marketSideType": "NO",
                           "price": 0.6}]}
    s = B.extract_poly_snapshot(pm)
    assert s is not None
    assert s.yes_mid == pytest.approx(0.6)
    assert s.no_mid == pytest.approx(0.4)


def test_poly_bid_only_quote_degenerates_no_book():
    # No marketSides, bestBidQuote only: yes_ask stays None while the NO
    # book collapses to a single price (no_bid == no_ask == 1 - bid).
    pm = {"slug": "btc-one", "assetPriceTerms": {"strike": 100},
          "bestBidQuote": {"value": 0.4}}
    s = B.extract_poly_snapshot(pm)
    assert s is not None
    assert s.yes_bid == pytest.approx(0.4)
    assert s.yes_ask is None
    assert s.yes_mid == pytest.approx(0.4)
    assert s.no_bid == pytest.approx(0.6)
    assert s.no_ask == pytest.approx(0.6)
    # The degenerate book cannot form a within-venue box (yes_ask None).
    assert B.check_within_venue_box(s) is None


# ---------- are_resolutions_equivalent: asset-list asymmetry ----------


def test_resolution_equivalence_doge_asymmetry():
    # DOGE is extractable (asset list) but absent from the equivalence
    # list: same-asset DOGE pair -> False, while a mixed DOGE+BTC pair
    # passes via the OR on the BTC side.
    d1 = snap("kalshi", "KXDOGE15M-1", 1, yb=0.4, ya=0.6, nb=0.4, na=0.6,
              asset="DOGE")
    d2 = snap("polymarket_us", "doge-down-15m", 1, yb=0.4, ya=0.6,
              nb=0.4, na=0.6, asset="DOGE")
    btc = snap("polymarket_us", "btc-down-15m", 1, yb=0.4, ya=0.6,
               nb=0.4, na=0.6, asset="BTC")
    assert B.are_resolutions_equivalent(d1, d2) is False
    assert B.are_resolutions_equivalent(d1, btc) is True


# ---------- check_cross_venue_box: tie noise, expiry blindness ----------


def test_cross_venue_combo_tie_broken_by_one_ulp():
    # Symmetric mirrored books: long (yes,no) and short (no,yes) are both
    # mathematically 10.0c. The short edge (0.55+0.55-1) rounds UP to
    # 10.000000000000009 while the long edge (1-(0.45+0.45)) rounds DOWN
    # to 9.999999999999998, so the SHORT box wins the tie.
    a = snap("kalshi", "KA", 1, yb=0.35, ya=0.45, nb=0.55, na=0.65)
    b = snap("polymarket_us", "PB", 1, yb=0.55, ya=0.65, nb=0.35, na=0.45)
    assert ((1.0 - (0.45 + 0.45)) * 100.0) == 9.999999999999998
    assert (((0.55 + 0.55) - 1.0) * 100.0) == 10.000000000000009
    opp = B.check_cross_venue_box(a, b)
    assert opp is not None
    assert (opp.side_a, opp.side_b) == ("no", "yes")
    assert repr(opp.edge_cents) == "10.000000000000009"


def test_cross_venue_primitive_ignores_expiry():
    # The primitive never looks at expiry_ts: snapshots one YEAR apart
    # still pair (only find_cross_venue_boxes filters expiry).
    t0 = 1_800_000_000.0
    a = snap("kalshi", "KA2", 1, yb=0.20, ya=0.30, nb=0.70, na=0.80,
             expiry=t0)
    b = snap("polymarket_us", "PB2", 1, yb=0.80, ya=0.90, nb=0.10, na=0.20,
             expiry=t0 + 31_536_000.0)
    opp = B.check_cross_venue_box(a, b)
    assert opp is not None
    assert opp.edge_cents > B.MIN_BOX_EDGE_CENTS


# ---------- find_cross_venue_boxes: boundary and filter asymmetries ----------


def _kalshi_raw(ticker, strike, close_time=None):
    d = {"ticker": ticker, "floor_strike": strike, "strike_type": "greater",
         "yes_bid_dollars": 0.20, "yes_ask_dollars": 0.30,
         "no_bid_dollars": 0.70, "no_ask_dollars": 0.80}
    if close_time is not None:
        d["close_time"] = close_time
    return d


def _poly_raw(strike, winend=None, symbol="BTC", slug="p-test"):
    apt = {"strike": strike}
    if winend is not None:
        apt["windowEnd"] = winend
    apt["asset"] = {"symbol": symbol}
    return {"slug": slug, "assetPriceTerms": apt,
            "marketSides": [{"marketSideType": "YES", "price": 0.8},
                            {"marketSideType": "NO", "price": 0.2}]}


def test_find_cross_expiry_exactly_at_limit_allowed():
    # abs(diff) == max_expiry_diff_s is NOT filtered (strict >).
    ks = [_kalshi_raw("KXBTC-E1", 100, close_time="2027-01-01T00:00:00Z")]
    ps = [_poly_raw(100, "2027-01-01T00:02:00Z")]  # exactly 120s later
    opps = B.find_cross_venue_boxes(ks, ps, max_expiry_diff_s=120.0)
    assert len(opps) == 1


def test_find_cross_none_expiry_tolerated():
    # A snapshot with no parseable expiry pairs with one that has one,
    # regardless of the actual gap (the filter needs BOTH non-None).
    ks = [_kalshi_raw("KXBTC-E2", 100, close_time="2027-01-01T00:00:00Z")]
    ps = [_poly_raw(100, winend=None)]
    assert len(B.find_cross_venue_boxes(ks, ps, max_expiry_diff_s=120.0)) == 1


def test_find_cross_empty_asset_skips_mismatch_filter():
    # The mismatch filter requires BOTH assets truthy: an assetless Kalshi
    # ticker (no symbol substring) pairs with a BTC Polymarket market.
    ks = [_kalshi_raw("KXWEIRD-E3", 100, close_time="2027-01-01T00:00:00Z")]
    ps = [_poly_raw(100, "2027-01-01T00:00:00Z")]
    opps = B.find_cross_venue_boxes(ks, ps)
    assert len(opps) == 1
    assert opps[0].venue_a == "kalshi"
    assert opps[0].venue_b == "polymarket_us"


# ---------- net_cross_venue_edge_cents: contracts pathologies ----------


def _firing_opp():
    return B.BoxOpportunity(
        venue_a="kalshi", venue_b="polymarket_us",
        market_a_id="KXBTC15M-X", market_b_id="btc-x", strike=1.0,
        side_a="yes", side_b="no", price_a=0.3, price_b=0.3,
        total_cost=0.6, edge_cents=40.0, box_type="cross_venue",
        resolution_equiv=True,
    )


def test_net_edge_zero_contracts_silently_drops_fees():
    # contracts=0 with TAKER legs: the fees compute to zero and the
    # max(contracts, 1e-9) guard hides the division - the function
    # returns the GROSS edge instead of erroring.
    opp = _firing_opp()
    gross = B.net_cross_venue_edge_cents(
        opp, contracts=1.0, maker_a=False, maker_b=False)
    zero = B.net_cross_venue_edge_cents(
        opp, contracts=0.0, maker_a=False, maker_b=False)
    assert gross < opp.edge_cents  # taker fees bite at 1 contract
    assert zero == opp.edge_cents  # ...and vanish entirely at 0


def test_net_edge_negative_contracts_catastrophic():
    # Negative sizes are unvalidated: the returned per-contract net edge
    # explodes to a ~1e11-cent magnitude (pinned by inequality, not exact
    # value, to stay decoupled from fees.py internals).
    opp = _firing_opp()
    net = B.net_cross_venue_edge_cents(
        opp, contracts=-5.0, maker_a=False, maker_b=False)
    assert net < -1e9
    assert abs(net) > 1e9 * abs(opp.edge_cents)


# ---------- scan_all_venues_for_boxes: None-vs-empty contract ----------


def test_scan_all_empty_list_supplied_skips_client():
    class Boom:
        def get_markets(self, **kw):
            raise AssertionError("client must not be called when "
                                 "kalshi_markets is supplied")

    # An empty list counts as "supplied" (the check is `is None`).
    out = B.scan_all_venues_for_boxes(kalshi_client=Boom(), kalshi_markets=[])
    assert out == []
    # All-None inputs degrade to an empty scan without crashing.
    assert B.scan_all_venues_for_boxes() == []


# ---------- format_opportunity: negative strike, diff-res label ----------


def test_format_negative_strike_and_diff_res():
    opp = B.BoxOpportunity(
        venue_a="kalshi", venue_b="kalshi", market_a_id="A", market_b_id="A",
        strike=-50000.0, side_a="yes", side_b="no", price_a=0.4, price_b=0.4,
        total_cost=0.8, edge_cents=20.0, box_type="within_venue",
        resolution_equiv=False,
    )
    out = B.format_opportunity(opp)
    assert "strike=-50,000" in out
    assert "[diff-res]" in out


# ---------- module truth for the stale-red gap45-16 inputs ----------


class TestModuleTruthForStaleRedInputs:
    """The module has NO crossed-book, [0,1] range, or asset validation.

    gap45-16's TestCrossedInvalidRejected asserts these return None, but
    its own comments describe the opportunities the module actually
    reports, and those assertions are RED at HEAD (verified via the
    locked runner before this file was written: 3 failed / 24
    deselected). Here the TRUE behavior is pinned so the contract is on
    record; remediation is out of scope for this test-only audit.
    """

    def test_within_venue_crossed_book_still_fires(self):
        # yes_bid 0.53 > yes_ask 0.47, no_bid 0.51 > no_ask 0.49: a 4c
        # "long box" on a crossed book. Both edges are bit-identical and
        # the long box wins the >= tie.
        s = snap("kalshi", "CROSSED", 1, yb=0.53, ya=0.47, nb=0.51, na=0.49)
        opp = B.check_within_venue_box(s)
        assert opp is not None
        assert opp.edge_cents == pytest.approx(4.0, abs=1e-9)
        assert opp.total_cost == pytest.approx(0.96)

    def test_within_venue_out_of_range_prices_still_fire(self):
        # yes_bid=1.20 with no_ask=0.00: a 20c short box on out-of-range
        # prices.
        s = snap("kalshi", "OOR", 1, yb=1.20, ya=0.90, nb=0.00, na=0.10)
        opp = B.check_within_venue_box(s)
        assert opp is not None
        assert opp.edge_cents == pytest.approx(20.0, abs=1e-9)

    def test_cross_venue_out_of_range_prices_still_fire(self):
        a = snap("kalshi", "OORA", 1, yb=1.20, ya=0.99, nb=0.00, na=0.99)
        b = snap("polymarket_us", "OORB", 1, yb=0.00, ya=0.00, nb=0.00,
                 na=0.00)
        opp = B.check_cross_venue_box(a, b)
        assert opp is not None

    def test_cross_venue_mismatched_assets_fire_at_primitive(self):
        # BTC vs XRP with equal strikes: the primitive has no asset check
        # (only find_cross_venue_boxes filters), so a 58c (no,yes) long
        # box is reported.
        ka = B.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-TEST", "floor_strike": 95000.0,
            "strike_type": "greater",
            "yes_bid_dollars": 0.40, "yes_ask_dollars": 0.42,
            "no_bid_dollars": 0.00, "no_ask_dollars": 0.02})
        pb = B.extract_poly_snapshot({
            "slug": "cpc-xrp-updown-15m-test",
            "assetPriceTerms": {"strike": 95000.0,
                                "asset": {"symbol": "XRP"}},
            "marketSides": [{"marketSideType": "YES", "price": 0.40}]})
        assert ka is not None and pb is not None
        assert ka.asset == "BTC" and pb.asset == "XRP"
        opp = B.check_cross_venue_box(ka, pb)
        assert opp is not None
        assert (opp.side_a, opp.side_b) == ("no", "yes")
        assert opp.edge_cents == pytest.approx(58.0, abs=1e-9)
