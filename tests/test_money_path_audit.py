"""Focused audit regressions for remaining money-path edge cases."""
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

import config
import fees
import gates
import model
import risk
import sizing


def _market():
    return SimpleNamespace(
        ticker="KXBTC15M-AUDIT", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=95000.0,
        yes_bid=75, yes_ask=77, no_bid=23, no_ask=25,
        yes_liquidity=100, no_liquidity=100, minutes_left=8.0,
        mid_yes=76.0, raw={"ticker": "KXBTC15M-AUDIT"})


def _only_book_age(monkeypatch):
    monkeypatch.setattr(config, "GATES_ENABLED", True)
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BRTI_ENABLED", False)


def test_gate_does_not_invent_volatility_when_atr_and_sigma_are_missing(monkeypatch):
    _only_book_age(monkeypatch)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", True)
    monkeypatch.setattr(config, "GATES_DENY_PIN_RISK", False)
    monkeypatch.setattr(config, "GATES_DENY_HIGH_GAMMA", False)
    monkeypatch.setattr(config, "GATES_MIN_CUSHION_Z", 0.0)
    monkeypatch.setattr(config, "GATES_BOOK_AGE_ENABLED", False)
    monkeypatch.setattr(gates, "atr_1m", lambda asset: None)
    result = gates.evaluate_entry(
        _market(), spot_state={"spot": 96000.0}, side="yes", entry_price_cents=77)
    assert not result.allowed
    assert any("volatility" in reason or "sigma" in reason for reason in result.reasons)


def test_gate_rejects_future_book_timestamp(monkeypatch):
    _only_book_age(monkeypatch)
    monkeypatch.setattr(config, "GATES_BOOK_AGE_ENABLED", True)
    import time
    result = gates.evaluate_entry(
        _market(), orderbook={"timestamp": time.time() + 60.0},
        side="yes", entry_price_cents=77)
    assert not result.allowed
    assert any("book age" in reason for reason in result.reasons)


def _inputs(**kwargs):
    values = dict(
        kalshi_balance=sizing.VenueBalance("kalshi", 100.0, 0.0, 100.0, 0.0),
        win_prob=0.80, entry_price_cents=50, depth_at_price=1000.0,
        series="KXBTC15M")
    values.update(kwargs)
    return sizing.SizingInputs(**values)


def test_sizing_fails_closed_without_executable_depth():
    result = sizing.calculate_sizing(_inputs(depth_at_price=0.0))
    assert result.size_dollars == 0.0
    assert result.constraints_binding == ["depth"]


def test_taker_contract_rounding_cannot_exceed_dollar_cap(monkeypatch):
    """The cap is the invariant, not the zero.

    A $0.94 per-trade cap at a 94c entry buys 0.98 lots ($0.93) - the 0.01 lot
    rule the live path trades. The old int() conversion returned ZERO
    contracts here (and the caller then zeroed the signal), which is exactly
    the sub-$1 entry the audit's must-fix 1 removed.
    """
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.0094)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 0.0)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    result = sizing.calculate_sizing(_inputs(
        win_prob=1.0, entry_price_cents=94, aggressive_fill=True))
    cash = fees.buy_cash_out(result.size_contracts, 0.94, taker=True)
    assert cash <= 0.94                      # never spends more than the cap
    assert result.size_contracts == 0.98     # and the entry is not dropped
    assert result.size_dollars == cash
    assert result.size_dollars == pytest.approx(0.93)


def test_dry_compound_contracts_respect_fee_inclusive_stake(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "dry_compound.py"
    spec = importlib.util.spec_from_file_location("dry_compound_audit", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "train_ml_hf", SimpleNamespace(_favourite=module_train_favourite))
    spec.loader.exec_module(module)
    frame = pd.DataFrame([{
        "day": "2026-01-01", "ticker": "TEST", "minutes_remaining": 9.0,
        "kalshi_yes_bid": 0.94, "kalshi_yes_ask": 0.95, "yes_win": 1.0,
    }])
    seen = {}
    real_cash_out = fees.buy_cash_out

    def capture(contracts, price, **kwargs):
        cost = real_cash_out(contracts, price, **kwargs)
        seen["cost"] = cost
        return cost

    monkeypatch.setattr(module.fees, "buy_cash_out", capture)
    module.run(frame, 100.0, 0.05, 75, 99, 0.0, 15.0, 0.0, gate=False)
    assert seen["cost"] <= 5.0


def module_train_favourite(yes_bid, yes_ask, lo, hi):
    return ("YES", yes_ask) if lo <= yes_ask <= hi else None


def test_unknown_model_type_fails_closed_instead_of_using_market_mid():
    with pytest.raises(ValueError, match="model_type"):
        model.model_probability_from_market(_market(), model_type="unknown")


def test_risk_liquidity_rejects_unknown_side():
    assert risk.RiskManager().check_liquidity(_market(), "unknown")[0] is False


@pytest.mark.parametrize("contracts,price", [(-1.0, 0.5), (1.0, 1.5)])
def test_buy_rejects_invalid_contracts_or_price(contracts, price):
    assert fees.buy_cash_out(contracts, price) == 0.0


def test_taker_fee_never_goes_negative_above_one_dollar():
    assert fees.taker_fee_dollars(1.0, 2.0) == 0.0
