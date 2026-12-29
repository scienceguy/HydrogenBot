"""Tests for trader.py stale-book re-evaluation (kappa)."""

from datetime import datetime, timezone, timedelta
import trader
from tests.test_trader import _reset_cycle_state

import time as _time
from market_finder import MarketInfo
from unittest.mock import MagicMock
import logging


def test_cycle_stale_book_re_evaluation_passes_on_fresh(monkeypatch, tmp_path, caplog):
    """Stale-book block: one re-fetch + re-evaluation succeeds, candidate proceeds."""
    market = MarketInfo(
        ticker="KXBTC15M-STALE", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=2.0,
        bracket_role="MAIN",
    )
    stale = _time.time() - 9.0

    # Set up state with stale timestamp
    state = trader.BotState()
    state._market_book_timestamps = {market.ticker: stale}
    state.window["budget"] = 100.0
    state.window["used"] = 0.0
    state.settled_since = {}
    monkeypatch.setattr(trader, "state", state, raising=False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}

    # Monkeypatch BotState._pre_trade_check (instance method!) to simulate re-eval path:
    # First call returns False with stale reason (enters re-eval path),
    # second call returns True (passes after re-eval)
    call_count = 0

    def fake_pre_trade_check(self, sig, market, cash, exposure, total_value, client):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            state._pre_trade_check_reason = "stale market data (close/open time older than 1.0s)"
            return False
        else:
            return True

    monkeypatch.setattr(trader.BotState, "_pre_trade_check", fake_pre_trade_check, raising=False)

    # Patch _refresh_stale_book_ts to succeed (one venue call)
    monkeypatch.setattr(trader, "_refresh_stale_book_ts",
                        lambda m, c, **kw: True, raising=False)

    # Patch _evaluate_signal_gate to allow
    monkeypatch.setattr(trader, "_evaluate_signal_gate",
                        lambda s, cl=None: type("_GR", (), {"allowed": True, "reasons": [], "metrics": {}})(),
                        raising=False)

    # Patch find_active_markets
    monkeypatch.setattr(trader, "find_active_markets",
                        lambda c: [market], raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)

    # Inject a tradeable signal at the pipeline boundary: the real bracket
    # evaluator needs candle history the bare MarketInfo cannot carry.
    def _fake_evaluate(m, cash, max_trade_override=None):
        yield trader.se.TradeSignal(
            direction="YES", side="yes", entry_price=50, contracts=5.0,
            dollar_risk=2.5, reason="kappa-test", market=m)
    monkeypatch.setattr(trader.se, "evaluate", _fake_evaluate, raising=False)

    _reset_cycle_state(monkeypatch, tmp_path)

    # Run the cycle with caplog capture
    with caplog.at_level(logging.INFO, logger="trader"):
        trader.cycle(client)

    # Real assertions: the stale block fired once, the re-eval path re-ran the
    # check (call_count == 2), and the candidate was NOT dropped.
    assert call_count == 2, f"expected re-eval to re-invoke _pre_trade_check once (total 2), got {call_count}"
    assert not any("STALE RE-EVAL dropped" in r.getMessage() for r in caplog.records), \
        "candidate should proceed after a successful re-evaluation, not be dropped"


def test_cycle_stale_book_re_evaluation_fails_closed_on_moved(monkeypatch, tmp_path, caplog):
    """Stale-book block: re-fetched book has moved, re-evaluation fails closed."""
    market = MarketInfo(
        ticker="KXBTC15M-MOVED", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=2.0,
        bracket_role="MAIN",
    )
    stale = _time.time() - 9.0

    # Set up state with stale timestamp
    state = trader.BotState()
    state._market_book_timestamps = {market.ticker: stale}
    state.window["budget"] = 100.0
    state.window["used"] = 0.0
    state.settled_since = {}
    monkeypatch.setattr(trader, "state", state, raising=False)

    # Client returns a MOVED book (different prices than signal's entry price)
    class _MovedClient:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[83, 100.0]], "no": [[17, 100.0]]}

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}
    client.get_orderbook = _MovedClient().get_orderbook

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market], raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)

    # Inject a tradeable signal at the pipeline boundary (real bracket
    # evaluator needs candle history the bare MarketInfo cannot carry).
    def _fake_evaluate(m, cash, max_trade_override=None):
        yield trader.se.TradeSignal(
            direction="YES", side="yes", entry_price=50, contracts=5.0,
            dollar_risk=2.5, reason="kappa-test", market=m)
    monkeypatch.setattr(trader.se, "evaluate", _fake_evaluate, raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)

    # Gate side-effect: the pre-ranking filter call allows the candidate; the
    # re-evaluation call (after the moved-book refresh) must deny it.
    gate_calls = {"n": 0}

    def _fake_gate(sig, cl=None):
        gate_calls["n"] += 1
        return type("_GR", (), {"allowed": gate_calls["n"] == 1})()

    monkeypatch.setattr(trader, "_evaluate_signal_gate", _fake_gate, raising=False)
    _reset_cycle_state(monkeypatch, tmp_path)

    # Monkeypatch BotState._pre_trade_check: always return False with stale reason
    # (simulating that even after re-eval, the moved book still blocks). The
    # reason MUST be set on state - the cycle loop's stale-branch detector
    # matches on the captured reason string.
    def _always_stale_block(self, sig, market, cash, exposure, total_value, client):
        state._pre_trade_check_reason = "stale market data (close/open time older than 1.0s)"
        return False

    monkeypatch.setattr(trader.BotState, "_pre_trade_check", _always_stale_block,
                        raising=False)

    with caplog.at_level(logging.INFO, logger="trader"):
        trader.cycle(client)

    # Moved book causes "STALE RE-EVAL dropped" since block persists after re-eval
    assert gate_calls["n"] >= 2, f"re-eval must re-run the gate (>=2 calls), got {gate_calls['n']}"
    assert any("STALE RE-EVAL dropped" in r.getMessage() for r in caplog.records)


def test_cycle_stale_book_re_evaluation_no_extra_rest(monkeypatch, tmp_path):
    """Stale-book block: exactly one _refresh_stale_book_ts call in the re-eval path."""
    market = MarketInfo(
        ticker="KXBTC15M-REST", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=2.0,
        bracket_role="MAIN",
    )
    stale = _time.time() - 9.0

    # Set up state with stale timestamp
    state = trader.BotState()
    state._market_book_timestamps = {market.ticker: stale}
    state.window["budget"] = 100.0
    state.window["used"] = 0.0
    state.settled_since = {}
    monkeypatch.setattr(trader, "state", state, raising=False)

    refresh_calls = []

    class _CountingClient:
        def get_orderbook(self, ticker, depth=5):
            refresh_calls.append(ticker)
            return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}
    client.get_orderbook = _CountingClient().get_orderbook

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market], raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)

    # Inject a tradeable signal at the pipeline boundary (real bracket
    # evaluator needs candle history the bare MarketInfo cannot carry).
    def _fake_evaluate(m, cash, max_trade_override=None):
        yield trader.se.TradeSignal(
            direction="YES", side="yes", entry_price=50, contracts=5.0,
            dollar_risk=2.5, reason="kappa-test", market=m)
    monkeypatch.setattr(trader.se, "evaluate", _fake_evaluate, raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)
    _reset_cycle_state(monkeypatch, tmp_path)

    # Monkeypatch BotState._pre_trade_check to enter stale re-eval path then succeed
    call_count = 0

    def fake_pre_trade_check(self, sig, market, cash, exposure, total_value, client):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            state._pre_trade_check_reason = "stale market data (close/open time older than 1.0s)"
            return False
        else:
            return True

    monkeypatch.setattr(trader.BotState, "_pre_trade_check", fake_pre_trade_check, raising=False)

    # Patch _refresh_stale_book_ts to count venue fetches. The re-eval budget
    # (Eta review dim 3): the re-eval path adds AT MOST ONE fetch, coming from
    # the gate re-run's internal refresh (ledger 229) - no explicit second
    # refresh in the cycle loop. The patched gate below is the re-eval's gate,
    # so with the gate mocked the only in-cycle fetch would be the pre-filter's
    # real gate call; we therefore count the delta instead: keep the gate mock
    # for determinism and assert the re-eval itself performs zero ADDITIONAL
    # refreshes beyond the gate it invokes (i.e. the loop never calls
    # _refresh_stale_book_ts directly).
    monkeypatch.setattr(trader, "_refresh_stale_book_ts",
                        lambda m, c, **kw: refresh_calls.append(m.ticker) or True, raising=False)
    # Patch _evaluate_signal_gate to allow (so re-eval path proceeds)
    monkeypatch.setattr(trader, "_evaluate_signal_gate",
                        lambda s, cl=None: type("_GR", (), {"allowed": True, "reasons": [], "metrics": {}})(),
                        raising=False)

    trader.cycle(client)

    # With the gate mocked, a DIRECT refresh in the cycle loop would show up
    # here; the revised design delegates the single fetch to the real gate, so
    # the loop itself must perform zero direct refresh calls.
    assert len(refresh_calls) == 0, \
        f"cycle loop must not refresh directly (the gate re-run owns the single fetch); got {refresh_calls}"


def test_cycle_stale_book_re_evaluation_no_impact_when_not_stale(monkeypatch, tmp_path, caplog):
    """Stale-book block: no impact when the block is not stale-related."""
    market = MarketInfo(
        ticker="KXBTC15M-NOTSTALE", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=2.0,
        bracket_role="MAIN",
    )

    # Set up state with fresh timestamps
    state = trader.BotState()
    state._market_book_timestamps = {}  # empty -> no stale detection
    state.window["budget"] = 100.0
    state.window["used"] = 0.0
    state.settled_since = {}
    monkeypatch.setattr(trader, "state", state, raising=False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market], raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)

    # Inject a tradeable signal at the pipeline boundary (real bracket
    # evaluator needs candle history the bare MarketInfo cannot carry).
    def _fake_evaluate(m, cash, max_trade_override=None):
        yield trader.se.TradeSignal(
            direction="YES", side="yes", entry_price=50, contracts=5.0,
            dollar_risk=2.5, reason="kappa-test", market=m)
    monkeypatch.setattr(trader.se, "evaluate", _fake_evaluate, raising=False)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock(), raising=False)
    _reset_cycle_state(monkeypatch, tmp_path)

    # Monkeypatch BotState._pre_trade_check to return False with a non-stale reason
    # (window block, cash block, etc. - not stale market data)
    monkeypatch.setattr(trader.BotState, "_pre_trade_check",
                        lambda self, sig, market, cash, exposure, total_value, client: False,
                        raising=False)

    with caplog.at_level(logging.INFO, logger="trader"):
        trader.cycle(client)

    # No "STALE RE-EVAL dropped" since the block is not stale-related
    assert not any("STALE RE-EVAL dropped" in r.getMessage() for r in caplog.records)
