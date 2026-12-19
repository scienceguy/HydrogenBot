"""Tests for binance_us_dry_trader.py - dry/paper trader for Binance US + Predict.fun.

No network, no real credentials. All venue calls are mocked.
State files use temp paths to avoid polluting /var/lib/hydrogenbot/.
"""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import binance_us_dry_trader
from binance_us_dry_trader import BinanceUSDryTrader


@pytest.fixture
def temp_state(tmp_path):
    """Point state and ledger files at temp paths."""
    state_file = tmp_path / "binance_us_dry_state.json"
    ledger_file = tmp_path / "binance_us_dry_ledger.jsonl"
    binance_us_dry_trader.STATE_FILE = state_file
    binance_us_dry_trader.LEDGER_FILE = ledger_file
    yield state_file, ledger_file
    # Restore originals
    binance_us_dry_trader.STATE_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_state.json")
    binance_us_dry_trader.LEDGER_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_ledger.jsonl")


@pytest.fixture
def trader(temp_state):
    """Create a trader with fresh state."""
    return BinanceUSDryTrader(initial_cash=35.0, reset=True)


def test_trader_initialization(trader):
    """Trader initializes with correct defaults."""
    assert trader.state["cash"] == 35.0
    assert trader.state["realized_pnl"] == 0.0
    assert trader.state["trades"] == 0
    assert trader.live_mode is False
    assert trader.adjusted_min_z == 0.10
    assert trader.ruin_halted is False


def test_read_only_no_live_orders(trader):
    """Dry trader has no live order placement methods."""
    forbidden = ["place_order", "cancel_order", "replace_order", "create_order"]
    for name in forbidden:
        assert not hasattr(trader, name), f"Dry trader must not expose {name}"


def test_dry_run_always_true():
    """main() always sets DRY_RUN=True."""
    # Verify the module sets DRY_RUN in main
    import binance_us_dry_trader as m
    # main() sets config.DRY_RUN = True — just verify the line exists in source
    source = Path(m.__file__).read_text()
    assert "config.DRY_RUN = True" in source


def test_reset_state(tmp_path):
    """reset_state creates correct initial state."""
    state_file = tmp_path / "state.json"
    ledger_file = tmp_path / "ledger.jsonl"
    binance_us_dry_trader.STATE_FILE = state_file
    binance_us_dry_trader.LEDGER_FILE = ledger_file
    try:
        t = BinanceUSDryTrader(initial_cash=100.0, reset=True)
        assert t.state["cash"] == 100.0
        assert t.state["window_budget"] == 3.0  # 3% of 100
        assert state_file.exists()
    finally:
        binance_us_dry_trader.STATE_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_state.json")
        binance_us_dry_trader.LEDGER_FILE = Path("/var/lib/hydrogenbot/binance_us_dry_ledger.jsonl")


def test_evaluate_opportunity_outside_band(trader):
    """Opportunity outside 85-90c band is rejected."""
    market = {
        "id": "btc-updown-15m-2026-12-19-0645z",
        "asset": {"symbol": "BTC"},
        "strike": {"value": 100000},
        "windowEnd": (datetime.now(timezone.utc) + __import__("datetime").timedelta(hours=1)).isoformat(),
        "outcomePrices": ["0.95", "0.05"],  # 95c — outside 85-90c band
    }
    with patch.object(trader.predict_client, "get_markets", return_value=[market]), \
         patch("binance_us_dry_trader.spot_price", return_value=100001.0):
        opp = trader.evaluate_opportunity(market)
        assert opp is None  # 95c outside 85-90c band


def test_evaluate_opportunity_inside_band(trader):
    """Opportunity inside 85-90c band passes band filter."""
    trader.adjusted_min_z = 0.0  # Disable cushion z for band-filter test
    market = {
        "id": "btc-updown-15m-2026-12-19-0645z",
        "asset": {"symbol": "BTC"},
        "strike": {"value": 100000},
        "windowEnd": (datetime.now(timezone.utc) + __import__("datetime").timedelta(hours=1)).isoformat(),
        "outcomePrices": ["0.87", "0.13"],  # 87c — inside 85-90c band
    }
    with patch.object(trader.predict_client, "get_markets", return_value=[market]), \
         patch("binance_us_dry_trader.spot_price", return_value=100001.0), \
         patch("binance_us_dry_trader.crossvenue_edge.evaluate_crossvenue_edge", return_value={
             "ref_prob": 0.90, "best_side": "yes", "best_price": 0.87,
             "best_edge_cents": 3.0, "spot": 100001.0, "strike": 100000
         }):
        opp = trader.evaluate_opportunity(market)
        assert opp is not None
        assert opp["side"] == "yes"
        assert opp["price"] == 0.87


def test_execute_paper_trade(trader):
    """execute_paper_trade records position and deducts cash."""
    opp = {
        "slug": "btc-updown-15m-2026-12-19-0645z",
        "side": "yes",
        "price": 0.87,
        "fill_price": 0.88,
        "ref_prob": 0.90,
        "source": "test",
        "asset": "BTC",
        "strike": 100000,
        "hours_left": 1.0,
    }
    result = trader.execute_paper_trade(opp)
    assert result is True
    assert trader.state["cash"] < 35.0  # Cash deducted
    assert len(trader.state["positions"]) == 1
    assert trader.state["positions"][0]["slug"] == "btc-updown-15m-2026-12-19-0645z"
    assert trader.state["trades"] == 1


def test_execute_paper_trade_insufficient_cash(trader):
    """execute_paper_trade rejects when cash insufficient."""
    # Set cash to near zero
    trader.state["cash"] = 0.50
    opp = {
        "slug": "btc-updown-15m-2026-12-19-0645z",
        "side": "yes",
        "price": 0.87,
        "fill_price": 0.88,
        "ref_prob": 0.90,
        "source": "test",
        "asset": "BTC",
        "strike": 100000,
        "hours_left": 1.0,
    }
    result = trader.execute_paper_trade(opp)
    assert result is False
    assert len(trader.state["positions"]) == 0


def test_daily_loss_halt(trader):
    """Daily loss halt prevents new entries."""
    trader.state["daily_realized_pnl"] = -6.0  # Below $5.00 limit
    opp = {
        "slug": "btc-updown-15m-2026-12-19-0645z",
        "side": "yes",
        "price": 0.87,
        "fill_price": 0.88,
        "ref_prob": 0.90,
        "source": "test",
        "asset": "BTC",
        "strike": 100000,
        "hours_left": 1.0,
    }
    result = trader.execute_paper_trade(opp)
    assert result is False


def test_check_settlements_winning(trader):
    """check_settlements records P&L for winning position."""
    # Add a winning position (manually, cash not deducted at entry)
    trader.state["positions"] = [
        {
            "slug": "btc-updown-15m-2026-12-19-0645z",
            "side": "yes",
            "qty": 10,
            "price": 0.87,
            "cost": 8.70,
            "asset": "BTC",
            "strike": 100000,
            "entry_time": datetime.now(timezone.utc).isoformat(),
        }
    ]
    market_map = {
        "btc-updown-15m-2026-12-19-0645z": {
            "outcomePrices": ["1.0", "0.0"],  # YES won
        }
    }
    trader.check_settlements(market_map)
    assert len(trader.state["positions"]) == 0  # Settled, removed
    assert trader.state["realized_pnl"] == 1.30  # 10 * 1.0 - 8.70 = 1.30
    # Cash = 35.0 initial + 10.0 payout (cost was not deducted in manual setup)
    assert trader.state["cash"] == 45.0


def test_check_settlements_losing(trader):
    """check_settlements records P&L for losing position."""
    trader.state["positions"] = [
        {
            "slug": "btc-updown-15m-2026-12-19-0645z",
            "side": "yes",
            "qty": 10,
            "price": 0.87,
            "cost": 8.70,
            "asset": "BTC",
            "strike": 100000,
            "entry_time": datetime.now(timezone.utc).isoformat(),
        }
    ]
    market_map = {
        "btc-updown-15m-2026-12-19-0645z": {
            "outcomePrices": ["0.0", "1.0"],  # NO won, YES lost
        }
    }
    trader.check_settlements(market_map)
    assert len(trader.state["positions"]) == 0
    assert trader.state["realized_pnl"] == -8.70  # Lost entire cost


def test_state_persistence(temp_state):
    """State is saved to and loaded from file."""
    state_file, _ = temp_state
    t = BinanceUSDryTrader(initial_cash=50.0, reset=True)
    t.state["cash"] = 42.50
    t._save_state(t.state)
    assert state_file.exists()
    # Load fresh
    t2 = BinanceUSDryTrader(initial_cash=50.0)
    assert t2.state["cash"] == 42.50


def test_ledger_append(temp_state):
    """Ledger records are appended to JSONL file."""
    _, ledger_file = temp_state
    t = BinanceUSDryTrader(initial_cash=35.0, reset=True)
    t._append_ledger({"event": "test", "slug": "x", "pnl": 1.5})
    lines = ledger_file.read_text().strip().split("\n")
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "test"
    assert record["slug"] == "x"
    assert record["pnl"] == 1.5


def test_entry_band_constants():
    """Entry band constants match Tier-1 approved range."""
    assert binance_us_dry_trader.ENTRY_BAND_MIN == 85
    assert binance_us_dry_trader.ENTRY_BAND_MAX == 90


def test_scan_markets_uses_crypto_variant(trader):
    """scan_markets calls get_crypto_markets (CRYPTO_UP_DOWN variant), not get_markets."""
    crypto_markets = [
        {
            "id": "btc-updown-15m",
            "asset": {"symbol": "BTC"},
            "marketType": "ASSET_PRICE_MARKET_TYPE_ABOVE_BELOW",
        },
    ]
    non_crypto_markets = [
        {
            "id": "sports-odds-1",
            "question": "Who wins the game?",
            "marketType": "SPORTS_OUTCOME",
        },
    ]
    with patch.object(trader.predict_client, "get_crypto_markets", return_value=crypto_markets) as m_crypto, \
         patch.object(trader.predict_client, "get_markets", return_value=non_crypto_markets) as m_all, \
         patch("binance_us_dry_trader.log"):
        result = trader.scan_markets()
        m_crypto.assert_called_once()
        m_all.assert_not_called()
        assert result == crypto_markets


def test_scan_markets_returns_empty_on_non_list(trader):
    """scan_markets returns [] when get_crypto_markets returns non-list."""
    with patch.object(trader.predict_client, "get_crypto_markets", return_value={"error": "bad"}), \
         patch("binance_us_dry_trader.log"):
        result = trader.scan_markets()
        assert result == []


def test_record_market_stats(trader):
    """_record_market_stats logs per-asset counts and price ranges."""
    markets = [
        {"id": "btc-1", "asset": {"symbol": "BTC"}, "strike": {"value": 100000}, "outcomePrices": ["0.87", "0.13"]},
        {"id": "btc-2", "asset": {"symbol": "BTC"}, "strike": {"value": 100000}, "outcomePrices": ["0.89", "0.11"]},
        {"id": "eth-1", "asset": {"symbol": "ETH"}, "strike": {"value": 4000}, "outcomePrices": ["0.85", "0.15"]},
    ]
    with patch("binance_us_dry_trader.log.info") as mock_info:
        trader._record_market_stats(markets)
        mock_info.assert_called_once()
        msg = mock_info.call_args[0][0]
        args = mock_info.call_args[0][1:]
        assert "Crypto market stats:" in msg
        full_msg = msg % args if args else msg
        assert "BTC: 2" in full_msg
        assert "ETH: 1" in full_msg


def test_record_market_stats_empty(trader):
    """_record_market_stats handles empty market list without error."""
    with patch("binance_us_dry_trader.log.info") as mock_info:
        trader._record_market_stats([])
        mock_info.assert_not_called()
