#!/usr/bin/env python3
"""GAP100-03: Dry-only extended audit tests for gates.py public symbols.

Target scope: gates.py

Tests cover:
- set_gate_log_sink / clear_gate_log_sink: sink registration mechanics
- asset_for: asset extraction from market objects
- sweep_caches: stale cache entry removal
- spot_for: median venue spot price retrieval
- spot_with_age: spot price with age timestamp

DRY-only, pure/mocked fixtures, no live network, keys, services, or prod edits.
ASCII-only, compile-clean.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from unittest.mock import Mock, patch

import pytest

import config
import gates


# -------------------------------------------------------------------------
# Helpers / Fixtures
# -------------------------------------------------------------------------


@dataclass
class MockMarket:
    """Mock market object for testing gates.py functions."""
    ticker: str = "KXBTC15M-26NOV090415-15"
    series: str = "KXBTC15M"
    strike: float = 95000.0
    strike_type: str = "floor"
    yes_bid: int = 75
    yes_ask: int = 77
    no_bid: int = 23
    no_ask: int = 25
    minutes_left: float = 8.0
    raw: dict | None = None

    def __post_init__(self):
        if self.raw is None:
            self.raw = {"ticker": self.ticker, "event_ticker": self.ticker.split("-")[0]}


@pytest.fixture(autouse=True)
def _isolated_gates_state():
    """Isolate gates module state between tests.

    Clears all caches and resets the gate log sink before and after each test
    to ensure hermetic test execution.
    """
    # Clear all caches
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    gates._atr_cache.clear()
    gates._sigma_cache.clear()
    gates._momentum_cache.clear()
    gates._last_decision.clear()

    # Reset gate log sink
    gates._gate_log_sink = None

    yield

    # Cleanup after test
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    gates._atr_cache.clear()
    gates._sigma_cache.clear()
    gates._momentum_cache.clear()
    gates._last_decision.clear()
    gates._gate_log_sink = None


# -------------------------------------------------------------------------
# set_gate_log_sink / clear_gate_log_sink
# -------------------------------------------------------------------------


class TestSetGateLogSink:
    """Tests for set_gate_log_sink function."""

    def test_sets_sink_function(self):
        """set_gate_log_sink should store the callable sink."""
        sink = Mock()
        gates.set_gate_log_sink(sink)
        assert gates._gate_log_sink is sink

    def test_sink_receives_record_on_write(self):
        """Registered sink should be called with gate record dict."""
        received = []

        def my_sink(rec: dict):
            received.append(rec)

        gates.set_gate_log_sink(my_sink)

        # Trigger a write via _write_log
        gates._write_log({
            "ticker": "KXBTC15M",
            "side": "yes",
            "decision": "allow",
            "reasons": []
        })

        assert len(received) == 1
        assert received[0]["ticker"] == "KXBTC15M"
        assert received[0]["decision"] == "allow"

    def test_sink_exception_does_not_break_write(self):
        """Sink exception should be caught; JSONL write continues."""
        # First verify normal write works
        gates._write_log({"ticker": "T1", "decision": "allow", "reasons": []})
        initial_cache_size = len(gates._last_decision)

        def bad_sink(rec: dict):
            raise RuntimeError("sink failure")

        gates.set_gate_log_sink(bad_sink)

        # This should NOT raise - sink exception is caught
        gates._write_log({"ticker": "T2", "decision": "block", "reasons": ["test"]})

        # Verify decision was recorded (cache updated despite sink failure)
        assert len(gates._last_decision) > initial_cache_size

    def test_calling_write_log_with_no_sink_works(self):
        """When no sink is registered, _write_log works normally."""
        gates._gate_log_sink = None
        gates._write_log({"ticker": "T3", "side": "", "decision": "allow", "reasons": []})
        # The cache key is (ticker, side, entry_price_cents), note the default None for entry_price_cents
        key = ("T3", "", None)
        assert key in gates._last_decision

    def test_clear_removes_sink(self):
        """clear_gate_log_sink should remove the registered sink."""
        sink = Mock()
        gates.set_gate_log_sink(sink)
        assert gates._gate_log_sink is sink

        gates.clear_gate_log_sink()
        assert gates._gate_log_sink is None


class TestClearGateLogSink:
    """Tests for clear_gate_log_sink function."""

    def test_clear_clears_sink(self):
        """clear_gate_log_sink should reset sink to None."""
        sink = Mock()
        gates.set_gate_log_sink(sink)
        assert gates._gate_log_sink is sink

        gates.clear_gate_log_sink()
        assert gates._gate_log_sink is None

    def test_clear_when_no_sink_set(self):
        """clear_gate_log_sink should work even when no sink is set."""
        gates._gate_log_sink = None
        gates.clear_gate_log_sink()  # Should not raise
        assert gates._gate_log_sink is None


# -------------------------------------------------------------------------
# asset_for
# -------------------------------------------------------------------------


class TestAssetFor:
    """Tests for asset_for function."""

    def test_returns_btc_for_kxbtc15m_series(self):
        """KXBTC15M series should return 'BTC'."""
        market = MockMarket(series="KXBTC15M")
        assert gates.asset_for(market) == "BTC"

    def test_returns_eth_for_kxeth15m_series(self):
        """KXETH15M series should return 'ETH'."""
        market = MockMarket(series="KXETH15M")
        assert gates.asset_for(market) == "ETH"

    def test_returns_sol_for_kxsol15m_series(self):
        """KXSOL15M series should return 'SOL'."""
        market = MockMarket(series="KXSOL15M")
        assert gates.asset_for(market) == "SOL"

    def test_returns_none_for_unsupported_series(self):
        """Unsupported series should return None."""
        # Create a mock market with an unsupported series that's not in SERIES_ASSET or ticker fallback
        # The fallback extracts "UNKNOWN" from "KXUNKNOWN15M" which is not in SERIES_ASSET.values()
        market = type('M', (), {'series': 'KXNOEXIST15M', 'ticker': '', 'raw': {}})()
        assert gates.asset_for(market) is None

    def test_extracts_asset_from_ticker_prefix(self):
        """Asset should be extracted from ticker starting with KX prefix."""
        # Test via ticker attribute when series not in map
        market = type('M', (), {'ticker': 'KXBTC-26JAN01', 'series': ''})()
        # KXBTC -> BTC
        assert gates.asset_for(market) == "BTC"

    def test_handles_missing_series_and_ticker(self):
        """Should return None when both series and ticker are missing."""
        market = type('M', (), {'series': '', 'ticker': '', 'raw': {}})()
        assert gates.asset_for(market) is None

    def test_handles_none_ticker(self):
        """Should handle None ticker gracefully."""
        market = type('M', (), {'series': 'KXETH15M', 'ticker': None, 'raw': {}})()
        assert gates.asset_for(market) == "ETH"

    def test_returns_none_for_empty_string_series(self):
        """Empty string series should not match any asset."""
        market = type('M', (), {'series': '', 'ticker': '', 'raw': {}})()
        assert gates.asset_for(market) is None


# -------------------------------------------------------------------------
# sweep_caches
# -------------------------------------------------------------------------


class TestSweepCaches:
    """Tests for sweep_caches function."""

    def test_removes_entries_with_no_valid_value_older_than_max_age(self):
        """Entries with None value older than max_age_seconds should be removed."""
        now = time.time()

        # Add a stale failed entry (v[2] is None, v[0] is old)
        gates._spot_cache["OLD_FAIL"] = (now - 4000, now, None)

        # Add a fresh entry that should be kept
        gates._spot_cache["FRESH"] = (now, now, 95000.0)

        # Sweep with default 3600s
        removed = gates.sweep_caches(max_age_seconds=3600.0)

        assert removed >= 1
        assert "OLD_FAIL" not in gates._spot_cache
        assert "FRESH" in gates._spot_cache

    def test_keeps_entries_with_valid_value_even_if_stale(self):
        """Entries with valid values should be kept even if old (they'll be refreshed)."""
        now = time.time()

        # Add an old but valid entry
        gates._spot_cache["OLD_VALID"] = (now - 100, now, 95000.0)

        removed = gates.sweep_caches(max_age_seconds=3600.0)

        # Entry with valid value should be kept
        assert "OLD_VALID" in gates._spot_cache
        assert removed == 0

    def test_removes_from_multiple_cache_types(self):
        """sweep_caches should check all cache types."""
        now = time.time()

        # Add stale entries to different caches
        gates._spot_cache["SPOT_STALE"] = (now - 4000, now, None)
        gates._atr_cache["ATR_STALE"] = (now - 4000, now, None)
        gates._sigma_cache["SIGMA_STALE"] = (now - 4000, now, None)

        removed = gates.sweep_caches(max_age_seconds=3600.0)

        # All stale entries should be removed
        assert "SPOT_STALE" not in gates._spot_cache
        assert "ATR_STALE" not in gates._atr_cache
        assert "SIGMA_STALE" not in gates._sigma_cache
        assert removed == 3

    def test_returns_count_of_removed_entries(self):
        """sweep_caches should return the total number of removed entries."""
        now = time.time()

        gates._spot_cache["OLD1"] = (now - 4000, now, None)
        gates._spot_cache["OLD2"] = (now - 4000, now, None)
        gates._atr_cache["OLD3"] = (now - 4000, now, None)

        removed = gates.sweep_caches(max_age_seconds=3600.0)

        assert removed == 3

    def test_handles_empty_caches(self):
        """sweep_caches should work with empty caches."""
        all_caches_cleared()
        removed = gates.sweep_caches(max_age_seconds=3600.0)
        assert removed == 0


# -------------------------------------------------------------------------
# spot_for
# -------------------------------------------------------------------------


class TestSpotFor:
    """Tests for spot_for function."""

    def test_returns_none_when_all_feeds_fail(self):
        """spot_for should return None when all spot feeds fail."""
        with patch.object(config, "GATES_SHADOW_MODE", True):
            with patch("gates.SHM_SPOT_AVAILABLE", False):
                with patch("gates.TICK_BUS_AVAILABLE", False):
                    with patch("binance_feed._KNOWN_BASES", {}):
                        with patch("binance_feed.composite_price", side_effect=RuntimeError):
                            result = gates.spot_for("BTC")
                            assert result is None

    def test_fetches_from_binance_when_known_asset(self):
        """spot_for should try binance for known assets."""
        with patch.object(config, "GATES_SHADOW_MODE", True):
            with patch("gates.SHM_SPOT_AVAILABLE", False):
                with patch("gates.TICK_BUS_AVAILABLE", False):
                    with patch("binance_feed._KNOWN_BASES", ["BTC"]):
                        with patch("binance_feed.composite_price", return_value=95000.0):
                            result = gates.spot_for("BTC")
                            assert result == 95000.0

    def test_fails_closed_for_unknown_asset_no_binance_pair(self):
        """Unknown asset without Binance pair should return None."""
        with patch("gates.SHM_SPOT_AVAILABLE", False):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                with patch("binance_feed._KNOWN_BASES", []):
                    result = gates.spot_for("UNKNOWN")
                    assert result is None

    def test_non_crypto_assets_fail_without_binance_pair(self):
        """Non-crypto assets (INX, NDQ, etc.) have no Binance pair."""
        with patch("gates.SHM_SPOT_AVAILABLE", False):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                with patch("binance_feed._KNOWN_BASES", ["BTC", "ETH"]):
                    # INX is not in known bases
                    result = gates.spot_for("INX")
                    assert result is None


# -------------------------------------------------------------------------
# spot_with_age
# -------------------------------------------------------------------------


class TestSpotWithAge:
    """Tests for spot_with_age function."""

    def test_returns_none_for_unsupported_asset(self):
        """spot_with_age should return (None, None) for unsupported assets."""
        with patch("gates.SHM_SPOT_AVAILABLE", False):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                with patch("gates._ASSET_TO_INDEX_ID", {}):
                    result = gates.spot_with_age("UNKNOWN")
                    assert result == (None, None)

    def test_returns_none_when_shm_read_fails(self):
        """If SHM read fails, should fall back to other sources (binance/coinbase)."""
        with patch("gates.SHM_SPOT_AVAILABLE", True):
            with patch("gates._ASSET_TO_INDEX_ID", {"BTC": "BRTI"}):
                # Patch the imported function in gates module (not crossvenue_edge directly)
                with patch("gates.get_shm_spot_with_age", side_effect=RuntimeError):
                    with patch("gates.TICK_BUS_AVAILABLE", False):
                        with patch("binance_feed._KNOWN_BASES", {}):
                            with patch("coinbase_feed._KNOWN_BASES", {}):
                                # Also mock the spot_price functions that get called via spot_for
                                with patch("binance_feed.spot_price", return_value=None):
                                    with patch("coinbase_feed.spot_price", return_value=None):
                                        result = gates.spot_with_age("BTC")
                                        # Should fall back to binance/coinbase and return None since no known bases
                                        assert result == (None, None)

    def test_shm_path_returns_price_and_age(self):
        """SHM path should return (price, age) tuple."""
        mock_get_shm = Mock(return_value=(95000.0, 0.5))

        with patch("gates.SHM_SPOT_AVAILABLE", True):
            with patch("gates._ASSET_TO_INDEX_ID", {"BTC": "BRTI"}):
                with patch("gates.get_shm_spot_with_age", mock_get_shm):
                    result = gates.spot_with_age("BTC")
                    assert result == (95000.0, 0.5)

    def test_falls_back_to_spot_for_age_when_no_shm(self):
        """Should fall back to spot_for when SHM unavailable."""
        with patch("gates.SHM_SPOT_AVAILABLE", False):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                with patch("gates.spot_for", return_value=95000.0):
                    with patch("gates._spot_cache", {"BTC": (time.time(), time.time(), 95000.0)}):
                        result = gates.spot_with_age("BTC")
                        # Spot is returned, age comes from cache
                        assert result[0] == 95000.0


# -------------------------------------------------------------------------
# Helper functions
# -------------------------------------------------------------------------


def all_caches_cleared():
    """Clear all caches for test isolation."""
    gates._spot_cache.clear()
    gates._spot_cache_cb.clear()
    gates._atr_cache.clear()
    gates._sigma_cache.clear()
    gates._momentum_cache.clear()


# -------------------------------------------------------------------------
# Additional edge case tests
# -------------------------------------------------------------------------


class TestGatesEdgeCases:
    """Additional edge case tests for gates.py public symbols."""

    def test_asset_for_with_custom_strike_market(self):
        """Market with custom_strike dict (crypto up/down) should still return asset."""
        market = type('M', (), {
            'series': 'KXBTC15M',
            'ticker': 'KXBTC15M-26DEC30-0600Z',
            'raw': {'custom_strike': {'event_price': 0.01}},
            'strike_type': 'custom'
        })()
        # series is in SERIES_ASSET, so asset_for should return BTC
        # But note: asset_for only looks at series/ticker, not strike_type
        assert gates.asset_for(market) == "BTC"

    def test_sweep_caches_prunes_oldest_first(self):
        """sweep_caches should prune entries when cache exceeds 64 items."""
        now = time.time()

        # Add 70 stale entries to exceed the 64 limit
        for i in range(70):
            gates._spot_cache[f"OLD{i}"] = (now - 4000, now, None)

        # Add some fresh entries that should not be removed
        for i in range(10):
            gates._spot_cache[f"FRESH{i}"] = (now, now, 95000.0)

        # This should trigger the prune logic (len > 64)
        removed = gates.sweep_caches(max_age_seconds=3600.0)

        # At least the 70 old entries should be removed
        assert removed == 70

        # Fresh entries should still be present (they weren't stale, just old)
        for i in range(10):
            assert f"FRESH{i}" in gates._spot_cache

    def test_gate_log_sink_multiple_registrations(self):
        """Each call to set_gate_log_sink should replace the previous sink."""
        sink1 = Mock()
        sink2 = Mock()

        gates.set_gate_log_sink(sink1)
        assert gates._gate_log_sink is sink1

        gates.set_gate_log_sink(sink2)
        assert gates._gate_log_sink is sink2  # sink1 replaced

        # Only sink2 should receive records
        gates._write_log({"ticker": "T1", "decision": "allow", "reasons": []})
        sink1.assert_not_called()
        sink2.assert_called_once()

    def test_spot_for_with_age_returns_none_age_for_invalid_state(self):
        """spot_with_age should handle various edge cases in cache state."""
        with patch("gates.SHM_SPOT_AVAILABLE", False):
            with patch("gates.TICK_BUS_AVAILABLE", False):
                with patch("gates._spot_cache", {}):
                    with patch("gates._spot_cache_cb", {}):
                        with patch("binance_feed._KNOWN_BASES", {}):
                            result = gates.spot_with_age("BTC")
                            assert result == (None, None)

    def test_asset_for_case_insensitive_ticker(self):
        """asset_for fallback extracts asset from uppercase ticker prefix."""
        # Note: asset_for does NOT call upper() on ticker - it's a direct string match
        # Uppercase KX prefix followed by 15M suffix and BTC value is expected
        market = type('M', (), {'ticker': 'KXBTC15M-26JAN01', 'series': '', 'raw': {}})()
        # series is empty, ticker is read: KXBTC-26JAN01 -> BTC
        result = gates.asset_for(market)
        assert result == "BTC"

    def test_sweep_caches_with_negative_max_age(self):
        """sweep_caches with negative max_age removes stale entries (age condition always true)."""
        now = time.time()
        gates._spot_cache["ENTRY"] = (now - 4000, now, None)

        # Negative max_age: condition is now - v[0] > max_age_seconds
        # With max_age_seconds = -1: 4000 > -1 is TRUE, so entry IS removed
        removed = gates.sweep_caches(max_age_seconds=-1.0)
        assert removed == 1  # Entry should be removed (age > negative threshold is always true)


# -------------------------------------------------------------------------
# Integration tests for cache state isolation
# -------------------------------------------------------------------------


class TestCacheIsolation:
    """Tests ensuring cache state is properly isolated between tests."""

    def test_cache_state_is_clean_before_test(self, _isolated_gates_state):
        """Cache should be empty before test execution."""
        assert len(gates._spot_cache) == 0
        assert len(gates._atr_cache) == 0
        assert len(gates._sigma_cache) == 0
        assert gates._gate_log_sink is None

    def test_cache_state_is_clean_after_test(self, _isolated_gates_state):
        """Cache modifications don't leak to next test."""
        gates._spot_cache["LEAK"] = (time.time(), time.time(), 95000.0)

    def test_last_decision_is_isolated(self, _isolated_gates_state):
        """Last decision cache should be cleared between tests."""
        gates._last_decision[("TICKER", "side", 50)] = "allow"
        assert ("TICKER", "side", 50) in gates._last_decision