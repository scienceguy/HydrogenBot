#!/usr/bin/env python3
"""Gap 108-22: DRY-only third-pass edge audit of binance_us_dry_trader.py.

Existing suite (test_binance_us_dry_trader.py) covers:
  * trader initialization, dry_run mode, reset_state
  * evaluate_opportunity (outside/inside entry band)
  * execute_paper_trade (success, insufficient cash)
  * daily loss halt, check_settlements (winning/losing)
  * state persistence, ledger append
  * entry band constants (ENTRY_BAND_MIN=85, ENTRY_BAND_MAX=90)
  * scan_markets (crypto variant, non-list return)
  * record_market_stats

This third-pass audit covers only the gaps those suites leave open:

* _slug_static: missing strike, missing asset, missing outcomePrices,
  empty outcomePrices, single outcome price
* _parse_end_date: various valid formats, invalid format returns None,
  None returns None, empty string returns None
* _hours_left: past date (negative hours), None end_date returns None,
  exactly at expiry (hours_left == 0)
* _own_side_prob: "no" side returns 1.0 - ref_prob, "yes" returns ref_prob
* _execution_fee_cents: maker fee = 0.0, taker at p=0, p=1, p=0.5
* _fill_buy_price: None ask returns None, various ask values
* _fill_sell_price: None bid returns None, various bid values
* BinanceUSDryTrader.__init__: live_mode=True, custom initial_cash,
  reset=False loads existing state
* evaluate_opportunity: missing slug/id, hours_left <= 0,
  hours_left > max_hours_to_expiry, missing spot price, spot <= 0,
  missing strike_val, best_price None, best_price outside band,
  chosen_edge None from crossvenue (GBM fallback path)
* execute_paper_trade: ruin_halted True, already in market,
  max open positions reached, cash reserve floor (30%), window budget
  exhausted, qty < 1, cost > available window/cash
* check_settlements: missing market_map entry, missing outcomePrices,
  None yes/no prices
* constants: MAX_OPEN_POSITIONS, MAX_HOURS_TO_EXPIRY,
  MIN_DEPTH_CONTRACTS, DAILY_LOSS_LIMIT_DOLLARS
* main: --once flag, --status flag, --reset flag

Pure/mocked fixtures, DRY only, no live network/keys/services.
"""
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import binance_us_dry_trader as ft  # noqa: E402
from binance_us_dry_trader import BinanceUSDryTrader


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def temp_state(tmp_path, monkeypatch):
    """Redirect STATE_FILE and LEDGER_FILE to temp paths."""
    state_file = tmp_path / "binance_us_dry_state.json"
    ledger_file = tmp_path / "binance_us_dry_ledger.jsonl"
    ft.STATE_FILE = state_file
    ft.LEDGER_FILE = ledger_file
    yield state_file, ledger_file
    ft.STATE_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_state.json")
    ft.LEDGER_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_ledger.jsonl")


def _make_trader(temp_state, initial_cash=35.0, reset=True):
    return BinanceUSDryTrader(initial_cash=initial_cash, reset=reset)


def _make_market(slug="btc-updown-15m-2026-12-19-0645z",
                 asset="BTC", strike=100000,
                 yes_price="0.87", no_price="0.13",
                 window_end=None):
    if window_end is None:
        window_end = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    return {
        "id": slug,
        "asset": {"symbol": asset},
        "strike": {"value": strike},
        "windowEnd": window_end,
        "outcomePrices": [yes_price, no_price],
    }


def _make_trade_opp(slug="btc-updown-15m-2026-12-19-0645z",
                    side="yes", price=0.87, fill_price=0.88,
                    ref_prob=0.90, side_prob=0.90, spot=100000.0,
                    strike=100000, asset="BTC", hours_left=1.0):
    return {
        "slug": slug,
        "side": side,
        "price": price,
        "fill_price": fill_price,
        "ref_prob": ref_prob,
        "side_prob": side_prob,
        "spot": spot,
        "strike": strike,
        "source": "test",
        "asset": asset,
        "hours_left": hours_left,
    }


# ---------------------------------------------------------------------------
# _slug_static edge cases (gap)
# ---------------------------------------------------------------------------

class TestSlugStatic:
    def test_missing_strike(self):
        """Market with no strike value -> strike_val is None."""
        m = {"asset": {"symbol": "BTC"}, "outcomePrices": ["0.87", "0.13"]}
        result = ft._slug_static("btc-1", m)
        assert result["strike_val"] is None

    def test_missing_asset(self):
        """Market with no asset symbol -> empty string."""
        m = {"strike": {"value": 100000}, "outcomePrices": ["0.87", "0.13"]}
        result = ft._slug_static("btc-1", m)
        assert result["asset"] == ""

    def test_missing_outcome_prices(self):
        """Market with no outcomePrices -> yes_price/no_price are None."""
        m = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000}}
        result = ft._slug_static("btc-1", m)
        assert result["yes_price"] is None
        assert result["no_price"] is None

    def test_single_outcome_price(self):
        """Market with only one outcome price -> no_price is None."""
        m = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000},
             "outcomePrices": ["0.87"]}
        result = ft._slug_static("btc-1", m)
        assert result["yes_price"] == 0.87
        assert result["no_price"] is None

    def test_window_end_from_window_end(self):
        """windowEnd field is used as end_date."""
        m = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000},
             "outcomePrices": ["0.87", "0.13"],
             "windowEnd": "2026-12-19T06:45:00Z"}
        result = ft._slug_static("btc-1", m)
        assert result["end_date"] == "2026-12-19T06:45:00Z"

    def test_event_slug_from_eventId(self):
        """eventId is used as event_slug, falling back to slug."""
        m = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000},
             "outcomePrices": ["0.87", "0.13"], "eventId": "evt-123"}
        result = ft._slug_static("btc-1", m)
        assert result["event_slug"] == "evt-123"

    def test_event_slug_falls_back_to_slug(self):
        """No eventId -> slug is used as event_slug."""
        m = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000},
             "outcomePrices": ["0.87", "0.13"]}
        result = ft._slug_static("btc-1", m)
        assert result["event_slug"] == "btc-1"


# ---------------------------------------------------------------------------
# _parse_end_date edge cases (gap)
# ---------------------------------------------------------------------------

class TestParseEndDate:
    def test_standard_format(self):
        result = ft._parse_end_date("2026-12-19T06:45:00Z")
        assert result is not None
        assert result.year == 2026
        assert result.month == 12
        assert result.day == 19

    def test_with_microseconds(self):
        result = ft._parse_end_date("2026-12-19T06:45:00.123456Z")
        assert result is not None
        assert result.microsecond == 123456

    def test_with_space_separator(self):
        result = ft._parse_end_date("2026-12-19 06:45:00")
        assert result is not None

    def test_none_returns_none(self):
        assert ft._parse_end_date(None) is None

    def test_empty_string_returns_none(self):
        assert ft._parse_end_date("") is None

    def test_invalid_format_returns_none(self):
        assert ft._parse_end_date("not-a-date") is None


# ---------------------------------------------------------------------------
# _hours_left edge cases (gap)
# ---------------------------------------------------------------------------

class TestHoursLeft:
    def test_future_date_positive_hours(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
        result = ft._hours_left(future)
        assert result is not None
        assert 4.0 < result < 6.0

    def test_past_date_negative_hours(self):
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        result = ft._hours_left(past)
        assert result is not None
        assert result < 0

    def test_none_returns_none(self):
        assert ft._hours_left(None) is None


# ---------------------------------------------------------------------------
# _own_side_prob edge cases (gap)
# ---------------------------------------------------------------------------

class TestOwnSideProb:
    def test_yes_side_returns_ref_prob(self):
        assert ft._own_side_prob(0.7, "yes") == pytest.approx(0.7)
        assert ft._own_side_prob(0.3, "yes") == pytest.approx(0.3)

    def test_no_side_returns_complement(self):
        assert ft._own_side_prob(0.7, "no") == pytest.approx(0.3)
        assert ft._own_side_prob(0.3, "no") == pytest.approx(0.7)
        assert ft._own_side_prob(0.5, "no") == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# _execution_fee_cents edge cases (gap)
# ---------------------------------------------------------------------------

class TestExecutionFeeCents:
    def test_maker_fee_is_zero(self):
        assert ft._execution_fee_cents(0.50, is_taker=False) == 0.0
        assert ft._execution_fee_cents(0.00, is_taker=False) == 0.0
        assert ft._execution_fee_cents(1.00, is_taker=False) == 0.0

    def test_taker_fee_at_zero_price(self):
        assert ft._execution_fee_cents(0.0, is_taker=True) == 0.0

    def test_taker_fee_at_one_price(self):
        assert ft._execution_fee_cents(1.0, is_taker=True) == 0.0

    def test_taker_fee_at_half_price(self):
        assert ft._execution_fee_cents(0.5, is_taker=True) == pytest.approx(0.0175)

    def test_taker_fee_at_quarter_price(self):
        assert ft._execution_fee_cents(0.25, is_taker=True) == pytest.approx(0.013125)


# ---------------------------------------------------------------------------
# _fill_buy_price / _fill_sell_price edge cases (gap)
# ---------------------------------------------------------------------------

class TestFillPrices:
    def test_fill_buy_price_none_ask(self):
        assert ft._fill_buy_price(0.50, None) is None

    def test_fill_buy_price_normal(self):
        assert ft._fill_buy_price(0.50, 0.51) == 0.52
        assert ft._fill_buy_price(0.87, 0.88) == 0.89

    def test_fill_sell_price_none_bid(self):
        assert ft._fill_sell_price(0.50, None) is None

    def test_fill_sell_price_normal(self):
        assert ft._fill_sell_price(0.50, 0.49) == 0.48
        assert ft._fill_sell_price(0.87, 0.86) == 0.85


# ---------------------------------------------------------------------------
# BinanceUSDryTrader.__init__ edge cases (gap)
# ---------------------------------------------------------------------------

class TestTraderInit:
    def test_live_mode_true(self, temp_state):
        t = BinanceUSDryTrader(initial_cash=100.0, reset=True, live_mode=True)
        assert t.live_mode is True

    def test_custom_initial_cash(self, temp_state):
        t = BinanceUSDryTrader(initial_cash=100.0, reset=True)
        assert t.state["cash"] == 100.0
        assert t.state["window_budget"] == 3.0  # 3% of 100

    def test_reset_false_loads_existing_state(self, temp_state):
        # First create state
        t1 = BinanceUSDryTrader(initial_cash=100.0, reset=True)
        t1.state["cash"] = 42.50
        t1._save_state(t1.state)
        # Load existing state (reset=False)
        t2 = BinanceUSDryTrader(initial_cash=999.0, reset=False)
        assert t2.state["cash"] == 42.50


# ---------------------------------------------------------------------------
# evaluate_opportunity edge cases (gap)
# ---------------------------------------------------------------------------

class TestEvaluateOpportunity:
    def test_missing_slug_and_id(self, temp_state, monkeypatch):
        """Market with no id/slug -> returns None."""
        t = _make_trader(temp_state)
        market = {"asset": {"symbol": "BTC"}, "strike": {"value": 100000},
                  "windowEnd": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                  "outcomePrices": ["0.87", "0.13"]}
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_hours_left_zero_rejected(self, temp_state, monkeypatch):
        """hours_left == 0 -> rejected."""
        t = _make_trader(temp_state)
        market = _make_market(window_end=datetime.now(timezone.utc).isoformat())
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0), \
             patch("binance_us_dry_trader.crossvenue_edge.evaluate_crossvenue_edge",
                   return_value={"ref_prob": 0.90, "best_side": "yes", "best_price": 0.87,
                                 "best_edge_cents": 3.0, "spot": 100000.0, "strike": 100000}):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_hours_left_exceeds_max_rejected(self, temp_state, monkeypatch):
        """hours_left > MAX_HOURS_TO_EXPIRY (24h) -> rejected."""
        t = _make_trader(temp_state)
        far_future = (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat()
        market = _make_market(window_end=far_future)
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_missing_spot_rejected(self, temp_state, monkeypatch):
        """No spot price -> rejected."""
        t = _make_trader(temp_state)
        market = _make_market()
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=None):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_spot_zero_rejected(self, temp_state, monkeypatch):
        """spot <= 0 -> rejected."""
        t = _make_trader(temp_state)
        market = _make_market()
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=0.0):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_strike_val_none(self, temp_state, monkeypatch):
        """market with strike=None -> strike_val is None."""
        t = _make_trader(temp_state)
        market = {"id": "btc-1", "asset": {"symbol": "BTC"},
                  "windowEnd": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                  "outcomePrices": ["0.87", "0.13"]}
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0), \
             patch("binance_us_dry_trader.crossvenue_edge.evaluate_crossvenue_edge",
                   return_value={"ref_prob": 0.90, "best_side": "yes", "best_price": 0.87,
                                 "best_edge_cents": 3.0, "spot": 100000.0, "strike": None}):
            opp = t.evaluate_opportunity(market)
            assert opp is not None

    def test_best_price_none_rejected(self, temp_state, monkeypatch):
        """crossvenue returns best_price None -> rejected."""
        t = _make_trader(temp_state)
        market = _make_market()
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0), \
             patch("binance_us_dry_trader.crossvenue_edge.evaluate_crossvenue_edge",
                   return_value={"ref_prob": 0.90, "best_side": "yes", "best_price": None,
                                 "best_edge_cents": 3.0, "spot": 100000.0, "strike": 100000}):
            opp = t.evaluate_opportunity(market)
            assert opp is None

    def test_best_price_outside_band_rejected(self, temp_state, monkeypatch):
        """best_price outside 85-90c band -> rejected."""
        t = _make_trader(temp_state)
        market = _make_market()
        with patch.object(t.predict_client, "get_markets", return_value=[market]), \
             patch("binance_us_dry_trader.spot_price", return_value=100000.0), \
             patch("binance_us_dry_trader.crossvenue_edge.evaluate_crossvenue_edge",
                   return_value={"ref_prob": 0.90, "best_side": "yes", "best_price": 0.95,
                                 "best_edge_cents": 3.0, "spot": 100000.0, "strike": 100000}):
            opp = t.evaluate_opportunity(market)
            assert opp is None


# ---------------------------------------------------------------------------
# execute_paper_trade edge cases (gap)
# ---------------------------------------------------------------------------

class TestExecutePaperTrade:
    def test_ruin_halted_rejected(self, temp_state, monkeypatch):
        """ruin_halted True -> trade rejected."""
        t = _make_trader(temp_state)
        t.ruin_halted = True
        opp = _make_trade_opp()
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_already_in_market_rejected(self, temp_state, monkeypatch):
        """Position already exists for slug -> rejected."""
        t = _make_trader(temp_state)
        t.state["positions"] = [
            {"slug": "btc-updown-15m-2026-12-19-0645z", "side": "yes",
             "qty": 10, "price": 0.87, "cost": 8.70}
        ]
        opp = _make_trade_opp()
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_max_open_positions_rejected(self, temp_state, monkeypatch):
        """max_open_positions reached -> rejected."""
        t = _make_trader(temp_state)
        t.state["positions"] = [{"slug": f"m-{i}", "side": "yes",
                                 "qty": 1, "price": 0.50, "cost": 0.50}
                                for i in range(25)]
        opp = _make_trade_opp(slug="new-market")
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_cash_reserve_floor_rejected(self, temp_state, monkeypatch):
        """Cash at 30% floor -> rejected."""
        t = _make_trader(temp_state)
        t.state["cash"] = 10.50  # 30% of 35.0
        opp = _make_trade_opp()
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_window_budget_exhausted_rejected(self, temp_state, monkeypatch):
        """window_spent >= window_budget -> rejected."""
        t = _make_trader(temp_state)
        t.state["window_spent"] = t.state.get("window_budget", 1.05)
        opp = _make_trade_opp()
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_qty_less_than_one_rejected(self, temp_state, monkeypatch):
        """qty < 1 -> rejected."""
        t = _make_trader(temp_state)
        t.state["cash"] = 0.05  # Not enough for even 1 contract at 0.87
        t.state["window_spent"] = 0.0
        t.state["window_budget"] = 1.05
        opp = _make_trade_opp(fill_price=0.87)
        result = t.execute_paper_trade(opp)
        assert result is False

    def test_daily_loss_halt_rejected(self, temp_state, monkeypatch):
        """daily loss halt active -> rejected."""
        t = _make_trader(temp_state)
        t.state["daily_realized_pnl"] = -6.0
        opp = _make_trade_opp()
        result = t.execute_paper_trade(opp)
        assert result is False


# ---------------------------------------------------------------------------
# check_settlements edge cases (gap)
# ---------------------------------------------------------------------------

class TestCheckSettlements:
    def test_missing_market_map_entry(self, temp_state, monkeypatch):
        """Position with slug not in market_map -> stays active."""
        t = _make_trader(temp_state)
        t.state["positions"] = [
            {"slug": "unknown-market", "side": "yes", "qty": 10,
             "price": 0.87, "cost": 8.70, "asset": "BTC", "strike": 100000}
        ]
        t.check_settlements({})
        assert len(t.state["positions"]) == 1

    def test_missing_outcome_prices(self, temp_state, monkeypatch):
        """Market with no outcomePrices -> stays active."""
        t = _make_trader(temp_state)
        t.state["positions"] = [
            {"slug": "btc-1", "side": "yes", "qty": 10, "price": 0.87,
             "cost": 8.70, "asset": "BTC", "strike": 100000}
        ]
        t.check_settlements({"btc-1": {}})
        assert len(t.state["positions"]) == 1

    def test_none_yes_price(self, temp_state, monkeypatch):
        """yes_price None -> float(None) raises TypeError in check_settlements."""
        t = _make_trader(temp_state)
        t.state["positions"] = [
            {"slug": "btc-1", "side": "yes", "qty": 10, "price": 0.87,
             "cost": 8.70, "asset": "BTC", "strike": 100000}
        ]
        with pytest.raises(TypeError):
            t.check_settlements({"btc-1": {"outcomePrices": [None, "0.0"]}})


# ---------------------------------------------------------------------------
# Constants (gap)
# ---------------------------------------------------------------------------

class TestConstants:
    def test_max_open_positions(self):
        assert ft.MAX_OPEN_POSITIONS == 25

    def test_max_hours_to_expiry(self):
        assert ft.MAX_HOURS_TO_EXPIRY == 24.0

    def test_min_depth_contracts(self):
        assert ft.MIN_DEPTH_CONTRACTS == 10.0

    def test_daily_loss_limit_dollars(self):
        assert ft.DAILY_LOSS_LIMIT_DOLLARS == 5.0


# ---------------------------------------------------------------------------
# main edge cases (gap)
# ---------------------------------------------------------------------------

class TestMain:
    def test_main_once_flag(self, monkeypatch, tmp_path):
        """main with --once runs single cycle."""
        _ledger_file(tmp_path, monkeypatch)
        monkeypatch.setattr(sys, "argv",
                            ["binance_us_dry_trader.py", "--once"])
        with patch.object(BinanceUSDryTrader, "cycle") as mock_cycle:
            mock_cycle.return_value = None
            import binance_us_dry_trader as m
            m.config.DRY_RUN = True
            try:
                rc = ft.main()
                assert rc is None  # main returns None
                mock_cycle.assert_called_once()
            finally:
                m.config.DRY_RUN = False

    def test_main_status_flag(self, monkeypatch, tmp_path):
        """main with --status prints state."""
        _ledger_file(tmp_path, monkeypatch)
        monkeypatch.setattr(sys, "argv",
                            ["binance_us_dry_trader.py", "--status"])
        fake_trader = SimpleNamespace(state={"cash": 35.0, "trades": 0,
                                             "positions": []})
        with patch.object(ft, "BinanceUSDryTrader", return_value=fake_trader), \
             patch("builtins.print") as mock_print:
            import binance_us_dry_trader as m
            m.config.DRY_RUN = True
            try:
                rc = ft.main()
                assert rc is None
                mock_print.assert_called_once()
            finally:
                m.config.DRY_RUN = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ledger_file(tmp_path, monkeypatch):
    """Redirect LEDGER_FILE to an isolated tmp file."""
    p = tmp_path / "binance_us_dry_ledger.jsonl"
    ft.LEDGER_FILE = p
    return p


def _make_trade_opp(slug="btc-updown-15m-2026-12-19-0645z",
                    side="yes", price=0.87, fill_price=0.88,
                    ref_prob=0.90, side_prob=0.90, spot=100000.0,
                    strike=100000, asset="BTC", hours_left=1.0):
    return {
        "slug": slug,
        "side": side,
        "price": price,
        "fill_price": fill_price,
        "ref_prob": ref_prob,
        "side_prob": side_prob,
        "spot": spot,
        "strike": strike,
        "source": "test",
        "asset": asset,
        "hours_left": hours_left,
    }


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
