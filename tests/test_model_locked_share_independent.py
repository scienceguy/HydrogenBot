"""Final-minute models keep independent spot evidence instead of circular mid edge."""
from datetime import datetime, timezone

import pytest

from market_finder import MarketInfo
from model import model_probability_from_market


def _market():
    return MarketInfo(
        ticker="KXBTC15M-MODEL", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=100.0,
        strike_type="greater", yes_bid=94, yes_ask=96,
        no_bid=4, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=0.5)


def test_locked_share_gbm_uses_opposite_spot_cushions():
    market = _market()
    high = model_probability_from_market(
        market, model_type="gbm", spot_price=110.0, strike=100.0,
        minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30)
    low = model_probability_from_market(
        market, model_type="gbm", spot_price=90.0, strike=100.0,
        minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30)
    assert high > 0.95 > low


def test_locked_share_without_spot_raises():
    # No silent mid/100 fallback: gbm without spot must fail loud.
    with pytest.raises(ValueError):
        model_probability_from_market(
            _market(), model_type="gbm", spot_price=None, strike=100.0,
            minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30)


def test_raw_mid_stays_unmodified_in_final_minute():
    probability = model_probability_from_market(
        _market(), model_type="raw_mid", spot_price=104.0, strike=100.0,
        minutes_left=0.5, volatility=0.8, seconds_into_final_minute=30)
    assert probability == 0.95
