#!/usr/bin/env python3
"""GAP100-01: tools/stat_significance_gate.py - extended audit of six symbols.

Baseline coverage already exists (test_gap39_21_gap39_stat_sig_gate.py and
test_stat_significance_gate.py) for the happy paths of normalize_venue,
maker_fee_dollars_per_contract / maker_fee_cents_per_contract,
fee_cents_for_row / fee_cents_series and timeframe_from_ticker. This file adds
the EDGE and BOUNDARY behaviour those do not cover: price being a no-op,
lowercase / no-dash tickers, empty and malformed tickers failing closed, 6dp
rounding, empty frames, missing columns, index preservation, date-like tickers
not being misread, and substring (not fullmatch) timeframe search.

KNOWN GAPS (pinned in this docstring, NOT asserted as correct behaviour):
  * The non-zero maker-fee path is UNREACHABLE: every priceable input is either
    0.0 (KXBTC15M/KXETH15M/polymarket_us) or ValueError (any other Kalshi
    series). So the contracts multiplication in fee_cents_for_row and the
    *100.0 conversion in maker_fee_cents_per_contract are only ever observable
    at 0.0, and contracts=0/NaN/negative has no observable effect on any current
    input. A sourced non-free series would change this.
  * maker_fee_dollars_per_contract(price_cents=None) raises TypeError from
    float(None) instead of the documented fail-closed ValueError; float(None)
    is not caught.
  * fee_cents_series computes every row before applying the supplied column, so
    one non-free row raises even when its own fee_cents is supplied, while
    fee_cents_for_row would return the supplied value. Covered by an xfail that
    asserts the intended per-row contract (see the last test).
  * Whitespace inside a ticker ("KXBTC 15M") is not stripped, so it raises
    fail-closed instead of resolving to KXBTC15M.
  * normalize_venue coerces with `str(venue or "")`, so a falsy venue id 0/0.0
    becomes "" rather than "0"; 5 and 7.5 coerce normally.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tools.stat_significance_gate as sg  # noqa: E402

FREE_TICKER = "KXBTC15M-26NOV15-45"
NONFREE_TICKER = "KXSOL15M-26NOV15-45"


# ---------------------------------------------------------------------------
# normalize_venue: aliases, coercion, padding
# ---------------------------------------------------------------------------

def test_alias_table_is_self_consistent():
    """Every alias key must resolve to its target, in any case/padding."""
    for key, target in sg.VENUE_ALIASES.items():
        assert sg.normalize_venue(key) == target
        assert sg.normalize_venue(key.upper()) == target
        assert sg.normalize_venue(f"  {key}  ") == target


def test_whitespace_only_venue_is_empty():
    assert sg.normalize_venue("   ") == ""
    assert sg.normalize_venue("\t\n") == ""


@pytest.mark.parametrize("value,expected", [(5, "5"), (7.5, "7.5")])
def test_non_string_venue_is_coerced_with_str(value, expected):
    assert sg.normalize_venue(value) == expected


def test_mixed_case_padded_polymarket_us():
    assert sg.normalize_venue("  PoLyMaRkEt_Us  ") == "polymarket_us"


# ---------------------------------------------------------------------------
# maker_fee_*: price is a no-op; ticker normalisation; fail-closed empties
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("price", [0, -100, 10**9, 7500, "7500"])
def test_price_is_a_noop_for_the_free_series(price):
    # maker_fee_* ignores price_cents: the Kalshi quadratic maker fee is zero
    # on these series regardless of price (and the cents wrapper agrees).
    assert sg.maker_fee_dollars_per_contract("kalshi", price, FREE_TICKER) == 0.0
    assert sg.maker_fee_cents_per_contract("kalshi", price, FREE_TICKER) == 0.0


def test_nan_price_is_also_a_noop():
    assert sg.maker_fee_dollars_per_contract("kalshi", float("nan"), FREE_TICKER) == 0.0


def test_cents_wrapper_is_dollars_times_100():
    for venue, price, ticker in (
        ("kalshi", 7500, FREE_TICKER),
        ("polymarket_us", 7000, None),
    ):
        dollars = sg.maker_fee_dollars_per_contract(venue, price, ticker)
        assert sg.maker_fee_cents_per_contract(venue, price, ticker) == dollars * 100.0


def test_lowercase_ticker_series_is_uppercased():
    assert sg.maker_fee_dollars_per_contract(
        "kalshi", 7500, FREE_TICKER.lower()) == 0.0


def test_ticker_without_dash_uses_whole_string():
    assert sg.maker_fee_dollars_per_contract("kalshi", 7500, "KXBTC15M") == 0.0


@pytest.mark.parametrize("ticker", [None, "", 0])
def test_empty_ticker_raises_fail_closed(ticker):
    with pytest.raises(ValueError, match="without a ticker"):
        sg.maker_fee_dollars_per_contract("kalshi", 7500, ticker)


def test_ticker_with_internal_space_fails_closed():
    # Whitespace inside a ticker is not stripped (known gap: it should probably
    # normalise), but the failure is fail-closed rather than a silent 0.
    with pytest.raises(ValueError, match="no sourced maker fee"):
        sg.maker_fee_dollars_per_contract("kalshi", 7500, "KXBTC 15M-X")


def test_padded_mixedcase_venue_accepted():
    assert sg.maker_fee_dollars_per_contract("  KALSHI ", 7500, FREE_TICKER) == 0.0
    assert sg.maker_fee_dollars_per_contract("PoLyMaRkEt_Us", 7000) == 0.0


# ---------------------------------------------------------------------------
# fee_cents_for_row: supplied wins, NaN falls through, missing keys fail closed
# ---------------------------------------------------------------------------

def test_supplied_fee_on_nonfree_series_does_not_raise():
    # A supplied fee_cents bypasses the maker-fee lookup entirely.
    row = {"venue": "kalshi", "entry_price_cents": 7500,
           "ticker": NONFREE_TICKER, "fee_cents": 2.0, "contracts": 3.0}
    assert sg.fee_cents_for_row(row) == 2.0


def test_supplied_zero_on_nonfree_series_returns_zero():
    # Explicit 0.0 is a supplied value, not "missing"; no raise.
    row = {"venue": "kalshi", "entry_price_cents": 7500,
           "ticker": NONFREE_TICKER, "fee_cents": 0.0, "contracts": 3.0}
    assert sg.fee_cents_for_row(row) == 0.0


def test_nan_fee_falls_through_to_computed_and_raises_on_nonfree():
    row = {"venue": "kalshi", "entry_price_cents": 7500,
           "ticker": NONFREE_TICKER, "fee_cents": float("nan"), "contracts": 1.0}
    with pytest.raises(ValueError, match="no sourced maker fee"):
        sg.fee_cents_for_row(row)


def test_string_fee_cents_is_coerced():
    row = {"venue": "kalshi", "entry_price_cents": 7500,
           "ticker": FREE_TICKER, "fee_cents": "2.5", "contracts": 1.0}
    assert sg.fee_cents_for_row(row) == 2.5


def test_row_without_contracts_key_defaults_to_one_contract():
    row = {"venue": "kalshi", "entry_price_cents": 7500,
           "ticker": FREE_TICKER, "fee_cents": None}
    assert sg.fee_cents_for_row(row) == 0.0  # no KeyError; free series


def test_row_missing_venue_key_raises_fail_closed():
    with pytest.raises(ValueError, match="unknown venue"):
        sg.fee_cents_for_row(
            {"entry_price_cents": 7500, "ticker": FREE_TICKER, "contracts": 1.0})


def test_row_with_unknown_series_raises_fail_closed():
    with pytest.raises(ValueError, match="no sourced maker fee"):
        sg.fee_cents_for_row(
            {"venue": "kalshi", "entry_price_cents": 7500,
             "ticker": NONFREE_TICKER, "contracts": 1.0})


# ---------------------------------------------------------------------------
# fee_cents_series: 6dp rounding, empty frames, missing columns, index
# ---------------------------------------------------------------------------

def test_series_empty_frame_with_columns_returns_empty_series():
    df = pd.DataFrame(columns=["venue", "entry_price_cents", "ticker",
                              "fee_cents", "contracts"])
    out = sg.fee_cents_series(df)
    assert len(out) == 0


def test_series_rounds_supplied_fee_to_six_dp():
    df = pd.DataFrame([{"venue": "kalshi", "entry_price_cents": 7500,
                        "ticker": FREE_TICKER, "fee_cents": 1.23456789,
                        "contracts": 1.0}])
    assert sg.fee_cents_series(df).iloc[0] == 1.234568


def test_series_all_nan_fee_column_uses_computed():
    df = pd.DataFrame([{"venue": "kalshi", "entry_price_cents": 7500,
                        "ticker": FREE_TICKER, "fee_cents": float("nan"),
                        "contracts": 1.0}])
    assert sg.fee_cents_series(df).iloc[0] == 0.0


def test_series_missing_contracts_column_supplied_still_wins():
    df = pd.DataFrame([{"venue": "kalshi", "entry_price_cents": 7500,
                        "ticker": FREE_TICKER, "fee_cents": 1.5}])
    assert sg.fee_cents_series(df).iloc[0] == 1.5


def test_series_without_fee_column_uses_computed():
    df = pd.DataFrame([{"venue": "kalshi", "entry_price_cents": 7500,
                        "ticker": FREE_TICKER, "contracts": 2.0}])
    assert sg.fee_cents_series(df).iloc[0] == 0.0


def test_series_index_is_preserved():
    df = pd.DataFrame(
        [{"venue": "kalshi", "entry_price_cents": 7500, "ticker": FREE_TICKER,
          "fee_cents": 1.5, "contracts": 1.0},
         {"venue": "kalshi", "entry_price_cents": 7500, "ticker": FREE_TICKER,
          "fee_cents": None, "contracts": 1.0}],
        index=[10, 20],
    )
    out = sg.fee_cents_series(df)
    assert list(out.index) == [10, 20]
    assert out.tolist() == [1.5, 0.0]


@pytest.mark.xfail(
    strict=False,
    reason="KNOWN GAP: fee_cents_series computes every row before applying the "
           "supplied column, so a non-free row raises even when its fee_cents "
           "is supplied, while fee_cents_for_row returns the supplied value. "
           "Asserts the intended per-row contract.",
)
def test_fee_cents_series_known_gap_supplied_fee_should_win_over_nonfree_row():
    df = pd.DataFrame([
        {"venue": "kalshi", "entry_price_cents": 7500, "ticker": FREE_TICKER,
         "fee_cents": 1.0, "contracts": 1.0},
        {"venue": "kalshi", "entry_price_cents": 7500, "ticker": NONFREE_TICKER,
         "fee_cents": 2.0, "contracts": 1.0},
    ])
    assert sg.fee_cents_series(df).tolist() == [1.0, 2.0]


# ---------------------------------------------------------------------------
# timeframe_from_ticker: no-dash, uppercase units, decimals, dates, substring
# ---------------------------------------------------------------------------

def test_timeframe_ticker_without_dash_uses_whole_string():
    assert sg.timeframe_from_ticker("KXBTC15M") == "15m"


@pytest.mark.parametrize("ticker,expected", [
    ("1H", "1h"),
    ("1.5h", "1.5h"),
    ("0.5m", "0.5m"),
    ("23h", "23h"),
])
def test_timeframe_units_and_decimals(ticker, expected):
    assert sg.timeframe_from_ticker(ticker) == expected


def test_empty_string_ticker_is_none():
    assert sg.timeframe_from_ticker("") is None


@pytest.mark.parametrize("ticker", ["2026-11-15", "KXBTCD-26NOV15", "ABC-123"])
def test_date_like_and_unitless_tickers_are_none(ticker):
    # A date or a bare number must not be misread as a timeframe.
    assert sg.timeframe_from_ticker(ticker) is None


def test_timeframe_uses_substring_search_not_fullmatch():
    # Documented semantics: the regex is searched, not anchored, so a timeframe
    # embedded in a longer token still wins.
    assert sg.timeframe_from_ticker("XYZ5mABC") == "5m"


def test_whitespace_padded_ticker_is_tolerated():
    assert sg.timeframe_from_ticker(" 1h ") == "1h"


def test_second_segment_used_when_first_has_no_unit():
    assert sg.timeframe_from_ticker("updown-1h") == "1h"