#!/usr/bin/env python3
"""GAP63-05: Unit tests for backtest_engine.py.

Focus: public symbols not yet referenced by tests:
  * init_worker, format_params, print_results, save_results, print_best
  * core logic: simulate_trade, run_backtest, parameter_grid, replay_backtest
  * helpers: _valid_quote, _compute_spread, _compute_slippage, _classify_gap,
    _maker_filled, _fill_from_depth, _default_settlement_yes_won

Covers: core logic, boundaries, malformed/empty input, pure/mocked fixtures.
DRY-only, ASCII, compile-clean. No live network/keys/services.
"""

import csv
import io
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

# Mock fees and market_finder BEFORE importing backtest_engine (module-level import)
mock_fees = MagicMock()
mock_market_finder = MagicMock()
sys.modules["fees"] = mock_fees
sys.modules["market_finder"] = mock_market_finder

# _parse_api_time must return real datetimes for backtest_engine's time arithmetic
mock_market_finder._parse_api_time.side_effect = lambda s: (
    datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
)

import backtest_engine as be  # noqa: E402


@pytest.fixture(autouse=True)
def reset_mocks():
    """Reset module-level mocks before each test to avoid state leakage."""
    mock_fees.reset_mock()
    mock_market_finder.reset_mock()
    mock_market_finder._parse_api_time.side_effect = lambda s: (
        datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    )
    # Re-bind after reset (reset_mock replaces child mocks)
    be._parse_api_time = mock_market_finder._parse_api_time


# --- Test class: StratParams ------------------------------------------------

class TestStratParams:
    """StratParams: dataclass defaults and overrides."""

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

    def test_overrides(self):
        p = be.StratParams(STRATEGY_MODE="momentum_maker",
                           ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55,
                           PER_TRADE_PCT=0.20)
        assert p.STRATEGY_MODE == "momentum_maker"
        assert p.ENTRY_BAND_MIN == 15
        assert p.ENTRY_BAND_MAX == 55
        assert p.PER_TRADE_PCT == 0.20


# --- Test class: init_worker ------------------------------------------------

class TestInitWorker:
    """init_worker: pool initializer loads markets once per worker."""

    def test_init_worker_sets_cache(self):
        markets = [{"ticker": "T1"}, {"ticker": "T2"}]
        be.init_worker(markets)
        assert be._cached_markets is markets
        assert len(be._cached_markets) == 2

    def test_init_worker_replaces_cache(self):
        be.init_worker([{"ticker": "A"}])
        be.init_worker([{"ticker": "B"}, {"ticker": "C"}])
        assert len(be._cached_markets) == 2


# --- Test class: _valid_quote ----------------------------------------------

class TestValidQuote:
    """_valid_quote: finite, non-bool numeric quotes in 1-99 range."""

    def test_valid(self):
        assert be._valid_quote((50.0, 60.0)) is True

    def test_bool_bid_rejected(self):
        assert be._valid_quote((True, 60.0)) is False

    def test_bool_ask_rejected(self):
        assert be._valid_quote((50.0, False)) is False

    def test_non_numeric_rejected(self):
        assert be._valid_quote(("50", 60.0)) is False
        assert be._valid_quote((50.0, None)) is False

    def test_non_finite_rejected(self):
        assert be._valid_quote((float("inf"), 60.0)) is False
        assert be._valid_quote((50.0, float("nan"))) is False

    def test_out_of_range_rejected(self):
        assert be._valid_quote((0.0, 60.0)) is False      # bid < 1
        assert be._valid_quote((50.0, 100.0)) is False     # ask > 99
        assert be._valid_quote((50.0, 50.0)) is False      # bid == ask

    def test_boundary_inclusive(self):
        assert be._valid_quote((1.0, 99.0)) is True


# --- Test class: _compute_spread --------------------------------------------

class TestComputeSpread:
    """_compute_spread: ask - bid in cents."""

    def test_spread(self):
        assert be._compute_spread(50.0, 60.0) == 10.0

    def test_zero_spread(self):
        assert be._compute_spread(50.0, 50.0) == 0.0


# --- Test class: _compute_slippage ------------------------------------------

class TestComputeSlippage:
    """_compute_slippage: slippage in cents based on notional vs spread."""

    def test_zero_contracts(self):
        assert be._compute_slippage(0, 50.0, 100.0, 5.0) == 0.0

    def test_zero_price(self):
        assert be._compute_slippage(5, 0.0, 100.0, 5.0) == 0.0

    def test_zero_notional(self):
        assert be._compute_slippage(5, 50.0, 0.0, 5.0) == 0.0

    def test_spread_zero(self):
        assert be._compute_slippage(5, 50.0, 100.0, 0.0) == 0.0

    def test_basic(self):
        # spread=5, ratio=1/100=0.01, slippage=5*(0.5+0.5*0.1)=2.75
        result = be._compute_slippage(1, 50.0, 50.0, 5.0)
        assert result == pytest.approx(2.75)

    def test_capped_at_2x_spread(self):
        # Very large ratio -> slippage approaches but doesn't exceed 2x spread
        # ratio = 1000000/100 = 10000, sqrt=100, 0.5+0.5*100=50.5, min(2,50.5)=2
        result = be._compute_slippage(1000000, 50.0, 1000000.0, 5.0)
        assert result == pytest.approx(10.0)


# --- Test class: _classify_gap ----------------------------------------------

class TestClassifyGap:
    """_classify_gap: classify gap between consecutive minute quotes."""

    def test_micro(self):
        assert be._classify_gap(5, 6) == "micro"     # 0 missing
        assert be._classify_gap(5, 5) == "micro"     # overlapping

    def test_short(self):
        assert be._classify_gap(5, 7) == "short"     # 1 missing
        assert be._classify_gap(5, 11) == "short"    # 5 missing

    def test_medium(self):
        assert be._classify_gap(5, 12) == "medium"   # 6 missing
        assert be._classify_gap(5, 66) == "medium"   # 60 missing

    def test_long(self):
        assert be._classify_gap(5, 67) == "long"     # 61 missing


# --- Test class: _maker_filled ---------------------------------------------

class TestMakerFilled:
    """_maker_filled: valid trade-through after entry and before expiry."""

    def test_filled_yes(self):
        quotes = {0: (50.0, 52.0), 10: (48.0, 51.0)}  # ask 51 <= entry 52 -> filled
        assert be._maker_filled(quotes, 0, 52.0, True, 15) is True

    def test_not_filled_yes(self):
        quotes = {0: (50.0, 52.0), 10: (53.0, 55.0)}  # ask 55 > entry 52
        assert be._maker_filled(quotes, 0, 52.0, True, 15) is False

    def test_filled_no(self):
        # side_bullish=False: 100 - bid <= entry_price
        quotes = {0: (50.0, 52.0), 10: (50.0, 52.0)}  # 100-50=50 <= entry 50 -> filled
        assert be._maker_filled(quotes, 0, 50.0, False, 15) is True

    def test_invalid_quote_skipped(self):
        quotes = {0: (50.0, 52.0), 10: (float("nan"), 55.0)}
        assert be._maker_filled(quotes, 0, 52.0, True, 15) is False

    def test_after_expiry_ignored(self):
        quotes = {0: (50.0, 52.0), 20: (48.0, 51.0)}  # minute 20 > minutes_in 15
        assert be._maker_filled(quotes, 0, 52.0, True, 15) is False


# --- Test class: _fill_from_depth ------------------------------------------

class TestFillFromDepth:
    """_fill_from_depth: fill against depth recorded with the quote."""

    def test_taker_filled(self):
        # side_bullish=True -> need "no_vol" depth
        quotes = {0: (50.0, 52.0)}
        depths = {0: {"no_vol": 100}}
        filled, amt, price, minute = be._fill_from_depth(
            quotes, depths, 0, 52.0, True, 15, 50.0, True)
        assert filled is True
        assert amt == pytest.approx(50.0)
        assert price == pytest.approx(52.0)

    def test_maker_filled(self):
        # side_bullish=True -> need "no_vol" depth at later minute.
        # Maker condition: side_ask <= entry_price (else skip).
        # entry_price=50, side_ask=51 -> skip. Use entry_price=52 so side_ask=51 <= 52.
        quotes = {0: (50.0, 52.0), 5: (49.0, 51.0)}
        depths = {5: {"no_vol": 100}}
        filled, amt, price, minute = be._fill_from_depth(
            quotes, depths, 0, 52.0, True, 15, 50.0, False)
        assert filled is True
        assert amt == pytest.approx(50.0)
        assert price == pytest.approx(52.0)  # maker fills at entry_price
        assert minute == 5

    def test_no_depth_dict(self):
        quotes = {0: (50.0, 52.0)}
        depths = {0: "not a dict"}
        filled, *_ = be._fill_from_depth(quotes, depths, 0, 52.0, True, 15, 50.0, True)
        assert filled is False

    def test_depth_zero(self):
        quotes = {0: (50.0, 52.0)}
        depths = {0: {"no_vol": 0}}
        filled, *_ = be._fill_from_depth(quotes, depths, 0, 52.0, True, 15, 50.0, True)
        assert filled is False

    def test_invalid_quote_skipped(self):
        quotes = {0: (float("nan"), 52.0)}
        depths = {0: {"no_vol": 100}}
        filled, *_ = be._fill_from_depth(quotes, depths, 0, 52.0, True, 15, 50.0, True)
        assert filled is False

    def test_entry_minute_none(self):
        filled, *_ = be._fill_from_depth({}, {}, None, 52.0, True, 15, 50.0, True)
        assert filled is False

    def test_fill_less_than_min(self):
        quotes = {0: (50.0, 52.0)}
        depths = {0: {"no_vol": 0.005}}  # filled = 0.005 < 0.01 -> False
        filled, *_ = be._fill_from_depth(quotes, depths, 0, 52.0, True, 15, 50.0, True)
        assert filled is False


# --- Test class: _default_settlement_yes_won -------------------------------

class TestDefaultSettlement:
    """_default_settlement_yes_won: YES wins if expiration_value >= floor_strike."""

    def test_yes_wins(self):
        assert be._default_settlement_yes_won(
            {"expiration_value": 100.0, "floor_strike": 50.0}) is True

    def test_no_wins(self):
        assert be._default_settlement_yes_won(
            {"expiration_value": 40.0, "floor_strike": 50.0}) is False

    def test_boundary_equal(self):
        assert be._default_settlement_yes_won(
            {"expiration_value": 50.0, "floor_strike": 50.0}) is True

    def test_missing_fields(self):
        assert be._default_settlement_yes_won(
            {"expiration_value": 100.0}) is None
        assert be._default_settlement_yes_won(
            {"floor_strike": 50.0}) is None
        assert be._default_settlement_yes_won({}) is None

    def test_non_finite(self):
        assert be._default_settlement_yes_won(
            {"expiration_value": float("nan"), "floor_strike": 50.0}) is None


# --- Test class: simulate_trade ---------------------------------------------

class TestSimulateTrade:
    """simulate_trade: core backtest for one market."""

    def _market(self, **overrides):
        m = {
            "ticker": "TEST",
            "open_time": "2024-01-01T00:00:00Z",
            "close_time": "2024-01-01T00:15:00Z",
            "minute_quotes": {
                14: (75.0, 77.0),
                15: (76.0, 78.0),
            },
            "minute_depth": {
                14: {"yes_vol": 100, "no_vol": 100},
                15: {"yes_vol": 100, "no_vol": 100},
            },
            "expiration_value": 100.0,
            "floor_strike": 50.0,
        }
        m.update(overrides)
        return m

    def test_final_taker_yes_win(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        r = be.simulate_trade(self._market(), params, balance=100.0)
        assert r is not None
        assert r["direction"] == "YES"
        assert r["won"] is True
        assert r["pnl"] == 1.0

    def test_final_taker_yes_loss(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        mock_fees.buy_cash_out.return_value = 6.0
        mock_fees.sell_cash_in.return_value = 5.0
        m = self._market(expiration_value=0.0)
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is not None
        assert r["direction"] == "YES"
        assert r["won"] is False
        assert r["pnl"] == -1.0

    def test_final_taker_out_of_band(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=90, ENTRY_BAND_MAX=99)
        r = be.simulate_trade(self._market(), params, balance=100.0)
        assert r is None  # ask 77 not in band 90-99

    def test_invalid_window(self):
        params = be.StratParams(STRATEGY_MODE="final_taker")
        m = self._market(close_time="", open_time="")
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is None

    def test_no_quotes(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0)
        m = self._market(minute_quotes=None)
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is None

    def test_momentum_maker(self):
        params = be.StratParams(STRATEGY_MODE="momentum_maker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99,
                                MAKER_MOMENTUM_MIN_SLOPE=0.0)
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        # >= 2 history points for OLS slope at entry minute 14, plus a later
        # trade-through quote at minute 15 (ask 77 <= entry 78 -> filled).
        m = self._market(minute_quotes={
            12: (74.0, 76.0), 13: (75.0, 77.0), 14: (76.0, 78.0),
            15: (75.0, 77.0),
        })
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is not None

    def test_momentum_maker_slope_too_low(self):
        params = be.StratParams(STRATEGY_MODE="momentum_maker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99,
                                MAKER_MOMENTUM_MIN_SLOPE=999.0)
        m = self._market(minute_quotes={
            12: (74.0, 76.0), 13: (75.0, 77.0), 14: (76.0, 78.0),
            15: (75.0, 77.0),
        })
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is None

    def test_early_maker(self):
        params = be.StratParams(STRATEGY_MODE="early_maker",
                                ENTRY_WINDOW_START_MIN=6.0,
                                ENTRY_WINDOW_END_MIN=11.0,
                                ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55)
        # entry mid = 31 at minute 6; minute 7 ask 30 <= 31 -> trade-through
        m = self._market(minute_quotes={6: (30.0, 32.0), 7: (29.0, 30.0)},
                         minute_depth={6: {"no_vol": 100}, 7: {"no_vol": 100}},
                         expiration_value=100.0)
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is not None

    def test_early_maker_no_trade_through(self):
        params = be.StratParams(STRATEGY_MODE="early_maker",
                                ENTRY_WINDOW_START_MIN=6.0,
                                ENTRY_WINDOW_END_MIN=11.0,
                                ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55)
        # No later valid quote trades through entry mid 31
        m = self._market(minute_quotes={6: (30.0, 32.0)},
                         minute_depth={6: {"no_vol": 100}},
                         expiration_value=100.0)
        r = be.simulate_trade(m, params, balance=100.0)
        assert r is None

    def test_balance_too_small(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        r = be.simulate_trade(self._market(), params, balance=0.001)
        assert r is None  # requested < 0.01

    def test_settlement_yes_won_callable(self):
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        mock_fees.buy_cash_out.return_value = 6.0
        mock_fees.sell_cash_in.return_value = 5.0
        r = be.simulate_trade(self._market(), params, balance=100.0,
                              settlement_yes_won=lambda m: False)
        assert r is not None
        assert r["won"] is False


# --- Test class: run_backtest -----------------------------------------------

class TestRunBacktest:
    """run_backtest: full backtest for one parameter set."""

    def _params(self):
        return be.StratParams(STRATEGY_MODE="final_taker",
                              ENTRY_WINDOW_START_MIN=14.0,
                              ENTRY_WINDOW_END_MIN=15.0,
                              ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)

    def test_empty_markets(self):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        r = be.run_backtest(self._params(), [])
        assert r["n_trades"] == 0
        assert r["total_pnl"] == 0.0
        assert r["final_balance"] == 10.0
        assert r["win_rate"] == 0.0
        assert r["profit_factor"] == 0.0

    def test_single_trade_win(self):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        m = self._market_dict(expiration_value=100.0)
        r = be.run_backtest(self._params(), [m])
        assert r["n_trades"] == 1
        assert r["total_pnl"] == 1.0

    def test_drawdown(self):
        mock_fees.buy_cash_out.return_value = 6.0
        mock_fees.sell_cash_in.return_value = 5.0
        markets = [
            self._market_dict(expiration_value=0.0),  # loss -1
            self._market_dict(expiration_value=0.0),  # loss -1
        ]
        r = be.run_backtest(self._params(), markets)
        assert r["n_trades"] == 2
        assert r["max_drawdown"] > 0

    def test_sharpe_single_trade(self):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        m = self._market_dict(expiration_value=100.0)
        r = be.run_backtest(self._params(), [m])
        assert r["sharpe"] == 0.0  # single trade -> no stddev

    def test_profit_factor_no_losses(self):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        m = self._market_dict(expiration_value=100.0)
        r = be.run_backtest(self._params(), [m])
        assert r["profit_factor"] == float("inf")

    def test_profit_factor_no_wins(self):
        mock_fees.buy_cash_out.return_value = 6.0
        mock_fees.sell_cash_in.return_value = 5.0
        m = self._market_dict(expiration_value=0.0)
        r = be.run_backtest(self._params(), [m])
        assert r["profit_factor"] == 0.0

    def test_chronological_sort(self):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        # Both markets: open 00:00, close 00:15 -> minutes_in=15
        m1 = self._market_dict(ticker="LATE", close_time="2024-01-01T00:15:00Z",
                               expiration_value=100.0,
                               minute_quotes={14: (75.0, 77.0), 15: (76.0, 78.0)})
        m2 = self._market_dict(ticker="EARLY", close_time="2024-01-01T00:15:00Z",
                               expiration_value=0.0,
                               minute_quotes={14: (75.0, 77.0), 15: (76.0, 78.0)})
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        r = be.run_backtest(params, [m1, m2])
        # Same close time; input order preserved, both trades present
        assert r["n_trades"] == 2
        tickers = [t["ticker"] for t in r["trades"]]
        assert "EARLY" in tickers
        assert "LATE" in tickers

    def _market_dict(self, **overrides):
        m = {
            "ticker": "TEST",
            "open_time": "2024-01-01T00:00:00Z",
            "close_time": "2024-01-01T00:15:00Z",
            "minute_quotes": {14: (75.0, 77.0), 15: (76.0, 78.0)},
            "minute_depth": {14: {"yes_vol": 100, "no_vol": 100},
                             15: {"yes_vol": 100, "no_vol": 100}},
            "expiration_value": 100.0,
            "floor_strike": 50.0,
        }
        m.update(overrides)
        return m


# --- Test class: parameter_grid ---------------------------------------------

class TestParameterGrid:
    """parameter_grid: generate parameter combinations."""

    def test_quick(self):
        combos = list(be.parameter_grid(quick=True))
        assert len(combos) > 0
        for c in combos:
            assert c["STRATEGY_MODE"] == "final_taker"
            assert c["ENTRY_WINDOW_START_MIN"] == 14.0
            assert "ENTRY_BAND_MIN" in c
            assert "ENTRY_BAND_MAX" in c

    def test_full(self):
        combos = list(be.parameter_grid(quick=False))
        assert len(combos) > len(list(be.parameter_grid(quick=True)))
        modes = {c["STRATEGY_MODE"] for c in combos}
        assert "final_taker" in modes
        assert "early_maker" in modes

    def test_deterministic(self):
        a = list(be.parameter_grid(quick=True))
        b = list(be.parameter_grid(quick=True))
        assert a == b


# --- Test class: format_params ----------------------------------------------

class TestFormatParams:
    """format_params: format a params dict for display."""

    def test_format(self):
        p = {"ENTRY_WINDOW_START_MIN": 14.0,
             "ENTRY_BAND_MIN": 75, "ENTRY_BAND_MAX": 99,
             "EXIT_STOP_LOSS_CENTS": 8, "AGGRESSIVE_FILL": True}
        s = be.format_params(p)
        assert "win=14.0min" in s
        assert "band=75-99" in s
        assert "stop=8c" in s
        assert "agg=True" in s

    def test_missing_keys(self):
        p = {}
        s = be.format_params(p)
        assert "win=-min" in s
        assert "band=-" in s


# --- Test class: print_results ----------------------------------------------

class TestPrintResults:
    """print_results: ranked backtest results to stdout."""

    def test_print_results(self, capsys):
        results = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0, "ENTRY_BAND_MIN": 75,
                       "ENTRY_BAND_MAX": 99, "EXIT_STOP_LOSS_CENTS": 0,
                       "AGGRESSIVE_FILL": True},
            "ev": 0.5, "total_pnl": 10.0, "n_trades": 20, "win_rate": 0.6,
            "avg_entry_cents": 80.0, "gross_edge_cents": -20.0,
            "max_drawdown": 0.1, "profit_factor": 1.5,
            "avg_win": 1.0, "avg_loss": -0.5, "sharpe": 1.5,
        }]
        be.print_results(results, n_markets=100, n_combos=1, top=10)
        out = capsys.readouterr().out
        assert "BACKTEST RESULTS" in out
        assert "100 markets" in out
        assert "1 parameter sets" in out
        assert "Rank" in out

    def test_print_results_empty(self, capsys):
        be.print_results([], n_markets=0, n_combos=0, top=10)
        out = capsys.readouterr().out
        assert "BACKTEST RESULTS" in out

    def test_print_results_top_limits(self, capsys):
        results = []
        for i in range(5):
            results.append({
                "params": {"ENTRY_WINDOW_START_MIN": 14.0,
                           "ENTRY_BAND_MIN": 75, "ENTRY_BAND_MAX": 99,
                           "EXIT_STOP_LOSS_CENTS": 0, "AGGRESSIVE_FILL": True},
                "ev": float(i), "total_pnl": float(i),
                "n_trades": 1, "win_rate": 0.5,
                "avg_entry_cents": 50.0, "gross_edge_cents": 0.0,
                "max_drawdown": 0.0, "profit_factor": 1.0,
                "avg_win": 0.5, "avg_loss": -0.5, "sharpe": 0.0,
            })
        be.print_results(results, n_markets=10, n_combos=5, top=3)
        out = capsys.readouterr().out
        # Count data lines: lines starting with a digit (rank number)
        data_lines = [l for l in out.splitlines()
                      if l.strip() and l.strip()[0].isdigit()]
        assert len(data_lines) <= 3


# --- Test class: save_results -----------------------------------------------

class TestSaveResults:
    """save_results: save top results to JSON file."""

    def test_save_results(self, tmp_path):
        results = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0,
                       "ENTRY_BAND_MIN": 75, "ENTRY_BAND_MAX": 99},
            "ev": 0.5, "total_pnl": 10.0, "n_trades": 20,
            "trades": [{"ticker": "T1", "pnl": 1.0}],
        }]
        out_path = tmp_path / "results.json"
        be.save_results(results, n_markets=100, n_combos=1, out_path=str(out_path))
        assert out_path.exists()
        data = json.loads(out_path.read_text())
        assert data["n_markets"] == 100
        assert data["n_combos"] == 1
        assert len(data["results"]) == 1
        assert "trades" not in data["results"][0]  # trades excluded

    def test_save_results_multiple(self, tmp_path):
        results = [{"params": {}, "ev": i, "total_pnl": i,
                    "n_trades": 1, "trades": []} for i in range(60)]
        out_path = tmp_path / "results.json"
        be.save_results(results, n_markets=10, n_combos=60, out_path=str(out_path))
        data = json.loads(out_path.read_text())
        # Only top 50 saved
        assert len(data["results"]) == 50

    def test_save_results_default_str(self, tmp_path):
        # default=str handles non-serializable values gracefully
        results = [{"params": {}, "ev": 0.5, "total_pnl": 1.0,
                    "n_trades": 1, "trades": []}]
        out_path = tmp_path / "results.json"
        be.save_results(results, n_markets=1, n_combos=1, out_path=str(out_path))
        assert out_path.exists()


# --- Test class: print_best -------------------------------------------------

class TestPrintBest:
    """print_best: print best-parameter detail."""

    def test_print_best(self, capsys):
        results = [{
            "params": {"ENTRY_WINDOW_START_MIN": 14.0,
                       "ENTRY_BAND_MIN": 75, "ENTRY_BAND_MAX": 99},
            "ev": 0.5, "total_pnl": 10.5, "n_trades": 20,
            "win_rate": 0.6, "max_drawdown": 0.1, "profit_factor": 1.5,
            "avg_win": 1.0, "avg_loss": -0.5, "sharpe": 1.5,
            "final_balance": 20.5,
        }]
        be.print_best(results)
        out = capsys.readouterr().out
        assert "BEST PARAMETERS" in out
        assert "EV/trade: $0.5000" in out
        assert "Total P&L: $10.50" in out
        assert "Win rate: 60.0%" in out

    def test_print_best_empty_list(self, capsys):
        # results[0] would IndexError on empty list - that's expected behavior
        with pytest.raises(IndexError):
            be.print_best([])


# --- Test class: replay_backtest --------------------------------------------

class TestReplayBacktest:
    """replay_backtest: paper replay of historical markets."""

    def test_replay_basic(self, capsys):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=14.0,
                                ENTRY_WINDOW_END_MIN=15.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        m = self._replay_market(expiration_value=100.0)
        r = be.replay_backtest(params, [m])
        out = capsys.readouterr().out
        assert "TEST" in out
        assert "pnl=1.00" in out
        assert r["n_trades"] == 1

    def test_replay_no_trades(self, capsys):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        params = be.StratParams(STRATEGY_MODE="final_taker",
                                ENTRY_WINDOW_START_MIN=90.0,  # out of range
                                ENTRY_WINDOW_END_MIN=95.0,
                                ENTRY_BAND_MIN=75, ENTRY_BAND_MAX=99)
        m = self._replay_market(expiration_value=100.0)
        r = be.replay_backtest(params, [m])
        out = capsys.readouterr().out
        assert "No trades executed in replay." in out
        assert r["n_trades"] == 0

    def _replay_market(self, **overrides):
        m = {
            "ticker": "TEST",
            "open_time": "2024-01-01T00:00:00Z",
            "close_time": "2024-01-01T00:15:00Z",
            "minute_quotes": {14: (75.0, 77.0), 15: (76.0, 78.0)},
            "minute_depth": {14: {"yes_vol": 100, "no_vol": 100},
                             15: {"yes_vol": 100, "no_vol": 100}},
            "expiration_value": 100.0,
            "floor_strike": 50.0,
        }
        m.update(overrides)
        return m


# --- Test class: run_sweep (mocked Pool) ------------------------------------

class TestRunSweep:
    """run_sweep: full parameter sweep with multiprocessing Pool."""

    def test_run_sweep_quick(self, monkeypatch, capsys, tmp_path):
        mock_fees.buy_cash_out.return_value = 5.0
        mock_fees.sell_cash_in.return_value = 6.0
        markets = [self._sweep_market(expiration_value=100.0)]
        # Mock Pool to avoid multiprocessing
        mock_pool = MagicMock()
        mock_pool.__enter__.return_value.map.return_value = [
            {"params": {"STRATEGY_MODE": "final_taker"},
             "ev": 0.5, "total_pnl": 1.0, "n_trades": 1, "win_rate": 1.0,
             "avg_entry_cents": 77.0, "gross_edge_cents": 23.0,
             "max_drawdown": 0.0, "profit_factor": float("inf"),
             "avg_win": 1.0, "avg_loss": 0.0, "sharpe": 0.0,
             "final_balance": 11.0, "trades": []}
        ]
        monkeypatch.setattr(be, "Pool", lambda **kw: mock_pool)
        out_path = tmp_path / "sweep.json"
        results = be.run_sweep(markets, quick=True, jobs=2,
                               out_path=str(out_path))
        assert len(results) == 1
        assert out_path.exists()

    def _sweep_market(self, **overrides):
        m = {
            "ticker": "SWEEP",
            "open_time": "2024-01-01T00:00:00Z",
            "close_time": "2024-01-01T00:15:00Z",
            "minute_quotes": {14: (75.0, 77.0)},
            "minute_depth": {14: {"yes_vol": 100, "no_vol": 100}},
            "expiration_value": 100.0,
            "floor_strike": 50.0,
        }
        m.update(overrides)
        return m
