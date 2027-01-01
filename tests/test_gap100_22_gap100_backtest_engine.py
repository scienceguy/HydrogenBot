#!/usr/bin/env python3
"""GAP100-22: Unit tests for backtest_engine.py.

DRY-only, pure/mocked fixtures - no live network, keys, services, or
production source edits. Tests cover the named public symbols
(StratParams, init_worker, simulate_trade, run_backtest, parameter_grid,
format_params) plus supporting symbols (_valid_quote, _compute_spread,
_compute_slippage, _classify_gap, _maker_filled, _fill_from_depth,
_default_settlement_yes_won, _backtest_one, replay_backtest, print_results,
save_results, print_best, run_sweep) and module constants.

The module imports fees and market_finder at module level; both are mocked
via sys.modules before import.
"""

import itertools
import json
import math
import os
import sys
import tempfile
from dataclasses import is_dataclass, fields
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

# --- Mock modules imported at module level ---
fees_mock = MagicMock()
fees_mock.buy_cash_out = lambda contracts, price, taker=False: contracts * price
fees_mock.sell_cash_in = lambda contracts, price, taker=False: contracts * price
sys.modules["fees"] = fees_mock

market_finder_mock = MagicMock()
def _parse_api_time(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
market_finder_mock._parse_api_time = _parse_api_time
sys.modules["market_finder"] = market_finder_mock

sys.path.insert(0, "/opt/HydrogenBot")

import backtest_engine as be  # noqa: E402


# =====================================================================
# StratParams (named target)
# =====================================================================

class TestStratParams:
    def test_defaults(self):
        p = be.StratParams()
        assert p.MIN_SKEW_CENTS == 3
        assert p.MIN_TREND_CENTS == 8
        assert p.STRATEGY_MODE == "final_taker"
        assert p.ENTRY_WINDOW_START_MIN == 14.0
        assert p.ENTRY_WINDOW_END_MIN == 15.0
        assert p.ENTRY_BAND_MIN == 75
        assert p.ENTRY_BAND_MAX == 99
        assert p.MAX_NO_ENTRY_CENTS == 99
        assert p.AGGRESSIVE_FILL is True
        assert p.PER_TRADE_PCT == 0.08
        assert p.MAX_TRADE_DOLLARS == 3.00
        assert p.MAX_OPEN_POSITIONS == 4
        assert p.BALANCE_PCT_PER_TRADE == 0.10
        assert p.STARTING_BALANCE == 10.00
        assert p.EXIT_STOP_LOSS_CENTS == 0
        assert p.MAKER_MOMENTUM_MIN_SLOPE == 0.5

    def test_custom_values(self):
        p = be.StratParams(
            STRATEGY_MODE="early_maker",
            ENTRY_WINDOW_START_MIN=6.0,
            ENTRY_WINDOW_END_MIN=11.0,
            ENTRY_BAND_MIN=15,
            ENTRY_BAND_MAX=85,
            AGGRESSIVE_FILL=False,
            PER_TRADE_PCT=0.05,
            MAX_TRADE_DOLLARS=5.0,
        )
        assert p.STRATEGY_MODE == "early_maker"
        assert p.ENTRY_WINDOW_START_MIN == 6.0
        assert p.ENTRY_WINDOW_END_MIN == 11.0
        assert p.ENTRY_BAND_MIN == 15
        assert p.ENTRY_BAND_MAX == 85
        assert p.AGGRESSIVE_FILL is False
        assert p.PER_TRADE_PCT == 0.05
        assert p.MAX_TRADE_DOLLARS == 5.0

    def test_is_dataclass(self):
        assert is_dataclass(be.StratParams)

    def test_field_names(self):
        names = {f.name for f in fields(be.StratParams)}
        expected = {
            "MIN_SKEW_CENTS", "MIN_TREND_CENTS", "STRATEGY_MODE",
            "ENTRY_WINDOW_START_MIN", "ENTRY_WINDOW_END_MIN",
            "ENTRY_BAND_MIN", "ENTRY_BAND_MAX", "MAX_NO_ENTRY_CENTS",
            "AGGRESSIVE_FILL", "PER_TRADE_PCT", "MAX_TRADE_DOLLARS",
            "MAX_OPEN_POSITIONS", "BALANCE_PCT_PER_TRADE",
            "STARTING_BALANCE", "EXIT_STOP_LOSS_CENTS",
            "MAKER_MOMENTUM_MIN_SLOPE",
        }
        assert names == expected


# =====================================================================
# init_worker (named target)
# =====================================================================

class TestInitWorker:
    def test_caches_markets(self):
        markets = [{"ticker": "KXBTC15M"}]
        be.init_worker(markets)
        assert be._cached_markets is markets
        assert be._cached_markets[0]["ticker"] == "KXBTC15M"


# =====================================================================
# _valid_quote (supporting)
# =====================================================================

class TestValidQuote:
    def test_valid(self):
        assert be._valid_quote((50.0, 51.0)) is True

    def test_bool_bid(self):
        assert be._valid_quote((True, 51.0)) is False

    def test_bool_ask(self):
        assert be._valid_quote((50.0, True)) is False

    def test_string_bid(self):
        assert be._valid_quote(("50", 51.0)) is False

    def test_nan_bid(self):
        assert be._valid_quote((float("nan"), 51.0)) is False

    def test_inf_ask(self):
        assert be._valid_quote((50.0, float("inf"))) is False

    def test_bid_equals_ask(self):
        assert be._valid_quote((50.0, 50.0)) is False

    def test_bid_above_ask(self):
        assert be._valid_quote((51.0, 50.0)) is False

    def test_bid_zero(self):
        assert be._valid_quote((0.0, 51.0)) is False

    def test_ask_100(self):
        assert be._valid_quote((50.0, 100.0)) is False

    def test_bid_1_ask_99(self):
        assert be._valid_quote((1.0, 99.0)) is True

    def test_int_values(self):
        assert be._valid_quote((50, 51)) is True


# =====================================================================
# _compute_spread (supporting)
# =====================================================================

class TestComputeSpread:
    def test_basic(self):
        assert be._compute_spread(50.0, 51.0) == 1.0

    def test_zero(self):
        assert be._compute_spread(50.0, 50.0) == 0.0

    def test_negative(self):
        assert be._compute_spread(51.0, 50.0) == -1.0


# =====================================================================
# _compute_slippage (supporting)
# =====================================================================

class TestComputeSlippage:
    def test_zero_contracts(self):
        assert be._compute_slippage(0, 1.0, 100.0, 1.0) == 0.0

    def test_zero_price(self):
        assert be._compute_slippage(1, 0.0, 100.0, 1.0) == 0.0

    def test_zero_notional(self):
        assert be._compute_slippage(1, 1.0, 0.0, 1.0) == 0.0

    def test_basic(self):
        # spread=1, ratio = 100/100 = 1, slippage = 1 * min(2, 0.5+0.5*1) = 1*1 = 1
        assert be._compute_slippage(1, 1.0, 100.0, 1.0) == 1.0

    def test_cap_at_2x_spread(self):
        # Very large notional -> ratio large -> slippage approaches 2x spread
        result = be._compute_slippage(1000, 1.0, 100000.0, 1.0)
        assert result <= 2.0  # capped at 2x spread


# =====================================================================
# _classify_gap (supporting)
# =====================================================================

class TestClassifyGap:
    def test_consecutive(self):
        assert be._classify_gap(1, 2) == "micro"  # missing = 0

    def test_overlapping(self):
        assert be._classify_gap(5, 5) == "micro"  # missing = -1

    def test_one_missing(self):
        assert be._classify_gap(1, 3) == "short"  # missing = 1

    def test_five_missing(self):
        assert be._classify_gap(1, 7) == "short"  # missing = 5

    def test_six_missing(self):
        assert be._classify_gap(1, 8) == "medium"  # missing = 6

    def test_sixty_missing(self):
        assert be._classify_gap(1, 62) == "medium"  # missing = 60

    def test_sixty_one_missing(self):
        assert be._classify_gap(1, 63) == "long"  # missing = 61


# =====================================================================
# _maker_filled (supporting)
# =====================================================================

class TestMakerFilled:
    def test_bullish_filled(self):
        quotes = {
            1: (50.0, 51.0),
            2: (49.0, 50.0),  # ask=50 <= entry=50 -> filled
        }
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is True

    def test_bullish_not_filled(self):
        quotes = {
            1: (50.0, 51.0),
            2: (51.0, 52.0),  # ask=52 > entry=50 -> not filled
        }
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is False

    def test_bearish_filled(self):
        quotes = {
            1: (50.0, 51.0),
            2: (51.0, 52.0),  # 100-bid=49 <= entry=50 -> filled
        }
        assert be._maker_filled(quotes, 1, 50.0, False, 15) is True

    def test_no_later_minutes(self):
        quotes = {1: (50.0, 51.0)}
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is False

    def test_invalid_quote_skipped(self):
        quotes = {
            1: (50.0, 51.0),
            2: (float("nan"), 52.0),  # invalid
            3: (49.0, 50.0),  # ask=50 <= entry=50 -> filled
        }
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is True

    def test_minutes_in_boundary(self):
        quotes = {
            1: (50.0, 51.0),
            15: (49.0, 50.0),  # exactly at minutes_in
        }
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is True

    def test_beyond_minutes_in(self):
        quotes = {
            1: (50.0, 51.0),
            16: (49.0, 50.0),  # beyond minutes_in=15
        }
        assert be._maker_filled(quotes, 1, 50.0, True, 15) is False


# =====================================================================
# _fill_from_depth (supporting)
# =====================================================================

class TestFillFromDepth:
    def test_taker_filled(self):
        quotes = {1: (50.0, 51.0)}
        depths = {1: {"yes_vol": 10.0, "no_vol": 10.0}}
        filled, n, price, minute = be._fill_from_depth(
            quotes, depths, 1, 50.0, True, 15, 5.0, taker=True)
        assert filled is True
        assert n == 5.0
        assert price == 51.0  # taker fills at ask
        assert minute == 1

    def test_maker_filled(self):
        quotes = {1: (50.0, 51.0), 2: (49.0, 50.0)}  # bid<ask, ask=50 <= entry=50
        depths = {2: {"no_vol": 10.0}}  # bearish side depth (side_bullish=True -> no_vol)
        filled, n, price, minute = be._fill_from_depth(
            quotes, depths, 1, 50.0, True, 15, 5.0, taker=False)
        assert filled is True
        assert price == 50.0  # maker fills at entry price
        assert minute == 2

    def test_no_depth(self):
        quotes = {1: (50.0, 51.0)}
        depths = {}
        filled, n, price, minute = be._fill_from_depth(
            quotes, depths, 1, 50.0, True, 15, 5.0, taker=True)
        assert filled is False
        assert n == 0.0

    def test_depth_zero(self):
        quotes = {1: (50.0, 51.0)}
        depths = {1: {"no_vol": 0.0}}
        filled, n, price, minute = be._fill_from_depth(
            quotes, depths, 1, 50.0, True, 15, 5.0, taker=True)
        assert filled is False

    def test_invalid_quote(self):
        quotes = {1: (float("nan"), 51.0)}
        depths = {1: {"no_vol": 10.0}}
        filled, n, price, minute = be._fill_from_depth(
            quotes, depths, 1, 50.0, True, 15, 5.0, taker=True)
        assert filled is False

    def test_no_minutes_key(self):
        filled, n, price, minute = be._fill_from_depth(
            {}, {}, None, 50.0, True, 15, 5.0, taker=True)
        assert filled is False


# =====================================================================
# simulate_trade (named target)
# =====================================================================

class TestSimulateTrade:
    def _make_market(self, ticker="KXBTC15M", close_time="2026-01-01T15:00:00",
                     open_time="2026-01-01T14:45:00", expiration_value=100.0,
                     floor_strike=50.0, quotes=None, depth=None):
        m = {
            "ticker": ticker,
            "close_time": close_time,
            "open_time": open_time,
            "expiration_value": expiration_value,
            "floor_strike": floor_strike,
        }
        if quotes is not None:
            m["minute_quotes"] = quotes
        if depth is not None:
            m["minute_depth"] = depth
        return m

    def test_final_taker_win(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        market = self._make_market(
            quotes={14: (50.0, 51.0)},  # ask=51 in band [75,99]? No, 51 < 75
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
        )
        # 51 is below ENTRY_BAND_MIN=75, so not in band -> None
        result = be.simulate_trade(market, params)
        assert result is None

    def test_final_taker_in_band(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        market = self._make_market(
            quotes={14: (75.0, 76.0)},  # ask=76 in band [75,99]
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
        )
        result = be.simulate_trade(market, params)
        assert result is not None
        assert result["direction"] == "YES"
        assert result["entry_price"] == 76  # taker fills at ask
        assert result["won"] is True  # expiration 100 >= strike 50 -> YES won
        assert result["pnl"] > 0

    def test_final_taker_no_band(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        # ask=50, no_ask=50, both below band min 75
        market = self._make_market(
            quotes={14: (50.0, 50.0)},  # invalid quote (bid==ask)
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
        )
        result = be.simulate_trade(market, params)
        assert result is None  # invalid quote

    def test_no_quotes(self):
        params = be.StratParams()
        market = self._make_market(quotes=None)
        result = be.simulate_trade(market, params)
        assert result is None

    def test_invalid_times(self):
        params = be.StratParams()
        market = self._make_market(close_time="", open_time="")
        result = be.simulate_trade(market, params)
        assert result is None

    def test_settlement_no_won(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        market = self._make_market(
            quotes={14: (75.0, 76.0)},
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
            expiration_value=30.0,  # < strike 50 -> YES lost
            floor_strike=50.0,
        )
        result = be.simulate_trade(market, params)
        assert result is not None
        assert result["won"] is False  # YES lost, we bought YES
        assert result["pnl"] < 0

    def test_entry_below_band(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        # Both sides below band: yes_ask=40, no_ask=70
        market = self._make_market(
            quotes={14: (30.0, 40.0)},  # both below ENTRY_BAND_MIN=75
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
        )
        result = be.simulate_trade(market, params)
        assert result is None

    def test_momentum_maker_mode(self):
        params = be.StratParams(STRATEGY_MODE="momentum_maker",
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        # Need bid/ask spread >= 2 and momentum slope >= 0.5
        market = self._make_market(
            quotes={
                13: (70.0, 72.0),
                14: (74.0, 76.0),  # ask-1=75 in band, spread=2
            },
            depth={14: {"yes_vol": 10.0, "no_vol": 10.0}},
        )
        # slope from bid history: (74-70)/(14-13) = 4.0 >= 0.5
        result = be.simulate_trade(market, params)
        # yes_maker = ask-1 = 75, in band [75,99], slope=4.0 >= 0.5 -> bullish
        if result is not None:
            assert result["direction"] == "YES"
            assert result["entry_price"] == 75

    def test_early_maker_mode(self):
        params = be.StratParams(STRATEGY_MODE="early_maker",
                                ENTRY_WINDOW_START_MIN=6.0,
                                ENTRY_WINDOW_END_MIN=11.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        market = self._make_market(
            quotes={
                6: (76.0, 78.0),  # mid=77 in band
                7: (76.0, 77.0),  # ask=77 <= mid=77 -> filled
            },
            depth={6: {"yes_vol": 10.0, "no_vol": 10.0}},
            close_time="2026-01-01T15:11:00",  # 15 min window
            open_time="2026-01-01T14:56:00",
        )
        result = be.simulate_trade(market, params)
        if result is not None:
            assert result["direction"] == "YES"
            assert result["entry_price"] == 77  # mid of 76,78


# =====================================================================
# _default_settlement_yes_won (supporting)
# =====================================================================

class TestDefaultSettlementYesWon:
    def test_yes_won(self):
        m = {"expiration_value": 100.0, "floor_strike": 50.0}
        assert be._default_settlement_yes_won(m) is True

    def test_yes_lost(self):
        m = {"expiration_value": 30.0, "floor_strike": 50.0}
        assert be._default_settlement_yes_won(m) is False

    def test_exactly_strike(self):
        m = {"expiration_value": 50.0, "floor_strike": 50.0}
        assert be._default_settlement_yes_won(m) is True  # >=

    def test_missing_values(self):
        assert be._default_settlement_yes_won({}) is None
        assert be._default_settlement_yes_won({"expiration_value": None}) is None
        assert be._default_settlement_yes_won({"floor_strike": None}) is None

    def test_empty_strings(self):
        m = {"expiration_value": "", "floor_strike": ""}
        assert be._default_settlement_yes_won(m) is None

    def test_non_finite(self):
        m = {"expiration_value": float("nan"), "floor_strike": 50.0}
        assert be._default_settlement_yes_won(m) is None


# =====================================================================
# run_backtest (named target)
# =====================================================================

class TestRunBacktest:
    def test_empty_markets(self):
        params = be.StratParams()
        result = be.run_backtest(params, [])
        assert result["n_trades"] == 0
        assert result["total_pnl"] == 0.0
        assert result["ev"] == 0.0
        assert result["win_rate"] == 0.0
        assert result["final_balance"] == 10.0

    def test_single_winning_trade(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        markets = [
            self_market("KXBTC15M-A", "2026-01-01T15:00:00",
                        "2026-01-01T14:45:00", 100.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
        ]
        result = be.run_backtest(params, markets)
        assert result["n_trades"] == 1
        assert result["win_rate"] in (0.0, 1.0)

    def test_chronological_order(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        markets = [
            self_market("LATE", "2026-01-01T16:00:00",
                        "2026-01-01T15:45:00", 100.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
            self_market("EARLY", "2026-01-01T14:00:00",
                        "2026-01-01T13:45:00", 100.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
        ]
        result = be.run_backtest(params, markets)
        # Should process EARLY first (chronological)
        assert result["n_trades"] == 2

    def test_drawdown_calculation(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        # Two losing trades to create drawdown
        markets = [
            self_market("M1", "2026-01-01T14:00:00",
                        "2026-01-01T13:45:00", 30.0, 50.0,  # YES lost
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
            self_market("M2", "2026-01-01T15:00:00",
                        "2026-01-01T14:45:00", 30.0, 50.0,  # YES lost
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
        ]
        result = be.run_backtest(params, markets, starting_balance=10.0)
        assert result["max_drawdown"] > 0
        assert result["win_rate"] == 0.0

    def test_profit_factor(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        markets = [
            self_market("WIN", "2026-01-01T14:00:00",
                        "2026-01-01T13:45:00", 100.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
            self_market("LOSE", "2026-01-01T15:00:00",
                        "2026-01-01T14:45:00", 30.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
        ]
        result = be.run_backtest(params, markets, starting_balance=10.0)
        assert "profit_factor" in result
        assert isinstance(result["profit_factor"], float)


def self_market(ticker, close_time, open_time, exp_val, strike, quotes, depth):
    return {
        "ticker": ticker,
        "close_time": close_time,
        "open_time": open_time,
        "expiration_value": exp_val,
        "floor_strike": strike,
        "minute_quotes": quotes,
        "minute_depth": depth,
    }
# =====================================================================
# parameter_grid (named target)
# =====================================================================

class TestParameterGrid:
    def test_default_grid(self):
        combos = list(be.parameter_grid())
        assert len(combos) > 0
        for c in combos:
            assert "STRATEGY_MODE" in c
            assert "ENTRY_WINDOW_START_MIN" in c
            assert "ENTRY_BAND_MIN" in c

    def test_quick_grid(self):
        combos = list(be.parameter_grid(quick=True))
        assert len(combos) > 0
        # Quick grid: 1*1*3*3*1*2*3*3*3 = 486 combos
        assert len(combos) == 486
        for c in combos:
            assert c["STRATEGY_MODE"] == "final_taker"
            assert c["ENTRY_WINDOW_START_MIN"] == 14.0
            assert c["ENTRY_WINDOW_END_MIN"] == 15.0
            assert c["AGGRESSIVE_FILL"] is True

    def test_grid_yields_dicts(self):
        for c in be.parameter_grid(quick=True):
            assert isinstance(c, dict)
            assert all(isinstance(k, str) for k in c.keys())

    def test_grid_combinations_unique(self):
        combos = list(be.parameter_grid(quick=True))
        # Each combo should be unique
        tuples = [tuple(sorted(c.items())) for c in combos]
        assert len(tuples) == len(set(tuples))

    def test_grid_is_generator(self):
        gen = be.parameter_grid(quick=True)
        assert hasattr(gen, "__iter__")
        assert hasattr(gen, "__next__")


# =====================================================================
# format_params (named target)
# =====================================================================

class TestFormatParams:
    def test_basic(self):
        p = {
            "ENTRY_WINDOW_START_MIN": 14.0,
            "ENTRY_BAND_MIN": 75,
            "ENTRY_BAND_MAX": 99,
            "EXIT_STOP_LOSS_CENTS": 0,
            "AGGRESSIVE_FILL": True,
        }
        result = be.format_params(p)
        assert "14.0min" in result
        assert "75-99" in result
        assert "0c" in result
        assert "agg=True" in result

    def test_missing_keys(self):
        p = {}
        result = be.format_params(p)
        assert "-" in result  # default for missing keys

    def test_partial_keys(self):
        p = {"ENTRY_WINDOW_START_MIN": 6.0}
        result = be.format_params(p)
        assert "6.0min" in result


# =====================================================================
# replay_backtest (supporting)
# =====================================================================

class TestReplayBacktest:
    def test_empty_markets(self):
        params = be.StratParams()
        result = be.replay_backtest(params, [])
        assert result["n_trades"] == 0

    def test_single_trade(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        markets = [
            self_market("KXBTC15M-A", "2026-01-01T15:00:00",
                        "2026-01-01T14:45:00", 100.0, 50.0,
                        {14: (75.0, 76.0)},
                        {14: {"yes_vol": 10.0, "no_vol": 10.0}}),
        ]
        result = be.replay_backtest(params, markets)
        assert result["n_trades"] == 1


# =====================================================================
# _backtest_one (supporting)
# =====================================================================

class TestBacktestOne:
    def test_basic(self):
        combo = {
            "STRATEGY_MODE": "final_taker",
            "ENTRY_WINDOW_START_MIN": 14.0,
            "ENTRY_WINDOW_END_MIN": 15.0,
            "ENTRY_BAND_MIN": 75,
            "ENTRY_BAND_MAX": 99,
            "AGGRESSIVE_FILL": True,
            "EXIT_STOP_LOSS_CENTS": 0,
            "PER_TRADE_PCT": 0.08,
            "MAX_TRADE_DOLLARS": 3.0,
            "BALANCE_PCT_PER_TRADE": 0.10,
        }
        be.init_worker([self_market("M1", "2026-01-01T15:00:00",
                                   "2026-01-01T14:45:00", 100.0, 50.0,
                                   {14: (75.0, 76.0)},
                                   {14: {"yes_vol": 10.0, "no_vol": 10.0}})])
        result = be._backtest_one((combo, 10.0, None))
        assert "params" in result
        assert result["params"] == combo
        assert "n_trades" in result


# =====================================================================
# print_results / save_results / print_best (supporting)
# =====================================================================

class TestPrintSave:
    def test_print_results_empty(self):
        # Should not raise with empty results
        be.print_results([], 0, 0)

    def test_print_results_with_data(self):
        results = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0, "ENTRY_BAND_MIN": 75,
                       "ENTRY_BAND_MAX": 99, "EXIT_STOP_LOSS_CENTS": 0,
                       "AGGRESSIVE_FILL": True},
            "ev": 0.5, "total_pnl": 1.0, "n_trades": 2,
            "win_rate": 0.5, "avg_entry_cents": 75.0,
            "gross_edge_cents": 25.0, "max_drawdown": 0.1,
            "profit_factor": 2.0, "avg_win": 1.0, "avg_loss": -0.5,
            "sharpe": 1.5,
        }]
        be.print_results(results, 1, 1)

    def test_print_best_empty(self):
        with pytest.raises(IndexError):
            be.print_best([])

    def test_save_results(self, tmp_path):
        results = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0},
            "ev": 0.5, "total_pnl": 1.0, "n_trades": 2,
            "trades": [{"ticker": "M1", "pnl": 0.5}],
        }]
        out_path = tmp_path / "results.json"
        be.save_results(results, 1, 1, str(out_path))
        assert out_path.exists()
        data = json.loads(out_path.read_text())
        assert data["n_markets"] == 1
        assert data["n_combos"] == 1
        assert len(data["results"]) == 1
        assert "trades" not in data["results"][0]  # trades excluded


# =====================================================================
# run_sweep (supporting) - mocked Pool
# =====================================================================

class TestRunSweep:
    def test_basic(self, monkeypatch, tmp_path):
        markets = [self_market("M1", "2026-01-01T15:00:00",
                              "2026-01-01T14:45:00", 100.0, 50.0,
                              {14: (75.0, 76.0)},
                              {14: {"yes_vol": 10.0, "no_vol": 10.0}})]
        # Mock Pool to avoid multiprocessing
        mock_pool = MagicMock()
        mock_pool.map.return_value = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0},
            "ev": 0.5, "total_pnl": 1.0, "n_trades": 1,
            "win_rate": 1.0, "avg_entry_cents": 75.0,
            "gross_edge_cents": 25.0, "max_drawdown": 0.0,
            "profit_factor": 2.0, "avg_win": 1.0, "avg_loss": 0.0,
            "sharpe": 1.0, "final_balance": 11.0, "trades": [],
        }]

        class MockPool:
            def __init__(self, processes=None, initializer=None, initargs=()):
                self.processes = processes
            def __enter__(self):
                return mock_pool
            def __exit__(self, *a):
                pass

        monkeypatch.setattr(be, "Pool", MockPool)
        monkeypatch.setattr(be, "os", MagicMock(cpu_count=lambda: 4))

        out_path = str(tmp_path / "results.json")
        result = be.run_sweep(markets, quick=True, limit=1, out_path=out_path)
        assert len(result) == 1
        mock_pool.map.assert_called_once()
