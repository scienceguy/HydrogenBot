#!/usr/bin/env python3
"""GAP101-03: unit tests for tools/stat_significance_gate.py (fee/venue/timeframe helpers).

Covers the six public helpers named by the task:
  * normalize_venue (aliases, case/whitespace, pass-through, empty)
  * maker_fee_dollars_per_contract (free series, polymarket_us, fail-closed raises)
  * maker_fee_cents_per_contract (x100 of the dollar fee, same raises)
  * fee_cents_for_row (supplied fee wins, NaN falls back, NaN contracts == 1, raises)
  * fee_cents_series (vectorised, supplied/computed mix, rounding, empty)
  * timeframe_from_ticker (15m/1h/1d, uppercase, later parts, None)

DRY-only, pure fixtures, no network/keys/services. ASCII, compile-clean.
"""

import math

import pandas as pd
import pytest

import tools.stat_significance_gate as m


# --- normalize_venue --------------------------------------------------------


def test_normalize_venue_polymarket_aliases():
    for raw in ("polymarket", "POLYMARKET", "polymarket-us", "PMUS", " polymarket_us "):
        assert m.normalize_venue(raw) == "polymarket_us"


def test_normalize_venue_kalshi_and_passthrough():
    assert m.normalize_venue("Kalshi") == "kalshi"
    assert m.normalize_venue("  BINANCE  ") == "binance"


def test_normalize_venue_empty_and_none():
    assert m.normalize_venue("") == ""
    assert m.normalize_venue(None) == ""
    assert m.normalize_venue("   ") == ""


# --- maker_fee_dollars_per_contract ----------------------------------------


def test_maker_fee_polymarket_us_is_zero():
    assert m.maker_fee_dollars_per_contract("polymarket_us", 70) == 0.0
    assert m.maker_fee_dollars_per_contract("PMUS", 70, "anything-1h") == 0.0


def test_maker_fee_kalshi_free_series_is_zero():
    assert m.maker_fee_dollars_per_contract("kalshi", 50, "KXBTC15M-260101") == 0.0
    assert m.maker_fee_dollars_per_contract("kalshi", 85, "kxeth15m") == 0.0
    assert m.maker_fee_dollars_per_contract("kalshi", 0, "KXBTC15M") == 0.0
    assert m.maker_fee_dollars_per_contract("kalshi", 100, "KXBTC15M") == 0.0


def test_maker_fee_kalshi_requires_series():
    # empty/None series = no ticker supplied
    for ticker in ("", None):
        with pytest.raises(ValueError, match="without a ticker"):
            m.maker_fee_dollars_per_contract("kalshi", 50, ticker)


def test_maker_fee_whitespace_only_series_is_unknown_not_empty():
    # characterization: _series_from_ticker does not strip whitespace, so a
    # whitespace-only ticker is an UNKNOWN series and fails closed differently.
    with pytest.raises(ValueError, match="unknown Kalshi series"):
        m.maker_fee_dollars_per_contract("kalshi", 50, "   ")
    with pytest.raises(ValueError, match="unknown Kalshi series"):
        m.maker_fee_dollars_per_contract("kalshi", 50, " KXBTC15M ")


def test_maker_fee_unknown_kalshi_series_fails_closed():
    with pytest.raises(ValueError, match="unknown Kalshi series"):
        m.maker_fee_dollars_per_contract("kalshi", 50, "FOO15M-260101")


def test_maker_fee_unknown_venue_fails_closed():
    with pytest.raises(ValueError, match="unknown venue"):
        m.maker_fee_dollars_per_contract("binance", 50, "KXBTC15M")


def test_maker_fee_price_irrelevant_on_free_series():
    # the sourced fee is zero regardless of entry price on the free series
    assert m.maker_fee_dollars_per_contract("kalshi", 1, "KXBTC15M") == 0.0
    assert m.maker_fee_dollars_per_contract("kalshi", 9999, "KXBTC15M") == 0.0


# --- maker_fee_cents_per_contract ------------------------------------------


def test_maker_fee_cents_zero_on_free_venues():
    assert m.maker_fee_cents_per_contract("polymarket_us", 70) == 0.0
    assert m.maker_fee_cents_per_contract("kalshi", 50, "KXBTC15M") == 0.0


def test_maker_fee_cents_propagates_fails_closed():
    with pytest.raises(ValueError):
        m.maker_fee_cents_per_contract("kalshi", 50, "FOO15M")
    with pytest.raises(ValueError):
        m.maker_fee_cents_per_contract("binance", 50, "KXBTC15M")


# --- fee_cents_for_row -----------------------------------------------------


def test_fee_row_supplied_value_wins_over_contracts():
    row = {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
           "contracts": 7, "fee_cents": 12.5}
    assert m.fee_cents_for_row(row) == 12.5


def test_fee_row_supplied_zero_wins():
    row = {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
           "contracts": 7, "fee_cents": 0.0}
    assert m.fee_cents_for_row(row) == 0.0


def test_fee_row_nan_supplied_falls_back_to_computed():
    row = {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
           "contracts": 3, "fee_cents": float("nan")}
    assert m.fee_cents_for_row(row) == 0.0


def test_fee_row_missing_fee_column_computes_zero():
    row = {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
           "contracts": 3}
    assert m.fee_cents_for_row(row) == 0.0


def test_fee_row_nan_and_none_contracts_default_to_one():
    free = {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50}
    assert m.fee_cents_for_row({**free, "contracts": float("nan")}) == 0.0
    assert m.fee_cents_for_row({**free, "contracts": None}) == 0.0
    assert m.fee_cents_for_row(free) == 0.0


def test_fee_row_unknown_series_without_supplied_fee_raises():
    with pytest.raises(ValueError, match="unknown Kalshi series"):
        m.fee_cents_for_row({"venue": "kalshi", "ticker": "FOO15M",
                             "entry_price_cents": 50, "contracts": 2})


def test_fee_row_missing_venue_raises():
    with pytest.raises(ValueError, match="unknown venue"):
        m.fee_cents_for_row({"ticker": "KXBTC15M", "entry_price_cents": 50})


# --- fee_cents_series ------------------------------------------------------


def test_fee_series_no_fee_column_all_computed():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50},
        {"venue": "polymarket_us", "ticker": "X", "entry_price_cents": 70},
    ])
    out = m.fee_cents_series(df)
    assert out.tolist() == [0.0, 0.0]
    assert out.index.equals(df.index)


def test_fee_series_supplied_column_used():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": 5.0, "contracts": 2},
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 60,
         "fee_cents": 7.25, "contracts": 3},
    ])
    assert m.fee_cents_series(df).tolist() == [5.0, 7.25]


def test_fee_series_mixed_supplied_and_computed():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": 5.0, "contracts": 2},
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 60,
         "fee_cents": float("nan"), "contracts": 3},
    ])
    assert m.fee_cents_series(df).tolist() == [5.0, 0.0]


def test_fee_series_all_nan_fee_column_computes():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": float("nan")},
        {"venue": "polymarket_us", "ticker": "X", "entry_price_cents": 70,
         "fee_cents": float("nan")},
    ])
    assert m.fee_cents_series(df).tolist() == [0.0, 0.0]


def test_fee_series_nan_contracts_do_not_propagate_nan():
    # NaN contracts coerce to 1.0 and a string contract coerces to a number;
    # the computed fee must stay numeric (0.0), not NaN.
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "contracts": float("nan"), "fee_cents": 4.0},
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "contracts": 3, "fee_cents": 4.0},
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "contracts": "3", "fee_cents": float("nan")},
    ])
    assert m.fee_cents_series(df).tolist() == [4.0, 4.0, 0.0]


def test_fee_series_no_contracts_column_defaults_to_one():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": 2.0},
    ])
    assert m.fee_cents_series(df).tolist() == [2.0]


def test_fee_series_rounds_to_six_decimals():
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": 0.123456789},
    ])
    assert m.fee_cents_series(df).iloc[0] == 0.123457


def test_fee_series_empty_frame():
    df = pd.DataFrame(columns=["venue", "ticker", "entry_price_cents"])
    out = m.fee_cents_series(df)
    assert out.empty and len(out) == 0


def test_fee_series_supplied_fee_with_unsupported_venue_still_raises():
    # characterization: the vectorised path evaluates computed fees for every
    # row, so a supplied fee on an unsupported venue still raises.
    df = pd.DataFrame([
        {"venue": "kalshi", "ticker": "KXBTC15M", "entry_price_cents": 50,
         "fee_cents": 3.0},
        {"venue": "bogus", "ticker": "X", "entry_price_cents": 50,
         "fee_cents": 4.0},
    ])
    with pytest.raises(ValueError, match="unknown venue"):
        m.fee_cents_series(df)


# --- timeframe_from_ticker --------------------------------------------------


def test_timeframe_from_ticker_kalshi_suffix():
    assert m.timeframe_from_ticker("KXBTC15M-260101-000000-50-50") == "15m"
    assert m.timeframe_from_ticker("KXETH15M-260101") == "15m"
    assert m.timeframe_from_ticker("KXBTC1D-260101") == "1d"


def test_timeframe_from_ticker_cpc_style_later_part():
    assert m.timeframe_from_ticker("cpceth-updown-1h-1234") == "1h"
    assert m.timeframe_from_ticker("BTC-15M-x") == "15m"


def test_timeframe_from_ticker_uppercased_unit():
    assert m.timeframe_from_ticker("KXBTC15M-X") == "15m"
    assert m.timeframe_from_ticker("foo-2H-bar") == "2h"


def test_timeframe_from_ticker_fractional():
    assert m.timeframe_from_ticker("KXBTC1.5H-x") == "1.5h"


def test_timeframe_from_ticker_none_and_unknown():
    assert m.timeframe_from_ticker(None) is None
    assert m.timeframe_from_ticker("") is None
    assert m.timeframe_from_ticker("no-timeframe-here") is None


def test_timeframe_from_ticker_first_part_wins():
    # the first dash-part is preferred when it carries a unit
    assert m.timeframe_from_ticker("KXBTC15M-260101-1h") == "15m"
