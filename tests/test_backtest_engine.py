"""Tests for backtest_engine.py — core backtest logic."""
import pytest
from datetime import datetime, timedelta, timezone
from backtest_engine import (
    StratParams,
    simulate_trade,
    run_backtest,
    parameter_grid,
    _default_settlement_yes_won,
    _valid_quote,
)
from fees import buy_cash_out, sell_cash_in


def _recorded_depth(*minutes):
    return {m: {"yes_vol": 100, "no_vol": 100} for m in minutes}


def _make_market(ticker="KXBTC15M-TEST", close_minutes=10, yes_won=True,
                 mid_cents=50, last_price=None):
    """Build a minimal market dict for testing.

    Uses timedelta (not minute arithmetic) so the close time is always in the
    future and never wraps past the hour.
    """
    close = datetime.now(timezone.utc) + timedelta(minutes=close_minutes)
    open_ = close - timedelta(minutes=15)  # full 15-min window, minutes_in == 15
    exp_val = 1.0 if yes_won else 0.0
    market = {
        "ticker": ticker,
        "close_time": close.isoformat(),
        "open_time": open_.isoformat(),
        "expiration_value": exp_val,
        "floor_strike": 1.0,
    }
    # Always set bid/ask — needed for mid_proxy calculation in simulate_trade
    market["yes_bid_dollars"] = str(mid_cents / 100.0)
    market["yes_ask_dollars"] = str((mid_cents + 2) / 100.0)
    market["no_bid_dollars"] = str((100 - mid_cents - 2) / 100.0)
    market["no_ask_dollars"] = str((100 - mid_cents) / 100.0)
    if last_price is not None:
        market["last_price_dollars"] = last_price / 100.0
    market["minute_quotes"] = {
        14: (mid_cents, mid_cents + 2),
        15: (mid_cents - 1, mid_cents),
    }
    market["minute_depth"] = _recorded_depth(14, 15)
    return market


class TestSimulateTrade:
    """Tests for simulate_trade — the core per-market simulation."""

    def test_yes_win_in_band(self):
        """YES in favorite band, YES wins → profitable trade."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert result["won"] is True
        assert result["pnl"] > 0
        assert result["direction"] == "YES"

    def test_yes_loss_in_band(self):
        """YES in favorite band, YES loses → losing trade."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=False, last_price=85)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert result["won"] is False
        assert result["pnl"] < 0

    def test_outside_band_no_signal(self):
        """Price outside entry band → no signal."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=50, yes_won=True, last_price=50)
        result = simulate_trade(market, params, balance=10.0)
        assert result is None

    def test_insufficient_balance_no_signal(self):
        """Balance too low for even 1 contract → no signal."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                             MAX_TRADE_DOLLARS=100.0, PER_TRADE_PCT=0.01)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        result = simulate_trade(market, params, balance=0.01)
        assert result is None

    def test_insufficient_valid_times_no_signal(self):
        """Missing close/open times → no signal."""
        params = StratParams(STRATEGY_MODE="early_maker")
        market = {"ticker": "TEST", "close_time": "", "open_time": ""}
        result = simulate_trade(market, params, balance=10.0)
        assert result is None


class TestRunBacktest:
    """Tests for run_backtest — full sweep for one parameter set."""

    def test_chronological_order(self):
        """Markets are processed in chronological order (sorted by close_time)."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                             PER_TRADE_PCT=0.20, MAX_TRADE_DOLLARS=10.0)
        markets = []
        for i in range(5):
            open_t = f"2026-01-01T10:{i:02d}:00Z"
            close_t = f"2026-01-01T10:{i+15:02d}:00Z"
            market = {
                "ticker": f"TEST{i}",
                "close_time": close_t,
                "open_time": open_t,
                "expiration_value": 1.0,
                "floor_strike": 1.0,
                "yes_bid_dollars": "0.83",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.17",
                "last_price_dollars": "0.85",
                "minute_quotes": {14: (83, 87), 15: (84, 85)},
                "minute_depth": _recorded_depth(14, 15),
            }
            markets.append(market)
        # Shuffle order — run_backtest should sort by close_time
        markets = list(reversed(markets))
        result = run_backtest(params, markets, starting_balance=100.0)
        assert result["n_trades"] == 5
        assert result["total_pnl"] > 0

    def test_no_trades_returns_zero(self):
        """No matching markets → zero result."""
        params = StratParams(ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=50, yes_won=True, last_price=50)
        result = run_backtest(params, [market], starting_balance=100.0)
        assert result["n_trades"] == 0
        assert result["total_pnl"] == 0.0
        assert result["ev"] == 0.0


class TestDefaultParameters:
    def test_default_parameters_allow_valid_in_band_trade(self):
        m = _make_market(mid_cents=85, yes_won=True)
        result = run_backtest(StratParams(), [m])
        assert result["n_trades"] == 1


class TestDefaultSettlement:
    """Tests for _default_settlement_yes_won."""

    def test_yes_wins_when_exp_ge_strike(self):
        assert _default_settlement_yes_won({"expiration_value": 1.0, "floor_strike": 1.0}) is True

    def test_yes_loses_when_exp_below_strike(self):
        assert _default_settlement_yes_won({"expiration_value": 0.0, "floor_strike": 1.0}) is False

    def test_returns_none_on_missing_values(self):
        assert _default_settlement_yes_won({"expiration_value": None, "floor_strike": 1.0}) is None
        assert _default_settlement_yes_won({"expiration_value": 1.0, "floor_strike": None}) is None

    @pytest.mark.parametrize("field", ["expiration_value", "floor_strike"])
    @pytest.mark.parametrize("value", [float("nan"), float("inf")])
    def test_non_finite_settlement_inputs_return_none(self, field, value):
        market = {"expiration_value": 1.0, "floor_strike": 1.0, field: value}
        assert _default_settlement_yes_won(market) is None


class TestMinuteQuotes:
    """Real per-minute book: the entry must use the quote at the window start."""

    def _market(self, quotes, result="yes"):
        close = datetime.now(timezone.utc) + timedelta(minutes=15)
        return {
            "ticker": "KXBTC15M-MQ",
            "open_time": (close - timedelta(minutes=15)).isoformat(),
            "close_time": close.isoformat(),
            "minute_quotes": quotes,
            "minute_depth": _recorded_depth(*quotes),
            "result": result,
        }

    def test_enters_at_quote_for_window_start(self):
        # minute 6 is 30c, minute 12 is 90c — window start 6 must pick 30c
        m = self._market({1: (20, 21), 6: (30, 31), 7: (29, 30), 12: (90, 91)})
        r = simulate_trade(
            m, StratParams(STRATEGY_MODE="early_maker", ENTRY_WINDOW_START_MIN=6.0,
                           ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55),
            balance=100.0, settlement_yes_won=lambda mk: mk["result"] == "yes",
        )
        assert r is not None
        assert r["entry_price"] == 30

    def test_window_change_changes_entry_price(self):
        m = self._market({1: (20, 21), 6: (30, 31), 7: (29, 30),
                          12: (50, 51), 13: (49, 50)})
        settle = lambda mk: mk["result"] == "yes"
        early = simulate_trade(m, StratParams(STRATEGY_MODE="early_maker", ENTRY_WINDOW_START_MIN=6.0,
                                              ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55),
                               balance=100.0, settlement_yes_won=settle)
        late = simulate_trade(m, StratParams(STRATEGY_MODE="early_maker", ENTRY_WINDOW_START_MIN=12.0,
                                             ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55),
                              balance=100.0, settlement_yes_won=settle)
        assert early["entry_price"] == 30
        assert late["entry_price"] == 50

    def test_settles_on_result(self):
        m = self._market({6: (30, 31), 7: (29, 30)}, result="no")
        r = simulate_trade(
            m, StratParams(ENTRY_WINDOW_START_MIN=6.0, ENTRY_BAND_MIN=15, ENTRY_BAND_MAX=55),
            balance=100.0, settlement_yes_won=lambda mk: mk["result"] == "yes",
        )
        assert r["won"] is False


class TestEntryEvidence:
    @staticmethod
    def _market(quotes):
        close = datetime.now(timezone.utc) + timedelta(minutes=15)
        return {
            "ticker": "KXBTC15M-EVIDENCE",
            "open_time": (close - timedelta(minutes=15)).isoformat(),
            "close_time": close.isoformat(),
            "minute_quotes": quotes,
            "result": "yes",
        }

    @staticmethod
    def _params(mode, start, end, band_min=95):
        return StratParams(
            STRATEGY_MODE=mode, ENTRY_WINDOW_START_MIN=start,
            ENTRY_WINDOW_END_MIN=end, ENTRY_BAND_MIN=band_min,
            ENTRY_BAND_MAX=99,
        )

    @pytest.mark.parametrize("mode", ["early_maker", "final_taker", "momentum_maker"])
    def test_only_early_quotes_mean_no_entry(self, mode):
        m = self._market({1: (80, 82), 2: (95, 97)})
        params = self._params(mode, start=6.0, end=11.0)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    @pytest.mark.parametrize("mode", ["early_maker", "final_taker", "momentum_maker"])
    def test_only_late_quotes_mean_no_entry(self, mode):
        m = self._market({12: (95, 97), 13: (95, 95)})
        params = self._params(mode, start=6.0, end=11.0)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    def test_yes_maker_last_quote_has_no_fill_evidence(self):
        m = self._market({5: (80, 82), 6: (95, 97)})
        params = self._params("momentum_maker", start=6.0, end=11.0)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    def test_no_maker_last_quote_has_no_fill_evidence(self):
        m = self._market({5: (20, 22), 6: (9, 11)})
        params = self._params("momentum_maker", start=6.0, end=11.0, band_min=85)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    def test_early_maker_last_quote_has_no_fill_evidence(self):
        m = self._market({6: (30, 31)})
        params = self._params("early_maker", start=6.0, end=11.0, band_min=15)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    @pytest.mark.parametrize("mode", ["early_maker", "momentum_maker"])
    @pytest.mark.parametrize("later_quote", [
        (0, 0), (29, 29), (31, 29), (True, 1),
        (1, 101), (95, float("inf")),
    ])
    def test_invalid_later_quote_is_not_fill_evidence(self, mode, later_quote):
        m = self._market({5: (25, 27), 6: (30, 31), 7: later_quote})
        params = self._params(mode, start=6.0, end=11.0, band_min=15)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    @pytest.mark.parametrize("mode", ["early_maker", "momentum_maker"])
    def test_post_expiry_crossing_is_not_fill_evidence(self, mode):
        m = self._market({5: (25, 27), 6: (30, 31), 16: (29, 30)})
        params = self._params(mode, start=6.0, end=11.0, band_min=15)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    @pytest.mark.parametrize("quote", [
        (True, 97),
        (95, float("inf")),
        (101, 102),
        (-1, 97),
        (95, float("nan")),
    ])
    def test_non_finite_or_out_of_range_entry_quote_means_no_trade(self, quote):
        m = _make_market(mid_cents=95, yes_won=True)
        m["minute_quotes"] = {14: quote}
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None

    @pytest.mark.parametrize("mode", ["early_maker", "final_taker", "momentum_maker"])
    def test_entry_after_market_lifetime_means_no_trade(self, mode):
        m = self._market({5: (25, 27), 6: (30, 31), 11: (95, 97), 12: (94, 95)})
        close = datetime.fromisoformat(m["close_time"])
        m["open_time"] = (close - timedelta(minutes=10)).isoformat()
        params = self._params(mode, start=11.0, end=12.0)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    def test_momentum_history_discards_invalid_quote_points(self):
        m = self._market({5: (0, 0), 6: (30, 31), 7: (29, 30)})
        params = self._params("momentum_maker", start=6.0, end=11.0, band_min=15)
        assert simulate_trade(
            m, params, balance=100.0,
            settlement_yes_won=lambda mk: mk["result"] == "yes",
        ) is None

    @pytest.mark.parametrize("quote,expected", [
        ((0.5, 1), False),
        ((99, 100), False),
        ((1, 2), True),
        ((98, 99), True),
    ])
    def test_exact_venue_quote_boundaries(self, quote, expected):
        assert _valid_quote(quote) is expected

    def test_reversed_percentage_caps_use_the_smaller_cap(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m["yes_ask_dollars"] = "0.9700"
        params = StratParams(
            STRATEGY_MODE="final_taker", PER_TRADE_PCT=0.10,
            BALANCE_PCT_PER_TRADE=0.05, MAX_TRADE_DOLLARS=100.0,
        )
        r = simulate_trade(m, params, balance=100.0)
        assert r["dollar_risk"] == pytest.approx(5.0)


class TestFinalTakerEvidence:
    def test_no_favourite_without_minute_quotes_means_no_trade(self):
        m = _make_market(mid_cents=3, yes_won=False)
        m["yes_ask_dollars"] = "0.0300"
        m["yes_bid_dollars"] = "0.0100"
        m["no_ask_dollars"] = "0.9700"
        m["no_bid_dollars"] = "0.9500"
        m.pop("minute_quotes", None)
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None

    def test_minute_quotes_do_not_use_top_level_for_missing_entry(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m["yes_ask_dollars"] = "0.9700"
        m["minute_quotes"] = {14: (None, None)}
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None
    def test_high_yes_ask_without_minute_quotes_means_no_trade(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m["yes_ask_dollars"] = "0.9700"
        m.pop("minute_quotes", None)
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None

    def test_missing_opposite_ask_without_minute_quotes_means_no_trade(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m["yes_ask_dollars"] = "0.9900"
        m["yes_bid_dollars"] = ""
        m["no_bid_dollars"] = ""
        m["no_ask_dollars"] = ""
        m.pop("minute_quotes", None)
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None

    def test_taker_without_synchronized_depth_means_no_trade(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m.pop("minute_depth")
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
        )
        assert simulate_trade(m, params, balance=100.0) is None

    def test_taker_partial_depth_limits_contracts_fees_and_pnl(self):
        m = _make_market(mid_cents=95, yes_won=True)
        m["minute_depth"] = {14: {"yes_vol": 100, "no_vol": 2}}
        params = StratParams(
            STRATEGY_MODE="final_taker", ENTRY_BAND_MIN=95, ENTRY_BAND_MAX=99,
            PER_TRADE_PCT=1.0, BALANCE_PCT_PER_TRADE=1.0,
            MAX_TRADE_DOLLARS=100.0,
        )
        r = simulate_trade(m, params, balance=100.0)
        expected_cost = buy_cash_out(2, 0.97, taker=True)
        expected_revenue = sell_cash_in(2, 1.0, taker=False)
        assert r["contracts"] == r["fill_count"] == 2
        assert r["entry_price"] == r["fill_price_cents"] == 97
        assert r["dollar_risk"] == pytest.approx(1.94)
        assert r["buy_cost"] == pytest.approx(expected_cost)
        assert r["sell_revenue"] == pytest.approx(expected_revenue)
        assert r["pnl"] == pytest.approx(expected_revenue - expected_cost)

    def test_maker_partial_depth_limits_contracts_and_pnl(self):
        m = _make_market(mid_cents=85, yes_won=True)
        m["minute_depth"] = {15: {"yes_vol": 100, "no_vol": 0.5}}
        params = StratParams(
            STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
        )
        r = simulate_trade(m, params, balance=10.0)
        expected_cost = buy_cash_out(0.5, 0.86, taker=False)
        expected_revenue = sell_cash_in(0.5, 1.0, taker=False)
        assert r["contracts"] == r["fill_count"] == 0.5
        assert r["entry_price"] == r["fill_price_cents"] == 86
        assert r["buy_cost"] == pytest.approx(expected_cost)
        assert r["sell_revenue"] == pytest.approx(expected_revenue)
        assert r["pnl"] == pytest.approx(expected_revenue - expected_cost)

    def test_maker_without_depth_at_trade_through_means_no_trade(self):
        m = _make_market(mid_cents=85, yes_won=True)
        m.pop("minute_depth")
        params = StratParams(
            STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
        )
        assert simulate_trade(m, params, balance=10.0) is None


class TestParameterGrid:
    """Tests for parameter_grid — combination generation."""

    def test_quick_grid_is_smaller(self):
        quick = list(parameter_grid(quick=True))
        full = list(parameter_grid(quick=False))
        assert len(quick) < len(full)
        assert len(quick) > 0

    def test_grid_contains_expected_keys(self):
        combo = next(iter(parameter_grid(quick=True)))
        # Only knobs simulate_trade reads. Sweeping unread knobs made every
        # value score identically and produced bogus "optimal parameters".
        expected_keys = {
            "STRATEGY_MODE",
            "ENTRY_WINDOW_START_MIN", "ENTRY_WINDOW_END_MIN",
            "ENTRY_BAND_MIN", "ENTRY_BAND_MAX",
            "AGGRESSIVE_FILL", "EXIT_STOP_LOSS_CENTS", "PER_TRADE_PCT",
            "MAX_TRADE_DOLLARS", "BALANCE_PCT_PER_TRADE",
        }
        assert set(combo.keys()) == expected_keys


class TestProfitFactorAndMetrics:
    """Tests for the new metrics added to run_backtest: profit_factor, avg_win, avg_loss, sharpe."""

    def test_profit_factor_profitable_trades(self):
        """profit_factor is positive when there are winning trades."""
        # Create results with all positive PnL
        from backtest_engine import run_backtest, StratParams
        from datetime import datetime, timezone, timedelta

        markets = []
        for i in range(3):
            close = datetime.now(timezone.utc) + timedelta(minutes=(3-i)*15)
            open_ = close - timedelta(minutes=15)
            market = {
                "ticker": f"TEST{i}",
                "close_time": close.isoformat(),
                "open_time": open_.isoformat(),
                "expiration_value": 1.0,
                "floor_strike": 1.0,
                "yes_bid_dollars": "0.83",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.17",
                "last_price_dollars": "0.85",
                "minute_quotes": {14: (83, 87), 15: (84, 85)},
                "minute_depth": _recorded_depth(14, 15),
            }
            markets.append(market)

        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                              PER_TRADE_PCT=0.20, MAX_TRADE_DOLLARS=10.0)
        result = run_backtest(params, markets, starting_balance=100.0)
        assert result["profit_factor"] > 1.0
        assert result["avg_win"] > 0
        assert result["avg_loss"] == 0.0  # no losing trades
        assert result["n_trades"] == 3

    def test_profit_factor_lossmaking_trades(self):
        """profit_factor is low/zero when there are losing trades."""
        from backtest_engine import run_backtest, StratParams

        markets = []
        for i in range(3):
            close = datetime.now(timezone.utc) + timedelta(minutes=(3-i)*15)
            open_ = close - timedelta(minutes=15)
            market = {
                "ticker": f"TEST{i}",
                "close_time": close.isoformat(),
                "open_time": open_.isoformat(),
                "expiration_value": 0.0,  # YES loses
                "floor_strike": 1.0,
                "yes_bid_dollars": "0.83",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.17",
                "last_price_dollars": "0.85",
                "minute_quotes": {14: (83, 87), 15: (84, 85)},
                "minute_depth": _recorded_depth(14, 15),
            }
            markets.append(market)

        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                              PER_TRADE_PCT=0.20, MAX_TRADE_DOLLARS=10.0)
        result = run_backtest(params, markets, starting_balance=100.0)
        assert result["profit_factor"] < 1.0
        assert result["avg_win"] == 0.0  # no winning trades
        assert result["avg_loss"] < 0  # have losing trades
        assert result["n_trades"] == 3

    def test_sharpe_single_trade(self):
        """sharpe is 0 with a single trade (can't compute std)."""
        from backtest_engine import run_backtest, StratParams
        from datetime import datetime, timezone, timedelta

        markets = []
        close = datetime.now(timezone.utc) + timedelta(minutes=10)
        open_ = close - timedelta(minutes=15)
        market = {
            "ticker": "TEST",
            "close_time": close.isoformat(),
            "open_time": open_.isoformat(),
            "expiration_value": 1.0,
            "floor_strike": 1.0,
            "yes_bid_dollars": "0.83",
            "yes_ask_dollars": "0.87",
            "no_bid_dollars": "0.13",
            "no_ask_dollars": "0.17",
            "last_price_dollars": "0.85",
        }
        markets.append(market)

        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                              PER_TRADE_PCT=0.20, MAX_TRADE_DOLLARS=10.0)
        result = run_backtest(params, markets, starting_balance=100.0)
        assert result["sharpe"] == 0.0  # single trade, no stddev

    def test_sharpe_multiple_trades(self):
        """sharpe is non-zero with multiple trades having varying PnL."""
        from backtest_engine import run_backtest, StratParams
        from datetime import datetime, timezone, timedelta

        markets = []
        # Create 5 markets with varying outcomes: some win, some lose
        for i in range(5):
            close = datetime.now(timezone.utc) + timedelta(minutes=(5-i)*15)
            open_ = close - timedelta(minutes=15)
            # Alternate winning and losing markets by setting expiration_value
            won = i % 2 == 0  # 0,2,4 win; 1,3 lose
            exp_val = 1.0 if won else 0.0
            market = {
                "ticker": f"TEST{i}",
                "close_time": close.isoformat(),
                "open_time": open_.isoformat(),
                "expiration_value": exp_val,
                "floor_strike": 1.0,
                "yes_bid_dollars": "0.83",
                "yes_ask_dollars": "0.87",
                "no_bid_dollars": "0.13",
                "no_ask_dollars": "0.17",
                "last_price_dollars": "0.85",
                "minute_quotes": {14: (83, 87), 15: (84, 85)},
                "minute_depth": _recorded_depth(14, 15),
            }
            markets.append(market)

        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93,
                              PER_TRADE_PCT=0.20, MAX_TRADE_DOLLARS=10.0)
        result = run_backtest(params, markets, starting_balance=100.0)
        # With mixed wins/losses, sharpe should be non-zero (some PnL variation)
        assert result["sharpe"] != 0.0
        assert result["n_trades"] == 5


class TestStopLoss:
    """The early stop must cap the loss instead of letting it settle at zero."""

    def _market(self, quotes, result):
        close = datetime.now(timezone.utc) + timedelta(minutes=15)
        return {
            "ticker": "KXBTC15M-STOP",
            "open_time": (close - timedelta(minutes=15)).isoformat(),
            "close_time": close.isoformat(),
            "minute_quotes": quotes,
            "minute_depth": _recorded_depth(*quotes),
            "result": result,
        }

    def _settle(self, mk):
        return mk["result"] == "yes"

    def _params(self, stop):
        return StratParams(STRATEGY_MODE="early_maker", ENTRY_WINDOW_START_MIN=6.0, ENTRY_BAND_MIN=15,
                           ENTRY_BAND_MAX=55, EXIT_STOP_LOSS_CENTS=stop,
                           MAX_TRADE_DOLLARS=1.0, BALANCE_PCT_PER_TRADE=1.0,
                           PER_TRADE_PCT=1.0)

    def test_without_stop_a_loser_settles_at_zero(self):
        # never dips below 22c, then settles NO -> full loss
        m = self._market({6: (30, 31), 7: (28, 29), 9: (40, 41)}, "no")
        r = simulate_trade(m, self._params(0), balance=100.0, settlement_yes_won=self._settle)
        assert r["won"] is False
        assert r["pnl"] < -0.2  # ~full stake lost

    def test_stop_exits_at_the_bid_and_caps_the_loss(self):
        # dips to 21c at minute 9 -> stopped at 21c instead of settling at 0
        m = self._market({6: (30, 31), 7: (25, 26), 9: (21, 22)}, "no")
        r = simulate_trade(m, self._params(8), balance=100.0, settlement_yes_won=self._settle)
        assert r["stopped"] is True
        # 3 contracts @30c in, out at 21c less the taker fee: a small loss, not the stake
        assert -0.31 < r["pnl"] < 0

    def test_stop_uses_only_quotes_after_entry(self):
        # minute 5 is already below the stop but we are not in the trade yet
        m = self._market({5: (10, 11), 6: (30, 31), 7: (29, 30), 8: (35, 36)}, "yes")
        r = simulate_trade(m, self._params(8), balance=100.0, settlement_yes_won=self._settle)
        assert r["stopped"] is False
        assert r["won"] is True

    def test_no_stop_uses_no_bid_derived_from_yes_ask(self):
        # NO enters at 90c with an 80c stop. At minute 7, YES 85/86 means
        # NO bid 14c; the YES bid of 85c must not be used as the NO exit.
        m = self._market({5: (12, 14), 6: (9, 11), 7: (85, 86),
                          8: (85, 86)}, "no")
        params = StratParams(
            STRATEGY_MODE="momentum_maker", ENTRY_WINDOW_START_MIN=6.0,
            ENTRY_BAND_MIN=85, ENTRY_BAND_MAX=99, EXIT_STOP_LOSS_CENTS=10,
            MAX_TRADE_DOLLARS=1.0, BALANCE_PCT_PER_TRADE=1.0,
            PER_TRADE_PCT=1.0,
        )
        r = simulate_trade(m, params, balance=100.0, settlement_yes_won=self._settle)
        assert r["direction"] == "NO"
        assert r["entry_price"] == 90
        assert r["stopped"] is True
        assert r["sell_revenue"] == 0.15
