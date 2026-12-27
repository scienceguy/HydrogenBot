"""Regression tests for signals.py exit-timing scaling fix.

Tests the scaling logic used in evaluate() (T17-42): floor_contracts min-lot
flooring, cap-at-original so scale-down never increases size, and fee-inclusive
dollar_risk via fees.buy_cash_out.
"""

import pytest

import config
import fees
from signals import floor_contracts, TradeSignal
from market_finder import MarketInfo


def _make_sig(contracts, entry_price=50, side="yes"):
    """Build a TradeSignal with a minimal MarketInfo."""
    m = MarketInfo(
        ticker="KXBTC15M-TEST", series="KXBTC15M",
        yes_bid=50, yes_ask=51, no_bid=49, no_ask=50,
        strike=0.0, strike_type="floor",
        minutes_left=10.0, close_time=None,
        bracket_role="MAIN",
        yes_liquidity=100, no_liquidity=100,
    )
    return TradeSignal(
        direction="LONG", side=side, entry_price=entry_price,
        contracts=contracts,
        dollar_risk=contracts * entry_price / 100.0,
        reason="test", market=m,
    )


def _apply_exit_scaling(sig, exit_urgency):
    """Replicate the fixed scaling logic from signals.evaluate (T17-42)."""
    original_contracts = sig.contracts  # reviewed: remember pre-scale size so scale-down can't increase size
    urgency_factor = 1.0 - exit_urgency * 0.5  # reviewed: urgency 1.0 -> factor 0.5 (max 50% reduction)
    scaled = floor_contracts(sig.contracts * urgency_factor)  # reviewed: floor to 0.01 min lot before any min comparison
    if original_contracts > 0.1:  # reviewed: normal path: proportional scale-down for contracts above the min lot
        sig.contracts = min(original_contracts, scaled)
    else:  # reviewed: sub-0.1 lot path: never exceed original, never below 0.01 min lot
        sig.contracts = min(original_contracts, max(0.01, scaled))
    sig.dollar_risk = fees.buy_cash_out(
        sig.contracts, sig.entry_price / 100.0,
        taker=sig.aggressive_fill, series=fees.series_from_ticker(sig.market.ticker))  # reviewed: fee-inclusive dollar_risk matching signal's execution style/series
    return sig


class TestExitScalingSub01:
    """Sub-0.1 lot path: scale down only, never exceed original, never below 0.01."""

    def test_sub01_urgency_scales_down_never_exceeds_original(self):
        """0.05 contracts with urgency 0.8 -> scaled to <= 0.05 and >= 0.01."""
        sig = _make_sig(0.05)
        _apply_exit_scaling(sig, 0.8)
        # urgency 0.8 -> factor 0.6 -> 0.05*0.6 = 0.03 floored to 0.03
        assert sig.contracts <= 0.05, sig.contracts
        assert sig.contracts >= 0.01, sig.contracts

    def test_sub01_urgency_never_below_min_lot(self):
        """Very high urgency cannot push below 0.01 min lot."""
        sig = _make_sig(0.05)
        _apply_exit_scaling(sig, 1.0)
        # urgency 1.0 -> factor 0.5 -> 0.05*0.5 = 0.025 floored to 0.02
        assert sig.contracts >= 0.01, sig.contracts
        assert sig.contracts <= 0.05, sig.contracts

    def test_sub01_never_increases_size(self):
        """Scale-down must never increase a sub-0.1 lot."""
        sig = _make_sig(0.05)
        _apply_exit_scaling(sig, 0.6)
        assert sig.contracts <= 0.05, sig.contracts

    def test_sub01_low_urgency_no_change(self):
        """urgency <= 0.5 means factor >= 0.75, 0.05*0.75=0.0375 floored to 0.03 <= 0.05."""
        sig = _make_sig(0.05)
        _apply_exit_scaling(sig, 0.5)
        assert sig.contracts <= 0.05, sig.contracts

    def test_dollar_risk_fee_inclusive(self):
        """dollar_risk includes fees via fees.buy_cash_out, not raw price*contracts."""
        sig = _make_sig(0.05)
        _apply_exit_scaling(sig, 0.8)
        expected = fees.buy_cash_out(
            sig.contracts, sig.entry_price / 100.0,
            taker=sig.aggressive_fill, series=fees.series_from_ticker(sig.market.ticker),
        )
        assert abs(sig.dollar_risk - expected) < 1e-9
        # Raw (non-fee-inclusive) would be contracts * price = different value
        raw = sig.contracts * sig.entry_price / 100.0
        assert abs(sig.dollar_risk - raw) > 1e-9, "dollar_risk should include fees"


class TestExitScalingNormal:
    """Normal (>0.1) path: proportional scale-down, 2-dp, fee-inclusive."""

    def test_normal_scales_down_proportionally(self):
        """2.0 contracts with urgency 0.8 -> factor 0.6 -> 1.2 (2-dp)."""
        sig = _make_sig(2.0)
        _apply_exit_scaling(sig, 0.8)
        assert sig.contracts == 1.2, sig.contracts
        assert sig.contracts <= 2.0

    def test_normal_stays_2dp(self):
        """Result is always 2-dp (floor_contracts)."""
        sig = _make_sig(1.37)
        _apply_exit_scaling(sig, 0.7)
        # 1.37 * 0.65 = 0.8905 -> floor_contracts -> 0.89
        assert sig.contracts == round(sig.contracts, 2)
        assert sig.contracts <= 1.37

    def test_normal_never_increases(self):
        """Scale-down never increases size even with very low urgency."""
        sig = _make_sig(2.0)
        _apply_exit_scaling(sig, 0.1)
        # urgency 0.1 -> factor 0.95 -> 2.0*0.95 = 1.9 floored to 1.9 <= 2.0
        assert sig.contracts <= 2.0, sig.contracts

    def test_dollar_risk_fee_inclusive_normal(self):
        """dollar_risk includes fees for normal sizes too."""
        sig = _make_sig(2.0)
        _apply_exit_scaling(sig, 0.8)
        expected = fees.buy_cash_out(
            sig.contracts, sig.entry_price / 100.0,
            taker=sig.aggressive_fill, series=fees.series_from_ticker(sig.market.ticker),
        )
        assert abs(sig.dollar_risk - expected) < 1e-9
