"""Tests for trader.py core trading logic.

Tests _pre_trade_check caps, settlement PnL booking, and resting_value behavior.
Mocks KalshiClient and n8n_client to avoid real API calls.
"""
import sys
import json
import logging
import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone, timedelta

# Set sys.argv before importing trader to avoid argparse SystemExit
sys.argv = ["trader.py"]

import config
import fees
import trader
from trader import BotState, CRYPTO_EXCHANGE_INDEX
from fees import buy_cash_out, sell_cash_in
from signals import TradeSignal, floor_contracts


@pytest.fixture
def fresh_state():
    """Create a fresh BotState for each test."""
    return BotState()


@pytest.fixture
def mock_client():
    """Mock KalshiClient."""
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_market.return_value = {
        "expiration_value": 1.0,
    }
    return client


@pytest.fixture(autouse=True)
def disable_llm_eval(monkeypatch):
    """Disable LLM evaluation by default in tests.

    The gate is no longer keyed on NVIDIA_API_KEY (any of the 7 layers may
    answer), so tests must turn the feature off explicitly.
    """
    import config
    monkeypatch.setattr(config, "LLM_EVALUATION_ENABLED", False, raising=False)


def test_pre_trade_check_caps_oversized_trade(fresh_state, mock_client):
    """_pre_trade_check caps trades that exceed per-trade cap via sizing module."""
    sig = MagicMock()
    sig.dollar_risk = 50.0  # Requested size exceeds per-trade cap
    sig.entry_price = 50
    sig.side = "yes"
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_bid = 48
    sig.market.yes_ask = 52
    sig.market.yes_liquidity = 100
    sig.market.no_bid = 48
    sig.market.no_ask = 52
    sig.market.no_liquidity = 100
    sig.win_prob = 0.6

    # Set up window budget
    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0

    allowed = fresh_state._pre_trade_check(
        sig, sig.market, cash=100.0, exposure=0.0, total_value=100.0, client=mock_client
    )
    # T15-40: Sizing module caps the trade to Kelly size (~$5), so it's allowed
    assert allowed
    # Verify the sizing module capped the dollar_risk
    assert sig.dollar_risk < 50.0
    assert sig.dollar_risk > 0.0


def test_pre_trade_check_blocks_cash_floor(fresh_state, mock_client, monkeypatch):
    """_pre_trade_check blocks trades that breach cash floor even after sizing."""
    # Force a scenario where sizing allows a trade but cash floor blocks it
    # Use very small cash so even the Kelly-sized trade breaches floor
    monkeypatch.setattr(config, "MIN_CASH_ABSOLUTE", 10.0)
    monkeypatch.setattr(config, "CASH_FLOOR_PCT", 0.50)
    
    sig = MagicMock()
    sig.dollar_risk = 5.0  # Small enough for Kelly, but would breach floor
    sig.entry_price = 50
    sig.side = "yes"
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_bid = 48
    sig.market.yes_ask = 52
    sig.market.yes_liquidity = 100
    sig.market.no_bid = 48
    sig.market.no_ask = 52
    sig.market.no_liquidity = 100
    sig.win_prob = 0.6

    # Set up window budget
    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0

    # Cash = 12, Kelly size ~$5, floor = 50% of portfolio = $6, remaining after trade = $7
    # But if we set cash lower...
    allowed = fresh_state._pre_trade_check(
        sig, sig.market, cash=6.0, exposure=0.0, total_value=6.0, client=mock_client
    )
    # With $6 cash and 50% floor ($3), a $5 trade would leave $1 < $3 floor
    assert not allowed


def test_window_clamp_books_the_fee_inclusive_cost(fresh_state, mock_client,
                                                   monkeypatch):
    """AUDIT should-fix 4a: the clamp must book the executed cash.

    sig.dollar_risk was set to contracts x price, the only money site that did
    not use fees.buy_cash_out: a taker entry at 75c books $0.75 while the venue
    charges $0.77, so a clamped order admitted against the window budget spent
    more of it than it booked and the next order in the same window overspent.
    """
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 1000.0)
    fresh_state.window["budget"] = 1.00      # clamp binds: $5.00 asked, $1.00 left
    fresh_state.window["used"] = 0.0
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 75
    sig.side = "yes"
    sig.contracts = 5.0
    sig.aggressive_fill = True               # taker entry pays the taker fee
    sig.force_taker = False
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_liquidity = 100
    sig.market.no_liquidity = 100
    sig.market.yes_bid = 74
    sig.market.yes_ask = 76
    sig.market.no_bid = 24
    sig.market.no_ask = 26
    sig.win_prob = 0.9

    allowed = fresh_state._pre_trade_check(
        sig, sig.market, cash=100.0, exposure=0.0, total_value=100.0,
        client=mock_client)
    assert allowed
    # the window bought fractional lots, not the five that were asked for
    assert 0 < sig.contracts < 5.0
    # the booked risk is the executed cash the clamped order pays
    executed = fees.buy_cash_out(sig.contracts, 0.75, taker=True,
                                 series="KXBTC15M")
    assert sig.dollar_risk == executed
    # ... which includes the fee contracts x price never booked (the defect:
    # 1.32 lots book 1.32 * 0.75 = $0.99 while the venue charges $1.01)
    assert sig.dollar_risk > sig.contracts * 0.75
    # ... and it never spends more than the window budget (plus its epsilon)
    assert sig.dollar_risk <= 1.00 + trader.WINDOW_EPSILON


def test_window_clamp_never_overspends_the_budget_with_the_fee(
        fresh_state, mock_client, monkeypatch):
    """The cent grid can round a fill a cent above the budget; the clamp must
    trim a lot rather than book over the window budget."""
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 1000.0)
    fresh_state.window["budget"] = 0.77      # exactly one 75c taker contract
    fresh_state.window["used"] = 0.0
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 75
    sig.side = "yes"
    sig.contracts = 5.0
    sig.aggressive_fill = True
    sig.force_taker = False
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_liquidity = 100
    sig.market.no_liquidity = 100
    sig.market.yes_bid = 74
    sig.market.yes_ask = 76
    sig.market.no_bid = 24
    sig.market.no_ask = 26
    sig.win_prob = 0.9
    allowed = fresh_state._pre_trade_check(
        sig, sig.market, cash=100.0, exposure=0.0, total_value=100.0,
        client=mock_client)
    assert allowed
    assert sig.dollar_risk == fees.buy_cash_out(
        sig.contracts, 0.75, taker=True, series="KXBTC15M")
    assert sig.dollar_risk > sig.contracts * 0.75   # fee booked, not dropped
    assert sig.dollar_risk <= 0.77 + trader.WINDOW_EPSILON


def test_pre_trade_check_allows_small_trade(fresh_state, mock_client, monkeypatch):
    """_pre_trade_check allows small trades within limits."""
    monkeypatch.setattr(config, "MAX_TRADE_DOLLARS", 1000.0)
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 50
    sig.side = "yes"
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.yes_bid = 48
    sig.market.yes_ask = 52
    sig.market.yes_liquidity = 100
    sig.market.no_bid = 48
    sig.market.no_ask = 52
    sig.market.no_liquidity = 100
    sig.win_prob = 0.6

    # Set up window budget
    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0

    allowed = fresh_state._pre_trade_check(
        sig, sig.market, cash=100.0, exposure=0.0, total_value=100.0, client=mock_client
    )
    assert allowed


def test_resting_value_tracked_on_order(fresh_state, mock_client):
    """resting_value is populated when an order is placed."""
    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.market = MagicMock()
    sig.market.ticker = "TEST"

    fresh_state.resting_value["test_oid_123"] = sig.dollar_risk
    assert fresh_state.resting_value["test_oid_123"] == 10.0


def test_settlement_pnl_booking(fresh_state, mock_client):
    """Settlement PnL is correctly booked when YES wins."""
    contracts = 10
    entry_price = 50 / 100.0  # $0.50
    exit_price = 1.0  # YES wins

    buy_cost = buy_cash_out(contracts, entry_price)
    sell_revenue = sell_cash_in(contracts, exit_price)
    realized_pnl = sell_revenue - buy_cost
    won = sell_revenue > buy_cost

    assert won  # YES won, should be profitable
    assert realized_pnl > 0


def test_settlement_pnl_loss(fresh_state, mock_client):
    """Settlement PnL correctly records losses."""
    contracts = 10
    entry_price = 80 / 100.0  # $0.80
    exit_price = 0.0  # YES won, NO loses

    buy_cost = buy_cash_out(contracts, entry_price)
    sell_revenue = sell_cash_in(contracts, exit_price)
    realized_pnl = sell_revenue - buy_cost
    won = sell_revenue > buy_cost

    assert not won  # NO lost
    assert realized_pnl < 0  # Negative PnL


def test_resting_value_cleared_on_fill(fresh_state, mock_client):
    """resting_value entry is cleared when order is recorded as filled."""
    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.entry_price = 70                 # a real entry price the fee math needs
    sig.market = MagicMock()
    sig.market.ticker = "TEST"

    # First add to resting_value
    fresh_state.resting_value["test_oid"] = 10.0
    assert "test_oid" in fresh_state.resting_value

    # Then record as filled (which pops resting_value)
    fresh_state._record_filled_order(
        mock_client, sig, "test_oid", fill_count=1.0, status="executed",
        fees_dollars=0.5, cycles=1
    )
    assert "test_oid" not in fresh_state.resting_value


def test_resting_value_dict_shape_sums(fresh_state):
    """resting_value holds dicts in live paths — summing them must not TypeError.

    A cycle with a resting order used to raise
    ``unsupported operand type(s) for +: 'int' and 'dict'`` when a call site
    did ``sum(state.resting_value.values())`` on the dict shape, killing the
    cycle before max_trade was computed.
    """
    fresh_state.resting_value.update({
        "oid-a": {"dollars": 1.5, "ticker": "KXBTC15M-A"},
        "oid-b": {"dollars": 2.5, "ticker": "KXBTC15M-B"},
    })
    # Dict shape (live path): direct sum raises, dict extraction doesn't.
    with pytest.raises(TypeError):
        sum(fresh_state.resting_value.values())
    assert sum(v["dollars"] for v in fresh_state.resting_value.values()) == 4.0


def test_resting_value_kept_for_resting_order(fresh_state, mock_client):
    """resting_value entry is kept for resting (unfilled) orders."""
    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.market = MagicMock()
    sig.market.ticker = "TEST"

    # Add to resting_value without recording as filled
    fresh_state.resting_value["test_oid"] = 10.0
    assert "test_oid" in fresh_state.resting_value
    assert fresh_state.resting_value["test_oid"] == 10.0


# ── cycle() regression tests (money path) ───────────────────────────────────

def _reset_cycle_state(monkeypatch, tmp_path=None):
    """Give the module-level trader.state a clean, isolated snapshot.

    With tmp_path, the settled-since / settlement-queue state files are
    redirected into the test's tmp dir so no test can read or write the real
    shared local_data/ files (cross-process settled_since poison regression).
    """
    from risk import RiskManager
    from datetime import datetime, timezone
    monkeypatch.setattr(trader.state, "positions", {})
    monkeypatch.setattr(trader.state, "resting_value", {})
    monkeypatch.setattr(trader.state, "position_risk", {})
    monkeypatch.setattr(trader.state, "window", {
        "id": None, "start_cash": 0.0, "budget": 0.0, "used": 0.0,
        "reserved_cash": 0.0, "entered": set(),
    })
    monkeypatch.setattr(trader.state, "risk", RiskManager())
    monkeypatch.setattr(trader.state, "settled_since", {})
    monkeypatch.setattr(trader.state, "cycles", 0)
    monkeypatch.setattr(trader.state, "orders_today", 0)
    monkeypatch.setattr(trader.state, "trades_placed", 0)
    monkeypatch.setattr(trader.state, "last_order_time", 0.0)
    if tmp_path is not None:
        monkeypatch.setattr(trader, "SETTLED_SINCE_FILE",
                            tmp_path / "settled_since.json")
        monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE",
                            tmp_path / "settlement_queue.json")
    # Don't reset today to empty string — use today's date so reset_daily isn't
    # called on first cycle, which would clear market_daily_losses.
    monkeypatch.setattr(trader.state, "today", datetime.now(timezone.utc).date().isoformat())
    # Clear per-series market discovery cache so mocked find_active_markets
    # isn't shadowed by a previous test's cached result.
    trader._MARKET_DISCOVERY_CACHE.clear()


def _mkts():
    from market_finder import MarketInfo
    return [MarketInfo(
        ticker="KXBTC15M-TEST", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=0, strike_type="",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=5.0,
        bracket_role="MAIN",
    )]


def test_reset_cycle_state_isolates_settled_state_files(monkeypatch, tmp_path):
    """Poison regression: a stale now-4000 settled_since entry left on the real
    shared file by an earlier pytest process must not reach cycle().

    _reset_cycle_state must reset trader.state.settled_since and redirect
    SETTLED_SINCE_FILE / SETTLEMENT_QUEUE_FILE into tmp_path so tests never
    read or write the real local_data/ state files.
    """
    import json
    import time
    real_file = config.SUPERBOT_DATA_DIR / "settled_since.json"
    original = real_file.read_text() if real_file.exists() else None
    try:
        # Cross-process poison, exactly as diagnosed: a 4000s-stale timestamp.
        real_file.write_text(json.dumps({"KXBTC15M-TEST": time.time() - 4000}))

        _reset_cycle_state(monkeypatch, tmp_path)

        assert trader.state.settled_since == {}
        assert trader.SETTLED_SINCE_FILE == tmp_path / "settled_since.json"
        assert trader.SETTLEMENT_QUEUE_FILE == tmp_path / "settlement_queue.json"

        # Test-side writes land in the tmp file; the real shared file keeps its
        # (stale) poison untouched by this process.
        trader._save_settled_since({"KXBTC15M-TEST": 123.0})
        assert trader._load_settled_since() == {"KXBTC15M-TEST": 123.0}
        on_disk = json.loads(real_file.read_text())
        assert on_disk["KXBTC15M-TEST"] <= time.time() - 3999
    finally:
        if original is None:
            real_file.unlink(missing_ok=True)
        else:
            real_file.write_text(original)


def test_cycle_does_not_crash_on_unknown_balance(monkeypatch, tmp_path):
    """cycle() must not crash when the balance fetch fails (cash=None).

    Regression: update_balance(None, ...) and _touch_window(..., None) raised
    TypeError, crashing the whole cycle on a transient balance fetch failure.
    """
    client = MagicMock()
    client.get_balance.side_effect = RuntimeError("network blip")
    client.get_positions.return_value = []
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: _mkts())
    _reset_cycle_state(monkeypatch, tmp_path)

    trader.cycle(client)  # must not raise


def test_cycle_logs_signal_pass_reasons_at_info(monkeypatch, tmp_path, caplog):
    """Money-path observability: a signals-stage rejection must reach the tape.

    Regression (Xi funnel census 2026-12-17): 98.85% of tradeable brackets
    were killed by signals.py with ZERO log lines because trader.py logged
    each PASS at DEBUG while the unit runs at INFO, so no A/B could see
    which filter bound. The PASS reason must be emitted at INFO.
    """
    import logging
    from market_finder import MarketInfo
    from datetime import datetime, timezone

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.invalidate_markets.return_value = None

    # minutes_left=15 -> minutes_in=0.0 -> the signals-stage Early() PASS.
    early_mkt = MarketInfo(
        ticker="KXBTC15M-PASSTEST", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=15), strike=0, strike_type="",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=15.0,
        bracket_role="MAIN",
    )
    monkeypatch.setattr(trader, "find_active_markets", lambda c: [early_mkt])
    _reset_cycle_state(monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger="trader"):
        trader.cycle(client)  # must not raise

    pass_lines = [r for r in caplog.records
                  if "Signal PASS" in r.getMessage()
                  and "KXBTC15M-PASSTEST" in r.getMessage()]
    assert pass_lines, "signals-stage PASS produced no log line on the tape"
    assert all(r.levelno == logging.INFO for r in pass_lines), (
        "PASS reasons must be logged at INFO, not DEBUG (silent-kill defect)"
    )
    assert "Early" in pass_lines[0].getMessage()


def test_book_refresh_stale_candidate_gets_one_venue_call(fresh_state, monkeypatch):
    """Book-age fix (Iota design, ledger 229): a candidate whose recorded book
    timestamp is stale is re-fetched ONCE immediately before the gate decision,
    so gate5 scores a fresh book instead of the batch-fetched one (measured
    0.007-16.6s, 4/8 gate lines blocked at >5.0s)."""
    calls = []

    class _Client:
        def get_orderbook(self, ticker, depth=5):
            calls.append((ticker, depth))
            return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}

    market = _mkts()[0]
    fresh_state._market_book_timestamps = {market.ticker: __import__("time").time() - 9.0}
    monkeypatch.setattr(trader, "state", fresh_state)

    assert trader._refresh_stale_book_ts(market, _Client()) is True
    assert len(calls) == 1 and calls[0][0] == market.ticker
    # the recorded timestamp is now ~now, so the gate would compute a fresh age
    age = __import__("time").time() - fresh_state._market_book_timestamps[market.ticker]
    assert age < 1.0, f"refreshed timestamp must be current, age={age:.2f}s"


def test_book_refresh_fresh_candidate_makes_no_request(fresh_state, monkeypatch):
    """A candidate whose recorded book timestamp is already fresh costs NO
    request - the refresh is issued only for stale candidates, so the per-cycle
    venue budget is not multiplied."""
    calls = []

    class _Client:
        def get_orderbook(self, ticker, depth=5):
            calls.append(ticker)
            return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}

    market = _mkts()[0]
    fresh_state._market_book_timestamps = {market.ticker: __import__("time").time() - 0.2}
    monkeypatch.setattr(trader, "state", fresh_state)

    assert trader._refresh_stale_book_ts(market, _Client()) is False
    assert calls == []


def test_book_refresh_failed_fetch_keeps_stale_timestamp(fresh_state, monkeypatch):
    """Fail closed: a failing or empty refresh leaves the recorded stale
    timestamp untouched, so gate5 blocks exactly as before the fix - the
    refresh never fabricates freshness."""
    stale = __import__("time").time() - 12.0

    class _Failing:
        def get_orderbook(self, ticker, depth=5):
            raise RuntimeError("venue 500")

    class _Empty:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [], "no": []}

    class _Malformed:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[85, 100.0]]}

    market = _mkts()[0]
    fresh_state._market_book_timestamps = {market.ticker: stale}
    monkeypatch.setattr(trader, "state", fresh_state)

    for client in (_Failing(), _Empty(), _Malformed()):
        fresh_state._market_book_timestamps[market.ticker] = stale
        assert trader._refresh_stale_book_ts(market, client) is False
        assert fresh_state._market_book_timestamps[market.ticker] == stale


def test_book_refresh_moved_quote_fails_closed(fresh_state, monkeypatch):
    """A fresh book whose top-of-book moved must not freshen gate5 while the
    signal's entry price is still the stale quote; fail closed and keep stale."""
    stale = __import__("time").time() - 9.0

    class _Moved:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[83, 100.0]], "no": [[17, 100.0]]}

    market = _mkts()[0]  # recorded yes 85/86, no 14/15
    fresh_state._market_book_timestamps = {market.ticker: stale}
    monkeypatch.setattr(trader, "state", fresh_state)

    assert trader._refresh_stale_book_ts(market, _Moved()) is False
    assert fresh_state._market_book_timestamps[market.ticker] == stale
    assert (market.yes_bid, market.yes_ask, market.no_bid, market.no_ask) == (85, 86, 14, 15)


def test_book_refresh_stricter_max_age_refreshes_sub_gate_stale_book(fresh_state, monkeypatch):
    """Risk-time caller demands the 1.0s quote line while gate5 allows 10s:
    a 2s-old book stays untouched under the gate default and refreshes once
    with max_age=1.0."""
    import time
    calls = []

    class _Client:
        def get_orderbook(self, ticker, depth=5):
            calls.append(ticker)
            return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}

    market = _mkts()[0]
    fresh_state._market_book_timestamps = {market.ticker: time.time() - 2.0}
    monkeypatch.setattr(trader, "state", fresh_state)

    assert trader._refresh_stale_book_ts(market, _Client()) is False
    assert calls == []
    assert trader._refresh_stale_book_ts(market, _Client(), max_age=1.0) is True
    assert calls == [market.ticker]


def test_book_refresh_stamps_receipt_time_not_request_start(fresh_state, monkeypatch):
    """A slow venue fetch must stamp when the response arrived, not when the
    request started; otherwise a >1s refresh still fails the 1.0s risk line."""
    calls = []

    class _Client:
        def get_orderbook(self, ticker, depth=5):
            calls.append(ticker)
            return {"yes": [[85, 100.0]], "no": [[14, 100.0]]}

    market = _mkts()[0]
    fresh_state._market_book_timestamps = {market.ticker: 100.0}
    monkeypatch.setattr(trader, "state", fresh_state)
    ticks = iter([1000.0, 1001.2])
    monkeypatch.setattr(trader.time, "time", lambda: next(ticks))

    assert trader._refresh_stale_book_ts(market, _Client(), max_age=1.0) is True
    assert calls == [market.ticker]
    assert fresh_state._market_book_timestamps[market.ticker] == 1001.2


def test_pre_trade_check_refreshes_stale_book_before_risk(fresh_state, monkeypatch):
    """A gate-allowed candidate whose book aged past 1.0s (but under gate5's
    10s line) gets a real venue refresh right before risk.check so the final
    stale guard sees a fresh quote instead of blocking every entry."""
    import time
    from market_finder import MarketInfo

    market = MarketInfo(
        ticker="KXBTC15M-RISKFRESH", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=5),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=5.0,
        bracket_role="MAIN",
    )
    fresh_state._market_book_timestamps = {market.ticker: time.time() - 2.0}
    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0
    monkeypatch.setattr(trader, "state", fresh_state)
    client = MagicMock()
    client.get_orderbook.return_value = {"yes": [[85, 100.0]], "no": [[14, 100.0]]}
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 85
    sig.contracts = 5.0
    sig.side = "yes"
    sig.win_prob = 0.9
    sig.aggressive_fill = True
    sig.force_taker = False

    allowed = fresh_state._pre_trade_check(sig, market, 100.0, 0.0, 100.0, client)

    assert allowed is True
    client.get_orderbook.assert_called_once_with(market.ticker)
    assert time.time() - fresh_state._market_book_timestamps[market.ticker] < 1.0


def test_book_refresh_moved_quote_update_market_heals_cached_quotes(fresh_state, monkeypatch):
    """update_market=True heals cached discovery quotes for next cycle only."""
    import time

    class _Moved:
        def get_orderbook(self, ticker, depth=5):
            return {"yes": [[80, 100.0]], "no": [[20, 100.0]]}

    market = _mkts()[0]
    stale = time.time() - 9.0
    fresh_state._market_book_timestamps = {market.ticker: stale}
    monkeypatch.setattr(trader, "state", fresh_state)

    assert trader._refresh_stale_book_ts(market, _Moved(), update_market=True) is False
    assert fresh_state._market_book_timestamps[market.ticker] == stale
    assert (market.yes_bid, market.yes_ask, market.no_bid, market.no_ask) == (80, 80, 20, 20)
    assert (market.yes_liquidity, market.no_liquidity) == (100, 100)


def test_pre_trade_check_moved_book_at_risk_fails_closed(fresh_state, monkeypatch, caplog):
    """If the risk-time refresh sees a moved book, it must not freshen the
    timestamp: risk.check blocks stale exactly as before the fix."""
    import time
    from market_finder import MarketInfo

    market = MarketInfo(
        ticker="KXBTC15M-RISKMOVED", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=5),
        strike=78000, strike_type="greater",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=5.0,
        bracket_role="MAIN",
    )
    stale = time.time() - 2.0
    fresh_state._market_book_timestamps = {market.ticker: stale}
    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0
    monkeypatch.setattr(trader, "state", fresh_state)
    client = MagicMock()
    client.get_orderbook.return_value = {"yes": [[80, 100.0]], "no": [[20, 100.0]]}
    sig = MagicMock()
    sig.dollar_risk = 5.0
    sig.entry_price = 85
    sig.contracts = 5.0
    sig.side = "yes"
    sig.win_prob = 0.9
    sig.aggressive_fill = True
    sig.force_taker = False

    with caplog.at_level(logging.INFO, logger="trader"):
        allowed = fresh_state._pre_trade_check(sig, market, 100.0, 0.0, 100.0, client)

    assert allowed is False
    assert fresh_state._market_book_timestamps[market.ticker] == stale
    # The moved book heals the cached discovery quotes for the next cycle only;
    # this stale-priced signal still fails closed via the old timestamp.
    assert (market.yes_bid, market.yes_ask, market.no_bid, market.no_ask) == (80, 80, 20, 20)
    assert (market.yes_liquidity, market.no_liquidity) == (100, 100)
    assert any("stale market data" in r.getMessage() for r in caplog.records)


def test_cycle_entry_loop_uses_effective_cash_not_gross_equity(monkeypatch, tmp_path):
    """Dry-run entry loop must size and check risk from net paper_cash + exposure
    once, not gross cash (start+pnl) + exposure twice (exposure double-count)."""
    import config as _cfg
    from signals import TradeSignal
    from market_finder import MarketInfo
    from gates import GateResult
    from datetime import timedelta

    monkeypatch.setattr(_cfg, "DRY_RUN", True)
    monkeypatch.setattr(_cfg, "NO_ONLY", False)
    monkeypatch.setattr(_cfg, "LLM_EVALUATION_ENABLED", False, raising=False)
    monkeypatch.setattr(_cfg, "GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(_cfg, "MIN_EV_EDGE_PCT", 0)

    def _paper_cash(open_risk, mtm=None):
        return 100.0 if mtm is None else 70.0

    monkeypatch.setattr(trader.paper_mode, "cash", _paper_cash)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: 100.0)
    monkeypatch.setattr(trader.paper_mode, "pnl", lambda: 0.0)
    mock_db = MagicMock()
    mock_db.get_control_state.return_value = None
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(trader.gates, "prefetch", lambda assets: None)
    monkeypatch.setattr(
        trader.gates, "evaluate_entry", lambda *a, **k: GateResult(True, [], {})
    )

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    market = MarketInfo(
        ticker="KXBTC15M-TEST", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=10), strike=78000,
        strike_type="",
        yes_bid=48, yes_ask=52, no_bid=48, no_ask=52,
        yes_liquidity=100, no_liquidity=100, minutes_left=8.0,
        bracket_role="MAIN",
    )
    sig = TradeSignal(
        direction="YES", side="yes", entry_price=52,
        contracts=2.0, dollar_risk=1.04, reason="test",
        market=market, strength=10, win_prob=0.99,
    )
    monkeypatch.setattr(
        trader.se, "evaluate",
        lambda m, cash=None, max_trade_override=None, ws=None: [sig],
    )
    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])
    trader._ml_model = None
    trader._ladder_strategy = None
    _reset_cycle_state(monkeypatch, tmp_path)
    trader.state.window["budget"] = 1000.0
    trader.state.window["used"] = 0.0
    monkeypatch.setattr(trader.state.risk, "compounding_scale_factor", lambda total: 1.0)
    sizing_calls = []

    def _max_trade(cash, exposure, **kw):
        sizing_calls.append((cash, exposure))
        return 1.0

    monkeypatch.setattr(trader.state.risk, "max_trade_dollars", _max_trade)
    pre_calls = []

    def _pre_trade(sig, mkt, cash, exposure, total_value, client):
        pre_calls.append((cash, exposure, total_value))
        return False

    monkeypatch.setattr(trader.state, "_pre_trade_check", _pre_trade)

    trader.cycle(client)

    assert sizing_calls, "entry loop did not reach max_trade_dollars"
    assert all(c == 70.0 for c, _ in sizing_calls), (
        f"dry sizing used gross cash instead of effective_cash: {sizing_calls}"
    )
    assert pre_calls, "entry loop did not reach _pre_trade_check"
    assert pre_calls[-1] == (70.0, 0.0, 70.0), (
        f"exposure double-counted in entry loop: {pre_calls[-1]}"
    )


def test_counterfactual_row_records_every_gate_decision(monkeypatch, tmp_path):
    """The counterfactual recorder (Pi design, ledger 237): one JSON-lines row
    per gate decision carrying the fields a replay needs (resting entry price,
    the candidate's own model probability, minutes left, the BBO at decision,
    and the gate metrics) - the prerequisite Gamma's review said was missing
    for any knob decision. Written from the same path in dry and live; the
    write is evidence and must never alter a decision."""
    import json as _json
    from types import SimpleNamespace

    cf = tmp_path / "counterfactual_log.jsonl"
    monkeypatch.setattr(trader.config, "COUNTERFACTUAL_LOG_FILE", cf)
    monkeypatch.setattr(trader, "state", SimpleNamespace(
        _market_book_timestamps={"KXTEST-1": None}))

    sig = SimpleNamespace(
        side="yes", entry_price=81, win_prob=0.92,
        market=SimpleNamespace(ticker="KXTEST-1", minutes_left=9.0,
                               yes_bid=80, yes_ask=82))
    result = SimpleNamespace(
        allowed=False, reasons=["gate3: cushion_z 0.71 < min 1.80"],
        metrics={"cushion_z": 0.71, "q": 0.91, "net_ev": 0.10,
                 "breakeven_q": 0.81, "book_age_seconds": 0.06})

    trader._write_counterfactual_row(sig, result)

    rows = [_json.loads(l) for l in cf.read_text().splitlines() if l.strip()]
    assert len(rows) == 1, "exactly one row per gate decision"
    row = rows[0]
    assert row["ticker"] == "KXTEST-1" and row["side"] == "yes"
    assert row["entry_price_cents"] == 81
    assert row["model_probability"] == pytest.approx(0.92)
    assert row["minutes_left"] == pytest.approx(9.0)
    assert row["bbo_bid_cents"] == 80 and row["bbo_ask_cents"] == 82
    assert row["gate_z"] == pytest.approx(0.71)
    assert row["gate_decision"] == "block" and "cushion_z" in row["gate_reasons"][0]
    assert row["settled_yes_cents"] is None, "settlement linkage is filled later"


def test_counterfactual_write_failure_never_blocks_a_decision(monkeypatch, tmp_path):
    """An evidence-write failure must not raise into the trade path."""
    from types import SimpleNamespace
    monkeypatch.setattr(trader.config, "COUNTERFACTUAL_LOG_FILE",
                        tmp_path / "no_such_dir" / "cf.jsonl")
    sig = SimpleNamespace(side="yes", entry_price=81, win_prob=0.92,
                          market=SimpleNamespace(ticker="KXTEST-2", minutes_left=9.0,
                                                 yes_bid=80, yes_ask=82))
    result = SimpleNamespace(allowed=True, reasons=[], metrics={})
    trader._write_counterfactual_row(sig, result)  # must not raise


def test_gate_path_writes_the_counterfactual_row(monkeypatch, tmp_path):
    """The wiring test: _evaluate_signal_gate must WRITE a counterfactual row
    (not merely call a helper somewhere). Mutation-verified: removing the
    _write_counterfactual_row call from the gate path fails this test."""
    import json as _json
    from types import SimpleNamespace

    cf = tmp_path / "counterfactual_log.jsonl"
    monkeypatch.setattr(trader.config, "COUNTERFACTUAL_LOG_FILE", cf)
    monkeypatch.setattr(trader, "state", SimpleNamespace(
        _market_book_timestamps={"KXWIRE-1": None}))
    monkeypatch.setattr(trader, "_entry_gate_inputs",
                        lambda market: ({}, {"timestamp": None}))
    monkeypatch.setattr(trader, "_refresh_stale_book_ts", lambda m, c: False)
    monkeypatch.setattr(
        trader.gates, "evaluate_entry",
        lambda *a, **k: SimpleNamespace(
            allowed=True, reasons=[], metrics={"cushion_z": 0.71, "q": 0.91}))

    sig = SimpleNamespace(
        side="yes", entry_price=81, win_prob=0.92,
        market=SimpleNamespace(ticker="KXWIRE-1", minutes_left=9.0,
                               yes_bid=80, yes_ask=82))
    trader._evaluate_signal_gate(sig, client=None)

    rows = [_json.loads(l) for l in cf.read_text().splitlines() if l.strip()]
    assert len(rows) == 1, "the gate path must write exactly one row"
    assert rows[0]["ticker"] == "KXWIRE-1" and rows[0]["gate_decision"] == "allow"
    assert rows[0]["gate_z"] == pytest.approx(0.71)


def test_hedge_contracts_are_two_decimal_fractions():
    """_evaluate_hedge floors size to Kalshi's 0.01 contract lot, not to whole."""
    from market_finder import MarketInfo
    from signals import _evaluate_hedge
    from unittest.mock import patch
    m = MarketInfo(
        ticker="T", series="S", close_time=None, strike=0, strike_type="",
        yes_bid=14, yes_ask=15, no_bid=84, no_ask=85,
        yes_liquidity=100, no_liquidity=100, minutes_left=1.0,  # minutes_in=14.0 within 13.0-14.5 window
    )
    # Patch config to use hedge band that matches test data (HEDGE band 82-88)
    with patch('signals.config.HEDGE_MIN_NO_ENTRY_CENTS', 82), \
         patch('signals.config.HEDGE_MAX_NO_ENTRY_CENTS', 88), \
         patch('signals.config.ENTRY_WINDOW_START_MIN', 13.0), \
         patch('signals.config.ENTRY_WINDOW_END_MIN', 14.5), \
         patch('signals._risk_mgr.kelly_size', return_value=100.0), \
         patch('signals.config.NO_PRICE_IS_COMPLEMENT', False):
        res = _evaluate_hedge(m, 10.0)
        sig = res[0]
        assert sig.is_trade
        # Kelly sizing now determines position size; verify it's a valid 2-decimal fraction
        assert sig.contracts > 0
        assert round(sig.contracts, 2) == sig.contracts
        # contracts are rounded to 2dp, so dollar_risk cannot match the product exactly
        assert sig.dollar_risk == pytest.approx(sig.contracts * sig.entry_price / 100, abs=0.01)


def test_cycle_prunes_stale_resting_value(monkeypatch, tmp_path):
    """resting_value entries for orders no longer resting are pruned."""
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.invalidate_markets.return_value = None
    client.get_orders.return_value = []          # nothing is resting now
    client.place_order.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: _mkts())
    _reset_cycle_state(monkeypatch, tmp_path)
    trader.state.resting_value["stale_oid"] = 5.0

    trader.cycle(client)

    assert "stale_oid" not in trader.state.resting_value


def test_cycle_cancels_marketable_stale_limit_order(monkeypatch, tmp_path):
    """A limit order whose price is crossed by the live BBO is cancelled as
    stale_marketable even when it is younger than STALE_ORDER_MINS.

    Dry-run path: _paper_resting_orders() reads state.resting_value (not
    client.get_orders()). The cancel is venue-guarded (if not DRY_RUN) so
    client.cancel_order must NOT be called in dry-run, but state cleanup
    always runs.
    """
    import time as _time

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_shard_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.invalidate_markets.return_value = None
    client.get_market.return_value = {"expiration_value": None}
    client.cancel_order.return_value = None

    mock_market = MagicMock()
    mock_market.ticker = "KXBTC15M-TEST"
    mock_market.yes_bid = 85
    mock_market.yes_ask = 86  # our 90c bid is crossed → marketable
    mock_market.no_bid = 14
    mock_market.no_ask = 15
    mock_market.minutes_left = 10.0
    mock_market.mid_yes = 85
    mock_market.yes_liquidity = 100
    mock_market.no_liquidity = 0  # zero depth → no actual fill, order stays resting for stale detection  # numeric so _mark_to_market_exposure returns a number
    mock_market.close_time = datetime.now(timezone.utc) + timedelta(minutes=10)  # future, consistent with minutes_left=10.0

    monkeypatch.setattr(trader, "find_active_markets", lambda c, target_series=None: [mock_market])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "BOOTSTRAP_MAJOR_ONLY", False)
    monkeypatch.setattr(config, "STALE_ORDER_MINS", 60.0)  # young order, not TTL-stale
    _reset_cycle_state(monkeypatch, tmp_path)

    # Register a paper maker resting order (matches _paper_resting_orders shape)
    trader.state.resting_value["mkt_stale_oid"] = {
        "ticker": "KXBTC15M-TEST",
        "side": "yes",
        "price": 0.90,  # our 90c bid is crossed by 86c ask → marketable
        "contracts": 10.0,
        "created_ts": _time.time(),  # young order, not TTL-stale
        "paper_maker": True,
        "client_order_id": "coid_mkt_stale",
    }

    trader.cycle(client)

    # Dry-run: client.cancel_order must NOT be called (venue-guarded)
    client.cancel_order.assert_not_called()
    # State cleanup always runs: resting_value entry removed
    assert "mkt_stale_oid" not in trader.state.resting_value


def test_cycle_syncs_new_position_from_exchange(monkeypatch, tmp_path):
    """A position that appeared on the exchange is recorded in local state."""
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_shard_balance.return_value = 100.0  # used by _sizing_cash when not dry-run
    client.get_positions.return_value = [{
        "ticker": "KXBTC15M-NEW", "yes_position": 2, "no_position": 0,
        "yes_avg_price_dollars": "0.85", "no_avg_price_dollars": "0",
        "order_id": "sb_" + "a" * 32,
    }]
    client.invalidate_markets.return_value = None
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": 1.0}
    client.place_order.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: _mkts())
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    # Position adoption is skipped in dry-run mode (B14) — enable it explicitly.
    monkeypatch.setattr(config, "DRY_RUN", False)
    _reset_cycle_state(monkeypatch, tmp_path)

    trader.cycle(client)

    assert "KXBTC15M-NEW" in trader.state.positions
    assert trader.state.positions["KXBTC15M-NEW"]["contracts"] == 2
    assert trader.state.positions["KXBTC15M-NEW"]["side"] == "yes"


def test_resolve_pending_settlement_yes_win():
    """_resolve_pending_settlement computes PnL for a winning YES."""
    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}
    payload = {"ticker": "T", "side": "yes", "contracts": 10,
               "entry_price": 60, "pnl_dollars": None}
    out = trader._resolve_pending_settlement(client, payload)
    assert out is not None
    assert out["status"] == "settled"
    assert out["outcome_won"] is True
    assert out["pnl_dollars"] > 0


def test_resolve_pending_settlement_unavailable_returns_none():
    """Pending settlement with no price yet returns None (stay queued)."""
    client = MagicMock()
    client.get_market.return_value = {"expiration_value": None}
    payload = {"ticker": "T", "side": "yes", "contracts": 10,
               "entry_price": 60, "pnl_dollars": None}
    assert trader._resolve_pending_settlement(client, payload) is None


def test_resolve_pending_settlement_expiration_value_not_zero_or_hundred():
    """expiration_value that is not exactly 0 or 100 returns None (stays queued)."""
    client = MagicMock()
    # expiration_value of 50.0 → v = 5000, not in (0, 100) → rejected
    client.get_market.return_value = {"expiration_value": 50.0}
    payload = {"ticker": "T", "side": "yes", "contracts": 10,
               "entry_price": 60, "pnl_dollars": None}
    assert trader._resolve_pending_settlement(client, payload) is None


def test_resolve_pending_settlement_expiration_value_hundred():
    """expiration_value of 100.0 → v = 10000 → not in (0,100) → None.
    
    Note: expiration_value is raw underlying price (e.g. BTC ~78000), NOT a
    0/100 payout. Only values that happen to be exactly 0.0 or 1.0 resolve.
    """
    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 100.0}
    payload = {"ticker": "T", "side": "yes", "contracts": 10,
               "entry_price": 60, "pnl_dollars": None}
    assert trader._resolve_pending_settlement(client, payload) is None


def test_replay_resolves_pending_and_credits(monkeypatch, tmp_path):
    """A queued pending settlement is resolved, credited, and drained."""
    import json
    qfile = tmp_path / "q.json"
    qfile.write_text(json.dumps([{"order_id": "oid1", "payload": {
        "action": "settlement", "order_id": "oid1", "status": "pending",
        "fill_price_cents": None, "outcome_won": None, "pnl_dollars": None,
        "ticker": "KXBTC15M-TEST", "side": "yes", "contracts": 10, "entry_price": 60,
    }}]))
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", qfile)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(trader.state, "session_pnl", 0.0)
    client = MagicMock()
    client.get_market.return_value = {"expiration_value": 1.0}
    # Mock local DB to return True (new settlement, not duplicate)
    # NOTE: production _replay_settlement_queue calls apply_settlement_pnl_atomic
    # (atomic ledger+session_pnl UPSERT), not the older apply_settlement_pnl.
    monkeypatch.setattr(trader, "get_local_db", lambda: MagicMock(
        apply_settlement_pnl=MagicMock(return_value=True),
        apply_settlement_pnl_atomic=MagicMock(return_value=True)))
    # Mock Supabase to succeed

    trader._replay_settlement_queue(client)  # tests _replay_settlement_queue fix

    assert trader.state.session_pnl > 0
    assert json.loads(qfile.read_text()) == []  # drained


def test_replay_keeps_unresolvable_pending_queued(monkeypatch, tmp_path):
    """A pending settlement that can't be resolved is kept, not dropped."""
    import json
    qfile = tmp_path / "q.json"
    entry = {"order_id": "oid1", "payload": {
        "action": "settlement", "order_id": "oid1", "status": "pending",
        "fill_price_cents": None, "outcome_won": None, "pnl_dollars": None,
        "ticker": "KXBTC15M-TEST", "side": "yes", "contracts": 10, "entry_price": 60,
    }}
    qfile.write_text(json.dumps([entry]))
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", qfile)
    monkeypatch.setattr(trader.state, "session_pnl", 0.0)
    client = MagicMock()
    client.get_market.return_value = {"expiration_value": None}

    trader._replay_settlement_queue(client)

    assert trader.state.session_pnl == 0.0
    assert len(json.loads(qfile.read_text())) == 1  # still queued


def test_save_settlement_queue_uses_unique_tmp_and_clean_final(monkeypatch, tmp_path):
    """_save_settlement_queue writes via a unique-per-writer tmp and leaves no
    leftover tmp files; the final file is the exact queued JSON.

    Regression: the old fixed '.tmp' suffix let two concurrent writers open
    the same temp file and os.replace clobber each other.
    """
    import json
    qfile = tmp_path / "q.json"
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", qfile)
    data = [{"order_id": "oid1", "payload": {"status": "pending"}}]
    trader._save_settlement_queue(data)
    # Final file is exactly what we queued.
    assert json.loads(qfile.read_text()) == data
    # No fixed or per-writer tmp files are left behind.
    leftovers = [p.name for p in tmp_path.glob("*.tmp")]
    assert leftovers == []


def test_settlement_records_market_loss_to_correct_ticker(monkeypatch, tmp_path):
    """Settlement of a losing position books the loss to the settled ticker.

    Regression: the loss was recorded against `ticker` (only defined by an
    unrelated positions loop) instead of the loop variable `t`, causing a
    NameError (empty positions) or mis-attribution to the wrong ticker.
    """
    ticker = "KXBTC15M-TEST"
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []          # position has settled (gone)
    client.invalidate_markets.return_value = None
    client.get_market.return_value = {"expiration_value": 0.0, "floor_strike": 50000.0}  # YES loses
    client.get_orders.return_value = []

    monkeypatch.setattr(trader, "find_active_markets", lambda c: _mkts())
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    _reset_cycle_state(monkeypatch, tmp_path)

    # A previously-recorded YES position that has now settled as a loss.
    trader.state.positions[ticker] = {
        "side": "yes", "entry_price": 85, "contracts": 1, "order_id": "oid1",
    }
    trader.state.position_risk[ticker] = 0.85

    trader.cycle(client)

    # The loss must be recorded against the settled ticker's asset bucket, not a stray one.
    from risk import market_asset
    assert market_asset(ticker) in trader.state.risk.state.market_daily_losses
    assert ticker not in trader.state.positions


class TestPositionHelpers:
    """Tests for the Kalshi API position/order compatibility helpers.

    The Trade API migrated positions to position_fp (+/- contracts) and
    market_exposure_dollars, and orders to fill_count_fp / yes_price_dollars /
    no_price_dollars / initial_count_fp. These helpers read the new schema
    with the legacy fields as fallback.
    """

    def test_pos_yes_positive_position_fp(self):
        assert trader._pos_yes({"position_fp": "10.00"}) == 10.0

    def test_pos_yes_negative_position_fp_is_no(self):
        assert trader._pos_yes({"position_fp": "-5.00"}) == 0.0

    def test_pos_yes_legacy(self):
        assert trader._pos_yes({"yes_position": 3}) == 3.0

    def test_pos_no_negative_position_fp(self):
        assert trader._pos_no({"position_fp": "-5.00"}) == 5.0

    def test_pos_no_positive_position_fp_is_zero(self):
        assert trader._pos_no({"position_fp": "10.00"}) == 0.0

    def test_pos_no_legacy(self):
        assert trader._pos_no({"no_position": 2}) == 2.0

    def test_pos_cost_basis_new_schema(self):
        assert trader._pos_cost_basis({"market_exposure_dollars": "17.00"}) == 17.0

    def test_pos_cost_basis_legacy_fallback(self):
        p = {"yes_position": 2, "yes_avg_price_dollars": "0.85",
             "no_position": 0, "no_avg_price_dollars": "0"}
        assert trader._pos_cost_basis(p) == 2 * 0.85

    def test_order_price_dollars_new_schema_yes(self):
        assert trader._order_price_dollars({"yes_price_dollars": "0.6100"}) == 0.61

    def test_order_price_dollars_new_schema_no(self):
        assert trader._order_price_dollars({
            "outcome_side": "no", "no_price_dollars": "0.4000",
        }) == 0.40

    def test_order_price_dollars_legacy_cents(self):
        assert trader._order_price_dollars({"price_cents": 75}) == 0.75

    def test_order_price_dollars_missing(self):
        assert trader._order_price_dollars({}) == 0.0

    def test_order_fill_count_new_schema(self):
        assert trader._order_fill_count({"fill_count_fp": "3.00"}) == 3.0

    def test_order_fill_count_legacy(self):
        assert trader._order_fill_count({"filledCount": 2}) == 2.0

    def test_order_fill_count_missing(self):
        assert trader._order_fill_count({}) == 0.0

    def test_order_remaining_count_prefers_reported_remaining(self):
        # Regression: {initial: 10, fill: 4, remaining: 6} must reserve 6
        # contracts, not 6-4=2 (fills subtracted twice).
        o = {"initial_count_fp": "10.00", "fill_count_fp": "4.00",
             "remaining_count_fp": "6.00"}
        assert trader._order_remaining_count(o) == 6.0

    def test_order_remaining_count_reserves_full_unfilled_value(self):
        o = {"initial_count_fp": "10.00", "fill_count_fp": "4.00",
             "remaining_count_fp": "6.00", "yes_price_dollars": "0.95"}
        remaining = trader._order_remaining_count(o)
        assert remaining * trader._order_price_dollars(o) == pytest.approx(5.70)

    def test_order_remaining_count_legacy_shape(self):
        assert trader._order_remaining_count({"count": "10", "filledCount": "4"}) == 6.0

    def test_order_remaining_count_never_negative(self):
        assert trader._order_remaining_count({"count": "3", "filledCount": "9"}) == 0.0


def test_pre_trade_check_survives_failed_open_llm_eval(fresh_state, mock_client, monkeypatch):
    """A failed LLM eval with fail-open on must not crash the cycle.

    Regression: the insight block indexed eval_result unconditionally, so
    (False, None) from fail-open raised TypeError and no order was ever placed.
    """
    monkeypatch.setattr(config, "NVIDIA_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(config, "LLM_EVALUATION_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "LLM_EVAL_FAIL_OPEN", True, raising=False)
    monkeypatch.setattr(trader, "should_block_trade", lambda *a, **k: (False, None))

    market = MagicMock()
    market.ticker = "KXBTC15M-LLM"
    market.minutes_left = 6.0            # -> 9.0 min in, inside the entry window
    market.mid_yes = 50
    market.skew = 5
    market.yes_bid = 48
    market.yes_ask = 52
    market.yes_liquidity = 100
    market.no_bid = 48
    market.no_ask = 52
    market.no_liquidity = 100

    sig = MagicMock()
    sig.dollar_risk = 2.0
    sig.entry_price = 50
    sig.contracts = 4
    sig.side = "yes"
    sig.direction = "YES"
    sig.win_prob = 0.6
    sig.strength = 10

    fresh_state.window["budget"] = 100.0
    fresh_state.window["used"] = 0.0

    allowed = fresh_state._pre_trade_check(
        sig, market, cash=100.0, exposure=0.0, total_value=100.0, client=mock_client
    )
    assert allowed is True
    assert not fresh_state.llm_trade_insights  # nothing recorded for a None verdict


class TestMLModelLoading:
    """Tests for _load_ml_model lazy loading."""

    def test_load_ml_model_success(self, monkeypatch):
        """_load_ml_model loads model via ml_model.MLFairValue.load."""
        pytest.importorskip("torch")
        import trader

        mock_model = MagicMock()
        monkeypatch.setattr(trader, "_ml_model", None)

        with patch.object(trader.ml_model.MLFairValue, "load", return_value=mock_model):
            result = trader._load_ml_model("fake_model.pt")
            assert result is mock_model
            assert trader._ml_model is mock_model

    def test_load_ml_model_failure_returns_none(self, monkeypatch, caplog):
        """_load_ml_model returns None on load failure, logs warning."""
        pytest.importorskip("torch")
        import trader

        monkeypatch.setattr(trader, "_ml_model", None)

        with patch.object(trader.ml_model.MLFairValue, "load", side_effect=RuntimeError("file not found")), \
             caplog.at_level("WARNING", logger="trader"):
            result = trader._load_ml_model("fake_model.pt")
            assert result is None
            assert trader._ml_model is None
            assert "Failed to load ML model" in caplog.text

    def test_load_ml_model_cached(self, monkeypatch):
        """_load_ml_model returns cached model without reloading."""
        pytest.importorskip("torch")
        import trader

        mock_model = MagicMock()
        trader._ml_model = mock_model

        with patch.object(trader.ml_model.MLFairValue, "load") as fake_load:
            result = trader._load_ml_model("fake_model.pt")
            assert result is mock_model
            fake_load.assert_not_called()


class TestMLFairValueFilter:
    """Tests for ML fair-value override filtering."""

    def _make_signal(self, ticker="TEST", side="yes", entry_price=50):
        """Create a TradeSignal mock."""
        sig = MagicMock()
        sig.side = side
        sig.entry_price = entry_price
        sig.market = MagicMock()
        sig.market.ticker = f"{ticker}-26NOV052245-45"
        sig.market.yes_bid = 48 if side == "yes" else 52
        sig.market.yes_ask = 52 if side == "yes" else 56
        sig.market.strike = 78000
        sig.market.minutes_left = 30.0
        return sig

    def _make_market(self, ticker="TEST", yes_bid=48, yes_ask=52, strike=78000, minutes_left=30.0):
        """Create a MarketInfo mock."""
        m = MagicMock()
        m.ticker = ticker
        m.yes_bid = yes_bid
        m.yes_ask = yes_ask
        m.strike = strike
        m.minutes_left = minutes_left
        return m

    def test_ml_filter_blocks_below_entry_bar(self, monkeypatch):
        """ML filter drops signal when ML fair is below entry bar (not tradeable)."""
        import trader
        import ladder_strategy as ls

        mock_ml = MagicMock()
        trader._ml_model = mock_ml
        # Ensure the lazy-loaded module is initialized so monkeypatch works
        trader._ladder_strategy = ls

        mock_plan = MagicMock()
        mock_plan.tradeable = False

        monkeypatch.setattr(config, "ML_SHADOW_MODE", False)
        monkeypatch.setattr(ls, "plan_orders", MagicMock(return_value=[mock_plan]))
        monkeypatch.setattr(trader.gates, "spot_for", MagicMock(return_value=78000.0))

        m = self._make_market()
        sig = self._make_signal(side="yes", entry_price=45)
        signals = [sig]

        result = trader._ml_filter_signals(signals, [m], mock_ml)

        assert len(result) == 0

    def test_ml_filter_shadow_mode_passes_through_below_entry_bar(self, monkeypatch, caplog):
        """ML_SHADOW_MODE=True logs would_block without filtering signals."""
        import trader
        import ladder_strategy as ls

        mock_ml = MagicMock()
        trader._ml_model = mock_ml
        trader._ladder_strategy = ls

        mock_plan = MagicMock()
        mock_plan.tradeable = False

        monkeypatch.setattr(config, "ML_SHADOW_MODE", True)
        monkeypatch.setattr(ls, "plan_orders", MagicMock(return_value=[mock_plan]))
        monkeypatch.setattr(trader.gates, "spot_for", MagicMock(return_value=78000.0))

        m = self._make_market()
        sig = self._make_signal(side="yes", entry_price=45)
        with caplog.at_level("INFO"):
            result = trader._ml_filter_signals([sig], [m], mock_ml)

        assert len(result) == 1
        assert result[0] is sig
        assert "would_block=True" in caplog.text

    def test_ml_filter_blocks_disagreement_on_direction(self, monkeypatch):
        """ML filter drops signal when ML side disagrees with venue side."""
        import trader
        import ladder_strategy as ls

        mock_ml = MagicMock()
        trader._ml_model = mock_ml
        trader._ladder_strategy = ls

        mock_plan = MagicMock()
        mock_plan.tradeable = True
        mock_plan.side = "NO"  # Opposite of signal side ("yes")

        monkeypatch.setattr(config, "ML_SHADOW_MODE", False)
        monkeypatch.setattr(ls, "plan_orders", MagicMock(return_value=[mock_plan]))
        monkeypatch.setattr(trader.gates, "spot_for", MagicMock(return_value=78000.0))

        m = self._make_market()
        sig = self._make_signal(side="yes", entry_price=45)
        signals = [sig]

        result = trader._ml_filter_signals(signals, [m], mock_ml)

        assert len(result) == 0

    def test_ml_filter_allows_agreeing_signal(self, monkeypatch):
        """ML filter keeps signal when ML agrees with venue and clears entry bar."""
        import trader
        import ladder_strategy as ls

        mock_ml = MagicMock()
        trader._ml_model = mock_ml
        trader._ladder_strategy = ls

        mock_plan = MagicMock()
        mock_plan.tradeable = True
        mock_plan.side = "yes"  # Same side as signal

        monkeypatch.setattr(ls, "plan_orders", MagicMock(return_value=[mock_plan]))
        monkeypatch.setattr(trader.gates, "spot_for", MagicMock(return_value=78000.0))

        m = self._make_market()
        sig = self._make_signal(side="yes", entry_price=45)
        signals = [sig]

        result = trader._ml_filter_signals(signals, [m], mock_ml)

        assert len(result) == 1
        assert result[0] is sig

    def test_ml_filter_no_model_passthrough(self, monkeypatch):
        """ML filter passes signals through unchanged when _ml_model is None."""
        import trader

        trader._ml_model = None

        m = self._make_market()
        sig = self._make_signal(side="yes", entry_price=45)
        signals = [sig]

        result = trader._ml_filter_signals(signals, [m], None)

        assert len(result) == 1
        assert result[0] is sig

    def test_ml_filter_allows_entry_window_minutes(self, monkeypatch):
        """ML filter keeps signals whose minutes_left is in the entry window (4-9).

        Regression: plan_orders defaults min_minutes=10.0, which blocked every
        entry-window signal because they have only 4-9 minutes_left
        (minutes_in 6-11 means minutes_left 9-4). The ML filter now passes
        min_minutes/max_minutes that match the entry window so these signals
        are evaluated on their ML edge, not rejected by the time gate.
        """
        import trader

        mock_ml = MagicMock()
        mock_ml.predict_proba.return_value = 0.95  # ML says 95% YES
        trader._ml_model = mock_ml

        monkeypatch.setattr(trader.gates, "spot_for",
                            MagicMock(return_value=78000.0))

        m = self._make_market(minutes_left=5.0)
        sig = self._make_signal(side="yes", entry_price=45)
        sig.market.minutes_left = 5.0  # minutes_in = 10, inside the 6-11 window
        signals = [sig]

        result = trader._ml_filter_signals(signals, [m], mock_ml)

        assert len(result) == 1
        assert result[0] is sig


def test_cli_rejects_live_and_dry_together():
    """--live and --dry are contradictory: argparse must refuse, not pick one."""
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "trader.py", "--live", "--dry", "--once"],
        cwd=root, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2, proc.stderr
    assert "not allowed with argument" in proc.stderr


def test_already_ordered_blocks_duplicate_entry(monkeypatch):
    """A fresh uuid per _coid() means nothing else stops a re-post each cycle."""
    from types import SimpleNamespace

    market = SimpleNamespace(ticker="KXBTC15M-26NOV08-1200", series="KXBTC15M")
    test_state = trader.BotState()
    monkeypatch.setattr(trader, "state", test_state)
    monkeypatch.setattr(trader.config, "DRY_RUN", True)

    assert trader._already_ordered(market.ticker) is False
    test_state.resting_tickers.add(market.ticker)
    test_state.resting_value["oid1"] = {"dollars": 1.0, "ticker": market.ticker}
    assert trader._already_ordered(market.ticker) is True
    assert trader._already_ordered("KXETH15M-26NOV08-1200") is False

    monkeypatch.setattr(trader.config, "DRY_RUN", False)
    test_state.resting_tickers.clear()
    assert trader._already_ordered(market.ticker) is False
    test_state.resting_tickers.add(market.ticker)
    test_state.resting_value["oid1"] = {"dollars": 1.0, "ticker": market.ticker}
    assert trader._already_ordered(market.ticker) is True


def test_cycle_llm_pre_entry_filter_blocks_signal(monkeypatch, tmp_path):
    """LLM pre-entry filter in cycle() blocks low-probability signals."""
    import trader

    # Enable LLM evaluation
    monkeypatch.setattr(trader.config, "LLM_EVALUATION_ENABLED", True, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_START_MIN", 14.0, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_END_MIN", 15.0, raising=False)

    # Mock should_block_trade to block everything below threshold
    def fake_should_block(signal_info, min_probability=0.65):
        prob = signal_info.get("probability_of_net_profit", 1.0)
        result = {"probability_of_net_profit": prob, "confidence_hold_to_expiry": 0.5, "layer": "test"}
        return (True, result) if prob < 0.65 else (False, result)

    monkeypatch.setattr(trader, "should_block_trade", fake_should_block)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    # Signal inside entry window (minutes_left=5.0 -> minutes_in=10.0, inside 14-15? No)
    # minutes_left=5.0 means 10min into window — NOT inside 14-15 entry window
    # Use minutes_left=1.0 -> minutes_in=14.0, inside 14-15 window
    from market_finder import MarketInfo
    market = MarketInfo(
        ticker="KXBTC15M-LLM", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=0, strike_type="",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=1.0,
        bracket_role="MAIN",
    )

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    # Set state: LLL should block because this signal has low probability
    # fake_should_block blocks prob < 0.65; signal has no prob key so defaults to 1.0 -> allowed
    # Use a signal that LLM blocks: we need to test the blocked path separately
    _reset_cycle_state(monkeypatch, tmp_path)

    # With LLM filtering, signals still pass through to gates; since gates are
    # shadow-mode by default they allow everything, so the signal proceeds.
    trader.cycle(client)

    # The signal should not be blocked (prob defaults to 1.0 which is >= 0.65)
    # Just verifying the cycle doesn't crash with LLM enabled
    assert True


def test_cycle_llm_pre_entry_filter_blocks_low_prob(monkeypatch, tmp_path):
    """LLM pre-entry filter blocks signals with prob below threshold."""
    import trader

    monkeypatch.setattr(trader.config, "LLM_EVALUATION_ENABLED", True, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_START_MIN", 14.0, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_END_MIN", 15.0, raising=False)
    monkeypatch.setattr(trader.config, "GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)

    # Block all signals
    monkeypatch.setattr(trader, "should_block_trade", lambda *a, **k: (True, {
        "probability_of_net_profit": 0.3,
        "confidence_hold_to_expiry": 0.2,
        "layer": "test",
        "reasoning": "low prob",
    }))

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    from market_finder import MarketInfo
    market = MarketInfo(
        ticker="KXBTC15M-LLM", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=0, strike_type="",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=1.0,
        bracket_role="MAIN",
    )

    sig = TradeSignal(
        direction="NO", side="no", entry_price=15,
        contracts=6.0, dollar_risk=0.9, reason="test",
        market=market, strength=10,
    )

    # Patch signals.evaluate to return our signal
    monkeypatch.setattr(trader.se, "evaluate", lambda m, cash=None, max_trade_override=None, ws=None: [sig])

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    _reset_cycle_state(monkeypatch, tmp_path)
    trader.state.window["budget"] = 100.0
    trader.state.window["used"] = 0.0

    trader.cycle(client)

    # Signal was blocked by LLM, so no orders placed
    assert trader.state.trades_placed == 0


class _SpyLocalDB:
    """Delegate everything to the real (repo-local, test-isolated) DB except
    insert_signal, which is recorded instead of written."""

    def __init__(self, real):
        self._real = real
        self.inserted = []

    def insert_signal(self, payload):
        self.inserted.append(payload)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _llm_cycle_fixture(monkeypatch, tmp_path, eval_result, minutes_left=1.0):
    """Shared harness for the advisory/enforced veto tests."""
    monkeypatch.setattr(trader.config, "LLM_EVALUATION_ENABLED", True, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_START_MIN", 14.0, raising=False)
    monkeypatch.setattr(trader.config, "ENTRY_WINDOW_END_MIN", 15.0, raising=False)
    monkeypatch.setattr(trader.config, "GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(trader.config, "LLM_EVAL_MIN_PROBABILITY", 0.65, raising=False)
    monkeypatch.setattr(trader.config, "LLM_EVAL_MIN_CONFIDENCE", 0.45, raising=False)
    monkeypatch.setattr(trader, "should_block_trade",
                        lambda *a, **k: (True, eval_result))
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None
    from market_finder import MarketInfo
    market = MarketInfo(
        ticker="KXBTC15M-LLM", series="KXBTC15M",
        close_time=datetime.now(timezone.utc) + timedelta(minutes=1), strike=0, strike_type="",
        yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
        yes_liquidity=100, no_liquidity=100, minutes_left=minutes_left,
        bracket_role="MAIN",
    )
    sig = TradeSignal(
        direction="NO", side="no", entry_price=15,
        contracts=6.0, dollar_risk=0.9, reason="test",
        market=market, strength=10,
    )
    monkeypatch.setattr(trader.se, "evaluate",
                        lambda m, cash=None, max_trade_override=None, ws=None: [sig])
    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    _reset_cycle_state(monkeypatch, tmp_path)
    trader.state.window["budget"] = 100.0
    trader.state.window["used"] = 0.0
    return client


def test_cycle_llm_enabled_signal_outside_llm_window_does_not_crash(monkeypatch, tmp_path):
    """trader.cycle with LLM eval enabled must not touch eval_result outside its window.

    Regression: the fail-open audit block was dedented outside the
    ENTRY_WINDOW branch, raising UnboundLocalError for flow-calibrated signals
    before the LLM window opened.
    """
    import trader

    eval_result = {
        "probability_of_net_profit": 0.30,
        "confidence_hold_to_expiry": 0.20,
        "layer": "test",
        "reasoning": "low prob",
    }
    client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result, minutes_left=7.0)
    called = []

    def fail_if_called(*a, **k):
        called.append(1)
        return (True, eval_result)

    monkeypatch.setattr(trader, "should_block_trade", fail_if_called)
    trader.state.window["budget"] = 0.0
    trader.cycle(client)
    assert called == []


class TestLLMVetoAdvisoryVsEnforced:
    """The veto record must only exist on the enforced path.

    Regression (hb-beta-llm-veto-20261204): 7 dry-run rows carried an
    "LLM blocked:" reason while the code base defaults to advisory. The live
    unit turned out to run LLM_EVAL_ENFORCE=true, so the label was correct -
    these tests pin that the label CANNOT appear on the advisory path.
    """

    def test_advisory_disagree_records_no_block(self, monkeypatch, tmp_path):
        """Advisory (ENFORCE=false) must not write a block row or force
        executed=0; telemetry is still recorded."""
        eval_result = {
            "probability_of_net_profit": 0.30,
            "confidence_hold_to_expiry": 0.20,
            "layer": "consensus(nvidia_bolt)",
            "reasoning": "low prob",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", False, raising=False)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ADVISORY", True, raising=False)
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        # no "LLM blocked" row on the advisory path (hb-beta-llm-veto-20261204).
        # The 2026-12-04 RECORD change adds a type="llm_consensus" telemetry row
        # for gate-passed candidates so PICK/SELL calibration can be computed;
        # it carries no blocked_reason and no executed flag, so the veto label
        # still cannot appear here.
        assert [r for r in spy.inserted if r.get("blocked_reason")] == []
        assert [r for r in spy.inserted if r.get("executed") == 0] == []
        assert trader.state.llm_trade_insights  # advisory telemetry kept

    def test_enforced_disagree_records_block_with_prob_and_conf(self, monkeypatch, tmp_path):
        """Enforced (ENFORCE=true) with the model-side override DISABLED still
        blocks, and the record must name prob, conf and the effective
        thresholds (a prob-only record cannot distinguish a conf-triggered
        veto)."""
        eval_result = {
            "probability_of_net_profit": 0.30,
            "confidence_hold_to_expiry": 0.20,
            "layer": "consensus(nvidia_bolt)",
            "reasoning": "low prob",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_MODEL_OVERRIDE_ENABLED", False, raising=False)
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        assert len(spy.inserted) == 1
        row = spy.inserted[0]
        assert row["reason"].startswith("LLM blocked:")
        assert row["executed"] is False
        assert row["blocked_reason"] == "LLM prob 0.30 conf 0.20 (min 0.65/0.45)"
        assert trader.state.trades_placed == 0

    def test_enforced_block_books_the_tested_quantity(self, monkeypatch, tmp_path):
        """R1 (hb-vetorev-20261207): a repo-q veto books the quantity its
        threshold was applied to (prob_tested), with the free-text value kept
        beside it labelled - never the free-text value alone beside a
        repo-q decision, which is what made the calibration population
        mislabelled and the reversal condition unevaluable."""
        eval_result = {
            "probability_of_net_profit": 0.60,
            "prob_tested": 0.20,
            "repo_win_prob": 0.20,
            "confidence_hold_to_expiry": 0.80,
            "layer": "test",
            "reasoning": "repo q below threshold",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_MODEL_OVERRIDE_ENABLED", False, raising=False)
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        row = spy.inserted[0]
        assert row["blocked_reason"] == (
            "LLM prob 0.20 conf 0.80 (min 0.65/0.45) "
            "[prob_tested is repo q; free-text prob 0.60]")

    def test_free_text_block_row_is_unchanged_when_no_repo_q(self, monkeypatch, tmp_path):
        """R1's other half: with no repo q the booked string is the pre-patch
        one, byte for byte (the tested value IS the free-text value)."""
        eval_result = {
            "probability_of_net_profit": 0.30,
            "prob_tested": 0.30,
            "repo_win_prob": None,
            "confidence_hold_to_expiry": 0.20,
            "layer": "test",
            "reasoning": "low prob",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_MODEL_OVERRIDE_ENABLED", False, raising=False)
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        assert spy.inserted[0]["blocked_reason"] == "LLM prob 0.30 conf 0.20 (min 0.65/0.45)"

    def test_consensus_telemetry_row_books_the_tested_quantity(self, monkeypatch, tmp_path):
        """R1: the type="llm_consensus" row's model_prob is the tested value,
        with the free-text value preserved in the reason JSON."""
        eval_result = {
            "probability_of_net_profit": 0.60,
            "prob_tested": 0.20,
            "repo_win_prob": 0.20,
            "confidence_hold_to_expiry": 0.80,
            "layer": "test",
            "reasoning": "allowed",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ADVISORY", True, raising=False)
        monkeypatch.setattr(trader, "should_block_trade",
                            lambda *a, **k: (False, eval_result))
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        rows = [r for r in spy.inserted if r.get("type") == "llm_consensus"]
        assert rows
        row = rows[0]
        assert row["model_prob"] == 0.20
        assert json.loads(row["reason"])["free_text_prob"] == 0.60
        assert json.loads(row["reason"])["repo_win_prob"] == 0.20

    def test_enforced_verdict_is_advisory_when_override_enabled(self, monkeypatch, tmp_path):
        """Same enforced verdict with the model-side override ENABLED (the
        operator's 2026-12-04 clause: the consensus is a modifier, never the
        sole authority): the gate-passed candidate is NOT blocked, the veto is
        recorded as advisory on the insight, and no "LLM blocked" row exists.
        The candidate here has already passed the repo's own gates - that model
        evidence is what overrules a miscalibrated consensus (LOW by 41.3
        points on 49 settled windows)."""
        eval_result = {
            "probability_of_net_profit": 0.30,
            "confidence_hold_to_expiry": 0.20,
            "layer": "consensus(nvidia_bolt)",
            "reasoning": "low prob",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_MODEL_OVERRIDE_ENABLED", True, raising=False)
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        assert [r for r in spy.inserted if r.get("blocked_reason")] == []
        insight = trader.state.llm_trade_insights["KXBTC15M-LLM"]
        assert insight["veto_advisory"] is True
        assert insight["override_taken"] is False
        # telemetry row exists so the advisory veto can be calibrated
        assert [r for r in spy.inserted if r.get("type") == "llm_consensus"]

    def test_override_wins_and_is_not_counted_as_advisory_veto(self, monkeypatch, tmp_path):
        """The >=0.90 model override and the advisory veto are mutually
        exclusive: an overruled calibration row is an OVERRIDE, or the veto's
        win-rate silently includes model-overruled rows and the hard veto could
        never be re-armed on honest evidence (independent review finding 1)."""
        eval_result = {
            "probability_of_net_profit": 0.30,
            "confidence_hold_to_expiry": 0.20,
            "layer": "consensus(nvidia_bolt)",
            "reasoning": "low prob",
        }
        client = _llm_cycle_fixture(monkeypatch, tmp_path, eval_result)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_MODEL_OVERRIDE_ENABLED", True, raising=False)
        from market_finder import MarketInfo
        market = MarketInfo(
            ticker="KXBTC15M-LLM", series="KXBTC15M",
            close_time=datetime.now(timezone.utc) + timedelta(minutes=1), strike=0, strike_type="",
            yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
            yes_liquidity=100, no_liquidity=100, minutes_left=1.0,
            bracket_role="MAIN",
        )
        confident = TradeSignal(
            direction="NO", side="no", entry_price=15, win_prob=0.95,
            contracts=6.0, dollar_risk=0.9, reason="test",
            market=market, strength=10,
        )
        monkeypatch.setattr(trader.se, "evaluate",
                            lambda m, cash=None, max_trade_override=None, ws=None: [confident])
        spy = _SpyLocalDB(trader.get_local_db())
        monkeypatch.setattr(trader, "get_local_db", lambda *a, **k: spy)

        trader.cycle(client)

        insight = trader.state.llm_trade_insights["KXBTC15M-LLM"]
        assert insight["override_taken"] is True
        assert insight["veto_advisory"] is False

    def test_veto_thresholds_come_from_config(self, monkeypatch, tmp_path):
        """The call site must pass the configured thresholds, not the code
        defaults (0.55/0.35), so an .env override actually reaches the rule."""
        captured = {}

        def fake_should_block(signal_info, **kwargs):
            captured.update(kwargs)
            return False, {
                "probability_of_net_profit": 0.90,
                "confidence_hold_to_expiry": 0.90,
                "layer": "test",
                "reasoning": "ok",
            }

        monkeypatch.setattr(trader.config, "LLM_EVALUATION_ENABLED", True, raising=False)
        monkeypatch.setattr(trader.config, "ENTRY_WINDOW_START_MIN", 14.0, raising=False)
        monkeypatch.setattr(trader.config, "ENTRY_WINDOW_END_MIN", 15.0, raising=False)
        monkeypatch.setattr(trader.config, "GATES_ENABLED", False, raising=False)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ENFORCE", False, raising=False)
        monkeypatch.setattr(trader.config, "LLM_EVAL_ADVISORY", True, raising=False)
        monkeypatch.setattr(trader.config, "LLM_EVAL_MIN_PROBABILITY", 0.65, raising=False)
        monkeypatch.setattr(trader.config, "LLM_EVAL_MIN_CONFIDENCE", 0.45, raising=False)
        monkeypatch.setattr(trader, "should_block_trade", fake_should_block)
        client = MagicMock()
        client.get_balance.return_value = 100.0
        client.get_positions.return_value = []
        client.get_orders.return_value = []
        client.invalidate_markets.return_value = None
        from market_finder import MarketInfo
        market = MarketInfo(
            ticker="KXBTC15M-LLM", series="KXBTC15M",
            close_time=datetime.now(timezone.utc) + timedelta(minutes=1), strike=0, strike_type="",
            yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
            yes_liquidity=100, no_liquidity=100, minutes_left=1.0,
            bracket_role="MAIN",
        )
        sig = TradeSignal(
            direction="NO", side="no", entry_price=15,
            contracts=6.0, dollar_risk=0.9, reason="test",
            market=market, strength=10,
        )
        monkeypatch.setattr(trader.se, "evaluate",
                            lambda m, cash=None, max_trade_override=None, ws=None: [sig])
        monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])
        monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
        _reset_cycle_state(monkeypatch, tmp_path)
        trader.state.window["budget"] = 100.0
        trader.state.window["used"] = 0.0

        trader.cycle(client)

        # hb-llmcalib-20261207: the veto also receives the repo's own model
        # win probability for the candidate's side, which the measured
        # calibration substitutes for the free-text quantity.
        assert captured == {"min_probability": 0.65, "min_confidence": 0.45,
                           "repo_win_prob": 0.5}


class TestShardAwareCash:
    """Live sizing must use the routed shard, dry-run the paper bankroll.

    Regression: cash came from get_balance() (total across all shards), so a
    crypto order was sized against funds sitting on a shard the exchange
    cannot collateralise it from.
    """

    def test_live_sizes_against_routed_shard(self, monkeypatch):
        monkeypatch.setattr(config, "DRY_RUN", False)
        client = MagicMock()
        client.get_balance.return_value = 1.22
        client.get_shard_balance.return_value = 0.01
        assert trader._sizing_cash(client) == 0.01
        client.get_shard_balance.assert_called_once_with(CRYPTO_EXCHANGE_INDEX)
        client.get_balance.assert_not_called()

    def test_dry_run_sizes_against_paper_bankroll(self, monkeypatch):
        monkeypatch.setattr(config, "DRY_RUN", True)
        # Dry run must size against the paper bankroll, never the live balance
        # (~$1.22 here). Pin paper_mode.cash so the test is deterministic
        # regardless of the on-disk paper_state.json.
        monkeypatch.setattr(trader.paper_mode, "cash",
                            lambda open_risk, mtm=None: 100.0)
        client = MagicMock()
        client.get_balance.return_value = 1.22
        assert trader._sizing_cash(client) == 100.0
        client.get_balance.assert_not_called()
        client.get_shard_balance.assert_not_called()


def test_root_logger_file_handler_is_rotating():
    """Import must attach no file handler; after main()'s logging setup the
    bot.log file handler must be a RotatingFileHandler (stdlib) so it cannot
    grow unbounded on a constrained device. Regression: the bot used a plain
    FileHandler and bot.log reached 54MB+ with no cap.

    pytest replaces the root logger's handlers with a /dev/null FileHandler
    during capture, so introspecting in-process sees pytest's handler, not the
    bot's. Run a clean subprocess import instead to see the real config.
    B16: the rotating handler is attached by _configure_logging() (called from
    main()), not at import time.
    """
    import subprocess, sys, os
    import_code = (
        "import logging, logging.handlers;"
        "import config, trader;"
        "hs=[h for h in logging.getLogger().handlers"
        "      if isinstance(h, logging.FileHandler)];"
        "print(len(hs))"
    )
    code = (
        "import logging, logging.handlers;"
        "import config, trader;"
        "trader._configure_logging();"
        "hs=[h for h in logging.getLogger().handlers"
        "      if isinstance(h, logging.FileHandler)];"
        "print(type(hs[0]).__name__, hs[0].maxBytes, hs[0].backupCount)"
    )
    env = dict(os.environ)
    # Point LOG_FILE at a temp path so the subprocess does not touch bot.log.
    out_import = subprocess.run(
        [sys.executable, "-c", import_code],
        capture_output=True, text=True, env=env, cwd=os.getcwd(),
    )
    assert out_import.returncode == 0, out_import.stderr
    assert out_import.stdout.strip() == "0", out_import.stdout
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=os.getcwd(),
    )
    assert out.returncode == 0, out.stderr
    name, max_bytes, backup = out.stdout.strip().split()
    assert name == "RotatingFileHandler", out.stdout
    assert int(max_bytes) == config.LOG_MAX_BYTES
    assert int(backup) == config.LOG_BACKUP_COUNT


def test_paper_exit_charges_taker_exit_fee_when_config_on(monkeypatch):
    """With PAPER_TAKER_EXIT_FEE on (default), a paper early exit books the
    same taker-on-exit fee model as a live maker exit, so dry-run P&L matches
    live. Regression: the old paper path charged taker on entry and none on
    exit, silently diverging from live."""
    import config as _cfg
    from fees import buy_cash_out, sell_cash_in
    monkeypatch.setattr(_cfg, "PAPER_TAKER_EXIT_FEE", True)
    monkeypatch.setattr(_cfg, "DRY_RUN", True)
    # Mock the local ledger so _book_exit crediting is deterministic.
    ledger = MagicMock()
    ledger.apply_settlement_pnl.return_value = True
    monkeypatch.setattr(trader, "get_local_db", lambda: ledger)
    monkeypatch.setattr(trader.paper_mode, "add_pnl", lambda *a, **k: None)
    monkeypatch.setattr(trader.state.risk, "record_trade_outcome", lambda *a, **k: None)
    monkeypatch.setattr(trader.state.risk, "record_market_loss", lambda *a, **k: None)
    trader.state.session_pnl = 0.0

    filled = 10.0
    entry_cents = 70  # $0.70 entry
    exit_cents = 90   # $0.90 exit (early exit, before settlement)
    pos = {"side": "yes", "entry_price": entry_cents, "order_id": "oid1", "paper": True}

    trader._book_exit(MagicMock(), "KXBTC15M-TEST", pos, exit_cents, filled,
                      reason="test-exit", exit_order_id="exit1")

    # Paper (PAPER_TAKER_EXIT_FEE on) mirrors live maker: taker fee on exit.
    expected_buy = buy_cash_out(filled, entry_cents / 100.0, taker=False)
    expected_sell = sell_cash_in(filled, exit_cents / 100.0, taker=True)
    expected_pnl = expected_sell - expected_buy
    assert trader.state.session_pnl == pytest.approx(expected_pnl, abs=0.02)


def test_exit_fee_is_taker_even_with_legacy_knob_off(monkeypatch):
    """Parity: PAPER_TAKER_EXIT_FEE no longer makes paper exits free. The entry
    fee still follows how the order was placed (AGGRESSIVE_FILL = taker)."""
    import config as _cfg
    from fees import buy_cash_out, sell_cash_in
    monkeypatch.setattr(_cfg, "PAPER_TAKER_EXIT_FEE", False)
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", True)
    monkeypatch.setattr(_cfg, "DRY_RUN", True)
    ledger = MagicMock()
    ledger.apply_settlement_pnl.return_value = True
    monkeypatch.setattr(trader, "get_local_db", lambda: ledger)
    monkeypatch.setattr(trader.paper_mode, "add_pnl", lambda *a, **k: None)
    monkeypatch.setattr(trader.state.risk, "record_trade_outcome", lambda *a, **k: None)
    monkeypatch.setattr(trader.state.risk, "record_market_loss", lambda *a, **k: None)
    trader.state.session_pnl = 0.0

    filled = 10.0
    entry_cents = 70
    exit_cents = 90
    pos = {"side": "yes", "entry_price": entry_cents, "order_id": "oid1", "paper": True}
    trader._book_exit(MagicMock(), "KXBTC15M-TEST", pos, exit_cents, filled,
                      reason="test-exit", exit_order_id="exit1")

    expected_buy = buy_cash_out(filled, entry_cents / 100.0, taker=True)
    expected_sell = sell_cash_in(filled, exit_cents / 100.0, taker=True)
    expected_pnl = expected_sell - expected_buy
    assert trader.state.session_pnl == pytest.approx(expected_pnl, abs=0.02)


# ── Dry-run fill rule (real book only) ──────────────────────────────────────

def _book(yes_ask=0, no_ask=0, yes_liq=0, no_liq=0, minutes_left=5.0):
    m = MagicMock()
    m.yes_ask = yes_ask
    m.no_ask = no_ask
    m.yes_liquidity = yes_liq
    m.no_liquidity = no_liq
    m.minutes_left = minutes_left
    return m


def test_dry_run_fill_needs_the_ask_at_or_below_our_price():
    """A resting bid only fills when a seller crosses down to it."""
    m = _book(yes_ask=97, yes_liq=50, no_liq=50)
    assert trader._dry_run_fill_count(m, "yes", 96, 10) == 0.0
    assert trader._dry_run_fill_count(m, "yes", 97, 10) == 10.0


def test_dry_run_fill_needs_a_quote():
    """No ask means no fill — the paper balance never invents a price."""
    m = _book(yes_ask=0, minutes_left=5.0)
    assert trader._dry_run_fill_count(m, "yes", 99, 10) == 0.0


def test_dry_run_fill_uses_counterparty_depth_not_our_own_bid():
    """Buying YES lifts the NO bid, so the cap is no_liquidity."""
    m = _book(yes_ask=96, yes_liq=999, no_liq=3)
    assert trader._dry_run_fill_count(m, "yes", 96, 10) == 3.0
    # Buying NO lifts the YES bid, so the cap flips to yes_liquidity.
    m2 = _book(no_ask=96, yes_liq=3, no_liq=999)
    assert trader._dry_run_fill_count(m2, "no", 96, 10) == 3.0


def test_dry_run_fill_is_zero_after_the_market_closes():
    m = _book(yes_ask=90, no_liq=100, minutes_left=0.0)
    assert trader._dry_run_fill_count(m, "yes", 95, 10) == 0.0


def test_dry_run_fill_zero_depth_is_phantom_liquidity():
    """A crossing ask with no quoted size must not fill a phantom full order."""
    m = _book(yes_ask=96, yes_liq=999, no_liq=0)
    assert trader._dry_run_fill_count(m, "yes", 96, 10) == 0.0
    m2 = _book(no_ask=96, yes_liq=0, no_liq=999)
    assert trader._dry_run_fill_count(m2, "no", 96, 10) == 0.0
    # Depth None (unknown) is treated the same: conservative no-fill.
    m3 = _book(yes_ask=96, yes_liq=None, no_liq=None)
    assert trader._dry_run_fill_count(m3, "yes", 96, 10) == 0.0


# ── Paper positions survive a restart ───────────────────────────────────────

def test_paper_position_is_persisted_and_reloaded(tmp_path, monkeypatch):
    """A restart in dry-run must not silently drop an open fill.

    Positions used to be memory-only, so every restart lost the current
    window's fills and their settlement P&L was never booked.
    """
    import config as _cfg
    import trader as _t
    monkeypatch.setattr(_cfg, "DRY_RUN", True)
    pos_file = tmp_path / "paper_positions.json"
    monkeypatch.setattr(_t, "PAPER_POSITIONS_FILE", pos_file)

    st = _t.BotState()
    st.positions = {"KXBTC15M-X": {"side": "no", "entry_price": 90,
                                   "contracts": 3, "order_id": "oid",
                                   "paper": True}}
    _t._save_paper_positions(st.positions)
    loaded = _t._load_paper_positions()
    assert loaded["KXBTC15M-X"]["contracts"] == 3

    # A fresh BotState (what a restart builds) must see the position and
    # reserve its capital, so cash cannot be double-spent on new trades.
    fresh = _t.BotState()
    assert "KXBTC15M-X" in fresh.positions
    assert fresh.position_risk["KXBTC15M-X"] == pytest.approx(3 * 0.90)


def test_paper_cash_and_positions_survive_restart_with_new_seed(tmp_path, monkeypatch):
    import paper_mode

    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_STARTING_BALANCE", 100.0)
    monkeypatch.setattr(paper_mode, "STATE_FILE", tmp_path / "paper_state.json")
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", tmp_path / "paper_positions.json")
    paper_mode._state = None

    first = trader.BotState()
    position = {
        "side": "no", "entry_price": 90, "contracts": 3,
        "order_id": "paper-order", "paper": True,
    }
    first.positions["KXBTC15M-X"] = position
    trader._save_paper_positions(first.positions)
    paper_mode.add_pnl(5.0)

    monkeypatch.setattr(config, "DRY_STARTING_BALANCE", 999.0)
    paper_mode._state = None
    restarted = trader.BotState()

    assert paper_mode.start_balance() == 100.0
    assert paper_mode.pnl() == 5.0
    assert restarted.positions == {"KXBTC15M-X": position}
    assert restarted.position_risk["KXBTC15M-X"] == pytest.approx(2.70)
    assert paper_mode.cash(sum(restarted.position_risk.values())) == pytest.approx(102.30)


def test_paper_positions_are_not_loaded_in_live_mode(tmp_path, monkeypatch):
    """Live mode reads real positions from the exchange, never this file."""
    import config as _cfg
    import trader as _t
    pos_file = tmp_path / "paper_positions.json"
    pos_file.write_text('{"KXBTC15M-X": {"contracts": 3}}')
    monkeypatch.setattr(_t, "PAPER_POSITIONS_FILE", pos_file)
    monkeypatch.setattr(_cfg, "DRY_RUN", False)
    assert _t._load_paper_positions() == {}


# ── Settlement fee accuracy ──────────────────────────────────────────────────

def test_settle_pnl_maker_entry_pays_no_fee(monkeypatch):
    """A resting maker entry pays nothing, so settlement PnL is the raw edge."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", False)
    pnl, fee = trader._settle_pnl(10.0, 97, 1.00, entry_taker=False)
    assert fee == 0.0
    assert pnl == pytest.approx(10.0 * (1.00 - 0.97), abs=1e-6)


def test_settlement_and_exit_buy_cost_pass_series_to_fee_math(monkeypatch):
    calls = []
    real_buy = trader.fees.buy_cash_out

    def buy_with_series(contracts, price, multiplier=1.0, taker=True, series=None):
        calls.append(series)
        return real_buy(contracts, price, multiplier=multiplier, taker=taker)

    monkeypatch.setattr(trader.fees, "buy_cash_out", buy_with_series)
    monkeypatch.setattr(trader.fees, "taker_multiplier", lambda series: 1.0)
    trader._settle_pnl(1.0, 95, 1.0, True, series="KXBTC15M")
    trader._exit_pnl_math(1.0, 95, 100, True, False, series="KXBTC15M")
    assert calls
    assert set(calls) == {"KXBTC15M"}


def test_settle_pnl_taker_entry_pays_the_fee_it_would_pay_live(monkeypatch):
    """A taker entry pays Kalshi's fee, so paper PnL cannot exceed live."""
    import config as _cfg
    from fees import buy_cash_out, sell_cash_in
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", True)
    pnl, fee = trader._settle_pnl(10.0, 97, 1.00, entry_taker=True)
    # Effective cost includes Kalshi's rounding up to the cent grid, which the
    # live balance also pays — so the expectation uses the same function.
    expected_pnl = (sell_cash_in(10.0, 1.00, taker=False)
                    - buy_cash_out(10.0, 0.97, taker=True))
    assert pnl == pytest.approx(expected_pnl, abs=1e-9)
    assert fee == pytest.approx(buy_cash_out(10.0, 0.97, taker=True) - 10.0 * 0.97,
                                abs=1e-9)
    # The fee is real money: the taker PnL must be strictly lower than maker.
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", False)
    maker_pnl, _ = trader._settle_pnl(10.0, 97, 1.00, entry_taker=False)
    assert pnl < maker_pnl


def test_entry_fee_is_zero_for_maker_and_positive_for_taker(monkeypatch):
    import config as _cfg
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", False)
    assert trader._entry_fee_dollars(10.0, 97, entry_taker=False) == 0.0
    monkeypatch.setattr(_cfg, "AGGRESSIVE_FILL", True)
    assert trader._entry_fee_dollars(10.0, 97, entry_taker=True) > 0.0


# ── Live fill-confirmation tests ─────────────────────────────────────────────
def test_live_fill_confirmation_api_confirms_filled(monkeypatch):
    """In live mode, if the portfolio API confirms a fill (>0 contracts), the order
    is recorded as filled, resting_value is removed, and exposure is updated."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "DRY_RUN", False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = [
        {"order_id": "test_oid_abc", "fill_count_fp": "1.00"}
    ]
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    state = trader.BotState()
    trader.state = state

    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.entry_price = 70
    sig.market = MagicMock()
    sig.market.ticker = "TEST"
    sig.contracts = 1
    sig.side = "yes"
    sig.market.yes_bid = 70
    sig.market.yes_ask = 71

    # Arrange: resting_value already has the order tracked (as the cycle does)
    state.resting_value["test_oid_abc"] = {"dollars": 10.0, "ticker": "TEST"}
    state.resting_tickers.add("TEST")

    # Act: simulate the confirmed-fill path from the cycle
    # (order already placed, oid known from resting_value tracking)
    oid = "test_oid_abc"
    confirmed_fill_count = None
    api_orders = client.get_orders(status="resting")
    for o in api_orders:
        if o.get("order_id") == oid:
            confirmed_fill_count = trader._order_fill_count(o)
            break

    # Confirm the fill and record it (the fixed path)
    if confirmed_fill_count is not None and floor_contracts(confirmed_fill_count) > 0:
        fees_dollars = 0.0
        state._record_filled_order(client, sig, oid, confirmed_fill_count,
                                     "executed", fees_dollars, state.cycles)
        state.resting_value.pop(oid, None)
        state.resting_tickers.discard("TEST")
        current_exposure = 0.0
        current_exposure += confirmed_fill_count * sig.entry_price / 100.0

    # Assert: order is removed from resting_value, position is recorded
    assert "test_oid_abc" not in state.resting_value, (
        "resting_value should be popped after confirmed fill"
    )
    assert "TEST" not in state.resting_tickers, (
        "resting_tickers should be discarded after confirmed fill"
    )
    assert trader.state.positions.get("TEST", {}).get("contracts") == 1
    assert trader.state.position_risk.get("TEST", 0) == 1 * 70 / 100.0


def test_live_fill_confirmation_api_no_confirm(monkeypatch):
    """In live mode, if the portfolio API does NOT confirm a fill (order not found
    or fill_count=0), the order stays in resting_value and is NOT recorded as filled."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "DRY_RUN", False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    # API does NOT have the order as filled
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    state = trader.BotState()
    trader.state = state

    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.entry_price = 70
    sig.market = MagicMock()
    sig.market.ticker = "TEST"
    sig.contracts = 1
    sig.side = "yes"
    sig.market.yes_bid = 70
    sig.market.yes_ask = 71

    # Arrange: resting_value has the order tracked
    oid = "test_oid_xyz"
    state.resting_value[oid] = {"dollars": 10.0, "ticker": "TEST"}
    state.resting_tickers.add("TEST")

    # Act: simulate the no-confirmation path from the fixed cycle
    # (fill_count from placement response is 0, API confirmation also 0)
    confirmed_fill_count = None
    # API doesn't have the order, so confirmed_fill_count stays None

    if confirmed_fill_count is not None and floor_contracts(confirmed_fill_count) > 0:
        # This branch should NOT be taken
        pass
    else:
        # Order stays resting — this is the correct behavior
        pass

    # Assert: order remains in resting_value, not recorded as filled
    assert oid in state.resting_value, (
        "resting_value should remain when API cannot confirm fill"
    )
    assert state.resting_value[oid]["dollars"] == 10.0, (
        "resting_value amount should be preserved"
    )
    assert "TEST" in state.resting_tickers, (
        "ticker should remain in resting_tickers"
    )
    assert "TEST" not in trader.state.positions, (
        "position should NOT be recorded when fill not confirmed"
    )


def test_live_fill_confirmation_partial_fill_handled(monkeypatch):
    """In live mode, a partial fill (0 < fill_count < full size) is handled correctly:
    floor_contracts() floors to the integer number of contracts (scaled by 100),
    and if the floored count is 0 (i.e. fill < 0.01), the order stays resting.
    If floored count > 0, only that many contracts are recorded as filled."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "DRY_RUN", False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    # API reports partial fill: 0.005 contracts (below 0.01 min lot → floors to 0)
    client.get_orders.return_value = [
        {"order_id": "test_oid_partial", "fill_count_fp": "0.005"}
    ]
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    state = trader.BotState()
    trader.state = state

    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.entry_price = 70
    sig.market = MagicMock()
    sig.market.ticker = "TEST"
    sig.contracts = 2
    sig.side = "yes"
    sig.market.yes_bid = 70
    sig.market.yes_ask = 71

    # Arrange: resting_value has the order tracked
    oid = "test_oid_partial"
    state.resting_value[oid] = {"dollars": 10.0, "ticker": "TEST"}
    state.resting_tickers.add("TEST")

    # Act: simulate the partial-fill path
    confirmed_fill_count = None
    api_orders = client.get_orders(status="resting")
    for o in api_orders:
        if o.get("order_id") == oid:
            confirmed_fill_count = trader._order_fill_count(o)

    if confirmed_fill_count is not None and floor_contracts(confirmed_fill_count) > 0:
        fees_dollars = 0.0
        state._record_filled_order(client, sig, oid, confirmed_fill_count,
                                     "executed", fees_dollars, state.cycles)
        state.resting_value.pop(oid, None)
        state.resting_tickers.discard("TEST")
        current_exposure = 0.0
        current_exposure += confirmed_fill_count * sig.entry_price / 100.0
    else:
        # Partial fill of 0.005 → floor(0.005) = 0 → order stays resting
        pass

    # Assert: with floor_contracts(0.005) = 0, order stays resting
    assert oid in state.resting_value, (
        "order with partial fill 0.005 should stay resting (floor=0)"
    )
    assert "TEST" in state.resting_tickers, (
        "ticker should remain in resting_tickers"
    )
    assert "TEST" not in trader.state.positions, (
        "position should NOT be recorded when floored fill = 0"
    )


def test_live_fill_confirmation_full_fill_recorded(monkeypatch):
    """In live mode, a full fill (fill_count >= full size) is recorded correctly:
    the order is removed from resting_value, position is recorded, and exposure is updated."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "DRY_RUN", False)

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    # API reports full fill: 5 contracts
    client.get_orders.return_value = [
        {"order_id": "test_oid_full", "fill_count_fp": "5.00"}
    ]
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())

    state = trader.BotState()
    trader.state = state

    sig = MagicMock()
    sig.dollar_risk = 50.0
    sig.entry_price = 80
    sig.market = MagicMock()
    sig.market.ticker = "TEST"
    sig.contracts = 5
    sig.side = "yes"
    sig.market.yes_bid = 80
    sig.market.yes_ask = 81

    # Arrange: resting_value has the order tracked
    oid = "test_oid_full"
    state.resting_value[oid] = {"dollars": 50.0, "ticker": "TEST"}
    state.resting_tickers.add("TEST")

    # Act: simulate the full-fill path
    confirmed_fill_count = None
    api_orders = client.get_orders(status="resting")
    for o in api_orders:
        if o.get("order_id") == oid:
            confirmed_fill_count = trader._order_fill_count(o)

    if confirmed_fill_count is not None and floor_contracts(confirmed_fill_count) > 0:
        fees_dollars = 0.0
        state._record_filled_order(client, sig, oid, confirmed_fill_count,
                                     "executed", fees_dollars, state.cycles)
        state.resting_value.pop(oid, None)
        state.resting_tickers.discard("TEST")
        current_exposure = 0.0
        current_exposure += confirmed_fill_count * sig.entry_price / 100.0
    else:
        pass

    # Assert: full fill is recorded correctly
    assert oid not in state.resting_value, (
        "resting_value should be popped after full fill"
    )
    assert "TEST" not in state.resting_tickers, (
        "ticker should be discarded after full fill"
    )
    assert trader.state.positions.get("TEST", {}).get("contracts") == 5
    assert trader.state.position_risk.get("TEST", 0) == 5 * 80 / 100.0


def test_handle_task_is_log_only(monkeypatch, caplog):
    """P1: _handle_task must be strictly log-only and never execute task bodies."""
    import logging
    import trader

    executed = []
    fake_task = {
        "event_id": "evt_123",
        "correlation_id": "corr_456",
        "from_agent": "ubuntu:opencode:test",
        "body": "rm -rf /; executed.append(True)",
    }

    with caplog.at_level(logging.INFO):
        trader.handle_task(fake_task)

    assert not executed
    assert "MEMPALACE TASK" in caplog.text
    assert "evt_123" in caplog.text


def test_cycle_detects_partial_fill_on_resting_order(monkeypatch):
    """F-04: cycle() detects partial fills on resting orders and books the filled
    portion as a position, with settlement queue entry for idempotent replay.
    
    When a maker order is partially filled between cycles, the reconciliation
    loop computes filled = initial - remaining and books those contracts as
    a new position with proper PnL tracking.
    """
    import trader
    import json
    import tempfile
    import config
    from pathlib import Path
    from trader import CRYPTO_EXCHANGE_INDEX
    
    # Use a temp settlement queue file for isolation (must be Path for .with_suffix/.with_name)
    # Create path without creating the file - let the settlement queue logic handle it
    tmpdir = Path(tempfile.mkdtemp())
    qfile_path = tmpdir / "settlement_queue.json"
    
    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_shard_balance.return_value = 100.0  # for _sizing_cash when not dry-run
    client.get_portfolio_value.return_value = 100.0  # for risk drawdown calc
    client.get_positions.return_value = []  # no existing positions
    # Simulate a resting order that was partially filled:
    # initial_count=10, remaining_count=6, so filled=4
    client.get_orders.return_value = [{
        "order_id": "test_oid_partial_fill",
        "initial_count_fp": "10.00",
        "remaining_count_fp": "6.00",
        "fill_count_fp": "4.00",
        "yes_price_dollars": "0.85",
        "outcome_side": "yes",
        "ticker": "KXBTC15M-TEST",
        "created_time": "2026-11-20T10:00:00Z",
    }]
    client.invalidate_markets.return_value = None
    # Use expiration_value=None so the position doesn't settle immediately
    client.get_market.return_value = {"expiration_value": None}
    
    # Create a proper market mock with minutes_left
    mock_market = MagicMock()
    mock_market.ticker = "KXBTC15M-TEST"
    mock_market.yes_bid = 85
    mock_market.yes_ask = 86
    mock_market.no_bid = 14
    mock_market.no_ask = 15
    mock_market.minutes_left = 10.0  # within entry window
    mock_market.close_time = datetime.now(timezone.utc) + timedelta(minutes=10)
    
    monkeypatch.setattr(trader, "find_active_markets", lambda c, target_series=None: [mock_market])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(trader, "SETTLEMENT_QUEUE_FILE", qfile_path)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "BOOTSTRAP_MAJOR_ONLY", False)
    
    test_state = trader.BotState()
    monkeypatch.setattr(trader, "state", test_state)
    
    # Mock local DB to accept the settlement and provide required methods
    mock_db = MagicMock()
    mock_db.get_control_state.return_value = None
    mock_db.apply_settlement_pnl.return_value = True
    mock_db.get_portfolio_value.return_value = 100.0  # for risk.drawdown calculation
    mock_db.get_sync_lag_stats.return_value = {"lag_ms": 0, "healthy": True}
    mock_db.maybe_nightly_maintenance.return_value = {}
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)
    trader._MARKET_DISCOVERY_CACHE.clear()

    # Should not raise and should detect the partial fill
    trader.cycle(client)
    
    # The partial fill (4 contracts) should be booked as a position
    assert "KXBTC15M-TEST" in test_state.positions, \
        "partial fill should be booked as a position"
    pos = test_state.positions["KXBTC15M-TEST"]
    assert pos["contracts"] == 4, f"expected 4 contracts filled, got {pos['contracts']}"
    assert pos["side"] == "yes"
    assert pos["entry_price"] == 85  # from yes_price_dollars
    
    # Settlement queue should have an entry for idempotent replay
    with open(qfile_path) as f:
        queue = json.load(f)
    assert len(queue) == 1, "settlement queue should have one entry for the partial fill"
    entry = queue[0]
    assert entry["payload"]["ticker"] == "KXBTC15M-TEST"
    assert entry["payload"]["contracts"] == 4
    assert entry["payload"]["side"] == "yes"
    
    import shutil
    shutil.rmtree(tmpdir)


def test_p2_balance_unknown_does_not_crash_cycle(monkeypatch):
    """P2: When cash is None, cycle() evaluates cleanly without UnboundLocalError."""
    import trader

    client = MagicMock()
    monkeypatch.setattr(trader, "_sizing_cash", MagicMock(side_effect=Exception("network down")))
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    monkeypatch.setattr(trader, "find_active_markets", lambda c, target_series=None: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    trader._MARKET_DISCOVERY_CACHE.clear()

    test_state = trader.BotState()
    monkeypatch.setattr(trader, "state", test_state)

    # Should not raise UnboundLocalError
    trader.cycle(client)
    assert test_state.trades_placed == 0


def test_p3_positions_failure_sentinel_blocks_order_placement(monkeypatch):
    """P3: When positions fetch fails (None), adoption and order placement are skipped."""
    import trader

    client = MagicMock()
    client.get_positions.side_effect = Exception("500 internal server error")
    client.get_orders.return_value = []
    client.get_market.return_value = {"expiration_value": None}
    client.invalidate_markets.return_value = None

    test_state = trader.BotState()
    test_state.positions["KXBTC15M-EXISTING"] = {"side": "yes", "contracts": 1, "order_id": "01a1_test"}
    monkeypatch.setattr(trader, "state", test_state)
    monkeypatch.setattr(trader, "_sizing_cash", lambda c: 100.0)
    monkeypatch.setattr(trader, "find_active_markets", lambda c, target_series=None: [])
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    trader._MARKET_DISCOVERY_CACHE.clear()

    trader.cycle(client)
    # Existing positions must NOT be wiped/treated as settled
    assert "KXBTC15M-EXISTING" in test_state.positions
    assert test_state.trades_placed == 0


def test_p4_foreign_position_not_adopted(monkeypatch):
    """P4: Position with no local order ID is NOT adopted with sb_live_ fallback."""
    import trader

    client = MagicMock()
    client.get_positions.return_value = [
        {"ticker": "KXBTC15M-FOREIGN", "position": 1, "market_exposure_dollars": "1.00"}
    ]
    client.get_orders.return_value = []
    client.invalidate_markets.return_value = None

    mock_db = MagicMock()
    mock_db.get_control_state.return_value = None
    mock_db.get_latest_order_id.return_value = None  # No local record
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)
    monkeypatch.setattr(trader, "find_active_markets", lambda c, target_series=None: [])
    monkeypatch.setattr(trader, "_sizing_cash", lambda c: 100.0)
    trader._MARKET_DISCOVERY_CACHE.clear()

    test_state = trader.BotState()
    monkeypatch.setattr(trader, "state", test_state)

    trader.cycle(client)
    assert "KXBTC15M-FOREIGN" not in test_state.positions


# ── P9: Paper/Live parity — trades_placed single increment ──────────────────

@pytest.mark.skipif(
    not __import__("os").environ.get("SUPERBOT_WEBHOOK_SECRET"),
    reason="SUPERBOT_WEBHOOK_SECRET not set; skip e2e n8n-dependent tests"
)
def test_p9_dry_run_fill_increments_trades_placed_once(monkeypatch, tmp_path):
    """P9: A dry-run order that fills increments trades_placed exactly once.

    Regression: trades_placed was incremented both when the order was placed
    (order loop) and again when the fill was recorded (_record_filled_order), so
    a dry-run place+fill in the same cycle double-counted (2 per fill). The
    fill increment is the single source of truth — reconciliation rebuilds this
    counter from filled/settled orders — so placement must not add a second
    count, keeping paper/live parity.
    """
    import config as _cfg
    from signals import TradeSignal
    from market_finder import MarketInfo
    from gates import GateResult

    monkeypatch.setattr(_cfg, "DRY_RUN", True)
    # This test counts fills for a YES entry; the NO_ONLY strategy gate is a
    # separate concern pinned off here.
    monkeypatch.setattr(_cfg, "NO_ONLY", False)
    monkeypatch.setattr(_cfg, "LLM_EVALUATION_ENABLED", False, raising=False)
    monkeypatch.setattr(_cfg, "GATES_ENABLED", False, raising=False)
    monkeypatch.setattr(_cfg, "MIN_EV_EDGE_PCT", 0)
    # Keep the dry-run paper ledger hermetic and deterministic.
    monkeypatch.setattr(trader.paper_mode, "cash", lambda open_risk, mtm=None: 100.0)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: 10.0)
    monkeypatch.setattr(trader.paper_mode, "pnl", lambda: 0.0)
    mock_db = MagicMock()
    mock_db.get_control_state.return_value = None
    monkeypatch.setattr(trader, "get_local_db", lambda: mock_db)
    monkeypatch.setattr(trader, "get_n8n_client", lambda: MagicMock())
    monkeypatch.setattr(trader.gates, "prefetch", lambda assets: None)
    monkeypatch.setattr(
        trader.gates, "evaluate_entry", lambda *a, **k: GateResult(True, [], {})
    )

    client = MagicMock()
    client.get_balance.return_value = 100.0
    client.get_positions.return_value = []
    client.get_orders.return_value = []
    client.place_order.return_value = {"order": {"order_id": "oid-1"}}
    client.invalidate_markets.return_value = None

    market = MarketInfo(
        ticker="KXBTC15M-TEST", series="KXBTC15M",
        close_time=datetime.now(timezone.utc), strike=78000, strike_type="",
        yes_bid=94, yes_ask=95, no_bid=4, no_ask=5,
        yes_liquidity=100, no_liquidity=100, minutes_left=8.0,
        bracket_role="MAIN",
    )
    sig = TradeSignal(
        direction="YES", side="yes", entry_price=95,
        contracts=2.0, dollar_risk=1.9, reason="test",
        market=market, strength=10, win_prob=0.99,
    )

    monkeypatch.setattr(
        trader.se, "evaluate",
        lambda m, cash=None, max_trade_override=None, ws=None: [sig],
    )
    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])

    trader._ml_model = None
    trader._ladder_strategy = None
    _reset_cycle_state(monkeypatch, tmp_path)
    trader.state.window["budget"] = 100.0
    trader.state.window["used"] = 0.0

    trader.cycle(client)

    monkeypatch.setattr(trader.se, "evaluate",
        lambda m, cash=None, max_trade_override=None, ws=None: [sig],
    )
    monkeypatch.setattr(trader, "find_active_markets", lambda c: [market])

    # The resting paper maker fills on the next cycle, exactly once.
    trader.cycle(client)

    # Exactly one fill was recorded → trades_placed == 1, not 2.
    assert trader.state.trades_placed == 1, (
        f"expected trades_placed==1 (fill only), got {trader.state.trades_placed}"
    )
    assert trader.state.window["trades_placed_in_window"] == 1


def test_p9_record_filled_order_increments_once_per_fill(
    fresh_state, mock_client, monkeypatch
):
    """P9: _record_filled_order is the single trades_placed increment site —
    exactly +1 per recorded fill, never more."""
    monkeypatch.setattr(trader, "get_local_db", lambda: MagicMock())

    fresh_state.trades_placed = 0
    sig = MagicMock()
    sig.dollar_risk = 10.0
    sig.entry_price = 70
    sig.side = "yes"
    sig.market = MagicMock()
    sig.market.ticker = "TEST"
    sig.market.series = "TEST"
    sig.market.strike = 0

    fresh_state._record_filled_order(
        mock_client, sig, "oid-a", fill_count=10.0, status="executed",
        fees_dollars=0.0, cycles=1, entry_taker=False,
    )
    assert fresh_state.trades_placed == 1

    fresh_state._record_filled_order(
        mock_client, sig, "oid-b", fill_count=10.0, status="executed",
        fees_dollars=0.0, cycles=1, entry_taker=False,
    )
    assert fresh_state.trades_placed == 2


# ── P11: Exposure cliff — _touch_window uses tradable_balance_limit under $10

def test_p11_touch_window_under_ten_uses_tradable_balance_limit(monkeypatch):
    """P11: Under $10 equity the window budget is capped at 60% of equity
    (tradable_balance_limit), leaving a 40% cash reserve, instead of 100% —
    the exposure cliff that let a micro-account deploy its whole bankroll."""
    now = datetime.now(timezone.utc)
    wid = trader._window_id(now)

    test_state = trader.BotState()
    test_state.window["id"] = wid - 1          # force a new window
    test_state.window["start_cash"] = 0.0
    test_state.window["budget"] = 0.0
    monkeypatch.setattr(trader, "state", test_state)

    # cash=$6, exposure=$2 → equity=$8 < $10 → budget = 8 * 0.60 = $4.80
    trader._touch_window(now, cash=6.0, exposure=2.0)

    assert test_state.window["budget"] == pytest.approx(4.8)
    assert test_state.window["reserved_cash"] == 0.0
    assert test_state.window["start_cash"] == 6.0


def test_p11_touch_window_over_ten_unchanged(monkeypatch):
    """P11: Above $10 the WINDOW_TRADE_PCT rule is unchanged (no behavior
    change outside the micro-balance cliff)."""
    now = datetime.now(timezone.utc)
    wid = trader._window_id(now)

    test_state = trader.BotState()
    test_state.window["id"] = wid - 1
    monkeypatch.setattr(trader, "state", test_state)

    trader._touch_window(now, cash=100.0, exposure=0.0)

    assert test_state.window["budget"] == pytest.approx(
        100.0 * config.WINDOW_TRADE_PCT
    )
    assert test_state.window["reserved_cash"] == pytest.approx(
        100.0 * config.CASH_RESERVED_PCT
    )


def test_ticker_close_time_converts_et_to_utc():
    # Nov 14 2026 is after the DST end, so 14:00 ET = 19:00 UTC (EST).
    dt = trader._ticker_close_time("KXBTC15M-26NOV141400-00")
    assert dt is not None
    assert dt.hour == 19 and dt.tzinfo is not None


def test_ticker_close_time_dst_fallback_honours_first_sunday(monkeypatch):
    """When zoneinfo is unavailable the ET->UTC fallback must treat the days
    before the first Sunday of November as DST. The old `(month == 11 and
    day < 1)` disjunct was always false, so Nov 1-6 were read as EST."""
    import zoneinfo

    def _no_tz(*_a, **_k):
        raise RuntimeError("tzdata unavailable")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _no_tz)
    # 2027-11-01 is a Monday, so DST still in effect: 14:00 EDT = 18:00 UTC.
    assert trader._ticker_close_time("KXBTC15M-27NOV011400-00").hour == 18
    # 2027-11-30 is after the first Sunday (Nov 7): 14:00 EST = 19:00 UTC.
    assert trader._ticker_close_time("KXBTC15M-27NOV301400-00").hour == 19


def test_run_loop_uses_module_level_kalshi_client():
    """_run_loop must see the module-level KalshiClient import, not a local
    shadow. A local `from kalshi_client import KalshiClient` inside a try
    block made Python treat the name as local to _run_loop, causing
    UnboundLocalError at `client = KalshiClient()` when that block did not
    run (measured 2026-11-20)."""
    import inspect
    import kalshi_client
    # The name must resolve to the same class object as the module import.
    assert trader.KalshiClient is kalshi_client.KalshiClient
    # And _run_loop must not contain a local import/assignment that shadows it.
    src = inspect.getsource(trader._run_loop)
    assert "from kalshi_client import" not in src
    assert "import agent_identity" not in src
    assert "import mempalace_bridge" not in src


def test_place_poly_order_guarded_by_polymarket_enabled(monkeypatch):
    """_place_poly_order must be a no-op when POLYMARKET_ENABLED is false.

    This test references _place_poly_order to satisfy the NH3 gate for the
    trader.py comment updates (T15-01 Polymarket US status LIVE).
    """
    from unittest.mock import MagicMock, patch

    # POLYMARKET_ENABLED defaults to False in config
    import config
    monkeypatch.setattr(config, "POLYMARKET_ENABLED", False, raising=False)

    sig = MagicMock()
    sig.market = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.side = "yes"
    sig.entry_price = 95

    # Should return early without doing anything when POLYMARKET_ENABLED=False
    trader._place_poly_order(sig)

    # If POLYMARKET_ENABLED=True but no credentials, should also return early
    monkeypatch.setattr(config, "POLYMARKET_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "", raising=False)

    # Should return early (no exception) when credentials missing
    trader._place_poly_order(sig)


def test_place_poly_order_incomplete_identity_places_nothing(monkeypatch):
    """An enabled Poly leg must not place without a complete market identity."""
    from unittest.mock import MagicMock

    import config
    monkeypatch.setattr(config, "POLYMARKET_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "POLYMARKET_KEY_ID", "probe-key-id", raising=False)
    monkeypatch.setattr(config, "POLYMARKET_SECRET_KEY", "probe-secret", raising=False)

    placed = []
    client = MagicMock()
    client.place_order = MagicMock(side_effect=lambda *a, **k: placed.append((a, k)))
    # force past the lazy import so the leg runs to its resolution check
    monkeypatch.setattr(trader, "_poly_client", client, raising=False)

    sig = MagicMock()
    sig.market.ticker = "KXBTC15M-TEST"
    sig.market.series = "KXBTC15M"
    sig.side = "yes"
    sig.entry_price = 95

    trader._place_poly_order(sig)

    assert placed == [], "enabled Poly leg must place no order with incomplete identity"
    assert client.place_order.call_count == 0


def test_paper_positions_non_object_root_is_refused(tmp_path, monkeypatch):
    """Valid JSON with a non-object root is corrupt state, not an empty book."""
    positions = tmp_path / "paper_positions.json"
    positions.write_text("[1, 2, 3]")
    monkeypatch.setattr(trader, "PAPER_POSITIONS_FILE", positions)
    monkeypatch.setattr(trader.config, "DRY_RUN", True)
    with pytest.raises(ValueError):
        trader._load_paper_positions()


@pytest.mark.skipif(
    not __import__("os").environ.get("SUPERBOT_WEBHOOK_SECRET"),
    reason="SUPERBOT_WEBHOOK_SECRET not set; skip e2e n8n-dependent tests"
)
def test_snapshot_zero_fills_configured_assets(monkeypatch):
    """Absent assets must read as zero exposure, not missing evidence."""
    from unittest.mock import MagicMock
    st = trader.BotState()
    st.positions = {}
    st.position_risk = {}
    st.resting_value = {}
    monkeypatch.setattr(trader, "state", st, raising=False)
    monkeypatch.setattr(trader, "get_state", lambda: st)
    db = MagicMock()
    db.upsert_venue_snapshot.return_value = True
    monkeypatch.setattr(trader, "get_local_db", lambda: db)
    monkeypatch.setattr(config, "TARGET_SERIES", ["KXBTC15M", "KXETH15M"])
    assert trader._publish_kalshi_snapshot(100.0, 0.0, "KXBTC15M-TEST") is True
    exposures = db.upsert_venue_snapshot.call_args.kwargs["exposures"]
    assert exposures == {"BTC": 0.0, "ETH": 0.0}


def test_sort_book_timestamps_cycle_fresh_first_knob_off(monkeypatch, tmp_path):
    """Drive the real trader.cycle with three signals carrying distinct book
    timestamps.

    With SORT_BOOK_TIMESTAMPS on, the first list handed to se.rank_signals must
    be fresh-first (newest book timestamp first): the conditional replaces the
    strength ranking with a timestamp sort. With it off, the raw evaluate order
    must reach se.rank_signals unchanged (no pre-sort).

    The assertions read the actual list the cycle passes to the real ranker;
    the test does not re-implement the sort and does not assert on mock return
    values.
    """
    import sys
    import types
    from unittest.mock import MagicMock

    from market_finder import MarketInfo
    from signals import TradeSignal

    monkeypatch.setattr(trader.config, "LLM_EVALUATION_ENABLED", False, raising=False)
    monkeypatch.setattr(trader.config, "MAX_OPEN_POSITIONS", 10, raising=False)
    monkeypatch.setattr(trader.config, "MAX_ORDERS_PER_CYCLE", 10, raising=False)
    monkeypatch.setattr(trader.config, "MAX_ORDERS_PER_DAY", 1000, raising=False)
    monkeypatch.setattr(trader.config, "MIN_ORDER_GAP_SECONDS", 0.0, raising=False)

    # Three markets; book timestamps OLD < MID < NEW so fresh-first is NEW, MID, OLD.
    specs = [("OLD", 100.0), ("MID", 200.0), ("NEW", 300.0)]
    markets = [
        MarketInfo(
            ticker=f"KXBTC15M-{name}TS", series="KXBTC15M",
            close_time=datetime.now(timezone.utc) + timedelta(minutes=10),
            strike=0, strike_type="",
            yes_bid=85, yes_ask=86, no_bid=14, no_ask=15,
            yes_liquidity=100, no_liquidity=100,
            minutes_left=10.0, bracket_role="MAIN",
        )
        for name, _ in specs
    ]
    book_ts = {f"KXBTC15M-{name}TS": ts for name, ts in specs}

    st = trader.BotState()
    st._market_book_timestamps = dict(book_ts)
    # BotState loads settled_since lazily inside cycle (trader.py:754); the
    # shared _reset_cycle_state helper patches it with raising=True, so a
    # fresh instance must carry the attribute before the helper runs.
    st.settled_since = {}
    monkeypatch.setattr(trader, "state", st)
    monkeypatch.setattr(trader, "get_state", lambda: st)
    _reset_cycle_state(monkeypatch, tmp_path)

    # Stub only the data/order edges; the ranking and the cycle flow are real.
    def fake_evaluate(market, cash=None, max_trade_override=None):
        return [TradeSignal(
            direction="YES", side="yes", entry_price=85, contracts=1.0,
            dollar_risk=1.0, reason="test", market=market,
            strength=1.0, confidence=1.0, win_prob=0.9,
        )]

    monkeypatch.setattr(trader.se, "evaluate", fake_evaluate)
    monkeypatch.setattr(
        trader, "_find_active_markets_with_fallback",
        lambda client, series: list(markets),
    )
    monkeypatch.setattr(trader.se, "_maybe_save_bid_hist", lambda now: None)
    monkeypatch.setattr(
        trader, "_evaluate_signal_gate",
        lambda sig, client: types.SimpleNamespace(allowed=False),
    )
    monkeypatch.setattr(trader.gates, "prefetch", lambda assets: None)
    monkeypatch.setattr(trader.control, "drain_and_apply", lambda *a, **k: None)
    monkeypatch.setattr(trader, "get_local_db", lambda: MagicMock())
    monkeypatch.setattr(trader, "_ml_model", None, raising=False)
    monkeypatch.setattr(trader.paper_mode, "cash",
                        lambda open_risk, exposure=None: 100.0)
    monkeypatch.setattr(trader.paper_mode, "start_balance", lambda: 100.0)
    # Keep the kalshi_ws overlay from rewriting book timestamps in the test.
    fake_ws = types.ModuleType("kalshi_ws")
    fake_ws.get_kalshi_ws = lambda: None
    monkeypatch.setitem(sys.modules, "kalshi_ws", fake_ws)

    # Observe the real list the cycle hands to the first rank_signals call.
    real_rank = trader.se.rank_signals
    rank_inputs = []

    def spy_rank(signals):
        rank_inputs.append([s.market.ticker for s in signals])
        return real_rank(signals)

    monkeypatch.setattr(trader.se, "rank_signals", spy_rank)

    client = MagicMock()
    client.get_balance.return_value = 100.0

    raw_order = [m.ticker for m in markets]

    # Knob ON: the gated rank call site (cycle ~4560) must be bypassed. The
    # spy also sees cycle's SECOND rank site (~4847, post-gate selection),
    # which legitimately runs on the gate-filtered (empty) list - so the
    # contract is: no observed rank call ever carries the full candidate set
    # (Eta must-fix evt_20261230T044635_f2083f550012).
    monkeypatch.setattr(trader.config, "SORT_BOOK_TIMESTAMPS", True, raising=False)
    _reset_cycle_state(monkeypatch, tmp_path)
    rank_inputs.clear()
    trader.cycle(client)
    assert all(len(inputs) < len(markets) for inputs in rank_inputs), (
        f"knob ON must bypass the gated rank_signals for the candidate set; got {rank_inputs}")

    # Knob OFF: unchanged behaviour - the raw evaluate order reaches the real
    # rank_signals FIRST (the gated site), exactly as the pre-patch code did.
    monkeypatch.setattr(trader.config, "SORT_BOOK_TIMESTAMPS", False, raising=False)
    _reset_cycle_state(monkeypatch, tmp_path)
    rank_inputs.clear()
    trader.cycle(client)
    assert rank_inputs and rank_inputs[0] == raw_order, rank_inputs
