"""Unit tests for box_arbitrage.py (DRY, pure fixtures, no network/keys/services).

Covers the public surface: BoxOpportunity, MarketSnapshot, extract_kalshi_snapshot,
extract_poly_snapshot, check_within_venue_box, check_cross_venue_box, plus the
scan/find helpers, format_opportunity, net_cross_venue_edge_cents and
CrossVenueSpreadMonitor (the T17-44 real-time spread monitor).

All fixtures are pure dict/dataclass inputs; the only module import is the tool
itself (and fees, lazily, inside net_cross_venue_edge_cents). No network, no
API keys, no services. Kalshi/polymarket payloads are hand-built dicts in the
shapes the extractors document.

Pinned observed behavior (not waivered, not fixed - audit scope):
  * extract_kalshi_snapshot({}) returns an empty snapshot (market_id "", strike
    0.0, all prices None) rather than None; only exceptions return None.
  * Kalshi NO prices are NOT complemented by default (config.NO_PRICE_IS_COMPLEMENT
    is False in the test env); the complement synthesis only happens when that
    config flag is set.
  * extract_poly_snapshot derives NO as the complement of YES whenever YES is
    quoted, IGNORING a NO price in marketSides (YES 0.40 / NO 0.55 input yields
    NO 0.60). Consequence: a within-venue polymarket_us box is mathematically
    impossible from a consistent book (long cost >= 1, short revenue <= 1), so
    scan_polymarket_for_boxes only fires on inconsistent inputs it can still
    build - pinned as observed.
  * extract_poly_snapshot never reads liquidity, so find_cross_venue_boxes'
    max_contracts = min(kalshi liqs) only - poly depth is ignored.
  * check_cross_venue_box has no asset filter (only find_cross_venue_boxes
    does); strike tolerance is exactly 1% (0.01 * max(strike, 1)).
  * CrossVenueSpreadMonitor.update: a flag appends BOTH the flagged event (with
    notional fields) and a plain observation; cooldown suppresses flags but
    still records the observation; get_stats counts observations too; get_history
    `since` is strict (>). monitor_cross_venue_spreads passes the ASSET as the
    market_id (not a venue-strike composite).
  * scan_all_venues_for_boxes fetches TWO kalshi series (KXBTC15M, KXETH15M)
    and takes poly only from a client (no polymarket_markets parameter).
"""

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TOOL = ROOT / "box_arbitrage.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "box_arbitrage_gap100_08", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = _load_tool()


# ---------------------------------------------------------------- helpers


def kalshi_raw(**over):
    """A Kalshi market dict with a realistic 'greater' strike book."""
    base = {
        "ticker": "KXBTC15M-260101120000",
        "strike_type": "greater",
        "floor_strike": 100000,
        "yes_bid_dollars": 0.40,
        "yes_ask_dollars": 0.45,
        "no_bid_dollars": 0.55,
        "no_ask_dollars": 0.58,  # consistent book (ask > bid)
        "close_time": "2026-10-01T12:00:00Z",
    }
    base.update(over)
    return base


def poly_raw(**over):
    """A Polymarket US market dict with a YES/NO marketSides book."""
    base = {
        "slug": "btc-up-100k",
        "assetPriceTerms": {
            "strike": 100000,
            "windowEnd": "2026-10-01T12:00:00Z",
            "asset": {"symbol": "BTC"},
        },
        "marketSides": [
            {"marketSideType": "YES", "price": 0.42},
            {"marketSideType": "NO", "price": 0.58},
        ],
    }
    base.update(over)
    return base


def snap(venue, market_id, strike, yes_bid=None, yes_ask=None,
         no_bid=None, no_ask=None, yes_mid=None, no_mid=None):
    return m.MarketSnapshot(
        venue=venue, market_id=market_id, strike=strike,
        yes_bid=yes_bid, yes_ask=yes_ask, no_bid=no_bid, no_ask=no_ask,
        yes_mid=yes_mid, no_mid=no_mid,
    )


# ------------------------------------------------------------ dataclasses


def test_box_opportunity_and_market_snapshot_are_dataclasses():
    import dataclasses
    assert dataclasses.is_dataclass(m.BoxOpportunity)
    assert dataclasses.is_dataclass(m.MarketSnapshot)
    # MarketSnapshot defaults: optional prices/mids None, timestamp 0.0
    s = m.MarketSnapshot(venue="kalshi", market_id="X", strike=1.0)
    assert s.yes_bid is None and s.yes_ask is None
    assert s.timestamp == 0.0 and s.asset == "" and s.expiry_ts is None
    # BoxOpportunity max_contracts/notes optional
    o = m.BoxOpportunity(
        venue_a="a", venue_b="b", market_a_id="ma", market_b_id="mb",
        strike=1.0, side_a="yes", side_b="no", price_a=0.4, price_b=0.4,
        total_cost=0.8, edge_cents=20.0, box_type="cross_venue",
        resolution_equiv=True)
    assert o.notes == "" and o.max_contracts is None


# ------------------------------------------------------------ kalshi extract


def test_extract_kalshi_snapshot_dollars_and_mids():
    s = m.extract_kalshi_snapshot(kalshi_raw())
    assert s.venue == "kalshi"
    assert s.market_id == "KXBTC15M-260101120000"
    assert s.strike == 100000.0
    assert (s.yes_bid, s.yes_ask, s.no_bid, s.no_ask) == (0.40, 0.45, 0.55, 0.58)
    assert s.yes_mid == pytest.approx(0.425)
    assert s.no_mid == pytest.approx(0.565)  # (0.55+0.58)/2, consistent book
    assert s.asset == "BTC"
    assert s.expiry_ts == pytest.approx(
        datetime.fromisoformat("2026-10-01T12:00:00+00:00").timestamp())


def test_extract_kalshi_snapshot_cents_fallback():
    # cents keys (no _dollars suffix) are divided by 100
    s = m.extract_kalshi_snapshot({
        "ticker": "KXBTC15M-X", "floor_strike": 50000,
        "yes_bid": 30, "yes_ask": 40, "no_bid": 60, "no_ask": 70,
    })
    assert (s.yes_bid, s.yes_ask, s.no_bid, s.no_ask) == (0.30, 0.40, 0.60, 0.70)
    assert s.yes_mid == pytest.approx(0.35)
    assert s.no_mid == pytest.approx(0.65)


def test_extract_kalshi_snapshot_single_side_stays_none():
    # NO_PRICE_IS_COMPLEMENT is False by default: a missing side stays None,
    # it is not synthesized into a complement book.
    s = m.extract_kalshi_snapshot({
        "ticker": "KXBTC15M-Y", "floor_strike": 100,
        "yes_bid_dollars": 0.30, "yes_ask_dollars": 0.35,
    })
    assert s.no_bid is None and s.no_ask is None and s.no_mid is None
    assert s.yes_mid == pytest.approx(0.325)


def test_extract_kalshi_snapshot_complement_when_config_enabled(monkeypatch):
    monkeypatch.setattr(m.config, "NO_PRICE_IS_COMPLEMENT", True)
    s = m.extract_kalshi_snapshot({
        "ticker": "KXBTC15M-Y", "floor_strike": 100,
        "yes_bid_dollars": 0.30, "yes_ask_dollars": 0.35,
    })
    # no_mid = 1 - yes_mid; no_bid = 1 - yes_ask; no_ask = 1 - yes_bid
    assert s.no_mid == pytest.approx(1.0 - 0.325)
    assert s.no_bid == pytest.approx(1.0 - 0.35)
    assert s.no_ask == pytest.approx(1.0 - 0.30)


@pytest.mark.parametrize("ticker,expected", [
    ("KXBTC15M-1", "BTC"),
    ("KXETH15M-1", "ETH"),
    ("KXSOL15M-1", "SOL"),
    ("KXXRP15M-1", "XRP"),
    ("KXDOGE15M-1", "DOGE"),
    ("KXBTCETH15M-1", "BTC"),  # first match wins
    ("XYZ-1", ""),
])
def test_extract_kalshi_snapshot_asset_detection(ticker, expected):
    s = m.extract_kalshi_snapshot({
        "ticker": ticker, "floor_strike": 100,
        "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.5,
        "no_bid_dollars": 0.5, "no_ask_dollars": 0.6,
    })
    assert s.asset == expected


def test_extract_kalshi_snapshot_expiry_parse_and_malformed():
    good = m.extract_kalshi_snapshot(kalshi_raw())
    assert good.expiry_ts == pytest.approx(
        datetime.fromisoformat("2026-10-01T12:00:00+00:00").timestamp())
    # expiration_time is an alternate key
    alt = m.extract_kalshi_snapshot({
        "ticker": "X", "floor_strike": 1,
        "expiration_time": "2026-10-01T12:00:00Z",
    })
    assert alt.expiry_ts == pytest.approx(
        datetime.fromisoformat("2026-10-01T12:00:00+00:00").timestamp())
    # unparseable expiry -> None, not an exception
    bad = m.extract_kalshi_snapshot(kalshi_raw(close_time="not-a-date"))
    assert bad.expiry_ts is None


def test_extract_kalshi_snapshot_liquidity_fallback():
    s = m.extract_kalshi_snapshot(kalshi_raw(
        yes_liquidity=1500, liquidity=999))  # no_liquidity absent -> "liquidity"
    assert s.yes_liquidity == 1500.0
    assert s.no_liquidity == 999.0  # no_liquidity or liquidity fallback
    # neither key present -> None
    s2 = m.extract_kalshi_snapshot(kalshi_raw())
    assert s2.yes_liquidity is None and s2.no_liquidity is None


def test_extract_kalshi_snapshot_malformed_returns_none():
    # floor_strike not numeric -> float() raises inside the try -> None
    assert m.extract_kalshi_snapshot(
        {"ticker": "X", "floor_strike": "abc"}) is None


def test_extract_kalshi_snapshot_empty_dict_returns_empty_snapshot():
    # Boundary: {} does NOT raise and does NOT return None - it yields an
    # empty snapshot (pinned observed behavior, candidate robustness gap).
    s = m.extract_kalshi_snapshot({})
    assert isinstance(s, m.MarketSnapshot)
    assert s.market_id == "" and s.strike == 0.0
    assert s.yes_bid is None and s.yes_ask is None
    assert s.no_bid is None and s.no_ask is None
    assert s.yes_mid is None and s.no_mid is None
    assert s.asset == "" and s.expiry_ts is None


# ------------------------------------------------------------ poly extract


def test_extract_poly_snapshot_quotes_override_and_complement():
    p = poly_raw(
        marketSides=[
            {"marketSideType": "YES", "price": 0.42},
            {"marketSideType": "NO", "price": 0.58},
        ],
        bestBidQuote={"value": 0.41},
        bestAskQuote={"value": 0.43},
    )
    s = m.extract_poly_snapshot(p)
    assert s.venue == "polymarket_us"
    assert s.market_id == "btc-up-100k"
    assert s.strike == 100000.0
    # bid/ask quotes override the midpoint price
    assert (s.yes_bid, s.yes_ask) == (0.41, 0.43)
    # NO is derived as the complement: no_bid = 1 - yes_ask, no_ask = 1 - yes_bid
    assert s.no_bid == pytest.approx(1.0 - 0.43)
    assert s.no_ask == pytest.approx(1.0 - 0.41)
    assert s.yes_mid == pytest.approx(0.42)
    assert s.no_mid == pytest.approx(1.0 - 0.42)
    assert s.asset == "BTC"
    assert s.expiry_ts == pytest.approx(
        datetime.fromisoformat("2026-10-01T12:00:00+00:00").timestamp())


def test_extract_poly_snapshot_no_quotes_derives_complement():
    # No bid/ask quotes: yes_bid/yes_ask = the YES price; NO is derived from
    # YES, so an input NO price of 0.55 is IGNORED and replaced by 0.60.
    p = poly_raw(
        marketSides=[
            {"marketSideType": "YES", "price": 0.40},
            {"marketSideType": "NO", "price": 0.55},
        ],
    )
    s = m.extract_poly_snapshot(p)
    assert (s.yes_bid, s.yes_ask) == (0.40, 0.40)
    assert s.no_bid == pytest.approx(0.60)   # 1 - yes_ask
    assert s.no_ask == pytest.approx(0.60)   # 1 - yes_bid
    assert s.no_mid == pytest.approx(0.60)   # 1 - yes_mid
    # Pinned observed behavior: the marketSides NO price is not used when YES
    # is quoted. Consequence: a consistent poly book can never form a
    # within-venue box (long cost >= 1, short revenue <= 1).
    assert m.check_within_venue_box(s) is None


def test_extract_poly_snapshot_strike_fallback_priceToBeat():
    p = poly_raw(
        assetPriceTerms={"priceToBeat": 200000,
                         "asset": {"symbol": "SOL"}},
        marketSides=[{"marketSideType": "YES", "price": 0.5}],
    )
    s = m.extract_poly_snapshot(p)
    assert s.strike == 200000.0
    assert s.asset == "SOL"


def test_extract_poly_snapshot_asset_fallback_slug():
    # No asset.symbol in assetPriceTerms -> slug scan
    p = poly_raw(
        slug="sol-down-200k",
        assetPriceTerms={"strike": 200000},
        marketSides=[{"marketSideType": "YES", "price": 0.5}],
    )
    s = m.extract_poly_snapshot(p)
    assert s.asset == "SOL"


def test_extract_poly_snapshot_expiry_windowEnd():
    p = poly_raw(
        assetPriceTerms={
            "strike": 100000,
            "windowEnd": "2026-11-01T00:00:00Z",
            "asset": {"symbol": "ETH"},
        },
    )
    s = m.extract_poly_snapshot(p)
    assert s.expiry_ts == pytest.approx(
        datetime.fromisoformat("2026-11-01T00:00:00+00:00").timestamp())
    assert s.asset == "ETH"


def test_extract_poly_snapshot_no_only_leaves_yes_none():
    # NO-only market: no YES side -> yes_* all None, NO carries the price.
    p = poly_raw(
        marketSides=[{"marketSideType": "NO", "price": 0.60}],
    )
    s = m.extract_poly_snapshot(p)
    assert s.yes_bid is None and s.yes_ask is None and s.yes_mid is None
    assert (s.no_bid, s.no_ask, s.no_mid) == (0.60, 0.60, 0.60)
    assert m.check_within_venue_box(s) is None  # missing YES


def test_extract_poly_snapshot_malformed_returns_none():
    # assetPriceTerms.strike non-numeric -> float() raises -> None
    p = poly_raw(assetPriceTerms={"strike": "abc"})
    assert m.extract_poly_snapshot(p) is None


# ------------------------------------------------------------ within-venue


def test_check_within_venue_long_box():
    # asks sum < 1 -> long box at the asks
    s = m.MarketSnapshot(
        venue="kalshi", market_id="KXBTC15M-T", strike=100000,
        yes_bid=0.40, yes_ask=0.45, no_bid=0.55, no_ask=0.52)
    o = m.check_within_venue_box(s)
    assert o is not None
    assert o.box_type == "within_venue"
    assert o.venue_a == o.venue_b == "kalshi"
    assert o.market_a_id == o.market_b_id == "KXBTC15M-T"
    assert (o.side_a, o.side_b) == ("yes", "no")
    assert (o.price_a, o.price_b) == (0.45, 0.52)  # asks, not bids
    assert o.total_cost == pytest.approx(0.97)
    assert o.edge_cents == pytest.approx(3.0, abs=1e-9)
    assert o.resolution_equiv is True  # same venue = same resolution


def test_check_within_venue_short_box():
    # bids sum > 1 -> short box at the bids
    s = m.MarketSnapshot(
        venue="polymarket_us", market_id="X", strike=100,
        yes_bid=0.55, yes_ask=0.60, no_bid=0.50, no_ask=0.55)
    o = m.check_within_venue_box(s)
    assert o is not None
    assert (o.price_a, o.price_b) == (0.55, 0.50)  # bids
    assert o.total_cost == pytest.approx(1.05)
    assert o.edge_cents == pytest.approx(5.0, abs=1e-9)


def test_check_within_venue_picks_longer_edge():
    # Both sides profitable; the larger edge wins (long 3c vs short -5c here,
    # and a short-wins case below).
    long_win = m.MarketSnapshot(
        venue="kalshi", market_id="A", strike=1,
        yes_bid=0.40, yes_ask=0.45, no_bid=0.55, no_ask=0.52)
    o_long = m.check_within_venue_box(long_win)
    assert o_long.edge_cents == pytest.approx(3.0, abs=1e-9)
    assert (o_long.price_a, o_long.price_b) == (0.45, 0.52)

    short_win = m.MarketSnapshot(
        venue="kalshi", market_id="B", strike=1,
        yes_bid=0.55, yes_ask=0.60, no_bid=0.50, no_ask=0.55)
    o_short = m.check_within_venue_box(short_win)
    assert o_short.edge_cents == pytest.approx(5.0, abs=1e-9)
    assert (o_short.price_a, o_short.price_b) == (0.55, 0.50)


def test_check_within_venue_tie_picks_long():
    # long_edge == short_edge (cost + revenue == 2) -> '>=' picks the LONG box
    s = m.MarketSnapshot(
        venue="kalshi", market_id="T", strike=1,
        yes_bid=0.70, yes_ask=0.30, no_bid=0.70, no_ask=0.30)
    o = m.check_within_venue_box(s)
    assert o is not None
    assert o.edge_cents == pytest.approx(40.0, abs=1e-9)
    assert (o.price_a, o.price_b) == (0.30, 0.30)  # long/ask side


def test_check_within_venue_below_threshold_returns_none():
    # best edge 0.0c (asks sum exactly 1.0) <= MIN_BOX_EDGE_CENTS (0.5)
    s = m.MarketSnapshot(
        venue="kalshi", market_id="T", strike=1,
        yes_bid=0.49, yes_ask=0.50, no_bid=0.49, no_ask=0.50)
    assert m.check_within_venue_box(s) is None
    # just above the 0.5c threshold fires
    s2 = m.MarketSnapshot(
        venue="kalshi", market_id="T2", strike=1,
        yes_bid=0.49, yes_ask=0.495, no_bid=0.49, no_ask=0.495)
    o = m.check_within_venue_box(s2)
    assert o is not None and o.edge_cents == pytest.approx(1.0, abs=1e-9)


@pytest.mark.parametrize("missing", [
    "yes_ask", "no_ask", "yes_bid", "no_bid",
])
def test_check_within_venue_missing_prices_returns_none(missing):
    kwargs = dict(yes_bid=0.40, yes_ask=0.45, no_bid=0.55, no_ask=0.52)
    kwargs[missing] = None
    s = m.MarketSnapshot(venue="kalshi", market_id="X", strike=1, **kwargs)
    assert m.check_within_venue_box(s) is None


# ------------------------------------------------------------ cross-venue


def test_check_cross_venue_long_box():
    # kalshi YES ask + poly NO ask = 0.82 -> 18c cross box
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    o = m.check_cross_venue_box(ka, pa)
    assert o is not None
    assert o.box_type == "cross_venue"
    assert (o.venue_a, o.venue_b) == ("kalshi", "polymarket_us")
    assert (o.market_a_id, o.market_b_id) == ("KXBTC15M-A", "BTC-100k")
    assert (o.side_a, o.side_b) == ("yes", "no")
    assert (o.price_a, o.price_b) == (0.42, 0.40)  # asks
    assert o.total_cost == pytest.approx(0.82)
    assert o.edge_cents == pytest.approx(18.0, abs=1e-9)
    assert o.resolution_equiv is True  # BTC on either side


def test_check_cross_venue_short_box():
    # bids sum > 1: kalshi YES bid + poly YES bid reversed side pairing
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.55, yes_ask=0.60, no_bid=0.45, no_ask=0.50)
    o = m.check_cross_venue_box(ka, pa)
    assert o is not None
    assert o.edge_cents == pytest.approx(5.0, abs=1e-9)
    assert (o.price_a, o.price_b) == (0.60, 0.45)  # bids, short side
    assert o.box_type == "cross_venue"


def test_check_cross_venue_strike_tolerance_boundary():
    # tolerance is exactly 1% of max(strike, 1): 99000 vs 100000 (diff 1000)
    # is accepted; 98000 (diff 2000) is rejected.
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    at_1pct = snap("polymarket_us", "BTC-99000", 99000,
                   yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    assert m.check_cross_venue_box(ka, at_1pct) is not None
    beyond = snap("polymarket_us", "BTC-98000", 98000,
                  yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    assert m.check_cross_venue_box(ka, beyond) is None


def test_check_cross_venue_missing_prices_returns_none():
    # No prices at all on one side -> no combination can be priced
    empty = snap("kalshi", "KXBTC15M-C", 100000)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    assert m.check_cross_venue_box(empty, pa) is None
    # Poly bids missing but asks high on both sides: every long costs >= 1 and
    # every short needs the missing poly bid -> None.
    kh = snap("kalshi", "KXBTC15M-H", 100000,
              yes_bid=0.40, yes_ask=0.90, no_bid=0.55, no_ask=0.95)
    pa_nb = snap("polymarket_us", "BTC-100k", 100000,
                 yes_bid=None, yes_ask=0.62, no_bid=None, no_ask=0.40)
    assert m.check_cross_venue_box(kh, pa_nb) is None


def test_check_cross_venue_resolution_flag():
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    # check_resolution=False -> resolution_equiv False even for BTC
    o = m.check_cross_venue_box(ka, pa, check_resolution=False)
    assert o is not None and o.resolution_equiv is False
    # both non-crypto ids -> are_resolutions_equivalent False
    a2 = snap("kalshi", "AAA-100k", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    b2 = snap("polymarket_us", "BBB-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    o2 = m.check_cross_venue_box(a2, b2)
    assert o2 is not None and o2.resolution_equiv is False


def test_are_resolutions_equivalent_assets():
    ka = snap("kalshi", "KXBTC15M-A", 100000)
    assert m.are_resolutions_equivalent(
        ka, snap("polymarket_us", "BTC-100k", 100000)) is True
    assert m.are_resolutions_equivalent(
        ka, snap("polymarket_us", "ETH-100k", 100000)) is True
    assert m.are_resolutions_equivalent(
        snap("kalshi", "SOL-X", 1), snap("polymarket_us", "p", 1)) is True
    # neither side mentions BTC/ETH/SOL -> False
    assert m.are_resolutions_equivalent(
        snap("kalshi", "AAA-1", 1), snap("polymarket_us", "BBB-1", 1)) is False


# ------------------------------------------------------------ scanners


def test_scan_kalshi_for_boxes_filters_and_fires():
    markets = [
        kalshi_raw(ticker="KXBTC15M-1",
                   no_bid_dollars=0.50, no_ask_dollars=0.52),  # 0.45+0.52 fires
        {  # not "greater" -> skipped
            "ticker": "KXBTC15M-2", "strike_type": "less",
            "floor_strike": 100000, "yes_bid_dollars": 0.10,
            "yes_ask_dollars": 0.20, "no_bid_dollars": 0.80,
            "no_ask_dollars": 0.90,
        },
        {  # floor_strike None -> skipped
            "ticker": "KXBTC15M-3", "strike_type": "greater",
            "floor_strike": None, "yes_bid_dollars": 0.10,
            "yes_ask_dollars": 0.20, "no_bid_dollars": 0.80,
            "no_ask_dollars": 0.90,
        },
    ]
    opps = m.scan_kalshi_for_boxes(markets)
    assert len(opps) == 1
    assert opps[0].market_a_id == "KXBTC15M-1"
    assert opps[0].box_type == "within_venue"


def test_scan_polymarket_for_boxes_consistent_book_never_fires():
    # Pins the poly complement derivation: a consistent YES/NO book yields no
    # within-venue box (long >= 1, short <= 1), so the poly within-venue scan
    # is effectively dead for consistent quotes (observed, not fixed).
    markets = [poly_raw(
        marketSides=[
            {"marketSideType": "YES", "price": 0.40},
            {"marketSideType": "NO", "price": 0.60},
        ])]
    assert m.scan_polymarket_for_boxes(markets) == []


def test_find_cross_venue_boxes_matching_and_max_contracts():
    kalshi_markets = [kalshi_raw(
        yes_liquidity=500, no_liquidity=900)]
    poly_markets = [poly_raw(
        marketSides=[
            {"marketSideType": "YES", "price": 0.60},
            {"marketSideType": "NO", "price": 0.40},
        ],
        yes_liquidity=300,  # ignored: poly liquidity is not extracted
    )]
    opps = m.find_cross_venue_boxes(kalshi_markets, poly_markets)
    assert len(opps) == 1
    assert opps[0].box_type == "cross_venue"
    # max_contracts = min of POSITIVE liqs; poly liq is never extracted, so
    # only kalshi's 500/900 count -> 500 (observed gap: poly depth ignored)
    assert opps[0].max_contracts == 500.0


def test_find_cross_venue_boxes_expiry_and_asset_filters():
    kalshi_markets = [kalshi_raw(
        close_time="2026-10-01T12:00:00Z")]
    # matching expiry, same asset -> fires
    same = [poly_raw(
        assetPriceTerms={"strike": 100000, "windowEnd": "2026-10-01T12:00:00Z",
                         "asset": {"symbol": "BTC"}},
        marketSides=[{"marketSideType": "YES", "price": 0.60},
                     {"marketSideType": "NO", "price": 0.40}])]
    assert len(m.find_cross_venue_boxes(kalshi_markets, same)) == 1
    # expiry 12h later, max 120s -> filtered
    far = [poly_raw(
        assetPriceTerms={"strike": 100000, "windowEnd": "2026-10-02T00:00:00Z",
                         "asset": {"symbol": "BTC"}},
        marketSides=[{"marketSideType": "YES", "price": 0.60},
                     {"marketSideType": "NO", "price": 0.40}])]
    assert m.find_cross_venue_boxes(kalshi_markets, far, max_expiry_diff_s=120) == []
    # ...and it fires again when the limit is raised
    assert len(m.find_cross_venue_boxes(
        kalshi_markets, far, max_expiry_diff_s=200000)) == 1
    # asset mismatch (ETH vs BTC) -> filtered by the wrapper
    eth = [poly_raw(
        assetPriceTerms={"strike": 100000, "windowEnd": "2026-10-01T12:00:00Z",
                         "asset": {"symbol": "ETH"}},
        marketSides=[{"marketSideType": "YES", "price": 0.60},
                     {"marketSideType": "NO", "price": 0.40}])]
    assert m.find_cross_venue_boxes(kalshi_markets, eth) == []


def test_scan_all_venues_for_boxes_sorted_and_client_fetch():
    kalshi_markets = [kalshi_raw(
        yes_ask_dollars=0.42, no_ask_dollars=0.58)]  # within cost 1.00 -> no
    poly_markets = [poly_raw(
        marketSides=[{"marketSideType": "YES", "price": 0.60},
                     {"marketSideType": "NO", "price": 0.40}])]

    class FakeK:
        def __init__(self):
            self.calls = []

        def get_markets(self, series_ticker=None, status=None, limit=None):
            self.calls.append(series_ticker)
            # Two series are fetched (BTC + ETH); return the market only for
            # BTC so the pair is counted once.
            return kalshi_markets if series_ticker == "KXBTC15M" else []

    class FakeP:
        def get_events(self, limit=None):
            return [{"markets": poly_markets}]

    fk, fp = FakeK(), FakeP()
    opps = m.scan_all_venues_for_boxes(kalshi_client=fk, poly_client=fp)
    # documents the two-series fetch
    assert fk.calls == ["KXBTC15M", "KXETH15M"]
    assert len(opps) == 1
    assert opps[0].box_type == "cross_venue"
    # sorted by edge desc
    edges = [o.edge_cents for o in opps]
    assert edges == sorted(edges, reverse=True)


def test_scan_all_venues_for_boxes_bad_clients_do_not_raise():
    class BadK:
        def get_markets(self, **kw):
            raise RuntimeError("boom")

    class BadP:
        def get_events(self, limit=None):
            raise RuntimeError("boom")

    # both clients raise -> caught, logged, returns [] (no crash)
    assert m.scan_all_venues_for_boxes(
        kalshi_client=BadK(), poly_client=BadP()) == []
    # bad kalshi but good poly: poly within-venue only (0 for consistent book)
    class FakeP:
        def get_events(self, limit=None):
            return [{"markets": [poly_raw()]}]
    assert m.scan_all_venues_for_boxes(
        kalshi_client=BadK(), poly_client=FakeP()) == []


# ------------------------------------------------------------ format / net


def test_format_opportunity():
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    o = m.check_cross_venue_box(ka, pa)
    text = m.format_opportunity(o)
    assert "BOX [cross_venue]" in text
    assert "kalshi/polymarket_us" in text
    assert "strike=100,000" in text  # comma-formatted
    assert "yes@0.4200+no@0.4000" in text
    assert "edge=18.00c" in text
    assert "[equiv]" in text  # BTC pair
    # non-crypto pair -> diff-res
    a2 = snap("kalshi", "AAA-100k", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    b2 = snap("polymarket_us", "BBB-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    o2 = m.check_cross_venue_box(a2, b2)
    assert "[diff-res]" in m.format_opportunity(o2)


def test_net_cross_venue_edge_cents():
    ka = snap("kalshi", "KXBTC15M-A", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58)
    pa = snap("polymarket_us", "BTC-100k", 100000,
              yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
    o = m.check_cross_venue_box(ka, pa)
    edge = o.edge_cents
    # KXBTC15M kalshi maker fee is 0 and poly maker fee is not charged in this
    # path (poly maker leg fees 0.0) -> maker/maker nets to the raw edge.
    assert m.net_cross_venue_edge_cents(o) == pytest.approx(edge, abs=1e-9)
    # maker kalshi + taker poly: the poly taker fee is theta*p*(1-p) with the
    # poly price 0.40 -> 0.095*0.40*0.60 dollars = 2.28 cents.
    theta = float(getattr(m.config, "PM_TAKER_COEFFICIENT", 0.095))
    expected_taker_fee_c = theta * 0.40 * (1.0 - 0.40) * 100.0
    net = m.net_cross_venue_edge_cents(o, maker_a=True, maker_b=False)
    assert net == pytest.approx(edge - expected_taker_fee_c, abs=1e-9)
    # taker on both legs strictly reduces the edge
    assert m.net_cross_venue_edge_cents(o, maker_a=False, maker_b=False) < edge


# ------------------------------------------------------------ spread monitor


def test_monitor_update_flags_and_cooldown():
    mon = m.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "KXBTC15M", 100000,
              yes_bid=0.40, yes_ask=0.42, no_bid=0.55, no_ask=0.58,
              yes_mid=0.41)
    # poly bid/ask consistent with yes_mid 0.50 (0.48/0.52); poly 0.50 vs
    # implied 0.59 -> 9c deviation; |dev| equal on both sides -> else branch
    pa = snap("polymarket_us", "BTC-X", 100000,
              yes_bid=0.48, yes_ask=0.52, no_bid=0.48, no_ask=0.52,
              yes_mid=0.50)
    ev = mon.update("KXBTC15M", ka, pa)
    assert len(ev) == 1
    e = ev[0]
    assert e["market_id"] == "KXBTC15M"
    assert e["deviation_cents"] == pytest.approx(9.0)
    assert e["kalshi_mid"] == 0.41 and e["poly_mid"] == 0.50
    assert e["our_side"] in ("kalshi", "polymarket")  # tie: the two deviations
    # are the same expression (1-a-b)*100, so the side is float-epsilon-
    # dependent, not a stable contract - the magnitude is pinned instead
    assert e["notional_kalshi"] == 42.0   # round(kalshi yes_ask*100)
    assert e["notional_poly"] == 52.0     # round(poly yes_ask*100)
    # a flag appends the event AND a plain observation (double append)
    assert len(mon.get_history()) == 2
    # cooldown: second update within 60s -> no new flag, observation recorded
    ev2 = mon.update("KXBTC15M", ka, pa)
    assert ev2 == []
    assert len(mon.get_history()) == 3
    # a different market is not in cooldown -> flags
    ev3 = mon.update("OTHER", ka, pa)
    assert len(ev3) == 1


def test_monitor_update_small_deviation_no_flag():
    mon = m.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "K", 1, yes_bid=0.40, yes_ask=0.42, yes_mid=0.41)
    pa = snap("polymarket_us", "P", 1, yes_bid=0.57, yes_ask=0.59,
              yes_mid=0.58)  # poly 0.58 vs implied 0.59 -> 1c deviation
    ev = mon.update("M", ka, pa)
    assert ev == []
    # the observation is still recorded
    assert len(mon.get_history()) == 1


def test_monitor_update_missing_data_returns_empty():
    mon = m.CrossVenueSpreadMonitor()
    assert mon.update("M", None, None) == []
    # missing mids on one side -> []
    partial = m.MarketSnapshot(venue="kalshi", market_id="K", strike=1)
    pa = snap("polymarket_us", "P", 1, yes_bid=0.49, yes_ask=0.51, yes_mid=0.50)
    assert mon.update("M", partial, pa) == []


def test_monitor_get_history_and_stats():
    mon = m.CrossVenueSpreadMonitor()
    ka = snap("kalshi", "KXBTC15M", 100000,
              yes_bid=0.40, yes_ask=0.42, yes_mid=0.41)
    pa = snap("polymarket_us", "BTC-X", 100000,
              yes_bid=0.48, yes_ask=0.52, no_bid=0.48, no_ask=0.52,
              yes_mid=0.50)
    mon.update("AAA", ka, pa)
    mon.update("BBB", ka, pa)
    assert len(mon.get_history("AAA")) == 2  # event + observation
    assert len(mon.get_history()) == 4
    # since is strict (>)
    assert len(mon.get_history(since=0.0)) == 4
    assert mon.get_history(since=1e18) == []
    # stats count observations too; empty market -> zeros
    stats = mon.get_stats("AAA")
    assert stats["count"] == 2
    assert stats["min_deviation"] == pytest.approx(9.0)
    assert stats["max_deviation"] == pytest.approx(9.0)
    assert stats["avg_deviation"] == pytest.approx(9.0)
    assert mon.get_stats("NOPE") == {
        "count": 0, "min_deviation": 0, "max_deviation": 0,
        "avg_deviation": 0}


def test_monitor_cross_venue_spreads_groups_by_asset():
    # Pins: monitor_cross_venue_spreads passes the ASSET as market_id (not a
    # composite), filters kalshi to "greater" strikes, and flags deviations.
    kalshi_markets = [kalshi_raw(
        close_time="2026-10-01T12:00:00Z",
        yes_ask_dollars=0.42, no_ask_dollars=0.58)]
    poly_markets = [poly_raw(
        assetPriceTerms={"strike": 100000,
                         "windowEnd": "2026-10-01T12:00:00Z",
                         "asset": {"symbol": "BTC"}},
        marketSides=[{"marketSideType": "YES", "price": 0.50},
                     {"marketSideType": "NO", "price": 0.50}])]
    events = m.monitor_cross_venue_spreads(kalshi_markets, poly_markets)
    assert len(events) == 1
    assert events[0]["market_id"] == "BTC"  # asset, not a composite id
    assert events[0]["deviation_cents"] == pytest.approx(9.0)
    # kalshi "less" strikes are filtered out before grouping
    less = [dict(kalshi_raw(close_time="2026-10-01T12:00:00Z"),
                 strike_type="less")]
    assert m.monitor_cross_venue_spreads(less, poly_markets) == []