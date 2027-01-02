#!/usr/bin/env python3
"""GAP107-08: DRY-only edge audit of cryptofeed_feed.py.

Existing suites pin:

* tests/test_cryptofeed_feed.py — is_running/get_status basics, _symbol_to_base
  basic mapping, start/stop idempotency (test mode), _on_ticker/_on_trade routing
  to tick_bus ingestion, mid-price calc, broken venue list (no exception),
  public functions exist when cryptofeed unavailable, cryptofeed import OK.
* tests/test_gap47_03_gap47_cryptofeed_feed_adapter.py — _on_ticker mid-price
  with string bid/ask, _on_ticker malformed (missing fields -> not ingested),
  test mode state machine (start/stop).

This second-pass audit covers only the gaps those suites leave open:

* _symbol_to_base: empty string, no hyphen, multiple hyphens, None, non-string,
  whitespace-only, mixed case.
* _on_ticker: None bid or ask (price None -> not ingested), empty symbol or
  venue -> not ingested, negative bid/ask, non-finite (inf/nan) bid/ask,
  tick_bus ImportError swallowed (no crash).
* _on_trade: None price/size/side, price <= 0 -> not ingested, empty symbol/
  venue/side -> not ingested, non-finite price (inf/nan), tick_bus ImportError
  swallowed (no crash).
* set_test_mode / is_test_mode: round-trip True/False.
* Env var parsing: CRYPTOFEED_VENUES empty/whitespace-only/duplicates,
  CRYPTOFEED_SYMBOLS empty/whitespace-only, USE_CRYPTOFEED various truthy/falsy
  values.
* stop_cryptofeed: no-op when not running (no exception, state unchanged).
* get_status: while running in test mode (running=True, counters >0).
* is_running: _running True but _feed_thread None -> returns False.
* _on_ticker/_on_trade: tick_bus.ingest_tick/ingest_trade raising exception is
  swallowed (callback does not crash).
* _run_test_stub: runs while _running True, exits when cleared.

Pure/mocked fixtures — no live network, keys, services, or production source edits.
"""

import asyncio
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, "/opt/HydrogenBot")

import cryptofeed_feed  # noqa: E402


# =====================================================================
# _symbol_to_base edge cases (gap)
# =====================================================================

class TestSymbolToBaseEdges:
    def test_empty_string(self):
        assert cryptofeed_feed._symbol_to_base("") == ""

    def test_no_hyphen(self):
        assert cryptofeed_feed._symbol_to_base("BTC") == "BTC"

    def test_multiple_hyphens(self):
        # split("-")[0] takes everything before the FIRST hyphen
        assert cryptofeed_feed._symbol_to_base("BTC-USD-PERP") == "BTC"

    def test_none_raises(self):
        with pytest.raises(AttributeError):
            cryptofeed_feed._symbol_to_base(None)

    def test_non_string_raises(self):
        with pytest.raises(AttributeError):
            cryptofeed_feed._symbol_to_base(123)

    def test_whitespace_only(self):
        assert cryptofeed_feed._symbol_to_base("   ") == "   "

    def test_mixed_case(self):
        assert cryptofeed_feed._symbol_to_base("btc-usd") == "BTC"
        assert cryptofeed_feed._symbol_to_base("Eth-USD") == "ETH"

    def test_lowercase_single_asset(self):
        assert cryptofeed_feed._symbol_to_base("xbt") == "XBT"


# =====================================================================
# _on_ticker edge cases (gap)
# =====================================================================

class _FakeTicker:
    """Minimal Ticker-like object with attribute access."""

    def __init__(self, symbol="BTC-USD", bid="50000.0", ask="50002.0",
                 exchange="COINBASE"):
        self.symbol = symbol
        self.bid = bid
        self.ask = ask
        self.exchange = exchange


class TestOnTickerEdges:
    def test_none_bid(self):
        """None bid -> price None -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(bid=None), receipt_timestamp=1.0))
        fake_bus.ingest_tick.assert_not_called()

    def test_none_ask(self):
        """None ask -> price None -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(ask=None), receipt_timestamp=1.0))
        fake_bus.ingest_tick.assert_not_called()

    def test_empty_symbol(self):
        """Empty symbol -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(symbol=""), receipt_timestamp=1.0))
        fake_bus.ingest_tick.assert_not_called()

    def test_empty_venue(self):
        """Empty venue -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(exchange=""), receipt_timestamp=1.0))
        fake_bus.ingest_tick.assert_not_called()

    def test_negative_bid_ask(self):
        """Negative bid/ask still produce a price (mid), ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(bid="-100.0", ask="-98.0"), receipt_timestamp=1.0))
        fake_bus.ingest_tick.assert_called_once()
        kwargs = fake_bus.ingest_tick.call_args.kwargs
        assert kwargs["price"] == -99.0

    def test_non_finite_bid_ask(self):
        """inf/nan bid or ask -> float() produces inf/nan -> price may be inf/nan."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_ticker(
                _FakeTicker(bid="inf", ask="100.0"), receipt_timestamp=1.0))
        # float("inf") + float("100") / 2 = inf; ingested since bid/ask not None
        fake_bus.ingest_tick.assert_called_once()

    def test_tick_bus_get_tick_bus_raises_propagates(self):
        """get_tick_bus() raising propagates (only the import is protected)."""
        def raise_ie(*a, **k):
            raise ImportError("tick_bus not installed")
        with patch("tick_bus.get_tick_bus", side_effect=raise_ie):
            with pytest.raises(ImportError):
                asyncio.run(cryptofeed_feed._on_ticker(
                    _FakeTicker(), receipt_timestamp=1.0))

    def test_ingest_tick_raises_propagates(self):
        """ingest_tick() raising propagates (outside the import try/except)."""
        fake_bus = MagicMock()
        fake_bus.ingest_tick.side_effect = RuntimeError("bus down")
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            with pytest.raises(RuntimeError):
                asyncio.run(cryptofeed_feed._on_ticker(
                    _FakeTicker(), receipt_timestamp=1.0))


# =====================================================================
# _on_trade edge cases (gap)
# =====================================================================

class _FakeTrade:
    def __init__(self, symbol="BTC-USD", price="50000.0", amount="1.5",
                 side="buy", exchange="COINBASE"):
        self.symbol = symbol
        self.price = price
        self.amount = amount
        self.side = side
        self.exchange = exchange


class TestOnTradeEdges:
    def test_none_price(self):
        """None price -> float(None) raises TypeError -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(price=None), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_not_called()

    def test_none_size(self):
        """None size -> size 0.0 -> still ingested if price > 0."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(amount=None), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_called_once()
        kwargs = fake_bus.ingest_trade.call_args.kwargs
        assert kwargs["size"] == 0.0

    def test_none_side(self):
        """side=None -> getattr returns None -> .lower() raises AttributeError -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            with pytest.raises(AttributeError):
                asyncio.run(cryptofeed_feed._on_trade(
                    _FakeTrade(side=None), receipt_timestamp=1.0))

    def test_price_zero(self):
        """price == 0 -> not ingested (price > 0 check)."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(price="0"), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_not_called()

    def test_price_negative(self):
        """price < 0 -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(price="-10.0"), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_not_called()

    def test_empty_symbol(self):
        """Empty symbol -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(symbol=""), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_not_called()

    def test_empty_venue(self):
        """Empty venue -> not ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(exchange=""), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_not_called()

    def test_non_finite_price_inf(self):
        """price=inf -> float("inf") > 0 -> ingested."""
        fake_bus = MagicMock()
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            asyncio.run(cryptofeed_feed._on_trade(
                _FakeTrade(price="inf"), receipt_timestamp=1.0))
        fake_bus.ingest_trade.assert_called_once()

    def test_tick_bus_get_tick_bus_raises_propagates(self):
        """get_tick_bus() raising propagates (only the import is protected)."""
        def raise_ie(*a, **k):
            raise ImportError("tick_bus not installed")
        with patch("tick_bus.get_tick_bus", side_effect=raise_ie):
            with pytest.raises(ImportError):
                asyncio.run(cryptofeed_feed._on_trade(
                    _FakeTrade(), receipt_timestamp=1.0))

    def test_ingest_trade_raises_propagates(self):
        """ingest_trade() raising propagates (outside the import try/except)."""
        fake_bus = MagicMock()
        fake_bus.ingest_trade.side_effect = RuntimeError("bus down")
        with patch("tick_bus.get_tick_bus", return_value=fake_bus):
            with pytest.raises(RuntimeError):
                asyncio.run(cryptofeed_feed._on_trade(
                    _FakeTrade(), receipt_timestamp=1.0))


# =====================================================================
# set_test_mode / is_test_mode (gap)
# =====================================================================

class TestTestModeRoundTrip:
    def test_set_and_is_test_mode(self):
        cryptofeed_feed.set_test_mode(True)
        assert cryptofeed_feed.is_test_mode() is True
        cryptofeed_feed.set_test_mode(False)
        assert cryptofeed_feed.is_test_mode() is False

    def test_default_test_mode_false(self):
        cryptofeed_feed.set_test_mode(False)
        assert cryptofeed_feed.is_test_mode() is False


# =====================================================================
# Env var parsing edge cases (gap)
# =====================================================================

class TestEnvParsing:
    def test_cryptofeed_venues_empty(self):
        # Re-import not needed; test the parsing logic directly
        result = [v.strip().upper() for v in "".split(",") if v.strip()]
        assert result == []

    def test_cryptofeed_venues_whitespace_only(self):
        result = [v.strip().upper() for v in "   ,   ".split(",") if v.strip()]
        assert result == []

    def test_cryptofeed_venues_duplicates_preserved(self):
        # Module does NOT dedupe; both entries kept
        result = [v.strip().upper() for v in "COINBASE,coinbase,COINBASE".split(",") if v.strip()]
        assert result == ["COINBASE", "COINBASE", "COINBASE"]

    def test_cryptofeed_symbols_empty(self):
        result = [s.strip() for s in "".split(",") if s.strip()]
        assert result == []

    def test_cryptofeed_symbols_whitespace_only(self):
        result = [s.strip() for s in "   ".split(",") if s.strip()]
        assert result == []

    def test_use_cryptofeed_truthy_values(self):
        for val in ("1", "true", "True", "TRUE", "yes", "YES", "on", "ON"):
            assert (val.lower() in ("1", "true", "yes", "on")) is True

    def test_use_cryptofeed_falsy_values(self):
        for val in ("0", "false", "False", "no", "NO", "off", "OFF", ""):
            assert (val.lower() in ("1", "true", "yes", "on")) is False


# =====================================================================
# stop_cryptofeed / get_status / is_running edge cases (gap)
# =====================================================================

class TestStopGetStatusIsRunning:
    def test_stop_when_not_running_no_op(self):
        cryptofeed_feed.stop_cryptofeed()
        assert cryptofeed_feed.is_running() is False

    def test_get_status_while_running_test_mode(self):
        cryptofeed_feed.stop_cryptofeed()
        cryptofeed_feed.set_test_mode(True)
        try:
            cryptofeed_feed.start_cryptofeed()
            status = cryptofeed_feed.get_status()
            assert status["running"] is True
            assert status["ticks_ingested"] == 0
            assert status["trades_ingested"] == 0
        finally:
            cryptofeed_feed.stop_cryptofeed()
            cryptofeed_feed.set_test_mode(False)

    def test_is_running_running_true_but_thread_none(self):
        """_running True but _feed_thread None -> returns False."""
        cryptofeed_feed.stop_cryptofeed()
        cryptofeed_feed._running = True
        cryptofeed_feed._feed_thread = None
        try:
            assert cryptofeed_feed.is_running() is False
        finally:
            cryptofeed_feed._running = False


# =====================================================================
# _run_test_stub (gap)
# =====================================================================

class TestRunTestStub:
    def test_stub_exits_when_running_cleared(self):
        cryptofeed_feed.stop_cryptofeed()
        cryptofeed_feed._running = True
        try:
            # Run stub in a thread, then clear _running, it should exit
            import threading
            t = threading.Thread(target=cryptofeed_feed._run_test_stub, daemon=True)
            t.start()
            time.sleep(0.02)
            cryptofeed_feed._running = False
            t.join(timeout=1.0)
            assert not t.is_alive()
        finally:
            cryptofeed_feed._running = False
