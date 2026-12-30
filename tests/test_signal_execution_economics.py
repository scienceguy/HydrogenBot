"""Per-signal execution style controls sizing, risk, gates, and fees."""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

import box_arbitrage
import config
import fees
import gates
import risk
import signals
import sizing
from market_finder import MarketInfo


def test_forced_taker_signal_is_resized_with_taker_economics(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 15.0)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "STABILITY_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0)
    monkeypatch.setattr(config, "MODEL_TYPE", "gbm")
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.75)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_MAX_MINUTES_LEFT", 0.6)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(gates, "spot_for", lambda asset: 98000.0)  # >5% above strike: no cap, high model prob
    monkeypatch.setattr(signals, "_compute_kl_divergence", lambda market: None)
    market = MarketInfo(
        ticker="KXBTC15M-FORCED", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=94, yes_ask=95,
        no_bid=5, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=0.45)
    result = signals._evaluate_taker_favourite(
        market, 5.0, 10, bid_hist=signals.BidHistory())[0]
    # The maker guard chain now runs before the EV-ranked early return, so a
    # maker entry with mid above the bid is allowed and the hybrid taker
    # fallback engages with taker economics.
    expected = signals._size(95, 5.0, 10, aggressive_fill=True)
    assert result.force_taker
    assert result.aggressive_fill
    assert result.contracts == expected
    assert result.dollar_risk == fees.buy_cash_out(expected, 0.95, taker=True)


def test_taker_fallback_refused_below_taker_min_entry(monkeypatch):
    """TAKER_MIN_ENTRY_CENTS floor blocks the hybrid taker fallback on cheap
    books (gamma autopsy evt_20261230T021016: all sub-30c taker cells lose)."""
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 15.0)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "STABILITY_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0)
    monkeypatch.setattr(config, "MODEL_TYPE", "gbm")
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.75)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_MAX_MINUTES_LEFT", 0.6)
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_MIN_EDGE_CENTS", 0.0)
    monkeypatch.setattr(config, "TAKER_MIN_ENTRY_CENTS", 96)  # floor above the 95c book
    monkeypatch.setattr(gates, "spot_for", lambda asset: 98000.0)
    monkeypatch.setattr(signals, "_compute_kl_divergence", lambda market: None)
    market = MarketInfo(
        ticker="KXBTC15M-FORCED-FLOOR", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=94, yes_ask=95,
        no_bid=5, no_ask=6, yes_liquidity=100, no_liquidity=100,
        minutes_left=0.45)
    result = signals._evaluate_taker_favourite(
        market, 5.0, 10, bid_hist=signals.BidHistory())[0]
    assert not getattr(result, "force_taker", False), (
        "hybrid taker fallback must be refused when entry < TAKER_MIN_ENTRY_CENTS")


def test_signal_size_uses_explicit_taker_economics_when_global_is_maker(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    maker = signals._size(50, 0.515, aggressive_fill=False)
    taker = signals._size(50, 0.515, aggressive_fill=True)
    assert maker == 1.02
    assert 0 < taker < maker


def test_signal_size_maker_fee_series_stays_maker(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    fees.set_series_fees({"KXBTC15M": {
        "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
    try:
        cost = fees.buy_cash_out(1.0, 0.5, taker=False, series="KXBTC15M")
        assert cost == 0.51
        assert fees.buy_cash_out(1.0, 0.5, taker=True, series="KXBTC15M") == 0.52
    finally:
        fees.clear_series_fees()


def test_risk_kelly_uses_explicit_style_at_unchanged_ev_floor(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    manager = risk.RiskManager()
    probability = 0.75 + config.MIN_EV_EDGE_PCT
    maker = manager.max_trade_dollars(
        100.0, 0.0, ticker="KXBTC15M-T", win_prob=probability,
        entry_price_cents=75, aggressive_fill=False)
    taker = manager.max_trade_dollars(
        100.0, 0.0, ticker="KXBTC15M-T", win_prob=probability,
        entry_price_cents=75, aggressive_fill=True)
    assert maker > 0
    assert taker == 0


def test_risk_minimum_ev_dollar_boundaries_do_not_move(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "MIN_EV_EDGE_PCT", 0.05)  # match test_risk.py convention
    manager = risk.RiskManager()
    assert manager.kelly_size(1.0, 95, 100.0, aggressive_fill=False) > 0
    assert manager.kelly_size(1.0, 96, 100.0, aggressive_fill=False) == 0
    assert manager.kelly_size(1.0, 95, 100.0, aggressive_fill=True) == 0


def test_sizing_net_ev_matches_series_fee_models():
    fees.set_series_fees({"KXBTC15M": {
        "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 2.0}})
    try:
        maker = sizing.calculate_net_ev(1.0, 50, aggressive_fill=False, series="KXBTC15M")
        taker = sizing.calculate_net_ev(1.0, 50, aggressive_fill=True, series="KXBTC15M")
        assert maker == pytest.approx(0.491249)
        # The maker branch prices the series maker fee. The taker branch prices
        # the executed cent grid (risk.py kelly_size shape, matched to the
        # signals net-EV at signals.py:1017) AND the series fee_multiplier that
        # fees.buy_cash_out applies to the fill: on a multiplier-2 series at 50c
        # the executed fee is 4c, so the net EV is 0.46, not the 0.48 a
        # multiplier-1 price would have given (review 2026-12-04). A gate that
        # priced 2c here would be looser than the order it governs.
        assert taker == pytest.approx(0.46)
    finally:
        fees.clear_series_fees()


def test_sizing_inputs_override_global_style(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    inputs = sizing.SizingInputs(aggressive_fill=True)
    assert inputs.aggressive_fill is True
    probability = 0.75 + config.MIN_EV_EDGE_PCT
    maker_ev = sizing.calculate_net_ev(probability, 75, aggressive_fill=False)
    taker_ev = sizing.calculate_net_ev(probability, 75, aggressive_fill=True)
    assert maker_ev == pytest.approx(config.MIN_EV_EDGE_PCT)
    assert taker_ev < config.MIN_EV_EDGE_PCT
    balance = sizing.VenueBalance("kalshi", 100.0, 0.0, 100.0, 0.0)
    common = dict(kalshi_balance=balance, win_prob=probability,
                  entry_price_cents=75, series="KXBTC15M", depth_at_price=1000.0)
    maker = sizing.calculate_sizing(sizing.SizingInputs(
        **common, aggressive_fill=False))
    taker = sizing.calculate_sizing(sizing.SizingInputs(
        **common, aggressive_fill=True))
    assert maker.size_dollars > 0
    assert taker.size_dollars == 0
    assert taker.constraints_binding == ["min_ev_edge"]


def test_gate_fee_uses_explicit_style_on_maker_fee_series(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    monkeypatch.setattr(config, "GATES_FEE_TAKER", False)
    fees.set_series_fees({"KXBTC15M": {
        "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1.0}})
    try:
        maker = gates.entry_fee(0.5, "KXBTC15M", aggressive_fill=False)
        taker = gates.entry_fee(0.5, "KXBTC15M", aggressive_fill=True)
        assert maker == fees.maker_fee_dollars(1.0, 0.5, "KXBTC15M")
        # Taker branch prices the executed cent grid (risk.py kelly_size shape):
        # the raw 6dp taker_fee_dollars value was the optimistic bound.
        assert taker == fees.taker_fee_cents(1.0, 0.5) / 100.0
        assert taker > maker
    finally:
        fees.clear_series_fees()


def test_paper_and_live_use_the_same_per_trade_cap(monkeypatch):
    monkeypatch.setattr(config, "PER_TRADE_PCT", 0.05)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.0)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 0.0)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 1.0)
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    manager = risk.RiskManager()
    live = manager.max_trade_dollars(100.0, 0.0, paper=False)
    paper = manager.max_trade_dollars(100.0, 0.0, paper=True)
    assert live == paper == 5.0
    assert sizing._live_constraints().per_trade_pct == config.PER_TRADE_PCT


def test_paper_and_live_share_floor_and_exposure_knobs(monkeypatch):
    monkeypatch.setattr(config, "PER_TRADE_PCT", 1.0)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.10)
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 1.0)
    monkeypatch.setattr(config, "EXPOSURE_CEILING_PCT", 0.50)
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 100.0)
    manager = risk.RiskManager()
    live = manager.max_trade_dollars(100.0, 0.0, paper=False)
    paper = manager.max_trade_dollars(100.0, 0.0, paper=True)
    assert live == paper == 50.0
    constraints = sizing._live_constraints()
    assert constraints.cash_floor_pct == config.CASH_FLOOR_PCT
    assert constraints.min_cash_absolute == config.MIN_CASH_ABSOLUTE
    assert constraints.exposure_ceiling_pct == config.EXPOSURE_CEILING_PCT


def test_cross_venue_aggressive_mode_has_no_execution_path(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    kalshi = MagicMock()
    poly = MagicMock()
    assert not hasattr(box_arbitrage, "execute_cross_venue_box")
    kalshi.place_order.assert_not_called()
    poly.place_maker_order.assert_not_called()
