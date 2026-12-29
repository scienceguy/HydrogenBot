#!/usr/bin/env python3
"""Local SQLite persistence for Kalshi SuperBot.

All writes go to local SQLite immediately (fast, reliable, offline-capable).
The deprecated auto_sync constructor argument is accepted for compatibility but
ignored; no remote client or background synchronization is started.

Usage:
    from local_db import LocalDB
    db = LocalDB()
    db.insert_signal(signal_data)
    db.set_bot_state("session_pnl", 123.45)
    state = db.get_bot_state("session_pnl")
"""

import hashlib
import os
import json
import shutil
import random
import socket
import sqlite3
import threading
import time
import fcntl
import logging
import math
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
from pathlib import Path

import config

log = logging.getLogger(__name__)

# Rate-limit repeated identical insert_outbox_event error messages:
# suppress duplicates within WINDOW_S seconds so a persistent DB issue
# does not flood the log, while the first occurrence is always recorded.
_log_last_err_ts: dict[str, float] = {}
_LOG_WINDOW_S = 60
_critical_emit_state = threading.local()


def _rate_limit_log(err_str: str) -> bool:
    """Return True if this error string should be logged now.

    Tracks the last timestamp per unique error string; if the same error
    was logged within _LOG_WINDOW_S seconds, the duplicate is suppressed
    (the first occurrence is always emitted).
    """
    global _log_last_err_ts
    now = time.time()
    last = _log_last_err_ts.get(err_str, 0.0)
    if now - last < _LOG_WINDOW_S:
        return False  # suppressed duplicate
    _log_last_err_ts[err_str] = now
    return True


def _add_column_if_missing(conn, table: str, col_spec: str) -> None:
    """ALTER TABLE to add col_spec only when the column is absent.

    col_spec is like "sync_attempts INTEGER DEFAULT 0". Real errors
    (locked/full DB) propagate instead of being swallowed, so a failed
    migration fails loud rather than silently leaving a missing column.
    """
    col_name = col_spec.split(None, 1)[0]
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col_name not in existing:  # reviewed: only ALTER when column absent; real errors propagate
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_spec}")


def _require_columns(conn, table: str, required) -> None:
    """Raise sqlite3.OperationalError if any required column is absent.

    Post-migration validation: a missing column means a swallowed ALTER
    failure, which must fail loud rather than proceed with a broken schema.
    """
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col in required:  # reviewed: fail loud on missing required column instead of swallowing
        if col not in existing:
            raise sqlite3.OperationalError(
                f"required column {col!r} missing on {table!r} after migration")


class ControlStateError(RuntimeError):
    """control_state read/write failed loudly.

    The error is already logged at ERROR with full context before this is
    raised; catching it means the caller must fail closed (e.g. pause
    entries) — never continue on a possibly stale pause state.
    """


class ControlStateBreakerOpen(ControlStateError):
    """control_state circuit breaker is open; DB access was refused."""


class _ControlStateBreaker:
    """Consecutive-failure breaker for control_state table access.

    A control_state DB that keeps erroring must not be hit on every cycle:
    after `threshold` consecutive failures the breaker opens for
    `cooldown_s` and control_state calls raise ControlStateBreakerOpen
    without touching the DB. One success closes it again.
    """

    def __init__(self, threshold: int = 5, cooldown_s: float = 30.0):
        self.threshold = int(threshold)
        self.cooldown_s = float(cooldown_s)
        self._consecutive_failures = 0
        self._opened_at = 0.0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at and (time.time() - self._opened_at) < self.cooldown_s:
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._opened_at = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.threshold:
                if not self._opened_at:
                    log.error(
                        "control_state circuit breaker OPEN after %d consecutive "
                        "failures — refusing DB access for %.0fs",
                        self._consecutive_failures, self.cooldown_s)
                self._opened_at = time.time()


_control_state_breaker = _ControlStateBreaker()

# Local database path — falls back to SUPERBOT_DATA_DIR (V1), then repo-local
# local_data/ to preserve current behavior when neither is set.
DB_DIR = Path(os.environ.get("SUPERBOT_LOCAL_DB_DIR")
              or config.SUPERBOT_DATA_DIR
              or Path(__file__).resolve().parent / "local_data")
DB_DIR.mkdir(exist_ok=True)


def get_db_path() -> Path:
    """Return mode-isolated database path (live vs dry) unless explicitly overridden."""
    if os.environ.get("SUPERBOT_LOCAL_DB_PATH"):
        return Path(os.environ["SUPERBOT_LOCAL_DB_PATH"])
    mode_suffix = "_dry" if config.DRY_RUN else "_live"
    return DB_DIR / f"superbot_local{mode_suffix}.db"


DB_PATH = get_db_path()

# D4: online-backup retention + nightly cadence for the local DBs.
BACKUP_KEEP = 7          # most recent backups to keep per DB
NIGHTLY_INTERVAL_S = 20 * 3600
_PRUNE_EVERY_S = 3600    # min seconds between hourly retention prunes

def default_backup_dir() -> str:
    """Where nightly online backups live (SUPERBOT_DATA_DIR/backups/sqlite)."""
    return str(Path(config.SUPERBOT_DATA_DIR) / "backups" / "sqlite")


_db_init_locks: dict[str, threading.RLock] = {}
_db_init_locks_meta = threading.Lock()


def _db_init_lock(db_path: str) -> threading.RLock:
    """Per-path init lock so concurrent threads cannot race schema migration."""
    with _db_init_locks_meta:
        lock = _db_init_locks.get(db_path)
        if lock is None:
            lock = threading.RLock()
            _db_init_locks[db_path] = lock
        return lock


class LocalDB:
    """Local SQLite database; no credentials or remote services required."""

    # Legacy name retained for local schema/table iteration compatibility.
    SYNC_TABLES = ("bot_state", "pnl_ledger", "signals", "orders", "backtest_runs")

    # D4: source tag for critical integrity events (N3 catalog).
    EVENT_SOURCE = "kalshi_trader"
    SHARED_EXPOSURE_VENUES = ("kalshi", "polymarket_us")

    def __init__(self, db_path: str | None = None, auto_sync: bool = True,
                 backup_dir: str | None = None):
        self.db_path = str(db_path or get_db_path())
        self.backup_dir = backup_dir
        self._local = threading.local()
        self._lock = threading.RLock()
        # compatibility: auto_sync is ignored; SQLite is always local-only.

        with _db_init_lock(self.db_path):
            try:
                self._init_db()
                self._startup_integrity()
            except sqlite3.OperationalError:  # reviewed: migration/lock/disk errors must fail loud, not trigger backup restore or critical emit
                raise
            except sqlite3.DatabaseError as e:
                log.error("Local SQLite DB image corrupted (%s) - attempting verified restore", e)
                if self.restore_latest_backup():
                    self._emit_critical("db.integrity_failed",
                                        {"status": "restored", "db": self.db_path,
                                         "error": str(e)})
                    self._local = threading.local()
                    self._init_db()
                    return
                self._emit_critical("db.integrity_failed",
                                    {"status": "unrecoverable", "db": self.db_path,
                                     "error": str(e)})
                raise

    def _ensure_tmpdir(self) -> None:
        """Ensure the TMPDIR environment variable points to an existing directory.

        SQLite uses TMPDIR for temporary files needed by operations such as
        UPDATE...RETURNING (b-tree creation, sorting). If TMPDIR does not exist,
        SQLite raises SQLITE_IOERR_GETTEMPPATH (error 6410). This method creates
        the directory if needed, matching the unit's User=ubuntu/Group=superbot
        ownership and mode 2770 (setgid rwxrwx---). The mode is explicitly set
        via os.chmod after os.makedirs to ensure it is respected regardless of
        the process umask.
        """
        tmpdir = os.environ.get("TMPDIR")
        if not tmpdir:
            return
        if os.path.isdir(tmpdir):
            return
        # Create the directory; mode 0o2770 (rwxrwx--- with setgid) ensures
        # the superbot group can write, matching the deploy service setup
        # (e.g. TMPDIR=/var/lib/hydrogenbot/tmp/kalshi). os.chmod is used
        # instead of makedirs mode= argument to avoid umask interference.
        os.makedirs(tmpdir, exist_ok=True)
        os.chmod(tmpdir, 0o2770)

    def _get_conn(self) -> sqlite3.Connection:
        """Get or create a dedicated connection per thread for true isolation."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            # Ensure TMPDIR exists before any SQLite operation that may need temp files
            self._ensure_tmpdir()
            # Enable WAL mode and 30s busy timeout for rock-solid concurrency
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return self._local.conn

    def _init_db(self):
        """Create tables if they don't exist."""
        conn = self._get_conn()
        with self._lock:
            # signals table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    type TEXT,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    price_cents INTEGER NOT NULL,
                    edge REAL,
                    model_prob REAL,
                    contracts REAL NOT NULL,
                    reason TEXT,
                    executed INTEGER DEFAULT 0,
                    blocked_reason TEXT,
                    outcome_won INTEGER,
                    outcome_pnl REAL,
                    settled_at TEXT,
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            
            # orders table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,
                    action TEXT DEFAULT 'buy',
                    contracts REAL NOT NULL,
                    price_cents INTEGER NOT NULL,
                    order_id TEXT,
                    status TEXT,
                    fees_dollars REAL,
                    cycles INTEGER,
                    fill_price_cents INTEGER,
                    outcome_won INTEGER,
                    pnl_dollars REAL,
                    settled_at TEXT,
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            _add_column_if_missing(conn, "orders", "action TEXT DEFAULT 'buy'")
            # S1: log minutes_left/edge on orders for calibration (see
            # trader.py order_payload and backfill_signal_outcome).
            _add_column_if_missing(conn, "orders", "minutes_left REAL")
            _add_column_if_missing(conn, "orders", "edge REAL")
            
            # bot_state table (key-value with upsert support)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    synced INTEGER DEFAULT 0,
                    updated_at TEXT DEFAULT (datetime('now'))
                )
            """)
            
            # backtest_runs table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS backtest_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    ev_per_trade REAL,
                    total_pnl REAL,
                    n_trades INTEGER,
                    win_rate REAL,
                    max_drawdown REAL,
                    final_balance REAL,
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)

            # pnl_ledger: idempotent settlement P&L ledger
            # Every settlement P&L is applied exactly once via idempotency_key.
            # Use INSERT ... ON CONFLICT(idempotency_key) DO NOTHING to dedupe.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pnl_ledger (
                    idempotency_key TEXT PRIMARY KEY,
                    market_ticker TEXT NOT NULL,
                    realized_pnl_dollars REAL NOT NULL,
                    fee_dollars REAL NOT NULL DEFAULT 0,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now')),
                    source TEXT NOT NULL DEFAULT 'local',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pnl_ledger_market ON pnl_ledger(market_ticker, applied_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pnl_ledger_synced ON pnl_ledger(synced)")

            # event_outbox: durable outbox for n8n deliveries (N2).
            # critical events are never dropped; telemetry events are drop-oldest
            # when the backlog exceeds a cap. Status: pending | sent | dead.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS event_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    type TEXT NOT NULL,
                    delivery_class TEXT NOT NULL DEFAULT 'critical',
                    payload_json TEXT NOT NULL,
                    venue TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    attempts INTEGER DEFAULT 0,
                    next_attempt_at TEXT DEFAULT (datetime('now')),
                    last_error TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    delivered_at TEXT NOT NULL DEFAULT '',
                    webhook_path TEXT NOT NULL DEFAULT ''
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_outbox_status ON event_outbox(status, next_attempt_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_outbox_event_id ON event_outbox(event_id)")

            # N4: signed control commands from n8n/operators land here first;
            # the trader drains them at the top of each cycle. UNIQUE(nonce)
            # is the replay guard; signature material is stored so the trader
            # can re-verify before acting.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS control_inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    command TEXT NOT NULL,
                    agent_id TEXT NOT NULL DEFAULT '',
                    nonce TEXT NOT NULL UNIQUE,
                    ts INTEGER NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    signature TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_control_inbox_status ON control_inbox(status, created_at)")

            # H1: persistent control state (pause_entries, who set it, when).
            # Survives restarts so a paused bot stays paused until explicit resume.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS control_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT DEFAULT (datetime('now'))
                )
            """)

            # H11: durable inbox for the coding agent — bus messages addressed
            # to it land here when it is not running, so they are not lost.
            # Status: pending | delivered.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bus_inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL UNIQUE,
                    type TEXT,
                    from_agent TEXT,
                    correlation_id TEXT,
                    body TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT DEFAULT (datetime('now')),
                    delivered_at TEXT NOT NULL DEFAULT ''
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bus_inbox_status ON bus_inbox(status, created_at)")

            # T13-32: day-0 real balance snapshot, read once from the venue
            # API and stored here + as a KG fact. All growth reporting
            # references this row, never a prose/default balance.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS day0_balance (
                    venue TEXT PRIMARY KEY,
                    balance REAL NOT NULL,
                    source TEXT NOT NULL,
                    recorded_at TEXT DEFAULT (datetime('now'))
                )
            """)

            # T13-12: raw spot consensus ticks (one row per venue per tick)
            # for edge/latency study; pruned by retention like other telemetry.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS spot_ticks (
                    ts INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    price REAL NOT NULL,
                    bid REAL,
                    ask REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_spot_ticks_symbol_ts ON spot_ticks(symbol, ts)")

            # T15-13: backtest data capture — orderbook depth, BBO, settlements
            # Persisted to Parquet via scheduled collector; retention >3 days.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS orderbook_snapshots (
                    ts INTEGER NOT NULL,
                    venue TEXT NOT NULL,              -- kalshi | polymarket
                    market_id TEXT NOT NULL,          -- ticker (kalshi) or slug (poly)
                    side TEXT NOT NULL,               -- yes | no
                    depth_json TEXT NOT NULL,         -- array of [price, size] levels
                    sequence INTEGER DEFAULT 0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ob_snapshots_venue_market_ts ON orderbook_snapshots(venue, market_id, ts)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS bbo_snapshots (
                    ts INTEGER NOT NULL,
                    venue TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    yes_bid INTEGER,                  -- cents
                    yes_ask INTEGER,
                    no_bid INTEGER,
                    no_ask INTEGER,
                    spread_yes REAL,                  -- ask - bid in cents
                    spread_no REAL,
                    mid_yes REAL,
                    mid_no REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bbo_snapshots_venue_market_ts ON bbo_snapshots(venue, market_id, ts)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS settlement_data (
                    ts INTEGER NOT NULL,
                    venue TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    settled_yes INTEGER,              -- 0 or 100 cents
                    strike REAL,
                    close_time TEXT,
                    expiration_value REAL             -- raw underlying price at settlement
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_settlement_venue_market_ts ON settlement_data(venue, market_id, ts)")

    # H9: write-ahead order intent — pending_send records the intent
            # to place an order BEFORE the REST call. If the process crashes,
            # reconcile_on_startup reads pending_send and resolves (confirm fill
            # or cancel). Status: pending | confirmed | cancelled | failed.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_send (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL UNIQUE,
                    ticker TEXT NOT NULL,
                    side TEXT NOT NULL,           -- yes | no
                    price_cents INTEGER NOT NULL, -- limit price
                    contracts REAL NOT NULL,
                    dollar_risk REAL NOT NULL,
                    venue TEXT NOT NULL,          -- kalshi | polymarket
                    mode TEXT NOT NULL,           -- live | dry
                    created_at TEXT DEFAULT (datetime('now')),
                    status TEXT NOT NULL DEFAULT 'pending',
                    confirmed_at TEXT DEFAULT '',
                    venue_order_id TEXT DEFAULT '',
                    venue_status TEXT DEFAULT ''
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_send_status ON pending_send(status, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_send_order_id ON pending_send(order_id)")

            # Shared cross-venue exposure snapshots and durable reservations.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS venue_exposure_snapshots (
                    venue TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK(mode IN ('dry', 'live')),
                    cash REAL NOT NULL,
                    exposure REAL NOT NULL,
                    asset_exposure_json TEXT NOT NULL,
                    source_ts REAL NOT NULL,
                    written_at REAL NOT NULL,
                    PRIMARY KEY (venue, mode)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS correlated_reservations (
                    order_id TEXT PRIMARY KEY,
                    venue TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK(mode IN ('dry', 'live')),
                    asset TEXT NOT NULL,
                    dollars REAL NOT NULL CHECK(dollars > 0),
                    status TEXT NOT NULL CHECK(status IN ('pending', 'confirmed', 'released')),
                    created_at REAL NOT NULL,
                    confirmed_at REAL,
                    released_at REAL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_correlated_mode_asset_status
                ON correlated_reservations(mode, asset, status)
            """)

            # H8: latency measurement — per-stage timing for event-driven wake
            conn.execute("""
                CREATE TABLE IF NOT EXISTS latency_measurements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stage TEXT NOT NULL,          -- e.g., 'poll', 'eval', 'order', 'ack'
                    duration_ms REAL NOT NULL,
                    event_id TEXT,                -- correlation to control/event
                    venue TEXT,
                    mode TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_latency_stage ON latency_measurements(stage, created_at)")

            # J8: alert history for de-duplication (scheduled jobs).
            # Tracks which alerts have been sent so we don't spam the operator.
            # Key = job_name + alert_key (deterministic from job output).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alert_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_name TEXT NOT NULL,
                    alert_key TEXT NOT NULL,      -- hash of alert content for dedup
                    alert_type TEXT,              -- e.g., 'heartbeat', 'sync_lag', 'position', 'digest'
                    payload_json TEXT NOT NULL,   -- the full alert payload
                    sent_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(job_name, alert_key)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_history_job ON alert_history(job_name, sent_at)")

            # D3: durable per-row sync bookkeeping + quarantine for poison rows.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_quarantine (
                    table_name TEXT NOT NULL,
                    pk TEXT NOT NULL,
                    row_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    quarantined_at TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (table_name, pk)
                )
            """)

            # D1: venue/mode/origin_host/schema_version on all activity tables.
            # Added via ALTER TABLE so existing databases are migrated in place.
            for _table, _cols in (
                ("signals", ("venue TEXT DEFAULT '', mode TEXT DEFAULT '', origin_host TEXT DEFAULT '', schema_version TEXT DEFAULT '1'")),
                ("signals", ("spot REAL, strike REAL, minutes_left REAL, volatility REAL")),
                ("orders", ("venue TEXT DEFAULT '', mode TEXT DEFAULT '', origin_host TEXT DEFAULT '', schema_version TEXT DEFAULT '1'")),
                ("bot_state", ("venue TEXT DEFAULT '', mode TEXT DEFAULT '', origin_host TEXT DEFAULT '', schema_version TEXT DEFAULT '1'")),
                ("pnl_ledger", ("venue TEXT DEFAULT '', mode TEXT DEFAULT '', origin_host TEXT DEFAULT '', schema_version TEXT DEFAULT '1'")),
                ("backtest_runs", ("venue TEXT DEFAULT '', mode TEXT DEFAULT '', origin_host TEXT DEFAULT '', schema_version TEXT DEFAULT '1'")),
                # D3: persistent per-row retry bookkeeping (attempts survive
                # restarts; backoff is enforced in the SELECT, not in memory).
                ("signals", "sync_attempts INTEGER DEFAULT 0, last_error TEXT, next_attempt_at TEXT"),
                ("orders", "sync_attempts INTEGER DEFAULT 0, last_error TEXT, next_attempt_at TEXT"),
                ("bot_state", "sync_attempts INTEGER DEFAULT 0, last_error TEXT, next_attempt_at TEXT"),
                ("pnl_ledger", "sync_attempts INTEGER DEFAULT 0, last_error TEXT, next_attempt_at TEXT"),
                ("backtest_runs", "sync_attempts INTEGER DEFAULT 0, last_error TEXT, next_attempt_at TEXT"),
                # N2/N3: delivery timestamp for outbox metrics, and the webhook
                # path to deliver to (event type alone cannot route).
                ("event_outbox", "delivered_at TEXT NOT NULL DEFAULT ''"),
                ("event_outbox", "webhook_path TEXT NOT NULL DEFAULT ''"),
                # I2: atomic delivery claim, so two senders never deliver a row twice.
                ("event_outbox", "claimed_at TEXT NOT NULL DEFAULT ''"),
            ):
                for _col in _cols.split(", "):
                    _add_column_if_missing(conn, _table, _col)  # reviewed: replace try/except swallow; real errors propagate

            # Create indexes for common queries
            conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_ticker ON signals(ticker)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_synced ON signals(synced)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_ticker ON orders(ticker)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_synced ON orders(synced)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bot_state_synced ON bot_state(synced)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_backtest_synced ON backtest_runs(synced)")

            # Post-migration schema validation (audit): fail loud on missing
            # columns rather than letting swallowed ALTER failures leave a
            # broken schema (lines 262-275 and 566-591 swallow ALTER errors).
            _require_columns(conn, "orders", ("action", "minutes_left", "edge"))  # reviewed: orders must carry action/minutes_left/edge after migration
            for _t in ("signals", "orders", "bot_state", "pnl_ledger", "backtest_runs"):
                _require_columns(conn, _t, ("sync_attempts", "last_error", "next_attempt_at"))  # reviewed: sync bookkeeping columns must exist on every sync table

            conn.commit()
            log.info("Local database initialized at %s", self.db_path)

    # ── signals ──────────────────────────────────────────────────────────────────

    # Valid columns for the signals table (schema defined in _create_tables)
    _SIGNAL_COLUMNS = {
        "ts", "type", "ticker", "side", "price_cents", "edge", "model_prob",
        "contracts", "reason", "executed", "blocked_reason", "outcome_won",
        "outcome_pnl", "settled_at", "synced", "venue", "mode", "origin_host",
        "schema_version", "spot", "strike", "minutes_left", "volatility",
    }

    def insert_signal(self, signal_data: Dict[str, Any]) -> bool:
        """Insert a new trade signal locally. Only whitelisted columns are inserted."""
        data = dict(signal_data)
        if not data.get("type"):
            data["type"] = "taker"
        required = ("ts", "ticker", "side", "price_cents", "contracts")
        missing = [f for f in required if f not in data]
        if missing:
            log.warning("insert_signal: missing required fields %s", ", ".join(missing))
            return False
        
        # Whitelist: only insert known columns to prevent schema drift / NULL injection
        columns = [c for c in data.keys() if c in self._SIGNAL_COLUMNS]
        if not columns:
            log.warning("insert_signal: no valid columns after whitelist")
            return False
        
        conn = self._get_conn()
        with self._lock:
            try:
                placeholders = ", ".join(["?" for _ in columns])
                values = [data.get(c) for c in columns]
                # Add synced=0
                columns.append("synced")
                placeholders += ", ?"
                values.append(0)
                
                sql = f"INSERT INTO signals ({', '.join(columns)}) VALUES ({placeholders})"
                conn.execute(sql, values)
                conn.commit()
                return True
            except Exception as e:
                log.warning("insert_signal error: %s", e)
                return False

    def insert_signals_batch(self, signals: List[Dict[str, Any]]) -> bool:
        """Insert multiple signals in a single transaction. Only whitelisted columns are inserted."""
        if not signals:
            return True
        
        required = ("ts", "ticker", "side", "price_cents", "contracts")
        clean = []
        for s in signals:
            item = dict(s)
            if not item.get("type"):
                item["type"] = "taker"
            missing = [f for f in required if f not in item]
            if missing:
                log.warning("insert_signals_batch: skipping signal missing %s", ", ".join(missing))
                continue
            # Whitelist: only keep known columns
            item = {k: v for k, v in item.items() if k in self._SIGNAL_COLUMNS}
            if not item:
                log.warning("insert_signals_batch: skipping signal with no valid columns after whitelist")
                continue
            clean.append(item)
        
        if not clean:
            return False
        
        conn = self._get_conn()
        with self._lock:
            try:
                # Union of keys across the batch: a later row missing a column
                # that the first row had would otherwise get NULL and abort the
                # whole executemany, dropping every row in the batch.
                columns = list(dict.fromkeys(k for s in clean for k in s))
                placeholders = ", ".join(["?" for _ in columns]) + ", 0"
                columns.append("synced")

                sql = f"INSERT INTO signals ({', '.join(columns)}) VALUES ({placeholders})"
                values = []
                for s in clean:
                    row = [s.get(c) for c in columns[:-1]]
                    row.append(0)  # synced
                    values.append(row)
                
                conn.executemany(sql, values)
                conn.commit()
                return True
            except Exception as e:
                log.warning("insert_signals_batch error: %s", e)
                return False

    # ── orders ──────────────────────────────────────────────────────────────────

    def insert_order(self, order_data: Dict[str, Any]) -> bool:
        """Insert a new order record locally."""
        conn = self._get_conn()
        with self._lock:
            try:
                valid_cols = {
                    "ts", "ticker", "side", "action", "contracts", "price_cents",
                    "order_id", "status", "fees_dollars", "cycles", "fill_price_cents",
                    "outcome_won", "pnl_dollars", "settled_at", "minutes_left", "edge"
                }
                filtered = {k: v for k, v in order_data.items() if k in valid_cols}
                columns = list(filtered.keys())
                placeholders = ", ".join(["?" for _ in columns])
                values = [filtered.get(c) for c in columns]
                columns.append("synced")
                placeholders += ", ?"
                values.append(0)
                
                sql = f"INSERT INTO orders ({', '.join(columns)}) VALUES ({placeholders})"
                conn.execute(sql, values)
                conn.commit()
                return True
            except Exception as e:
                log.warning("insert_order error: %s", e)
                return False

    def update_order_settlement(self, order_id: str, *, fill_price_cents: Optional[int],
                                outcome_won: Optional[bool], pnl_dollars: Optional[float],
                                settled_at: str, ticker: Optional[str] = None) -> bool:
        """Mark a local order row as settled with outcome fields.

        Matches on order_id first; falls back to the latest still-open row for
        `ticker` (dry-run rows where order_id may differ). Never touches the
        `synced` flag: outcome columns stay local-only (the remote orders table
        has no such columns), and the periodic sync pushes `status='settled'`
        on its own schedule.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                won = None if outcome_won is None else int(bool(outcome_won))
                if order_id:
                    cur = conn.execute(
                        """UPDATE orders
                              SET status = 'settled',
                                  fill_price_cents = ?,
                                  outcome_won = ?,
                                  pnl_dollars = ?,
                                  settled_at = ?
                            WHERE order_id = ?""",
                        (fill_price_cents, won, pnl_dollars, settled_at, order_id),
                    )
                    if cur.rowcount > 0:
                        conn.commit()
                        return True
                if ticker:
                    cur = conn.execute(
                        """UPDATE orders
                              SET status = 'settled',
                                  fill_price_cents = ?,
                                  outcome_won = ?,
                                  pnl_dollars = ?,
                                  settled_at = ?
                            WHERE id = (SELECT id FROM orders
                                         WHERE ticker = ? AND settled_at IS NULL
                                         ORDER BY id DESC LIMIT 1)""",
                        (fill_price_cents, won, pnl_dollars, settled_at, ticker),
                    )
                    if cur.rowcount > 0:
                        conn.commit()
                        return True
                log.warning("update_order_settlement: no open orders row for order_id=%s ticker=%s",
                            order_id, ticker)
                return False
            except Exception as e:
                log.warning("update_order_settlement(%s, %s) error: %s", order_id, ticker, e)
                return False

    def backfill_signal_outcome(self, ticker: str, side: str, price_cents: int,
                                settled_at: str, outcome_pnl: float,
                                outcome_won: bool) -> bool:
        """Backfill the source signal's outcome_pnl / settled_at / executed
        once an order settles. Links order to signal by ticker + side +
        price_cents, picking the most recent signal at/before settled_at.
        Purely observational (calibration); never changes money, sizing, or
        gating decisions.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                won = int(bool(outcome_won))
                cur = conn.execute(
                    """UPDATE signals
                          SET outcome_pnl = ?,
                              settled_at = ?,
                              executed = 1,
                              outcome_won = ?
                        WHERE id = (
                            SELECT id FROM signals
                             WHERE ticker = ? AND side = ? AND price_cents = ?
                               AND ts <= ?
                            ORDER BY ts DESC LIMIT 1
                        )""",
                    (outcome_pnl, settled_at, won, ticker, side, price_cents, settled_at),
                )
                if cur.rowcount > 0:
                    conn.commit()
                    return True
                conn.rollback()  # reviewed: 0-row UPDATE still opens a transaction; release the lock
                log.debug("backfill_signal_outcome: no matching signal for %s %s %dc",
                          ticker, side, price_cents)
                return False
            except Exception as e:
                log.warning("backfill_signal_outcome(%s, %s, %d) error: %s",
                            ticker, side, price_cents, e)
                conn.rollback()  # reviewed: rollback on exception path to avoid leaked transaction
                return False

    # ── bot_state ───────────────────────────────────────────────────────────────

    def set_bot_state(self, key: str, value: Any) -> bool:
        """Set a bot state key-value pair (upsert) locally."""
        conn = self._get_conn()
        with self._lock:
            try:
                value_json = json.dumps(value)
                ts = datetime.now(timezone.utc).isoformat()
                conn.execute("""
                    INSERT INTO bot_state (key, value_json, ts, synced)
                    VALUES (?, ?, ?, 0)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        ts = excluded.ts,
                        synced = 0,
                        updated_at = datetime('now')
                """, (key, value_json, ts))
                conn.commit()
                return True
            except Exception as e:
                log.warning("set_bot_state error: %s", e)
                return False

    def set_bot_state_batch(self, states: Dict[str, Any]) -> bool:
        """Set multiple bot state key-value pairs in a single transaction."""
        conn = self._get_conn()
        with self._lock:
            try:
                ts = datetime.now(timezone.utc).isoformat()
                for key, value in states.items():
                    value_json = json.dumps(value)
                    conn.execute("""
                        INSERT INTO bot_state (key, value_json, ts, synced)
                        VALUES (?, ?, ?, 0)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            ts = excluded.ts,
                            synced = 0,
                            updated_at = datetime('now')
                    """, (key, value_json, ts))
                conn.commit()
                return True
            except Exception as e:
                log.warning("set_bot_state_batch error: %s", e)
                return False

    def get_bot_state(self, key: str) -> Optional[Any]:
        """Get a bot state value by key from local database."""
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT value_json FROM bot_state WHERE key = ?", (key,)
                ).fetchone()
                if row:
                    return json.loads(row["value_json"])
                return None
            except Exception as e:
                log.warning("get_bot_state(%s) error: %s", key, e)
                return None

    def get_all_bot_state(self) -> Dict[str, Any]:
        """Get all bot state as a dictionary."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute("SELECT key, value_json FROM bot_state").fetchall()
                return {row["key"]: json.loads(row["value_json"]) for row in rows}
            except Exception as e:
                log.warning("get_all_bot_state error: %s", e)
                return {}

    # ── pnl_ledger (idempotent settlement P&L) ───────────────────────────

    def apply_settlement_pnl(self, idempotency_key: str, market_ticker: str,
                             realized_pnl_dollars: float, fee_dollars: float = 0.0,
                             source: str = "local", venue: str = "",
                             mode: str = "", origin_host: str = "") -> bool:
        """Apply settlement P&L exactly once via idempotency key.

        Returns True if the P&L was newly applied, False if it was already
        recorded (duplicate key), None if the write failed. Callers must treat
        None as "not recorded" and book the P&L locally — returning False on
        error made a locked/full database silently swallow realized P&L.
        Uses INSERT ... ON CONFLICT DO NOTHING so concurrent processes can't
        double-count.

        D1: venue/mode/origin_host are stored on the row so Polymarket and
        Kalshi activity can be distinguished in the shared ledger.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                ts = datetime.now(timezone.utc).isoformat()
                cursor = conn.execute(
                    """
                    INSERT INTO pnl_ledger
                        (idempotency_key, market_ticker, realized_pnl_dollars,
                         fee_dollars, applied_at, source, venue, mode,
                         origin_host, synced)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (idempotency_key, market_ticker, realized_pnl_dollars,
                     fee_dollars, ts, source, venue, mode, origin_host),
                )
                conn.commit()
                # I8: rowcount is 0 on a conflict, same contract as
                # apply_poly_settlement (SELECT changes() adds a round-trip).
                return cursor.rowcount > 0
            except Exception as e:
                log.warning("apply_settlement_pnl(%s, %s) error: %s",
                            idempotency_key, market_ticker, e)
                return None

    def apply_settlement_pnl_atomic(self, idempotency_key: str, market_ticker: str,
                                    realized_pnl_dollars: float, session_pnl_value: float,
                                    fee_dollars: float = 0.0, source: str = "local",
                                    venue: str = "", mode: str = "", origin_host: str = "") -> Optional[bool]:
        """Apply settlement P&L atomically in a single transaction.

        Inserts an idempotent row into pnl_ledger and, on success, UPSERTs
        bot_state.session_pnl. Guarantees no open transaction left on any path
        (commit/rollback on every exit).

        Returns True  when both the ledger row and session_pnl were newly set.
        Returns False when the ledger row was a duplicate (rolled back clean,
        session_pnl left untouched).
        Returns None  when an exception occurred (rolled back, session_pnl unchanged).
        """
        conn = self._get_conn()
        with self._lock:
            try:
                ts = datetime.now(timezone.utc).isoformat()
                # 1) Insert idempotent pnl_ledger row
                cursor = conn.execute(
                    """
                    INSERT INTO pnl_ledger
                        (idempotency_key, market_ticker, realized_pnl_dollars,
                         fee_dollars, applied_at, source, venue, mode,
                         origin_host, synced)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (idempotency_key, market_ticker, realized_pnl_dollars,
                     fee_dollars, ts, source, venue, mode, origin_host),
                )
                if cursor.rowcount <= 0:  # reviewed: duplicate key -> rollback clean, do NOT touch session_pnl
                    conn.rollback()
                    return False
                # 2) UPSERT bot_state.session_pnl
                conn.execute(
                    """
                    INSERT INTO bot_state (key, value_json, ts, synced)
                    VALUES (?, ?, ?, 0)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        ts = excluded.ts,
                        synced = 0,
                        updated_at = datetime('now')
                    """,
                    ('session_pnl', json.dumps(session_pnl_value), ts),
                )
                conn.commit()
                return True
            except Exception as e:
                log.warning("apply_settlement_pnl_atomic(%s, %s) error: %s",
                            idempotency_key, market_ticker, e)
                conn.rollback()
                return None

    def apply_poly_settlement(self, idempotency_key: str, market_slug: str,
                              realized_pnl_dollars: float, state_dict: Dict[str, Any],
                              venue: str = "polymarket_us", mode: str = "dry",
                              fee_dollars: float = 0.0) -> bool:
        """Atomically apply Polymarket settlement P&L and save state in one transaction.

        Writes the idempotent pnl_ledger row AND a bot_state snapshot in a
        single SQLite transaction. State is only saved when the ledger row is
        newly inserted (not a duplicate), so a crash between the DB write and
        the JSON snapshot can never double-credit.

        Returns True if newly applied, False if duplicate, None on error.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                ts = datetime.now(timezone.utc).isoformat()
                origin = socket.gethostname()
                cursor = conn.execute(
                    """
                    INSERT INTO pnl_ledger
                        (idempotency_key, market_ticker, realized_pnl_dollars,
                         fee_dollars, applied_at, source, venue, mode,
                         origin_host, synced)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (idempotency_key, market_slug, realized_pnl_dollars,
                     fee_dollars, ts, "local", venue, mode, origin),
                )
                new_rows = cursor.rowcount > 0
                if new_rows:
                    # Only persist state when this is a new settlement.
                    value_json = json.dumps(state_dict)
                    conn.execute(
                        """
                        INSERT INTO bot_state (key, value_json, ts, synced)
                        VALUES (?, ?, ?, 0)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            ts = excluded.ts,
                            synced = 0,
                            updated_at = datetime('now')
                        """,
                        (f"poly_us_state:{mode}", value_json, ts),
                    )
                conn.commit()
                return new_rows
            except Exception as e:
                try:
                    conn.rollback()
                except Exception:
                    pass
                log.warning("apply_poly_settlement(%s) error: %s",
                            idempotency_key, e)
                return None

    def get_total_realized_pnl(self, venue: str = "") -> float:
        """Sum of applied realized P&L (net of fees) for one venue.

        Defaults to the Kalshi rows (venue ''/NULL). Both traders share this
        DB, so an unfiltered sum would blend Poly settlements into Kalshi's
        session P&L.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(realized_pnl_dollars), 0.0) "
                    "FROM pnl_ledger WHERE COALESCE(venue, '') = ?",
                    (venue,),
                ).fetchone()
                return float(row[0]) if row else 0.0
            except Exception as e:
                log.warning("get_total_realized_pnl error: %s", e)
                return 0.0

    def get_unsynced_pnl_rows(self) -> list:
        """Get unsynced pnl_ledger rows with the legacy synced flag clear."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT * FROM pnl_ledger WHERE synced = 0 ORDER BY created_at LIMIT 100"
                ).fetchall()
                return [dict(r) for r in rows]
            except Exception as e:
                log.warning("get_unsynced_pnl_rows error: %s", e)
                return []

    # Alias for API consistency
    get_unsynced_pnl_ledger = get_unsynced_pnl_rows

    def get_unsynced_bot_state(self) -> list:
        """Get unsynced bot_state rows with the legacy synced flag clear."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT * FROM bot_state WHERE synced = 0 ORDER BY updated_at LIMIT 100"
                ).fetchall()
                return [dict(r) for r in rows]
            except Exception as e:
                log.warning("get_unsynced_bot_state error: %s", e)
                return []

    def get_unsynced_signals(self) -> list:
        """Get unsynced signals rows with the legacy synced flag clear."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT * FROM signals WHERE synced = 0 ORDER BY created_at LIMIT 100"
                ).fetchall()
                return [dict(r) for r in rows]
            except Exception as e:
                log.warning("get_unsynced_signals error: %s", e)
                return []

    def get_unsynced_orders(self) -> list:
        """Get unsynced orders rows with the legacy synced flag clear."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT * FROM orders WHERE synced = 0 ORDER BY created_at LIMIT 100"
                ).fetchall()
                return [dict(r) for r in rows]
            except Exception as e:
                log.warning("get_unsynced_orders error: %s", e)
                return []

    def get_sync_status(self) -> Dict[str, int]:
        """Return counts of unsynced rows across all tables."""
        conn = self._get_conn()
        status = {}
        with self._lock:
            for table in self.SYNC_TABLES:
                try:
                    count = conn.execute(f"SELECT count(*) FROM {table} WHERE synced = 0").fetchone()[0]
                    status[table] = int(count)
                except Exception:
                    status[table] = 0
        return status

    def get_latest_order_id(self, ticker: str) -> Optional[str]:
        """Find the latest order_id for a ticker from the local database."""
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT order_id FROM orders WHERE ticker = ? ORDER BY id DESC LIMIT 1",
                    (ticker,),
                ).fetchone()
                if row and row[0]:
                    return row[0]
            except Exception:
                pass
        return None

    def mark_pnl_synced(self, idempotency_key: str) -> bool:
        """Set the legacy synced flag on a local pnl_ledger row."""
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute(
                    "UPDATE pnl_ledger SET synced = 1 WHERE idempotency_key = ?",
                    (idempotency_key,),
                )
                conn.commit()
                return True
            except Exception as e:
                log.warning("mark_pnl_synced(%s) error: %s", idempotency_key, e)
                return False

    def delete_pnl_ledger_entry(self, idempotency_key: str) -> bool:
        """Delete a pnl_ledger entry by idempotency key.
        
        Used to remove a duplicate local record before retrying a workflow.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute(
                    "DELETE FROM pnl_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                )
                conn.commit()
                return True
            except Exception as e:
                log.warning("delete_pnl_ledger_entry(%s) error: %s", idempotency_key, e)
                return False

    # ── event_outbox (N1) ──────────────────────────────────────────────

    def insert_outbox_event(self, event_type: str, payload_json: str,
                            delivery_class: str = "critical",
                            venue: str = "", mode: str = "",
                            event_id: Optional[str] = None,
                            webhook_path: str = "") -> Optional[int]:
        """Insert an event into the durable outbox. Returns the row id or None."""
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute("""
                    INSERT INTO event_outbox
                        (event_id, type, delivery_class, payload_json, venue, mode,
                         webhook_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (event_id, event_type, delivery_class, payload_json, venue,
                      mode, webhook_path))
                conn.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError as e:
                # UNIQUE constraint on event_id fired. This can happen on
                # replay/reset when the same event_id is reused. Query for
                # the existing row and return its rowid so the caller can
                # continue (e.g. mark it sent). For genuine constraint
                # violations that are not duplicate-key, re-raise.
                #
                # The event_outbox table has event_id TEXT NOT NULL UNIQUE
                # (schema line 272). If this is a duplicate-key error, return
                # the existing rowid so the event is still durably recorded.
                try:
                    row = conn.execute(
                        "SELECT id FROM event_outbox WHERE event_id = ?",
                        (event_id,),
                    ).fetchone()
                    if row:
                        log.debug(
                            "insert_outbox_event: duplicate event_id %s, "
                            "returning existing rowid %s",
                            event_id, row[0],
                        )
                        return row[0]
                    # No existing row — this is a genuine constraint violation
                    # that is not a duplicate key; re-raise.
                    raise
                except sqlite3.IntegrityError:
                    # Still an IntegrityError after the SELECT — re-raise.
                    raise
            except Exception as e:
                err_str = str(e)
                if _rate_limit_log(err_str):
                    log.warning("insert_outbox_event(%s) error: %s", event_type, e)
                return None

    def insert_gate_log(self, rec: dict) -> bool:
        """Insert one row into the gate_log table.

        Called from gates.py:_write_log() when a gate-decision sink is registered.
        When no sink is registered the caller (gates.py) still writes the JSONL
        record only — this method is a no-op via the sink-default-off path.

        The record dict should contain at least: ticker, side, decision.
        Optional keys: reasons_json (list), metrics_json (dict), ts (epoch iso).

        Returns True when the row was newly inserted, False when the DB write
        failed (the JSONL record in gates.log is unaffected — it is written
        before this call and its failure is already handled separately).
        """
        # Whitelist: only known gate_log columns to prevent schema drift / NULL injection
        _GATE_LOG_COLUMNS = {
            "ts", "ticker", "side", "decision", "reasons_json", "metrics_json"
        }
        data = {k: v for k, v in rec.items() if k in _GATE_LOG_COLUMNS}
        # The *_json columns hold serialized JSON: a list/dict value would
        # bind raw to sqlite and raise, so encode it here (a str passes
        # through unchanged because warnings/errors already JSON-encoded).
        for key in ("reasons_json", "metrics_json"):
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                data[key] = json.dumps(value, default=str)
        if not data.get("ticker") or not data.get("side") or not data.get("decision"):
            log.warning(
                "insert_gate_log: missing required fields ticker/side/decision"
            )
            return False

        conn = self._get_conn()
        with self._lock:
            try:
                columns = list(data.keys())
                placeholders = ", ".join(["?" for _ in columns])
                values = [data.get(c) for c in columns]
                sql = f"INSERT INTO gate_log ({', '.join(columns)}) VALUES ({placeholders})"
                conn.execute(sql, values)
                conn.commit()
                return True
            except Exception as e:
                log.warning("insert_gate_log error for %s: %s", rec.get("ticker", "?"), e)
                return False

    def get_pending_outbox_events(self, limit: int = 100,
                                  lane: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return pending outbox events whose next_attempt_at <= now, ordered by
        delivery_class (critical first, then normal, then telemetry) then
        created_at. Critical events are always selected before others.
        `lane` restricts the query to one N2 lane.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                # julianday parses both SQLite's 'YYYY-MM-DD HH:MM:SS' and the
                # Python isoformat written by mark_outbox_dead, so rows written
                # by either path compare correctly against 'now'.
                now = datetime.now(timezone.utc).isoformat()
                lane_filter = " AND delivery_class = ?" if lane else ""
                params: list = [now]
                if lane:
                    params.append(lane)
                params.append(limit)
                rows = conn.execute(f"""
                    SELECT id, event_id, type, delivery_class, payload_json,
                           venue, mode, created_at, attempts, next_attempt_at,
                           last_error, status, webhook_path
                    FROM event_outbox
                    WHERE status = 'pending'
                      AND julianday(next_attempt_at) <= julianday(?)
                      {lane_filter}
                    ORDER BY
                        CASE delivery_class WHEN 'critical' THEN 0
                                            WHEN 'normal' THEN 1 ELSE 2 END,
                        created_at ASC
                    LIMIT ?
                """, params).fetchall()
                return [dict(zip(
                    ["id", "event_id", "type", "delivery_class", "payload_json",
                     "venue", "mode", "created_at", "attempts", "next_attempt_at",
                     "last_error", "status", "webhook_path"], row)) for row in rows]
            except Exception as e:
                log.warning("get_pending_outbox_events error: %s", e)
                return []

    @staticmethod
    def _execute_outbox_write(conn: sqlite3.Connection, sql: str,
                              params: Any = ()) -> list:
        """Retry one write after rolling back a stale SQLite read snapshot.

        BEGIN IMMEDIATE takes the WAL write lock at transaction start, so the
        write never has to upgrade a read snapshot it already holds: that
        upgrade returns SQLITE_BUSY / SQLITE_BUSY_SNAPSHOT without waiting the
        configured busy_timeout (sqlite.org/forum/forumpost/04ed1d235b,
        sqlite.org/lockingv3.html, sqlite.org/wal.html). Acquiring the lock up
        front lets the existing 30s busy_timeout do the waiting, which is the
        single-writer friendly path for this queue-style table
        (bugsink.com/blog/database-transactions).
        """
        for attempt in range(5):
            try:
                # Real drivers get an explicit immediate transaction; wrapper
                # and fake connections keep ownership of their own boundaries.
                if isinstance(conn, sqlite3.Connection) and not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(sql, params).fetchall()
                conn.commit()
                return rows
            except sqlite3.OperationalError as e:
                conn.rollback()
                if attempt == 4 or e.sqlite_errorcode not in (
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY_SNAPSHOT):
                    raise
                # Competing outbox writers hold the lock for real intervals;
                # an immediate second attempt fails the same way.
                time.sleep(0.05 * (attempt + 1))
            except Exception:
                conn.rollback()
                raise

    def claim_pending_outbox_events(self, limit: int = 100,
                                    lane: Optional[str] = None,
                                    claim_ttl_seconds: int = 300,
                                    critical_ttl_seconds: int = 30
                                    ) -> List[Dict[str, Any]]:
        """Atomically claim pending outbox rows for one delivery attempt (I2).

        Two senders (the per-lane sender and the shutdown drain) must never
        deliver the same row twice. A single UPDATE flips the rows to
        'sending', so only one claimer can see them. A claim older than
        claim_ttl_seconds is reclaimable: a process that died mid-delivery
        must not strand the row forever.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                now = datetime.now(timezone.utc).isoformat()
                lane_filter = " AND delivery_class = ?" if lane else ""
                params: list = [now, now, f"-{int(claim_ttl_seconds)} seconds"]
                # Critical lane uses shorter TTL so stuck critical messages
                # don't block the lane for 5 minutes.
                if lane == "critical":
                    params = [now, now, f"-{int(critical_ttl_seconds)} seconds"]
                if lane:
                    params.append(lane)
                params.append(limit)
                rows = self._execute_outbox_write(conn, f"""
                    UPDATE event_outbox
                    SET status = 'sending', claimed_at = ?
                    WHERE id IN (
                        SELECT id FROM event_outbox
                        WHERE ((status = 'pending'
                                AND julianday(next_attempt_at) <= julianday(?))
                               OR (status = 'sending' AND claimed_at != ''
                                   AND julianday(claimed_at) <= julianday('now', ?)))
                          {lane_filter}
                        ORDER BY
                            CASE delivery_class WHEN 'critical' THEN 0
                                                WHEN 'normal' THEN 1 ELSE 2 END,
                            created_at ASC
                        LIMIT ?
                    )
                    RETURNING id, event_id, type, delivery_class, payload_json,
                              venue, mode, created_at, attempts, next_attempt_at,
                              last_error, status, webhook_path
                """, params)
                return [dict(zip(
                    ["id", "event_id", "type", "delivery_class", "payload_json",
                     "venue", "mode", "created_at", "attempts", "next_attempt_at",
                     "last_error", "status", "webhook_path"], row)) for row in rows]
            except Exception as e:
                log.warning("claim_pending_outbox_events error: %s", e)
                # The per-thread connection is cached in _local.conn and _get_conn()
                # never recreates it, so a connection that raised is reused for the
                # life of the thread and the same failure recurs forever. Measured
                # on the live kalshi dry trader: ~44 failures a minute on the
                # critical sender, tens of thousands of absorbed exceptions, while
                # the normal sender in the same process stays healthy. Drop the
                # cached connection so the next call opens a fresh one - a fresh
                # connection was measured to succeed 135 times against a faithful
                # copy of the same DB.
                self._local.conn = None
                return []

    def mark_outbox_sent(self, event_id: int) -> bool:
        """Mark an outbox event as sent; record the delivery timestamp (N2)."""
        conn = self._get_conn()
        with self._lock:
            try:
                self._execute_outbox_write(
                    conn,
                    "UPDATE event_outbox SET status = 'sent', "
                    "delivered_at = datetime('now') WHERE id = ?",
                    (event_id,),
                )
                return True
            except Exception as e:
                log.warning("mark_outbox_sent(%s) error: %s", event_id, e)
                return False

    def mark_outbox_dead(self, event_id: int, last_error: str,
                         max_attempts: int = 10) -> bool:
        """Mark an outbox event as dead after max_attempts, or bump attempts
        and schedule retry with exponential backoff."""
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT attempts FROM event_outbox WHERE id = ?",
                    (event_id,),
                ).fetchone()
                if not row:
                    return False
                attempts = row[0] + 1
                if attempts >= max_attempts:
                    conn.execute(
                        "UPDATE event_outbox SET status = 'dead', attempts = ?, "
                        "last_error = ? WHERE id = ?",
                        (attempts, last_error, event_id),
                    )
                else:
                    # Exponential backoff with jitter (N2): 2^attempts capped at
                    # 1 hour, scaled by a 0.5-1.0 random factor to avoid a
                    # thundering-herd retry against a recovering n8n.
                    backoff = min(2 ** attempts, 3600)
                    jittered = backoff * (0.5 + random.random() * 0.5)
                    from datetime import timedelta
                    next_attempt = (
                        datetime.now(timezone.utc) + timedelta(seconds=jittered)
                    ).isoformat()
                    conn.execute(
                        "UPDATE event_outbox SET status = 'pending', attempts = ?, "
                        "next_attempt_at = ?, last_error = ?, claimed_at = '' "
                        "WHERE id = ?",
                        (attempts, next_attempt, last_error, event_id),
                    )
                conn.commit()
                return True
            except Exception as e:
                log.warning("mark_outbox_dead(%s) error: %s", event_id, e)
                return False

    def get_outbox_stats(self) -> Dict[str, int]:
        """Return counts of outbox events by status and delivery class."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute("""
                    SELECT status, delivery_class, COUNT(*) as cnt
                    FROM event_outbox
                    GROUP BY status, delivery_class
                """).fetchall()
                stats: Dict[str, int] = {}
                for status, dclass, cnt in rows:
                    stats[f"{status}:{dclass}"] = cnt
                return stats
            except Exception as e:
                log.warning("get_outbox_stats error: %s", e)
                return {}

    def get_outbox_depth_stats(self) -> Dict[str, Any]:
        """N2 metrics: pending depth, oldest undelivered age, per-lane counts.

        `oldest_undelivered_age_s` is 0.0 when nothing is pending. Ages are
        computed with julianday, which parses both SQLite and Python
        datetime formats written to created_at/next_attempt_at.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute("""
                    SELECT COUNT(*),
                           COALESCE(MAX((julianday('now') - julianday(created_at)) * 86400.0), 0.0),
                           COALESCE(SUM(CASE WHEN delivery_class = 'critical' THEN 1 ELSE 0 END), 0),
                           COALESCE(SUM(CASE WHEN delivery_class = 'normal' THEN 1 ELSE 0 END), 0),
                           COALESCE(SUM(CASE WHEN delivery_class = 'telemetry' THEN 1 ELSE 0 END), 0)
                    FROM event_outbox WHERE status = 'pending'
                """).fetchone()
                dead = conn.execute(
                    "SELECT COUNT(*) FROM event_outbox WHERE status = 'dead'"
                ).fetchone()[0]
                return {
                    "outbox_depth": int(row[0] or 0),
                    "oldest_undelivered_age_s": float(row[1] or 0.0),
                    "pending:critical": int(row[2] or 0),
                    "pending:normal": int(row[3] or 0),
                    "pending:telemetry": int(row[4] or 0),
                    "dead": int(dead or 0),
                }
            except Exception as e:
                log.warning("get_outbox_depth_stats error: %s", e)
                return {"outbox_depth": 0, "oldest_undelivered_age_s": 0.0,
                        "pending:critical": 0, "pending:normal": 0,
                        "pending:telemetry": 0, "dead": 0}

    # ── backtest_runs ───────────────────────────────────────────────────────────

    def insert_backtest_run(self, params: Dict[str, Any], metrics: Dict[str, Any]) -> bool:
        """Record a backtest run result locally."""
        conn = self._get_conn()
        with self._lock:
            try:
                data = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "params_json": json.dumps(params),
                    "ev_per_trade": metrics.get("ev", 0.0),
                    "total_pnl": metrics.get("total_pnl", 0.0),
                    "n_trades": metrics.get("n_trades", 0),
                    "win_rate": metrics.get("win_rate", 0.0),
                    "max_drawdown": metrics.get("max_drawdown", 0.0),
                    "final_balance": metrics.get("final_balance", 0.0),
                    "synced": 0,
                }
                columns = list(data.keys())
                placeholders = ", ".join(["?" for _ in columns])
                values = list(data.values())
                sql = f"INSERT INTO backtest_runs ({', '.join(columns)}) VALUES ({placeholders})"
                conn.execute(sql, values)
                conn.commit()
                return True
            except Exception as e:
                log.warning("insert_backtest_run error: %s", e)
                return False

    # ─── D4: online backups + integrity ────────────────────────────────────
    def integrity_check(self, *, read_only: bool = True) -> tuple[bool, str]:
        """PRAGMA integrity_check on a dedicated connection.

        If read_only=True (default), uses read-only URI (mode=ro) to avoid
        lock contention with active writers in WAL mode. Safe for nightly
        maintenance checks. If read_only=False, uses read-write connection
        to force WAL recovery/checkpoint — required for startup integrity gate.
        """
        try:
            if read_only:
                # Read-only URI avoids lock contention with active writers
                uri = f"file:{self.db_path}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=10)
            else:
                # Read-write forces WAL checkpoint/recovery on open
                conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                msg = str(row[0]) if row else "no result"
                return (msg.lower() == "ok", msg)
            finally:
                conn.close()
        except Exception as e:
            return (False, str(e))

    def list_backups(self, backup_dir: str | None = None) -> list[str]:
        """Existing backups for this DB, newest first."""
        dest_dir = backup_dir or self.backup_dir or default_backup_dir()
        prefix = os.path.basename(self.db_path) + "."
        try:
            names = [f for f in os.listdir(dest_dir)
                     if f.startswith(prefix) and f.endswith(".bak")]
        except OSError:
            return []
        return sorted(names, reverse=True)

    def backup_to(self, backup_dir: str | None = None) -> Optional[str]:
        """D4: online backup via sqlite3 Connection.backup — page-by-page, so
        the copy is consistent even while writers hold the DB. Prunes to
        BACKUP_KEEP. Returns the backup path, or None on failure (trading
        never depends on this succeeding).

        Uses read-only source connection (mode=ro) to avoid lock contention
        with active writers. integrity_check uses read-only too; only
        _startup_integrity uses read-write to force WAL recovery."""
        dest_dir = backup_dir or self.backup_dir or default_backup_dir()
        os.makedirs(dest_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = os.path.join(dest_dir, f"{os.path.basename(self.db_path)}.{stamp}.bak")
        try:
            # Read-only source: backup API works with read-only, avoids writer contention
            src = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=30)
            try:
                dst = sqlite3.connect(dest)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            self.prune_backups(dest_dir)
            return dest
        except Exception as e:
            log.error("backup of %s to %s failed: %s", self.db_path, dest, e)
            try:
                os.remove(dest)
            except OSError:
                pass
            return None

    def prune_backups(self, backup_dir: str | None = None,
                      keep: int = BACKUP_KEEP) -> None:
        """D4 retention: keep the newest `keep` backups of this DB."""
        dest_dir = backup_dir or self.backup_dir or default_backup_dir()
        for old in self.list_backups(dest_dir)[keep:]:
            try:
                os.remove(os.path.join(dest_dir, old))
            except OSError:
                pass

    def restore_latest_backup(self, backup_dir: str | None = None) -> bool:
        """D4: swap in the newest backup that passes its own integrity_check.

        I3: takes an exclusive flock on a sidecar lock file adjacent to the
        DB file and refuses to mutate the DB while another process may be
        trading on it. The swap is a rename async from the live path, not a
        copy over a file other processes may have open. Closes live
        connections first and drops stale -wal/-shm sidecars.
        """
        dest_dir = backup_dir or self.backup_dir or default_backup_dir()
        # Per-DB lock file so multiple DBs (e.g., test temp DBs) don't conflict.
        # The trader's instance lock (config.SUPERBOT_DATA_DIR / ".lock_kalshi")
        # prevents multiple trader processes; this lock prevents restore while
        # any process has the DB open.
        lock_path = Path(self.db_path).with_suffix(".restore.lock")
        try:
            lock_f = open(lock_path, "w")
        except OSError as e:
            log.warning("restore refused: cannot open lock %s: %s", lock_path, e)
            return False
        try:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log.warning("restore refused: another process holds %s", lock_path)
                return False
            return self._restore_latest_backup_locked(dest_dir)
        finally:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_f.close()

    def _restore_latest_backup_locked(self, dest_dir: str) -> bool:
        for name in self.list_backups(dest_dir):
            path = os.path.join(dest_dir, name)
            try:
                probe = sqlite3.connect(path, timeout=10)
                try:
                    ok = str(probe.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
                finally:
                    probe.close()
            except Exception:
                ok = False
            if not ok:
                log.warning("backup %s failed integrity_check; trying older", path)
                continue
            if getattr(self._local, "conn", None) is not None:
                try:
                    self._local.conn.close()
                except Exception:
                    pass
                self._local.conn = None
            # Rename-aside: never copy over the live file path.
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            aside = f"{self.db_path}.pre-restore-{stamp}"
            try:
                os.replace(self.db_path, aside)
            except OSError as e:
                log.warning("restore: cannot move live DB aside: %s", e)
                return False
            try:
                os.replace(path, self.db_path)
            except OSError:
                # Different filesystem (backup dir elsewhere): fall back to copy.
                shutil.copy2(path, self.db_path)
            for ext in ("-wal", "-shm"):
                side = self.db_path + ext
                if os.path.exists(side):
                    try:
                        os.remove(side)
                    except OSError:
                        pass
            log.info("restored %s from backup %s", self.db_path, path)
            return True
        return False

    def _emit_critical(self, event_type: str, payload: dict) -> None:
        """D4: a DB integrity event pages the operator; never raises."""
        if getattr(_critical_emit_state, "active", False):  # reviewed: prevent recursive DB-init/emit storm when DB init fails during critical emit
            log.warning("critical event emit suppressed (reentrant): %s", event_type)
            return
        _critical_emit_state.active = True
        try:
            from emit import emit_event
            emit_event(self.EVENT_SOURCE, event_type, payload,
                       key=f"integrity:{os.path.basename(self.db_path)}",
                       severity="critical")
        except Exception as e:
            log.warning("critical event emit failed: %s", e)
        finally:
            _critical_emit_state.active = False

    def _startup_integrity(self) -> None:
        """D4 startup gate: integrity_check (read-write to force WAL recovery);
        on failure restore the latest good backup. Raises when unrecoverable
        so __init__ falls back to the rename+recreate path — never trade on a bad image."""
        ok, msg = self.integrity_check(read_only=False)
        if ok:
            return
        log.error("integrity_check failed for %s: %s", self.db_path, msg)
        if self.restore_latest_backup():
            self._emit_critical("db.integrity_failed",
                                {"status": "restored", "db": self.db_path,
                                 "error": msg})
            self._local = threading.local()
            self._init_db()
            return
        self._emit_critical("db.integrity_failed",
                            {"status": "unrecoverable", "db": self.db_path,
                             "error": msg})
        raise sqlite3.DatabaseError(f"integrity_check failed: {msg}")

    def maybe_nightly_maintenance(self, backup_dir: str | None = None) -> dict:
        """D4: ~nightly integrity check + online backup + prune, time-gated on
        a marker file so a per-cycle call costs one stat when not due. Any
        failure is logged and swallowed — trading never depends on it. A
        corrupt DB is paged (critical event) and restored at next startup."""
        dest_dir = backup_dir or self.backup_dir or default_backup_dir()
        stamp = os.path.join(dest_dir, ".last_maintenance")
        try:
            if (os.path.exists(stamp)
                    and time.time() - os.path.getmtime(stamp) < NIGHTLY_INTERVAL_S):
                return {"skipped": True}
        except OSError:
            pass
        out: Dict[str, Any] = {"checked": False}
        try:
            ok, msg = self.integrity_check(read_only=True)
            out["checked"] = ok
            if not ok:
                log.error("nightly integrity_check failed for %s: %s "
                          "(restore happens at next startup)", self.db_path, msg)
                self._emit_critical("db.integrity_failed",
                                    {"status": "failed", "db": self.db_path,
                                     "error": msg})
                return out
            out["backup"] = self.backup_to(dest_dir)
        except Exception as e:
            log.error("nightly maintenance failed for %s: %s", self.db_path, e)
        try:
            os.makedirs(dest_dir, exist_ok=True)
            with open(stamp, "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass
        return out

    def quarantine_count(self) -> int:
        """D3: rows moved to sync_quarantine (poison rows that failed N times)."""
        conn = self._get_conn()
        try:
            return int(conn.execute(
                "SELECT COUNT(*) FROM sync_quarantine").fetchone()[0])
        except Exception:
            return 0

    def enqueue_control_command(self, command: str, agent_id: str, nonce: str,
                                ts: int, payload_json: str, signature: str
                                ) -> Optional[int]:
        """N4: store a signed control command. Returns row id, or None when the
        nonce is a replay (UNIQUE constraint) or the insert fails."""
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute(
                    "INSERT INTO control_inbox "
                    "(command, agent_id, nonce, ts, payload_json, signature) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (command, agent_id, nonce, ts, payload_json, signature))
                conn.commit()
                return cur.lastrowid
            except Exception as e:
                log.warning("enqueue_control_command(%s) error: %s", command, e)
                return None

    def get_pending_control_commands(self, limit: int = 20) -> List[Dict[str, Any]]:
        """N4: pending control commands, oldest first."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT id, command, agent_id, nonce, ts, payload_json, signature "
                    "FROM control_inbox WHERE status = 'pending' "
                    "ORDER BY created_at ASC, id ASC LIMIT ?", (limit,)).fetchall()
                return [dict(zip(("id", "command", "agent_id", "nonce", "ts",
                                  "payload_json", "signature"), r)) for r in rows]
            except Exception as e:
                log.warning("get_pending_control_commands error: %s", e)
                return []

    def set_control_command_result(self, row_id: int, status: str, result: str) -> bool:
        """N4: mark a control command applied/rejected with its result."""
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute(
                    "UPDATE control_inbox SET status = ?, result = ? WHERE id = ?",
                    (status, result, row_id))
                conn.commit()
                return True
            except Exception as e:
                log.warning("set_control_command_result(%s) error: %s", row_id, e)
                return False

    # H11: durable bus inbox for the coding agent
    def enqueue_bus_message(self, message_id: str, type: str, from_agent: str,
                            correlation_id: str, body: str) -> Optional[int]:
        """H11: store a bus message for the coding agent. Returns the row id.

        A duplicate message_id returns the EXISTING row id (it is already
        durable) so the caller can tell "already stored" from "not stored";
        only a real insert failure returns None.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute(
                    "INSERT INTO bus_inbox "
                    "(message_id, type, from_agent, correlation_id, body) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (message_id, type, from_agent, correlation_id, body))
                conn.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT id FROM bus_inbox WHERE message_id = ?",
                    (message_id,)).fetchone()
                return row[0] if row else None
            except Exception as e:
                log.warning("enqueue_bus_message(%s) error: %s", message_id, e)
                return None

    def get_pending_bus_messages(self, limit: int = 100) -> List[Dict[str, Any]]:
        """H11: pending bus inbox messages for the coding agent, oldest first."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT id, message_id, type, from_agent, correlation_id, body, created_at "
                    "FROM bus_inbox WHERE status = 'pending' "
                    "ORDER BY created_at ASC, id ASC LIMIT ?", (limit,)).fetchall()
                return [dict(zip(("id", "message_id", "type", "from_agent",
                                  "correlation_id", "body", "created_at"), r)) for r in rows]
            except Exception as e:
                log.warning("get_pending_bus_messages error: %s", e)
                return []

    def mark_bus_message_delivered(self, row_id: int) -> bool:
        """H11: mark a bus inbox message delivered and stamp delivered_at."""
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute(
                    "UPDATE bus_inbox SET status = 'delivered', "
                    "delivered_at = datetime('now') WHERE id = ?",
                    (row_id,))
                conn.commit()
                return cur.rowcount > 0
            except Exception as e:
                log.warning("mark_bus_message_delivered(%s) error: %s", row_id, e)
                return False

    # H1: persistent control state (pause_entries, caps, who set them, when)
    def get_control_state(self, key: str) -> Optional[dict]:
        """Get a control state value by key. Returns None if not found.

        Raises ControlStateError (or ControlStateBreakerOpen) on failure —
        a pause state we cannot read is never served silently.
        """
        if not _control_state_breaker.allow():
            log.error(
                "get_control_state(%r) REFUSED: control_state circuit breaker OPEN "
                "(%d consecutive failures); db_path=%s — failing closed",
                key, _control_state_breaker._consecutive_failures,
                getattr(self, "db_path", "?"),
            )
            raise ControlStateBreakerOpen(
                f"get_control_state({key!r}) refused: control_state breaker open")
        try:
            conn = self._get_conn()
            with self._lock:
                row = conn.execute(
                    "SELECT value_json FROM control_state WHERE key = ?", (key,)).fetchone()
            value = json.loads(row[0]) if row else None
        except Exception as e:
            _control_state_breaker.record_failure()
            log.error(
                "get_control_state(%r) FAILED: %s (db_path=%s)",
                key, e, getattr(self, "db_path", "?"), exc_info=True)
            raise ControlStateError(
                f"get_control_state({key!r}) failed: {e}") from e
        _control_state_breaker.record_success()
        return value

    def set_control_state(self, key: str, value: dict) -> bool:
        """Set a control state value. Upserts by key.

        Raises ControlStateError (or ControlStateBreakerOpen) on failure —
        a pause state that did not persist is never reported as saved.
        """
        if not _control_state_breaker.allow():
            log.error(
                "set_control_state(%r) REFUSED: control_state circuit breaker OPEN "
                "(%d consecutive failures); db_path=%s — failing closed",
                key, _control_state_breaker._consecutive_failures,
                getattr(self, "db_path", "?"),
            )
            raise ControlStateBreakerOpen(
                f"set_control_state({key!r}) refused: control_state breaker open")
        try:
            conn = self._get_conn()
            with self._lock:
                conn.execute(
                    "INSERT OR REPLACE INTO control_state (key, value_json, updated_at) "
                    "VALUES (?, ?, datetime('now'))",
                    (key, json.dumps(value, separators=(",", ":"), ensure_ascii=False)))
                conn.commit()
        except Exception as e:
            _control_state_breaker.record_failure()
            log.error(
                "set_control_state(%r) FAILED: %s (db_path=%s, value_keys=%s)",
                key, e, getattr(self, "db_path", "?"),
                sorted(value) if isinstance(value, dict) else type(value).__name__,
                exc_info=True)
            raise ControlStateError(
                f"set_control_state({key!r}) failed: {e}") from e
        _control_state_breaker.record_success()
        return True

    # T13-32: day-0 real balance snapshot (recorded once, from the venue API)
    def record_day0_balance(self, venue: str, balance: float, source: str) -> bool:
        """Record the day-0 balance for a venue. First writer wins — the row
        is INSERT OR IGNORE so a restart never overwrites the snapshot."""
        conn = self._get_conn()
        with self._lock:
            cur = conn.execute(
                "INSERT OR IGNORE INTO day0_balance (venue, balance, source) "
                "VALUES (?, ?, ?)", (venue, float(balance), source))
            conn.commit()
            return cur.rowcount > 0

    def get_day0_balance(self, venue: str) -> Optional[dict]:
        """Return {'venue', 'balance', 'source', 'recorded_at'} or None."""
        conn = self._get_conn()
        with self._lock:
            row = conn.execute(
                "SELECT venue, balance, source, recorded_at FROM day0_balance "
                "WHERE venue = ?", (venue,)).fetchone()
        if not row:
            return None
        return {"venue": row[0], "balance": row[1], "source": row[2],
                "recorded_at": row[3]}

    # T13-12: raw spot consensus ticks (one row per venue per tick)
    def record_spot_tick(self, symbol: str, venue: str, price: float,
                         bid: float = None, ask: float = None,
                         ts: int = None) -> bool:
        """Record one spot tick. Best-effort: returns False on error,
        never raises into the trading hot path."""
        try:
            conn = self._get_conn()
            with self._lock:
                conn.execute(
                    "INSERT INTO spot_ticks (ts, symbol, venue, price, bid, ask) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (int(ts if ts is not None else time.time()),
                     symbol, venue, float(price), bid, ask))
                conn.commit()
                return True
        except Exception as e:
            log.warning("record_spot_tick error: %s", e)
            return False

    # Shared cross-venue exposure snapshots and reservations.
    @staticmethod
    def _canonical_asset(asset) -> Optional[str]:
        if not isinstance(asset, str):
            return None
        asset = asset.strip()
        if not asset or not asset.isalnum() or asset != asset.upper():
            return None
        return asset

    @classmethod
    def _clean_exposures(cls, exposures) -> Optional[Dict[str, float]]:
        if not isinstance(exposures, dict):
            return None
        clean = {}
        for asset, value in exposures.items():
            asset = cls._canonical_asset(asset)
            if asset is None:
                return None
            try:
                value = float(value)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(value) or value < 0:
                return None
            clean[asset] = value
        return clean

    def upsert_venue_snapshot(self, *, venue: str, mode: str, cash: float,
                              exposure: float, exposures: dict, source_ts: float,
                              written_at: float = None) -> bool:
        """Publish one venue snapshot; older source data never wins."""
        if venue not in self.SHARED_EXPOSURE_VENUES or mode not in ("dry", "live"):
            return False
        exposures = self._clean_exposures(exposures)
        if exposures is None:
            return False
        try:
            cash = float(cash)
            exposure = float(exposure)
            source_ts = float(source_ts)
            written_at = time.time() if written_at is None else float(written_at)
        except (TypeError, ValueError):
            return False
        values = (cash, exposure, source_ts, written_at)
        if any(not math.isfinite(value) for value in values):
            return False
        if cash < 0 or exposure < 0 or source_ts <= 0 or written_at <= 0:
            return False
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute("""
                    INSERT INTO venue_exposure_snapshots
                    (venue, mode, cash, exposure, asset_exposure_json,
                     source_ts, written_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(venue, mode) DO UPDATE SET
                        cash = excluded.cash,
                        exposure = excluded.exposure,
                        asset_exposure_json = excluded.asset_exposure_json,
                        source_ts = excluded.source_ts,
                        written_at = excluded.written_at
                    WHERE excluded.source_ts >= venue_exposure_snapshots.source_ts
                """, (venue, mode, cash, exposure, json.dumps(exposures, sort_keys=True),
                      source_ts, written_at))
                conn.commit()
                return cur.rowcount > 0
            except Exception:
                conn.rollback()
                return False

    def _fresh_snapshots(self, conn, mode: str, now: float,
                         max_snapshot_age_seconds: float) -> Optional[Dict[str, dict]]:
        if mode not in ("dry", "live"):
            return None
        try:
            from sizing import VenueExposureSnapshot
        except (ImportError, AttributeError):
            return None
        try:
            now = float(now)
            max_age = float(max_snapshot_age_seconds)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(now) or not math.isfinite(max_age) or max_age < 0:
            return None
        rows = conn.execute("""
            SELECT venue, mode, cash, exposure, asset_exposure_json,
                   source_ts, written_at
            FROM venue_exposure_snapshots WHERE mode = ?
        """, (mode,)).fetchall()
        snapshots = {}
        for row in rows:
            venue = row[0]
            if venue not in self.SHARED_EXPOSURE_VENUES:
                return None
            try:
                exposures = self._clean_exposures(json.loads(row[4]))
                cash = float(row[2])
                exposure = float(row[3])
                source_ts = float(row[5])
                written_at = float(row[6])
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            if exposures is None or any(not math.isfinite(v) for v in
                                        (cash, exposure, source_ts, written_at)):
                return None
            if cash < 0 or exposure < 0 or not 0 <= now - source_ts <= max_age:
                return None
            try:
                snapshots[venue] = VenueExposureSnapshot(
                    venue=venue, mode=row[1], source_ts=source_ts,
                    cash=cash, exposure=exposure, exposures=exposures)
            except (TypeError, ValueError):
                return None
        if set(snapshots) != set(self.SHARED_EXPOSURE_VENUES):
            return None
        return snapshots

    def load_fresh_snapshots(self, mode: str, *, now: float = None,
                             max_snapshot_age_seconds: float = 5.0) -> Optional[Dict[str, dict]]:
        """Return both fresh venue snapshots for one mode, or None."""
        now = time.time() if now is None else now
        try:
            with self._lock:
                return self._fresh_snapshots(
                    self._get_conn(), mode, now, max_snapshot_age_seconds)
        except Exception:
            return None

    # H9: write-ahead order intent
    def record_order_intent(self, order_id: str, ticker: str, side: str,
                            price_cents: int, contracts: float, dollar_risk: float,
                            venue: str, mode: str, *, asset: str = None,
                            correlated_cap_pct: float = None, now: float = None,
                            max_snapshot_age_seconds: float = 5.0) -> bool:
        """Persist intent before ordering, optionally under a shared asset cap.

        Correlated calls atomically write pending_send and its reservation.
        False always means the caller must not submit the order.
        """
        asset = self._canonical_asset(asset) if asset is not None else None
        if asset is None and correlated_cap_pct is not None:
            return False
        if asset is not None and correlated_cap_pct is None:
            return False
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                if asset is not None:
                    if venue not in self.SHARED_EXPOSURE_VENUES:
                        conn.rollback()
                        return False
                    now = time.time() if now is None else now
                    snapshots = self._fresh_snapshots(
                        conn, mode, now, max_snapshot_age_seconds)
                    cap_pct = float(correlated_cap_pct)
                    dollars = float(dollar_risk)
                    if (snapshots is None or not math.isfinite(cap_pct)
                            or not 0 <= cap_pct <= 1
                            or not math.isfinite(dollars) or dollars <= 0):
                        conn.rollback()
                        return False
                    venue_snapshot = snapshots.get(venue)
                    if venue_snapshot is None or asset not in venue_snapshot.exposures:
                        conn.rollback()
                        return False
                    from sizing import ExposureReservation, shared_exposure_cap_dollars
                    reservation_rows = conn.execute("""
                        SELECT venue, status, dollars, confirmed_at
                        FROM correlated_reservations
                        WHERE mode = ? AND asset = ? AND status IN ('pending', 'confirmed')
                    """, (mode, asset)).fetchall()
                    reservations = []
                    for row_venue, status, row_dollars, confirmed_at in reservation_rows:
                        if status == "confirmed" and confirmed_at is None:
                            conn.rollback()
                            return False
                        if confirmed_at is not None:
                            confirmed_at = float(confirmed_at)
                            if not math.isfinite(confirmed_at):
                                conn.rollback()
                                return False
                        reservations.append(ExposureReservation(
                            venue=row_venue, mode=mode, asset=asset,
                            dollars=float(row_dollars), status=status,
                            confirmed_at=confirmed_at))
                    allowed = float(shared_exposure_cap_dollars(
                        asset, dollars, snapshots, reservations=reservations,
                        mode=mode, correlated_cap_pct=cap_pct, now=float(now),
                        max_snapshot_age_seconds=max_snapshot_age_seconds))
                    if not math.isfinite(allowed) or allowed != dollars:
                        conn.rollback()
                        return False
                conn.execute(
                    "INSERT INTO pending_send "
                    "(order_id, ticker, side, price_cents, contracts, dollar_risk, venue, mode) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (order_id, ticker, side, price_cents, contracts, dollar_risk, venue, mode))
                if asset is not None:
                    conn.execute(
                        "INSERT INTO correlated_reservations "
                        "(order_id, venue, mode, asset, dollars, status, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                        (order_id, venue, mode, asset, dollars, float(now)))
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                conn.rollback()
                log.warning("record_order_intent(%s): duplicate intent_id (collision)", order_id)
                return False
            except Exception as e:
                conn.rollback()
                log.warning("record_order_intent(%s) error: %s", order_id, e)
                return False

    @staticmethod
    def _confirm_intent_conn(conn, order_id: str, venue_order_id: str,
                             venue_status: str, confirmed_at: float) -> bool:
        reservation = conn.execute(
            "SELECT status FROM correlated_reservations WHERE order_id = ?",
            (order_id,)).fetchone()
        if reservation is not None and reservation[0] != "pending":
            return False
        confirmed_text = datetime.fromtimestamp(confirmed_at, timezone.utc).isoformat()
        cur = conn.execute(
            "UPDATE pending_send SET status = 'confirmed', confirmed_at = ?, "
            "venue_order_id = ?, venue_status = ? "
            "WHERE order_id = ? AND status = 'pending'",
            (confirmed_text, venue_order_id, venue_status, order_id))
        if cur.rowcount != 1:
            return False
        if reservation is not None:
            cur = conn.execute(
                "UPDATE correlated_reservations SET status = 'confirmed', "
                "confirmed_at = ? WHERE order_id = ? AND status = 'pending'",
                (confirmed_at, order_id))
            if cur.rowcount != 1:
                return False
        return True

    def confirm_order_intent(self, order_id: str, *, venue_order_id: str = "",
                             venue_status: str = "filled",
                             confirmed_at: float = None) -> bool:
        """Explicitly confirm an intent and its correlated reservation."""
        try:
            confirmed_at = time.time() if confirmed_at is None else float(confirmed_at)
            if not math.isfinite(confirmed_at) or confirmed_at <= 0:
                return False
        except (TypeError, ValueError):
            return False
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                ok = self._confirm_intent_conn(
                    conn, order_id, venue_order_id, venue_status, confirmed_at)
                if not ok:
                    conn.rollback()
                    return False
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                return False

    def confirm_order_intent_by_ticker(self, ticker: str, side: str,
                                       venue_order_id: str = "",
                                       venue_status: str = "filled", *,
                                       venue: str, mode: str) -> bool:
        """Confirm the oldest pending intent only in this venue and mode."""
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT order_id FROM pending_send WHERE status = 'pending' "
                    "AND ticker = ? AND side = ? AND venue = ? AND mode = ? "
                    "ORDER BY id ASC LIMIT 1",
                    (ticker, side, venue, mode)).fetchone()
                if row is None:
                    conn.rollback()
                    return False
                ok = self._confirm_intent_conn(
                    conn, row[0], venue_order_id, venue_status, time.time())
                if not ok:
                    conn.rollback()
                    return False
                conn.commit()
                return True
            except Exception as e:
                conn.rollback()
                log.warning("confirm_order_intent_by_ticker(%s,%s) error: %s",
                            ticker, side, e)
                return False

    @staticmethod
    def _release_intent_conn(conn, order_id: str, venue_status: str,
                             released_at: float, require_reservation: bool) -> bool:
        reservation = conn.execute(
            "SELECT status FROM correlated_reservations WHERE order_id = ?",
            (order_id,)).fetchone()
        if reservation is None:
            if require_reservation:
                return False
        elif reservation[0] != "pending":
            return False
        else:
            cur = conn.execute(
                "UPDATE correlated_reservations SET status = 'released', "
                "released_at = ? WHERE order_id = ? AND status = 'pending'",
                (released_at, order_id))
            if cur.rowcount != 1:
                return False
        released_text = datetime.fromtimestamp(released_at, timezone.utc).isoformat()
        cur = conn.execute(
            "UPDATE pending_send SET status = 'cancelled', confirmed_at = ?, "
            "venue_status = ? WHERE order_id = ? AND status = 'pending'",
            (released_text, venue_status, order_id))
        if reservation is not None and cur.rowcount != 1:
            return False
        return True

    def release_correlated_reservation(self, order_id: str, *,
                                       venue_status: str = "rejected",
                                       released_at: float = None) -> bool:
        """Release a pending reservation only on explicit rejection."""
        try:
            released_at = time.time() if released_at is None else float(released_at)
            if not math.isfinite(released_at) or released_at <= 0:
                return False
        except (TypeError, ValueError):
            return False
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                ok = self._release_intent_conn(
                    conn, order_id, venue_status, released_at, True)
                if not ok:
                    conn.rollback()
                    return False
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                return False

    def cancel_order_intent(self, order_id: str, venue_status: str = "cancelled") -> bool:
        """Cancel an intent and release any linked correlated reservation."""
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                ok = self._release_intent_conn(
                    conn, order_id, venue_status, time.time(), False)
                if not ok:
                    conn.rollback()
                    return False
                conn.commit()
                return True
            except Exception as e:
                conn.rollback()
                log.warning("cancel_order_intent(%s) error: %s", order_id, e)
                return False

    def reconcile_correlated_reservations(self, mode: str = None) -> Optional[List[dict]]:
        """Read pending reservations without age-pruning or resolving ambiguity."""
        if mode is not None and mode not in ("dry", "live"):
            return None
        try:
            with self._lock:
                where = "AND r.mode = ?" if mode is not None else ""
                params = (mode,) if mode is not None else ()
                rows = self._get_conn().execute(f"""
                    SELECT r.order_id, r.venue, r.mode, r.asset, r.dollars,
                           r.status, r.created_at, p.ticker, p.side, p.status
                    FROM correlated_reservations r
                    LEFT JOIN pending_send p ON p.order_id = r.order_id
                    WHERE r.status = 'pending' {where}
                    ORDER BY r.created_at, r.order_id
                """, params).fetchall()
            keys = ("order_id", "venue", "mode", "asset", "dollars", "status",
                    "created_at", "ticker", "side", "intent_status")
            return [dict(zip(keys, row)) for row in rows]
        except Exception:
            return None

    def get_pending_sends(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Get pending order intents for reconciliation."""
        conn = self._get_conn()
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT order_id, ticker, side, price_cents, contracts, "
                    "dollar_risk, venue, mode, created_at "
                    "FROM pending_send WHERE status = 'pending' "
                    "ORDER BY created_at ASC LIMIT ?", (limit,)).fetchall()
                return [dict(zip(("order_id", "ticker", "side", "price_cents",
                                  "contracts", "dollar_risk", "venue", "mode", "created_at"), r))
                        for r in rows]
            except Exception as e:
                log.warning("get_pending_sends error: %s", e)
                return []

    # H8: latency measurement
    def record_latency(self, stage: str, duration_ms: float,
                       event_id: str = "", venue: str = "", mode: str = "") -> bool:
        """Record a latency measurement for a pipeline stage.

        On transient lock contention the INSERT is retried a bounded number
        of times (up to 3 attempts, 0.5s apart) before giving up: lane
        gamma's measured root cause of the h8h9 flaky test is a silently
        swallowed INSERT error (an OperationalError under lock contention)
        that drops the latency row entirely. The swallow-with-log semantics
        are preserved for anything that still fails after the retries - no
        re-raise, no behavior change to what is written, same code path in
        dry and live.
        """
        conn = self._get_conn()
        attempts = 3
        with self._lock:
            for attempt in range(attempts):
                try:
                    conn.execute(
                        "INSERT INTO latency_measurements "
                        "(stage, duration_ms, event_id, venue, mode) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (stage, duration_ms, event_id, venue, mode))
                    conn.commit()
                    self.maybe_prune()
                    return True
                except sqlite3.OperationalError as e:
                    # reviewed: retry ONLY transient lock/busy errors; a
                    # persistent failure after N attempts still swallows with
                    # a log, never re-raises into the caller
                    transient = ("locked" in str(e).lower()
                                 or "busy" in str(e).lower())
                    if not transient or attempt == attempts - 1:
                        log.warning("record_latency(%s) error: %s", stage, e)
                        return False
                    log.warning(
                        "record_latency(%s) transient lock, retry %d/%d: %s",
                        stage, attempt + 1, attempts, e)
                    time.sleep(0.5)
                except Exception as e:
                    log.warning("record_latency(%s) error: %s", stage, e)
                    return False
        return False

    # J8: alert history for scheduled jobs de-duplication
    def record_alert_sent(self, job_name: str, alert_key: str,
                          alert_type: str, payload: Dict[str, Any],
                          dedup_seconds: float = 21600.0) -> bool:
        """Record that an alert was sent. Returns False if an identical alert
        was already sent within dedup_seconds (default 6h).

        The UNIQUE(job_name, alert_key) row is reused and re-stamped when the
        previous send is older than the window, so a REPEAT failure re-alerts
        instead of being suppressed forever (Delta's audit finding 2026-12-04:
        one alert permanently suppressed every repeat and the error text was
        dropped from the event). The age-bounded sibling was_alert_sent keeps
        its own semantics.
        """
        import json as _json
        import sqlite3
        conn = self._get_conn()
        with self._lock:
            try:
                conn.execute(
                    "INSERT INTO alert_history (job_name, alert_key, alert_type, payload_json) "
                    "VALUES (?, ?, ?, ?)",
                    (job_name, alert_key, alert_type, _json.dumps(payload)))
                conn.commit()
                return True
            except sqlite3.IntegrityError:
                # UNIQUE constraint violation: re-stamp and re-alert only when
                # the previous send is older than the dedup window.
                try:
                    cur = conn.execute(
                        "UPDATE alert_history SET alert_type = ?, payload_json = ?, "
                        "sent_at = datetime('now') "
                        "WHERE job_name = ? AND alert_key = ? "
                        "AND sent_at < datetime('now', ?)",
                        (alert_type, _json.dumps(payload), job_name, alert_key,
                         "-%d seconds" % int(dedup_seconds)))
                    conn.commit()
                    return cur.rowcount > 0
                except Exception as e:
                    log.warning("record_alert_sent(%s) update error: %s", job_name, e)
                    return False
            except sqlite3.OperationalError as e:
                # loud failure: DB is locked, readonly, or other operational
                # problem. Do NOT silently return False (which the caller would
                # interpret as a dedup hit and permanently suppress the alert).
                # Re-raise so the caller can distinguish this from a dedup.
                raise
            except Exception as e:
                log.warning("record_alert_sent(%s) error: %s", job_name, e)
                return False

    def was_alert_sent(self, job_name: str, alert_key: str,
                       max_age_s: float = 3600.0) -> bool:
        """Check if an identical alert was sent within max_age_s (default 1h)."""
        conn = self._get_conn()
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT 1 FROM alert_history WHERE job_name = ? AND alert_key = ? "
                    "AND sent_at >= datetime('now', ?) LIMIT 1",
                    (job_name, alert_key, f"-{int(max_age_s)} seconds")).fetchone()
                return row is not None
            except Exception as e:
                log.warning("was_alert_sent(%s) error: %s", job_name, e)
                return False

    def maybe_prune(self) -> None:
        """Hourly retention prune.

        prune_control_tables() may raise if the DB is unavailable or I/O
        errors occur.  The error is logged at ERROR level (loud failure)
        rather than silently returning zeros — the caller must be aware
        that the prune did not run.
        """
        now = time.time()
        if now - getattr(self, "_last_prune_at", 0.0) < _PRUNE_EVERY_S:
            return
        self._last_prune_at = now
        try:
            self.prune_control_tables(
                latency_keep_days=config.RETENTION_LATENCY_MEASUREMENTS_DAYS,
                pending_keep_days=config.RETENTION_PENDING_SEND_DAYS,
                inbox_keep_days=config.RETENTION_BUS_INBOX_DAYS,
                outbox_keep_days=config.RETENTION_EVENT_OUTBOX_DAYS,
                alert_keep_days=config.RETENTION_ALERT_HISTORY_DAYS,
            )
        except Exception as e:
            log.error("prune_control_tables error: %s - prune did NOT run", e)

    def prune_control_tables(self,
                             latency_keep_days: int = config.RETENTION_LATENCY_MEASUREMENTS_DAYS,
                             pending_keep_days: int = config.RETENTION_PENDING_SEND_DAYS,
                             inbox_keep_days: int = config.RETENTION_BUS_INBOX_DAYS,
                             stale_pending_hours: int = 24,
                             outbox_keep_days: int = config.RETENTION_EVENT_OUTBOX_DAYS,
                             alert_keep_days: int = config.RETENTION_ALERT_HISTORY_DAYS,
                             quarantine_keep_days: int = config.RETENTION_SYNC_QUARANTINE_DAYS,
                             tick_keep_days: int = config.RETENTION_SPOT_TICKS_DAYS) -> dict:
        """Retention for unbounded control tables.

        Deletes latency_measurements rows older than latency_keep_days (by
        created_at), terminal pending_send rows ('confirmed', 'cancelled',
        'failed') older than pending_keep_days, delivered bus_inbox rows older
        than inbox_keep_days, and terminal control_inbox/event_outbox rows
        (applied/rejected/sent/dead) older than inbox_keep_days. Pending intents
        are never deleted or failed by age: venue acceptance may be ambiguous,
        so only an explicit resolution may change their state. The legacy
        stale_pending_hours argument is accepted but ignored.

        J8: alert_history rows older than alert_keep_days (default 28 days)
        are also deleted. sync_quarantine rows (poison rows) older than
        quarantine_keep_days (default 30 days) are deleted — they are audit
        trail, not live state.
        """
        conn = self._get_conn()
        with self._lock:
            try:
                cur = conn.execute(
                    "DELETE FROM latency_measurements "
                    "WHERE created_at < datetime('now', ?)",
                    (f"-{int(latency_keep_days)} days",))
                latency_deleted = cur.rowcount
                cur = conn.execute(
                    "DELETE FROM pending_send "
                    "WHERE status IN ('confirmed', 'cancelled', 'failed') "
                    "AND created_at < datetime('now', ?)",
                    (f"-{int(pending_keep_days)} days",))
                pending_deleted = cur.rowcount
                cur = conn.execute(
                    "DELETE FROM bus_inbox WHERE status = 'delivered' "
                    "AND delivered_at IS NOT NULL "
                    "AND delivered_at < datetime('now', ?)",
                    (f"-{int(inbox_keep_days)} days",))
                inbox_deleted = cur.rowcount
                # I6: terminal controls and delivered outbox rows had no retention.
                cur = conn.execute(
                    "DELETE FROM control_inbox "
                    "WHERE status IN ('applied', 'rejected', 'failed') "
                    "AND created_at < datetime('now', ?)",
                    (f"-{int(inbox_keep_days)} days",))
                control_deleted = cur.rowcount
                cur = conn.execute(
                    "DELETE FROM event_outbox WHERE status IN ('sent', 'dead') "
                    "AND COALESCE(NULLIF(delivered_at, ''), created_at) < datetime('now', ?)",
                    (f"-{int(outbox_keep_days)} days",))
                outbox_deleted = cur.rowcount
                # J8: prune old alert history (default 28 days)
                cur = conn.execute(
                    "DELETE FROM alert_history "
                    "WHERE sent_at < datetime('now', ?)",
                    (f"-{int(alert_keep_days)} days",))
                alert_deleted = cur.rowcount
                cur = conn.execute(
                    "DELETE FROM sync_quarantine "
                    "WHERE quarantined_at < datetime('now', ?)",
                    (f"-{int(quarantine_keep_days)} days",))
                quarantine_deleted = cur.rowcount
                pending_abandoned = 0
                # T13-12: spot ticks are telemetry — pruned with the hourly
                # retention pass (ts is unix seconds).
                cur = conn.execute(
                    "DELETE FROM spot_ticks WHERE ts < CAST(strftime('%s','now') AS INTEGER) - ?",
                    (int(tick_keep_days) * 86400,))
                tick_deleted = cur.rowcount
                conn.commit()
                return {"latency_deleted": latency_deleted,
                        "pending_deleted": pending_deleted,
                        "inbox_deleted": inbox_deleted,
                        "pending_abandoned": pending_abandoned,
                        "control_deleted": control_deleted,
                        "outbox_deleted": outbox_deleted,
                        "alert_deleted": alert_deleted,
                        "quarantine_deleted": quarantine_deleted,
                        "tick_deleted": tick_deleted}
            except Exception as e:
                log.error("prune_control_tables error: %s", e)
                raise

    def get_latency_stats(self, stage: Optional[str] = None,
                          limit: int = 1000) -> List[Dict[str, Any]]:
        """H8: per-stage latency summary (count, avg, p50, p95 max) over the
        most recent measurements. Returns one dict per stage."""
        conn = self._get_conn()
        with self._lock:
            try:
                where = "WHERE stage = ?" if stage else ""
                params = (stage, limit) if stage else (limit,)
                rows = conn.execute(
                    "SELECT stage, duration_ms FROM latency_measurements "
                    f"{where} ORDER BY id DESC LIMIT ?", params).fetchall()
            except Exception as e:
                log.warning("get_latency_stats error: %s", e)
                return []
        by_stage: Dict[str, List[float]] = {}
        for s, d in rows:
            by_stage.setdefault(s, []).append(float(d))
        out = []
        for s, vals in by_stage.items():
            vals.sort()
            n = len(vals)
            p50 = vals[n // 2]
            p95 = vals[min(n - 1, int(n * 0.95))]
            out.append({"stage": s, "count": n,
                        "avg_ms": round(sum(vals) / n, 2),
                        "p50_ms": round(p50, 2), "p95_ms": round(p95, 2),
                        "max_ms": round(vals[-1], 2)})
        return out

    def close(self):
        """Close the thread-local database connection."""
        if hasattr(self, "_local") and hasattr(self._local, "conn") and self._local.conn:
            try:
                self._local.conn.close()
            except Exception:
                pass
            self._local.conn = None

    def __del__(self):
        self.close()


_local_dbs: dict[str, LocalDB] = {}
_local_dbs_lock = threading.Lock()


def get_local_db(db_path: str | None = None) -> LocalDB:
    """Get or create the mode-isolated LocalDB instance."""
    path_str = str(db_path or get_db_path())
    with _local_dbs_lock:
        db = _local_dbs.get(path_str)
        if db is None:
            db = LocalDB(db_path=path_str)
            _local_dbs[path_str] = db
        return db


_shared_exposure_dbs: dict[str, LocalDB] = {}
_shared_exposure_dbs_lock = threading.Lock()


def get_shared_exposure_db(db_path: str | None = None) -> LocalDB:
    """Return the one cross-venue reservation DB, separate from trader state."""
    path_str = str(db_path or os.environ.get("SUPERBOT_SHARED_EXPOSURE_DB_PATH")
                   or DB_DIR / "superbot_shared_exposure.db")
    with _shared_exposure_dbs_lock:
        db = _shared_exposure_dbs.get(path_str)
        if db is None:
            db = LocalDB(db_path=path_str)
            _shared_exposure_dbs[path_str] = db
        return db


def get_poly_db_path(mode: str = "dry") -> Path:
    """D2: mode-isolated Polymarket database path (local_data/)."""
    mode_suffix = "live" if mode == "live" else "dry"
    return DB_DIR / f"superbot_local_poly_{mode_suffix}.db"


_poly_dbs: Dict[str, "PolyLocalDB"] = {}


def get_poly_db(mode: str = "dry") -> "PolyLocalDB":
    """Get or create the mode-isolated Polymarket LocalDB instance (D2)."""
    mode = "live" if mode == "live" else "dry"
    if mode not in _poly_dbs:
        _poly_dbs[mode] = PolyLocalDB(mode=mode)
    return _poly_dbs[mode]


class PolyLocalDB(LocalDB):
    """D2: Polymarket US local-first system of record.

    The JSON snapshot (poly_us_state.json) and JSONL ledgers remain the
    crash-recovery export; this DB is the queryable record. Same WAL/backup
    properties as the kalshi LocalDB.
    """

    SYNC_TABLES = ("poly_orders", "poly_positions", "poly_fills",
                   "poly_settlements", "poly_ledger", "poly_epochs",
                   "poly_calibration")

    # D4: source tag for critical integrity events (N3 catalog).
    EVENT_SOURCE = "poly_us_trader"

    def __init__(self, db_path: str | None = None, mode: str = "dry",
                 auto_sync: bool = True, backup_dir: str | None = None):
        self.mode = "live" if mode == "live" else "dry"
        super().__init__(db_path=db_path or str(get_poly_db_path(self.mode)),
                         auto_sync=auto_sync, backup_dir=backup_dir)

    def _init_db(self):
        """Poly tables only; the kalshi schema is not created here."""
        conn = self._get_conn()
        with self._lock:
            # X1: Tables for Polymarket US edge measurement (measure_edge_poly.py)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_markets (
                    slug TEXT PRIMARY KEY,
                    series TEXT NOT NULL,
                    open_ts INTEGER NOT NULL,
                    close_ts INTEGER NOT NULL,
                    result TEXT,  -- 'yes' or 'no'
                    strike REAL,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_markets_series ON poly_markets(series)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_markets_close_ts ON poly_markets(close_ts)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_candles (
                    slug TEXT NOT NULL,
                    end_ts INTEGER NOT NULL,
                    yes_bid REAL,
                    yes_ask REAL,
                    no_bid REAL,
                    no_ask REAL,
                    volume REAL,
                    PRIMARY KEY (slug, end_ts)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_candles_slug_ts ON poly_candles(slug, end_ts)")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_orders (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    side TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'buy',
                    qty REAL NOT NULL,
                    price REAL NOT NULL,
                    cost REAL,
                    fee REAL,
                    status TEXT NOT NULL DEFAULT 'resting',
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_positions (
                    id TEXT PRIMARY KEY,
                    slug TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty REAL NOT NULL,
                    cost REAL,
                    price REAL,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_fills (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    side TEXT NOT NULL,
                    action TEXT NOT NULL,
                    qty REAL NOT NULL,
                    price REAL NOT NULL,
                    fee REAL,
                    order_id TEXT,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_settlements (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    side TEXT,
                    qty REAL,
                    payout REAL,
                    pnl REAL,
                    outcome INTEGER,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_ledger (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    event TEXT NOT NULL,
                    slug TEXT NOT NULL DEFAULT '',
                    payload_json TEXT,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_epochs (
                    id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    start_balance REAL,
                    cash REAL,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS poly_calibration (
                    id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT '',
                    synced INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            # N2 parity: the poly DB carries the same durable outbox table.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS event_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    type TEXT NOT NULL,
                    delivery_class TEXT NOT NULL DEFAULT 'critical',
                    payload_json TEXT NOT NULL,
                    venue TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    attempts INTEGER DEFAULT 0,
                    next_attempt_at TEXT DEFAULT (datetime('now')),
                    last_error TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    delivered_at TEXT NOT NULL DEFAULT '',
                    webhook_path TEXT NOT NULL DEFAULT ''
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_outbox_status ON event_outbox(status, next_attempt_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_event_outbox_event_id ON event_outbox(event_id)")
            # D3: durable per-row sync bookkeeping + quarantine for poison rows.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_quarantine (
                    table_name TEXT NOT NULL,
                    pk TEXT NOT NULL,
                    row_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    quarantined_at TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (table_name, pk)
                )
            """)
            for _table in self.SYNC_TABLES:
                for _col in ("sync_attempts INTEGER DEFAULT 0",
                             "last_error TEXT", "next_attempt_at TEXT"):
                    _add_column_if_missing(conn, _table, _col)  # reviewed: ALTER only when column absent; real errors propagate
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_orders_slug ON poly_orders(slug, ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_fills_slug ON poly_fills(slug, ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_settlements_slug ON poly_settlements(slug, ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_poly_ledger_event ON poly_ledger(event, ts)")
            conn.commit()

    # ── helpers ───────────────────────────────────────────────────────────

    def table_count(self, table: str) -> int:
        conn = self._get_conn()
        with self._lock:
            try:
                return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except Exception:
                return 0

    def unsynced_count(self, table: str) -> int:
        conn = self._get_conn()
        with self._lock:
            try:
                return int(conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE synced = 0").fetchone()[0])
            except Exception:
                return 0

    @staticmethod
    def _fid(parts: str) -> str:
        return hashlib.sha256(parts.encode("utf-8", errors="replace")).hexdigest()[:32]

    @staticmethod
    def _row_id(raw_line: str) -> str:
        """Deterministic id for a JSONL source line (importer idempotency)."""
        return hashlib.sha256(raw_line.encode("utf-8", errors="replace")).hexdigest()[:32]

    # ── atomic cycle write (acceptance: one transaction per cycle) ─────────

    def apply_poly_cycle(self, rows: Dict[str, Any]) -> Dict[str, int]:
        """D2: write a full trading cycle atomically.

        ``rows`` maps a poly table name to one row dict (or a list of them).
        Everything commits in a single SQLite transaction: a crash mid-cycle
        rolls back together — a position can never be left without its order
        row. Re-applying the same rows is idempotent (upsert on id).
        """
        counts: Dict[str, int] = {}
        conn = self._get_conn()
        with self._lock:
            try:
                for table, payload in (rows or {}).items():
                    if payload is None:
                        continue
                    items = payload if isinstance(payload, list) else [payload]
                    n = 0
                    for row in items:
                        if not row:
                            continue
                        data = dict(row)
                        data.setdefault("mode", self.mode)
                        cols = [c for c in data if c not in ("synced", "created_at")]
                        vals = [data[c] for c in cols]
                        ph = ", ".join(["?"] * len(cols))
                        sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
                        sql = (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph}) "
                               f"ON CONFLICT(id) DO UPDATE SET {sets}, synced = 0")
                        conn.execute(sql, vals)
                        n += 1
                    counts[table] = n
                conn.commit()
                return counts
            except Exception as e:
                conn.rollback()
                log.warning("apply_poly_cycle rollback: %s", e)
                raise

    # ── position snapshot mirror ───────────────────────────────────────────

    def replace_positions(self, positions: List[Dict[str, Any]],
                          mode: str | None = None) -> bool:
        """Mirror the current JSON position snapshot into poly_positions.

        Idempotent upsert keyed by ``slug|side``; rows for positions that are
        no longer present are removed. Called at every _save_state point.
        """
        mode = mode or self.mode
        conn = self._get_conn()
        have: set = set()
        with self._lock:
            try:
                for p in positions or []:
                    pid = f"{p.get('slug', '')}|{p.get('side', '')}"
                    have.add(pid)
                    conn.execute(
                        "INSERT INTO poly_positions (id, slug, side, qty, cost, price, mode, synced) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
                        "ON CONFLICT(id) DO UPDATE SET qty = excluded.qty, cost = excluded.cost, "
                        "price = excluded.price, mode = excluded.mode, synced = 0",
                        (pid, p.get("slug", ""), p.get("side", ""),
                         float(p.get("qty", 0) or 0),
                         float(p.get("cost", 0) or 0),
                         float(p.get("price", 0) or 0), mode))
                if have:
                    placeholders = ", ".join("?" * len(have))
                    conn.execute(
                        f"DELETE FROM poly_positions WHERE mode = ? AND id NOT IN ({placeholders})",
                        (mode, *sorted(have)))
                else:
                    conn.execute("DELETE FROM poly_positions WHERE mode = ?", (mode,))
                conn.commit()
                return True
            except Exception as e:
                conn.rollback()
                log.warning("replace_positions error: %s", e)
                return False

    # ── recording helpers (used by the trader wiring) ─────────────────────

    def record_settlement(self, settle_key: str, slug: str, position: Dict[str, Any],
                          pnl: float, payout: float, outcome: int,
                          mode: str | None = None) -> bool:
        """D2: one idempotent settlement row (id = settle_key)."""
        mode = mode or self.mode
        try:
            self.apply_poly_cycle({"poly_settlements": {
                "id": settle_key,
                "ts": datetime.now(timezone.utc).isoformat(),
                "slug": slug,
                "side": position.get("side", ""),
                "qty": float(position.get("qty", 0) or 0),
                "payout": float(payout),
                "pnl": float(pnl),
                "outcome": int(outcome),
                "mode": mode,
            }})
            return True
        except Exception:
            return False

    def record_order(self, order: Dict[str, Any], mode: str | None = None) -> bool:
        """D2: one order row (id = caller's order id, e.g. venue id or coid)."""
        mode = mode or self.mode
        try:
            self.apply_poly_cycle({"poly_orders": {
                "id": str(order["id"]),
                "ts": order.get("ts") or datetime.now(timezone.utc).isoformat(),
                "slug": order.get("slug", ""),
                "side": order.get("side", ""),
                "action": order.get("action", "buy"),
                "qty": float(order.get("qty", 0) or 0),
                "price": float(order.get("price", 0) or 0),
                "cost": float(order.get("cost", 0) or 0) if order.get("cost") is not None else None,
                "fee": float(order.get("fee", 0) or 0) if order.get("fee") is not None else None,
                "status": order.get("status", "resting"),
                "mode": mode,
            }})
            return True
        except Exception:
            return False

    def record_fill(self, fill: Dict[str, Any], mode: str | None = None) -> bool:
        """D2: mark the order filled and append a fill row (acceptance: fills)."""
        mode = mode or self.mode
        oid = str(fill.get("order_id", ""))
        ts = fill.get("ts") or datetime.now(timezone.utc).isoformat()
        rows: Dict[str, Any] = {"poly_fills": {
            "id": self._fid(f"{oid}|{fill.get('slug','')}|{fill.get('side','')}|"
                            f"{fill.get('qty', 0)}|{fill.get('price', 0)}"),
            "ts": ts,
            "slug": fill.get("slug", ""),
            "side": fill.get("side", ""),
            "action": fill.get("action", "buy"),
            "qty": float(fill.get("qty", 0) or 0),
            "price": float(fill.get("price", 0) or 0),
            "fee": float(fill.get("fee", 0) or 0),
            "order_id": oid,
            "mode": mode,
        }}
        if oid:
            rows["poly_orders"] = {"id": oid, "ts": ts, "slug": fill.get("slug", ""),
                                   "side": fill.get("side", ""),
                                   "action": fill.get("action", "buy"),
                                   "qty": float(fill.get("qty", 0) or 0),
                                   "price": float(fill.get("price", 0) or 0),
                                   "status": "filled", "mode": mode}
        try:
            self.apply_poly_cycle(rows)
            return True
        except Exception:
            return False

    def mirror_ledger(self, record: Dict[str, Any], mode: str | None = None) -> bool:
        """Mirror one paper-ledger record: poly_ledger row plus order/fill rows
        for trade events. Caller (poly_us_trader._append_ledger) wraps this in
        try/except — trading never depends on it."""
        mode = mode or self.mode
        ev = record.get("event", "")
        ts = record.get("timestamp", "")
        raw = json.dumps(record, sort_keys=True, default=str)
        lid = self._fid(raw)
        rows: Dict[str, Any] = {"poly_ledger": [{
            "id": lid, "ts": ts, "event": ev, "slug": record.get("slug", ""),
            "payload_json": raw, "mode": mode,
        }]}
        if ev == "open":
            oid = f"{lid}:o"
            rows["poly_orders"] = [{
                "id": oid, "ts": ts, "slug": record.get("slug", ""),
                "side": record.get("side", ""), "action": "buy",
                "qty": float(record.get("qty", 0) or 0),
                "price": float(record.get("price", 0) or 0),
                "cost": float(record.get("cost", 0) or 0),
                "fee": float(record.get("fee", 0) or 0),
                "status": "filled", "mode": mode,
            }]
            rows["poly_fills"] = [{
                "id": f"{lid}:f", "ts": ts, "slug": record.get("slug", ""),
                "side": record.get("side", ""), "action": "buy",
                "qty": float(record.get("qty", 0) or 0),
                "price": float(record.get("price", 0) or 0),
                "fee": float(record.get("fee", 0) or 0),
                "order_id": oid, "mode": mode,
            }]
        elif ev in ("rotate_exit", "exit", "close"):
            oid = f"{lid}:o"
            rows["poly_orders"] = [{
                "id": oid, "ts": ts, "slug": record.get("slug", ""),
                "side": record.get("side", ""), "action": "sell",
                "qty": float(record.get("qty", 0) or 0),
                "price": float(record.get("exit_price", record.get("price", 0)) or 0),
                "cost": float(record.get("payout", 0) or 0),
                "fee": float(record.get("fee", 0) or 0),
                "status": "filled", "mode": mode,
            }]
            rows["poly_fills"] = [{
                "id": f"{lid}:f", "ts": ts, "slug": record.get("slug", ""),
                "side": record.get("side", ""), "action": "sell",
                "qty": float(record.get("qty", 0) or 0),
                "price": float(record.get("exit_price", record.get("price", 0)) or 0),
                "fee": float(record.get("fee", 0) or 0),
                "order_id": oid, "mode": mode,
            }]
        try:
            self.apply_poly_cycle(rows)
            return True
        except Exception:
            return False

    # ── legacy importer ────────────────────────────────────────────────────

    def import_legacy(self, state_file, ledger_file, calibration_file=None,
                      mode: str | None = None) -> Dict[str, int]:
        """D2: idempotently import the pre-D2 JSON state + JSONL ledgers.

        Deterministic ids (raw-line hashes, settle keys, epoch timestamps)
        make a second run a no-op. Returns row totals per table after import.
        """
        mode = mode or self.mode
        conn = self._get_conn()
        with self._lock:
            try:
                state = {}
                sp = Path(state_file) if state_file else None
                if sp and sp.exists():
                    try:
                        state = json.loads(sp.read_text())
                    except Exception as e:
                        log.warning("import_legacy: unreadable state file %s: %s", sp, e)
                epoch = state.get("epoch_started_at")
                if epoch:
                    conn.execute(
                        "INSERT OR IGNORE INTO poly_epochs "
                        "(id, started_at, start_balance, cash, mode) VALUES (?, ?, ?, ?, ?)",
                        (str(epoch), str(epoch),
                         float(state.get("start_balance", 0) or 0),
                         float(state.get("cash", 0) or 0), mode))
                for p in state.get("positions", []) or []:
                    pid = f"{p.get('slug', '')}|{p.get('side', '')}"
                    conn.execute(
                        "INSERT INTO poly_positions (id, slug, side, qty, cost, price, mode, synced) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
                        "ON CONFLICT(id) DO UPDATE SET qty = excluded.qty, cost = excluded.cost, "
                        "price = excluded.price, synced = 0",
                        (pid, p.get("slug", ""), p.get("side", ""),
                         float(p.get("qty", 0) or 0),
                         float(p.get("cost", 0) or 0),
                         float(p.get("price", 0) or 0), mode))

                lp = Path(ledger_file) if ledger_file else None
                if lp and lp.exists():
                    for raw in lp.read_text().splitlines():
                        raw = raw.strip()
                        if not raw:
                            continue
                        lid = self._row_id(raw)
                        try:
                            rec = json.loads(raw)
                        except Exception:
                            continue
                        ev = rec.get("event", "")
                        ts = rec.get("timestamp", "")
                        conn.execute(
                            "INSERT OR IGNORE INTO poly_ledger (id, ts, event, slug, payload_json, mode) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (lid, ts, ev, rec.get("slug", ""), raw, mode))
                        if ev == "open":
                            self._import_legacy_trade(conn, rec, raw, "buy", mode)
                        elif ev in ("rotate_exit", "exit", "close"):
                            self._import_legacy_trade(conn, rec, raw, "sell", mode)

                cp = Path(calibration_file) if calibration_file else None
                if cp and cp.exists():
                    for raw in cp.read_text().splitlines():
                        raw = raw.strip()
                        if not raw:
                            continue
                        lid = self._row_id(raw)
                        ts = ""
                        try:
                            rec = json.loads(raw)
                            ts = rec.get("ts") or rec.get("timestamp") or ""
                        except Exception:
                            pass
                        conn.execute(
                            "INSERT OR IGNORE INTO poly_calibration (id, ts, payload_json, mode) "
                            "VALUES (?, ?, ?, ?)",
                            (lid, ts, raw, mode))
                conn.commit()
                return {t: self.table_count(t) for t in self.SYNC_TABLES}
            except Exception:
                conn.rollback()
                raise

    def _import_legacy_trade(self, conn, rec: Dict[str, Any], raw: str,
                             action: str, mode: str) -> None:
        """Import one open/exit ledger record as an order + fill pair."""
        lid = self._row_id(raw)
        ts = rec.get("timestamp", "")
        slug = rec.get("slug", "")
        side = rec.get("side", "")
        qty = float(rec.get("qty", 0) or 0)
        price = float(rec.get("exit_price", rec.get("price", 0)) or 0)
        fee = float(rec.get("fee", 0) or 0)
        cost = float(rec.get("cost", rec.get("payout", 0)) or 0)
        oid = f"{lid}:o"
        conn.execute(
            "INSERT OR IGNORE INTO poly_orders "
            "(id, ts, slug, side, action, qty, price, cost, fee, status, mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?)",
            (oid, ts, slug, side, action, qty, price, cost, fee, mode))
        conn.execute(
            "INSERT OR IGNORE INTO poly_fills "
            "(id, ts, slug, side, action, qty, price, fee, order_id, mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"{lid}:f", ts, slug, side, action, qty, price, fee, oid, mode))

    # X1: Polymarket US edge measurement data collection
    def record_poly_market(self, slug: str, series: str, open_ts: int,
                           close_ts: int, result: str, strike: float = None) -> bool:
        """Record a Polymarket market for edge measurement.
        
        Args:
            slug: Market slug (e.g., 'cpc-btc-updown-15m-...')
            series: Series identifier (e.g., 'BTC-15M')
            open_ts: Market open timestamp (Unix seconds)
            close_ts: Market close/settlement timestamp (Unix seconds)
            result: Settlement result ('yes' or 'no')
            strike: Market strike price
            
        Returns:
            True if recorded successfully
        """
        try:
            conn = self._get_conn()
            with self._lock:
                conn.execute("""
                    INSERT OR REPLACE INTO poly_markets
                    (slug, series, open_ts, close_ts, result, strike)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (slug, series, open_ts, close_ts, result.lower(), strike))
                conn.commit()
                return True
        except Exception as e:
            log.warning("record_poly_market error: %s", e)
            return False

    def record_poly_candle(self, slug: str, end_ts: int,
                           yes_bid: float = None, yes_ask: float = None,
                           no_bid: float = None, no_ask: float = None,
                           volume: float = None) -> bool:
        """Record a Polymarket candle for edge measurement.
        
        Args:
            slug: Market slug
            end_ts: Candle end timestamp (Unix seconds)
            yes_bid: YES bid price
            yes_ask: YES ask price
            no_bid: NO bid price
            no_ask: NO ask price
            volume: Trading volume
            
        Returns:
            True if recorded successfully
        """
        try:
            conn = self._get_conn()
            with self._lock:
                conn.execute("""
                    INSERT OR REPLACE INTO poly_candles
                    (slug, end_ts, yes_bid, yes_ask, no_bid, no_ask, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (slug, end_ts, yes_bid, yes_ask, no_bid, no_ask, volume))
                conn.commit()
                return True
        except Exception as e:
            log.warning("record_poly_candle error: %s", e)
            return False

class LocalDBAPI:
    """Legacy database API backed only by local SQLite."""
    
    def __init__(self):
        self.db = get_local_db()
    
    def insert_signal(self, signal_data: Dict[str, Any]) -> bool:
        return self.db.insert_signal(signal_data)
    
    def insert_signals_batch(self, signals: List[Dict[str, Any]]) -> bool:
        return self.db.insert_signals_batch(signals)
    
    def insert_order(self, order_data: Dict[str, Any]) -> bool:
        return self.db.insert_order(order_data)
    
    def set_bot_state(self, key: str, value: Any) -> bool:
        return self.db.set_bot_state(key, value)
    
    def set_bot_state_batch(self, states: Dict[str, Any]) -> bool:
        return self.db.set_bot_state_batch(states)
    
    def get_bot_state(self, key: str) -> Optional[Any]:
        return self.db.get_bot_state(key)
    
    def insert_backtest_run(self, params: Dict[str, Any], metrics: Dict[str, Any]) -> bool:
        return self.db.insert_backtest_run(params, metrics)
    
    def health_check(self) -> bool:
        # Local DB is always healthy if we can connect
        try:
            conn = self.db._get_conn()
            conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False
    
    @property
    def enabled(self) -> bool:
        """Always True for local DB — no external credentials needed."""
        return True
    
# Global LocalDB API instance (lazy)
_local_db_api: Optional[LocalDBAPI] = None


def get_local_db_api() -> LocalDBAPI:
    """Get or create the global local SQLite API instance."""
    global _local_db_api
    if _local_db_api is None:
        _local_db_api = LocalDBAPI()
    return _local_db_api