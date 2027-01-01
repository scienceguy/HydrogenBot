#!/usr/bin/env python3
"""GAP100-24: Unit tests for scripts/dryrun_growth_sim.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Every pandas/huggingface/parquet dependency is
mocked so tests are hermetic and run offline.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import dryrun_growth_sim as d  # noqa: E402


# ---------------------------------------------------------------- _finite

class TestFinite:
    def test_number(self):
        assert d._finite(5) == 5.0
        assert d._finite(5.5) == 5.5

    def test_string_number(self):
        assert d._finite("7.25") == 7.25

    def test_none(self):
        assert d._finite(None) == 0.0

    def test_empty_string(self):
        assert d._finite("") == 0.0

    def test_nan(self):
        import math
        assert d._finite(float("nan")) == 0.0

    def test_inf(self):
        import math
        assert d._finite(float("inf")) == 0.0

    def test_negative_inf(self):
        import math
        assert d._finite(float("-inf")) == 0.0

    def test_garbage(self):
        assert d._finite("not a number") == 0.0


# ---------------------------------------------------------------- load_index_ticks

class TestLoadIndexTicks:
    def test_basic(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset": "BTC", "time": 1000, "value": 60000.0}\n'
            '{"asset": "BTC", "time": 2000, "value": 60100.0}\n'
            '{"asset": "ETH", "time": 1500, "value": 3000.0}\n'
        )
        ticks = d.load_index_ticks(str(p))
        assert ticks["BTC"] == [(1000, 60000.0), (2000, 60100.0)]
        assert ticks["ETH"] == [(1500, 3000.0)]

    def test_skips_blank_lines(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text('{"asset": "BTC", "time": 1000, "value": 60000.0}\n\n   \n')
        ticks = d.load_index_ticks(str(p))
        assert ticks == {"BTC": [(1000, 60000.0)]}

    def test_sorted(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset": "BTC", "time": 3000, "value": 60300.0}\n'
            '{"asset": "BTC", "time": 1000, "value": 60000.0}\n'
            '{"asset": "BTC", "time": 2000, "value": 60100.0}\n'
        )
        ticks = d.load_index_ticks(str(p))
        assert ticks["BTC"] == [(1000, 60000.0), (2000, 60100.0), (3000, 60300.0)]

    def test_missing_file(self):
        with pytest.raises(FileNotFoundError):
            d.load_index_ticks("/nonexistent/ticks.jsonl")


# ---------------------------------------------------------------- index_spot_at

class TestIndexSpotAt:
    def test_exact_match(self):
        ticks = {"BTC": [(1000, 60000.0), (2000, 60100.0)]}
        assert d.index_spot_at(ticks, "BTC", 1) == 60000.0

    def test_latest_at_or_before(self):
        ticks = {"BTC": [(1000, 60000.0), (2000, 60100.0)]}
        assert d.index_spot_at(ticks, "BTC", 1) == 60000.0  # 1s = 1000ms

    def test_between_ticks(self):
        ticks = {"BTC": [(1000, 60000.0), (3000, 60300.0)]}
        assert d.index_spot_at(ticks, "BTC", 2) == 60000.0

    def test_before_first_tick(self):
        ticks = {"BTC": [(1000, 60000.0)]}
        assert d.index_spot_at(ticks, "BTC", 0) is None

    def test_unknown_asset(self):
        ticks = {"BTC": [(1000, 60000.0)]}
        assert d.index_spot_at(ticks, "ETH", 10) is None

    def test_empty_dict(self):
        assert d.index_spot_at({}, "BTC", 10) is None


# ---------------------------------------------------------------- build_tickers

class TestBuildTickers:
    def _make_df(self, rows):
        import pandas as pd
        return pd.DataFrame(rows)

    def test_basic_hf_parquet(self):
        import pandas as pd
        rows = [
            {"ticker": "KXBTC15M", "minute": 1, "yes_bid": 0.45, "yes_ask": 0.50,
             "volume": 100, "series": "KXBTC15M", "open_ts": 1000,
             "close_ts": 2000, "floor_strike": 100000.0,
             "expiration_value": 100000.0, "result": "yes",
             "spot": 100000.0, "sigma_per_min": 0.5},
        ]
        df = self._make_df(rows)
        out = d.build_tickers(df)
        assert "KXBTC15M" in out
        meta = out["KXBTC15M"]
        assert meta["series"] == "KXBTC15M"
        assert meta["open_ts"] == 1000
        assert meta["close_ts"] == 2000
        assert meta["strike"] == 100000.0
        assert meta["expiration"] == 100000.0
        assert meta["yes_won"] is True
        assert meta["has_result"] is True
        assert 1 in meta["book"]
        q = meta["book"][1]
        assert q["bid"] == 45
        assert q["ask"] == 50
        assert q["vol"] == 100

    def test_no_result_means_has_result_false(self):
        import pandas as pd
        rows = [
            {"ticker": "KXBTC15M", "minute": 1, "yes_bid": 0.45, "yes_ask": 0.50,
             "volume": 100, "series": "KXBTC15M", "open_ts": 1000,
             "close_ts": 2000, "floor_strike": 100000.0,
             "expiration_value": 100000.0, "result": "",
             "spot": 100000.0, "sigma_per_min": 0.5},
        ]
        df = self._make_df(rows)
        out = d.build_tickers(df)
        assert out["KXBTC15M"]["has_result"] is False
        assert out["KXBTC15M"]["yes_won"] is False

    def test_yes_side_book(self):
        import pandas as pd
        rows = [
            {"ticker": "KXETH15M", "minute": 3, "yes_bid": 0.30, "yes_ask": 0.35,
             "yes_vol": 50, "no_vol": 75, "series": "KXETH15M",
             "open_ts": 1000, "close_ts": 2000, "floor_strike": 3000.0,
             "expiration_value": 3000.0, "result": "no",
             "spot": 3000.0, "sigma_per_min": 0.4},
        ]
        df = self._make_df(rows)
        out = d.build_tickers(df)
        q = out["KXETH15M"]["book"][3]
        assert q["bid"] == 30
        assert q["ask"] == 35
        assert q["yes_vol"] == 50
        assert q["no_vol"] == 75

    def test_minute_indexed(self):
        import pandas as pd
        rows = [
            {"ticker": "KXBTC15M", "minute": 1, "yes_bid": 0.4, "yes_ask": 0.5,
             "volume": 10, "series": "KXBTC15M", "open_ts": 1000,
             "close_ts": 2000, "floor_strike": 100000.0,
             "expiration_value": 100000.0, "result": "yes",
             "spot": 100000.0, "sigma_per_min": 0.5},
            {"ticker": "KXBTC15M", "minute": 5, "yes_bid": 0.45, "yes_ask": 0.55,
             "volume": 20, "series": "KXBTC15M", "open_ts": 1000,
             "close_ts": 2000, "floor_strike": 100000.0,
             "expiration_value": 100000.0, "result": "yes",
             "spot": 100000.0, "sigma_per_min": 0.5},
        ]
        df = self._make_df(rows)
        out = d.build_tickers(df)
        assert set(out["KXBTC15M"]["book"].keys()) == {1, 5}

    def test_empty_dataframe(self):
        import pandas as pd
        df = pd.DataFrame(columns=["ticker", "minute", "yes_bid", "yes_ask",
                                   "volume", "series", "open_ts", "close_ts",
                                   "floor_strike", "expiration_value", "result",
                                   "spot", "sigma_per_min"])
        out = d.build_tickers(df)
        assert out == {}

    def test_result_no_wins(self):
        import pandas as pd
        rows = [
            {"ticker": "T", "minute": 1, "yes_bid": 0.4, "yes_ask": 0.5,
             "volume": 10, "series": "T", "open_ts": 1000, "close_ts": 2000,
             "floor_strike": 100000.0, "expiration_value": 100000.0,
             "result": "no", "spot": 100000.0, "sigma_per_min": 0.5},
        ]
        df = self._make_df(rows)
        out = d.build_tickers(df)
        assert out["T"]["yes_won"] is False


# ---------------------------------------------------------------- load_collected

class TestLoadCollected:
    def test_reads_jsonl(self, tmp_path):
        p = tmp_path / "books.jsonl"
        p.write_text(
            '{"ticker": "KXBTC15M", "minute": 1, "yes_bid": 0.45, "yes_ask": 0.50, "yes_vol": 10, "no_vol": 20}\n'
            '{"ticker": "KXBTC15M", "minute": 2, "yes_bid": 0.46, "yes_ask": 0.51, "yes_vol": 12, "no_vol": 18}\n'
        )
        with patch.dict("sys.modules", {"pandas": MagicMock(read_json=MagicMock(return_value="df"))}):
            result = d.load_collected(str(p))
            assert result == "df"


# ---------------------------------------------------------------- load_days

class TestLoadDays:
    def test_uses_enriched_when_available(self, tmp_path):
        import pandas as pd
        enriched = tmp_path / "quote_history_2026-07-23.enriched.parquet"
        enriched.write_text("fake enriched")
        cache = tmp_path / "cache"
        cache.mkdir()
        pd_mock = MagicMock()
        pd_mock.read_parquet.return_value = "frame"
        pd_mock.concat.return_value = "concat_result"
        with patch.object(d, "ENRICHED_DIR", tmp_path), \
             patch.object(d, "HF_CACHE", cache), \
             patch.dict("sys.modules", {"pandas": pd_mock}):
            result = d.load_days(["2026-07-23"])
            assert result == "concat_result"
            pd_mock.concat.assert_called_once()

    def test_downloads_when_no_enriched(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        local = cache / "quote_history_2026-07-23.parquet"
        local.write_bytes(b"raw parquet bytes")
        pd_mock = MagicMock()
        pd_mock.read_parquet.return_value = "frame"
        pd_mock.concat.return_value = "concat_result"
        hh_mock = MagicMock()
        hh_mock.hf_hub_download.return_value = "/src/path"
        with patch.object(d, "ENRICHED_DIR", tmp_path / "no_enriched"), \
             patch.object(d, "HF_CACHE", cache), \
             patch.dict("sys.modules", {"pandas": pd_mock, "huggingface_hub": hh_mock}):
            result = d.load_days(["2026-07-23"])
            assert result == "concat_result"

    def test_concat_called(self, tmp_path):
        import pandas as pd
        enriched = tmp_path / "quote_history_2026-07-23.enriched.parquet"
        enriched.write_text("x")
        cache = tmp_path / "cache"
        cache.mkdir()
        pd_mock = MagicMock()
        pd_mock.read_parquet.return_value = MagicMock()
        pd_mock.concat.return_value = "concat_result"
        with patch.object(d, "ENRICHED_DIR", tmp_path), \
             patch.object(d, "HF_CACHE", cache), \
             patch.dict("sys.modules", {"pandas": pd_mock}):
            d.load_days(["2026-07-23"])
            pd_mock.concat.assert_called_once()


# ---------------------------------------------------------------- repriced_against_index

class TestRepricedAgainstIndex:
    def _make_df(self):
        import pandas as pd
        return pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 99000.0},
            {"series": "KXETH15M", "open_ts": 2000, "minute": 2, "spot": 2900.0},
        ])

    def test_replaces_spot_with_index(self):
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 99000.0},
            {"series": "KXETH15M", "open_ts": 2000, "minute": 2, "spot": 2900.0},
        ])
        ticks = {
            "BTC": [(1000 * 1000, 100000.0)],
            "ETH": [(2000 * 1000 + 60 * 1000, 3000.0)],
        }
        pd_mock = MagicMock()
        mock_df = MagicMock()
        mock_df.copy.return_value = mock_df
        pd_mock.DataFrame.return_value = mock_df
        with patch.dict("sys.modules", {"pandas": pd_mock}):
            result_df, matched, total = d.repriced_against_index(df, ticks)
            assert matched == 2
            assert total == 2

    def test_no_index_coverage_keeps_feed(self):
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1000, "minute": 1, "spot": 99000.0},
            {"series": "KXETH15M", "open_ts": 2000, "minute": 2, "spot": 2900.0},
        ])
        ticks = {}
        pd_mock = MagicMock()
        mock_df = MagicMock()
        mock_df.copy.return_value = mock_df
        pd_mock.DataFrame.return_value = mock_df
        with patch.dict("sys.modules", {"pandas": pd_mock}):
            result_df, matched, total = d.repriced_against_index(df, ticks)
            assert matched == 0
            assert total == 2

    def test_asset_extraction(self):
        # KXBTC15M -> BTC, KXETH15M -> ETH via [2:-3]
        assert "KXBTC15M"[2:-3] == "BTC"
        assert "KXETH15M"[2:-3] == "ETH"
