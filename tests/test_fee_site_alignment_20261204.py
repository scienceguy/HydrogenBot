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

    def recording(contracts, price_dollars, multiplier=1.0, series=None):
        seen.append((contracts, price_dollars, series))
        return real_fee_cents(contracts, price_dollars, multiplier, series=series)

    monkeypatch.setattr(fees, "taker_fee_cents", recording)
    result = sizing.calculate_sizing(sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0),
        win_prob=0.9, entry_price_cents=50, side="yes", series="KXBTC15M",
        depth_at_price=10000.0, aggressive_fill=True))
    assert seen == [(1.0, 0.5, "KXBTC15M"), (1.0, 0.5, "KXBTC15M")]  # EV gate + divisor
    # per_trade_cap = 1000 * 0.001038 = $1.038; grid divisor 0.52 -> 1.99 lots
    # (0.01 lot rule), raw divisor 0.5175 -> 2.00 lots for the same dollars.
    assert result.size_contracts == 1.99
    assert result.size_dollars == fees.buy_cash_out(1.99, 0.5, taker=True)
    # The floor never spends more than the cap it was computed from.
    assert result.size_dollars <= result.per_trade_cap_dollars + 1e-9


def test_sub_one_contract_size_is_not_silently_dropped():
    """AUDIT must-fix 1: the operating bankroll case.

    cash $10, 85c entry, win_prob 0.97: the per-trade cap is SMALLER than one
    contract's executed cash ($0.87). int() truncated the fee-inclusive size to
    ZERO contracts and the caller zeroed the signal, so every sub-$1 entry was
    silently dropped while the gate log still said the strategy passed. The
    venue's 0.01 lot must still size the entry, and the cent-grid clamp keeps it
    inside the cap.

    The cap MAGNITUDE was recalibrated 2026-12-05 from 5% of cash to the measured
    0.18% drawdown bound (config.PER_TRADE_PCT), and at a $10 portfolio bootstrap
    mode engages instead (portfolio < BOOTSTRAP_BALANCE_THRESHOLD $25), so the cap
    is now 0.18% of cash = $0.018. The DEFECT this pins is unchanged and is now
    tested at a cap 28x smaller than the original: the entry must still size to
    the 0.01 lot rather than truncate to zero.
    """
    result = sizing.calculate_sizing(sizing.SizingInputs(
        kalshi_balance=sizing.VenueBalance("kalshi", 10.0, 0.0, 10.0, 0.0),
        win_prob=0.97, entry_price_cents=85, side="yes", series="KXBTC15M",
        depth_at_price=200.0, aggressive_fill=True))
    # the defect this pins: int(cap / executed_price) == 0 contracts
    cap = result.bootstrap_cap_dollars or result.per_trade_cap_dollars
    assert cap < 0.87, "this case requires a cap smaller than one contract"
    assert int(cap / 0.86) == 0
    assert result.size_contracts == 0.01, (
        "a sub-$1 cap must still size the 0.01 lot, never truncate to zero")
    assert result.size_dollars == fees.buy_cash_out(
        0.01, 0.85, taker=True, series="KXBTC15M")
    # never more than the binding cap allowed
    assert result.size_dollars <= (result.bootstrap_cap_dollars
                                   or result.per_trade_cap_dollars) + 1e-9


def test_sites_price_the_series_multiplier_the_executed_buy_pays(monkeypatch):
    """REVIEW 3: the multiplier the executed buy_cash_out applies.

    A series with fee_multiplier 2.0 (GET /series can return it; only
    MAX_FEE_MULTIPLIER clamps it) makes the executed fee 4c at 50c. Every
    decision site must price that same fee, or the "identical-or-stricter"
    claim fails on a multiplier>1 series.
    """
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.001038)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 0.0)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    fees.set_series_fees({"KXBTC15M": {"fee_type": "quadratic",
                                       "fee_multiplier": 2.0}})
    try:
        executed = fees.buy_cash_out(1.0, 0.5, taker=True, series="KXBTC15M")
        assert executed == 0.54                       # 52c + the doubled 2c
        # gates.py:371 (EV cushion in the fee-adjusted EV gate)
        assert gates.entry_fee(
            0.5, series="KXBTC15M", aggressive_fill=True) == 0.04
        assert gates.breakeven_q(0.5, gates.entry_fee(
            0.5, series="KXBTC15M", aggressive_fill=True)) == pytest.approx(0.54)
        # signals.py:151 (dollar budget -> contracts)
        assert signals._size(
            50, 5.20, aggressive_fill=True, series="KXBTC15M") == 9.62
        # sizing.py:307 (net-EV gate) and sizing.py:513 (divisor)
        assert sizing.calculate_net_ev(
            0.9, 50, aggressive_fill=True, series="KXBTC15M") == pytest.approx(
                0.9 * 0.5 - 0.1 * 0.5 - 0.04)
        result = sizing.calculate_sizing(sizing.SizingInputs(
            kalshi_balance=sizing.VenueBalance("kalshi", 1000.0, 0.0, 1000.0, 0.0),
            win_prob=0.9, entry_price_cents=50, side="yes", series="KXBTC15M",
            depth_at_price=10000.0, aggressive_fill=True))
        # the divisor used the multiplied fee: 1.92 lots, not the 1.99 of
        # multiplier 1, and the booked cash equals the executed buy
        assert result.size_contracts == 1.92
        assert result.size_dollars == fees.buy_cash_out(
            1.92, 0.5, taker=True, series="KXBTC15M")
        assert result.size_dollars <= result.per_trade_cap_dollars + 1e-9
        # risk.py:296 (kelly_size EV gate) prices the same fee
        assert fees.taker_fee_cents(1.0, 0.5, series="KXBTC15M") == 4.0
    finally:
        fees.clear_series_fees()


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