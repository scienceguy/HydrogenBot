"""Pins for the Gamma fee-site alignment (2026-12-04).

Each test pins the fee value a decision site now sees: the executed cent grid
(fees.taker_fee_cents / fees.buy_cash_out), the same fee the signals net-EV
path (signals.py:1017) and the execution cash (trader._entry_fee_dollars)
price, and never the raw 6dp optimistic model (fees.taker_fee_dollars).

Direction contract at every site: grid fee >= raw fee, so a gate is identical
or stricter, never looser.
"""
import pytest

import box_arbitrage
import config
import fees
import gates
import signals
import sizing


def test_signal_size_divides_budget_by_the_executed_cent_grid_fee(monkeypatch):
    """signals.py:151 taker branch (dollar budget -> contracts)."""
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    # 50c entry: executed grid fee 2c; raw 6dp model 1.75c.
    assert fees.taker_fee_cents(1.0, 0.5) / 100.0 == 0.02
    # $5.20 / (0.50 + executed 0.02) = exactly 10.0 contracts; the raw divisor
    # 0.5175 would have produced 10.04, i.e. a bigger order for the same cash.
    assert signals._size(50, 5.20, aggressive_fill=True) == 10.0
    # Maker branch unchanged on a standard series (no resting fee).
    assert signals._size(50, 5.20, aggressive_fill=False) == 10.4
    # Same fee value the signals net-EV ranks on (signals.py:1017/1041).
    fee_cents = fees.taker_fee_cents(1.0, 0.5)
    assert 5.20 / (0.5 + fee_cents / 100.0) == 10.0


def test_sizing_net_ev_charges_the_same_grid_fee_as_the_signals_path():
    """sizing.py:307 taker branch (net-EV gate feeding the MIN_EV_EDGE reject)."""
    fee_cents = fees.taker_fee_cents(1.0, 0.5)
    signals_ev_cents = 0.9 * 100 - 50 - fee_cents      # signals.py:1041 shape
    net_ev = sizing.calculate_net_ev(0.9, 50, aggressive_fill=True)
    assert net_ev == pytest.approx(signals_ev_cents / 100.0)
    raw_ev = 0.9 * 0.5 - 0.1 * 0.5 - fees.taker_fee_dollars(1.0, 0.5)
    assert net_ev <= raw_ev + 1e-12                    # stricter or identical


def test_sizing_divisor_and_ev_gate_use_the_grid_fee(monkeypatch):
    """sizing.py:507 taker branch (dollars -> contracts divisor)."""
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.001038)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 0.0)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    seen = []
    real_fee_cents = fees.taker_fee_cents

    def recording(contracts, price_dollars, multiplier=1.0):
        seen.append((contracts, price_dollars))
        return real_fee_cents(contracts, price_dollars, multiplier)

    monkeypatch.setattr(fees, "taker_fee_cents", recording)
    result = sizing.calculate_sizing(sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0),
        win_prob=0.9, entry_price_cents=50, side="yes", series="KXBTC15M",
        depth_at_price=10000.0, aggressive_fill=True))
    assert seen == [(1.0, 0.5), (1.0, 0.5)]            # EV gate + divisor
    # per_trade_cap = 1000 * 0.001038 = $1.038; grid divisor 0.52 -> 1 contract,
    # raw divisor 0.5175 -> 2 contracts for the same dollars.
    assert result.size_contracts == 1
    assert result.size_dollars == fees.buy_cash_out(1, 0.5, taker=True)


def test_gate_entry_fee_prices_the_executed_grid_on_the_taker_branch():
    """gates.py:371 taker branch (EV cushion in the fee-adjusted EV gate)."""
    taker = gates.entry_fee(0.5, aggressive_fill=True)
    assert taker == fees.taker_fee_cents(1.0, 0.5) / 100.0
    assert taker == 0.02                               # not the raw 1.75c
    assert gates.breakeven_q(0.5, taker) == pytest.approx(0.52)
    for cents in range(5, 100, 5):
        p = cents / 100.0
        assert gates.entry_fee(p, aggressive_fill=True) >= (
            fees.taker_fee_dollars(1.0, p) - 1e-12)


def test_cross_venue_box_taker_legs_price_executed_grid_cash():
    """box_arbitrage.py:543/556 taker branches (order edge vs MIN_BOX_EDGE_CENTS)."""
    opp = box_arbitrage.BoxOpportunity(
        venue_a="kalshi", venue_b="polymarket_us",
        market_a_id="KXBTC15M-26NOV27-T90000", market_b_id="BTC-90000",
        strike=90000.0, side_a="yes", side_b="no",
        price_a=0.5, price_b=0.5, total_cost=1.0, edge_cents=8.0,
        box_type="cross_venue", resolution_equiv=True)
    net = box_arbitrage.net_cross_venue_edge_cents(
        opp, contracts=1.0, maker_a=False, maker_b=False)
    # Kalshi taker leg: executed grid fee 2c (raw 6dp would be 1.75c);
    # polymarket taker leg unchanged (theta model, 2.375c).
    assert net == pytest.approx(8.0 - 2.0 - 2.375)
    raw_net = 8.0 - 1.75 - 2.375
    assert net <= raw_net + 1e-9                       # stricter or identical
    # Maker legs unchanged on standard series (no resting fee).
    assert box_arbitrage.net_cross_venue_edge_cents(
        opp, contracts=1.0, maker_a=True, maker_b=True) == pytest.approx(8.0)