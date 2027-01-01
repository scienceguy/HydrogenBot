#!/usr/bin/env python3
"""Tests for scripts/dryrun_growth_sim.py (GAP64-07).

Covers: load_collected, repriced_against_index, load_index_ticks,
index_spot_at, _finite, build_tickers edge cases. DRY only:
pure/mocked fixtures, no live network/keys/services.
"""

import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import dryrun_growth_sim as dgs


# ---------------------------------------------------------------------------
# load_collected
# ---------------------------------------------------------------------------


class TestLoadCollected:
    def test_load_collected_reads_jsonl(self, tmp_path):
        p = tmp_path / "books.jsonl"
        rows = [
            {"series": "KXBTC15M", "ticker": "KXBTC15M-26NOV21-30",
             "minute": 1, "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 100.5, "sigma_per_min": 0.003},
            {"series": "KXBTC15M", "ticker": "KXBTC15M-26NOV21-31",
             "minute": 1, "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.70, "yes_ask": 0.72,
             "yes_vol": 30, "no_bid": 0.29, "no_ask": 0.31, "no_vol": 30,
             "spot": 99.5, "sigma_per_min": 0.002},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

        df = dgs.load_collected(str(p))
        assert len(df) == 2
        assert list(df["series"]) == ["KXBTC15M", "KXBTC15M"]
        assert list(df["minute"]) == [1, 1]
        bids = df["yes_bid"].tolist()
        assert abs(bids[0] - 0.80) < 1e-9
        assert abs(bids[1] - 0.70) < 1e-9

    def test_load_collected_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        df = dgs.load_collected(str(p))
        assert len(df) == 0

    def test_load_collected_missing_file_raises(self, tmp_path):
        with pytest.raises((FileNotFoundError, ValueError)):
            dgs.load_collected(str(tmp_path / "nonexistent.jsonl"))

    def test_load_collected_blank_lines_skipped(self, tmp_path):
        p = tmp_path / "books.jsonl"
        rows = [
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.8, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.2, "no_ask": 0.22, "no_vol": 50},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n\n\n")
        df = dgs.load_collected(str(p))
        assert len(df) == 1


# ---------------------------------------------------------------------------
# load_index_ticks / index_spot_at
# ---------------------------------------------------------------------------


class TestLoadIndexTicks:
    def test_load_index_ticks_parses_and_sorts(self, tmp_path):
        p = tmp_path / "index.jsonl"
        rows = [
            {"asset": "BTC", "time": 1_700_000_000_000, "value": 100.9},
            {"asset": "BTC", "time": 1_700_000_000_000 - 60_000, "value": 100.5},
            {"asset": "ETH", "time": 1_700_000_000_000, "value": 3000.0},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

        ticks = dgs.load_index_ticks(str(p))
        assert "BTC" in ticks and "ETH" in ticks
        assert ticks["BTC"] == [(1_700_000_000_000 - 60_000, 100.5),
                                (1_700_000_000_000, 100.9)]
        assert ticks["ETH"] == [(1_700_000_000_000, 3000.0)]

    def test_load_index_ticks_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        ticks = dgs.load_index_ticks(str(p))
        assert ticks == {}

    def test_load_index_ticks_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            dgs.load_index_ticks(str(tmp_path / "nonexistent.jsonl"))


class TestIndexSpotAt:
    def test_index_spot_at_exact_tick(self):
        ticks = {"BTC": [(1_700_000_000_000, 100.5), (1_700_000_060_000, 100.7)]}
        assert dgs.index_spot_at(ticks, "BTC", 1_700_000_000) == 100.5

    def test_index_spot_at_mid_minute_uses_minute_start_tick(self):
        ticks = {"BTC": [(1_700_000_000_000, 100.5), (1_700_000_060_000, 100.7)]}
        assert dgs.index_spot_at(ticks, "BTC", 1_700_000_000 + 42) == 100.5

    def test_index_spot_at_before_first_tick_is_none(self):
        ticks = {"BTC": [(1_700_000_000_000, 100.5)]}
        assert dgs.index_spot_at(ticks, "BTC", 1_700_000_000 - 60) is None

    def test_index_spot_at_unknown_asset_is_none(self):
        ticks = {"BTC": [(1_700_000_000_000, 100.5)]}
        assert dgs.index_spot_at(ticks, "ETH", 1_700_000_000) is None

    def test_index_spot_at_empty_dict_is_none(self):
        assert dgs.index_spot_at({}, "BTC", 1_700_000_000) is None


# ---------------------------------------------------------------------------
# repriced_against_index
# ---------------------------------------------------------------------------


class TestRepricedAgainstIndex:
    def test_repriced_uses_index_when_available(self, tmp_path):
        df = pd.DataFrame([
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
            {"series": "KXETH15M", "ticker": "T2", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
        ])
        ticks = {
            "BTC": [(1_700_000_000_000, 100.5)],   # minute 1 -> ts = open_ts + 0
            "ETH": [],                             # no coverage -> keeps feed spot
        }
        result, matched, total = dgs.repriced_against_index(df, ticks)
        assert total == 2
        assert matched == 1   # only BTC has coverage
        # BTC row repriced to index value
        assert result.iloc[0]["spot"] == 100.5
        # ETH row keeps feed spot (no coverage)
        assert result.iloc[1]["spot"] == 99.0

    def test_repriced_all_rows_matched(self):
        df = pd.DataFrame([
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
        ])
        ticks = {"BTC": [(1_700_000_000_000, 100.5)]}
        result, matched, total = dgs.repriced_against_index(df, ticks)
        assert matched == 1
        assert total == 1
        assert result.iloc[0]["spot"] == 100.5

    def test_repriced_empty_dataframe(self):
        df = pd.DataFrame(columns=["series", "ticker", "minute", "open_ts",
                                   "close_ts", "floor_strike", "yes_bid",
                                   "yes_ask", "yes_vol", "no_bid", "no_ask",
                                   "no_vol", "spot", "sigma_per_min"])
        ticks = {}
        result, matched, total = dgs.repriced_against_index(df, ticks)
        assert total == 0
        assert matched == 0
        assert len(result) == 0

    def test_repriced_asset_parsing(self):
        # KXBTC15M -> BTC, KXETH15M -> ETH via series[2:-3]
        df = pd.DataFrame([
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
            {"series": "KXETH15M", "ticker": "T2", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
        ])
        ticks = {
            "BTC": [(1_700_000_000_000, 100.5)],
            "ETH": [(1_700_000_000_000, 3000.5)],
        }
        result, matched, total = dgs.repriced_against_index(df, ticks)
        assert matched == 2
        assert result.iloc[0]["spot"] == 100.5
        assert result.iloc[1]["spot"] == 3000.5

    def test_repriced_original_df_not_mutated(self):
        df = pd.DataFrame([
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": 99.0, "sigma_per_min": 0.003},
        ])
        ticks = {"BTC": [(1_700_000_000_000, 100.5)]}
        original_spot = df["spot"].copy()
        dgs.repriced_against_index(df, ticks)
        assert df["spot"].tolist() == original_spot.tolist()

    def test_repriced_none_spot_no_index(self):
        # spot is None/NaN and no index coverage -> stays 0.0
        df = pd.DataFrame([
            {"series": "KXBTC15M", "ticker": "T1", "minute": 1,
             "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
             "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
             "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
             "spot": None, "sigma_per_min": 0.003},
        ])
        ticks = {}
        result, matched, total = dgs.repriced_against_index(df, ticks)
        assert matched == 0
        assert result.iloc[0]["spot"] == 0.0


# ---------------------------------------------------------------------------
# _finite
# ---------------------------------------------------------------------------


class TestFinite:
    def test_finite_normal(self):
        assert dgs._finite(100.5) == 100.5
        assert dgs._finite(0) == 0.0
        assert dgs._finite(None) == 0.0

    def test_finite_nan(self):
        assert dgs._finite(float("nan")) == 0.0

    def test_finite_inf(self):
        assert dgs._finite(float("inf")) == 0.0
        assert dgs._finite(float("-inf")) == 0.0

    def test_finite_bad_string(self):
        assert dgs._finite("not-a-number") == 0.0


# ---------------------------------------------------------------------------
# build_tickers edge cases
# ---------------------------------------------------------------------------


class TestBuildTickers:
    def test_build_tickers_empty_dataframe(self):
        df = pd.DataFrame(columns=["series", "ticker", "minute", "open_ts",
                                   "close_ts", "floor_strike", "yes_bid",
                                   "yes_ask", "yes_vol", "no_bid", "no_ask",
                                   "no_vol", "spot", "sigma_per_min",
                                   "result", "series"])
        out = dgs.build_tickers(df)
        assert out == {}

    def test_build_tickers_raw_volume_when_no_sides(self):
        df = pd.DataFrame([{
            "series": "KXBTC15M", "ticker": "T1", "minute": 1,
            "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
            "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
            "volume": 100,   # raw volume column used when no yes_vol/no_vol
            "spot": 100.5, "sigma_per_min": 0.003,
            "result": "yes",
        }])
        out = dgs.build_tickers(df)
        assert "T1" in out
        q = out["T1"]["book"][1]
        assert q["vol"] == 100.0   # raw volume used for both sides
        assert q["yes_vol"] == 100.0  # raw volume used when no yes_vol column
        assert q["no_vol"] == 100.0

    def test_build_tickers_no_result(self):
        df = pd.DataFrame([{
            "series": "KXBTC15M", "ticker": "T1", "minute": 1,
            "open_ts": 1_700_000_000, "close_ts": 1_700_000_900,
            "floor_strike": 100.0, "yes_bid": 0.80, "yes_ask": 0.82,
            "yes_vol": 50, "no_bid": 0.19, "no_ask": 0.21, "no_vol": 50,
            "spot": 100.5, "sigma_per_min": 0.003,
            "result": "",   # no settlement result
        }])
        out = dgs.build_tickers(df)
        assert out["T1"]["has_result"] is False


if __name__ == "__main__":
    import pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest.main([__file__, "-v"])
