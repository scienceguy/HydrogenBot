#!/usr/bin/env python3
"""Live-shape tests for crossvenue.fetch_poly_us_updown_15m (DRY fixtures)."""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/opt/HydrogenBot")
import crossvenue as cm


def _market(**overrides):
    base = {
        "marketSides": [
            {"long": True, "price": "0.1300",
             "quote": {"value": "0.1300", "currency": "USD"}},
            {"long": False, "price": "0.88",
             "quote": {"value": "0.88", "currency": "USD"}},
        ],
        "outcomePrices": '["0.1300","0.88"]',
    }
    base.update(overrides)
    return {"market": base}


def test_market_sides_live_shape(monkeypatch):
    monkeypatch.setattr(
        "polymarket_us_client.get_market_by_slug", lambda slug: _market()
    )
    assert cm.fetch_poly_us_updown_15m("cpc-btc-updown-15m-2027-01-01-1900z") == (0.13, 0.88)


def test_market_sides_quote_only(monkeypatch):
    market = _market()
    for side in market["market"]["marketSides"]:
        side.pop("price")
    monkeypatch.setattr(
        "polymarket_us_client.get_market_by_slug", lambda slug: market
    )
    assert cm.fetch_poly_us_updown_15m("slug") == (0.13, 0.88)


def test_outcome_prices_json_string_fallback(monkeypatch):
    market = _market(marketSides=[])
    monkeypatch.setattr(
        "polymarket_us_client.get_market_by_slug", lambda slug: market
    )
    assert cm.fetch_poly_us_updown_15m("slug") == (0.13, 0.88)


def test_outcome_prices_plain_list_fallback(monkeypatch):
    market = _market(marketSides=[], outcomePrices=["0.25", "0.75"])
    monkeypatch.setattr(
        "polymarket_us_client.get_market_by_slug", lambda slug: market
    )
    assert cm.fetch_poly_us_updown_15m("slug") == (0.25, 0.75)


def test_missing_data_returns_none(monkeypatch):
    monkeypatch.setattr(
        "polymarket_us_client.get_market_by_slug",
        lambda slug: {"market": {"marketSides": [], "outcomePrices": '[]'}},
    )
    assert cm.fetch_poly_us_updown_15m("slug") is None
