#!/usr/bin/env python3
"""GAP102-18: Unit tests for scripts/dryrun_growth_sim.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(load_days, build_tickers, load_collected, load_index_ticks, index_spot_at,
repriced_against_index) plus supporting symbols (_finite, Sim, market_at) and
module constants (HF_REPO, SCRATCH, HF_CACHE, ENRICHED_DIR, MIN_INDEX_CALIBRATION).

The module imports config/fees/gates/risk/signals/market_finder at module
level; all are mocked via sys.modules before import. pandas and
huggingface_hub are imported locally inside load_days/load_collected and are
mocked via patch.dict("sys.modules", ...) where needed.
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# --- Mock all modules imported at module level ---
config_mock = MagicMock()
config_mock.DRY_RUN = True
config_mock.ENTRY_WINDOW_START_MIN = 8
config_mock.ENTRY_WINDOW_END_MIN = 14
config_mock.PER_TRADE_PCT = 0.05
config_mock.MAX_TRADE_DOLLARS = 50.0
sys.modules["config"] = config_mock

fees_mock = MagicMock()
fees_mock.buy_cash_out = lambda contracts, price, taker=False, series=None: contracts * price
fees_mock.sell_cash_in = lambda contracts, payout, taker=False: contracts * payout
sys.modules["fees"] = fees_mock

gates_mock = MagicMock()
gates_mock.spot_for = lambda asset: None
gates_mock.sigma_per_min = lambda asset: None
sys.modules["gates"] = gates_mock

risk_mock = MagicMock()
class RiskManager:
    def __init__(self):
        self.state = MagicMock()
        self.state.halted = False
        self.state.halt_reason = None
    def initialize(self, balance):
        pass
    def max_trade_dollars(self, *a, **k):
        return 10.0
    def record_trade_outcome(self, *a, **k):
        pass
    def record_market_loss(self, *a, **k):
        pass
    def update_balance(self, *a, **k):
        pass
    def check(self, *a, **k):
        return True, "ok"
risk_mock.RiskManager = RiskManager
sys.modules["risk"] = risk_mock

signals_mock = MagicMock()
class SigPick:
    def __init__(self, is_trade=True, entry_price=50.0, contracts=1.0,
                 aggressive_fill=False, dollar_risk=1.0, win_prob=0.5,
                 side="yes"):
        self.is_trade = is_trade
        self.entry_price = entry_price
        self.contracts = contracts
        self.aggressive_fill = aggressive_fill
        self.dollar_risk = dollar_risk
        self.win_prob = win_prob
        self.side = side
signals_mock.evaluate = lambda mkt, eq, max_trade_override=None: [SigPick()]
signals_mock.floor_contracts = lambda n: max(0.0, float(n))
sys.modules["signals"] = signals_mock

market_finder_mock = MagicMock()
class MarketInfo:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
market_finder_mock.MarketInfo = MarketInfo
sys.modules["market_finder"] = market_finder_mock

measure_index_basis_mock = MagicMock()
measure_index_basis_mock.settlement_basis = lambda rows: {"n": 0, "mean_bps": 0.0}
sys.modules["measure_index_basis"] = measure_index_basis_mock

sys.path.insert(0, "/opt/HydrogenBot/scripts")

import dryrun_growth_sim as dgs  # noqa: E402


# =====================================================================
# Constants
# =====================================================================

class TestConstants:
    def test_hf_repo(self):
        assert dgs.HF_REPO == "papylove/kalshi-15m-data"

    def test_min_index_calibration(self):
        assert dgs.MIN_INDEX_CALIBRATION == 10

    def test_scratch(self):
        assert isinstance(dgs.SCRATCH, Path)

    def test_hf_cache(self):
        assert isinstance(dgs.HF_CACHE, Path)

    def test_enriched_dir(self):
        assert isinstance(dgs.ENRICHED_DIR, Path)


# =====================================================================
# _finite (supporting)
# =====================================================================

class TestFinite:
    def test_normal(self):
        assert dgs._finite(50.0) == 50.0

    def test_none(self):
        assert dgs._finite(None) == 0.0

    def test_nan(self):
        assert dgs._finite(float("nan")) == 0.0

    def test_inf(self):
        assert dgs._finite(float("inf")) == 0.0

    def test_neg_inf(self):
        assert dgs._finite(float("-inf")) == 0.0

    def test_string_number(self):
        assert dgs._finite("42.5") == 42.5

    def test_invalid_string(self):
        assert dgs._finite("abc") == 0.0


# =====================================================================
# load_index_ticks (named target)
# =====================================================================

class TestLoadIndexTicks:
    def test_basic(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset":"BTC","time":1731234567000,"value":99000.0}\n'
            '{"asset":"BTC","time":1731234568000,"value":99100.0}\n'
            '{"asset":"ETH","time":1731234567000,"value":3500.0}\n'
        )
        ticks = dgs.load_index_ticks(str(p))
        assert "BTC" in ticks
        assert "ETH" in ticks
        assert len(ticks["BTC"]) == 2
        assert ticks["BTC"][0] == (1731234567000, 99000.0)
        assert ticks["BTC"][1] == (1731234568000, 99100.0)
        assert ticks["ETH"][0] == (1731234567000, 3500.0)

    def test_empty_file(self, tmp_path):
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        assert dgs.load_index_ticks(str(p)) == {}

    def test_blank_lines_skipped(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text("\n\n")
        assert dgs.load_index_ticks(str(p)) == {}

    def test_sorted_by_time(self, tmp_path):
        p = tmp_path / "ticks.jsonl"
        p.write_text(
            '{"asset":"BTC","time":1731234568000,"value":99100.0}\n'
            '{"asset":"BTC","time":1731234567000,"value":99000.0}\n'
        )
        ticks = dgs.load_index_ticks(str(p))
        assert ticks["BTC"][0][0] == 1731234567000
        assert ticks["BTC"][1][0] == 1731234568000


# =====================================================================
# index_spot_at (named target)
# =====================================================================

class TestIndexSpotAt:
    def test_basic(self):
        ticks = {
            "BTC": [(1731234567000, 99000.0), (1731234568000, 99100.0)],
        }
        # ts_s=1731234567 -> ms=1731234567000 -> exact match
        result = dgs.index_spot_at(ticks, "BTC", 1731234567)
        assert result == 99000.0

    def test_latest_at_or_before(self):
        ticks = {
            "BTC": [(1731234567000, 99000.0), (1731234568000, 99100.0)],
        }
        # ts_s=1731234567.5 -> ms=1731234567500 -> between ticks, should get 99000
        result = dgs.index_spot_at(ticks, "BTC", 1731234567.5)
        assert result == 99000.0

    def test_before_first_tick(self):
        ticks = {
            "BTC": [(1731234568000, 99100.0)],
        }
        # ts_s=1731234567 -> ms=1731234567000 -> before first tick at ...68000
        result = dgs.index_spot_at(ticks, "BTC", 1731234567)
        assert result is None

    def test_unknown_asset(self):
        ticks = {"BTC": [(1731234567000, 99000.0)]}
        assert dgs.index_spot_at(ticks, "ETH", 1731234567000) is None

    def test_empty_dict(self):
        assert dgs.index_spot_at({}, "BTC", 1731234567000) is None


# =====================================================================
# repriced_against_index (named target)
# =====================================================================

class TestRepricedAgainstIndex:
    def test_basic(self):
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1731234567, "minute": 1, "spot": 98000.0},
        ])
        ticks = {
            "BTC": [(1731234567000, 99000.0)],  # ts = open_ts + (1-1)*60 = 1731234567
        }
        result_df, matched, total = dgs.repriced_against_index(df, ticks)
        assert total == 1
        assert matched == 1
        assert result_df["spot"].iloc[0] == 99000.0

    def test_no_index_coverage_keeps_feed(self):
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1731234567, "minute": 1, "spot": 98000.0},
        ])
        ticks = {"ETH": [(1731234567000, 3500.0)]}  # wrong asset
        result_df, matched, total = dgs.repriced_against_index(df, ticks)
        assert total == 1
        assert matched == 0
        assert result_df["spot"].iloc[0] == 98000.0

    def test_multiple_rows(self):
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1731234567, "minute": 1, "spot": 98000.0},
            {"series": "KXETH15M", "open_ts": 1731234567, "minute": 1, "spot": 3400.0},
        ])
        ticks = {
            "BTC": [(1731234567000, 99000.0)],
            "ETH": [(1731234567000, 3600.0)],
        }
        result_df, matched, total = dgs.repriced_against_index(df, ticks)
        assert total == 2
        assert matched == 2
        assert result_df["spot"].iloc[0] == 99000.0
        assert result_df["spot"].iloc[1] == 3600.0

    def test_asset_extraction(self):
        # KXBTC15M -> BTC (str[2:-3] = "BTC")
        import pandas as pd
        df = pd.DataFrame([
            {"series": "KXBTC15M", "open_ts": 1731234567, "minute": 1, "spot": 1.0},
        ])
        ticks = {"BTC": [(1731234567000, 42.0)]}
        result_df, matched, total = dgs.repriced_against_index(df, ticks)
        assert matched == 1
        assert result_df["spot"].iloc[0] == 42.0


# =====================================================================
# build_tickers (named target)
# =====================================================================

class TestBuildTickers:
    def test_basic_hf_style(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "ticker": "KXBTC15M-26NOV0521-48000",
                "series": "KXBTC15M",
                "minute": 1,
                "yes_bid": 0.50,
                "yes_ask": 0.51,
                "volume": 10.0,
                "yes_vol": None,
                "no_vol": None,
                "open_ts": 1731234567,
                "close_ts": 1731234567 + 900,
                "floor_strike": 100.0,
                "expiration_value": 100.0,
                "result": "yes",
                "spot": 99000.0,
                "sigma_per_min": 0.5,
            },
        ])
        tickers = dgs.build_tickers(df)
        assert "KXBTC15M-26NOV0521-48000" in tickers
        meta = tickers["KXBTC15M-26NOV0521-48000"]
        assert meta["series"] == "KXBTC15M"
        assert meta["open_ts"] == 1731234567
        assert meta["strike"] == 100.0
        assert meta["yes_won"] is True
        assert meta["has_result"] is True
        assert 1 in meta["book"]
        q = meta["book"][1]
        assert q["bid"] == 50  # 0.50 * 100
        assert q["ask"] == 51  # 0.51 * 100
        # yes_vol=None -> yvol=0.0 (falsy), so vol=nvol=0.0
        assert q["vol"] == 0.0
        assert q["yes_vol"] == 0.0
        assert q["no_vol"] == 0.0

    def test_live_style_with_sides(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "ticker": "KXETH15M-26DEC31-3600",
                "series": "KXETH15M",
                "minute": 1,
                "yes_bid": 0.30,
                "yes_ask": 0.31,
                "volume": 0.0,
                "yes_vol": 5.0,
                "no_vol": 8.0,
                "open_ts": 1731234567,
                "close_ts": 1731234567 + 900,
                "floor_strike": 3500.0,
                "expiration_value": 0.0,
                "result": "no",
                "spot": 3500.0,
                "sigma_per_min": 0.3,
            },
        ])
        tickers = dgs.build_tickers(df)
        meta = tickers["KXETH15M-26DEC31-3600"]
        assert meta["yes_won"] is False
        assert meta["strike"] == 3500.0
        q = meta["book"][1]
        assert q["yes_vol"] == 5.0
        assert q["no_vol"] == 8.0
        assert q["vol"] == 5.0  # yes_vol is truthy

    def test_no_result(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "ticker": "KXBTC15M-26NOV0521-48000",
                "series": "KXBTC15M",
                "minute": 1,
                "yes_bid": 0.50,
                "yes_ask": 0.51,
                "volume": 10.0,
                "open_ts": 1731234567,
                "close_ts": 1731234567 + 900,
                "floor_strike": 100.0,
                "expiration_value": 100.0,
                "result": "",
                "spot": 99000.0,
                "sigma_per_min": 0.5,
            },
        ])
        tickers = dgs.build_tickers(df)
        meta = tickers["KXBTC15M-26NOV0521-48000"]
        assert meta["yes_won"] is False
        assert meta["has_result"] is False

    def test_multiple_tickers(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "ticker": "KXBTC15M-A", "series": "KXBTC15M", "minute": 1,
                "yes_bid": 0.50, "yes_ask": 0.51, "volume": 10.0,
                "open_ts": 1731234567, "close_ts": 1731234567 + 900,
                "floor_strike": 100.0, "expiration_value": 100.0,
                "result": "yes", "spot": 99000.0, "sigma_per_min": 0.5,
            },
            {
                "ticker": "KXETH15M-B", "series": "KXETH15M", "minute": 1,
                "yes_bid": 0.30, "yes_ask": 0.31, "volume": 5.0,
                "open_ts": 1731234567, "close_ts": 1731234567 + 900,
                "floor_strike": 3500.0, "expiration_value": 0.0,
                "result": "no", "spot": 3500.0, "sigma_per_min": 0.3,
            },
        ])
        tickers = dgs.build_tickers(df)
        assert len(tickers) == 2
        assert "KXBTC15M-A" in tickers
        assert "KXETH15M-B" in tickers

    def test_book_sorted_by_minute(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "ticker": "KXBTC15M-A", "series": "KXBTC15M", "minute": 3,
                "yes_bid": 0.50, "yes_ask": 0.51, "volume": 10.0,
                "open_ts": 1731234567, "close_ts": 1731234567 + 900,
                "floor_strike": 100.0, "expiration_value": 100.0,
                "result": "yes", "spot": 99000.0, "sigma_per_min": 0.5,
            },
            {
                "ticker": "KXBTC15M-A", "series": "KXBTC15M", "minute": 1,
                "yes_bid": 0.40, "yes_ask": 0.41, "volume": 5.0,
                "open_ts": 1731234567, "close_ts": 1731234567 + 900,
                "floor_strike": 100.0, "expiration_value": 100.0,
                "result": "yes", "spot": 99000.0, "sigma_per_min": 0.5,
            },
        ])
        tickers = dgs.build_tickers(df)
        book = tickers["KXBTC15M-A"]["book"]
        assert list(book.keys()) == [1, 3]


# =====================================================================
# load_collected (named target)
# =====================================================================

class TestLoadCollected:
    def test_basic(self, tmp_path):
        p = tmp_path / "collected.jsonl"
        p.write_text(
            '{"ticker":"KXBTC15M-A","series":"KXBTC15M","minute":1,"yes_bid":0.50,"yes_ask":0.51,"volume":10.0}\n'
            '{"ticker":"KXBTC15M-A","series":"KXBTC15M","minute":2,"yes_bid":0.49,"yes_ask":0.50,"volume":8.0}\n'
        )
        with patch.dict("sys.modules", {"pandas": MagicMock()}):
            import pandas as pd
            pd.read_json = MagicMock(return_value={"rows": 2})
            result = dgs.load_collected(str(p))
            pd.read_json.assert_called_once()
            call_args = pd.read_json.call_args
            assert str(Path(call_args[0][0])) == str(p)
            assert call_args[1].get("lines") is True


# =====================================================================
# load_days (named target) - mocked pandas + huggingface_hub
# =====================================================================

class TestLoadDays:
    def test_enriched_exists(self, tmp_path):
        enriched_dir = tmp_path / "enriched"
        enriched_dir.mkdir()
        (enriched_dir / "quote_history_2026-07-23.enriched.parquet").write_text("fake")
        hf_cache = tmp_path / "hf_cache"
        hf_cache.mkdir()
        with patch.object(dgs, "ENRICHED_DIR", enriched_dir), \
             patch.object(dgs, "HF_CACHE", hf_cache), \
             patch.dict("sys.modules", {"pandas": MagicMock()}):
            import pandas as pd
            pd.read_parquet = MagicMock(return_value="frame")
            pd.concat = MagicMock(return_value="concat_result")
            result = dgs.load_days(["2026-07-23"])
            assert result == "concat_result"
            pd.read_parquet.assert_called_once()
            call_path = str(pd.read_parquet.call_args[0][0])
            assert "2026-07-23.enriched.parquet" in call_path

    def test_raw_parquet_download(self, tmp_path):
        enriched_dir = tmp_path / "enriched"
        enriched_dir.mkdir()
        hf_cache = tmp_path / "hf_cache"
        hf_cache.mkdir()
        # Do NOT create the raw parquet - force the download path
        with patch.object(dgs, "ENRICHED_DIR", enriched_dir), \
             patch.object(dgs, "HF_CACHE", hf_cache), \
             patch.object(dgs.Path, "read_bytes", return_value=b"raw parquet bytes"), \
             patch.dict("sys.modules", {"pandas": MagicMock(), "huggingface_hub": MagicMock()}):
            import pandas as pd
            import huggingface_hub as hf
            pd.read_parquet = MagicMock(return_value="frame")
            pd.concat = MagicMock(return_value="concat_result")
            hf.hf_hub_download = MagicMock(return_value="/tmp/src.parquet")
            result = dgs.load_days(["2026-07-23"])
            assert result == "concat_result"
            hf.hf_hub_download.assert_called_once()

    def test_no_days(self, tmp_path):
        enriched_dir = tmp_path / "enriched"
        enriched_dir.mkdir()
        hf_cache = tmp_path / "hf_cache"
        hf_cache.mkdir()
        with patch.object(dgs, "ENRICHED_DIR", enriched_dir), \
             patch.object(dgs, "HF_CACHE", hf_cache), \
             patch.dict("sys.modules", {"pandas": MagicMock()}):
            import pandas as pd
            pd.concat = MagicMock(return_value="empty")
            result = dgs.load_days([])
            assert result == "empty"


# =====================================================================
# market_at (supporting)
# =====================================================================

class TestMarketAt:
    def test_basic(self):
        meta = {
            "series": "KXBTC15M",
            "close_ts": 1731234567 + 900,
            "strike": 100.0,
            "expiration": 100.0,
            "book": {
                1: {"bid": 50, "ask": 51, "yes_vol": 10, "no_vol": 8},
            },
        }
        mkt = dgs.market_at("KXBTC15M-A", meta, 1)
        assert mkt.ticker == "KXBTC15M-A"
        assert mkt.series == "KXBTC15M"
        assert mkt.strike == 100.0
        assert mkt.yes_bid == 50
        assert mkt.yes_ask == 51
        assert mkt.no_bid == 49  # 100 - 51
        assert mkt.no_ask == 50  # 100 - 50
        assert mkt.yes_liquidity == 10
        assert mkt.no_liquidity == 8
        assert mkt.minutes_left == 14  # 15 - 1


# =====================================================================
# Sim dataclass (supporting)
# =====================================================================

class TestSim:
    def test_defaults(self):
        s = dgs.Sim(start_balance=35.0)
        assert s.start_balance == 35.0
        assert s.cash == 35.0
        assert s.peak == 35.0
        assert s.max_dd == 0.0
        assert s.trades == []
        assert s.positions == []
        assert s.attempts == 0
        assert s.fills == 0
        assert s.equity_curve == []
        assert s.daily_equity == {}
        assert s.rm is not None

    def test_equity(self):
        s = dgs.Sim(start_balance=35.0)
        s.cash = 30.0
        s.positions = [{"cost": 4.0}, {"cost": 1.0}]
        assert s.equity() == 35.0

    def test_exposure(self):
        s = dgs.Sim(start_balance=35.0)
        s.positions = [{"cost": 4.0}, {"cost": 1.0}]
        assert s.exposure() == 5.0

    def test_mtm(self):
        s = dgs.Sim(start_balance=35.0)
        s.cash = 30.0
        s.positions = [{"cost": 4.0}]
        assert s.mtm() == 4.0

    def test_tick(self):
        s = dgs.Sim(start_balance=35.0)
        s.tick(1731234567.0)
        assert dgs._CLOCK["t"] == 1731234567.0

    def test_mark_updates_peak_and_dd(self):
        s = dgs.Sim(start_balance=100.0)
        s.cash = 90.0
        s.positions = [{"cost": 5.0}]
        s.mark()
        assert s.peak == 100.0
        assert s.max_dd == pytest.approx(0.05)  # (100-95)/100 = 5%
        assert len(s.equity_curve) == 1
        assert s.equity_curve[0] == 95.0

    def test_mark_drawdown(self):
        s = dgs.Sim(start_balance=100.0)
        s.mark()  # peak = 100, eq = 100
        s.cash = 80.0
        s.positions = [{"cost": 5.0}]
        s.mark()  # eq = 85, peak stays 100, dd = 15%
        assert s.max_dd == pytest.approx(0.15)

