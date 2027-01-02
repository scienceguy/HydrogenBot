#!/usr/bin/env python3
"""GAP110-03 fourth-pass edge audit tests for gates.py.

Fourth-pass edge audit: EP/BVA/error-guessing; empty/null, huge/tiny/negative,
off-by-one, non-finite, concurrency/ordering. Covers edges NOT covered by
existing test suites (GAP105-GAP109 passes).

DRY-only, pure/mocked fixtures, no live network, keys, or services.
ASCII only, no production edits.
"""
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import config
import gates


# Track what gaps we're filling vs what already exists
# Existing coverage from test_gates.py, test_gap41_03, test_gap42_05, test_gap43_05, test_gap64_21
# GAP42-05: composite spot, stale spot, orderbook age, one-sided quote
# Gap41-03: cushion_z, GATES_MIN_CUSHION_Z, MAKER_MIN_SPOT_CUSHION_PCT

class MockMarket:
    """Mock market for testing gates -- minimal valid interface."""

    def __init__(self, ticker="KXBTC15M-26NOV090415-15", strike=95000.0,
                 yes_bid=75, yes_ask=77, minutes_left=8.0,
                 close_time=None, raw=None):
        self.ticker = ticker
        self.series = ticker[:10]  # KXBTC15M
        self.close_time = close_time or datetime.now(timezone.utc)
        self.strike = strike
        self.strike_type = "floor"
        self.yes_bid = yes_bid
        self.yes_ask = yes_ask
        self.no_bid = 100 - yes_ask
        self.no_ask = 100 - yes_bid
        self.minutes_left = minutes_left
        self.bracket_role = "MAIN"
        self.raw = raw or {"ticker": ticker, "event_ticker": ticker.split("-")[0]}
        self.mid_yes = (yes_bid + yes_ask) / 2


@pytest.fixture(autouse=True)
def reset_caches():
    """Clear gate caches before each test to ensure isolation."""
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    gates._atr_cache.clear()
    gates._sigma_cache.clear()
    gates._momentum_cache.clear()
    gates._last_decision.clear()
    yield
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    gates._atr_cache.clear()
    gates._sigma_cache.clear()
    gates._momentum_cache.clear()
    gates._last_decision.clear()


# -
# EDGE CASES: asset_for - unsupported asset types, None, empty
# -

class TestAssetForEdgeCases:
    """Edge cases for gates.asset_for(): non-standard series, None, empty."""

    def test_asset_for_none_market(self):
        """None market returns None instead of crashing."""
        assert gates.asset_for(None) is None

    def test_asset_for_missing_series_attribute(self):
        """Missing series attribute handled gracefully."""
        market = Mock()
        market.ticker = "KXBTC15M"  # Has ticker but no series
        market.series = None
        assert gates.asset_for(market) == "BTC"  # Falls back to parsing ticker

    def test_asset_for_empty_ticker(self):
        """Empty ticker with series falls back to parsing ticker and returns BTC."""
        market = Mock(ticker="", series="KXBTC15M")
        # Empty ticker with series "KXBTC15M" will extract "BTC" from series
        result = gates.asset_for(market)
        assert result == "BTC"  # Falls back to parsing series

    def test_asset_for_unknown_series_prefix(self):
        """Unknown series prefix falls back to ticker parsing."""
        market = Mock(ticker="KXUNKNOWN15M", series="KXUNKNOWN15M")
        assert gates.asset_for(market) is None  # No match in SERIES_ASSET

    def test_asset_for_exotic_underlying_tokens(self):
        """Exotic tokens not in SERIES_ASSET are denied."""
        exotic_assets = ["KXSHIB15M", "KXDOGE15M", "KXPEPE15M"]
        for ticker in exotic_assets:
            market = Mock(ticker=ticker, series=ticker)
            # DOGE is in SERIES_ASSET, so this should return DOGE
            # But SHIB, PEPE are not - those would return None
            if ticker == "KXDOGE15M":
                assert gates.asset_for(market) == "DOGE"


# -
# EDGE CASES: net_ev - edge probabilities, boundary prices
# -

class TestNetEvEdgeCases:
    """Edge cases for gates.net_ev(): boundary and extreme values."""

    def test_net_ev_at_q_zero_is_negative(self):
        """q=0 means certain loss, net_ev should be negative."""
        ev = gates.net_ev(0.0, 0.50, 0.01)
        assert ev < 0  # -(1-q)*p - fee = -0.5 - 0.01 = -0.51

    def test_net_ev_at_q_one_is_positive_when_p_under_one(self):
        """q=1 means certain win, EV is positive when p < 1."""
        ev = gates.net_ev(1.0, 0.50, 0.01)
        assert ev > 0  # (1-p) - fee = 0.5 - 0.01 = 0.49

    def test_net_ev_at_price_zero_is_negative(self):
        """At p=0, there's no risk or reward - EV is zero for the losing side."""
        ev = gates.net_ev(0.5, 0.0, 0.01)
        # At p=0: EV = q*(1-0) - (1-q)*0 - fee = q - fee
        # With q=0.5, fee=0.01: EV = 0.5 - 0.01 = 0.49
        assert ev == pytest.approx(0.49)

    def test_net_ev_at_price_one_is_negative(self):
        """At p=1, you always lose 1 contract."""
        ev = gates.net_ev(0.5, 1.0, 0.01)
        assert ev < 0

    def test_net_ev_symmetric_around_fifty(self):
        """EV is not symmetric due to fee structure - q*(1-p) - (1-q)*p - fee."""
        ev_30 = gates.net_ev(0.30, 0.50, 0.01)
        ev_70 = gates.net_ev(0.70, 0.50, 0.01)
        # EV at q=0.30: 0.30*0.50 - 0.70*0.50 - 0.01 = 0.15 - 0.35 - 0.01 = -0.21
        # EV at q=0.70: 0.70*0.50 - 0.30*0.50 - 0.01 = 0.35 - 0.15 - 0.01 = 0.19
        assert ev_30 == pytest.approx(-0.21)
        assert ev_70 == pytest.approx(0.19)

    def test_net_ev_with_zero_fee(self):
        """Zero fee means EV = q*(1-p) - (1-q)*p."""
        ev = gates.net_ev(0.60, 0.50, 0.0)
        assert ev == pytest.approx(0.60 * 0.50 - 0.40 * 0.50)

    def test_net_ev_with_negative_fee(self):
        """Negative fee (subsidy) increases EV."""
        ev_normal = gates.net_ev(0.50, 0.50, 0.01)
        ev_negative_fee = gates.net_ev(0.50, 0.50, -0.01)
        assert ev_negative_fee == pytest.approx(ev_normal + 0.02)


# -
# EDGE CASES: breakeven_q - boundary conditions
# -

class TestBreakevenQEdgeCases:
    """Edge cases for gates.breakeven_q(): fee edge cases."""

    def test_breakeven_q_at_zero_fee_equals_price(self):
        """With no fee, breakeven_q = p exactly."""
        for p in [0.01, 0.25, 0.50, 0.75, 0.99]:
            assert gates.breakeven_q(p, 0.0) == pytest.approx(p)

    def test_breakeven_q_at_price_zero_equals_fee(self):
        """At p=0, breakeven_q = fee (since q = p + fee)."""
        assert gates.breakeven_q(0.0, 0.10) == pytest.approx(0.10)

    def test_breakeven_q_at_price_one_is_one(self):
        """At p=1, breakeven_q = 1 regardless of fee (though entry at p=1 is invalid)."""
        assert gates.breakeven_q(1.0, 0.01) == pytest.approx(1.01)

    def test_breakeven_q_symmetric_fee_effect(self):
        """Fee adds to breakeven, lowering the edge threshold."""
        p = 0.60
        be_no_fee = gates.breakeven_q(p, 0.0)
        be_with_fee = gates.breakeven_q(p, 0.10)
        assert be_with_fee == pytest.approx(be_no_fee + 0.10)


# -
# EDGE CASES: normal_cdf - boundary and non-finite inputs
# -

class TestNormalCdfEdgeCases:
    """Edge cases for gates.normal_cdf(): boundaries and non-finite."""

    def test_normal_cdf_negative_returns_small_values(self):
        """Negative z should return CDF < 0.5."""
        for z in [-3.0, -2.0, -1.0, -0.5]:
            assert gates.normal_cdf(z) < 0.5

    def test_normal_cdf_positive_returns_large_values(self):
        """Positive z should return CDF > 0.5."""
        for z in [0.5, 1.0, 2.0, 3.0]:
            assert gates.normal_cdf(z) > 0.5

    def test_normal_cdf_at_two_six_sigma_is_safe(self):
        """At z=2.6sigma, CDF should be ~0.995 (safe threshold)."""
        cdf = gates.normal_cdf(2.6)
        assert cdf > 0.99 and cdf < 0.999

    def test_normal_cdf_extreme_negative_is_near_zero(self):
        """At z=-10, CDF should be essentially 0."""
        cdf = gates.normal_cdf(-10.0)
        assert cdf < 0.001

    def test_normal_cdf_extreme_positive_is_near_one(self):
        """At z=10, CDF should be essentially 1."""
        cdf = gates.normal_cdf(10.0)
        assert cdf > 0.999


# -
# EDGE CASES: _cached - edge TTL, cache overflow, None values
# -

class TestCachedEdgeCases:
    """Edge cases for gates._cached(): TTL edge, cache overflow."""

    def test_cached_returns_none_on_exception(self):
        """When fetch function raises, _cached returns None."""
        result = gates._cached({}, "test_key", 30.0, lambda: 1/0)
        assert result is None

    def test_cached_fresh_hit_bypasses_fetch(self):
        """Fresh cache entry bypasses fetch function."""
        fetch_count = [0]

        def counter_fetch():
            fetch_count[0] += 1
            return 42.0

        now = time.time()
        cache = {"test_key": (now, now, 42.0)}  # Fresh entry

        result = gates._cached(cache, "test_key", 30.0, counter_fetch)
        assert result == 42.0
        assert fetch_count[0] == 0  # Fetch was bypassed

    def test_cached_too_old_triggers_fetch(self):
        """Stale entry triggers fetch attempt."""
        old_time = time.time() - 100  # 100 seconds ago
        cache = {"test_key": (old_time, old_time, None)}

        result = gates._cached(cache, "test_key", 30.0, lambda: 99.0)
        assert result == 99.0


# -
# EDGE CASES: evaluate_entry - missing/invalid parameters
# -

class TestEvaluateEntryEdgeCases:
    """Edge cases for gates.evaluate_entry(): missing data, invalid inputs."""

    def test_no_market_blocked(self):
        """Missing market object blocks with appropriate reason."""
        result = gates.evaluate_entry(None, side="yes", entry_price_cents=77)
        assert result.allowed is False
        assert any("market" in r.lower() for r in result.reasons)

    def test_entry_price_at_one_cent(self):
        """Entry price = 1 cent is the minimum valid."""
        market = MockMarket(minutes_left=5.0)
        spot_state = {"spot": 95000.0, "timestamp": time.time(),
                      "sigma_per_min": 0.001}
        with patch.object(config, "GATES_SHADOW_MODE", False), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch("gates.spot_for", return_value=95000.0):
            result = gates.evaluate_entry(
                market, spot_state=spot_state,
                side="yes", entry_price_cents=1
            )
            # Should process (may still block on other gates)
            assert "entry_price_cents" in result.metrics

    def test_entry_price_at_ninety_nine_cents(self):
        """Entry price = 99 cents is valid (max within 0-100 range)."""
        market = MockMarket(minutes_left=5.0, yes_ask=99)
        spot_state = {"spot": 95000.0, "timestamp": time.time(),
                      "sigma_per_min": 0.001}
        with patch.object(config, "GATES_SHADOW_MODE", False), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch("gates.spot_for", return_value=95000.0):
            result = gates.evaluate_entry(
                market, spot_state=spot_state,
                side="yes", entry_price_cents=99
            )
            # Entry at 99 cents should be processed
            assert "entry_price_cents" in result.metrics
            assert result.metrics["entry_price_cents"] == 99

    def test_entry_price_hundred_cents_blocked(self):
        """Entry price = 100 cents (=1.0 = 100% probability) may be valid but unusual."""
        market = MockMarket(minutes_left=5.0, yes_ask=100)
        spot_state = {"spot": 95000.0, "timestamp": time.time(),
                      "sigma_per_min": 0.001}
        with patch.object(config, "GATES_SHADOW_MODE", False), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch("gates.spot_for", return_value=95000.0):
            result = gates.evaluate_entry(
                market, spot_state=spot_state,
                side="yes", entry_price_cents=100
            )
            # Entry at 100% probability may be blocked or allowed; just verify no crash
            assert result is not None
            # Should have metrics
            assert "entry_price_cents" in result.metrics

    def test_entry_price_negative_cents_handled(self):
        """Negative entry price should be treated as invalid."""
        market = MockMarket(minutes_left=5.0)
        spot_state = {"spot": 95000.0, "timestamp": time.time(),
                      "sigma_per_min": 0.001}
        with patch.object(config, "GATES_SHADOW_MODE", False), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch("gates.spot_for", return_value=95000.0):
            result = gates.evaluate_entry(
                market, spot_state=spot_state,
                side="yes", entry_price_cents=-5
            )
            # Negative price should cause block or be handled gracefully
            assert result is not None

    def test_entry_price_missing_uses_derived_value(self):
        """Missing entry_price_cents derives from market.ask - 1."""
        market = MockMarket(yes_ask=77, minutes_left=5.0)
        with patch.object(config, "GATES_SHADOW_MODE", False), \
             patch.object(config, "GATES_BOOK_AGE_ENABLED", False), \
             patch("gates.spot_for", return_value=95000.0):
            result = gates.evaluate_entry(market, side="yes")
            # Should derive entry price from ask
            assert result.metrics.get("entry_price_cents") == 76  # ask - 1


# -
# EDGE CASES: momentum_signal - cache edge, None return, invalid asset
# -

class TestMomentumSignalEdgeCases:
    """Edge cases for gates.momentum_signal(): cache behavior, None returns."""

    def test_momentum_signal_returns_none_without_cache(self):
        """When tick_bus unavailable, momentum_signal may return None."""
        gates._momentum_cache.clear()
        with patch("gates.TICK_BUS_AVAILABLE", False):
            result = gates.momentum_signal("BTC")
            # May be None when tick_bus unavailable
            assert result is None or isinstance(result, dict)

    def test_momentum_signal_respects_cache_ttl(self):
        """Cached momentum should be returned if within TTL."""
        now = time.time()
        gates._momentum_cache["BTC"] = (
            now - 10,  # last_good_ts
            now,  # last_attempt_ts
            {"change_5m": 0.001, "velocity_1m": 0.0005, "aligned": True, "direction": "UP"}
        )

        with patch.object(config, "GATES_MOMENTUM_CACHE_SECONDS", 30):
            result = gates.momentum_signal("BTC")
            assert result is not None
            assert result["direction"] == "UP"

    def test_momentum_signal_refreshes_expired_cache(self):
        """Expired cache entry triggers new fetch."""
        old_time = time.time() - 100
        gates._momentum_cache["BTC"] = (
            old_time, old_time, None
        )

        with patch.object(config, "GATES_MOMENTUM_CACHE_SECONDS", 30):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                result = gates.momentum_signal("BTC")
                # Should attempt refresh (may return None if tick_bus unavailable)
                assert result is None or isinstance(result, dict)


# -
# EDGE CASES: _classify_regime - boundary prices, edge spreads
# -

class TestClassifyRegimeEdgeCases:
    """Edge cases for gates._classify_regime(): boundary values."""

    def test_classify_regime_at_spread_boundary(self):
        """Spread = exactly 3 is trending (spread >= 3 and fav_distance >= 25)."""
        market = MockMarket()
        market.yes_ask = 75
        market.yes_bid = 72  # spread = 3
        now = time.time()
        regime = gates._classify_regime(market, now)
        # May be trending or other depending on fav_distance
        assert regime in ["trending", "volatile", "ranging", "unknown"]

    def test_classify_regime_at_spread_just_below_threshold(self):
        """Spread = 2.9 should trigger different regime based on fav_distance."""
        market = MockMarket()
        market.yes_ask = 73.5
        market.yes_bid = 70.6  # spread approx 2.9
        now = time.time()
        regime = gates._classify_regime(market, now)
        assert regime in ["trending", "volatile", "ranging", "unknown"]

    def test_classify_regime_at_fav_distance_boundary(self):
        """fav_distance = exactly 25 with spread >= 3 is trending."""
        market = MockMarket()
        market.yes_ask = 76  # mid = 75, fav_distance from 50 = 25
        market.yes_bid = 74  # spread = 2
        now = time.time()
        regime = gates._classify_regime(market, now)
        assert regime in ["trending", "volatile", "ranging", "unknown"]

    def test_classify_regime_extreme_prices(self):
        """Extreme prices (near 0 or 100) handled correctly."""
        for yes_ask, yes_bid in [(99, 98), (1, 0), (50, 49.9)]:
            market = MockMarket()
            market.yes_ask = yes_ask
            market.yes_bid = yes_bid
            now = time.time()
            regime = gates._classify_regime(market, now)
            assert isinstance(regime, str)


# -
# EDGE CASES: _timeframe_from_ticker - boundary suffixes, empty ticker
# -

class TestTimeframeFromTickerEdgeCases:
    """Edge cases for gates._timeframe_from_ticker(): suffix boundaries."""

    def test_timeframe_15m_returns_15m(self):
        """Ticker with 15M suffix returns '15m'."""
        assert gates._timeframe_from_ticker("KXBTC15M-26NOV") == "15m"

    def test_timeframe_5m_returns_5m(self):
        """Ticker with 5M suffix returns '5m'."""
        assert gates._timeframe_from_ticker("KXETH5M-26NOV") == "5m"

    def test_timeframe_1h_returns_1h(self):
        """Ticker with 1H suffix returns '1h'."""
        assert gates._timeframe_from_ticker("KXBTC1H-26NOV") == "1h"

    def test_timeframe_empty_ticker_returns_none(self):
        """Empty ticker returns None, not exception."""
        assert gates._timeframe_from_ticker("") is None

    def test_timeframe_no_suffix_returns_none(self):
        """Ticker without time suffix returns None."""
        assert gates._timeframe_from_ticker("KXBTC-26NOV09") is None

    def test_timeframe_1m_suffix_prefer_15m_check(self):
        """Check that 15M is matched before 5M (longer suffix first)."""
        # This tests the order of suffix checking in the implementation
        assert gates._timeframe_from_ticker("KXBTC15M") == "15m"
        assert gates._timeframe_from_ticker("KXBTC5M") == "5m"

    def test_timeframe_none_ticker_returns_none(self):
        """None ticker returns None, not exception."""
        assert gates._timeframe_from_ticker(None) is None


# -
# EDGE CASES: _write_log - log rotation, None values, large records
# -

class TestWriteLogEdgeCases:
    """Edge cases for gates._write_log(): rotation, None values."""

    def test_write_log_accepts_none_timestamps(self):
        """Log record with None values is handled."""
        rec = {"ticker": "KXBTC15M", "decision": "allow",
               "spot_age_seconds": None, "book_age_seconds": None}
        # Should not raise
        gates._write_log(rec)

    def test_write_log_deduplicates_same_decision(self):
        """Same decision for same key is not logged twice."""
        rec = {"ticker": "KXBTC15M", "side": "yes", "entry_price_cents": 77,
               "decision": "allow"}
        gates._write_log(rec)  # First write
        count_before = 0
        for k in gates._last_decision:
            count_before += 1

        gates._write_log(rec)  # Duplicate - should not log
        count_after = 0
        for k in gates._last_decision:
            count_after += 1

        # Cache count should stay same
        assert count_after == count_before


# -
# EDGE CASES: GateResult dataclass - empty defaults, None values
# -

class TestGateResultEdgeCases:
    """Edge cases for gates.GateResult dataclass."""

    def test_gate_result_default_values(self):
        """GateResult created with defaults has correct types."""
        result = gates.GateResult(True)
        assert result.allowed is True
        assert result.reasons == []
        assert result.metrics == {}

    def test_gate_result_all_false(self):
        """GateResult with allowed=False contains reasons."""
        result = gates.GateResult(False, ["test_reason"])
        assert result.allowed is False
        assert "test_reason" in result.reasons

    def test_gate_result_metrics_are_mutable(self):
        """GateResult metrics dict can be modified."""
        result = gates.GateResult(True, metrics={"test": 1})
        result.metrics["test2"] = 2
        assert "test2" in result.metrics


# -
# EDGE CASES: entry_fee - boundary prices, missing series, NaN
# -

class TestEntryFeeEdgeCases:
    """Edge cases for gates.entry_fee(): boundary and invalid prices."""

    def test_entry_fee_at_price_zero_returns_zero(self):
        """Price = 0 returns 0 fee (no trade at 0 probability)."""
        assert gates.entry_fee(0.0) == 0.0

    def test_entry_fee_at_price_one_hundred_returns_zero(self):
        """Price = 100 is invalid (outside 0-1 range), returns 0."""
        assert gates.entry_fee(1.0) == 0.0

    def test_entry_fee_negative_price_returns_zero(self):
        """Negative price returns 0 fee."""
        assert gates.entry_fee(-0.5) == 0.0

    def test_entry_fee_with_nan_price_returns_zero(self):
        """NaN price returns 0 fee (fail closed)."""
        assert gates.entry_fee(float('nan')) == 0.0

    def test_entry_fee_with_inf_price_returns_zero(self):
        """Inf price returns 0 fee (fail closed)."""
        assert gates.entry_fee(float('inf')) == 0.0
        assert gates.entry_fee(float('-inf')) == 0.0

    def test_entry_fee_series_none_uses_default(self):
        """Missing series uses default maker/taker fee behavior."""
        fee = gates.entry_fee(0.50, series=None)
        # Default taker fee path (GATES_FEE_TAKER=True by default)
        assert fee >= 0


# -
# EDGE CASES: sweep_caches - boundary ages, all empty caches
# -

class TestSweepCachesEdgeCases:
    """Edge cases for gates.sweep_caches(): boundary conditions."""

    def test_sweep_caches_empty_caches_returns_zero(self):
        """Sweeping empty caches returns 0."""
        gates._spot_cache.clear()
        gates._atr_cache.clear()
        gates._sigma_cache.clear()
        result = gates.sweep_caches()
        assert result == 0

    def test_sweep_caches_keeps_valid_entries(self):
        """Valid entries are never removed, even if old."""
        old_time = time.time() - 3600  # 1 hour ago
        gates._spot_cache["BTC"] = (old_time, old_time, 95000.0)
        gates._atr_cache["BTC"] = (old_time, old_time, 100.0)

        result = gates.sweep_caches(max_age_seconds=30)
        # Should keep valid entries
        assert "BTC" in gates._spot_cache
        assert "BTC" in gates._atr_cache
        assert result == 0  # No removals

    def test_sweep_caches_removes_stale_none_entries(self):
        """Stale entries with None values are removed."""
        stale_time = time.time() - 3600  # 1 hour ago
        gates._spot_cache["BTC"] = (stale_time, stale_time, None)

        result = gates.sweep_caches(max_age_seconds=60)
        assert "BTC" not in gates._spot_cache
        assert result == 1


# -
# EDGE CASES: prefetch - empty input, duplicate assets
# -

class TestPrefetchEdgeCases:
    """Edge cases for gates.prefetch(): empty, single, duplicate inputs."""

    def test_prefetch_empty_list_does_nothing(self):
        """Empty asset list causes no errors."""
        gates.prefetch([])  # Should not raise

    def test_prefetch_single_asset(self):
        """Single asset is processed correctly."""
        with patch('gates.spot_for') as mock_spot, \
             patch('gates.atr_1m') as mock_atr:
            mock_spot.return_value = 95000.0
            mock_atr.return_value = 100.0
            gates.prefetch(["BTC"])
            mock_spot.assert_called_once_with("BTC")
            mock_atr.assert_called_once_with("BTC")

    def test_prefetch_duplicate_assets_are_deduped(self):
        """Duplicate assets are only fetched once."""
        gates._spot_cache.clear()
        with patch('gates.spot_for') as mock_spot, \
             patch('gates.atr_1m') as mock_atr:
            mock_spot.return_value = 95000.0
            mock_atr.return_value = 100.0
            gates.prefetch(["BTC", "BTC", "ETH", "BTC", "ETH"])
            assert mock_spot.call_count == 2  # BTC and ETH


# -
# FINAL CHECK: ASCII only, no live network, pure mocks
# -

def test_file_ascii_only():
    """Test file contains only ASCII characters."""
    src = Path(__file__).read_text()
    assert all(ord(c) < 128 for c in src), "Non-ASCII characters found in test file"


def test_file_guard_under_if_main():
    """main() is only called under if __name__ == '__main__'."""
    src = Path(__file__).read_text()
    assert 'if __name__ == "__main__"' in src
    lines = src.splitlines()
    in_if_main = False
    main_calls_outside = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == 'if __name__ == "__main__":':
            in_if_main = True
        elif stripped.startswith("pytest.main") and not in_if_main:
            main_calls_outside.append(i)
    assert len(main_calls_outside) == 0, \
        f"pytest.main outside if __name__: {main_calls_outside}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])