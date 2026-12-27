"""Focused tests for MAX_TRADE_RISK_DOLLARS cap in sizing.calculate_sizing."""

import math

import config
import sizing
from sizing import SizingInputs, VenueBalance


def _inputs(bankroll=10000.0, price=50, win_prob=0.60, depth=1000.0):
    return SizingInputs(
        kalshi_balance=VenueBalance("kalshi", bankroll, 0.0, bankroll, 0.0),
        win_prob=win_prob,
        entry_price_cents=price,
        side="yes",
        series="KXBTC15M",
        depth_at_price=depth,
        aggressive_fill=True,
        paper=True,
    )


def test_large_bankroll_capped_at_max_trade_risk(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 50.0)
    res = sizing.calculate_sizing(_inputs(bankroll=10000.0))
    assert res.max_trade_risk_dollars == 50.0
    assert res.size_dollars <= 50.0 + 1e-9
    assert "max_trade_risk_dollars" in res.constraints_binding


def test_zero_cap_fails_closed(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 0.0)
    res = sizing.calculate_sizing(_inputs(bankroll=10000.0))
    assert res.size_dollars == 0.0
    assert res.size_contracts == 0


def test_negative_cap_fails_closed(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", -5.0)
    res = sizing.calculate_sizing(_inputs(bankroll=10000.0))
    assert res.size_dollars == 0.0
    assert res.size_contracts == 0


def test_invalid_cap_fails_closed(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", float("nan"))
    res = sizing.calculate_sizing(_inputs(bankroll=10000.0))
    assert res.size_dollars == 0.0
    assert res.size_contracts == 0


def test_small_bankroll_unaffected(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 50.0)
    # Small bankroll where per-trade cap is tighter than $50
    res = sizing.calculate_sizing(_inputs(bankroll=100.0))
    assert res.max_trade_risk_dollars == 50.0
    # size should be governed by per-trade cap, not max_trade_risk
    assert "max_trade_risk_dollars" not in res.constraints_binding or res.size_dollars <= 5.0 + 1e-9


def test_poly_style_inputs_capped(monkeypatch):
    monkeypatch.setattr(config, "MAX_TRADE_RISK_DOLLARS", 50.0)
    inp = SizingInputs(
        polymarket_balance=VenueBalance("polymarket_us", 10000.0, 0.0, 10000.0, 0.0),
        win_prob=0.60,
        entry_price_cents=50,
        side="yes",
        series="BTC",
        depth_at_price=1000.0,
        aggressive_fill=True,
        paper=True,
    )
    res = sizing.calculate_sizing(inp)
    assert res.size_dollars <= 50.0 + 1e-9
    assert "max_trade_risk_dollars" in res.constraints_binding