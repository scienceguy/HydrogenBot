"""Audit tests for the correlated exposure cap in sizing.py.

Covers the audit fix: asset derivation must handle non-Kalshi series/tickers
(e.g. Polymarket US series="BTC") so the existing per-asset exposure is
credited against the correlated cap, instead of falling back to the empty
"" bucket and wrongly admitting size.
"""

import pytest

from sizing import SizingInputs, VenueBalance, calculate_sizing


def _poly_balance(cash=1000.0, exposure=400.0):
    return VenueBalance(
        venue="polymarket_us", cash=cash, exposure=exposure,
        total=cash + exposure, timestamp=1000.0)


def _kalshi_balance(cash=1000.0, exposure=400.0):
    return VenueBalance(
        venue="kalshi", cash=cash, exposure=exposure,
        total=cash + exposure, timestamp=1000.0)


def test_poly_btc_existing_exposure_wipes_the_correlated_cap():
    """Poly series='BTC' with $300 existing BTC exposure on a $1400 portfolio:
    20%*1400 - 300 = -20 -> correlated cap 0, so size must be 0.

    The bug: series='BTC' is truthy but not KX..15M, so asset stayed '',
    current_asset_exposure read get('',0)=0, cap=280, size=19.9.
    """
    inputs = SizingInputs(
        polymarket_balance=_poly_balance(),
        series="BTC",
        ticker="cpc-btc-updown-15m-26NOV201530",
        current_exposure_by_asset={"BTC": 300.0},
        depth_at_price=1000.0,
        win_prob=0.95,
        entry_price_cents=91,
    )
    result = calculate_sizing(inputs)
    assert result.correlated_cap_dollars == 0.0
    assert result.size_dollars == 0.0


def test_kalshi_kxbtc15m_still_works():
    """Kalshi KXBTC15M with $100 existing BTC exposure on $1400 portfolio:
    20%*1400 - 100 = 180 -> correlated cap 180, size not zeroed by it.
    """
    inputs = SizingInputs(
        kalshi_balance=_kalshi_balance(),
        series="KXBTC15M",
        current_exposure_by_asset={"BTC": 100.0},
        depth_at_price=1000.0,
        win_prob=0.95,
        entry_price_cents=91,
    )
    result = calculate_sizing(inputs)
    assert result.correlated_cap_dollars == 180.0
    assert result.size_dollars > 0.0


def test_poly_slug_token_derives_asset():
    """A Polymarket slug whose dash-separated tokens contain a known asset
    (cpc-eth-updown-15m-...) derives ETH and credits existing ETH exposure.
    """
    inputs = SizingInputs(
        polymarket_balance=_poly_balance(),
        series="",
        ticker="cpc-eth-updown-15m-26NOV201530",
        current_exposure_by_asset={"ETH": 250.0},
        depth_at_price=1000.0,
        win_prob=0.95,
        entry_price_cents=91,
    )
    result = calculate_sizing(inputs)
    assert result.correlated_cap_dollars == 30.0  # 280 - 250


def test_kalshi_ticker_leading_part_derives_asset():
    """Kalshi leading ticker part KXBTC15M-26NOV... derives BTC.
    """
    inputs = SizingInputs(
        kalshi_balance=_kalshi_balance(),
        series="",
        ticker="KXBTC15M-26NOV201530",
        current_exposure_by_asset={"BTC": 100.0},
        depth_at_price=1000.0,
        win_prob=0.95,
        entry_price_cents=91,
    )
    result = calculate_sizing(inputs)
    assert result.correlated_cap_dollars == 180.0
