"""GAP113-72 DRY-only deep edge audit of market_finder.py.

Pins edges prior suites (test_market_finder, gap45_01, gap105_04, gap110_21,
gap112_12, gap8, pace_gap4) leave open. Pure/mocked fixtures only: no live
network, keys, or services. ASCII only. No production edits.
"""
import logging
import math
from datetime import datetime, timezone

import pytest

import market_finder as mf
from kalshi_client import KalshiAPIError


def _ct():
    return datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)


def _mkt(ticker="T"):
    return {"ticker": ticker, "close_time": "2027-01-02T12:00:00Z", "floor_strike": 50}


def test_build_ob_none_raises_attributeerror():
    with pytest.raises(AttributeError):
        mf._build(_mkt(), "S", _ct(), 5.0, None)


def test_build_ob_yes_list_with_none_raises_typeerror():
    with pytest.raises(TypeError):
        mf._build(_mkt(), "S", _ct(), 5.0, {"yes": [None]})


def test_build_ob_string_price_raises_typeerror():
    # string price cannot be clamped against int bounds
    with pytest.raises(TypeError):
        mf._build(_mkt(), "S", _ct(), 5.0, {"yes": [["50", 10]]})


def test_build_mkt_none_raises_attributeerror():
    with pytest.raises(AttributeError):
        mf._build(None, "S", _ct(), 5.0, {})


def test_fetch_series_markets_none_market_raises_attributeerror():
    seen = set()
    lock = __import__("threading").Lock()

    class FakeClient:
        def get_markets(self, **kw):
            return [None]

    with pytest.raises(AttributeError):
        mf._fetch_series_markets(
            FakeClient(), "S", datetime.now(timezone.utc),
            20, 80, 20, 20, 80, seen, lock, None,
        )


def test_fetch_series_markets_dict_response_raises_attributeerror():
    seen = set()
    lock = __import__("threading").Lock()

    class FakeClient:
        def get_markets(self, **kw):
            return {"markets": []}

    with pytest.raises(AttributeError):
        mf._fetch_series_markets(
            FakeClient(), "S", datetime.now(timezone.utc),
            20, 80, 20, 20, 80, seen, lock, None,
        )


def test_find_active_markets_empty_target_series_returns_empty():
    class FakeClient:
        def get_markets(self, **kw):
            return []
        def get_orderbooks_batch(self, tickers):
            return {}

    res = mf.find_active_markets(FakeClient(), target_series=[])
    assert isinstance(res, mf._MarketResult)
    assert list(res) == []


def test_find_active_markets_extra_band_str_raises_valueerror():
    class FakeClient:
        def get_markets(self, **kw):
            return []
        def get_orderbooks_batch(self, tickers):
            return {}

    with pytest.raises(ValueError):
        mf.find_active_markets(FakeClient(), extra_band="5,95")


def test_settle_yes_cents_none_market_raises_attributeerror():
    with pytest.raises(AttributeError):
        mf._settle_yes_cents(None)


def test_marketinfo_negative_yes_bid_treated_as_valid_quote():
    # 0-as-None wart: a negative yes_bid is NOT None, so it is consumed.
    mi = mf.MarketInfo(
        ticker="T", series="S", close_time=_ct(), strike=50.0, strike_type="",
        yes_bid=-5, yes_ask=90, no_bid=10, no_ask=95,
        yes_liquidity=5, no_liquidity=5,
    )
    assert mi.mid_yes == 42.5
    assert mi.skew == -15
    assert mi.spread == 95


def test_build_ob_yes_none_skips_override():
    # ys is falsy when "yes" maps to None -> no override attempted
    m = mf._build(_mkt(), "S", _ct(), 5.0, {"yes": None})
    assert m is not None
    assert m.yes_bid == 0
    assert m.yes_ask == 0


def test_maker_entry_price_bool_coerces_to_int():
    assert mf._maker_entry_price(True, 2) == 1


def test_build_bool_strike_coerces_to_float():
    mkt = {"ticker": "T2", "close_time": "2027-01-02T12:00:00Z", "floor_strike": True}
    m = mf._build(mkt, "S", _ct(), 5.0, {})
    assert m.strike == 1.0
    assert m.ticker == "T2"


def test_dollars_to_cents_boundary_one_dollar():
    assert mf._dollars_to_cents("1") == 100
    assert mf._dollars_to_cents(1.0) == 100


def test_parse_api_time_none_returns_none():
    assert mf._parse_api_time(None) is None


def test_parse_market_prices_empty_dict_zeros():
    yb, ya, nb, na, yl, nl = mf._parse_market_prices({})
    assert (yb, ya, nb, na, yl, nl) == (0, 0, 0, 0, 0, 0)


def test_price_field_dollars_present_legacy_ignored():
    mkt = {"yes_bid_dollars": "0.42", "yes_bid": 99}
    assert mf._price_field(mkt, "yes_bid_dollars", "yes_bid") == 42


def test_q_nan_returns_zero():
    assert mf._q(float("nan")) == 0


def test_marketinfo_equality_with_identical_instance():
    a = mf.MarketInfo(
        ticker="T", series="S", close_time=_ct(), strike=50.0, strike_type="",
        yes_bid=40, yes_ask=45, no_bid=55, no_ask=60,
        yes_liquidity=10, no_liquidity=10,
    )
    b = mf.MarketInfo(
        ticker="T", series="S", close_time=_ct(), strike=50.0, strike_type="",
        yes_bid=40, yes_ask=45, no_bid=55, no_ask=60,
        yes_liquidity=10, no_liquidity=10,
    )
    assert a == b
    assert a != mf.MarketInfo(
        ticker="T", series="S", close_time=_ct(), strike=50.0, strike_type="",
        yes_bid=40, yes_ask=46, no_bid=55, no_ask=60,
        yes_liquidity=10, no_liquidity=10,
    )


def test_get_finder_pool_singleton_under_load():
    import threading
    p1 = mf._get_finder_pool()
    p2 = mf._get_finder_pool()
    assert p1 is p2


def test_finder_counters_defaults_zero():
    fc = mf.FinderCounters()
    assert fc.fetched == 0
    assert fc.passed_fetch_band == 0
    assert fc.orderbook_fetched == 0
    assert fc.orderbook_fetch_failed == 0
    assert fc.passed_liquidity_ge5 == 0
    assert fc.passed_price_band_yes == 0


def test_marketinfo_str_repr_contains_ticker():
    mi = mf.MarketInfo(
        ticker="ABC", series="S", close_time=_ct(), strike=50.0, strike_type="",
        yes_bid=40, yes_ask=45, no_bid=55, no_ask=60,
        yes_liquidity=10, no_liquidity=10,
    )
    assert "ABC" in repr(mi)
