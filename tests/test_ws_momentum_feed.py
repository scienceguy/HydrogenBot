"""WebSocket bid history keeps subsecond, fresh, real observations only."""
import pytest

import signals


def _history(now=1000.0):
    history = signals.BidHistory()
    history._bid_hist_loaded_at = now
    return history


def test_record_ws_bbo_preserves_subsecond_updates_for_momentum(monkeypatch):
    history = _history()
    monkeypatch.setattr(signals.time, "time", lambda: 1000.1)
    assert signals.record_ws_bbo(
        "KXBTC15M-WS", 91, no_bid_cents=9,
        bid_hist=history, observed_at=1000.0)
    monkeypatch.setattr(signals.time, "time", lambda: 1000.2)
    assert signals.record_ws_bbo(
        "KXBTC15M-WS", 94, no_bid_cents=6,
        bid_hist=history, observed_at=1000.1)
    assert history.get_history("KXBTC15M-WS") == [(1000.0, 91), (1000.1, 94)]
    assert history.get_history("KXBTC15M-WS:no") == [(1000.0, 9), (1000.1, 6)]
    assert history.compute_momentum("KXBTC15M-WS", 1000.2) == pytest.approx(1800.0)


@pytest.mark.parametrize("observed_at", [998.9, 1000.1, float("nan"), float("inf")])
def test_record_ws_bbo_rejects_stale_future_and_invalid_times(monkeypatch, observed_at):
    history = _history()
    monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
    assert not signals.record_ws_bbo(
        "KXBTC15M-WS", 94, bid_hist=history, observed_at=observed_at)
    assert history.get_history("KXBTC15M-WS") == []


@pytest.mark.parametrize("yes_bid", [None, 0, 100, -1])
def test_record_ws_bbo_rejects_missing_or_invalid_prices(monkeypatch, yes_bid):
    history = _history()
    monkeypatch.setattr(signals.time, "time", lambda: 1000.0)
    assert not signals.record_ws_bbo(
        "KXBTC15M-WS", yes_bid, bid_hist=history, observed_at=1000.0)
    assert history.get_history("KXBTC15M-WS") == []


def test_default_ws_history_matches_module_momentum_path(monkeypatch):
    history = _history()
    monkeypatch.setattr(signals, "_default_bid_hist", history)
    monkeypatch.setattr(signals.time, "time", lambda: 1000.1)
    assert signals.record_ws_bbo("KXBTC15M-WS", 91, observed_at=1000.0)
    monkeypatch.setattr(signals.time, "time", lambda: 1000.2)
    assert signals.record_ws_bbo("KXBTC15M-WS", 94, observed_at=1000.1)
    assert signals._compute_momentum("KXBTC15M-WS", 1000.2) > 0


def test_momentum_does_not_use_stale_history():
    history = _history()
    history._bid_hist["KXBTC15M-WS"] = [(998.0, 90), (999.0, 94)]
    assert history.compute_momentum("KXBTC15M-WS", 1000.1) == 0.0
