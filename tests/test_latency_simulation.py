"""Tests for latency bucket classification in backtest_engine."""
import pytest
from backtest_engine import simulate_trade, StratParams
from tests.test_backtest_engine import _make_market


class TestLatencyClassification:
    """Tests for latency bucket classification based on minutes_in."""

    def test_latency_bucket_values(self):
        """Latency bucket is one of the four expected values."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert result["latency_bucket"] in ("ultra_fast", "fast", "normal", "slow")

    def test_latency_bucket_present(self):
        """Latency bucket field is present in result."""
        market = _make_market(mid_cents=85, yes_won=True, last_price=85)
        params = StratParams(STRATEGY_MODE="early_maker", ENTRY_BAND_MIN=82, ENTRY_BAND_MAX=93)
        result = simulate_trade(market, params, balance=10.0)
        assert result is not None
        assert "latency_bucket" in result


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
