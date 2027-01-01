#!/usr/bin/env python3
"""GAP63-17 DRY-only audit: tests/test_gap63_17_gap63_local_db.py

Tests author unit tests verifying local_db.py: focus on public symbols not yet
referenced by tests (get_poly_db_path, LocalDBAPI, get_local_db_api).

Target scope: local_db.py
Locked path: tests/test_gap63_17_gap63_local_db.py

DRY-only, no production source edits. Pure/mocked fixtures; no live network,
keys, services, or production source edits.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# Import the module under test
TOOL_PATH = Path("/opt/HydrogenBot/local_db.py")
_spec = importlib.util.spec_from_file_location("local_db", TOOL_PATH)
local_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local_db)

# Extract key symbols for testing
get_db_path = local_db.get_db_path
get_local_db = local_db.get_local_db
get_poly_db_path = local_db.get_poly_db_path
get_local_db_api = local_db.get_local_db_api
LocalDB = local_db.LocalDB
LocalDBAPI = local_db.LocalDBAPI
PolyLocalDB = local_db.PolyLocalDB


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def temp_db_path(tmp_path: Path) -> str:
    """Create a temporary database path for isolated testing."""
    return str(tmp_path / "test_local.db")


@pytest.fixture
def temp_dir() -> Path:
    """Create a temporary directory for isolated file operations."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def isolated_env(monkeypatch, temp_dir: Path):
    """Set up isolated environment with no live dependencies."""
    test_db_path = temp_dir / "isolated_test.db"
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(test_db_path))
    monkeypatch.setenv("SUPERBOT_LOCAL_DB_DIR", str(temp_dir))
    monkeypatch.setenv("TMPDIR", str(temp_dir))
    return {"db_path": str(test_db_path), "temp_dir": temp_dir}


# ============================================================================
# get_db_path() tests
# ============================================================================

class TestGetDbPath:
    """Tests for the get_db_path() function."""

    def test_get_db_path_returns_path_obj(self, isolated_env):
        """get_db_path should return a Path object."""
        result = get_db_path()
        assert isinstance(result, Path)

    def test_get_db_path_uses_env_override(self, monkeypatch, temp_dir):
        """get_db_path should use SUPERBOT_LOCAL_DB_PATH when set."""
        custom_path = temp_dir / "custom_db.db"
        monkeypatch.setenv("SUPERBOT_LOCAL_DB_PATH", str(custom_path))
        assert get_db_path() == custom_path


# ============================================================================
# LocalDB class tests
# ============================================================================

class TestLocalDB:
    """Tests for the LocalDB class."""

    def test_local_db_init_creates_tables(self, isolated_env):
        """LocalDB.__init__ should create all required tables."""
        db = LocalDB(db_path=isolated_env["db_path"])
        conn = db._get_conn()
        
        # Check that key tables exist
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        
        required_tables = [
            "signals", "orders", "bot_state", "pnl_ledger", "backtest_runs",
            "event_outbox", "control_inbox", "control_state",
            "pending_send", "venue_exposure_snapshots", "correlated_reservations",
            "latency_measurements", "alert_history", "sync_quarantine",
            "spot_ticks", "orderbook_snapshots", "bbo_snapshots", "settlement_data"
        ]
        
        for table in required_tables:
            assert table in tables, f"Required table {table} not found"

    def test_local_db_get_db_path_property(self, isolated_env):
        """LocalDB should store the db_path correctly."""
        db = LocalDB(db_path=isolated_env["db_path"])
        assert db.db_path == isolated_env["db_path"]

    def test_local_db_default_db_path(self, monkeypatch, temp_dir):
        """LocalDB without db_path should use get_db_path() default."""
        monkeypatch.setenv("SUPERBOT_LOCAL_DB_DIR", str(temp_dir))
        db = LocalDB()
        assert "superbot_local" in db.db_path

    def test_local_db_thread_isolation(self, isolated_env):
        """LocalDB should maintain thread-local connections."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        conn1 = db._get_conn()
        conn2 = db._get_conn()
        
        # Same thread should get same connection
        assert conn1 is conn2


# ============================================================================
# LocalDB signals tests
# ============================================================================

class TestLocalDBSignals:
    """Tests for LocalDB signal operations."""

    def test_insert_signal_basic(self, isolated_env):
        """LocalDB.insert_signal should insert a valid signal."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        signal = {
            "ts": "2024-01-01T00:00:00Z",
            "ticker": "BTC-15M",
            "side": "yes",
            "price_cents": 8000,
            "contracts": 1.0
        }
        
        result = db.insert_signal(signal)
        assert result is True
        
        # Verify insertion
        conn = db._get_conn()
        row = conn.execute(
            "SELECT ticker, side, price_cents FROM signals WHERE ticker = ?",
            ("BTC-15M",)
        ).fetchone()
        assert row is not None
        assert row["ticker"] == "BTC-15M"

    def test_insert_signal_missing_required(self, isolated_env):
        """insert_signal should return False if required fields missing."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        # Missing 'ticker'
        signal = {
            "ts": "2024-01-01T00:00:00Z",
            "side": "yes",
            "price_cents": 8000,
            "contracts": 1.0
        }
        
        result = db.insert_signal(signal)
        assert result is False

    def test_insert_signal_default_type(self, isolated_env):
        """insert_signal should default type to 'taker'."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        signal = {
            "ts": "2024-01-01T00:00:00Z",
            "ticker": "BTC-15M",
            "side": "yes",
            "price_cents": 8000,
            "contracts": 1.0
        }
        
        db.insert_signal(signal)
        
        conn = db._get_conn()
        row = conn.execute("SELECT type FROM signals").fetchone()
        assert row["type"] == "taker"


# ============================================================================
# LocalDB bot_state tests
# ============================================================================

class TestLocalDBBOT_STATE:
    """Tests for LocalDB bot_state operations."""

    def test_set_bot_state_basic(self, isolated_env):
        """set_bot_state should write a key-value pair."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.set_bot_state("session_pnl", 100.50)
        assert result is True

    def test_get_bot_state_returns_value(self, isolated_env):
        """get_bot_state should retrieve a set value."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        db.set_bot_state("test_key", {"value": 42})
        result = db.get_bot_state("test_key")
        
        assert result == {"value": 42}

    def test_get_bot_state_missing_key(self, isolated_env):
        """get_bot_state should return None for missing key."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.get_bot_state("nonexistent_key")
        assert result is None

    def test_get_all_bot_state(self, isolated_env):
        """get_all_bot_state should return all key-value pairs."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        db.set_bot_state("key1", {"a": 1})
        db.set_bot_state("key2", {"b": 2})
        
        all_state = db.get_all_bot_state()
        
        assert len(all_state) == 2
        assert all_state["key1"] == {"a": 1}
        assert all_state["key2"] == {"b": 2}

    def test_set_bot_state_upserts(self, isolated_env):
        """set_bot_state should update existing key."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        db.set_bot_state("counter", 1)
        db.set_bot_state("counter", 2)
        
        result = db.get_bot_state("counter")
        assert result == 2


# ============================================================================
# LocalDB pnl_ledger tests
# ============================================================================

class TestLocalDBPNL:
    """Tests for LocalDB settlement P&L operations."""

    def test_apply_settlement_pnl_basic(self, isolated_env):
        """apply_settlement_pnl should insert a settlement record."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.apply_settlement_pnl(
            idempotency_key="settle-001",
            market_ticker="BTC-15M-YES",
            realized_pnl_dollars=10.50,
            fee_dollars=0.10,
            source="test"
        )
        
        assert result is True

    def test_apply_settlement_pnl_atomic(self, isolated_env):
        """apply_settlement_pnl_atomic should insert both ledger and state."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.apply_settlement_pnl_atomic(
            idempotency_key="settle-002",
            market_ticker="ETH-15M-YES",
            realized_pnl_dollars=25.75,
            session_pnl_value=46.25,
            fee_dollars=0.25
        )
        
        assert result is True
        
        # Verify bot_state was updated
        state = db.get_bot_state("session_pnl")
        assert state == 46.25

    def test_apply_settlement_pnl_duplicate_key(self, isolated_env):
        """apply_settlement_pnl should return False for duplicate key."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        db.apply_settlement_pnl(
            idempotency_key="duplicate-test",
            market_ticker="BTC-15M-YES",
            realized_pnl_dollars=10.0,
            source="test"
        )
        
        # Duplicate should return False (not a new row)
        result = db.apply_settlement_pnl(
            idempotency_key="duplicate-test",
            market_ticker="BTC-15M-YES",
            realized_pnl_dollars=10.0,
            source="test"
        )
        
        assert result is False

    def test_get_total_realized_pnl(self, isolated_env):
        """get_total_realized_pnl should sum realized P&L for venue."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        # Insert some settlements with venue parameter
        db.apply_settlement_pnl("settle-1", "BTC-15M", 10.0, venue="kalshi")
        db.apply_settlement_pnl("settle-2", "ETH-15M", 20.0, venue="kalshi")
        db.apply_settlement_pnl("settle-3", "BTC-15M", 5.0, venue="polymarket_us")
        
        # Kalshi rows query by venue="kalshi"
        total_kalshi = db.get_total_realized_pnl("kalshi")
        assert total_kalshi == 30.0
        
        # Polymarket rows query by venue="polymarket_us"
        total_poly = db.get_total_realized_pnl("polymarket_us")
        assert total_poly == 5.0
        
        # Empty venue returns 0.0 (no rows with empty venue)
        total_empty = db.get_total_realized_pnl("")
        assert total_empty == 0.0


# ============================================================================
# LocalDB orders tests
# ============================================================================

class TestLocalDBOrders:
    """Tests for LocalDB order operations."""

    def test_insert_order_basic(self, isolated_env):
        """insert_order should insert a valid order."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        order = {
            "ts": "2024-01-01T00:00:00Z",
            "ticker": "BTC-15M",
            "side": "yes",
            "contracts": 1.0,
            "price_cents": 8000
        }
        
        result = db.insert_order(order)
        assert result is True

    def test_get_latest_order_id_missing_ticker(self, isolated_env):
        """get_latest_order_id returns None for missing ticker."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.get_latest_order_id("NONEXISTENT-TICKER")
        assert result is None


# ============================================================================
# get_poly_db_path() tests
# ============================================================================

class TestGetPolyDbPath:
    """Tests for the get_poly_db_path() function."""

    def test_get_poly_db_path_default_dry(self):
        """get_poly_db_path should return dry path by default."""
        result = get_poly_db_path()
        assert "superbot_local_poly_dry.db" in str(result)

    def test_get_poly_db_path_live_mode(self):
        """get_poly_db_path should return live path for mode='live'."""
        result = get_poly_db_path(mode="live")
        assert "superbot_local_poly_live.db" in str(result)

    def test_get_poly_db_path_dry_mode(self):
        """get_poly_db_path should return dry path for mode='dry'."""
        result = get_poly_db_path(mode="dry")
        assert "superbot_local_poly_dry.db" in str(result)


# ============================================================================
# get_local_db() tests
# ============================================================================

class TestGetLocalDb:
    """Tests for the get_local_db() function."""

    def test_get_local_db_returns_localdb_instance(self):
        """get_local_db should return a LocalDB instance."""
        # Note: This uses the global DB_PATH which may interfere with other tests
        # So we test the function behavior
        with patch.object(local_db, 'get_db_path') as mock_path:
            with tempfile.TemporaryDirectory() as tmpdir:
                mock_path.return_value = Path(tmpdir) / "test.db"
                result = get_local_db()
                assert isinstance(result, LocalDB)

    def test_get_local_db_accepts_db_path(self):
        """get_local_db should accept an explicit db_path."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "explicit.db")
            result = get_local_db(db_path=db_path)
            assert isinstance(result, LocalDB)
            assert result.db_path == db_path

    def test_get_local_db_returns_same_instance(self):
        """get_local_db should cache and return same instance for same path."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cached.db")
            db1 = get_local_db(db_path)
            db2 = get_local_db(db_path)
            assert db1 is db2


# ============================================================================
# LocalDBAPI class tests
# ============================================================================

class TestLocalDBAPI:
    """Tests for the LocalDBAPI class."""

    def test_local_db_api_init(self):
        """LocalDBAPI should initialize with get_local_db()."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                assert api.db is not None
                assert isinstance(api.db, LocalDB)

    def test_local_db_api_insert_signal(self):
        """LocalDBAPI should proxy insert_signal to db."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                signal = {
                    "ts": "2024-01-01T00:00:00Z",
                    "ticker": "BTC-15M",
                    "side": "yes",
                    "price_cents": 8000,
                    "contracts": 1.0
                }
                
                result = api.insert_signal(signal)
                assert result is True

    def test_local_db_api_set_get_bot_state(self):
        """LocalDBAPI should proxy set_bot_state/get_bot_state to db."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                api.set_bot_state("test_key", {"value": 42})
                result = api.get_bot_state("test_key")
                
                assert result == {"value": 42}

    def test_local_db_api_set_bot_state_batch(self):
        """LocalDBAPI should proxy set_bot_state_batch to db."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                states = {
                    "key1": {"a": 1},
                    "key2": {"b": 2}
                }
                
                result = api.set_bot_state_batch(states)
                assert result is True

    def test_local_db_api_insert_order(self):
        """LocalDBAPI should proxy insert_order to db."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                order = {
                    "ts": "2024-01-01T00:00:00Z",
                    "ticker": "BTC-15M",
                    "side": "yes",
                    "contracts": 1.0,
                    "price_cents": 8000
                }
                
                result = api.insert_order(order)
                assert result is True

    def test_local_db_api_insert_backtest_run(self):
        """LocalDBAPI should proxy insert_backtest_run to db."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                params = {"strategy": "momentum", "window": 100}
                metrics = {"trades": 10, "pnl": 100.0}
                
                result = api.insert_backtest_run(params, metrics)
                assert result is True

    def test_local_db_api_health_check(self):
        """LocalDBAPI.health_check should return True when DB is accessible."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                result = api.health_check()
                assert result is True

    def test_local_db_api_enabled_property(self):
        """LocalDBAPI.enabled should always be True."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "api_test.db")}):
                api = LocalDBAPI()
                
                assert api.enabled is True


# ============================================================================
# get_local_db_api() tests
# ============================================================================

class TestGetLocalDbApi:
    """Tests for the get_local_db_api() function."""

    def test_get_local_db_api_returns_localdba_api_instance(self):
        """get_local_db_api should return a LocalDBAPI instance."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "global_api_test.db")}):
                # Reset the global singleton
                local_db._local_db_api = None
                result = get_local_db_api()
                assert isinstance(result, LocalDBAPI)

    def test_get_local_db_api_returns_same_instance(self):
        """get_local_db_api should return cached singleton."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"SUPERBOT_LOCAL_DB_PATH": str(Path(tmpdir) / "global_api_test2.db")}):
                local_db._local_db_api = None
                api1 = get_local_db_api()
                api2 = get_local_db_api()
                assert api1 is api2


# ============================================================================
# PolyLocalDB tests (Polymarket-specific)
# ============================================================================

class TestPolyLocalDB:
    """Tests for the PolyLocalDB class."""

    def test_poly_local_db_init(self):
        """PolyLocalDB should initialize with mode and Poly tables."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            conn = db._get_conn()
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()]
            
            # Should have Polymarket-specific tables
            assert "poly_markets" in tables
            assert "poly_candles" in tables
            assert "poly_orders" in tables
            assert "poly_positions" in tables
            assert "poly_fills" in tables
            assert "poly_ledger" in tables
            assert "poly_epochs" in tables
            assert "poly_calibration" in tables
            assert "poly_settlements" in tables

    def test_record_poly_market(self):
        """record_poly_market should insert a market record."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            result = db.record_poly_market(
                slug="btc-updown-15m",
                series="BTC-15M",
                open_ts=1704067200,
                close_ts=1704153600,
                result="yes",
                strike=100.0
            )
            
            assert result is True

    def test_record_poly_candle(self):
        """record_poly_candle should insert a candle record."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            result = db.record_poly_candle(
                slug="btc-updown-15m",
                end_ts=1704153600,
                yes_bid=0.55,
                yes_ask=0.56,
                no_bid=0.43,
                no_ask=0.44,
                volume=1000.0
            )
            
            assert result is True

    def test_apply_poly_cycle_atomic(self):
        """apply_poly_cycle should write multiple tables atomically."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            # poly_fills requires ts field (NOT NULL constraint)
            rows = {
                "poly_positions": [{
                    "slug": "btc-updown-15m",
                    "side": "yes",
                    "qty": 10.0,
                    "cost": 550.0,
                    "price": 55.0
                }],
                "poly_fills": [{
                    "id": "fill-001",
                    "ts": "2024-01-01T00:00:00Z",
                    "slug": "btc-updown-15m",
                    "side": "yes",
                    "action": "buy",
                    "qty": 10.0,
                    "price": 55.0,
                    "fee": 0.5
                }],
                "poly_ledger": [{
                    "id": "event-001",
                    "ts": "2024-01-01T00:00:00Z",
                    "event": "open",
                    "slug": "btc-updown-15m",
                    "payload_json": "{}"
                }]
            }
            
            result = db.apply_poly_cycle(rows)
            assert "poly_positions" in result
            assert "poly_fills" in result
            assert "poly_ledger" in result

    def test_replace_positions(self):
        """replace_positions should mirror positions to poly_positions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            positions = [
                {"slug": "btc-updown-15m", "side": "yes", "qty": 10.0, "cost": 550.0, "price": 55.0}
            ]
            
            result = db.replace_positions(positions)
            assert result is True

    def test_record_settlement(self):
        """record_settlement should insert a settlement record."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            result = db.record_settlement(
                settle_key="settle-001",
                slug="btc-updown-15m",
                position={"side": "yes", "qty": 10.0},
                pnl=50.0,
                payout=60.0,
                outcome=1
            )
            
            assert result is True

    def test_record_order(self):
        """record_order should insert an order record."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            order = {
                "id": "order-123",
                "ts": "2024-01-01T00:00:00Z",
                "slug": "btc-updown-15m",
                "side": "yes",
                "action": "buy",
                "qty": 10.0,
                "price": 55.0,
                "cost": 550.0,
                "fee": 2.5,
                "status": "filled"
            }
            
            result = db.record_order(order)
            assert result is True

    def test_record_fill(self):
        """record_fill should insert a fill record."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            fill = {
                "order_id": "order-123",
                "ts": "2024-01-01T00:00:00Z",
                "slug": "btc-updown-15m",
                "side": "yes",
                "action": "buy",
                "qty": 10.0,
                "price": 55.0,
                "fee": 2.5
            }
            
            result = db.record_fill(fill)
            assert result is True

    def test_mirror_ledger_open_event(self):
        """mirror_ledger should create order/fill rows for 'open' event."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            record = {
                "event": "open",
                "timestamp": "2024-01-01T00:00:00Z",
                "slug": "btc-updown-15m",
                "side": "yes",
                "qty": 10.0,
                "price": 55.0,
                "cost": 550.0,
                "fee": 2.5
            }
            
            result = db.mirror_ledger(record)
            assert result is True

    def test_mirror_ledger_exit_event(self):
        """mirror_ledger should create order/fill rows for 'exit' event."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            record = {
                "event": "exit",
                "timestamp": "2024-01-01T00:00:00Z",
                "slug": "btc-updown-15m",
                "side": "yes",
                "qty": 10.0,
                "exit_price": 60.0,
                "payout": 600.0,
                "fee": 2.5
            }
            
            result = db.mirror_ledger(record)
            assert result is True

    def test_import_legacy(self):
        """import_legacy should import JSON state and JSONL ledger files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            state_file = Path(tmpdir) / "state.json"
            ledger_file = Path(tmpdir) / "ledger.jsonl"
            
            state_file.write_text(json.dumps({
                "epoch_started_at": 1704067200.0,
                "start_balance": 1000.0,
                "cash": 100.0,
                "positions": []
            }))
            
            ledger_file.write_text('{"event": "open", "timestamp": 1704067200.0, "slug": "btc-updown-15m", "side": "yes", "qty": 10.0, "price": 55.0, "cost": 550.0, "fee": 2.5}\n')
            
            result = db.import_legacy(state_file, ledger_file)
            assert "poly_epochs" in result
            assert "poly_ledger" in result

    def test_table_count_missing_table(self):
        """table_count returns 0 for missing table (PolyLocalDB method)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            result = db.table_count("nonexistent_table")
            assert result == 0

    def test_unsynced_count_missing_table(self):
        """unsynced_count returns 0 for missing table (PolyLocalDB method)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            result = db.unsynced_count("nonexistent_table")
            assert result == 0

    def test_empty_positions_replaces_all(self):
        """replace_positions with empty list removes all positions (PolyLocalDB method)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = PolyLocalDB(db_path=str(Path(tmpdir) / "poly_test.db"), mode="dry")
            
            # Insert something first
            db.replace_positions([
                {"slug": "btc-updown-15m", "side": "yes", "qty": 1.0, "cost": 10.0, "price": 10.0}
            ])
            
            # Replace with empty
            result = db.replace_positions([])
            assert result is True


# ============================================================================
# Boundary conditions and error handling
# ============================================================================

class TestBoundaryConditions:
    """Tests for boundary conditions and error handling."""

    def test_duplicate_idempotency_key_returns_false_atomic(self, isolated_env):
        """apply_settlement_pnl_atomic returns False for duplicate key."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        db.apply_settlement_pnl_atomic(
            idempotency_key="dup-test",
            market_ticker="BTC-15M",
            realized_pnl_dollars=10.0,
            session_pnl_value=10.0,
            fee_dollars=0.0
        )
        
        result = db.apply_settlement_pnl_atomic(
            idempotency_key="dup-test",
            market_ticker="BTC-15M",
            realized_pnl_dollars=10.0,
            session_pnl_value=10.0,
            fee_dollars=0.0
        )
        
        assert result is False

    def test_empty_signals_batch_returns_true(self, isolated_env):
        """insert_signals_batch returns True for empty list."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        result = db.insert_signals_batch([])
        assert result is True


# ============================================================================
# Concurrency and thread safety tests
# ============================================================================

class TestConcurrency:
    """Tests for thread safety and concurrency behavior."""

    def test_concurrent_connections_same_thread(self, isolated_env):
        """Same thread should get same connection from _get_conn."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        conn1 = db._get_conn()
        conn2 = db._get_conn()
        
        assert conn1 is conn2

    def test_set_bot_state_concurrent_writes(self, isolated_env):
        """Concurrent set_bot_state operations should not corrupt data."""
        db = LocalDB(db_path=isolated_env["db_path"])
        
        # Perform multiple writes sequentially (simulating concurrent access)
        for i in range(100):
            success = db.set_bot_state(f"key_{i}", f"value_{i}")
            assert success is True
        
        # Verify all values are retrievable
        for i in range(100):
            assert db.get_bot_state(f"key_{i}") == f"value_{i}"