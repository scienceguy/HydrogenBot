#!/usr/bin/env python3
"""GAP102-03: Unit tests for tools/stat_significance_gate.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(normalize_venue, maker_fee_dollars_per_contract,
maker_fee_cents_per_contract, fee_cents_for_row, fee_cents_series,
timeframe_from_ticker) plus the supporting helpers they depend on
(_series_from_ticker, VENUE_ALIASES, MAKER_FREE_SERIES) and related
module APIs (rows_from_honest_fill_simulator, sample_gate,
bucket_counts, honest_fill_pnl_cents, equity_metrics,
trade_level_statistics, stationary_block_bootstrap, bootstrap_ev_lcb,
benjamini_hochberg, subband_bands, sweep_subbands_with_fdr,
pass_criteria, evaluate_bucket, normalize_fill_frame, and module
constants).
"""

import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/tools")

import stat_significance_gate as sg  # noqa: E402


# Canonical fill row (all CORE_FILL_COLUMNS + markouts)
def _row(**overrides):
    base = {
        "venue": "kalshi",
        "ticker": "KXBTC15M-26NOV0521",
        "timeframe": "15m",
        "side": "YES",
        "entry_price_cents": 5000.0,
        "filled": True,
        "pnl_cents": 10.0,
        "outcome": "yes",
        "markout_1s_cents": 1.0,
        "markout_5s_cents": 2.0,
        "markout_30s_cents": 3.0,
        "markout_60s_cents": 4.0,
        "sweep_or_noise": "sweep",
        "window_id": "KXBTC15M-26NOV0521",
        "contracts": 1.0,
        "fee_cents": None,
        "entry_ts": None,
        "queue_ahead_initial": None,
    }
    base.update(overrides)
    return base


# =====================================================================
# Module constants
# =====================================================================

class TestConstants:
    def test_sample_floors(self):
        assert sg.SAMPLE_FLOOR_FILLS == 300
        assert sg.SAMPLE_FLOOR_EXPIRIES == 100

    def test_bucket_venues(self):
        assert sg.BUCKET_VENUES == ("kalshi", "polymarket_us")

    def test_bucket_timeframes(self):
        assert sg.BUCKET_TIMEFRAMES == ("5m", "15m", "1h", "1d")

    def test_markout_columns(self):
        assert sg.MARKOUT_COLUMNS == (
            "markout_1s_cents",
            "markout_5s_cents",
            "markout_30s_cents",
            "markout_60s_cents",
        )

    def test_dd_shield(self):
        assert sg.TIERED_EQUITY_SHIELD_DD_PCT == (-3.0, -6.0, -10.0)

    def test_default_subbands(self):
        assert sg.DEFAULT_SUBBANDS == ((70, 75), (75, 80), (80, 85))

    def test_maker_free_series(self):
        assert "KXBTC15M" in sg.MAKER_FREE_SERIES
        assert "KXETH15M" in sg.MAKER_FREE_SERIES

    def test_venue_aliases(self):
        assert sg.VENUE_ALIASES["kalshi"] == "kalshi"
        assert sg.VENUE_ALIASES["polymarket_us"] == "polymarket_us"
        assert sg.VENUE_ALIASES["polymarket"] == "polymarket_us"
        assert sg.VENUE_ALIASES["polymarket-us"] == "polymarket_us"
        assert sg.VENUE_ALIASES["pmus"] == "polymarket_us"


# =====================================================================
# _series_from_ticker
# =====================================================================

class TestSeriesFromTicker:
    def test_basic(self):
        assert sg._series_from_ticker("KXBTC15M-26NOV0521") == "KXBTC15M"

    def test_no_dash(self):
        assert sg._series_from_ticker("KXETH15M") == "KXETH15M"

    def test_empty(self):
        assert sg._series_from_ticker("") == ""
        assert sg._series_from_ticker(None) == ""

    def test_lowercase(self):
        assert sg._series_from_ticker("kxbtc15m-xyz") == "KXBTC15M"


# =====================================================================
# normalize_venue (named target)
# =====================================================================

class TestNormalizeVenue:
    def test_kalshi(self):
        assert sg.normalize_venue("kalshi") == "kalshi"

    def test_polymarket_us(self):
        assert sg.normalize_venue("polymarket_us") == "polymarket_us"

    def test_aliases(self):
        assert sg.normalize_venue("polymarket") == "polymarket_us"
        assert sg.normalize_venue("polymarket-us") == "polymarket_us"
        assert sg.normalize_venue("pmus") == "polymarket_us"

    def test_case_insensitive(self):
        assert sg.normalize_venue("KALSHI") == "kalshi"
        assert sg.normalize_venue("Polymarket_US") == "polymarket_us"

    def test_whitespace(self):
        assert sg.normalize_venue("  kalshi  ") == "kalshi"

    def test_empty(self):
        assert sg.normalize_venue("") == ""
        assert sg.normalize_venue(None) == ""

    def test_unknown_venue_passthrough(self):
        assert sg.normalize_venue("binance") == "binance"
        assert sg.normalize_venue("okx") == "okx"


# =====================================================================
# maker_fee_dollars_per_contract (named target)
# =====================================================================

class TestMakerFeeDollarsPerContract:
    def test_polymarket_us_is_free(self):
        assert sg.maker_fee_dollars_per_contract("polymarket_us", 5000) == 0.0
        assert sg.maker_fee_dollars_per_contract("polymarket_us", 0) == 0.0

    def test_kalshi_maker_free_series(self):
        assert sg.maker_fee_dollars_per_contract("kalshi", 5000, "KXBTC15M") == 0.0
        assert sg.maker_fee_dollars_per_contract("kalshi", 5000, "KXETH15M") == 0.0

    def test_kalshi_unknown_series_raises(self):
        with pytest.raises(ValueError, match="unknown Kalshi series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000, "KXBTC1H")

    def test_kalshi_no_ticker_raises(self):
        with pytest.raises(ValueError, match="without a ticker/series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000, None)
        with pytest.raises(ValueError, match="without a ticker/series"):
            sg.maker_fee_dollars_per_contract("kalshi", 5000, "")

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError, match="unknown venue"):
            sg.maker_fee_dollars_per_contract("binance", 5000, "BTCUSDT")

    def test_venue_alias_applies(self):
        assert sg.maker_fee_dollars_per_contract("pmus", 5000, "X") == 0.0

    def test_none_venue(self):
        with pytest.raises(ValueError, match="unknown venue"):
            sg.maker_fee_dollars_per_contract(None, 5000, "KXBTC15M")


# =====================================================================
# maker_fee_cents_per_contract (named target)
# =====================================================================

class TestMakerFeeCentsPerContract:
    def test_polymarket_us_is_free(self):
        assert sg.maker_fee_cents_per_contract("polymarket_us", 5000) == 0.0

    def test_kalshi_maker_free_series(self):
        assert sg.maker_fee_cents_per_contract("kalshi", 5000, "KXBTC15M") == 0.0

    def test_unknown_series_raises(self):
        with pytest.raises(ValueError):
            sg.maker_fee_cents_per_contract("kalshi", 5000, "KXBTC1H")

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError):
            sg.maker_fee_cents_per_contract("binance", 5000, "BTCUSDT")


# =====================================================================
# fee_cents_for_row (named target)
# =====================================================================

class TestFeeCentsForRow:
    def test_supplied_fee_cents_used(self):
        row = _row(venue="kalshi", entry_price_cents=5000,
                   ticker="KXBTC1H", fee_cents=2.5)
        assert sg.fee_cents_for_row(row) == 2.5

    def test_supplied_fee_cents_nan_ignored(self):
        row = _row(venue="kalshi", entry_price_cents=5000,
                   ticker="KXBTC15M", fee_cents=float("nan"))
        assert sg.fee_cents_for_row(row) == 0.0

    def test_maker_free_series_computed_zero(self):
        row = _row(venue="kalshi", entry_price_cents=5000,
                   ticker="KXBTC15M")
        assert sg.fee_cents_for_row(row) == 0.0

    def test_unknown_series_raises(self):
        row = _row(venue="kalshi", entry_price_cents=5000,
                   ticker="KXBTC1H")
        with pytest.raises(ValueError):
            sg.fee_cents_for_row(row)

    def test_missing_ticker_raises(self):
        row = _row(venue="kalshi", entry_price_cents=5000, ticker=None)
        with pytest.raises(ValueError):
            sg.fee_cents_for_row(row)

    def test_contracts_default_one(self):
        row = _row(venue="polymarket_us", entry_price_cents=5000,
                   ticker="CPC-BTC-UP", contracts=2)
        assert sg.fee_cents_for_row(row) == 0.0


# =====================================================================
# fee_cents_series (named target)
# =====================================================================

class TestFeeCentsSeries:
    def test_empty_frame(self):
        df = pd.DataFrame(columns=["venue", "entry_price_cents", "ticker",
                                   "contracts", "fee_cents"])
        result = sg.fee_cents_series(df)
        assert len(result) == 0

    def test_maker_free_series(self):
        df = pd.DataFrame([
            _row(venue="kalshi", entry_price_cents=5000,
                 ticker="KXBTC15M", contracts=1),
            _row(venue="polymarket_us", entry_price_cents=5000,
                 ticker="CPC-BTC-UP", contracts=2),
        ])
        result = sg.fee_cents_series(df)
        assert list(result) == [0.0, 0.0]

    def test_supplied_fee_cents_used(self):
        df = pd.DataFrame([
            _row(venue="kalshi", entry_price_cents=5000,
                 ticker="KXBTC15M", contracts=1, fee_cents=3.5),
        ])
        result = sg.fee_cents_series(df)
        assert list(result) == [3.5]

    def test_missing_contracts_defaults_one(self):
        df = pd.DataFrame([
            _row(venue="polymarket_us", entry_price_cents=5000,
                 ticker="CPC-BTC-UP", contracts=None),
        ])
        result = sg.fee_cents_series(df)
        assert list(result) == [0.0]

    def test_rounding(self):
        df = pd.DataFrame([
            _row(venue="kalshi", entry_price_cents=5000,
                 ticker="KXBTC15M", contracts=1, fee_cents=1.2345678),
        ])
        result = sg.fee_cents_series(df)
        assert list(result) == [1.234568]


# =====================================================================
# timeframe_from_ticker (named target)
# =====================================================================

class TestTimeframeFromTicker:
    def test_kalshi_15m(self):
        assert sg.timeframe_from_ticker("KXBTC15M-26NOV0521") == "15m"

    def test_kalshi_daily_no_timeframe(self):
        assert sg.timeframe_from_ticker("KXBTCD-26NOV05") is None

    def test_pm_1h(self):
        assert sg.timeframe_from_ticker("cpceth-updown-1h-xyz") == "1h"

    def test_pm_1d(self):
        assert sg.timeframe_from_ticker("cpc-btc-updown-1d-xyz") == "1d"

    def test_5m(self):
        assert sg.timeframe_from_ticker("KXBTC5M-xyz") == "5m"

    def test_case_insensitive_suffix(self):
        assert sg.timeframe_from_ticker("KXBTC15M-xyz") == "15m"
        assert sg.timeframe_from_ticker("kxbtc15m-xyz") == "15m"

    def test_empty(self):
        assert sg.timeframe_from_ticker("") is None
        assert sg.timeframe_from_ticker(None) is None

    def test_no_digits(self):
        assert sg.timeframe_from_ticker("ABCD-xyz") is None


# =====================================================================
# normalize_fill_frame
# =====================================================================

class TestNormalizeFillFrame:
    def test_basic(self):
        df = pd.DataFrame([_row()])
        result = sg.normalize_fill_frame(df, source="test")
        assert len(result) == 1
        assert result.iloc[0]["venue"] == "kalshi"
        assert bool(result.iloc[0]["filled"]) is True
        assert result.iloc[0]["outcome"] == 1.0

    def test_missing_raises(self):
        df = pd.DataFrame([{"venue": "kalshi"}])
        with pytest.raises(ValueError, match="missing required columns"):
            sg.normalize_fill_frame(df, source="test")

    def test_venue_normalized(self):
        row = _row(venue="POLYMARKET-US")
        df = pd.DataFrame([row])
        result = sg.normalize_fill_frame(df, source="test")
        assert result.iloc[0]["venue"] == "polymarket_us"

    def test_outcome_labels(self):
        cases = [
            ("yes", 1.0), ("no", 0.0), ("true", 1.0), ("false", 0.0),
            ("y", 1.0), ("n", 0.0), ("won", 1.0), ("lost", 0.0),
            ("1", 1.0), ("0", 0.0), (1, 1.0), (0, 0.0),
            (True, 1.0), (False, 0.0),
        ]
        for label, expected in cases:
            df = pd.DataFrame([_row(outcome=label)])
            result = sg.normalize_fill_frame(df, source="test")
            assert result.iloc[0]["outcome"] == expected, f"label {label!r}"

    def test_outcome_nan_for_unknown(self):
        df = pd.DataFrame([_row(outcome="maybe")])
        result = sg.normalize_fill_frame(df, source="test")
        assert pd.isna(result.iloc[0]["outcome"])


# =====================================================================
# rows_from_honest_fill_simulator
# =====================================================================

class TestRowsFromHonestFillSimulator:
    def test_basic(self):
        rows = [{
            "ticker": "KXBTC15M-26NOV0521",
            "entry_price_c": 5000, "fill_price_c": 5001,
            "order_size": 1, "filled": True,
            "expiry_pnl_c": 10.0, "result": "yes",
            "fill_class": "sweep",
            "mid_markout_1g_c": 1.0, "mid_markout_5g_c": 2.0,
            "mid_markout_30g_c": 3.0, "mid_markout_60g_c": 4.0,
        }]
        result = sg.rows_from_honest_fill_simulator(rows)
        assert len(result) == 1
        assert result.iloc[0]["venue"] == "kalshi"
        assert result.iloc[0]["ticker"] == "KXBTC15M-26NOV0521"
        assert result.iloc[0]["timeframe"] == "15m"
        assert result.iloc[0]["side"] == "YES"
        assert result.iloc[0]["window_id"] == "KXBTC15M-26NOV0521"
        assert result.iloc[0]["sweep_or_noise"] == "sweep"
        assert result.iloc[0]["contracts"] == 1.0
        assert result.iloc[0]["outcome"] == 1.0
        assert result.iloc[0]["pnl_cents"] == 10.0

    def test_missing_ticker_raises(self):
        rows = [{"entry_price_c": 5000}]
        with pytest.raises(ValueError, match="ticker column"):
            sg.rows_from_honest_fill_simulator(rows)

    def test_venue_from_default(self):
        rows = [{"ticker": "KXBTC15M-26NOV0521", "entry_price_c": 5000,
                 "order_size": 1, "filled": True, "expiry_pnl_c": 10.0,
                 "result": "yes", "fill_class": "sweep"}]
        result = sg.rows_from_honest_fill_simulator(rows,
                                                   default_venue="polymarket_us")
        assert result.iloc[0]["venue"] == "polymarket_us"

    def test_contracts_from_order_size(self):
        rows = [{"ticker": "KXBTC15M-26NOV0521", "entry_price_c": 5000,
                 "order_size": 5, "filled": True, "expiry_pnl_c": 10.0,
                 "result": "yes", "fill_class": "sweep"}]
        result = sg.rows_from_honest_fill_simulator(rows)
        assert result.iloc[0]["contracts"] == 5.0

    def test_empty(self):
        with pytest.raises(ValueError, match="ticker column"):
            sg.rows_from_honest_fill_simulator([])


# =====================================================================
# bucket_counts
# =====================================================================

class TestBucketCounts:
    def test_basic(self):
        rows = [_row(venue="kalshi", timeframe="15m", ticker="T1",
                     filled=True, outcome=1.0, window_id="W1"),
                _row(venue="kalshi", timeframe="15m", ticker="T1",
                     filled=False, outcome=None, window_id="W1"),
                _row(venue="kalshi", timeframe="15m", ticker="T2",
                     filled=True, outcome=0.0, window_id="W2")]
        df = pd.DataFrame(rows)
        counts = sg.bucket_counts(df)
        key = ("kalshi", "15m")
        assert key in counts
        assert counts[key]["n_fill_rows"] == 3
        assert counts[key]["n_filled"] == 2
        assert counts[key]["n_resolved_expiries"] == 2
        assert counts[key]["n_distinct_windows"] == 2
        assert counts[key]["n_distinct_markets"] == 2

    def test_empty(self):
        df = pd.DataFrame(columns=["venue", "timeframe", "ticker", "filled",
                                   "outcome", "window_id"])
        assert sg.bucket_counts(df) == {}


# =====================================================================
# sample_gate
# =====================================================================

class TestSampleGate:
    def test_all_buckets_empty(self):
        df = pd.DataFrame(columns=["venue", "timeframe", "ticker", "side",
                                   "entry_price_cents", "filled", "pnl_cents",
                                   "outcome", "sweep_or_noise", "window_id"])
        result = sg.sample_gate(df)
        assert result["global"]["promote"] is False
        assert result["global"]["blocked"] is True
        assert "no fill rows captured" in result["global"]["reasons"][0]

    def test_bucket_meets_floors(self):
        rows = []
        for i in range(350):
            rows.append(_row(venue="kalshi", timeframe="15m",
                             ticker="KXBTC15M-26NOV0521", filled=True,
                             outcome=1.0 if i % 2 == 0 else 0.0,
                             window_id=f"W{i//10}"))
        df = pd.DataFrame(rows)
        result = sg.sample_gate(df, min_fills=300, min_expiries=10)
        b = result["buckets"]["kalshi|15m"]
        assert b["has_data"] is True
        assert b["meets_fill_floor"] is True
        assert b["meets_expiry_floor"] is True
        assert result["global"]["promote"] is True

    def test_bucket_fails_fill_floor(self):
        rows = []
        for i in range(50):
            rows.append(_row(venue="kalshi", timeframe="15m",
                             ticker=f"T{i%5}", filled=True,
                             outcome=1.0, window_id=f"W{i}"))
        df = pd.DataFrame(rows)
        result = sg.sample_gate(df)
        b = result["buckets"]["kalshi|15m"]
        assert b["meets_fill_floor"] is False
        assert result["global"]["promote"] is False

    def test_bucket_fails_expiry_floor(self):
        rows = []
        for i in range(500):
            rows.append(_row(venue="kalshi", timeframe="15m", ticker="T1",
                             filled=True, outcome=1.0, window_id="W1"))
        df = pd.DataFrame(rows)
        result = sg.sample_gate(df)
        b = result["buckets"]["kalshi|15m"]
        assert b["meets_fill_floor"] is True
        assert b["meets_expiry_floor"] is False
        assert result["global"]["promote"] is False


# =====================================================================
# honest_fill_pnl_cents
# =====================================================================

class TestHonestFillPnlCents:
    def test_basic(self):
        df = pd.DataFrame([
            _row(filled=True, pnl_cents=100.0, fee_cents=10.0),
            _row(filled=True, pnl_cents=50.0, fee_cents=5.0),
            _row(filled=False, pnl_cents=200.0, fee_cents=0.0),
        ])
        result = sg.honest_fill_pnl_cents(df)
        assert len(result) == 2
        assert result.iloc[0] == 90.0
        assert result.iloc[1] == 45.0

    def test_empty(self):
        df = pd.DataFrame(columns=["filled", "pnl_cents", "fee_cents",
                                   "venue", "entry_price_cents", "ticker"])
        result = sg.honest_fill_pnl_cents(df)
        assert len(result) == 0

    def test_all_unfilled(self):
        df = pd.DataFrame([
            _row(filled=False, pnl_cents=100.0, fee_cents=0.0),
        ])
        result = sg.honest_fill_pnl_cents(df)
        assert len(result) == 0


# =====================================================================
# equity_metrics
# =====================================================================

class TestEquityMetrics:
    def test_basic(self):
        pnl = [10.0, -5.0, 20.0, -2.0]
        price = [5000.0, 5000.0, 5000.0, 5000.0]
        m = sg.equity_metrics(pnl, price)
        assert m["n_trades"] == 4
        assert m["mean_net_pnl_cents"] == 5.75
        assert 0.0 <= m["win_rate_pct"] <= 100.0
        assert m["final_equity"] > 0

    def test_empty(self):
        m = sg.equity_metrics([], [])
        assert m["n_trades"] == 0
        assert m["sharpe"] == 0.0
        assert m["max_dd_pct"] == 0.0
        assert m["final_equity"] == 1.0

    def test_single_trade(self):
        m = sg.equity_metrics([10.0], [5000.0])
        assert m["n_trades"] == 1
        assert m["sharpe"] == 0.0
        assert m["mean_net_pnl_cents"] == 10.0


# =====================================================================
# trade_level_statistics
# =====================================================================

class TestTradeLevelStatistics:
    def test_basic(self):
        rows = [_row(venue="kalshi", timeframe="15m", ticker="KXBTC15M-26NOV0521",
                     filled=True, pnl_cents=100.0, entry_price_cents=5000,
                     outcome=1.0),
                _row(venue="kalshi", timeframe="15m", ticker="KXBTC15M-26NOV0521",
                     filled=True, pnl_cents=-50.0, entry_price_cents=5000,
                     outcome=0.0)]
        df = pd.DataFrame(rows)
        result = sg.trade_level_statistics(df)
        key = "kalshi|15m"
        assert key in result
        assert result[key]["n_trades"] == 2
        assert result[key]["ev_cents_per_contract"] == 25.0

    def test_empty_bucket(self):
        df = pd.DataFrame(columns=["venue", "timeframe", "ticker", "side",
                                   "filled", "pnl_cents", "entry_price_cents",
                                   "outcome", "sweep_or_noise", "window_id"])
        result = sg.trade_level_statistics(df)
        assert result == {}


# =====================================================================
# stationary_block_bootstrap
# =====================================================================

class TestStationaryBlockBootstrap:
    def test_basic(self):
        values = [1.0, 2.0, 3.0, 4.0, 5.0] * 10
        result = sg.stationary_block_bootstrap(values, n_boot=100,
                                               mean_block=5.0, seed=42)
        assert result["n"] == 50
        assert result["n_boot"] == 100
        assert result["mean"] == 3.0
        assert result["mean_block"] == 5.0
        assert "lcb95" in result
        assert "ucb95" in result
        assert "frac_below_zero" in result
        assert "seed" in result

    def test_empty(self):
        result = sg.stationary_block_bootstrap([])
        assert result["n"] == 0
        assert math.isnan(result["mean"])
        assert math.isnan(result["lcb95"])

    def test_single_value(self):
        result = sg.stationary_block_bootstrap([5.0], n_boot=10, seed=1)
        assert result["n"] == 1
        assert result["mean"] == 5.0
        assert result["std"] == 0.0


# =====================================================================
# bootstrap_ev_lcb
# =====================================================================

class TestBootstrapEvLcb:
    def test_basic(self):
        df = pd.DataFrame([
            _row(filled=True, pnl_cents=10.0, contracts=1.0),
            _row(filled=True, pnl_cents=-5.0, contracts=1.0),
        ])
        result = sg.bootstrap_ev_lcb(df, n_boot=100, seed=42)
        assert result["n"] == 2
        assert "ev_cents_per_contract" in result
        assert "lcb95_cents_per_contract" in result
        assert "boot" in result

    def test_empty(self):
        df = pd.DataFrame(columns=["filled", "pnl_cents", "contracts",
                                   "venue", "entry_price_cents", "ticker"])
        result = sg.bootstrap_ev_lcb(df)
        assert result["n"] == 0
        assert math.isnan(result["ev_cents_per_contract"])
        assert math.isnan(result["lcb95_cents_per_contract"])


# =====================================================================
# benjamini_hochberg
# =====================================================================

class TestBenjaminiHochberg:
    def test_basic(self):
        p_values = [0.01, 0.02, 0.03, 0.5, 0.9]
        result = sg.benjamini_hochberg(p_values, alpha=0.05)
        assert result["n_tests"] == 5
        assert result["alpha"] == 0.05
        assert len(result["reject"]) == 5
        assert len(result["p_adjusted"]) == 5
        assert bool(result["reject"][0]) is True

    def test_empty(self):
        result = sg.benjamini_hochberg([])
        assert result["n_tests"] == 0
        assert len(result["reject"]) == 0
        assert len(result["p_adjusted"]) == 0


# =====================================================================
# subband_bands
# =====================================================================

class TestSubbandBands:
    def test_default_bands(self):
        rows = [_row(filled=True, pnl_cents=10.0, entry_price_cents=7200),
                _row(filled=True, pnl_cents=20.0, entry_price_cents=7600),
                _row(filled=True, pnl_cents=30.0, entry_price_cents=8100),
                _row(filled=True, pnl_cents=40.0, entry_price_cents=9000)]
        df = pd.DataFrame(rows)
        bands = sg.subband_bands(df)
        assert len(bands) == 3
        assert bands[0][0] == "70-75c"
        assert bands[1][0] == "75-80c"
        assert bands[2][0] == "80-85c"

    def test_custom_bands(self):
        df = pd.DataFrame([_row(filled=True, pnl_cents=10.0,
                                entry_price_cents=5000)])
        bands = sg.subband_bands(df, bands=[(40, 60)])
        assert len(bands) == 1
        assert bands[0][0] == "40-60c"

    def test_empty(self):
        df = pd.DataFrame(columns=["filled", "pnl_cents", "entry_price_cents"])
        bands = sg.subband_bands(df)
        # Default bands are always returned, even for empty data
        assert len(bands) == 3
        assert all(len(sub) == 0 for _, sub in bands)


# =====================================================================
# sweep_subbands_with_fdr
# =====================================================================

class TestSweepSubbandsWithFdr:
    def test_basic(self):
        rows = [_row(filled=True, pnl_cents=100.0, entry_price_cents=7200,
                     contracts=1.0),
                _row(filled=True, pnl_cents=-10.0, entry_price_cents=7600,
                     contracts=1.0)]
        df = pd.DataFrame(rows)
        result = sg.sweep_subbands_with_fdr(df, n_boot=50, seed=42)
        assert "bands" in result
        assert "bh" in result
        assert "n_promotable" in result
        assert "surviving_bands" in result
        assert result["alpha"] == 0.05
        assert result["n_boot"] == 50

    def test_empty(self):
        df = pd.DataFrame(columns=["filled", "pnl_cents", "entry_price_cents",
                                   "contracts", "venue", "ticker", "timeframe"])
        result = sg.sweep_subbands_with_fdr(df, n_boot=50, seed=42)
        assert result["n_promotable"] == 0
        assert result["surviving_bands"] == []


# =====================================================================
# pass_criteria
# =====================================================================

class TestPassCriteria:
    def test_all_pass(self):
        bucket_stats = {"venue": "kalshi", "timeframe": "15m", "n_trades": 10}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        result = sg.pass_criteria(
            bucket_stats, sample_gate_result,
            lcb95_cents_per_contract=1.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        assert result["verdict"] == "GO"
        assert result["ready"] == True
        assert len(result["reasons"]) == 0

    def test_lcb_not_positive(self):
        bucket_stats = {"venue": "kalshi", "timeframe": "15m"}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        result = sg.pass_criteria(
            bucket_stats, sample_gate_result,
            lcb95_cents_per_contract=-0.5,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        assert result["verdict"] == "NO-GO"
        assert result["ready"] == False
        assert any("lcb95" in r.lower() for r in result["reasons"])

    def test_sample_floor_blocked(self):
        bucket_stats = {"venue": "kalshi", "timeframe": "15m"}
        sample_gate_result = {"global": {"blocked": True,
                                         "reasons": ["bucket below floor"]}}
        result = sg.pass_criteria(
            bucket_stats, sample_gate_result,
            lcb95_cents_per_contract=1.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        assert result["verdict"] == "NO-GO"
        assert result["ready"] == False

    def test_drawdown_exceeds_shield(self):
        bucket_stats = {"venue": "kalshi", "timeframe": "15m"}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        result = sg.pass_criteria(
            bucket_stats, sample_gate_result,
            lcb95_cents_per_contract=1.0,
            markout_30s_cents=2.0,
            expiry_markout_cents=3.0,
            max_dd_pct=15.0,
        )
        assert result["verdict"] == "NO-GO"
        assert result["ready"] == False
        assert any("drawdown" in r.lower() for r in result["reasons"])

    def test_markout_nan(self):
        bucket_stats = {"venue": "kalshi", "timeframe": "15m"}
        sample_gate_result = {"global": {"blocked": False, "reasons": []}}
        result = sg.pass_criteria(
            bucket_stats, sample_gate_result,
            lcb95_cents_per_contract=1.0,
            markout_30s_cents=float("nan"),
            expiry_markout_cents=3.0,
            max_dd_pct=5.0,
        )
        assert result["verdict"] == "NO-GO"
        assert result["ready"] == False


# =====================================================================
# evaluate_bucket
# =====================================================================

class TestEvaluateBucket:
    def test_basic(self):
        rows = [_row(venue="kalshi", timeframe="15m", ticker="KXBTC15M-26NOV0521",
                     filled=True, pnl_cents=10.0, entry_price_cents=5000,
                     outcome=1.0, window_id=f"W{i//5}", contracts=1.0,
                     fee_cents=0.0)
                for i in range(400)]
        df = pd.DataFrame(rows)
        result = sg.evaluate_bucket(df, "kalshi", "15m", n_boot=100, seed=42)
        assert result["bucket"] == "kalshi|15m"
        assert "stats" in result
        assert "sample_gate" in result
        assert "bootstrap" in result
        assert "criteria" in result
        assert "verdict" in result["criteria"]
        assert result["criteria"]["verdict"] in ("GO", "NO-GO")

    def test_empty(self):
        df = pd.DataFrame(columns=["venue", "timeframe", "ticker", "side",
                                   "filled", "pnl_cents", "entry_price_cents",
                                   "outcome", "sweep_or_noise", "window_id",
                                   "contracts", "fee_cents"])
        result = sg.evaluate_bucket(df, "kalshi", "15m", n_boot=10, seed=1)
        assert result["bucket"] == "kalshi|15m"
        assert result["criteria"]["verdict"] in ("GO", "NO-GO")

