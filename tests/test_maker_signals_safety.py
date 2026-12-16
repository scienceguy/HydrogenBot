"""Safety contract for maker pricing and model-gated signals."""
from datetime import datetime, timezone
import time

import pytest

import binance_feed
import config
import gates
import risk
import signals
from market_finder import MarketInfo


def _book(yes_bid=94, yes_ask=96, no_bid=4, no_ask=6, **kwargs):
    values = dict(
        ticker="KXBTC15M-SAFETY", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=yes_bid, yes_ask=yes_ask,
        no_bid=no_bid, no_ask=no_ask, yes_liquidity=100,
        no_liquidity=100, minutes_left=0.8,
    )
    values.update(kwargs)
    return MarketInfo(**values)


def _maker_mode(monkeypatch):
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
    monkeypatch.setattr(config, "MAKER_TAKER_FALLBACK_ENABLED", False)
    monkeypatch.setattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0012)
    monkeypatch.setattr(config, "MODEL_TYPE", "gbm")
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.75)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.5)
    monkeypatch.setattr(signals, "_compute_kl_divergence", lambda market: None)


@pytest.mark.parametrize("bullish", [True, False])
@pytest.mark.parametrize("bid,ask", [(0, 96), (94, 0), (95, 95), (96, 94), (-1, 96), (94, 100)])
def test_maker_rejects_missing_locked_crossed_and_invalid_books(monkeypatch, bullish, bid, ask):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    market = _book()
    if bullish:
        market.yes_bid, market.yes_ask = bid, ask
    else:
        market.no_bid, market.no_ask = 100 - ask if ask else 94, 100 - bid if bid else 96
        market.no_bid, market.no_ask = bid, ask
    assert signals._maker_price(market, bullish) is None


@pytest.mark.parametrize("bullish", [True, False])
def test_maker_price_never_crosses_own_ask(monkeypatch, bullish):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", False)
    market = _book(no_bid=94, no_ask=96)
    price = signals._maker_price(market, bullish)
    ask = market.yes_ask if bullish else market.no_ask
    assert price is not None and price < ask


def test_aggressive_price_also_rejects_missing_quote(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    market = _book(yes_bid=94, yes_ask=0)
    assert signals._maker_price(market, True) is None


def _seed_agreeing_feeds(spot):
    """Both venue WS feeds tick the same price, so the divergence guard passes.

    The entry path runs the Coinbase anti-spoof guard (Beta audit item 3,
    2026-12-05): a test that patches gates.spot_for must also hand the guard a
    reference, or every evaluation PASSes with "reference_missing" instead of
    reaching the gate under test.
    """
    agreed = spot if spot is not None else 90000.0
    binance_feed._ws_set("BTC", agreed, venue="binance")
    binance_feed._ws_set("BTC", agreed, venue="coinbase")


def _evaluate(monkeypatch, market, spot):
    _maker_mode(monkeypatch)
    monkeypatch.setattr(gates, "spot_for", lambda asset: spot)
    _seed_agreeing_feeds(spot)
    return signals._evaluate_taker_favourite(
        market, 10.0, 10, bid_hist=signals.BidHistory())


@pytest.mark.parametrize("side", ["yes", "no"])
def test_disabled_momentum_still_requires_spot_and_strike(monkeypatch, side):
    market = _book() if side == "yes" else _book(
        yes_bid=4, yes_ask=6, no_bid=94, no_ask=96)
    result = _evaluate(monkeypatch, market, None)[0]
    assert not result.is_trade
    assert "spot/strike" in result.reason


@pytest.mark.parametrize("side", ["yes", "no"])
def test_disabled_momentum_still_enforces_spot_cushion(monkeypatch, side):
    yes = side == "yes"
    market = _book() if yes else _book(yes_bid=4, yes_ask=6, no_bid=94, no_ask=96)
    result = _evaluate(monkeypatch, market, 89000.0 if yes else 91000.0)[0]
    assert not result.is_trade
    assert "cushion" in result.reason


def test_disabled_momentum_still_enforces_model_probability(monkeypatch):
    market = _book(minutes_left=2.0)
    _maker_mode(monkeypatch)
    monkeypatch.setattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0)
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.99)
    monkeypatch.setattr(gates, "spot_for", lambda asset: 90000.0)
    _seed_agreeing_feeds(90000.0)
    result = signals._evaluate_taker_favourite(
        market, 10.0, 10, bid_hist=signals.BidHistory())[0]
    assert not result.is_trade
    assert "model prob" in result.reason


def test_taker_signal_requires_spot_and_strike(monkeypatch):
    _maker_mode(monkeypatch)
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(config, "AGGRESSIVE_ENTRY_BUFFER_CENTS", 0)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", -100.0)
    monkeypatch.setattr(gates, "spot_for", lambda asset: None)
    _seed_agreeing_feeds(None)
    result = signals._evaluate_taker_favourite(
        _book(yes_bid=98, yes_ask=99), 10.0, 10,
        bid_hist=signals.BidHistory())[0]
    assert not result.is_trade
    assert "spot/strike" in result.reason


def test_risk_rejects_locked_book_and_excess_spread():
    manager = risk.RiskManager()
    locked = _book(yes_bid=95, yes_ask=95)
    wide = _book(yes_bid=80, yes_ask=96)
    assert manager.check_liquidity(locked, "yes")[0] is False
    assert manager.check_liquidity(wide, "yes") == (
        False, "spread 16c > max %dc" % config.MAX_SPREAD_CENTS)


@pytest.mark.parametrize("bid,ask", [(True, 3), (94, True), (float("nan"), 96), (94, float("inf"))])
def test_risk_rejects_bool_and_nonfinite_books(bid, ask):
    manager = risk.RiskManager()
    assert manager.check_liquidity(_book(yes_bid=bid, yes_ask=ask), "yes")[0] is False


def test_book_age_gate_fails_closed_without_a_book(monkeypatch):
    monkeypatch.setattr(config, "GATES_ENABLED", True)
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BRTI_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BOOK_AGE_ENABLED", True)
    # No book and no usable spot age: fail closed on the missing timestamp.
    monkeypatch.setattr(gates, "spot_with_age", lambda asset: (None, None))
    result = gates.evaluate_entry(_book(), orderbook=None, side="yes", entry_price_cents=95)
    assert not result.allowed
    assert any("orderbook" in reason for reason in result.reasons)


def test_book_age_gate_accepts_fresh_spot_age_without_a_book(monkeypatch):
    monkeypatch.setattr(config, "GATES_ENABLED", True)
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BRTI_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BOOK_AGE_ENABLED", True)
    # No book, but a fresh spot-age proxy from the same feed cycle: gate5
    # must not block on book age (other gates may still deny).
    monkeypatch.setattr(gates, "spot_with_age", lambda asset: (50000.0, 0.2))
    result = gates.evaluate_entry(_book(), orderbook=None, side="yes", entry_price_cents=95)
    assert not any(str(r).startswith("gate5") for r in result.reasons)


def test_book_age_gate_denies_beyond_entry_age_budget(monkeypatch):
    monkeypatch.setattr(config, "GATES_ENABLED", True)
    monkeypatch.setattr(config, "GATES_SHADOW_MODE", False)
    monkeypatch.setattr(config, "GATES_ATR_ENABLED", False)
    monkeypatch.setattr(config, "GATES_TIME_DECAY_ENABLED", False)
    monkeypatch.setattr(config, "GATES_EV_ENABLED", False)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BRTI_ENABLED", False)
    monkeypatch.setattr(config, "GATES_BOOK_AGE_ENABLED", True)
    stale = {"timestamp": time.time() - config.GATES_MAX_BOOK_AGE_SECONDS - 0.01}
    result = gates.evaluate_entry(_book(), orderbook=stale, side="yes", entry_price_cents=95)
    assert not result.allowed
    assert any("book age" in reason for reason in result.reasons)


@pytest.mark.parametrize("minutes_in", [-0.01, 15.01])
def test_signal_timing_outside_window_fails_closed(monkeypatch, minutes_in):
    _maker_mode(monkeypatch)
    result = signals._evaluate_common(
        _book(), 10.0, 10, True, 75, 99, minutes_in,
        "TAKER_FAVOURITE", 45.0, win_prob=0.99)
    assert not result.is_trade
    assert ("Early" if minutes_in < 0 else "Late") in result.reason


def test_maker_branch_strips_15m_suffix_before_momentum(monkeypatch):
    # Regression (ledger 201): the maker branch of _evaluate_taker_favourite
    # passed the raw KX...15M series name to gates.momentum_signal, so every
    # venue was queried as BTC15MUSDT and the composite spot feed returned
    # "no valid prices from any source" (Epsilon verdict (c), config/wiring).
    _maker_mode(monkeypatch)
    monkeypatch.setattr(config, "GATES_MOMENTUM_ENABLED", True)
    captured = {}

    def fake_momentum(asset):
        captured["asset"] = asset
        return None

    monkeypatch.setattr(gates, "momentum_signal", fake_momentum)
    _evaluate(monkeypatch, _book(), 90000.0)
    assert captured.get("asset") == "BTC"
