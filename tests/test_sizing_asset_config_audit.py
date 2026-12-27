"""Regression tests for sizing.py explicit-asset field and config-driven Poly cap.

Covers:
- explicit asset field overrides series/ticker derivation
- monkeypatched config.POLY_CORRELATED_EXPOSURE_PCT changes the correlated cap
- Poly slug test: portfolio=$1400, BTC exposure=$300 -> correlated_cap_dollars 0, size_dollars 0 (blocked)
- _derive_asset("cpc", "cpc-btc-updown-15m-...") == "BTC" (Poly slug fall-through to ticker).
"""

import pytest

import config
import sizing
from sizing import SizingInputs, SizingResult, VenueBalance, calculate_sizing


def _balances(kalshi_cash=1000.0, kalshi_exp=0.0, poly_cash=400.0, poly_exp=0.0):
    kb = VenueBalance("kalshi", kalshi_cash, kalshi_exp, kalshi_cash + kalshi_exp, 0.0) if kalshi_cash is not None else None
    pb = VenueBalance("polymarket_us", poly_cash, poly_exp, poly_cash + poly_exp, 0.0) if poly_cash is not None else None
    return kb, pb


class TestSizingExplicitAsset:
    """Explicit `asset` field overrides series/ticker derivation."""

    def test_explicit_asset_overrides_derivation(self):
        """SizingInputs.asset set to 'ETH' overrides series 'KXBTC15M' -> BTC derivation."""
        kb, pb = _balances()
        inputs = SizingInputs(
            kalshi_balance=kb, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-...",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 10.0, "ETH": 5.0},
            asset="ETH",  # explicit: should use ETH bucket, not BTC
        )
        result = calculate_sizing(inputs)
        # With asset=ETH, current_exposure_by_asset["ETH"]=5.0 is used (not BTC's 10.0)
        expected_cap = max(0.0, 1400.0 * 0.20 - 5.0)
        assert abs(result.correlated_cap_dollars - expected_cap) < 1e-9

    def test_no_explicit_asset_uses_derivation(self):
        """Without asset set, falls back to _derive_asset(series, ticker) -> BTC."""
        kb, pb = _balances()
        inputs = SizingInputs(
            kalshi_balance=kb, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-...",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 10.0, "ETH": 5.0},
            asset="",  # empty -> derive from series/ticker
        )
        result = calculate_sizing(inputs)
        expected_cap = max(0.0, 1400.0 * 0.20 - 10.0)
        assert abs(result.correlated_cap_dollars - expected_cap) < 1e-9


class TestSizingConfigCapOverride:
    """config.POLY_CORRELATED_EXPOSURE_PCT overrides the cap for Poly-only."""

    def test_poly_only_uses_config_cap(self, monkeypatch):
        """Polymarket-only balance uses POLY_CORRELATED_EXPOSURE_PCT from config."""
        monkeypatch.setattr(config, "POLY_CORRELATED_EXPOSURE_PCT", 0.50)
        _, pb = _balances(kalshi_cash=None, poly_cash=1400.0, poly_exp=0.0)
        inputs = SizingInputs(
            kalshi_balance=None, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-...",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 0.0},
        )
        result = calculate_sizing(inputs)
        # Poly-only: cap_pct = 0.50, portfolio=1400, cap=700, no exposure -> 700 remaining
        assert abs(result.correlated_cap_dollars - 700.0) < 1e-9

    def test_kalshi_and_poly_uses_shared_constraints_cap(self, monkeypatch):
        """Both venues present: shared constraints correlated_exposure_pct (0.20), not config override."""
        monkeypatch.setattr(config, "POLY_CORRELATED_EXPOSURE_PCT", 0.50)
        kb, pb = _balances(kalshi_cash=1000.0, poly_cash=400.0)
        inputs = SizingInputs(
            kalshi_balance=kb, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-...",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 0.0},
        )
        result = calculate_sizing(inputs)
        # Both venues: cap_pct = 0.20, portfolio=1400, cap=280
        assert abs(result.correlated_cap_dollars - 280.0) < 1e-9


class TestSizingPolySlugBlocked:
    """Poly slug test: portfolio=$1400, BTC exposure=$300 -> correlated_cap_dollars 0, size_dollars 0."""

    def test_poly_portfolio_1400_btc_exp_300_blocked(self):
        """Poly-only, BTC exposure $300 of $1400 portfolio -> cap $280 - $300 < 0 -> 0 remaining -> blocked."""
        _, pb = _balances(kalshi_cash=None, poly_cash=1400.0, poly_exp=0.0)
        inputs = SizingInputs(
            kalshi_balance=None, polymarket_balance=pb,
            win_prob=0.60, entry_price_cents=55, side="yes",
            series="KXBTC15M", ticker="KXBTC15M-26DEC090415-95000",
            depth_at_price=1000.0,
            current_exposure_by_asset={"BTC": 300.0},
        )
        result = calculate_sizing(inputs)
        # Poly-only: cap_pct=0.20, portfolio=1400, cap=280, used=300 -> remaining=max(0, 280-300)=0
        assert result.correlated_cap_dollars == 0.0, result.correlated_cap_dollars
        assert result.size_dollars == 0.0, result.size_dollars
        assert result.size_contracts == 0, result.size_contracts
        assert "correlated" in result.constraints_binding, result.constraints_binding


class TestSizingPolySlugDerivation:
    """_derive_asset and Poly slug fall-through tests."""

    def test_derive_asset_cpc_ticker(self):
        """_derive_asset("cpc", "cpc-btc-updown-15m-...") -> "BTC" via ticker fall-through."""
        from sizing import _derive_asset
        result = _derive_asset("cpc", "cpc-btc-updown-15m-...")
        assert result == "BTC", f"expected BTC, got {result}"

    def test_derive_asset_cpc_ticker_no_known_asset_returns_empty(self):
        """_derive_asset("cpc", "cpc-unknown-...") -> "" via ticker fall-through."""
        from sizing import _derive_asset
        result = _derive_asset("cpc", "cpc-unknown-...")
        assert result == "", f"expected empty, got {result}"
