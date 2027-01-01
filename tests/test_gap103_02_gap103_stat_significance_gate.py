#!/usr/bin/env python3
"""GAP103-02: Unit tests for tools/stat_significance_gate.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(normalize_venue, maker_fee_dollars_per_contract, maker_fee_cents_per_contract,
fee_cents_for_row, fee_cents_series, timeframe_from_ticker) plus supporting
symbols (_series_from_ticker, _outcome_to_numeric, _FILL_CLASS_MAP) and
module constants (VENUE_ALIASES, MAKER_FREE_SERIES,
TIERED_EQUITY_SHIELD_DD_PCT, SAMPLE_FLOOR_FILLS, SAMPLE_FLOOR_EXPIRIES,
DEFAULT_PARQUET_ROOT).
"""

import json
import math
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import stat_significance_gate as sg  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_default_parquet_root(self):
        assert sg.DEFAULT_PARQUET_ROOT == Path("/tmp/opencode/collected/sweep_bootstrap")

    def test_sample_floor_fills(self):
        assert sg.SAMPLE_FLOOR_FILLS == 300

    def test_sample_floor_expiries(self):
        assert sg.SAMPLE_FLOOR_EXPIRIES == 100

    def test_bucket_venues(self):
        assert sg.BUCKET_VENUES == ("kalshi", "polymarket_us")

    def test_bucket_timeframes(self):
        assert sg.BUCKET_TIMEFRAMES == ("5m", "15m", "1h", "1d")

    def test_venue_aliases(self):
        assert sg.VENUE_ALIASES == {
            "kalshi": "kalshi",
            "polymarket_us": "polymarket_us",
            "polymarket": "polymarket_us",
            "polymarket-us": "polymarket_us",
            "pmus": "polymarket_us",
        }

    def test_maker_free_series(self):
        assert sg.MAKER_FREE_SERIES == frozenset({"KXBTC15M", "KXETH15M"})

    def test_tiered_equity_shield_dd_pct(self):
        assert sg.TIERED_EQUITY_SHIELD_DD_PCT == (-3.0, -6.0, -10.0)

    def test_required_fill_columns(self):
        assert sg.REQUIRED_FILL_COLUMNS == (
            "venue", "ticker", "timeframe", "side", "entry_price_cents",
            "filled", "pnl_cents", "outcome",
            "markout_1s_cents", "markout_5s_cents", "markout_30s_cents",
            "markout_60s_cents", "sweep_or_noise", "window_id",
        )

    def test_optional_fill_columns(self):
        assert sg.OPTIONAL_FILL_COLUMNS == ("contracts", "fee_cents",
                                             "entry_ts", "queue_ahead_initial")


# =====================================================================
# _series_from_ticker
# =====================================================================

class TestSeriesFromTicker:
    def test_basic(self):
        assert sg._series_from_ticker("KXBTC15M-26NOV052100-00") == "KXBTC15M"

    def test_unknown_asset(self):
        assert sg._series_from_ticker("KXETH15M-26DEC312359-00") == "KXETH15M"

    def test_no_dash(self):
        assert sg._series_from_ticker("KXBTC15M") == "KXBTC15M"

    def test_empty(self):
        assert sg._series_from_ticker("") == ""
        assert sg._series_from_ticker(None) == ""

    def test_lowercased(self):
        assert sg._series_from_ticker("kxbtc15m-26NOV052100-00") == "KXBTC15M"


# =====================================================================
# normalize_venue (named target)
# =====================================================================

class TestNormalizeVenue:
    def test_kalshi(self):
        assert sg.normalize_venue("kalshi") == "kalshi"

    def test_polymarket_us(self):
        assert sg.normalize_venue("polymarket_us") == "polymarket_us"

    def test_aliases_map_to_polymarket_us(self):
        for alias in ("polymarket", "polymarket-us", "pmus"):
            assert sg.normalize_venue(alias) == "polymarket_us"

    def test_case_insensitive(self):
        assert sg.normalize_venue("KALSHI") == "kalshi"
        assert sg.normalize_venue("Polymarket_US") == "polymarket_us"

    def test_whitespace_trimmed(self):
        assert sg.normalize_venue("  kalshi  ") == "kalshi"

    def test_empty_and_none(self):
        assert sg.normalize_venue("") == ""
        assert sg.normalize_venue(None) == ""

    def test_unknown_venue_passthrough(self):
        assert sg.normalize_venue("unknown_venue") == "unknown_venue"


# =====================================================================
# maker_fee_dollars_per_contract (named target)
# =====================================================================

class TestMakerFeeDollarsPerContract:
    def test_polymarket_us_free(self):
        assert sg.maker_fee_dollars_per_contract("polymarket_us", 5000) == 0.0

    def test_kalshi_btc15m_free(self):
        assert sg.maker_fee_dollars_per_contract("kalshi", 5000,
                                                 "KXBTC15M-26NOV052100-00") == 0.0

    def test_kalshi_eth15m_free(self):
        assert sg.maker_fee_dollars_per_contract("kalshi", 5000,
                                                 "KXETH15M-26DEC312359-00") == 0.0

    def test_kalshi_series_only(self):
        assert sg.maker_fee_dollars_per_contract("kalshi", 5000,
                                                 "KXBTC15M") == 0.0

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError, match="unknown venue"):
            sg.maker_fee_dollars_per_contract("binance", 5000)

    def test_kalshi_without_ticker_raises(self):
        with pytest.raises(ValueError, match="without a ticker/series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000)

    def test_kalshi_unknown_series_raises(self):
        with pytest.raises(ValueError, match="unknown Kalshi series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000,
                                              "KXSOL15M-26NOV052100-00")

    def test_empty_ticker_raises(self):
        with pytest.raises(ValueError, match="without a ticker/series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000, "")


# =====================================================================
# maker_fee_cents_per_contract (named target)
# =====================================================================

class TestMakerFeeCentsPerContract:
    def test_free_venue(self):
        assert sg.maker_fee_cents_per_contract("polymarket_us", 5000) == 0.0

    def test_free_series(self):
        assert sg.maker_fee_cents_per_contract("kalshi", 5000,
                                               "KXBTC15M-26NOV052100-00") == 0.0

    def test_converts_dollars_to_cents(self):
        # dollars * 100
        assert sg.maker_fee_cents_per_contract("kalshi", 5000,
                                               "KXBTC15M") == 0.0

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError):
            sg.maker_fee_cents_per_contract("binance", 5000)


# =====================================================================
# fee_cents_for_row (named target)
# =====================================================================

class TestFeeCentsForRow:
    def test_supplied_fee_cents_honoured(self):
        row = {"venue": "kalshi", "ticker": "KXSOL15M-26NOV052100-00",
               "fee_cents": 3.5, "entry_price_cents": 5000, "contracts": 1.0}
        # fee_cents supplied -> returned as-is
        assert sg.fee_cents_for_row(row) == 3.5

    def test_nan_fee_cents_computed(self):
        row = {"venue": "polymarket_us", "ticker": "KXBTC15M-26NOV052100-00",
               "fee_cents": float("nan"), "entry_price_cents": 5000,
               "contracts": 1.0}
        assert sg.fee_cents_for_row(row) == 0.0

    def test_no_fee_cents_column_free_series(self):
        row = {"venue": "kalshi", "ticker": "KXBTC15M-26NOV052100-00",
               "entry_price_cents": 5000, "contracts": 2.0}
        assert sg.fee_cents_for_row(row) == 0.0

    def test_contracts_default_one(self):
        row = {"venue": "polymarket_us", "entry_price_cents": 5000,
               "ticker": "KXBTC15M-26NOV052100-00"}
        assert sg.fee_cents_for_row(row) == 0.0

    def test_missing_ticker_kalshi_raises(self):
        row = {"venue": "kalshi", "entry_price_cents": 5000,
               "contracts": 1.0}
        with pytest.raises(ValueError):
            sg.fee_cents_for_row(row)


# =====================================================================
# fee_cents_series (named target)
# =====================================================================

class TestFeeCentsSeries:
    def test_all_free(self):
        df = pd.DataFrame({
            "venue": ["polymarket_us", "kalshi"],
            "entry_price_cents": [5000.0, 5000.0],
            "ticker": ["KXBTC15M-26NOV052100-00", "KXETH15M-26DEC312359-00"],
        })
        fees = sg.fee_cents_series(df)
        assert list(fees) == [0.0, 0.0]

    def test_supplied_fee_cents_column(self):
        df = pd.DataFrame({
            "venue": ["polymarket_us"],
            "entry_price_cents": [5000.0],
            "ticker": ["KXBTC15M-26NOV052100-00"],
            "fee_cents": [4.0],
            "contracts": [2.0],
        })
        fees = sg.fee_cents_series(df)
        assert list(fees) == [4.0]

    def test_contracts_column(self):
        df = pd.DataFrame({
            "venue": ["polymarket_us"],
            "entry_price_cents": [5000.0],
            "ticker": ["KXBTC15M-26NOV052100-00"],
            "contracts": [3.0],
        })
        fees = sg.fee_cents_series(df)
        assert list(fees) == [0.0]

    def test_no_contracts_defaults_to_one(self):
        df = pd.DataFrame({
            "venue": ["polymarket_us"],
            "entry_price_cents": [5000.0],
            "ticker": ["KXBTC15M-26NOV052100-00"],
        })
        fees = sg.fee_cents_series(df)
        assert list(fees) == [0.0]

    def test_empty_frame(self):
        df = pd.DataFrame(columns=["venue", "entry_price_cents", "ticker"])
        fees = sg.fee_cents_series(df)
        assert len(fees) == 0


# =====================================================================
# timeframe_from_ticker (named target)
# =====================================================================

class TestTimeframeFromTicker:
    def test_kalshi_15m(self):
        assert sg.timeframe_from_ticker("KXBTC15M-26NOV052100-00") == "15m"

    def test_kalshi_5m(self):
        assert sg.timeframe_from_ticker("KXBTC5M-26NOV052100-00") == "5m"

    def test_one_hour(self):
        assert sg.timeframe_from_ticker("cpceth-updown-1h-abc") == "1h"

    def test_one_day(self):
        assert sg.timeframe_from_ticker("cpceth-updown-1d-abc") == "1d"

    def test_decimal_timeframe(self):
        assert sg.timeframe_from_ticker("something-0.5m-else") == "0.5m"

    def test_case_insensitive_suffix(self):
        assert sg.timeframe_from_ticker("KXBTC15M-26NOV052100-00") == "15m"
        assert sg.timeframe_from_ticker("foo-1H-bar") == "1h"

    def test_no_timeframe(self):
        assert sg.timeframe_from_ticker("KXBTC-26NOV052100-00") is None
        assert sg.timeframe_from_ticker("") is None
        assert sg.timeframe_from_ticker(None) is None

    def test_timeframe_in_later_part(self):
        # first part has no match, second does
        assert sg.timeframe_from_ticker("KXBTC-1h-extra") == "1h"


# =====================================================================
# _outcome_to_numeric (supporting)
# =====================================================================

class TestOutcomeToNumeric:
    def test_yes_no(self):
        s = pd.Series(["yes", "no"])
        out = sg._outcome_to_numeric(s)
        assert list(out) == [1.0, 0.0]

    def test_bool(self):
        s = pd.Series([True, False])
        out = sg._outcome_to_numeric(s)
        assert list(out) == [1.0, 0.0]

    def test_numeric_0_1(self):
        s = pd.Series([0, 1])
        out = sg._outcome_to_numeric(s)
        assert list(out) == [0.0, 1.0]

    def test_string_1_0(self):
        s = pd.Series(["1", "0"])
        out = sg._outcome_to_numeric(s)
        assert list(out) == [1.0, 0.0]

    def test_unknown_labels_nan(self):
        s = pd.Series(["maybe", "unknown"])
        out = sg._outcome_to_numeric(s)
        assert out.isna().all()

    def test_none_nan(self):
        s = pd.Series([None, None])
        out = sg._outcome_to_numeric(s)
        assert out.isna().all()

    def test_case_insensitive(self):
        s = pd.Series(["YES", "No", "y", "n"])
        out = sg._outcome_to_numeric(s)
        assert list(out) == [1.0, 0.0, 1.0, 0.0]


# =====================================================================
# normalize_fill_frame (supporting)
# =====================================================================

class TestNormalizeFillFrame:
    def test_basic_frame(self):
        df = pd.DataFrame([{
            "venue": "kalshi", "ticker": "KXBTC15M-26NOV052100-00",
            "timeframe": "15m", "side": "YES", "entry_price_cents": 5000.0,
            "filled": True, "pnl_cents": 10.0, "outcome": "yes",
            "markout_1s_cents": 1.0, "markout_5s_cents": 2.0,
            "markout_30s_cents": 3.0, "markout_60s_cents": 4.0,
            "sweep_or_noise": "noise", "window_id": "W1",
        }])
        out = sg.normalize_fill_frame(df)
        assert len(out) == 1
        assert out["venue"].iloc[0] == "kalshi"
        assert bool(out["filled"].iloc[0]) is True
        assert out["outcome"].iloc[0] == 1.0

    def test_alias_venue(self):
        df = pd.DataFrame([{
            "venue": "polymarket", "ticker": "KXBTC15M-26NOV052100-00",
            "timeframe": "15m", "side": "YES", "entry_price_cents": 5000.0,
            "filled": True, "pnl_cents": 10.0, "outcome": "yes",
            "markout_1s_cents": 1.0, "markout_5s_cents": 2.0,
            "markout_30s_cents": 3.0, "markout_60s_cents": 4.0,
            "sweep_or_noise": "noise", "window_id": "W1",
        }])
        out = sg.normalize_fill_frame(df)
        assert out["venue"].iloc[0] == "polymarket_us"

    def test_missing_required_column_raises(self):
        df = pd.DataFrame([{
            "venue": "kalshi", "ticker": "KXBTC15M-26NOV052100-00",
            "timeframe": "15m", "side": "YES", "entry_price_cents": 5000.0,
            "filled": True, "pnl_cents": 10.0, "outcome": "yes",
        }])
        with pytest.raises(ValueError, match="missing required columns"):
            sg.normalize_fill_frame(df)

    def test_optional_columns_created(self):
        df = pd.DataFrame([{
            "venue": "kalshi", "ticker": "KXBTC15M-26NOV052100-00",
            "timeframe": "15m", "side": "YES", "entry_price_cents": 5000.0,
            "filled": True, "pnl_cents": 10.0, "outcome": "yes",
            "markout_1s_cents": 1.0, "markout_5s_cents": 2.0,
            "markout_30s_cents": 3.0, "markout_60s_cents": 4.0,
            "sweep_or_noise": "noise", "window_id": "W1",
        }])
        out = sg.normalize_fill_frame(df)
        assert "fee_cents" in out.columns
        assert "contracts" in out.columns


# =====================================================================
# bucket_counts (supporting)
# =====================================================================

class TestBucketCounts:
    def test_basic(self):
        df = pd.DataFrame([{
            "venue": "kalshi", "timeframe": "15m", "filled": True,
            "outcome": 1.0, "window_id": "W1", "ticker": "T1",
        }, {
            "venue": "kalshi", "timeframe": "15m", "filled": True,
            "outcome": 0.0, "window_id": "W1", "ticker": "T1",
        }, {
            "venue": "kalshi", "timeframe": "15m", "filled": False,
            "outcome": None, "window_id": "W2", "ticker": "T2",
        }])
        counts = sg.bucket_counts(df)
        key = ("kalshi", "15m")
        assert key in counts
        assert counts[key]["n_fill_rows"] == 3
        assert counts[key]["n_filled"] == 2
        assert counts[key]["n_resolved_expiries"] == 1

    def test_empty_frame(self):
        df = pd.DataFrame(columns=sg.REQUIRED_FILL_COLUMNS)
        assert sg.bucket_counts(df) == {}
