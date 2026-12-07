"""Beta audit item 4 (2026-12-05): a None model probability is a PASS, never a
TypeError, at EVERY model_probability_from_market call site.

model_probability_from_market returns Optional[float]; the final-minute pricer
returns None on any data gap (fail closed by design). The taker guard chain
(signals.py:1137) and the maker guard chain (signals.py:1241) both guard it, but
the AGGRESSIVE_FILL EV-ranking site (signals.py:1053-1066) computed
    trade_prob = model_prob if direction == "YES" else (1.0 - model_prob)
unguarded. It is unreachable today (that site passes neither
seconds_into_final_minute nor ws), so the guard is defence in depth for any
future caller that does: the NO branch is the one that raises.

Both branches are covered because the NO branch is the one that computes
1.0 - model_prob, so a YES-only test would not prove the fix.
"""
from datetime import datetime, timezone

import pytest

import binance_feed
import config
import gates
import signals
from market_finder import MarketInfo


def _book(yes_bid=94, yes_ask=96, no_bid=4, no_ask=6, **kwargs):
    values = dict(
        ticker="KXBTC15M-B20", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=90000.0,
        strike_type="greater", yes_bid=yes_bid, yes_ask=yes_ask,
        no_bid=no_bid, no_ask=no_ask, yes_liquidity=100,
        no_liquidity=100, minutes_left=0.8,
    )
    values.update(kwargs)
    return MarketInfo(**values)


def _taker_mode(monkeypatch):
    monkeypatch.setattr(config, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(config, "NO_ONLY", False)
    monkeypatch.setattr(config, "ALLOW_YES_BUYS", True)
    monkeypatch.setattr(config, "ALLOW_NO_BUYS", True)
    monkeypatch.setattr(config, "ENTRY_WINDOW_START_MIN", 0.0)
    monkeypatch.setattr(config, "ENTRY_WINDOW_END_MIN", 15.0)
    monkeypatch.setattr(config, "ENTRY_BAND_MIN", 75)
    monkeypatch.setattr(config, "ENTRY_BAND_MAX", 99)
    monkeypatch.setattr(config, "STABILITY_ENABLED", False)
    monkeypatch.setattr(config, "MODEL_TYPE", "gbm")
    monkeypatch.setattr(config, "MODEL_PROB_MIN", 0.75)
    monkeypatch.setattr(config, "MODEL_MIN_EDGE_CENTS", 0.5)
    monkeypatch.setattr(signals, "_compute_kl_divergence", lambda market: None)
    monkeypatch.setattr(gates, "spot_for", lambda asset: 90000.0)


def _seed_agreeing_feeds(spot):
    """Both venue WS feeds agree, so the divergence guard (Beta audit item 3)
    stays silent and this file's own None guard is what is under test."""
    binance_feed._ws_set("BTC", spot, venue="binance")
    binance_feed._ws_set("BTC", spot, venue="coinbase")


@pytest.mark.parametrize("direction", ["YES", "NO"])
def test_aggressive_fill_ev_ranking_none_model_is_a_pass(monkeypatch, direction):
    """The EV-ranking call site must not raise on None, on either branch."""
    _taker_mode(monkeypatch)
    market = (_book(yes_bid=94, yes_ask=96, no_bid=4, no_ask=6)
              if direction == "YES"
              else _book(yes_bid=4, yes_ask=6, no_bid=94, no_ask=96))
    calls = {"n": 0}

    def _none_model(*args, **kwargs):
        calls["n"] += 1
        return None

    monkeypatch.setattr(signals, "model_probability_from_market", _none_model)
    _seed_agreeing_feeds(90000.0)
    result = signals._evaluate_taker_favourite(
        market, 10.0, 10, bid_hist=signals.BidHistory())

    assert calls["n"] >= 1, "the EV-ranking call site never ran: vacuous pass"
    assert result, "a None model must still emit a PASS signal"
    assert all(s.direction == "PASS" for s in result)
    assert not any(s.is_trade for s in result)
    assert "Final-minute pricer" in result[0].reason


@pytest.mark.parametrize("direction", ["YES", "NO"])
def test_aggressive_fill_ev_ranking_control_still_trades(monkeypatch, direction):
    """Same market with a real probability must trade: the PASS above is the
    None guard, not an unrelated gate refusing this book."""
    _taker_mode(monkeypatch)
    market = (_book(yes_bid=94, yes_ask=96, no_bid=4, no_ask=6)
              if direction == "YES"
              else _book(yes_bid=4, yes_ask=6, no_bid=94, no_ask=96))
    # NO branch reads 1 - model_prob, so the control probability is the mirror.
    monkeypatch.setattr(signals, "model_probability_from_market",
                        lambda *args, **kw: (0.99 if direction == "YES"
                                             else 0.01))
    _seed_agreeing_feeds(90000.0)
    result = signals._evaluate_taker_favourite(
        market, 10.0, 10, bid_hist=signals.BidHistory())
    assert any(s.is_trade for s in result), result