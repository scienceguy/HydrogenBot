"""Focused tests for the v11 loss-attribution baseline parser.

The baseline must not silently misread dates or conflate Kalshi/Poly US
tickers. These tests keep the v11 report honest before any strategy change.
"""

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "v11_loss_attribution", REPO / "tools" / "v11_loss_attribution.py"
)
v11 = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = v11
spec.loader.exec_module(v11)


def test_kalshi_ticker_year_is_2026_not_2005():
    asset, timeframe, close_dt, convention = v11.parse_ticker(
        "KXBTC15M-26DEC051900-00"
    )
    assert (asset, timeframe, convention) == ("BTC", "15M", "Kalshi ticker convention")
    assert close_dt is not None
    assert close_dt.year == 2026
    assert close_dt.month == 12
    assert close_dt.day == 6
    assert close_dt.hour == 0
    assert close_dt.tzinfo is not None
    assert close_dt.astimezone(dt.timezone.utc).isoformat() == "2026-12-06T00:00:00+00:00"


def test_poly_us_slug_and_close_time_are_parsed():
    asset, timeframe, close_dt, convention = v11.parse_ticker(
        "cpceth-eth-updown-1d-2026-12-08-2200z"
    )
    assert (asset, timeframe, convention) == ("eth", "1d", "slug convention")
    assert close_dt == dt.datetime(2026, 12, 8, 22, 0, tzinfo=dt.timezone.utc)


def test_price_buckets_include_the_directive_edges():
    assert v11.price_bucket_cents(72) == "0.70-0.75"
    assert v11.price_bucket_cents(83) == "0.80-0.85"
    assert v11.price_bucket_cents(85) == ">=0.85"
    assert v11.price_bucket_cents(None) == "unknown"


def test_exit_key_parser_recovers_ticker_quantity_and_epoch():
    parsed = v11._parse_exit_key(
        "exit:KXBTC15M-26DEC052200-00:exit-KXBTC15M-26DEC052200-00-1796525865:0.25:21"
    )
    assert parsed is not None
    assert parsed["ticker"] == "KXBTC15M-26DEC052200-00"
    assert parsed["qty"] == 0.25
    assert parsed["epoch_s"] == 1796525865


def test_calibration_lambda_is_clipped_and_auditable():
    # model 0.58, market 0.69, observed 0.81 -> (model-obs)/(model-market)=~2.15
    lam = v11.calibration_lambda([0.58], [0.69], [1])
    assert lam == 1.0
    # A perfectly calibrated model needs no shrinkage.
    assert v11.calibration_lambda([0.70], [0.60], [1]) == 0.0