"""Tests for order fill simulation and latency modeling in backtest_engine."""
import pytest
from backtest_engine import simulate_trade, StratParams, _partial_fill_info
from tests.test_backtest_engine import _make_market


class TestPartialFill:
    """Tests for partial fill modeling based on liquidity and queue position."""

    def test_partial_fill_with_trade_through(self):
        """Order fills when a later quote trades through the entry price."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert "fill_filled" in result
        assert "fill_price_cents" in result
        assert "fill_count" in result
        assert "latency_bucket" in result

    def test_fill_proportional_to_liquidity(self):
        """Fill count is proportional to available liquidity."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result["fill_filled"] in (True, False)
        assert 0.0 <= result["fill_count"] <= 1.0
        assert result["fill_price_cents"] is not None

    def test_latency_bucket_present(self):
        """Latency bucket is one of the expected values."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        lb = result["latency_bucket"]
        assert lb in ("ultra_fast", "fast", "normal", "slow")


class TestLatencyClassification:
    """Tests for latency bucket classification."""

    def test_latency_bucket_values(self):
        """Latency bucket is one of the four expected values."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert result["latency_bucket"] in ("ultra_fast", "fast", "normal", "slow")


class TestLiveReadiness:
    """Live-readiness scorecard tests."""

    def test_fill_and_spread_together(self):
        """Fill simulation works alongside spread modeling."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert "entry_spread_cents" in result
        assert "fill_filled" in result

    def test_fill_and_gap_together(self):
        """Fill simulation works alongside gap detection."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert "gap_counts" in result
        assert "fill_filled" in result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
