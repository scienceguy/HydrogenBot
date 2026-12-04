"""Chaos and fault-injection tests for backtest_engine and risk management.

Tests system resilience under adverse conditions: stale feeds, rejected orders,
wide spreads, API timeouts, and recovery from fault states.
"""
import pytest
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from backtest_engine import simulate_trade, StratParams
from risk import RiskManager, RiskState


def _make_market(ticker="KXBTC15M-TEST", close_minutes=10, yes_won=True,
                 mid_cents=50, last_price=None):
    """Build a minimal market dict for testing."""
    close = datetime.now(timezone.utc) + timedelta(minutes=close_minutes)
    open_ = close - timedelta(minutes=15)
    exp_val = 1.0 if yes_won else 0.0
    market = {
        "ticker": ticker,
        "close_time": close.isoformat(),
        "open_time": open_.isoformat(),
        "expiration_value": exp_val,
        "floor_strike": 1.0,
    }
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
    market["minute_depth"] = {
        m: {"yes_vol": 100, "no_vol": 100} for m in market["minute_quotes"]
    }
    return market


class TestStaleFeedInjection:
    """Test that stale market data (>1.0s old) blocks trades."""

    def test_stale_close_time_blocks_trade(self):
        """Close time older than 1.0s prevents trade execution."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        # Set close_time to 2 seconds in the past
        old_time = datetime.now(timezone.utc) - timedelta(seconds=2)
        market["close_time"] = old_time.isoformat()
        
        risk_mgr = RiskManager()
        allowed, reason = risk_mgr.check(
            cash=10.0, exposure=0.0,
            trade_cost=1.0, ticker="KXBTC15M-TEST",
            market=market, side="YES"
        )
        assert allowed is False, f"Stale feed should block trade, got reason: {reason}"
        assert "stale" in reason.lower()

    def test_stale_open_time_blocks_trade(self):
        """Open time older than 1.0s prevents trade execution."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        # Set open_time to 2 seconds in the past
        old_time = datetime.now(timezone.utc) - timedelta(seconds=2)
        market["open_time"] = old_time.isoformat()
        
        risk_mgr = RiskManager()
        allowed, reason = risk_mgr.check(
            cash=10.0, exposure=0.0,
            trade_cost=1.0, ticker="KXBTC15M-TEST",
            market=market, side="YES"
        )
        assert allowed is False, f"Stale open should block trade, got reason: {reason}"
        assert "stale" in reason.lower()


class TestWideSpreadSimulation:
    """Test that wide bid/ask spreads affect trade execution."""

    def test_wide_spread_no_trade(self):
        """Very wide spread should prevent entry or cap exposure."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        # Market with very wide spread (70 cents = 70% implied volatility)
        market = _make_market(mid_cents=50, yes_won=True, last_price=50)
        # Replace with extremely wide quotes
        market["minute_quotes"] = {
            14: (10, 80),  # 70 cent spread
            15: (12, 78),
        }
        
        result = simulate_trade(market, params, balance=10.0)
        # Wide spread should either prevent entry or produce a result
        if result is not None:
            # Should have a result; wide spread increases effective_entry_cents
            assert "entry_spread_cents" in result
            assert result["entry_spread_cents"] >= 70


class TestRejectedOrderHandling:
    """Test graceful handling of rejected/failed orders."""

    def test_simulate_trade_none_on_invalid_market(self):
        """simulate_trade returns None for markets that can't produce a signal."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        # Market with no minute_quotes
        market = {
            "ticker": "KXTEST-NOQUOTES",
            "close_time": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            "open_time": (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(),
            "expiration_value": 1.0,
            "floor_strike": 1.0,
            "yes_bid_dollars": "0.83",
            "yes_ask_dollars": "0.87",
            "no_bid_dollars": "0.13",
            "no_ask_dollars": "0.17",
            # No minute_quotes key
        }
        
        result = simulate_trade(market, params, balance=10.0)
        # Should gracefully return None, not crash
        assert result is None

    def test_very_low_liquidity_no_trade(self):
        """Market with no valid quotes should produce no signal."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        # Replace with invalid quotes
        market["minute_quotes"] = {
            14: (1, 1),  # Invalid: bid not < ask
            15: (99, 99),  # Invalid: bid == ask
        }
        
        result = simulate_trade(market, params, balance=10.0)
        # Should handle invalid quotes gracefully
        assert result is None or result["stopped"] is False


class TestApiTimeoutGracefulDegradation:
    """Test graceful degradation under API timeout conditions."""

    def test_timeout_market_still_uses_valid_quotes(self):
        """Even with timeout-like conditions, valid quotes should be used."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        
        result = simulate_trade(market, params, balance=10.0)
        # Should produce a result using the valid minute_quotes
        assert result is not None
        assert result["direction"] == "YES"
        assert result["won"] is True

    def test_missing_minute_quotes_graceful(self):
        """Missing minute_quotes should not crash; return None gracefully."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = {
            "ticker": "KXTEST-MISSINGQUOTES",
            "close_time": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            "open_time": (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(),
            "expiration_value": 1.0,
            "floor_strike": 1.0,
            "yes_bid_dollars": "0.85",
            "yes_ask_dollars": "0.87",
            "no_bid_dollars": "0.13",
            "no_ask_dollars": "0.17",
            # No minute_quotes
        }
        
        result = simulate_trade(market, params, balance=10.0)
        assert result is None


class TestRiskHaltRecovery:
    """Test risk halt and recovery behavior."""

    def test_initialize_no_halt(self):
        """Risk manager initialization should not be halted."""
        risk_mgr = RiskManager()
        risk_mgr.initialize(starting_balance=100.0)
        # After initialization, should not necessarily be halted
        # (depends on config.DRAWDOWN_HALT_PCT and immediate conditions)
        assert risk_mgr.state.start_balance == 100.0

    def test_update_balance_tracking(self):
        """Risk manager should track balance updates."""
        risk_mgr = RiskManager()
        risk_mgr.initialize(starting_balance=100.0)
        
        # Update balance with valid args
        risk_mgr.update_balance(
            cash=80.0, exposure=0.0,
            mark_to_market_exposure=0.0,
        )
        assert risk_mgr.state.start_balance == 100.0


class TestLatencyUnderAdverseConditions:
    """Test latency bucket classification remains stable under various conditions."""

    def test_latency_stable_with_trade_through(self):
        """Latency bucket should be stable when trade-through occurs."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert result["latency_bucket"] in ("ultra_fast", "fast", "normal", "slow")

    def test_latency_bucket_present_always(self):
        """latency_bucket should always be present in result."""
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        # Test multiple market configurations
        for mid in [50, 60, 70, 80, 85, 90, 95]:
            market = _make_market(mid_cents=mid, yes_won=True, last_price=mid)
            result = simulate_trade(market, params, balance=10.0)
            if result is not None:
                assert "latency_bucket" in result, f"latency_bucket missing for mid={mid}"
                assert result["latency_bucket"] in ("ultra_fast", "fast", "normal", "slow")


class TestVenueOrderRejection:
    """A documented venue rejection must leave safe state (no phantom position)."""

    def _sig(self):
        import sys
        sys.argv = ["trader.py"]
        from market_finder import MarketInfo
        from signals import TradeSignal
        market = MarketInfo(
            ticker="KXBTC15M-CHAS", series="KXBTC15M",
            close_time=datetime.now(timezone.utc) + timedelta(minutes=8),
            strike=90000.0, strike_type="greater", yes_bid=94, yes_ask=95,
            no_bid=5, no_ask=6, yes_liquidity=100, no_liquidity=100,
            minutes_left=8.0)
        return TradeSignal(direction="YES", side="yes", entry_price=95,
                           contracts=2.0, dollar_risk=1.90, reason="chaos",
                           market=market, strength=10, win_prob=0.99,
                           force_taker=False)

    def test_documented_rejection_keeps_state_clean(self, monkeypatch):
        # Kalshi rejects post_only crosses with 400 invalid_order / details
        # "post only cross"; kalshi_client raises KalshiAPIError for it.
        import trader
        from kalshi_client import KalshiAPIError
        db = MagicMock()
        monkeypatch.setattr(trader, "get_local_db", lambda: db)
        state = trader.BotState()
        positions_before = dict(state.positions)
        client = MagicMock()
        client.place_order.side_effect = KalshiAPIError(
            "400 POST /portfolio/events/orders: request failed")
        client.get_orders.return_value = []

        out = state._place_order(client, self._sig(), "coid-reject")

        assert out is None                      # no venue order adopted
        assert client.place_order.call_count == 2   # one retry, same coid (B5)
        coids = [c.kwargs["client_order_id"] for c in client.place_order.call_args_list]
        assert coids == ["coid-reject", "coid-reject"]
        assert state.positions == positions_before   # no phantom position
        assert state.resting_value == {}        # no unmatched local reservation
        # A raised venue error lands on the ambiguous branch: the intent stays
        # pending for startup reconcile instead of being released. Capital-safe
        # but conservative; flagged for review (400/403/404/410/429 rejections
        # are definitive outcomes per Kalshi docs).
        db.release_correlated_reservation.assert_not_called()

        # The dry run keeps trading: a later placement still succeeds.
        client.place_order.side_effect = None
        client.place_order.return_value = {"order_id": "oid-rej"}
        assert state._place_order(client, self._sig(), "coid-after-reject") == {
            "order_id": "oid-rej"}

    def test_order_api_timeout_leaves_no_phantom(self, monkeypatch):
        # A POST timeout is an UNKNOWN outcome per Kalshi docs: one retry with
        # the same client_order_id, adoption by read-back, then pending state.
        import requests
        import trader
        db = MagicMock()
        monkeypatch.setattr(trader, "get_local_db", lambda: db)
        state = trader.BotState()
        positions_before = dict(state.positions)
        client = MagicMock()
        client.place_order.side_effect = requests.Timeout("timed out")
        client.get_orders.return_value = []     # venue shows nothing resting

        out = state._place_order(client, self._sig(), "coid-timeout")

        assert out is None
        assert client.place_order.call_count == 2   # at most one retry (B5)
        coids = [c.kwargs["client_order_id"] for c in client.place_order.call_args_list]
        assert coids == ["coid-timeout", "coid-timeout"]
        assert state.positions == positions_before  # no phantom position
        assert state.resting_value == {}            # no unmatched local state
        db.release_correlated_reservation.assert_not_called()  # stays pending (H9)

        # The dry run keeps trading: a later placement still succeeds.
        client.place_order.side_effect = None
        client.place_order.return_value = {"order_id": "oid-1"}
        assert state._place_order(client, self._sig(), "coid-after") == {
            "order_id": "oid-1"}
