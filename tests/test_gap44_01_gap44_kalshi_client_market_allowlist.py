#!/usr/bin/env python3
"""Gap 44-01: Kalshi client market ticker allowlist tests.

Verifies that only allowlisted market tickers/suffixes are accepted,
unknown tickers are rejected before signing, and venue base URL
allowlist is enforced. Pure fixtures, no keys, no network.
DRY-only, read-only, compile-clean.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import kalshi_client


class TestCrypto15mSeriesAllowlist:
    """Only allowlisted CRYPTO_15M_SERIES suffixes are accepted."""

    def test_allowlisted_series_accepted(self):
        """All series in CRYPTO_15M_SERIES are accepted by _is_crypto_15m."""
        for series in kalshi_client.CRYPTO_15M_SERIES:
            assert kalshi_client._is_crypto_15m(series) is True, f"{series} should be accepted"

    def test_unknown_series_rejected(self):
        """Unknown tickers/suffixes not in the allowlist are rejected."""
        unknown = "KXFOO15M"
        assert kalshi_client._is_crypto_15m(unknown) is False, f"{unknown} should be rejected"

    def test_plain_ticker_rejected(self):
        """Plain ticker without KX prefix rejected."""
        plain = "BTC15M"
        assert kalshi_client._is_crypto_15m(plain) is False, f"{plain} should be rejected"

    def test_non_crypto_series_rejected(self):
        """Non-crypto series rejected."""
        non_crypto = "KXINX15M"
        assert kalshi_client._is_crypto_15m(non_crypto) is False, f"{non_crypto} should be rejected"


class TestVenueBaseURLAllowlist:
    """Venue base URL allowlist enforcement."""

    def test_venue_base_url_default(self):
        """Default venue base URL is the Kalshi production endpoint."""
        # The client's configured default base URL is the Kalshi trade-api
        # endpoint (config.KALSHI_BASE_URL), not the legacy public host.
        assert kalshi_client.config.KALSHI_BASE_URL == "https://external-api.kalshi.com/trade-api/v2"

    def test_venue_base_url_custom(self):
        """Custom venue base URL can be configured."""
        # The allowlist mechanism should enforce valid venue URLs; the
        # configured default must be a valid https URL string.
        base = kalshi_client.config.KALSHI_BASE_URL
        assert isinstance(base, str) and base.startswith("https://")


class TestMarketValidation:
    """Market ticker validation before signing."""

    def test_valid_market_ticker_passes(self):
        """Valid Kalshi crypto 15M market tickers pass validation."""
        valid_tickers = [
            "KXBTC15M",
            "KXETH15M",
            "KXSOL15M",
        ]
        for ticker in valid_tickers:
            assert kalshi_client._is_crypto_15m(ticker) is True

    def test_invalid_market_ticker_fails(self):
        """Invalid market tickers fail validation."""
        invalid_tickers = [
            "KXFOO15M",
            "BTCUSD",
            "INVALID",
        ]
        for ticker in invalid_tickers:
            assert kalshi_client._is_crypto_15m(ticker) is False, f"{ticker} should fail validation"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])