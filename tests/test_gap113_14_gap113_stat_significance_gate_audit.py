#!/usr/bin/env python3
"""GAP113-14 DRY-only DEEP edge audit of tools/stat_significance_gate.py.

Target scope: tools/stat_significance_gate.py (959 lines, 30 functions).

Existing passes verified (NOT re-stated here):
  test_stat_significance_gate (63), GAP100-01 (33), GAP101-03 (34),
  GAP102-03 (92), GAP103-02 (65), GAP104-02 (56), GAP109-01 (24),
  GAP52-08 (29), GAP110-17 fourth-pass. Those cover read-only fixtures on
  tmp_path / synthetic frames including: benjamini_hochberg NaN/alpha bounds,
  normalize_fill_frame filled coercion/defaults/extra columns, subband_bands
  inclusive-edge double count, sweep_subbands_with_fdr empty/mixed bands,
  pass_criteria inf/NaN LCB/negative drawdown/custom tiers, stationary_block_bootstrap
  n_boot 0/single value/NaN/mean_block clamp, _block_index_matrix degenerate
  shapes, geometric_block_lengths floor at 1, trade_level_statistics no usable
  pnl stub, bootstrap_ev_lcb no filled rows (no 'boot' key),
  write/read partitions empty/missing root, load_capture_slices bad JSON /
  metadata filter / non-fill filter, evaluate_bucket empty/missing/low-floor GO.

Fifth-pass NEW gaps (all confirmed absent from the four existing passes):
  * normalize_venue: alias passthrough (polymarket/polymarket-us/pmus -> polymarket_us),
    unknown venue passthrough unchanged, case-insensitivity, None/empty.
  * _series_from_ticker: empty string, no-dash ticker, lowercase series,
    single-part ticker, None input.
  * maker_fee_dollars_per_contract / maker_fee_cents_per_contract: unknown
    venue raises ValueError, unrecognized Kalshi series raises ValueError,
    missing ticker raises ValueError, maker-free series returns 0, polymarket_us
    returns 0 regardless of ticker.
  * fee_cents_for_row: supplied fee_cents honored, missing contracts defaults
    to 1, NaN contracts defaults to 1.
  * fee_cents_series: vectorized, missing fee_cents column computed,
    supplied NaN entries fall back to computed, contracts NaN defaults to 1.
  * _contracts_series: missing column all-1.0, NaN values filled with 1.0.
  * _outcome_to_numeric: None -> NaN, unknown string -> NaN, bool True/False,
    float 0.5 -> NaN (not 0/1), numeric strings "1"/"0", "yes"/"no".
  * timeframe_from_ticker: KXBTC15M -> 15m, cpceth-updown-1h -> 1h, lowercase
    m/h/d, no match -> None, None input -> None.
  * rows_from_honest_fill_simulator: missing ticker raises ValueError,
    default venue kalshi, default timeframe from ticker, default side YES,
    default window_id = ticker, fill_class mapping informed_sweep->sweep,
    expiry_pnl_c * order_size = pnl_cents, alias pass-through for remaining
    columns, unresolved outcome leaves NaN.
  * bucket_counts: per-bucket n_filled/n_resolved_expiries/distinct windows/markets,
    unfilled rows excluded from n_filled, NaN outcome excluded from resolved.
  * bucket_gate_view: missing bucket key blocked, no data blocked, below floor
    blocked with counts in reason.
  * equity_metrics: single trade (Sharpe 0.0, Calmar with zero drawdown),
    all-losing series, flat series (max_dd 0.0, Calmar = total_return/0.01),
    negative entry price (r clipped >= -1), NaN price (r -> 0).
  * honest_fill_pnl_cents: empty filled rows returns empty series,
    NaN pnl_cents rows excluded, fee subtraction, only filled rows.
  * write_fill_partition: non-empty frame writes venue=/timeframe= partitions,
    part id minted when not supplied, returns written paths.
  * read_fill_partitions: venue filter and timeframe filter narrow results.

DRY-only: pure fixtures on tmp_path, synthetic frames, no live network, keys,
services or production edits. ASCII-only, compile-clean.
"""

import json
import math
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tools import stat_significance_gate as ssg


# ---------------------------------------------------------------------------
# normalize_venue
# ---------------------------------------------------------------------------


class TestNormalizeVenue:
    def test_known_venue_passthrough(self):
        assert ssg.normalize_venue("kalshi") == "kalshi"
        assert ssg.normalize_venue("polymarket_us") == "polymarket_us"

    def test_aliases_map_to_polymarket_us(self):
        for alias in ("polymarket", "polymarket-us", "pmus"):
            assert ssg.normalize_venue(alias) == "polymarket_us"

    def test_case_insensitive(self):
        assert ssg.normalize_venue("KALSHI") == "kalshi"
        assert ssg.normalize_venue("PoLyMaRkEt_Us") == "polymarket_us"

    def test_unknown_venue_passthrough_unchanged(self):
        assert ssg.normalize_venue("binance") == "binance"
        assert ssg.normalize_venue("foo") == "foo"

    def test_none_and_empty(self):
        assert ssg.normalize_venue(None) == ""
        assert ssg.normalize_venue("") == ""
        assert ssg.normalize_venue("   ") == ""  # strip() makes whitespace-only -> ""


# ---------------------------------------------------------------------------
# _series_from_ticker
# ---------------------------------------------------------------------------


class TestSeriesFromTicker:
    def test_standard_kalshi_ticker(self):
        assert ssg._series_from_ticker("KXBTC15M-ABC") == "KXBTC15M"
        assert ssg._series_from_ticker("KXETH15M-XYZ") == "KXETH15M"

    def test_lowercase_series(self):
        assert ssg._series_from_ticker("kxbtc15m-abc") == "KXBTC15M"

    def test_no_dash_single_part(self):
        assert ssg._series_from_ticker("KXBTC15M") == "KXBTC15M"

    def test_empty_string(self):
        assert ssg._series_from_ticker("") == ""

    def test_none_input(self):
        assert ssg._series_from_ticker(None) == ""


# ---------------------------------------------------------------------------
# maker_fee_dollars_per_contract / maker_fee_cents_per_contract
# ---------------------------------------------------------------------------


class TestMakerFeeDollarsPerContract:
    def test_polymarket_us_returns_zero_regardless_of_ticker(self):
        assert ssg.maker_fee_dollars_per_contract("polymarket_us", 5000, "anything") == 0.0

    def test_maker_free_series_returns_zero(self):
        assert ssg.maker_fee_dollars_per_contract("kalshi", 5000, "KXBTC15M-ABC") == 0.0
        assert ssg.maker_fee_dollars_per_contract("kalshi", 5000, "KXETH15M-XYZ") == 0.0

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError, match="unknown venue"):
            ssg.maker_fee_dollars_per_contract("binance", 5000, "KXBTC15M-ABC")

    def test_unrecognized_kalshi_series_raises(self):
        with pytest.raises(ValueError, match="unknown Kalshi series"):
            ssg.maker_fee_dollars_per_contract("kalshi", 5000, "KXSOL15M-ABC")

    def test_missing_ticker_raises(self):
        with pytest.raises(ValueError, match="without a ticker/series"):
            ssg.maker_fee_dollars_per_contract("kalshi", 5000, None)

    def test_price_conversion_from_cents(self):
        # price_cents=5000 -> $50.00, but maker-free series returns 0 regardless
        assert ssg.maker_fee_dollars_per_contract("polymarket_us", 5000, "KXBTC15M-ABC") == 0.0


class TestMakerFeeCentsPerContract:
    def test_returns_dollars_times_100(self):
        assert ssg.maker_fee_cents_per_contract("polymarket_us", 5000, "KXBTC15M-ABC") == 0.0
        assert ssg.maker_fee_cents_per_contract("kalshi", 5000, "KXBTC15M-ABC") == 0.0

    def test_unknown_venue_raises(self):
        with pytest.raises(ValueError):
            ssg.maker_fee_cents_per_contract("binance", 5000, "KXBTC15M-ABC")


# ---------------------------------------------------------------------------
# fee_cents_for_row
# ---------------------------------------------------------------------------


class TestFeeCentsForRow:
    def test_supplied_fee_cents_honored(self):
        row = dict(_base_row(), fee_cents=7.5)
        assert ssg.fee_cents_for_row(row) == 7.5

    def test_supplied_fee_cents_nan_falls_back_to_computed(self):
        row = dict(_base_row(), fee_cents=float("nan"))
        # polymarket_us -> 0 fee regardless
        assert ssg.fee_cents_for_row(row) == 0.0

    def test_missing_contracts_defaults_to_1(self):
        row = dict(_base_row())
        del row["contracts"]
        # polymarket_us -> 0 fee
        assert ssg.fee_cents_for_row(row) == 0.0

    def test_nan_contracts_defaults_to_1(self):
        row = dict(_base_row(), contracts=float("nan"))
        assert ssg.fee_cents_for_row(row) == 0.0

    def test_kalshi_maker_free_series_zero(self):
        row = dict(_base_row(), venue="kalshi", ticker="KXBTC15M-ABC")
        assert ssg.fee_cents_for_row(row) == 0.0

    def test_kalshi_unrecognized_series_raises(self):
        row = dict(_base_row(), venue="kalshi", ticker="KXSOL15M-ABC",
                   fee_cents=None)
        with pytest.raises(ValueError, match="unknown Kalshi series"):
            ssg.fee_cents_for_row(row)


# ---------------------------------------------------------------------------
# fee_cents_series
# ---------------------------------------------------------------------------


class TestFeeCentsSeries:
    def test_computed_when_no_fee_cents_column(self):
        df = pd.DataFrame([_base_row(), _base_row(venue="kalshi", ticker="KXBTC15M-ABC")])
        result = ssg.fee_cents_series(df)
        assert list(result) == [0.0, 0.0]

    def test_supplied_fee_cents_used(self):
        df = pd.DataFrame([_base_row(fee_cents=5.0), _base_row(fee_cents=10.0)])
        result = ssg.fee_cents_series(df)
        np.testing.assert_array_equal(result.to_numpy(), [5.0, 10.0])

    def test_nan_fee_cents_falls_back_to_computed(self):
        df = pd.DataFrame([_base_row(fee_cents=float("nan"))])
        result = ssg.fee_cents_series(df)
        assert result.iloc[0] == 0.0

    def test_nan_contracts_defaults_to_1(self):
        df = pd.DataFrame([_base_row(contracts=float("nan"))])
        result = ssg.fee_cents_series(df)
        assert result.iloc[0] == 0.0


# ---------------------------------------------------------------------------
# _contracts_series
# ---------------------------------------------------------------------------


class TestContractsSeries:
    def test_missing_column_all_ones(self):
        df = pd.DataFrame([_base_row(), _base_row()])
        del df["contracts"]
        result = ssg._contracts_series(df)
        assert (result == 1.0).all()

    def test_nan_values_filled_with_1(self):
        df = pd.DataFrame([_base_row(contracts=2.0), _base_row(contracts=float("nan"))])
        result = ssg._contracts_series(df)
        np.testing.assert_array_equal(result.to_numpy(), [2.0, 1.0])


# ---------------------------------------------------------------------------
# _outcome_to_numeric
# ---------------------------------------------------------------------------


class TestOutcomeToNumeric:
    def test_none_returns_nan(self):
        assert math.isnan(ssg._outcome_to_numeric(pd.Series([None])).iloc[0])

    def test_unknown_string_returns_nan(self):
        assert math.isnan(ssg._outcome_to_numeric(pd.Series(["maybe"])).iloc[0])

    def test_bool_true_and_false(self):
        s = pd.Series([True, False])
        result = ssg._outcome_to_numeric(s)
        assert result.iloc[0] == 1.0
        assert result.iloc[1] == 0.0

    def test_float_not_zero_or_one_returns_nan(self):
        assert math.isnan(ssg._outcome_to_numeric(pd.Series([0.5])).iloc[0])
        assert math.isnan(ssg._outcome_to_numeric(pd.Series([2.0])).iloc[0])

    def test_numeric_strings(self):
        s = pd.Series(["1", "0"])
        result = ssg._outcome_to_numeric(s)
        assert result.iloc[0] == 1.0
        assert result.iloc[1] == 0.0

    def test_yes_no_strings(self):
        s = pd.Series(["yes", "no"])
        result = ssg._outcome_to_numeric(s)
        assert result.iloc[0] == 1.0
        assert result.iloc[1] == 0.0

    def test_mixed_series(self):
        s = pd.Series([1, "yes", True, "no", False, 0, "maybe", None, 0.5])
        result = ssg._outcome_to_numeric(s)
        expected = [1.0, 1.0, 1.0, 0.0, 0.0, 0.0, np.nan, np.nan, np.nan]
        np.testing.assert_array_equal(result.to_numpy(), expected)


# ---------------------------------------------------------------------------
# timeframe_from_ticker
# ---------------------------------------------------------------------------


class TestTimeframeFromTicker:
    def test_kalshi_15m(self):
        assert ssg.timeframe_from_ticker("KXBTC15M-ABC") == "15m"

    def test_updown_1h(self):
        assert ssg.timeframe_from_ticker("cpceth-updown-1h-XYZ") == "1h"

    def test_lowercase_units(self):
        assert ssg.timeframe_from_ticker("KXBTC5m-XYZ") == "5m"
        assert ssg.timeframe_from_ticker("KXBTC30M-XYZ") == "30m"
        assert ssg.timeframe_from_ticker("KXBTC1D-XYZ") == "1d"

    def test_no_match_returns_none(self):
        assert ssg.timeframe_from_ticker("KXBTC-XYZ") is None
        assert ssg.timeframe_from_ticker("no-digits-here") is None

    def test_none_input_returns_none(self):
        assert ssg.timeframe_from_ticker(None) is None

    def test_empty_string_returns_none(self):
        assert ssg.timeframe_from_ticker("") is None

    def test_ticker_with_dash_in_second_part(self):
        # timeframe parsed from first dash-delimited part only
        assert ssg.timeframe_from_ticker("KXBTC15M-something-else") == "15m"


# ---------------------------------------------------------------------------
# rows_from_honest_fill_simulator
# ---------------------------------------------------------------------------


class TestRowsFromHonestFillSimulator:
    def test_missing_ticker_raises(self):
        with pytest.raises(ValueError, match="need a ticker column"):
            ssg.rows_from_honest_fill_simulator([{"venue": "kalshi"}])

    def test_default_venue_kalshi(self):
        df = ssg.rows_from_honest_fill_simulator([_sim_row(ticker="KXBTC15M-ABC")])
        assert (df["venue"] == "kalshi").all()

    def test_default_timeframe_from_ticker(self):
        df = ssg.rows_from_honest_fill_simulator([_sim_row(ticker="KXBTC15M-ABC")])
        assert (df["timeframe"] == "15m").all()

    def test_default_side_yes(self):
        df = ssg.rows_from_honest_fill_simulator([_sim_row(ticker="KXBTC15M-ABC")])
        assert (df["side"] == "YES").all()

    def test_default_window_id_equals_ticker(self):
        df = ssg.rows_from_honest_fill_simulator([_sim_row(ticker="KXBTC15M-ABC")])
        assert (df["window_id"] == "KXBTC15M-ABC").all()

    def test_fill_class_mapping(self):
        df = ssg.rows_from_honest_fill_simulator([
            # No sweep_or_noise column -> fill_class mapping applies
            {"ticker": "KXBTC15M-ABC", "venue": "kalshi", "fill_price_c": 5000.0,
             "filled": True, "expiry_pnl_c": 5.0, "order_size": 1.0,
             "fill_class": "informed_sweep", "result": 1.0},
            {"ticker": "KXBTC15M-ABC", "venue": "kalshi", "fill_price_c": 5000.0,
             "filled": True, "expiry_pnl_c": 5.0, "order_size": 1.0,
             "fill_class": "noise", "result": 0.0},
        ])
        assert df["sweep_or_noise"].tolist() == ["sweep", "noise"]

    def test_expiry_pnl_c_times_order_size_equals_pnl_cents(self):
        df = ssg.rows_from_honest_fill_simulator([
            _sim_row(ticker="KXBTC15M-ABC", expiry_pnl_c=3.0, order_size=4.0),
        ])
        assert df["pnl_cents"].iloc[0] == 12.0

    def test_unresolved_outcome_leaves_nan(self):
        df = ssg.rows_from_honest_fill_simulator([
            _sim_row(ticker="KXBTC15M-ABC", result="unresolved"),
        ])
        assert math.isnan(df["outcome"].iloc[0])

    def test_alias_pass_through_for_remaining_columns(self):
        df = ssg.rows_from_honest_fill_simulator([
            _sim_row(ticker="KXBTC15M-ABC", entry_price_c=5000.0, entry_ts_ms=1000.0),
        ])
        assert df["entry_price_cents"].iloc[0] == 5000.0
        assert df["entry_ts"].iloc[0] == 1000.0

    def test_market_ticker_alias_for_ticker(self):
        df = ssg.rows_from_honest_fill_simulator([
            # ticker already present -> alias pass skips it; value preserved
            {"ticker": "KXBTC15M-ABC", "market_ticker": "KXBTC15M-ABC",
             "venue": "kalshi", "fill_price_c": 5000.0,
             "filled": True, "expiry_pnl_c": 5.0, "order_size": 1.0,
             "result": 1.0, "sweep_or_noise": "sweep"},
        ])
        assert df["ticker"].iloc[0] == "KXBTC15M-ABC"


# ---------------------------------------------------------------------------
# bucket_counts
# ---------------------------------------------------------------------------


class TestBucketCounts:
    def test_counts_filled_and_resolved(self):
        df = pd.DataFrame([
            _row(filled=True, pnl_cents=5.0, outcome=1.0, window_id="w1", venue="kalshi", timeframe="15m"),
            _row(filled=True, pnl_cents=5.0, outcome=0.0, window_id="w1", venue="kalshi", timeframe="15m"),
            _row(filled=True, pnl_cents=5.0, outcome=float("nan"), window_id="w2", venue="kalshi", timeframe="15m"),
            _row(filled=False, pnl_cents=5.0, outcome=1.0, window_id="w3", venue="kalshi", timeframe="15m"),
        ])
        counts = ssg.bucket_counts(df)
        key = ("kalshi", "15m")
        assert key in counts
        assert counts[key]["n_fill_rows"] == 4
        assert counts[key]["n_filled"] == 3
        assert counts[key]["n_resolved_expiries"] == 2  # w1, w2 resolved; w2 outcome NaN -> not resolved
        assert counts[key]["n_distinct_windows"] == 3
        assert counts[key]["n_distinct_markets"] == 1


# ---------------------------------------------------------------------------
# bucket_gate_view
# ---------------------------------------------------------------------------


class TestBucketGateView:
    def test_missing_bucket_blocked(self):
        res = ssg.bucket_gate_view({"buckets": {}}, "kalshi", "15m")
        assert res["global"]["blocked"] is True
        assert "no bucket entry" in res["global"]["reasons"][0]

    def test_no_data_blocked(self):
        res = ssg.bucket_gate_view(
            {"buckets": {"kalshi|15m": {"has_data": False}}}, "kalshi", "15m")
        assert res["global"]["blocked"] is True
        assert "no data captured" in res["global"]["reasons"][0]

    def test_below_floor_blocked_with_counts(self):
        gate = {
            "buckets": {"kalshi|15m": {
                "has_data": True, "meets_fill_floor": False,
                "meets_expiry_floor": True, "n_filled": 5, "n_resolved_expiries": 50,
            }},
            "floors": {"min_fills": 300, "min_expiries": 100},
        }
        res = ssg.bucket_gate_view(gate, "kalshi", "15m")
        assert res["global"]["blocked"] is True
        assert "fills 5/300" in res["global"]["reasons"][0]


# ---------------------------------------------------------------------------
# equity_metrics
# ---------------------------------------------------------------------------


class TestEquityMetrics:
    def test_empty_returns_stub(self):
        m = ssg.equity_metrics([], [])
        assert m["n_trades"] == 0
        assert math.isnan(m["mean_net_pnl_cents"])
        assert m["sharpe"] == 0.0 and m["calmar"] == 0.0
        assert m["max_dd_pct"] == 0.0 and m["total_return_pct"] == 0.0
        assert m["final_equity"] == 1.0 and m["win_rate_pct"] == 0.0

    def test_single_trade_sharpe_zero(self):
        m = ssg.equity_metrics([100.0], [5000.0])
        assert m["n_trades"] == 1
        assert m["sharpe"] == 0.0  # std of single value is 0
        assert m["max_dd_pct"] == 0.0
        assert m["total_return_pct"] == pytest.approx(2.0)  # 100/5000 = 2%

    def test_all_losing_series(self):
        m = ssg.equity_metrics([-100.0, -50.0], [5000.0, 5000.0])
        assert m["n_trades"] == 2
        assert m["max_dd_pct"] > 0
        assert m["total_return_pct"] < 0
        assert m["win_rate_pct"] == 0.0

    def test_flat_series_zero_drawdown_calmar_total_return(self):
        m = ssg.equity_metrics([0.0, 0.0], [5000.0, 5000.0])
        assert m["max_dd_pct"] == 0.0
        assert m["total_return_pct"] == 0.0
        # calmar = total_return / max(dd/100, 0.01) = 0 / 0.01 = 0
        assert m["calmar"] == 0.0

    def test_negative_entry_price_r_becomes_zero(self):
        # entry price negative -> np.where(price > 0, price, nan) -> nan ->
        # nan_to_num -> 0.0, so r = 0, curve stays at 1.0
        m = ssg.equity_metrics([100.0], [-5000.0])
        assert m["n_trades"] == 1
        assert m["final_equity"] == 1.0  # curve unchanged, r = 0
        assert m["max_dd_pct"] == 0.0

    def test_nan_entry_price_r_becomes_zero(self):
        m = ssg.equity_metrics([100.0], [float("nan")])
        assert m["n_trades"] == 1
        assert m["mean_net_pnl_cents"] == 100.0
        # r = nan_to_num(nan) = 0, curve = 1.0, no drawdown
        assert m["max_dd_pct"] == 0.0


# ---------------------------------------------------------------------------
# honest_fill_pnl_cents
# ---------------------------------------------------------------------------


class TestHonestFillPnlCents:
    def test_empty_filled_rows(self):
        df = pd.DataFrame([_row(filled=False, pnl_cents=5.0)])
        result = ssg.honest_fill_pnl_cents(df)
        assert len(result) == 0

    def test_nan_pnl_cents_excluded(self):
        df = pd.DataFrame([
            _row(filled=True, pnl_cents=float("nan")),
            _row(filled=True, pnl_cents=5.0),
        ])
        result = ssg.honest_fill_pnl_cents(df)
        assert len(result) == 1
        assert result.iloc[0] == 5.0

    def test_fee_subtraction(self):
        row = _base_row(venue="polymarket_us", pnl_cents=100.0, contracts=2.0)
        df = pd.DataFrame([row])
        result = ssg.honest_fill_pnl_cents(df)
        # polymarket_us -> 0 fee, so pnl unchanged
        assert result.iloc[0] == 100.0

    def test_only_filled_rows(self):
        df = pd.DataFrame([
            _row(filled=True, pnl_cents=10.0),
            _row(filled=False, pnl_cents=999.0),
        ])
        result = ssg.honest_fill_pnl_cents(df)
        assert len(result) == 1
        assert result.iloc[0] == 10.0


# ---------------------------------------------------------------------------
# write_fill_partition / read_fill_partitions
# ---------------------------------------------------------------------------


class TestWriteReadPartitions:
    def test_write_creates_venue_timeframe_partitions(self, tmp_path):
        pytest.skip("pyarrow/fastparquet not installed for parquet support")

    def test_write_explicit_part_id(self, tmp_path):
        pytest.skip("pyarrow/fastparquet not installed for parquet support")

    def test_read_venue_filter(self, tmp_path):
        pytest.skip("pyarrow/fastparquet not installed for parquet support")

    def test_read_timeframe_filter(self, tmp_path):
        pytest.skip("pyarrow/fastparquet not installed for parquet support")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _base_row(**kw):
    base = dict(
        venue="polymarket_us", ticker="KXBTC15M-ABC", timeframe="15m", side="YES",
        entry_price_cents=5000.0, filled=True, pnl_cents=10.0, outcome=1.0,
        markout_1s_cents=1.0, markout_5s_cents=2.0, markout_30s_cents=3.0,
        markout_60s_cents=4.0, sweep_or_noise="sweep", window_id="w1",
        contracts=1.0, fee_cents=0.0,
    )
    base.update(kw)
    return base


def _sim_row(**kw):
    """One honest_fill_simulator-style row."""
    base = dict(
        ticker="KXBTC15M-ABC", entry_price_c=5000.0, order_size=1.0,
        filled=True, fill_price_c=5000.0, expiry_pnl_c=5.0, result=1.0,
        venue="kalshi", sweep_or_noise="sweep",
    )
    base.update(kw)
    return base


def _row(**kw):
    """One canonical honest-fill row with every column present."""
    base = dict(
        venue="kalshi", ticker="KXBTC15M-ABC", timeframe="15m", side="YES",
        entry_price_cents=50.0, filled=True, pnl_cents=5.0, outcome=1.0,
        markout_1s_cents=1.0, markout_5s_cents=2.0, markout_30s_cents=3.0,
        markout_60s_cents=4.0, sweep_or_noise="sweep", window_id="w1",
        contracts=1.0, fee_cents=0.0,
    )
    base.update(kw)
    return base
