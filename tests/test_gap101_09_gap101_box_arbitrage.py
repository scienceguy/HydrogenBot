"""Extended audit tests for box_arbitrage.py (GAP101-09).

Scope: the six public symbols named in the task - BoxOpportunity,
MarketSnapshot, extract_kalshi_snapshot, extract_poly_snapshot,
check_within_venue_box, check_cross_venue_box - with emphasis on edge
behavior and malformed input. This supplements
tests/test_gap100_08_gap100_box_arbitrage.py; nothing here repeats that
file's cases.

DRY-only: pure dict/dataclass fixtures, monkeypatched module constants,
no network, no API keys, no services, no live DB.

Pinned GAPS (observed behavior, not fixed; production untouched):
  G3 check_within_venue_box evaluates a long box only when BOTH bids are
     present and a short box only when BOTH asks are present, so it drops a
     valid long box when bids are missing and a valid short box when asks
     are missing. The docstring's long/short definitions need only one side.
  G4 check_cross_venue_box applies the same per-venue requirement, so a valid
     long cross box is dropped when either venue lacks bids.
  G5 extract_kalshi_snapshot aborts (returns None) when a liquidity field is
     non-numeric, even though every price is valid.
  G6 extract_poly_snapshot aborts when a marketSide price is null or the
     marketSides key is null, even though a missing price key defaults to
     0.0 without aborting.
  G7 extract_kalshi_snapshot treats an invalid close_time as final: a valid
     expiration_time is not used as a fallback (only an empty close_time is).
  G8 extract_kalshi_snapshot treats a zero liquidity as absent, so it falls
     back to the generic liquidity key and can attribute the wrong value.
  G9 extract_poly_snapshot aborts when the live API's typed amount objects
     are used for strike/priceToBeat ({"value": ..., "currency": ...}), even
     though the API docs show that shape; float(dict) raises and drops the
     whole market.
  G10 extract_kalshi_snapshot ignores the current Kalshi expiry fields
     (latest_expiration_time / expected_expiration_time): it reads close_time
     then the removed expiration_time, so a payload carrying only the current
     fields yields expiry_ts None, and a non-empty close_time wins over
     latest_expiration_time (the trading stop is reported as expiration).

Pinned characterisations (NOT gaps):
  * a 0.0 dollar key beats a cents key (precedence is "is not None", not
    truthiness, in _to_d, unlike the liquidity fallback which uses truthiness)
  * equal bid/ask mids = bid; a crossed ask<bid book also mids at bid
  * a missing assetPriceTerms yields strike 0.0 and a slug-derived asset
  * multiple YES marketSides: the last one wins
  * an empty marketSides yields an all-None snapshot rather than None
  * edge == MIN_BOX_EDGE_CENTS returns None (the comparison is strict ">")
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path("/opt/HydrogenBot")
sys.path.insert(0, str(ROOT))

TOOL_PATH = ROOT / "box_arbitrage.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location(
        "box_arbitrage_gap101_09", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load_tool()


# ---------------------------------------------------------------- fixtures


def kalshi_raw(**over):
    """A Kalshi market dict with a realistic 'greater' strike book."""
    base = {
        "ticker": "KXBTC15M-260101120000",
        "strike_type": "greater",
        "floor_strike": 100000,
        "yes_bid_dollars": 0.40,
        "yes_ask_dollars": 0.45,
        "no_bid_dollars": 0.55,
        "no_ask_dollars": 0.58,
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


# --------------------------------------------------------------- dataclasses


class TestExtendedAudit:

    def test_box_opportunity_and_market_snapshot_field_contract(self):
        o = m.BoxOpportunity(
            venue_a="kalshi", venue_b="polymarket_us",
            market_a_id="ma", market_b_id="mb", strike=100000.0,
            side_a="yes", side_b="no", price_a=0.4, price_b=0.4,
            total_cost=0.8, edge_cents=20.0, box_type="cross_venue",
            resolution_equiv=True, max_contracts=12.5, notes="n")
        assert o.max_contracts == 12.5 and o.notes == "n"
        s = m.MarketSnapshot(
            venue="kalshi", market_id="M", strike=1.0, timestamp=123.0,
            asset="BTC", expiry_ts=456.0, yes_liquidity=1.0, no_liquidity=2.0)
        assert (s.timestamp, s.asset, s.expiry_ts) == (123.0, "BTC", 456.0)
        assert (s.yes_liquidity, s.no_liquidity) == (1.0, 2.0)

    # -------------------------------------------------- extract_kalshi_snapshot

    def test_kalshi_dollar_none_falls_back_to_cents(self):
        # _to_d falls back to the cents key when the dollar key is None.
        s = m.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-X", "floor_strike": 50000,
            "yes_bid_dollars": None, "yes_bid": 45,
            "yes_ask_dollars": None, "yes_ask": 50,
            "no_bid_dollars": None, "no_bid": 50,
            "no_ask_dollars": None, "no_ask": 55,
        })
        assert (s.yes_bid, s.yes_ask, s.no_bid, s.no_ask) == (
            0.45, 0.50, 0.50, 0.55)
        assert s.yes_mid == pytest.approx(0.475)
        assert s.no_mid == pytest.approx(0.525)

    def test_kalshi_dollar_zero_precedes_cents(self):
        # Characterisation, not a gap: _to_d uses "is not None", so a valid
        # 0.0 dollar price wins over a non-zero cents key.
        s = m.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-X", "floor_strike": 50000,
            "yes_bid_dollars": 0.0, "yes_bid": 45,
            "yes_ask_dollars": None, "yes_ask": 50,
            "no_bid_dollars": None, "no_bid": 50,
            "no_ask_dollars": None, "no_ask": 55,
        })
        assert s.yes_bid == 0.0
        assert s.yes_ask == 0.5
        assert s.yes_mid == pytest.approx(0.25)

    def test_kalshi_equal_bid_ask_mid_is_bid(self):
        # No spread: the "ask > bid" condition is false, so the mid falls to
        # the bid.
        s = m.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-X", "floor_strike": 100,
            "yes_bid_dollars": 0.40, "yes_ask_dollars": 0.40,
            "no_bid_dollars": 0.55, "no_ask_dollars": 0.60,
        })
        assert s.yes_mid == pytest.approx(0.40)
        assert s.no_mid == pytest.approx(0.575)

    def test_kalshi_crossed_book_mid_falls_to_bid(self):
        # Characterisation, not a gap: a crossed book (ask < bid) is not
        # rejected and its mid is the bid, not the (higher) ask.
        s = m.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-X", "floor_strike": 100,
            "yes_bid_dollars": 0.60, "yes_ask_dollars": 0.40,
            "no_bid_dollars": 0.55, "no_ask_dollars": 0.60,
        })
        assert s.yes_mid == pytest.approx(0.60)
        assert s.no_mid == pytest.approx(0.575)

    def test_kalshi_liquidity_parse_failure_aborts_snapshot(self):
        # GAP G5 (pinned, not fixed): a non-numeric liquidity string raises
        # inside the extractor's try, so the whole snapshot is discarded even
        # though every price is valid. Without the bad field it parses.
        bad = kalshi_raw(yes_liquidity="1,500")
        assert m.extract_kalshi_snapshot(bad) is None
        good = m.extract_kalshi_snapshot(kalshi_raw())
        assert good is not None and good.yes_bid == pytest.approx(0.40)

    def test_kalshi_bad_close_time_blocks_valid_expiration_time(self):
        # GAP G7 (pinned, not fixed): close_time wins the "or", so a non-empty
        # but unparseable close_time blocks a valid expiration_time. An empty
        # close_time does fall through (positive control).
        blocked = m.extract_kalshi_snapshot(kalshi_raw(
            close_time="not-a-date",
            expiration_time="2026-10-02T00:00:00Z"))
        assert blocked.expiry_ts is None
        fell_through = m.extract_kalshi_snapshot(kalshi_raw(
            close_time="",
            expiration_time="2026-10-02T00:00:00Z"))
        assert fell_through.expiry_ts == pytest.approx(
            datetime.fromisoformat(
                "2026-10-02T00:00:00+00:00").timestamp())

    def test_kalshi_floor_strike_zero_survives_as_zero(self):
        # Boundary: floor_strike 0 is not None, so the strike is kept (0.0)
        # and the snapshot is not discarded; the scanners filter on `is None`.
        s = m.extract_kalshi_snapshot({
            "ticker": "KXBTC15M-Z", "floor_strike": 0,
            "yes_bid_dollars": 0.4, "yes_ask_dollars": 0.5,
            "no_bid_dollars": 0.5, "no_ask_dollars": 0.6,
        })
        assert s is not None
        assert s.strike == 0.0
        assert s.yes_bid == pytest.approx(0.4)

    # -------------------------------------------------- extract_poly_snapshot

    def test_poly_null_side_price_aborts_snapshot(self):
        # GAP G6 (pinned, not fixed): a null side price raises inside the
        # extractor and drops the whole market, while a missing price key
        # defaults to 0.0 (see the next test).
        p = poly_raw(marketSides=[
            {"marketSideType": "YES", "price": None},
            {"marketSideType": "NO", "price": 0.60},
        ])
        assert m.extract_poly_snapshot(p) is None

    def test_poly_null_market_sides_key_aborts_snapshot(self):
        # GAP G6 (same defect, other key): an explicit null marketSides is
        # iterated and raises, dropping the market.
        p = poly_raw()
        p["marketSides"] = None
        assert m.extract_poly_snapshot(p) is None

    def test_poly_missing_price_key_defaults_zero_does_not_abort(self):
        # Characterisation that sharpens G6: an absent price key becomes 0.0
        # and the snapshot is still produced; an explicit null aborts it.
        s = m.extract_poly_snapshot(poly_raw(
            marketSides=[{"marketSideType": "YES"}]))
        assert s is not None
        assert s.yes_bid == pytest.approx(0.0)
        assert s.yes_ask == pytest.approx(0.0)
        assert s.no_mid == pytest.approx(1.0)

    def test_poly_missing_asset_price_terms_uses_slug_and_zero_strike(self):
        # No assetPriceTerms: strike defaults to 0.0 and the asset comes from
        # the slug; the snapshot is still produced.
        s = m.extract_poly_snapshot({
            "slug": "eth-down-200k",
            "marketSides": [{"marketSideType": "YES", "price": 0.4}],
        })
        assert s is not None
        assert s.strike == 0.0
        assert s.asset == "ETH"
        assert s.yes_bid == pytest.approx(0.4)

    def test_poly_multiple_yes_sides_last_wins(self):
        # Characterisation, not a gap: the loop overwrites yes_price per YES
        # side, so the last YES side wins (0.70 here, not the first 0.30).
        s = m.extract_poly_snapshot(poly_raw(
            marketSides=[
                {"marketSideType": "YES", "price": 0.30},
                {"marketSideType": "YES", "price": 0.70},
                {"marketSideType": "NO", "price": 0.20},
            ]))
        assert s.yes_bid == pytest.approx(0.70)
        assert s.yes_ask == pytest.approx(0.70)
        assert s.no_mid == pytest.approx(0.30)

    def test_poly_empty_market_sides_returns_all_none_snapshot(self):
        # Boundary, not a gap: an empty sides list yields an all-None snapshot
        # instead of None (and check_within_venue_box then returns None).
        s = m.extract_poly_snapshot(poly_raw(marketSides=[]))
        assert isinstance(s, m.MarketSnapshot)
        assert s.market_id == "btc-up-100k"
        assert s.yes_bid is None and s.yes_ask is None
        assert s.no_bid is None and s.no_ask is None
        assert s.yes_mid is None and s.no_mid is None
        assert m.check_within_venue_box(s) is None

    # ------------------------------------------------- check_within_venue_box

    def test_within_venue_long_box_missing_bids_dropped(self):
        # GAP G3 (pinned, not fixed): the long side needs only the asks, but
        # the function returns None unless the bids are present too. With bids
        # filled the same book is a valid 5c long box.
        asks_only = snap("kalshi", "KXBTC15M-T", 100000,
                         yes_ask=0.45, no_ask=0.50)
        assert m.check_within_venue_box(asks_only) is None
        with_bids = snap("kalshi", "KXBTC15M-T", 100000,
                         yes_bid=0.40, yes_ask=0.45,
                         no_bid=0.45, no_ask=0.50)
        o = m.check_within_venue_box(with_bids)
        assert o is not None and o.edge_cents == pytest.approx(5.0)

    def test_within_venue_short_box_missing_asks_dropped(self):
        # GAP G3 (same defect, short side): the short needs only the bids,
        # but missing asks drop it. With asks filled the same book is a
        # valid 5c short.
        bids_only = snap("kalshi", "KXBTC15M-U", 100000,
                         yes_bid=0.55, no_bid=0.50)
        assert m.check_within_venue_box(bids_only) is None
        with_asks = snap("kalshi", "KXBTC15M-U", 100000,
                         yes_bid=0.55, yes_ask=0.60,
                         no_bid=0.50, no_ask=0.55)
        o = m.check_within_venue_box(with_asks)
        assert o is not None and o.edge_cents == pytest.approx(5.0)
        assert (o.price_a, o.price_b) == (0.55, 0.50)  # short/bid side

    def test_within_venue_exact_threshold_returns_none(self, monkeypatch):
        # Boundary: the comparison is strict ">" so an edge exactly equal to
        # the minimum returns None. MIN_BOX_EDGE_CENTS is monkeypatched to
        # 25.0 so the 25.0c boundary is exactly representable (0.50 + 0.25).
        monkeypatch.setattr(m, "MIN_BOX_EDGE_CENTS", 25.0)
        exact = snap("kalshi", "KXBTC15M-E", 100000,
                     yes_bid=0.40, yes_ask=0.50,
                     no_bid=0.20, no_ask=0.25)
        assert m.check_within_venue_box(exact) is None  # 25.0c, not 25.0001c
        above = snap("kalshi", "KXBTC15M-F", 100000,
                     yes_bid=0.40, yes_ask=0.49,
                     no_bid=0.20, no_ask=0.25)
        o = m.check_within_venue_box(above)
        assert o is not None and o.edge_cents == pytest.approx(26.0)

    def test_within_venue_notes_and_optional_fields(self):
        # Notes format and the optional fields that only
        # find_cross_venue_boxes fills in.
        long_o = m.check_within_venue_box(
            snap("kalshi", "KXBTC15M-N", 100000,
                 yes_bid=0.40, yes_ask=0.45, no_bid=0.55, no_ask=0.52))
        assert long_o is not None
        assert long_o.notes.startswith("Long box: buy YES@0.4500 + NO@0.5200")
        assert "0.9700 < 1.0" in long_o.notes
        assert long_o.max_contracts is None
        short_o = m.check_within_venue_box(
            snap("kalshi", "KXBTC15M-P", 100000,
                 yes_bid=0.55, yes_ask=0.60, no_bid=0.50, no_ask=0.55))
        assert short_o is not None
        assert short_o.notes.startswith("Short box: sell YES@0.5500 + NO@0.5000")
        assert "1.0500 > 1.0" in short_o.notes

    # -------------------------------------------------- check_cross_venue_box

    def test_cross_venue_long_box_missing_bids_dropped(self):
        # GAP G4 (pinned, not fixed): the long combo needs both bids only to
        # evaluate the short side, so a venue without bids drops the whole
        # pair. With bids filled the same pair is a valid 18c long box.
        ka_no_bids = snap("kalshi", "KXBTC15M-A", 100000,
                          yes_ask=0.42, no_ask=0.58)
        pa = snap("polymarket_us", "BTC-100k", 100000,
                  yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
        assert m.check_cross_venue_box(ka_no_bids, pa) is None
        ka_with_bids = snap("kalshi", "KXBTC15M-A", 100000,
                            yes_bid=0.40, yes_ask=0.42,
                            no_bid=0.55, no_ask=0.58)
        o = m.check_cross_venue_box(ka_with_bids, pa)
        assert o is not None and o.edge_cents == pytest.approx(18.0)
        assert (o.side_a, o.side_b) == ("yes", "no")

    def test_cross_venue_no_only_venue_pairs_with_other_yes(self):
        # Functional edge: a venue quoting only NO still pairs with the other
        # venue's YES (short NO_A + YES_B = 1.15 revenue -> 15c).
        ka = snap("kalshi", "KXBTC15M-N", 100000,
                  no_bid=0.55, no_ask=0.58)
        pa = snap("polymarket_us", "BTC-100k", 100000,
                  yes_bid=0.60, yes_ask=0.62, no_bid=0.38, no_ask=0.40)
        o = m.check_cross_venue_box(ka, pa)
        assert o is not None
        assert (o.side_a, o.side_b) == ("no", "yes")
        assert (o.price_a, o.price_b) == (0.55, 0.60)
        assert o.total_cost == pytest.approx(1.15)
        assert o.edge_cents == pytest.approx(15.0)

    # ------------------------------------------------------ expiry gaps (G10)

    def test_kalshi_current_expiry_fields_not_read(self):
        # GAP G10 (pinned, not fixed): the current API fields
        # latest_expiration_time / expected_expiration_time are not read at
        # all, so a payload with only them yields expiry_ts None; and a
        # non-empty close_time wins over latest_expiration_time, so the
        # trading-stop time is reported as the expiration.
        latest_only = m.extract_kalshi_snapshot(kalshi_raw(
            close_time="",
            latest_expiration_time="2026-10-02T00:00:00Z"))
        assert latest_only.expiry_ts is None
        expected_only = m.extract_kalshi_snapshot(kalshi_raw(
            close_time="",
            expected_expiration_time="2026-10-02T00:00:00Z"))
        assert expected_only.expiry_ts is None
        close_wins = m.extract_kalshi_snapshot(kalshi_raw(
            close_time="2026-10-01T12:00:00Z",
            latest_expiration_time="2026-10-02T00:00:00Z"))
        assert close_wins.expiry_ts == pytest.approx(
            datetime.fromisoformat(
                "2026-10-01T12:00:00+00:00").timestamp())

    # ------------------------------------------------- typed amount gap (G9)

    def test_poly_typed_strike_object_aborts_snapshot(self):
        # GAP G9 (pinned, not fixed): the live Polymarket US API types
        # assetPriceTerms.strike as {"value": ..., "currency": ...}; the
        # extractor float()s the object and returns None for the whole
        # market.
        p = poly_raw(assetPriceTerms={
            "strike": {"value": 100000, "currency": "USD"},
            "windowEnd": "2026-10-01T12:00:00Z",
            "asset": {"symbol": "BTC"},
        })
        assert m.extract_poly_snapshot(p) is None

    def test_poly_typed_price_to_beat_object_aborts_snapshot(self):
        # GAP G9 (same defect, priceToBeat fallback path): a typed
        # priceToBeat object with no bare strike also aborts.
        p = poly_raw(assetPriceTerms={
            "priceToBeat": {"value": 200000, "currency": "USD"},
            "windowEnd": "2026-10-01T12:00:00Z",
            "asset": {"symbol": "SOL"},
        })
        assert m.extract_poly_snapshot(p) is None