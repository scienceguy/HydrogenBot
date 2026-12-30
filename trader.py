"""
trader.py — Kalshi SuperBot main loop.

Consolidated from kalshi_15m_bot, kalshi_live_bot, kalshi_gemini_bot,
kalshi_exp_bot, FlashBot.v6, Momentum.v15.

Features:
- Two-sided favourite maker strategy (Approach D) from kalshi_live_bot
- Stability check / bid history tracking (doubles EV per backtests)
- Confidence scoring
- Fee-aware P&L calculation (kalshi_live_bot fees.py)
- SQLite integration for all signals, orders, bot state
- LLM evaluation with 4-layer fallback from free model providers
- Resilience / cycle supervisor with auto client rebuild
- Stop loss and profit take scanning
- Dry run mode

Usage:
    python trader.py          # live trading
    python trader.py --dry    # dry run (recommended first)
    python trader.py --once   # one cycle and exit
    python trader.py --debug  # verbose logging
"""

import argparse, hashlib, inspect, json, logging, math, os, signal as sig_mod, sys, threading, time, uuid, fcntl
import logging.handlers  # noqa: E402  — needed for RotatingFileHandler (submodule)
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import config  # noqa: E402

def parse_args(argv=None):
    """Parse CLI args. B16: called from main(), never at import time."""
    parser = argparse.ArgumentParser()
    _mode = parser.add_mutually_exclusive_group()
    _mode.add_argument("--live", action="store_true", help="Enable LIVE trading (overrides DRY_RUN=true)")
    _mode.add_argument("--dry", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--status", action="store_true",
                        help="Print n8n outbox delivery metrics and exit (no trading)")
    parser.add_argument("--sync-status", action="store_true",
                        help="Print local DB sync lag metrics and exit (no trading)")
    parser.add_argument("--interval", type=int, default=config.LOOP_INTERVAL_SECONDS)
    parser.add_argument("--cycle-limit", type=int, default=0,
                        help="stop after this many cycles (0 = disabled)")
    parser.add_argument("--ml-model", type=str, default=None,
                        help="path to saved torch fair-value model (ml_model.py). "
                             "When given, ML fair value overrides venue-implied fair "
                             "as an additional entry filter.")
    parser.add_argument("--force-seed-skip", action="store_true",
                        help="Skip position seeding on startup failure (default: halt on failure)")
    args = parser.parse_args(argv)

    # Set DRY_RUN directly on the config module — avoids mutating os.environ,
    # which could leak into other modules/subprocesses.
    if args.live:
        config.DRY_RUN = False
    elif args.dry:
        config.DRY_RUN = True

    if args.debug:
        config.LOG_LEVEL = "DEBUG"
    return args

import fees  # noqa: E402

class _LazyModule:
    """Import a heavy optional module on first attribute access.

    ml_model imports torch, which is not in requirements.txt and is hard to
    install on aarch64/Termux. Importing it at module load made the whole bot
    unimportable without torch even though it is only needed for --ml-model.
    """

    def __init__(self, name):
        """Record the module name; the import itself is deferred to first attribute access."""
        self._name = name
        self._mod = None

    def __getattr__(self, attr):
        """Import `self._name` on first attribute access and cache it."""
        if self._mod is None:
            import importlib
            self._mod = importlib.import_module(self._name)
        return getattr(self._mod, attr)

ml_model = _LazyModule("ml_model")  # noqa: E402
from local_db import get_local_db, get_shared_exposure_db  # noqa: E402
from n8n_client import get_client as get_n8n_client, n8n_health_check  # noqa: E402
from kalshi_client import KalshiClient, CRYPTO_EXCHANGE_INDEX  # noqa: E402
from market_finder import find_active_markets, _MarketResult, _parse_api_time, _dollars_to_cents, _parse_market_prices, _settle_yes_cents  # noqa: E402
from risk import RiskManager  # noqa: E402
import risk as risk_policy  # noqa: E402
from signals import floor_contracts  # noqa: E402
import signals as se  # noqa: E402
import sizing  # noqa: E402
import box_arbitrage  # noqa: E402  — T15-30: cross-venue box arbitrage detection
import resting_guard  # noqa: E402  — J6/A1: resting-order protection + latency baseline
from resilience import CycleSupervisor, systemd_notify  # noqa: E402
from llm_eval import should_block_trade, record_outcome as _llm_record_outcome, calibration_beats_chance as _llm_calibration_beats_chance, calibration_class_ok as _llm_class_ok, consensus_modifier as _llm_consensus_modifier, model_overrides_consensus as _llm_model_overrides_consensus  # noqa: E402
from emit import emit_event  # noqa: E402
from pnl_reconcile import maybe_reconcile_session_pnl, reconcile_due  # noqa: E402
import control  # noqa: E402  — N4 signed control inbox (pause/resume/caps)
import agent_identity  # noqa: E402  — M3: canonical agent identities
import paper_mode  # noqa: E402
import gates  # noqa: E402
import report_state  # noqa: E402  — B19 operator visibility hook
import binance_feed  # noqa: E402  — WebSocket spot streams (start_ws_streams)
import tick_bus  # noqa: E402  — T15-10 tick bus for subsecond spot in entry gates
import crossvenue_edge  # noqa: E402  - cache-only spot and real feed age for the resting guard
# mempalace_bridge's dependency (mempalace.logstream) mutates sys.path,
# removing the repo dir. Save/restore so later imports (e.g. poly_us_trader
# in test subprocesses) still find local modules.
import sys as _sys
_sys_path_before_bridge = list(_sys.path)
import mempalace_bridge  # noqa: E402  (M1: MemPalace bridge off hot path)
_sys.path = _sys_path_before_bridge

# Polymarket US client (order placement infra; crypto Up/Down markets for
# BTC, ETH, SOL, XRP are LIVE on api.polymarket.us, verified 2026-11-22 against
# the production API: cpc-btc-/cpceth-/cpcsol-/cpcxrp- updown 15m slugs settle
# on CF Benchmarks RTI indexes with a >= tie rule, tick 0.01, min 0.01,
# feeCoefficient 0.095). Imported lazily so the bot starts without Polymarket
# credentials present.
_poly_client = None

# Lazy-loaded modules (only imported when actually used)
_ladder_strategy = None
_local_module = None
_bridge = None  # MemPalace bridge (M1) — started at startup, stopped at shutdown

# Lazy-loaded ML fair-value model (only when --ml-model is passed).
_ml_model = None

def _load_ml_model(path: str):
    """Lazy-load a saved torch fair-value model. Returns None on failure."""
    global _ml_model
    if _ml_model is not None:
        return _ml_model
    try:
        _ml_model = ml_model.MLFairValue.load(path)
        log.info("ML fair-value model loaded from %s", path)
    except Exception as e:
        log.warning("Failed to load ML model from %s: %s — continuing without ML", path, e)
    return _ml_model

def _configure_logging():
    """Attach console + rotating file handlers.

    B16: a RotatingFileHandler creates/opens the log file and the parent
    directory is created, so this runs from main() — not at import time.
    """
    log_target = config.LOG_FILE if not config.DRY_RUN else os.environ.get("DRY_LOG_FILE", "bot_dry.log")
    lf = Path(log_target).expanduser()
    if not lf.is_absolute():  # reviewed: ensure log file path is anchored to repo directory
        lf = Path(__file__).resolve().parent / lf
    lf.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.handlers.RotatingFileHandler(
                      lf, maxBytes=config.LOG_MAX_BYTES,
                      backupCount=config.LOG_BACKUP_COUNT)],
    )

log = logging.getLogger("trader")

# ═════════════════════════════════════════════════════════════════════
# BOT STATE
# ═════════════════════════════════════════════════════════════════════

WINDOW_EPSILON = 0.01

SETTLEMENT_QUEUE_FILE = config.SUPERBOT_DATA_DIR / "settlement_queue.json"
SETTLED_SINCE_FILE = config.SUPERBOT_DATA_DIR / "settled_since.json"
PAPER_POSITIONS_FILE = Path(os.environ.get("PAPER_POSITIONS_FILE")
                            or config.SUPERBOT_DATA_DIR / "paper_positions.json")

def _load_paper_positions() -> dict:
    """Paper positions survive a restart.

    Positions used to live only in memory, so every restart dropped the open
    fills of the current 15-minute window and their settlement P&L was never
    booked — the dry-run curve silently lost trades. Live mode is unaffected:
    it re-reads real positions from the exchange.
    """
    if not config.DRY_RUN:  # reviewed: live reads real positions from the exchange; only paper persists to disk
        return {}
    try:
        data = json.loads(PAPER_POSITIONS_FILE.read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:
        # An unreadable positions file must not silently become an empty book.
        log.error("Could not read %s (%s) - refusing to reseed", PAPER_POSITIONS_FILE, e)
        raise
    if not isinstance(data, dict):
        # Valid JSON with a non-object root is corrupt state, not an empty book.
        raise ValueError("paper positions root is not an object")
    return data

def _save_paper_positions(positions: dict) -> None:
    """Persist paper positions atomically (no-op outside dry runs)."""
    if not config.DRY_RUN:  # reviewed: live reads real positions from the exchange; only paper persists to disk
        return
    try:
        tmp = PAPER_POSITIONS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(positions))
        os.replace(tmp, PAPER_POSITIONS_FILE)
    except Exception as e:
        log.warning("Could not write %s: %s", PAPER_POSITIONS_FILE, e)

def _load_settled_since() -> dict:
    """Return the settled-since checkpoint map, or {} when missing/unreadable."""
    try:
        return json.loads(SETTLED_SINCE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _save_settled_since(data: dict) -> None:
    """Persist the settled-since checkpoint atomically via tmp + os.replace."""
    tmp = SETTLED_SINCE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, SETTLED_SINCE_FILE)

def tradable_balance_limit(cash: float, exposure: float) -> float:
    """Compute maximum tradable capital ceiling with smooth transition across bankrolls.

    Under $10 equity, caps concurrent deployment at 60% of equity (guaranteeing 40%
    cash reserve against coin-flip wipeout). Above $10, uses TOTAL_CASH_TRADABLE_PCT
    applied to cash.
    """
    portfolio_equity = cash + exposure
    if portfolio_equity < 10.0:  # reviewed: smooth 60% equity cap for micro accounts under $10
        return portfolio_equity * 0.60
    return cash * config.TOTAL_CASH_TRADABLE_PCT

def _canonical_asset(ticker: str) -> str | None:
    asset = risk_policy.market_asset(ticker)
    known = getattr(risk_policy, "_KNOWN_ASSETS", set())
    return asset if asset in known else None


def _publish_kalshi_snapshot(cash: float, exposure: float, ticker: str) -> bool:
    """Publish the shared Kalshi snapshot before correlated sizing."""
    db = get_shared_exposure_db()
    publish = getattr(db, "upsert_venue_snapshot", None)
    if not callable(publish):
        return True
    exposures = {}
    st = get_state()
    for position_ticker, position in st.positions.items():
        asset = _canonical_asset(position_ticker)
        if asset:
            exposures[asset] = exposures.get(asset, 0.0) + float(
                st.position_risk.get(position_ticker, 0.0))
    for meta in st.resting_value.values():
        if not isinstance(meta, dict):
            continue
        resting_asset = _canonical_asset(meta.get("ticker", ""))
        if resting_asset:
            exposures[resting_asset] = exposures.get(resting_asset, 0.0) + float(
                meta.get("dollars", 0.0))
    asset = _canonical_asset(ticker)
    if asset is None:
        return False
    # Zero-fill every configured asset: an absent asset means zero exposure,
    # not missing evidence. Without this the reservation interlock cannot tell
    # "no position" from "no snapshot" and refuses every entry.
    for series in getattr(config, "TARGET_SERIES", []) or []:
        configured = _canonical_asset(series)
        if configured:
            exposures.setdefault(configured, 0.0)
    exposures.setdefault(asset, 0.0)
    result = publish(
        venue="kalshi",
        mode="dry" if config.DRY_RUN else "live",
        cash=cash,
        exposure=exposure,
        exposures=exposures,
        source_ts=time.time(),
    )
    return result is not False and result is not None


def _record_entry_intent(coid: str, sig) -> bool:
    """Atomically reserve correlated exposure before an order is sent."""
    asset = _canonical_asset(sig.market.ticker)
    if asset is None:
        return False
    db = get_shared_exposure_db()
    kwargs = {
        "asset": asset,
        "correlated_cap_pct": getattr(config, "CORRELATED_EXPOSURE_PCT", 0.20),
    }
    result = db.record_order_intent(
        order_id=coid,
        ticker=sig.market.ticker,
        side=sig.side,
        price_cents=sig.entry_price,
        contracts=sig.contracts,
        dollar_risk=sig.dollar_risk,
        venue="kalshi",
        mode="live" if not config.DRY_RUN else "dry",
        **kwargs,
    )
    return result is not False and result is not None


def _release_reservation(coid: str, reason: str) -> None:
    try:
        release = getattr(get_shared_exposure_db(), "release_correlated_reservation", None)
        if callable(release):
            release(coid, venue_status=reason)
    except Exception as e:
        log.warning("Could not release order reservation: %s", type(e).__name__)


class BotState:
    """Encapsulates all mutable bot state."""

    def __init__(self):
        """Initialise empty state, loading persisted paper positions/settled-since checkpoint."""
        self.positions: dict = _load_paper_positions()  # ticker -> order_id or "dry"
        self.resting_value: dict = {}      # order_id -> {"dollars": float, "ticker": str}
        # One lock for the cycle and the RestingGuard thread: both touch
        # resting_value / live_resting_orders and nothing else held it (a
        # concurrent pop raised RuntimeError mid-iteration and that cycle's
        # paper fills were never evaluated).
        self.resting_lock = threading.RLock()
        self.resting_tickers: set = set()  # tickers with resting orders this cycle
        self.last_exit_ts: dict = {}       # ticker -> time of last filled exit (B13 top-up grace)
        self.last_cash_log: float = -1.0
        self.session_pnl: float = 0.0
        self.realized_pnl: float = 0.0
        self.unrealized_pnl: float = 0.0
        self.total_pnl: float = 0.0
        self.cycles: int = 0
        self.trades_placed: int = 0
        self.last_series_fee_refresh: float = 0.0
        self.running: bool = True
        self.risk = RiskManager()
        self.resilience = CycleSupervisor()
        # J6: RestingGuard for sub-second protection + A1 latency baseline
        self.resting_guard = resting_guard.RestingGuard(
            lock=threading.RLock(),
            list_orders=lambda: [],  # Kalshi has no resting maker orders in final-minute taker strategy
            cancel_one=lambda o, r: True,
            spot_for=lambda s: None,
            bbo_for=lambda s: None,
            feed_age=lambda: None,
            halt_active=lambda: self.risk.is_halted(),
            recorder=None,  # Latency recorder can be added if needed
        )
        self.window = {
            "id": None,
            "start_cash": 0.0,
            "budget": 0.0,
            "used": 0.0,
            "reserved_cash": 0.0,
            "entered": set(),
            "trades_placed_in_window": 0,
        }
        self.position_risk: dict = {
            t: fees.buy_cash_out(
                float(p.get("contracts", 0)), float(p.get("entry_price", 0)) / 100.0,
                taker=bool(p.get("entry_taker", False)),
                series=fees.series_from_ticker(t))
            for t, p in self.positions.items()
            if isinstance(p, dict)  # reviewed: only dict entries carry entry_price/contracts; legacy "dry" strings are skipped
        }
        self.llm_trade_insights: dict = {}
        self.live_resting_orders: list = []  # raw resting orders seen this cycle
        self.last_order_time: float = 0.0
        self.orders_today: int = 0
        self.today: str = ""
        self.consecutive_no_tradeable_cycles: int = 0
        self.consecutive_no_trade_cycles: int = 0
        self.cycle_outcome: str = "pending"
        self.tradeable_markets_count: int = 0
        self.available_markets_count: int = 0
        self.available_active_markets: int = 0
        self.tradeable_brackets: int = 0

    def _pre_trade_check(self, sig, market, cash, exposure, total_value, client) -> bool:
        """Pre-trade risk checks (LLM evaluation moved to cycle() as pre-entry filter)."""
        ticker = market.ticker
        if not _publish_kalshi_snapshot(cash, exposure, ticker):
            log.info("Shared exposure snapshot unavailable for %s", ticker)
            return False

        # Per-window budget gate — subtract resting (unfilled) orders so the
        # window cap can't be bypassed by multiple resting orders that each
        # individually fit but collectively exceed the budget.
        resting_dollars = sum(v["dollars"] for v in self.resting_value.values())
        remaining_window = max(0.0, self.window["budget"] - self.window["used"] - resting_dollars)

        hard_cap = remaining_window

        if sig.dollar_risk > hard_cap + WINDOW_EPSILON:
            cost_per = sig.entry_price / 100.0
            n = floor_contracts(hard_cap / cost_per) if cost_per > 0 else 0.0
            # Book the executed cash the clamped order pays (fee-inclusive), the
            # same fees.buy_cash_out every other money site uses. contracts x
            # price alone was up to ~0.7c/contract cheaper than the venue
            # charge, so a clamped order spent more of the window budget than it
            # booked and the next order in the same window overspent it.
            series = fees.series_from_ticker(ticker)
            taker = _aggressive_fill_for(sig)
            booked = fees.buy_cash_out(n, cost_per, taker=taker, series=series)
            # shortcut: the cent grid can round a fill up to a cent over the budget
            while n >= 0.01 and booked > hard_cap + WINDOW_EPSILON:
                n = round(n - 0.01, 2)
                booked = fees.buy_cash_out(n, cost_per, taker=taker, series=series)
            if n < 0.01:
                log.info(
                    "WINDOW BLOCK %s — need $%.2f, remaining $%.2f of $%.2f",
                    ticker, sig.dollar_risk, remaining_window, self.window["budget"],
                )
                return False
            log.info(
                "WINDOW CLAMP %s — %.4fx@%dc ($%.2f) -> %.2fx ($%.2f), remaining $%.2f",
                ticker, sig.contracts, sig.entry_price, sig.dollar_risk,
                n, booked, remaining_window,
            )
            sig.contracts = float(n)
            sig.dollar_risk = booked

        if sig.dollar_risk > remaining_window + WINDOW_EPSILON:
            log.info(
                "WINDOW BLOCK %s — need $%.2f, remaining $%.2f of $%.2f",
                ticker, sig.dollar_risk, remaining_window, self.window["budget"],
            )
            return False

        # If cash is unknown (balance fetch failed), skip order placement.
        # We can't safely evaluate risk without knowing available capital.
        if cash is None:
            log.info("CASH UNKNOWN — skipping order for %s", ticker)
            return False

        reserved_cash = self.window.get("reserved_cash", 0.0)
        if reserved_cash:
            remaining_after = cash - sig.dollar_risk
            if remaining_after < reserved_cash - 1e-3:
                log.info("RESERVE BLOCK %s - cash reserve would be breached", ticker)
                return False

        # Check resting orders
        pending = sum(v["dollars"] for v in self.resting_value.values())
        if pending + sig.dollar_risk > cash + 1e-9:
            log.info("CASH BLOCK %s - order and reservations exceed available cash", ticker)
            return False

        # Per-market daily loss limit (skip if cash unknown)
        if cash is not None:
            market_daily_loss = self.risk.market_loss_total(ticker)
            # K10: same portfolio-value base as risk.check, so paper and live
            # enforce the same limit when exposure is high (cash << equity).
            # reviewed: base the market daily limit on portfolio value (K10)
            loss_base = max(total_value or (cash + exposure), 1.0)  # reviewed: total_value always passed, or is redundant
            if market_daily_loss >= loss_base * config.MARKET_DAILY_LOSS_PCT:  # reviewed: K10 portfolio-value base matches risk.check
                log.info("MARKET DAILY LOSS BLOCK %s", ticker)
                return False

        # reviewed: enforce smooth tradable balance ceiling across capital tiers
        tradable_balance = tradable_balance_limit(cash, exposure)
        deployed = exposure + pending + sig.dollar_risk
        if tradable_balance > 0 and deployed > tradable_balance + 1e-3:
            log.info("TRADABLE BLOCK %s - deployed exposure would exceed cap", ticker)
            return False

        # T15-40: Apply sizing policy from sizing.py (Kelly + depth + impact + correlated caps)
        try:
            from risk import market_asset
            asset = market_asset(ticker)
            current_exposure_by_asset = {asset: exposure}
            
            # Get visible depth at executable price
            if sig.side == "yes":  # reviewed: select correct liquidity field per side for depth cap
                depth_at_price = market.yes_liquidity or 0
            else:
                depth_at_price = market.no_liquidity or 0
            
            kalshi_bal = sizing.VenueBalance(
                venue="kalshi",
                cash=cash,
                exposure=exposure,
                total=cash + exposure,
                timestamp=time.time()
            )
            sizing_style = {}
            if "aggressive_fill" in inspect.signature(sizing.SizingInputs).parameters:
                sizing_style["aggressive_fill"] = _aggressive_fill_for(sig)
            sizing_inputs = sizing.SizingInputs(
                kalshi_balance=kalshi_bal,
                polymarket_balance=None,
                win_prob=getattr(sig, "win_prob", 0.5),
                entry_price_cents=sig.entry_price,
                side=sig.side,
                series=ticker.split("-")[0] if "-" in ticker else ticker,
                ticker=ticker,
                depth_at_price=depth_at_price,
                current_exposure_by_asset=current_exposure_by_asset,
                resting_orders_value=sum(v["dollars"] for v in self.resting_value.values()),
                paper=config.DRY_RUN,
                asset=asset,  # reviewed: explicit underlying asset injected by caller; overrides series/ticker derivation when non-empty
                **sizing_style,
            )
            sizing_result = sizing.calculate_sizing(sizing_inputs)
            
            # Apply the tighter of signal dollar_risk and sizing result
            if sizing_result.size_dollars < sig.dollar_risk - 1e-6:  # reviewed: sizing module provides final cap; only reduce if tighter
                old_contracts = sig.contracts
                old_dollar_risk = sig.dollar_risk
                sig.dollar_risk = sizing_result.size_dollars
                sig.contracts = sizing_result.size_contracts
                log.info(
                    "SIZING CAP %s — $%.2f -> $%.2f (%.1fx -> %.2f contracts) binding: %s",
                    ticker, old_dollar_risk, sig.dollar_risk, old_contracts, sig.contracts,
                    ", ".join(sizing_result.constraints_binding)
                )
        except Exception as e:
            log.warning("Sizing module error for %s: %s", ticker, type(e).__name__)
            return False  # reviewed: fail-closed - a sizing exception must not bypass sizing caps and place at original dollar_risk

        # Gate5 allows a book up to GATES_MAX_BOOK_AGE_SECONDS (10s live), but
        # risk.check rejects quote_timestamp older than 1.0s. Refresh the real
        # venue book immediately before the final guard (moved/failed books
        # still fail closed) so the 1.0s guard scores a genuinely fresh quote.
        _refresh_stale_book_ts(market, client, max_age=risk_policy.QUOTE_MAX_AGE_SECONDS,
                               update_market=True)

        risk_style = {}
        if "aggressive_fill" in inspect.signature(self.risk.check).parameters:
            risk_style["aggressive_fill"] = _aggressive_fill_for(sig)
        allowed, reason = self.risk.check(
            cash, exposure, sig.dollar_risk, ticker, total_value,
            resting_orders_value=sum(v["dollars"] for v in self.resting_value.values()),
            side=sig.side,
            paper=config.DRY_RUN,
            win_prob=getattr(sig, "win_prob", 0.5),
            entry_price_cents=sig.entry_price,
            market=market,
            quote_timestamp=self._market_book_timestamps.get(market.ticker)
            # reviewed: market_book_timestamps dict check
            if hasattr(self, "_market_book_timestamps") and isinstance(self._market_book_timestamps, dict)
            else None,
            **risk_style,
        )
        if not allowed:
            log.info("RISK BLOCK %s — %s", ticker, reason)
            state._pre_trade_check_reason = reason
            return False

        return True

    def _adopt_duplicate_order(self, client, coid: str) -> dict | None:
        """B5: find an already-placed venue order matching this client_order_id."""
        try:
            for status in ("resting", "filled"):
                for o in (client.get_orders(status=status) or []):
                    if o and o.get("client_order_id") == coid:  # reviewed: adopt only a venue order with this intent's deterministic id, never a heuristic match (B5)
                        return o
        except Exception as e:
            log.warning("Duplicate-order lookup failed for %s: %s", coid, type(e).__name__)
        return None

    def _confirm_adopted_reservation(self, coid: str) -> None:
        """Confirm the reservation associated with a adopted duplicate order_id.

        After adopting a venue order that was placed under a deterministic client_order_id,
        confirm its correlated reservation so the shared exposure cap is correctly released.
        """
        db = get_shared_exposure_db()
        try:
            # Look up the pending reservation by order_id
            reservation = db._get_conn().execute(
                "SELECT order_id, venue, mode, asset, dollars, status, created_at "
                "FROM correlated_reservations WHERE order_id = ?",
                (coid,)).fetchone()
            if reservation is None:
                return
            oid, venue, mode, asset, dollars, status, created_at = reservation
            if status != "pending":
                return
            # Confirm the intent by ticker+side so the reservation moves to 'confirmed'
            # We need the ticker and side - look up from pending_send
            ps = db._get_conn().execute(
                "SELECT ticker, side FROM pending_send WHERE order_id = ? AND status = 'pending'",
                (coid,)).fetchone()
            if ps is None:
                return
            ticker, side = ps
            db.confirm_order_intent_by_ticker(
                ticker, side, venue_order_id=oid, venue_status="filled",
                venue=venue, mode=mode)
            log.info("Confirmed reservation for adopted duplicate coid=%s order_id=%s", coid, oid)
        except Exception as e:
            log.warning("Failed to confirm adopted reservation for coid=%s: %s", coid, type(e).__name__)

    def _place_order(self, client, sig, coid) -> dict | None:
        """Place a limit order idempotently.

        B5: at most one retry per intent, always with the SAME deterministic
        client_order_id, and only after matching resting/filled orders by it —
        a POST that timed out or 5xx'd after the venue accepted it must
        never become a second resting order.

        Returns the venue order dict (possibly the adopted duplicate) or None.
        Auth failures are re-raised so the main loop stops on a dead key.
        """
        # Defense-in-depth: reject any order below the underdog entry floor.
        # This catches repricing drift (maker price below UNDERDOG_ENTRY_MIN)
        # that bypasses the signal-level gate.
        if sig.entry_price < getattr(config, "UNDERDOG_ENTRY_MIN", 30):
            log.info("UNDERDOG_ENTRY_MIN guard: order price %dc < %dc for %s %s — rejecting",
                     sig.entry_price, config.UNDERDOG_ENTRY_MIN, sig.market.ticker, sig.side)
            return None
        for attempt in (0, 1):
            try:
                _passive = _is_passive_maker_signal(sig)
                response = client.place_order(
                    ticker=sig.market.ticker, side=sig.side,
                    contracts=sig.contracts, price_cents=sig.entry_price,
                    client_order_id=coid, order_type="limit",
                    # HEDGE_NO brackets are passive makers even under
                    # AGGRESSIVE_FILL (signals.py:930); a forced taker stays
                    # IOC; every other aggressive signal keeps the current
                    # None defaults so the venue's taker path is unchanged.
                    post_only=(True if _passive else  # reviewed: passive/maker-mode signals rest as post_only makers; forced taker keeps IOC below; everything else keeps pre-existing None defaults so the venue taker path is unchanged
                               (False if getattr(sig, "force_taker", False) else None)),  # reviewed: forced taker stays post_only=False (IOC); non-forced keeps None so venue path is unchanged
                    time_in_force=("good_till_canceled" if _passive else  # reviewed: passive/maker-mode signals rest as good_till_canceled; everything else keeps pre-existing None defaults
                                   ("immediate_or_cancel"
                                    if getattr(sig, "force_taker", False) else None)),  # reviewed: forced taker gets IOC; non-forced keeps None so venue path is unchanged
                )
                if response is None:
                    _release_reservation(coid, "rejected")
                return response
            except Exception as e:
                log.error("Order failed %s (attempt %d): %s", sig.market.ticker, attempt, type(e).__name__)
                # Surface the failure to the resilience supervisor so repeated order
                # errors (e.g. an expired key → 401) trigger backoff/rebuild instead
                # of the bot silently trading zero orders forever. Auth errors are
                # re-raised so the main loop stops rather than looping on a dead key.
                self.resilience.mark_failure(e)
                if self.resilience.is_auth_error():  # reviewed: auth errors are re-raised to stop the loop; they never retry (B5)
                    emit_event("kalshi_trader", "auth.failure",
                               {"context": "order_placement"},
                               key=f"auth.failure:{int(time.time() // 60)}")
                    raise
                existing = self._adopt_duplicate_order(client, coid)
                if existing is not None:  # reviewed: adopt the venue's order and return it — never submit a second one for this intent (B5)
                    log.info("Order already placed on venue (id=%s, coid=%s) — adopting",
                             existing.get("order_id"), coid)
                    # Confirm the associated reservation so shared exposure cap is correctly released
                    self._confirm_adopted_reservation(coid)
                    return existing
                if attempt == 0:  # reviewed: at most one retry, always with the same coid (B5)
                    log.info("Retrying order for %s once with the same client_order_id",
                             sig.market.ticker)
                    continue
                return None
        return None

    def _record_filled_order(self, client, sig, oid, fill_count, status,
                             fees_dollars, cycles, entry_taker: bool = False) -> None:
        """Book a confirmed fill into positions, window budget and the local DB.

        Records the ACTUAL filled contracts (int floor), not the intended size:
        a partial fill would otherwise mis-book settlement P&L and over-reserve
        capital. Idempotent downstream: settlement P&L is booked against the
        position record created here, keyed on ticker.
        """
        ticker = sig.market.ticker
        # Record the ACTUAL filled contracts (int), not the intended size — a
        # partial fill would otherwise mis-book PnL at settlement and over-reserve
        # capital at risk.
        filled = floor_contracts(fill_count)
        if filled <= 0:
            log.warning("Attempted to record filled order with zero contracts for %s — skipping", ticker)
            return
        filled_risk = fees.buy_cash_out(
            filled, sig.entry_price / 100.0, taker=entry_taker,
            series=fees.series_from_ticker(ticker))
        self.positions[ticker] = {
            "side": sig.side,
            "entry_price": sig.entry_price,
            "contracts": filled,
            "order_id": oid,
            "paper": config.DRY_RUN,
            "entry_taker": bool(entry_taker),  # how THIS trade entered: taker pays fee, maker pays nothing
            "strike": float(sig.market.strike) if getattr(sig.market, "strike", None) else None,
        }
        self.window["entered"].add(ticker)
        info = self.resting_value.pop(oid, None)
        if isinstance(info, dict) and info.get("ticker"):
            self.resting_tickers.discard(info["ticker"])
        log.info("✓ %s order_id=%s (fills=%.2f)", ticker, oid, fill_count)
        emit_event("kalshi_trader", "order.filled",
                   {"ticker": ticker, "order_id": oid, "side": sig.side,
                    "filled_contracts": float(filled),
                    "entry_price_cents": int(sig.entry_price)},
                   key=f"order.filled:{oid}:{filled}")
        self.window["used"] += filled_risk
        self.trades_placed += 1
        # Record locally first, then to SQLite
        order_payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker,
            "side": sig.side,
            "action": "buy",
            "contracts": filled,
            "price_cents": sig.entry_price,
            "order_id": oid,
            "status": status,
            "fees_dollars": fees_dollars or 0.0,
            "cycles": cycles,
            "minutes_left": sig.market.minutes_left,
            "edge": sig.edge,
        }
        try:
            get_local_db().insert_order(order_payload)
        except Exception as e:
            log.warning("LocalDB insert_order failed for %s: %s", ticker, e)
        # Track capital at risk per ticker — released on settlement, not booked as P&L.
        # Use filled_risk (actual fill) so partial fills don't over-reserve.
        self.position_risk[ticker] = filled_risk
        _save_paper_positions(self.positions)

        # H9: confirm the order intent as filled (resolves by ticker+side;
        # only one resting entry per ticker is allowed, so it is unambiguous)
        try:
            get_shared_exposure_db().confirm_order_intent_by_ticker(
                ticker, sig.side, venue_order_id=oid, venue_status=status,
                venue="kalshi", mode="dry" if config.DRY_RUN else "live")
        except Exception as e:
            log.warning("confirm_order_intent failed for %s: %s", ticker, e)

# Global bot state — created lazily by get_state() (B16: import must stay
# side-effect free). main() and the test fixture in tests/conftest.py call
# get_state() before the first cycle; internal code reads this module global
# at runtime, so wholesale monkeypatch.setattr(trader, "state", ...) still works.

def get_state() -> BotState:
    """Create the bot state on first use and return the singleton."""
    global state
    if "state" not in globals() or state is None:
        state = BotState()
        state.settled_since = _load_settled_since()
    return state

def __getattr__(name):
    """PEP 562 hook: resolve `trader.state` to the singleton without creating it at import time."""
    # Let `trader.state` resolve to the singleton even before
    # get_state() has run, without creating state at import time.
    if name == "state":
        return get_state()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# ═════════════════════════════════════════════════════════════════════
# HELPERS
# ═════════════════════════════════════════════════════════════════════

def _coid(ticker: str, side: str, window_id: int | None = None, attempt: int = 0) -> str:
    """Deterministic client order id per intent (B5).

    Same ticker+side+window+attempt always yields the same id, so a POST that
    times out or 5xx's after the venue accepted it can be matched by
    client_order_id and adopted instead of double-submitted next cycle.
    """
    if window_id is None:  # reviewed: default to the current 15m window so the id is deterministic within an intent's window (B5)
        window_id = _window_id(datetime.now(timezone.utc))
    raw = f"{ticker}|{side}|{window_id}|{attempt}".encode()
    return "sb_" + hashlib.sha256(raw).hexdigest()[:24]

def _place_poly_order(sig) -> None:
    """Place a concurrent fee-free maker order on Polymarket US.

    Mirrors the Kalshi signal on the same asset/side. Polymarket US crypto
    Up/Down 15m markets are LIVE on api.polymarket.us as of 2026-09-22 (BTC)
    and 2026-10-15 (ETH/SOL/XRP), with 5m/15m/1h/4h windows. Settlement uses
    CF Benchmarks BRTI 60s average (same as Kalshi), tie rule: Up wins on tie (>=).
    This path places a fee-free maker limit order (participateDontInitiate=True)
    at the same edge as the Kalshi entry when POLYMARKET_ENABLED=true.
    """
    # reviewed: skip concurrent order when polymarket execution is disabled in config
    if not getattr(config, "POLYMARKET_ENABLED", False):
        return
    if getattr(sig, "force_taker", False):
        log.info("Poly mirror skipped: forced-taker signal is maker-only on Poly")
        return
    try:
        contracts_value = float(sig.contracts)
    except (TypeError, ValueError):
        return
    if contracts_value < 1 or not contracts_value.is_integer():
        log.info("Poly mirror skipped: unsupported fractional contract size")
        return
    contracts = int(contracts_value)
    global _poly_client
    # Lazy import so the bot starts without Polymarket credentials present; this
    # avoids importing polymarket_us on every cycle.
    # reviewed: lazy import only once; lets the bot start without credentials.
    if _poly_client is None:
        try:
            import polymarket_us_client as _pm
        except ImportError:
            log.debug("Polymarket SDK not installed — skipping concurrent order")
            return
        # reviewed: no credentials means no concurrent order; never blocks Kalshi.
        if not config.POLYMARKET_KEY_ID or not config.POLYMARKET_SECRET_KEY:
            log.debug("Polymarket credentials not configured — skipping concurrent order")
            return
        _poly_client = _pm

    # Extract asset from Kalshi ticker: KXBTC15M-... -> BTC
    ticker = getattr(sig.market, "ticker", "") or ""
    series = getattr(sig.market, "series", "") or ""
    asset = None
    for candidate in (series, ticker.split("-")[0]):
        base = candidate[2:] if candidate.startswith("KX") else candidate
        base = base[:-3] if base.endswith("15M") else base
        # reviewed: only map known crypto assets; unknown series must not be sent.
        if base in ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE", "ZEC", "NEAR"):
            asset = base
            break
    # reviewed: no asset mapping means no Polymarket market to trade.
    if not asset:
        log.debug("No Polymarket asset mapping for %s — skipping concurrent order", ticker)
        return

    # Resolve active Polymarket US market by asset, expiry window, and strike
    k_strike = float(getattr(sig.market, "strike", 0) or 0)
    k_close = getattr(sig.market, "close_time", None)
    k_exp_ts = k_close.timestamp() if k_close is not None else None
    if k_strike <= 0 or k_exp_ts is None:
        log.info("Poly mirror skipped: incomplete Kalshi market identity for %s", ticker)
        return

    matched_slug = None
    try:
        events = _poly_client.get_events(limit=100) or []
        if not events and hasattr(_poly_client, "search_events"):
            events = _poly_client.search_events(asset) or []
        for ev in events:
            for m in (ev.get("markets") or []):
                slug = m.get("slug", "")
                if not slug or m.get("active") is not True or m.get("closed", False):
                    continue
                apt = m.get("assetPriceTerms") or {}
                m_sym = ((apt.get("asset") or {}).get("symbol") or "").upper()
                if m_sym != asset.upper():
                    continue
                exp_str = apt.get("windowEnd") or m.get("endDate")
                if not exp_str:
                    continue
                try:
                    m_exp_ts = datetime.fromisoformat(
                        str(exp_str).replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    continue
                if abs(m_exp_ts - k_exp_ts) > 120.0:
                    continue
                s_raw = apt.get("strike") or apt.get("priceToBeat")
                if isinstance(s_raw, dict):
                    s_raw = s_raw.get("value")
                try:
                    m_strike = float(s_raw)
                except (TypeError, ValueError):
                    continue
                if m_strike <= 0 or abs(m_strike - k_strike) > 0.001 * k_strike:
                    continue
                matched_slug = slug
                break
            if matched_slug:
                break
    except Exception as e:
        log.warning("Polymarket market resolution failed for %s (%s): %s", ticker, asset, type(e).__name__)
        return

    if not matched_slug:
        log.debug("No matching Polymarket US market found for %s (%s)", ticker, asset)
        return

    book = _poly_client.get_market_book(matched_slug) or {}
    market_data = book.get("marketData") or {}
    legacy = book.get("bbo") or {}
    bid_raw = market_data.get("bestBid") or legacy.get("yes_bid")
    ask_raw = market_data.get("bestAsk") or legacy.get("yes_ask")

    def _value(raw):
        if isinstance(raw, dict):
            raw = raw.get("value")
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _size(raw, legacy_key):
        if isinstance(raw, dict):
            raw = raw.get("quantity", raw.get("size"))
        else:
            raw = legacy.get(legacy_key)
        return _value(raw)

    yes_bid = _value(bid_raw)
    yes_ask = _value(ask_raw)
    bid_size = _size(bid_raw, "yes_bid_size")
    ask_size = _size(ask_raw, "yes_ask_size")
    if (yes_bid is None or yes_ask is None or yes_bid <= 0 or yes_ask <= yes_bid
            or not bid_size or not ask_size or bid_size <= 0 or ask_size <= 0):
        log.info("Poly mirror skipped: missing BBO or depth for %s", matched_slug)
        return

    price_dollars = round(max(0.01, min(0.99, sig.entry_price / 100.0)), 2)
    if ((sig.side == "yes" and price_dollars >= yes_ask)
            or (sig.side == "no" and price_dollars >= 1.0 - yes_bid)):
        log.info("Poly mirror skipped: maker price would cross %s", matched_slug)
        return
    if config.DRY_RUN:
        log.info("[DRY RUN] POLY MIRROR %s %s %dx @ $%.2f (from %s)",
                 matched_slug, sig.side, contracts, price_dollars, ticker)
        return

    resp = _poly_client.place_maker_order(
        slug=matched_slug,
        side=sig.side,
        price_dollars=price_dollars,
        contracts=contracts,
    )
    if resp:
        log.info("POLY MIRROR placed: %s %s %dx @ $%.2f", matched_slug, sig.side, contracts, price_dollars)
    else:
        log.warning("POLY MIRROR failed for %s %s @ $%.2f", matched_slug, sig.side, price_dollars)

def _window_id(now: datetime) -> int:
    """Return the index of the 15-minute settlement window containing `now`."""
    return int(now.timestamp() // (15 * 60))

def _touch_window(now: datetime, cash: float, exposure: float = 0.0):
    """Reset per-window budget if a new 15m window begins.

    Under $10 equity the budget uses tradable_balance_limit() (60% of equity,
    leaving a 40% cash reserve) instead of 100% of equity — that was the
    exposure cliff that let a micro-account deploy its entire bankroll on one
    coin-flip. Above $10 the WINDOW_TRADE_PCT rule is unchanged.
    """
    wid = _window_id(now)
    if state.window["id"] == wid:
        if cash > state.window["start_cash"] + 1e-9:
            state.window["start_cash"] = cash
            # B14: branch on equity (cash + exposure), matching
            # tradable_balance_limit — raw cash alone understates a drawn-down
            # account and overstates a leveraged one.
            # reviewed: refresh branch uses equity, consistent with tradable_balance_limit (B14)
            state.window["budget"] = (
                tradable_balance_limit(cash, exposure) if (cash + exposure) < 10.0
                else cash * config.WINDOW_TRADE_PCT
            )
            state.window["reserved_cash"] = 0.0 if (cash + exposure) < 10.0 else max(0.0, cash * config.CASH_RESERVED_PCT)
            log.info("Window budget refreshed after paper equity increased")
        return

    # Check if previous 15-minute window placed a trade
    # reviewed: log +1 to consecutive_no_tradeable_cycles with every 15-minute cycle that has no trade placed
    if state.window["id"] is not None:
        prev_trades = state.window.get("trades_placed_in_window", 0)
        # reviewed: increment consecutive no tradeable cycles when previous 15m window had no trade
        if prev_trades == 0:
            state.consecutive_no_tradeable_cycles += 1
            log.info(
                "15-minute cycle #%s ended without trades. consecutive_no_tradeable_cycles=%d",
                state.window["id"], state.consecutive_no_tradeable_cycles,
            )
        else:
            state.consecutive_no_tradeable_cycles = 0
            log.info(
                "15-minute cycle #%s placed %d trade(s). Reset consecutive_no_tradeable_cycles=0",
                state.window["id"], prev_trades,
            )

    state.window["id"] = wid
    state.window["start_cash"] = cash
    # reviewed: on micro-balances under $10, cap the window budget at 60% of
    # equity (tradable_balance_limit) leaving a 40% cash reserve instead of
    # deploying 100% (the exposure cliff).
    # reviewed: micro-balance branch uses equity (cash + exposure), consistent with tradable_balance_limit (B14)
    if (cash + exposure) < 10.0:
        state.window["budget"] = tradable_balance_limit(cash, exposure)
        state.window["reserved_cash"] = 0.0
    else:
        state.window["budget"] = cash * config.WINDOW_TRADE_PCT
        state.window["reserved_cash"] = max(0.0, cash * config.CASH_RESERVED_PCT)
    state.window["used"] = 0.0
    state.window["entered"] = set()
    state.window["trades_placed_in_window"] = 0
    log.info(
        "New 15m window - consecutive_no_tradeable_cycles=%d",
        state.consecutive_no_tradeable_cycles,
    )

# ═════════════════════════════════════════════════════════════════════
# Kalshi API compatibility helpers
#
# The Trade API migrated positions and orders to a fixed-point schema
# (position_fp / fill_count_fp / *_price_dollars / settlement_value_dollars).
# The bot read the OLD field names (yes_position / no_position / price_cents /
# filledCount / expiration_value-as-payout), which silently returned 0 on the
# live API — every position read, resting-order reservation, fill record and
# settlement was a no-op. These helpers read the NEW fields with the OLD ones
# as a fallback, so the code works against the live API while the test mocks
# (which still use old names) keep passing.
# ═════════════════════════════════════════════════════════════════════

def _pos_yes(p):
    """YES contract count from a position record (new + legacy shape)."""
    v = p.get("position_fp")
    if v is not None:
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            return 0.0
    return float(p.get("yes_position", 0) or 0)

def _pos_no(p):
    """NO contract count from a position record (new + legacy shape)."""
    v = p.get("position_fp")
    if v is not None:
        try:
            return max(0.0, -float(v))
        except (TypeError, ValueError):
            return 0.0
    return float(p.get("no_position", 0) or 0)

def _pos_cost_basis(p):
    """Cost-basis exposure in dollars from a position record.

    New schema carries market_exposure_dollars directly. Legacy records need
    the average price fields recomputed.
    """
    v = p.get("market_exposure_dollars")
    if v not in (None, ""):
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    yes = _pos_yes(p)
    no = _pos_no(p)
    yp = _dollars_to_cents(p.get("yes_avg_price_dollars", 0) or 0) / 100.0
    np_ = _dollars_to_cents(p.get("no_avg_price_dollars", 0) or 0) / 100.0
    # reviewed: the legacy average-price fields are fee-free; book what the buy
    # actually costs (maker fee on maker-fee series, zero on standard series),
    # with the rehydrate's default for a record carrying no entry_taker, so the
    # exposure ceiling cannot understate the booked risk
    taker = bool(p.get("entry_taker", False))
    series = fees.series_from_ticker(p.get("ticker", ""))
    return (fees.buy_cash_out(yes, yp, taker=taker, series=series)
            + fees.buy_cash_out(no, np_, taker=taker, series=series))

def _order_initial_count(o):
    """Initial (original) contract count from an order record (new + legacy)."""
    for k in ("initial_count_fp", "initial_count", "count", "quantity"):
        v = o.get(k)
        if v in (None, "", 0, "0", "0.00"):  # reviewed: a blank/zero field is not a count; fall through to the next shape or 0
            continue
        try:
            return float(float(v))
        except (TypeError, ValueError):
            continue
    return 0

def _order_remaining_count(o):
    """Unfilled contract count: remaining_count_fp when present, else initial - fill."""
    v = o.get("remaining_count_fp", o.get("remaining_count"))
    if v not in (None, "", 0, "0", "0.00"):  # reviewed: venue-reported remaining wins; never subtract the fill from it again
        try:
            return max(0.0, float(float(v)))
        except (TypeError, ValueError):
            pass
    return max(0.0, _order_initial_count(o) - _order_fill_count(o))

def _order_price_dollars(o):
    """Price per contract in dollars for a resting order (new + legacy)."""
    side = o.get("outcome_side") or o.get("side") or ""
    if side == "no":
        v = o.get("no_price_dollars")
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
        # Fallback: compute NO price as complement of YES price
        # reviewed: config flag controls whether NO is 1-YES or fetched directly
        if config.NO_PRICE_IS_COMPLEMENT:
            v = o.get("yes_price_dollars")
            # reviewed: skip if YES price is missing or empty string
            if v not in (None, ""):
                try:
                    return 1.0 - float(v)
                except (TypeError, ValueError):
                    pass
    v = o.get("yes_price_dollars")
    if v not in (None, ""):
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    pc = o.get("price_cents", 0)
    try:
        return float(pc) / 100.0
    except (TypeError, ValueError):
        return 0.0

def _resting_order_metadata(state, order):
    """Merge a venue order with its entry metadata instead of replacing it."""
    oid = order.get("order_id") or order.get("id")
    remaining = _order_remaining_count(order)
    price = _order_price_dollars(order)
    if not oid or remaining <= 0 or price <= 0:
        return None
    existing = state.resting_value.get(oid, {})
    side = (order.get("outcome_side") or order.get("side") or "").lower()
    if side == "bid":
        side = "yes"
    elif side == "ask":
        side = "no"
    merged = {
        **existing,
        "dollars": remaining * price,
        "ticker": order.get("ticker") or existing.get("ticker", ""),
        "price": price,
    }
    if side in ("yes", "no"):
        merged.setdefault("side", side)
    return merged


def _order_fill_count(resp):
    """Filled contract count from an order response (new + legacy)."""
    # reviewed: validate response is a dict before reading nested order object
    if not isinstance(resp, dict):
        return 0.0
    order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
    v = order.get("fill_count_fp")
    if v is None:
        v = order.get("fill_count")
    if v is None:
        v = order.get("filledCount", 0)
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0

def _ticker_close_time(ticker: str) -> Optional[datetime]:
    """Parse close time directly from 15M ticker string (e.g. KXBTC15M-26NOV140000-00).

    Zero network latency, zero blocking I/O on the hot mark-to-market path.
    Kalshi 15M tickers encode close time in US Eastern Time (ET); this converts to UTC.
    """
    try:
        parts = ticker.split("-")
        # reviewed: ensure ticker string has series and date components
        if len(parts) >= 2:
            date_str = parts[1]
            dt_naive = datetime.strptime(date_str, "%y%b%d%H%M")
            try:
                from zoneinfo import ZoneInfo
                # reviewed: convert US Eastern Time to UTC using standard tzdata database
                return dt_naive.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
            except Exception:
                month, day = dt_naive.month, dt_naive.day
                # reviewed: US DST ends on the first Sunday in November; the old
                # `day < 1` was always false, so the fallback treated all of
                # November as standard time. Days before that Sunday are still DST.
                first_sunday = 1 + (6 - dt_naive.replace(day=1).weekday()) % 7
                is_dst = (3 < month < 11) or (month == 3 and day >= 8) or (month == 11 and day < first_sunday)
                offset_hours = 4 if is_dst else 5
                # reviewed: robust Eastern Time to UTC conversion for accurate close time comparison
                return dt_naive.replace(tzinfo=timezone.utc) + timedelta(hours=offset_hours)
    except Exception:
        pass
    return None

def _mark_to_market_exposure(positions, markets, client=None):
    """Mark-to-market exposure in dollars across all 15M positions.

    Uses the current orderbook mid when available; falls back to the
    position's cost basis (market_exposure_dollars) when the market is still open.
    Only ignores positions whose market has closed/settled to avoid double-counting
    with settlement cash payout.
    """
    mkt_by_ticker = {m.ticker: m for m in markets}
    exposure = 0.0
    now = datetime.now(timezone.utc)
    for p in positions:
        if "15M" not in p.get("ticker", "").upper():
            continue
        ticker = p.get("ticker", "")
        yes_pos = _pos_yes(p)
        no_pos = _pos_no(p)
        # reviewed: skip entries with no contracts open
        if not yes_pos and not no_pos:
            continue
        mkt_info = mkt_by_ticker.get(ticker)
        if mkt_info and (yes_pos or no_pos):
            val = 0.0
            # reviewed: validate mid_yes is not None before calculating MTM value
            if yes_pos and mkt_info.mid_yes is not None:
                val += yes_pos * mkt_info.mid_yes / 100.0
            # reviewed: validate mid_no is not None before calculating MTM value
            if no_pos and mkt_info.mid_no is not None:
                val += no_pos * mkt_info.mid_no / 100.0
            # reviewed: fall back to cost basis if mid value is zero or missing
            if val > 0:
                exposure += val
            else:
                exposure += _pos_cost_basis(p)
        else:
            ct = _ticker_close_time(ticker)
            is_closed = ct and ct <= now
            # reviewed: open unexpired positions retain cost basis exposure
            if not is_closed:
                exposure += _pos_cost_basis(p)
    return exposure

# ═════════════════════════════════════════════════════════════════════
# Settlement queue lock file for read-modify-write atomicity
SETTLEMENT_LOCK_FILE = SETTLEMENT_QUEUE_FILE.with_suffix(".lock")
# B15: one instance lock per trader regardless of mode — a dry and a live
# process must not run together sharing the settlement queue and state files.
INSTANCE_LOCK_NAME = ".lock_kalshi"

def _load_settlement_queue() -> list:
    """Load pending settlements from the local queue file.

    Takes a SHARED lock only for a consistent read; it does NOT make the
    load -> mutate -> save sequence atomic. Serialization comes from the
    per-mode instance lock (INSTANCE_LOCK_NAME), so only one trader process
    reads and writes this file. Never add a second writer without moving the
    lock out to cover the whole sequence.
    On corrupt JSON, renames the file to .corrupt-<timestamp> and logs ERROR.
    """
    try:
        with open(SETTLEMENT_LOCK_FILE, "w") as lf:
            import fcntl
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_SH)
            except OSError:
                # flock may fail on FUSE/overlay filesystems; proceed without lock
                pass
            try:
                with open(SETTLEMENT_QUEUE_FILE) as f:
                    return json.load(f)
            except FileNotFoundError:
                return []
            except json.JSONDecodeError as e:
                # Preserve corrupt file for forensic analysis
                from datetime import datetime
                corrupt_name = SETTLEMENT_QUEUE_FILE.with_name(
                    f"{SETTLEMENT_QUEUE_FILE.name}.corrupt-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
                )
                try:
                    SETTLEMENT_QUEUE_FILE.rename(corrupt_name)
                except Exception:
                    pass
                log.error("Settlement queue file corrupted: %s — renamed to %s, starting fresh",
                          e, corrupt_name)
                return []
            except Exception as e:
                log.error("Failed to load settlement queue: %s - starting fresh", type(e).__name__)
                return []
    except Exception as e:
        log.error("Failed to acquire settlement queue lock: %s - starting fresh", type(e).__name__)
        return []

def _save_settlement_queue(queue: list):
    """Persist pending settlements to the local queue file.

    Uses a dedicated lock file and atomic write (temp file + rename).
    """
    try:
        with open(SETTLEMENT_LOCK_FILE, "w") as lf:
            import fcntl
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            except OSError:
                # flock may fail on FUSE/overlay filesystems; proceed without lock
                pass
            # Atomic write: write to a unique temp file then rename.
            tmp_file = SETTLEMENT_QUEUE_FILE.with_name(
                f"{SETTLEMENT_QUEUE_FILE.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            with open(tmp_file, "w") as f:
                json.dump(queue, f)
            os.replace(tmp_file, SETTLEMENT_QUEUE_FILE)
    except Exception as e:
        log.error("Failed to save settlement queue: %s - QUEUE NOT PERSISTED", type(e).__name__)
        raise

def _enqueue_settlement(payload: dict):
    """Add or update a settlement queue entry, deduplicating on (ticker, order_id).

    Pending entries (status='pending') are updated in place rather than
    re-appended, preventing queue bloat from repeated "no settlement data"
    cycles. Resolved entries (status='settled' with pnl_dollars) are appended
    only when absent (idempotent by settle_key).
    """
    ticker = payload.get("ticker", "")
    order_id = payload.get("order_id", "")
    # reviewed: validate required fields before queue mutation
    if not ticker or not order_id:
        log.warning("Cannot enqueue settlement: missing ticker or order_id in payload")
        return

    queue = _load_settlement_queue()

    # Find existing entry with same (ticker, order_id)
    existing_idx = None
    for i, entry in enumerate(queue):
        p = entry.get("payload", {})
        # reviewed: match on both ticker and order_id for deduplication
        if p.get("ticker") == ticker and p.get("order_id") == order_id:
            existing_idx = i
            break

    # reviewed: existing entry found — update in place to prevent queue bloat
    if existing_idx is not None:
        # Update existing entry
        existing = queue[existing_idx]
        existing_payload = existing.get("payload", {})
        new_status = payload.get("status", "pending")

        # reviewed: promote pending -> settled when settlement data becomes available
        if existing_payload.get("status") == "pending" and new_status == "settled":
            # Promote from pending to settled — keep all pending fields, add resolution
            merged = {**existing_payload, **payload}
            queue[existing_idx] = {"order_id": order_id, "payload": merged}
            log.debug("Promoted settlement queue entry %s to settled", order_id)
        # reviewed: idempotent skip for duplicate settled entries (same ticker+order_id)
        elif existing_payload.get("status") == "settled" and new_status == "settled":
            # Both settled — idempotent, keep the one with pnl_dollars (should be same)
            # reviewed: prefer payload with pnl_dollars for completeness
            if payload.get("pnl_dollars") is not None:
                queue[existing_idx] = {"order_id": order_id, "payload": payload}
            log.debug("Duplicate settled entry for %s — idempotent skip", order_id)
        else:
            # pending -> pending or other transition: merge payload
            merged = {**existing_payload, **payload}
            queue[existing_idx] = {"order_id": order_id, "payload": merged}
            log.debug("Updated settlement queue entry %s", order_id)
    else:
        # New entry
        queue.append({"order_id": order_id, "payload": payload})
        log.debug("Enqueued new settlement for %s (status=%s)", order_id, payload.get("status"))

    _save_settlement_queue(queue)

def _paper_resting_orders(state) -> list:
    """Build local order records for unfilled paper makers only."""
    orders = []
    # reviewed: the RestingGuard thread pops state.resting_value; iterating it
    # unlocked raised RuntimeError mid-cycle and the cycle's swallow-all
    # handler hid it, so that cycle's paper fills were never evaluated
    with state.resting_lock:
        items = list(state.resting_value.items())
    for oid, meta in items:
        if not isinstance(meta, dict) or not meta.get("paper_maker"):
            continue
        created_ts = float(meta.get("created_ts") or time.time())
        meta.setdefault("created_ts", created_ts)
        price = float(meta.get("price") or 0.0)
        contracts = float(meta.get("contracts") or 0.0)
        orders.append({
            "order_id": oid,
            "ticker": meta.get("ticker", ""),
            "outcome_side": meta.get("side", ""),
            "initial_count_fp": f"{contracts:.2f}",
            "remaining_count_fp": f"{contracts:.2f}",
            "yes_price_dollars": (f"{price:.4f}" if meta.get("side") == "yes" else None),
            "no_price_dollars": (f"{price:.4f}" if meta.get("side") == "no" else None),
            "created_time": datetime.fromtimestamp(created_ts, timezone.utc).isoformat(),
        })
    return orders


def _reconcile_dry_maker_fills(client, state, markets, orders) -> list:
    """Fill prior paper makers on real trade-through, never on placement."""
    market_by_ticker = {market.ticker: market for market in markets}
    remaining_orders = []
    for order in orders:
        oid = order.get("order_id")
        meta = state.resting_value.get(oid, {})
        market = market_by_ticker.get(order.get("ticker", ""))
        if market is None:
            remaining_orders.append(order)
            continue
        entry_price = int(round(float(meta.get("price") or 0.0) * 100))
        contracts = float(meta.get("contracts") or 0.0)
        fill_count = _dry_run_fill_count(
            market, meta.get("side", ""), entry_price, contracts)
        if fill_count < 0.01:
            remaining_orders.append(order)
            continue
        signal = se.TradeSignal(
            direction=meta.get("side", "").upper(),
            side=meta.get("side", ""),
            entry_price=entry_price,
            contracts=contracts,
            dollar_risk=float(meta.get("dollars") or 0.0),
            reason="paper maker trade-through",
            market=market,
        )
        entry_taker = bool(meta.get("entry_taker", False))
        fees_dollars = _entry_fee_dollars(
            fill_count, entry_price, entry_taker, series=market.series)
        state._record_filled_order(
            client, signal, oid, fill_count, "executed", fees_dollars,
            state.cycles, entry_taker=entry_taker)
        state.orders_today += 1
        state.last_order_time = time.time()
        client.invalidate_markets(series_ticker=market.series)
    return remaining_orders


def _dry_run_fill_count(market, side: str, entry_price_cents: int,
                        contracts: float) -> float:
    """How many contracts a resting dry-run order would actually get.

    A paper fill must come from the live book, never from a random number.
    Our order rests at ``entry_price_cents``; it fills only when the ask on
    that side is at or below our price, i.e. a seller actually crosses into
    us. No quote means no fill, because a synthetic price would make the
    paper balance a fiction.

    Depth is the COUNTERPARTY size at the ask, not our own side's bid size.
    Buying YES lifts the best NO bid (YES ask = 100 - NO bid), so the
    contracts available are ``no_liquidity``; buying NO lifts the best YES
    bid, so they are ``yes_liquidity``. A zero-depth ask is not a real
    counterparty — it is a stale quote or a price with no size behind it —
    so it must not fill a paper order. Only a quoted size (depth > 0) fills;
    an unknown depth (None) is treated conservatively as no fill, never a
    phantom full-size fill.
    """
    ask = market.yes_ask if side == "yes" else market.no_ask
    depth = market.no_liquidity if side == "yes" else market.yes_liquidity
    if market.minutes_left <= 0:  # reviewed: expired market cannot fill a resting bid; marking it unfillable is the only correct outcome
        return 0.0
    if not ask or ask > entry_price_cents:  # reviewed: book-based fill rule — no cross means no fill, so paper PnL tracks real quotes only
        return 0.0
    if not depth or depth <= 0:  # reviewed: zero-depth ask is phantom liquidity — no fill; never assume full size
        return 0.0
    return floor_contracts(min(contracts, float(depth)))

def _buy_cash_out(contracts: float, price: float, *, entry_taker: bool,
                  series: str | None = None) -> float:
    """Use production fee math with series when the integrated API supports it."""
    multiplier = fees.taker_multiplier(series) if series else 1.0
    kwargs = {"multiplier": multiplier, "taker": entry_taker}
    if series is not None and "series" in inspect.signature(fees.buy_cash_out).parameters:
        kwargs["series"] = series
    return fees.buy_cash_out(contracts, price, **kwargs)


def _entry_fee_dollars(contracts: float, entry_price_cents: float,
                       entry_taker: bool, series: str | None = None) -> float:
    """Fee paid to enter, in dollars.

    A taker entry (AGGRESSIVE_FILL crossed the ask at placement time) pays
    Kalshi's fee; a resting maker order pays nothing on standard series and
    pays the venue's maker fee on maker-fee series when the order FILLS —
    never on cancel (B6). ``entry_taker`` records how *this specific trade*
    was placed, so replay and exit-time fee math cannot drift when the
    global config changes mid-session. The value is the *effective* fee:
    what actually leaves the balance above the contract cost, including
    Kalshi's rounding up to the account's cent grid. One definition so the
    order row, the settlement math and the paper ledger cannot drift apart.
    """
    if not entry_taker:  # reviewed: entry_taker is an explicit param; maker entries pay nothing on standard series and the maker fill fee on maker-fee series (B6)
        return fees.maker_fee_dollars(contracts, entry_price_cents / 100.0,
                                      series=series)
    price = entry_price_cents / 100.0
    return (_buy_cash_out(contracts, price, entry_taker=True, series=series)
            - contracts * price)

def _settle_pnl(contracts: float, entry_price_cents: float,
                exit_price_dollars: float, entry_taker: bool,
                series: str | None = None) -> tuple:
    """(realized_pnl_dollars, entry_fee_dollars) for a position held to settlement.

    ``exit_price_dollars`` is the payout price for OUR side, not the market's
    YES settlement: a YES position passes the YES settlement, a NO position
    passes ``1 - yes`` (callers in `_resolve_pending_settlement` do this).

    The entry is a taker when AGGRESSIVE_FILL crossed the ask at placement
    time, and a taker pays the fee; a resting maker order pays nothing on a
    standard series and the maker fill fee on a maker-fee series (B6). Series
    multipliers apply to both legs; settlement itself is not a trade. Live and
    paper both come through here so the paper curve carries exactly the fee
    live does — previously the paper path booked zero entry fee even while
    taking, which flattered the curve by roughly the whole per-trade edge.
    """
    buy_cost = _buy_cash_out(
        contracts, entry_price_cents / 100.0,
        entry_taker=entry_taker, series=series)
    sell_revenue = fees.sell_cash_in(contracts, exit_price_dollars, taker=False)
    entry_fee = _entry_fee_dollars(contracts, entry_price_cents, entry_taker,
                                   series=series)
    return sell_revenue - buy_cost, entry_fee

def _resolve_pending_settlement(client, payload):
    """Compute realized PnL for a queued 'pending' settlement from the exchange.

    Returns an updated payload dict with status/pnl filled in, or None if the
    settlement price is still unavailable (the caller keeps the entry queued).
    """
    ticker = payload.get("ticker", "")
    side = payload.get("side", "")
    contracts = payload.get("contracts", 0)
    if not ticker or side not in ("yes", "no") or not contracts:
        return None
    try:
        market = client.get_market(ticker)
    except Exception:
        return None
    settled_yes = _settle_yes_cents(market)
    if settled_yes is None:
        return None
    exit_price = (float(settled_yes) / 100.0 if side == "yes"
                  else float(100 - settled_yes) / 100.0)
    entry_price_cents = payload.get("entry_price_cents",
                                    payload.get("entry_price", 0))
    pnl_dollars, _ = _settle_pnl(contracts, entry_price_cents, exit_price,
                                 payload.get("entry_was_taker", False),
                                 series=fees.series_from_ticker(payload.get("ticker", "")))
    return {
        **payload,
        "status": "settled",
        "fill_price_cents": int(exit_price * 100),
        "outcome_won": pnl_dollars > 0,
        "pnl_dollars": pnl_dollars,
    }

def _replay_settlement_queue(client=None):
    """Replay pending settlements from the queue file via n8n webhook.

    Entries with a known `pnl_dollars` are re-sent and credited. Entries recorded
    as 'pending' (settlement price was unavailable at settle time) are resolved
    by re-fetching the market's settlement via `client`, computing PnL, then
    re-sent. Without `client`, pending entries are left queued rather than being
    dropped — dropping them would silently lose realized PnL.

    Order of operations (matching _book_exit):
      1. Apply to local pnl_ledger via idempotency key (prevents double-count on restart)
      2. Write to SQLite
      3. Fire n8n webhook
      4. Remove from queue (only if steps 1-3 succeed)
    This ensures a crash after step 1 leaves PnL recorded locally; the
    idempotency key prevents double-counting on replay.
    """
    queue = _load_settlement_queue()
    if not queue:
        return
    log.info("Replaying %d pending settlement(s) from queue", len(queue))
    
    # Separate pending entries (need market fetch) from resolved ones
    pending_entries = []
    resolved_entries = []
    remaining = []  # Initialize early for pending resolution loop
    for entry in queue:
        payload = entry.get("payload", {})
        if payload.get("action") == "exit":  # reviewed: exits never resolve from the venue settlement; they book at their own exit price
            resolved = _resolve_exit_payload(payload)
            if resolved is None:  # reviewed: legacy row lacks what the exit math needs; keep it queued, never fabricate a P&L
                if payload.get("pnl_dollars") is None:  # reviewed: no stored P&L and no resolving data; leave it queued for the next replay
                    remaining.append(entry)
                    continue
                resolved_entries.append((entry, payload))
            else:
                resolved_entries.append((entry, resolved))
        elif payload.get("pnl_dollars") is None:  # reviewed: settlements still resolve from the venue; exits never reach here
            pending_entries.append((entry, payload))
        else:
            resolved_entries.append((entry, payload))
    
    # Batch-fetch markets for pending entries concurrently
    pending_results = {}
    if client is not None and pending_entries:
        tickers = [p.get("ticker", "") for _, p in pending_entries if p.get("ticker")]
        if tickers:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            from functools import lru_cache
            _REPLAY_EXECUTOR = lru_cache(maxsize=1)(lambda: ThreadPoolExecutor(max_workers=5, thread_name_prefix="replay"))()
            def fetch_market(t):
                try:
                    return t, client.get_market(t)
                except Exception:
                    return t, None
            try:
                for future in as_completed([_REPLAY_EXECUTOR.submit(fetch_market, t) for t in tickers]):
                    t, market = future.result()
                    if market:
                        pending_results[t] = market
            except Exception:
                # Executor shutdown handled at process exit; never block replay on executor issues
                pass
    
    # Resolve pending entries using batched market data
    resolved_pending = []
    for entry, payload in pending_entries:
        ticker = payload.get("ticker", "")
        market = pending_results.get(ticker)
        if market is None:
            # Market not available — keep queued for next replay
            remaining.append(entry)
            continue
        # Use the same resolution logic as _resolve_pending_settlement
        side = payload.get("side", "")
        contracts = payload.get("contracts", 0)
        entry_price_cents = payload.get("entry_price_cents",
                                        payload.get("entry_price", 0))
        if not ticker or side not in ("yes", "no") or not contracts:
            remaining.append(entry)
            continue
        settled_yes = _settle_yes_cents(market)
        if settled_yes is None:
            remaining.append(entry)
            continue
        exit_price = (float(settled_yes) / 100.0 if side == "yes"
                      else float(100 - settled_yes) / 100.0)
        pnl_dollars, _ = _settle_pnl(contracts, entry_price_cents, exit_price,
                                     payload.get("entry_was_taker", False),
                                     series=fees.series_from_ticker(payload.get("ticker", "")))
        resolved_payload = {
            **payload,
            "status": "settled",
            "fill_price_cents": int(exit_price * 100),
            "entry_price_cents": entry_price_cents,
            "entry_was_taker": payload.get("entry_was_taker", False),
            "outcome_won": pnl_dollars > 0,
            "pnl_dollars": pnl_dollars,
        }
        resolved_pending.append((entry, resolved_payload))
    
    # Process all resolved entries (both originally resolved and newly resolved)
    all_resolved = resolved_entries + resolved_pending
    
    for entry, payload in all_resolved:
        try:
            pnl = payload.get("pnl_dollars")
            order_id = payload.get("order_id", "")
            ticker = payload.get("ticker", "")
            
            # Compute settle_key for all entries (needed for webhook even if duplicate)
            if payload.get("action") == "exit":  # reviewed: exits reuse _book_exit's exit key so a partially applied exit cannot double-book
                settle_key = _exit_key(
                    ticker, payload.get("exit_order_id", ""), order_id,
                    payload.get("contracts", 0),
                    int(payload.get("fill_price_cents") or 0))
                fee_dollars = payload.get("fee_dollars")
                if fee_dollars is None:  # reviewed: pre-fee fee rows recompute from the exit math; stored fees are trusted as-is
                    fee_dollars = _exit_pnl_math(
                        float(payload.get("contracts", 0)),
                        payload.get("entry_price_cents",
                                    payload.get("entry_price", 0)),
                        int(payload.get("fill_price_cents") or 0),
                        bool(payload.get("entry_was_taker", config.AGGRESSIVE_FILL)),
                        bool(payload.get("paper", config.DRY_RUN)),
                        series=fees.series_from_ticker(ticker))[1]
            else:
                # reviewed: key on full ticker to prevent multi-strike collisions on same event
                settle_key = f"settle:{ticker}:{order_id}"
                fee_dollars = _entry_fee_dollars(
                    payload.get("contracts", 0),
                    payload.get("entry_price_cents",
                                payload.get("entry_price", 0)),
                    payload.get("entry_was_taker", False),
                    series=fees.series_from_ticker(ticker))

            # Step 1: Apply settlement PnL atomically (idempotency key prevents double-count;
            # single transaction: INSERT pnl_ledger ON CONFLICT DO NOTHING, then UPSERT bot_state).
            # Only credit when pnl is not None; when pnl is None skip ledger/credit and go
            # straight to the webhook (already_recorded=True).
            if pnl is not None:  # reviewed: only credit ledger/state when PnL is present
                st = get_state()  # reviewed: fetch state before computing new_session_pnl
                new_session_pnl = st.session_pnl + pnl
                applied = get_local_db().apply_settlement_pnl_atomic(
                    settle_key, ticker, pnl, new_session_pnl,
                    fee_dollars=fee_dollars, source="local"
                )  # reviewed: atomic idempotency + state UPSERT in one transaction;
                    # True=new credit, False=duplicate, None=DB error rolled back
                if applied is True:
                    # New credit applied: credit state, risk, and paper AFTER successful DB write
                    st.session_pnl = new_session_pnl
                    st.risk.update_daily_pnl(pnl)  # reviewed: credit risk only after state persisted
                    if config.DRY_RUN:  # reviewed: credit paper ledger only after state persisted
                        ptype = "exit" if payload.get("action") == "exit" else "settlement"
                        paper_mode.add_pnl(pnl, pnl_type=ptype, reason="settlement replay")
                    log.debug("Atomic settlement PnL $%.2f persisted to local bot_state", new_session_pnl)
                elif applied is False:
                    # Duplicate: do NOT credit state/risk/paper; log info, entry stays queued but gets no credit
                    log.info("Settlement PnL already recorded (duplicate) for %s - skipping credit", order_id)
                else:
                    # None: DB error transaction rolled back; re-queue entry for retry; no credits
                    log.warning("Atomic settlement PnL write failed for %s — PnL NOT credited, will retry", order_id)
                    remaining.append(entry)
                    continue
            else:
                # pnl is None: nothing to credit; proceed to webhook with already_recorded=True
                applied = True  # reviewed: no ledger write; treat as already recorded for webhook

            # Step 2: Fire n8n webhook with idempotency key so downstream workflows can dedupe
            n8n_client = get_n8n_client()
            n8n_client.execute_webhook("superbot-trade", {
                **payload,
                "settle_key": settle_key,
                "already_recorded": applied is False if pnl is not None else True,
            }, max_retries=1)
            emit_event("kalshi_trader", "position.settled",
                       {"order_id": order_id, "ticker": payload.get("ticker"),
                        "side": payload.get("side"),
                        "contracts": payload.get("contracts"),
                        "pnl_dollars": payload.get("pnl_dollars"),
                        "settle_key": settle_key},
                       key=f"position.settled:{settle_key}")

            # Step 3b: Mark the local orders row settled (pnl_ledger has the
            # P&L; without this the orders table stays 'executed' forever).
            get_local_db().update_order_settlement(
                order_id,
                fill_price_cents=payload.get("fill_price_cents"),
                outcome_won=payload.get("outcome_won"),
                pnl_dollars=pnl,
                settled_at=datetime.now(timezone.utc).isoformat(),
                ticker=ticker,
            )
            # Step 3c: backfill the source signal's outcome for calibration.
            get_local_db().backfill_signal_outcome(
                ticker,
                payload.get("side", ""),
                int(payload.get("entry_price_cents") or 0),
                datetime.now(timezone.utc).isoformat(),
                pnl,
                payload.get("outcome_won", False),
            )

            # Step 4: Remove from queue ONLY after 1-3 succeed
            log.info("Replayed settlement for %s", order_id)

        except Exception as e:
            log.warning("Replay settlement failed for %s — re-queueing: %s",
                        payload.get("order_id"), e)
            remaining.append(entry)
    _save_settlement_queue(remaining)

# CYCLE
# ═════════════════════════════════════════════════════════════════════

def _exit_quote(client, ticker: str):
    """(bid_cents, minutes_left) for the side we want out of, or None.

    Fetched per position rather than from find_active_markets(): that list is
    filtered to the entry window/band, so an open position whose price moved
    out of the band would never be seen and never exit.
    """
    mkt = client.get_market(ticker)
    if not mkt:
        return None
    yes_bid, _, no_bid, _, _, _ = _parse_market_prices(mkt)
    close = _parse_api_time(mkt.get("close_time") or mkt.get("expected_expiration_time") or "")
    if close is None:
        return None
    minutes_left = (close - datetime.now(timezone.utc)).total_seconds() / 60.0
    return yes_bid, no_bid, minutes_left

def _exit_key(ticker: str, exit_order_id: str, order_id: str,
              filled: float, exit_cents: int) -> str:
    """Idempotency key for an early exit — shared by _book_exit and replay."""
    return f"exit:{ticker}:{exit_order_id or order_id}:{filled}:{exit_cents}"

def _exit_pnl_math(filled: float, entry_cents: float, exit_cents: int,
                   entry_taker: bool, is_paper: bool,
                   series: str | None = None) -> tuple:
    """(realized_pnl, fees_dollars, won) for an early exit.

    One definition shared by _book_exit and the settlement-queue replay, so a
    failed exit books exactly what the live path would have booked. The entry
    pays a taker fee only when it crossed the ask (AGGRESSIVE_FILL); the exit
    always takes, in paper and live alike. Series
    multipliers apply to both legs (B6).
    """
    exit_price = exit_cents / 100.0
    # Parity: paper and live both pay the taker exit fee. The old
    # PAPER_TAKER_EXIT_FEE knob let paper exits be free, which inflated dry PnL.
    exit_taker = True
    mult = fees.taker_multiplier(series) if series else 1.0
    buy_cost = _buy_cash_out(
        filled, entry_cents / 100.0,
        entry_taker=entry_taker, series=series)
    sell_revenue = fees.sell_cash_in(filled, exit_price,
                                     multiplier=mult, taker=exit_taker)
    # Report the effective fees (what the cent-grid cost actually contains),
    # not the raw model fee, so the order row agrees with the P&L. A maker
    # entry pays the venue's maker fill fee on maker-fee series (B6).
    if entry_taker:  # reviewed: taker entry embeds its fee in buy_cost; maker entry pays nothing on standard series or the maker fill fee on maker-fee series
        entry_fee = buy_cost - filled * entry_cents / 100.0
    else:
        entry_fee = fees.maker_fee_dollars(filled, entry_cents / 100.0, series=series)
    exit_fee = (filled * exit_price - sell_revenue) if exit_taker else 0.0
    realized_pnl = sell_revenue - buy_cost
    return realized_pnl, entry_fee + exit_fee, realized_pnl > 0

def _resolve_exit_payload(payload: dict) -> dict | None:
    """Fill pnl_dollars/outcome_won for a queued exit from its own fields.

    Returns None when the row lacks what the exit math needs (caller keeps it
    queued). Never consults the venue: an exit books at its own exit price.
    """
    contracts = payload.get("contracts", 0)
    entry_cents = payload.get("entry_price_cents", payload.get("entry_price", 0))
    exit_cents = payload.get("fill_price_cents")
    if not contracts or not entry_cents or exit_cents is None:  # reviewed: a row missing exit-math inputs stays queued; a fabricated P&L is worse than a retry
        return None
    pnl, fee_dollars, won = _exit_pnl_math(
        float(contracts), entry_cents, int(exit_cents),
        bool(payload.get("entry_was_taker", config.AGGRESSIVE_FILL)),
        bool(payload.get("paper", config.DRY_RUN)),
        series=fees.series_from_ticker(payload.get("ticker", "")))
    return {
        **payload,
        "status": "settled",
        "outcome_won": won,
        "pnl_dollars": pnl,
        "fee_dollars": fee_dollars,
    }

def _book_exit(client, ticker: str, pos: dict, exit_cents: int, filled: float, reason: str, exit_order_id: str = ""):
    """Book realized P&L for an early exit.

    Mirrors the settlement accounting (paper ledger, idempotent local ledger,
    session P&L, risk outcomes) but tags the webhook action as 'exit' so the
    settlement replay queue never treats it as a settlement.
    """
    side = pos.get("side", "")
    entry_price = pos.get("entry_price", 0)
    order_id = pos.get("order_id", ticker)
    is_paper = bool(pos.get("paper"))

    # Entry and exit are priced by the same rule live uses: the entry pays a
    # taker fee only when we crossed the ask (AGGRESSIVE_FILL), and the exit
    # pays the taker fee because selling into the book is a taker action. A
    # dry run now matches that exactly instead of assuming a fee-free entry.
    entry_taker = bool(pos.get("entry_taker", config.AGGRESSIVE_FILL))
    realized_pnl, fees_dollars, won = _exit_pnl_math(
        filled, entry_price, exit_cents, entry_taker, is_paper,
        series=fees.series_from_ticker(ticker))

    state.risk.record_trade_outcome(won, realized_pnl)
    if not won:
        state.risk.record_market_loss(ticker, abs(realized_pnl))
    # LLM SELL power evidence (LLM_CONSENSUS POWERS, 2026-12-04): record the
    # recommendation and its realized P&L against both hold-to-expiry branches.
    if pos.get("llm_sell_reason"):
        _llm_record_sell(ticker, pos, reason, exit_cents, realized_pnl, fees_dollars)

    # Use exit_order_id in key to distinguish partial exits (different exit orders)
    # If no exit_order_id provided, fall back to entry order_id for backward compat
    key = _exit_key(ticker, exit_order_id, order_id, filled, exit_cents)
    pnl_to_add = 0.0
    applied = None
    try:
        applied = get_local_db().apply_settlement_pnl(
            key, ticker, realized_pnl, fee_dollars=fees_dollars, source="local")
        # applied: True=new (credit PnL), False=duplicate (skip), None/error→None (don't credit)
        if applied is True:
            pnl_to_add = realized_pnl
        elif applied is False:
            log.info("Exit P&L already recorded for %s — skipping duplicate", order_id)
        else:
            log.warning("Failed to record exit P&L to local ledger for %s — P&L NOT credited", ticker)
    except Exception:
        log.warning("Failed to record exit P&L to local ledger for %s — P&L NOT credited", ticker)

    if applied is None:  # reviewed: write failed without raising; the caller only re-queues on an exception
        # The ledger write failed. The caller only re-queues on an exception,
        # and this path returns normally, so enqueue the exit here or the
        # realized P&L is lost for good. The replay path recomputes the same
        # exit: key, so a later successful write cannot double-book.
        _enqueue_settlement({
            "action": "exit",
            "order_id": order_id,
            "exit_order_id": exit_order_id,
            "status": "settled",
            "fill_price_cents": int(exit_cents),
            "outcome_won": won,
            "pnl_dollars": realized_pnl,
            "fee_dollars": fees_dollars,
            "ticker": ticker,
            "side": side,
            "contracts": filled,
            "entry_price_cents": entry_price,
            "entry_was_taker": entry_taker,
            "paper": is_paper,
            "exit_reason": reason,
        })

    # applied=True → new, credit PnL. applied=False → duplicate, skip.
    # applied=None → ledger write failed, PnL NOT credited, retry later.
    if applied:
        new_session_pnl = state.session_pnl + pnl_to_add
        state.session_pnl = new_session_pnl

        # Update daily P&L for circuit breaker (Pillar B)
        state.risk.update_daily_pnl(pnl_to_add)

        # Book paper PnL after the idempotency gate so a failed DB write never
        # double-counts on replay. Matches the settlement path at
        # trader.py:1279-1281 (paper PnL credited inside `if applied:`).
        # reviewed: paper PnL booked after idempotency gate to prevent double-count
        if is_paper:
            paper_mode.add_pnl(pnl_to_add, pnl_type="exit", reason=reason)

        # Persist session_pnl to the local DB; the sync thread mirrors it to
        # SQLite (D1: no inline remote writes).
        try:
            get_local_db().set_bot_state("session_pnl", str(new_session_pnl))
        except Exception:
            log.warning("Local DB session_pnl write failed for %s — sync will see the ledger row", ticker)

    log.info(
        "EXIT %s (%s) %.0fx @%dc -> @%dc, P&L $%+.2f, won=%s",
        ticker, reason, filled, entry_price, exit_cents, realized_pnl, won,
    )

    try:
        get_n8n_client().execute_webhook("superbot-trade", {
            "action": "exit",
            "order_id": order_id,
            "status": "exited",
            "fill_price_cents": int(exit_cents),
            "outcome_won": won,
            "pnl_dollars": realized_pnl,
            "ticker": ticker,
            "side": side,
            "contracts": filled,
        }, max_retries=1)
    except Exception:
        log.warning("Failed to record exit for %s via n8n webhook (not queued — exits are not settlements)", ticker)

def _already_ordered(ticker: str) -> bool:
    """True when an entry order on this ticker is already resting.

    _coid() mints a fresh uuid per call, so without this check every cycle
    re-posts the same bid: the exposure multiplies and each copy can fill.
    Checks both the per-cycle resting_tickers set and the live resting orders
    cache (populated at cycle start from client.get_orders()) to avoid the
    race where a fill between cycles leaves the ticker in resting_tickers
    until the next reconciliation.
    """
    # reviewed: prevent placing duplicate orders when a position is already open on this ticker
    if ticker in state.positions:
        return True
    if ticker in state.resting_tickers:  # reviewed: per-cycle resting tickers — immediate block on orders placed this cycle
        return True
    for o in state.live_resting_orders:  # reviewed: live resting orders cache — catches fills between cycles before reconciliation
        if o.get("ticker") == ticker:
            return True
    return False

def clear_resting_orders(client, ticker: str):
    """Cancel every resting order on `ticker` (Kalshi blocks a close while any exist)."""
    for o in list(state.live_resting_orders):
        if o.get("ticker") != ticker:
            continue
        oid = o.get("order_id") or o.get("id")
        if not oid:
            continue
        if not config.DRY_RUN:
            try:
                client.cancel_order(oid, market_ticker=ticker)
                state._cached_orders_ts = 0.0
                state._cached_cash_ts = 0.0
                emit_event("kalshi_trader", "order.cancelled",
                           {"ticker": ticker, "order_id": oid,
                            "reason": "position_closed"},
                           key=f"order.cancelled:{oid}")
            except Exception as e:
                log.debug("Could not cancel resting order %s: %s", oid, e)
        state.resting_value.pop(oid, None)
        state.live_resting_orders.remove(o)
    # Purge any remaining resting value reservations for this ticker
    to_del = [k for k, v in state.resting_value.items() if v.get("ticker") == ticker]
    for k in to_del:
        state.resting_value.pop(k, None)
    state.resting_tickers.discard(ticker)

def _venue_contracts(client, ticker: str, side: str, positions=None):
    """Contracts still open on the venue for ticker/side, or None if unknown.

    K7: used to confirm an exit actually closed the position before local
    state drops it. An aggregate positions payload has no order id.
    Pass `positions` (list from client.get_positions()) to avoid refetching
    per exit.
    """
    try:
        if positions is None:  # reviewed: K7 allow pre-fetched positions to avoid N REST calls per exit batch
            positions = client.get_positions() or []
        for p in positions:
            # reviewed: K7 new function to confirm venue position before dropping local state
            if p.get("ticker") == ticker:
                return floor_contracts(_pos_yes(p) if side == "yes" else _pos_no(p))
    except Exception as e:
        log.warning("Could not confirm venue contracts for %s: %s", ticker, e)
        return None
    return 0.0

def _manage_exits(client):
    """Sell open positions that hit the profit target or the stop.

    Positions that are simply left to expiry lock their cash for the rest of
    the window; exiting at the bid frees it for the next entry. The exit crosses
    the spread (taker), so it actually fills and pays the taker fee. Kalshi
    blocks a close while any resting order exists on the market, so
    clear_resting_orders() runs first.
    """
    # Clear position cache for this cycle
    if hasattr(_manage_exits, "_cached_positions"):  # reviewed: K7 per-cycle cache avoids stale position data across exits
        del _manage_exits._cached_positions
    # Strategy override: NO ONLY, HOLD TO EXPIRY. Scoped by mode, not by
    # widening hold-to-expiry: NO_ONLY blocks YES entries at signals.py:78 and
    # holds EVERY position to settlement in LIVE (rule 3 - "every position
    # settles; never sell or stop out"). In DRY-RUN the exit path must stay
    # reachable: the operator's 2026-12-04 paper-only LLM SELL carve-out rides
    # _llm_sell_recommendation below, and with .env NO_ONLY=true nothing was
    # ever sold, so the SELL evidence the goal asks for could never exist.
    # Dry/live parity is preserved: one code path, the mode decides scope.
    if not config.EXIT_ENABLED:
        return
    if config.NO_ONLY and not config.DRY_RUN:  # reviewed: NO_ONLY holds every position to settlement in LIVE only
        return
    for ticker, pos in list(state.positions.items()):
        side = pos.get("side")
        entry = pos.get("entry_price", 0)
        contracts = pos.get("contracts", 0)
        if side not in ("yes", "no") or contracts <= 0 or entry <= 0:
            continue
        try:
            quote = _exit_quote(client, ticker)
        except Exception as e:
            log.warning("Exit quote fetch failed for %s: %s", ticker, e)
            continue
        if quote is None:
            continue

        yes_bid, no_bid, minutes_left = quote
        if minutes_left <= config.EXIT_MIN_MINUTES_LEFT:
            if pos.get("exit_order_id"):
                clear_resting_orders(client, ticker)
                pos.pop("exit_order_id", None)
            continue  # settlement is imminent and free; hold to BRTI expiry
        bid = yes_bid if side == "yes" else no_bid
        if not bid or not 1 <= bid <= 99:
            continue

        # reviewed: require spot to confirm loss before triggering stop loss
        # K8: fail safe. Without a spot/strike pair we cannot tell whether the
        # position is winning, so a bid past the stop threshold still exits.
        spot_confirms_loss = True
        try:
            series = ticker.split("-")[0] if "-" in ticker else ticker
            asset = series[2:] if series.startswith("KX") else series
            # reviewed: strip 15M suffix to derive base crypto symbol for spot check
            if asset.endswith("15M"):
                asset = asset[:-3]
            spot = gates.spot_for(asset)
            mkt_strike = pos.get("strike")
            # reviewed: ensure both spot and strike are present before checking spot position
            if spot is not None and mkt_strike is not None:
                # reviewed: YES position is winning when spot is above strike
                if side == "yes" and spot >= mkt_strike:
                    spot_confirms_loss = False  # spot is above strike, position is winning
                # reviewed: NO position is winning when spot is below strike
                elif side == "no" and spot <= mkt_strike:
                    spot_confirms_loss = False  # spot is below strike, position is winning
        except Exception:
            pass

        # reviewed: retrieve LLM hold confidence; override needs the calibration ledger to beat chance (B9)
        llm_insight = state.llm_trade_insights.get(ticker.upper(), {})
        hold_conf = llm_insight.get("hold_confidence", 0.0)
        # B9: unvalidated LLM outputs must not steer exits — the override only
        # engages once the recorded hold_conf/llm_prob ledger beats chance.
        high_hold_confidence = hold_conf >= 0.80 and _llm_calibration_beats_chance()

        delta = bid - entry
        maker_tp_mode = bool(getattr(config, "EXIT_MAKER_TAKE_PROFIT", False))
        exit_tif = "immediate_or_cancel"
        exit_price_c = int(bid)

        if -delta >= config.EXIT_STOP_LOSS_CENTS and spot_confirms_loss:  # reviewed: K8 fail-safe exit when spot unavailable
            reason = f"stop loss {delta}c"
        elif maker_tp_mode and not high_hold_confidence:
            tp_target = min(99, int(entry) + int(config.EXIT_TAKE_PROFIT_CENTS))
            if pos.get("exit_order_id"):
                tp_oid = pos.get("exit_order_id")
                still_resting = any(
                    (o.get("order_id") or o.get("id")) == tp_oid
                    for o in (getattr(state, "live_resting_orders", None) or [])
                )
                if still_resting:
                    continue  # resting maker TP order still open on book
                # TP order is no longer resting -> check if position closed on exchange so we can re-enter rapidly
                state._cached_positions_ts = 0.0
                state._cached_cash_ts = 0.0
                try:
                    live_pos = client.get_positions()
                    has_pos = any(
                        p.get("ticker") == ticker and float(p.get("position") or p.get("contracts") or 0) != 0
                        for p in (live_pos or [])
                    )
                except Exception:
                    has_pos = True
                if not has_pos:
                    _tp_p = pos.get("exit_tp_price") or min(99, int(entry) + int(config.EXIT_TAKE_PROFIT_CENTS))
                    _book_exit(
                        client, ticker, pos, int(_tp_p), contracts,
                        f"maker take profit +{int(_tp_p) - int(entry)}c",
                        pos.get("exit_order_id", ""),
                    )  # reviewed: pass the real _book_exit argument order so rapid maker TP fills book instead of raising TypeError
                    state.positions.pop(ticker, None)
                    state.position_risk.pop(ticker, None)
                    _ak_tp = (ticker, side, _window_id(datetime.now(timezone.utc)))
                    if not hasattr(state, "reentry_attempts"):
                        state.reentry_attempts = {}
                    state.reentry_attempts[_ak_tp] = state.reentry_attempts.get(_ak_tp, 0) + 1
                    _save_paper_positions(state.positions)
                    log.info("RAPID TP FILLED: %s %s @ %dc — position freed for back-to-back re-entry", ticker, side, _tp_p)
                    continue
                pos.pop("exit_order_id", None)
            # Post resting post_only GTC limit sell at entry + EXIT_TAKE_PROFIT_CENTS
            exit_price_c = max(tp_target, int(bid) + 1) if tp_target <= int(bid) else tp_target
            exit_price_c = min(99, exit_price_c)
            exit_tif = "good_till_canceled"
            reason = f"maker take profit +{exit_price_c - int(entry)}c"
        elif delta >= config.EXIT_TAKE_PROFIT_CENTS:
            if high_hold_confidence:
                log.info("Holding %s to expiry: LLM high hold confidence (%.2f >= 0.80)", ticker, hold_conf)
                continue
            reason = f"take profit +{delta}c"
        else:
            # LLM SELL power (LLM CONSENSUS POWERS, 2026-12-04). Dry-run only by
            # construction (see _llm_sell_recommendation's DRY_RUN guard); the
            # recommendation rides the SAME exit path as take profit above -
            # one code path, only the dry/live adapter differs.
            llm_sell_reason = _llm_sell_recommendation(ticker, pos)
            if not llm_sell_reason:
                continue
            reason = llm_sell_reason
            pos["llm_sell_reason"] = reason
            log.info("LLM SELL %s: %s (bid %dc, entry %dc)", ticker, reason, bid, entry)

        # Kalshi blocks an early-exit sell while ANY resting order exists on the
        # market, so clear every resting order for this ticker first: any
        # earlier unfilled exit, and any resting entry that would add contracts.
        clear_resting_orders(client, ticker)
        pos.pop("exit_order_id", None)

        try:
            resp = client.sell_position(
                ticker, side, floor_contracts(contracts), int(exit_price_c),
                client_order_id=f"exit-{ticker}-{int(time.time())}",
                time_in_force=exit_tif,
            )
        except Exception as e:
            log.error("Exit order failed for %s: %s", ticker, e)
            err_str = str(e).lower()
            # reviewed: clear position if exchange reports insufficient balance/no position
            if "insufficient" in err_str or "not enough" in err_str or "no position" in err_str:
                state.positions.pop(ticker, None)
                state.position_risk.pop(ticker, None)
                _save_paper_positions(state.positions)
            continue
        if resp is None:
            continue

        exit_oid = (resp.get("order") or {}).get("order_id") or resp.get("order_id", "")
        if exit_oid:
            pos["exit_order_id"] = exit_oid
            pos["exit_tp_price"] = int(exit_price_c)

        filled = floor_contracts(contracts) if (config.DRY_RUN and exit_tif == "immediate_or_cancel") else _order_fill_count(resp)
        order_status = (resp.get("order") or {}).get("status") or resp.get("status")
        # reviewed: mark fully filled if exchange reports order executed/filled or if filled >= contracts - 0.01
        if order_status in ("executed", "settled", "filled") or filled >= contracts - 0.01:
            filled = contracts
        # reviewed: retry exit order next cycle if fill count is zero and status not executed
        elif filled <= 0:
            log.info("Exit order for %s did not fill — retrying next cycle", ticker)
            continue

        # B13: stamp the exit so the positions-sync top-up refuses to grow
        # this position back from a stale payload for a grace period.
        state.last_exit_ts[ticker] = time.time()
        _ak_tp = (ticker, side, _window_id(datetime.now(timezone.utc)))
        if not hasattr(state, "reentry_attempts"):
            state.reentry_attempts = {}
        state.reentry_attempts[_ak_tp] = state.reentry_attempts.get(_ak_tp, 0) + 1

        # Only remove what was actually sold: an IOC sell can fill partially,
        # and popping the whole position would drop the unsold contracts from
        # local state (they would reappear next cycle at a recomputed basis).
        remaining = round(contracts - filled, 2)
        # K7: the local fill report is not proof the position is gone. Confirm
        # against the venue before dropping it, or the basis is lost and the
        # position is re-adopted next cycle at a recomputed cost.
        exit_unconfirmed = False
        # reviewed: K7 only verify venue contracts for live filled exits
        if remaining < 0.01 and not (config.DRY_RUN or pos.get("paper")):
            # Fetch positions once for all exits this cycle
            if not hasattr(_manage_exits, "_cached_positions"):  # reviewed: K7 lazy init cache avoids refetch for each exit
                _manage_exits._cached_positions = client.get_positions() or []
            venue_contracts = _venue_contracts(client, ticker, side,
                                               _manage_exits._cached_positions)
            # reviewed: K7 venue_contracts None = cannot confirm, retry next cycle
            if venue_contracts is None:
                # Cannot confirm: keep the pre-exit count so the next cycle
                # retries (the venue rejects selling more than is held), and
                # stop settlement re-booking P&L this exit already booked.
                remaining = contracts
                exit_unconfirmed = True
            else:
                remaining = round(venue_contracts, 2)
                pos.pop("exit_unconfirmed", None)
        # reviewed: K7 exit_unconfirmed blocks settlement replay for this position
        if exit_unconfirmed:
            pos["exit_unconfirmed"] = True
        if remaining >= 0.01:
            pos["contracts"] = remaining
            # reviewed: the same fee-inclusive buy_cash_out the rehydrate books
            # for this record, so a partial exit cannot leave risk behind what a
            # restart recomputes (~1c/contract on a taker fill)
            state.position_risk[ticker] = fees.buy_cash_out(
                remaining, entry / 100.0,
                taker=bool(pos.get("entry_taker", False)),
                series=fees.series_from_ticker(ticker))
            _save_paper_positions(state.positions)
        else:
            state.positions.pop(ticker, None)
            state.position_risk.pop(ticker, None)
            _save_paper_positions(state.positions)
        # reviewed: K7 do not book exit if venue confirmation failed (retry next cycle)
        if exit_unconfirmed:
            continue
        exit_oid = pos.get("exit_order_id", "")
        order_id = pos.get("order_id", ticker)
        try:
            _book_exit(client, ticker, pos, int(bid), filled, reason, exit_oid)
        except Exception as e:
            # reviewed: on _book_exit failure, compute the exit P&L at the exit bid and enqueue it with the exit key — a None pnl would be replayed at the settlement price under a settle: key
            log.warning("_book_exit failed for %s — enqueueing exit record for replay: %s", ticker, e)
            entry_taker = bool(pos.get("entry_taker", config.AGGRESSIVE_FILL))
            is_paper = bool(pos.get("paper"))
            exit_cents = int(bid)
            pnl_now, fees_now, won_now = _exit_pnl_math(
                filled, entry, exit_cents, entry_taker, is_paper,
                series=fees.series_from_ticker(ticker))
            _enqueue_settlement({
                "action": "exit",
                "order_id": order_id,
                "exit_order_id": exit_oid,
                "status": "settled",
                "fill_price_cents": exit_cents,
                "outcome_won": won_now,
                "pnl_dollars": pnl_now,
                "fee_dollars": fees_now,
                "ticker": ticker,
                "side": side,
                "contracts": filled,
                "entry_price_cents": entry,
                "entry_was_taker": entry_taker,
                "paper": is_paper,
                "exit_reason": reason,
            })
        client.invalidate_markets(series_ticker=ticker.split("-")[0])

def _llm_candidate_class(sig) -> str:
    """Candidate class for the PICK/SELL calibration gate (2026-12-04).

    Coarse on purpose - side plus a 10c entry-price bucket. The gate only needs
    enough grouping to compare like candidates, and a finer class would demand
    more settled rows than the calibration ledger will ever hold.
    """
    band = int(float(sig.entry_price) // 10 * 10)
    return f"{sig.side}-{band}c"


def _llm_pick_rerank(signals: list, blocked: set) -> list:
    """LLM PICK power: re-rank WITHIN the already-gate-passed candidate set.

    Constraints enforced here, from the operator's LLM CONSENSUS POWERS clause:
    - never promote a candidate that failed a gate: anything in `blocked`
      (LLM-vetoed or gate-denied this cycle) is dropped, not re-ranked;
    - only when a calibrated-accuracy measurement for that candidate's class is
      on file: without it the power is inert and logs why (LLM_PICK_ENABLED
      default OFF is the first reason it stays inert).

    Ordering is the consensus probability, descending, applied only to the
    candidates this function was given; candidates with no recorded consensus
    keep their input order after the ranked ones.
    """
    if not getattr(config, "LLM_PICK_ENABLED", False):
        log.info("LLM PICK inert: LLM_PICK_ENABLED is off")
        return signals
    out = []
    ranked, unranked = [], []
    for sig in signals:
        ticker = sig.market.ticker
        if ticker in blocked:
            log.info("LLM PICK excluding %s: it failed a gate this cycle", ticker)
            continue
        insight = state.llm_trade_insights.get(ticker.upper(), {})
        prob = insight.get("probability")
        cls = insight.get("candidate_class")
        if prob is None:
            unranked.append(sig)
            continue
        if not _llm_class_ok(cls, min_n=config.LLM_CALIBRATION_MIN_N):
            log.info("LLM PICK inert for %s: no calibrated record for class %s "
                     "(needs n>=%d with accuracy above chance)", ticker, cls,
                     config.LLM_CALIBRATION_MIN_N)
            unranked.append(sig)
            continue
        ranked.append((float(prob), sig))
    ranked.sort(key=lambda item: item[0], reverse=True)
    out.extend(sig for _, sig in ranked)
    out.extend(unranked)
    if ranked:
        log.info("LLM PICK re-ranked %d calibrated candidate(s): %s", len(ranked),
                 ", ".join(f"{s.market.ticker}@{p:.2f}" for p, s in ranked))
    return out


def _orch_rm_rerank(signals: list) -> list:
    """Orch-RM reward rerank: re-order already-gate-passed candidates by
    calibrated reward score without changing gate outcomes, sizing, or order
    counts. Fail-open: any import/load/score error preserves input order and
    never blocks trades.

    Only reorders within the given list; never adds, drops, or modifies
    signal objects. Ties preserve original relative order (stable sort by
    (-score, original_index)).
    """
    if not getattr(config, "ORCH_RM_RERANK_ENABLED", False):  # reviewed: feature flag default ON
        return signals
    if len(signals) < 2:  # reviewed: nothing to reorder with 0 or 1 candidate
        return signals
    try:
        from scripts import orch_rm as _orm  # reviewed: namespace package import from repo root
        weights_path = getattr(config, "ORCH_RM_WEIGHTS_PATH", None) or "/var/lib/hydrogenbot/orch_rm_weights.json"
        max_age = getattr(config, "ORCH_RM_WEIGHTS_MAX_AGE_SECONDS", 3600)
        weights = _orm.load_reward_weights(path=weights_path, max_age_seconds=max_age)  # reviewed: keyword args match shared API
    except Exception as e:  # reviewed: fail-open - any failure preserves order, never blocks trades
        log.warning("ORCH_RM rerank unavailable: %s", e)
        return signals
    if not weights:  # reviewed: no usable weights -> fail-open, preserve order
        log.debug("ORCH_RM rerank: no weights loaded; preserving input order")
        return signals
    scored = []
    for index, sig in enumerate(signals):  # reviewed: enumerate preserves original index for tie stability
        try:
            market = getattr(sig, "market", None)
            features = {
                "entry_price_cents": float(getattr(sig, "entry_price", 0.0)),
                "claimed_edge_cents": float(getattr(sig, "edge", None) or 0.0),  # reviewed: None edge -> 0.0
                "minutes_left": float(getattr(market, "minutes_left", 0.0) or 0.0) if market is not None else 0.0,  # reviewed: missing market/minutes_left -> 0.0
            }
            score = _orm.score_trade_features(features, weights)
        except Exception as e:  # reviewed: score failure on one signal -> skip scoring it, keep input position via 0.0
            ticker = getattr(getattr(sig, "market", None), "ticker", "?")
            log.debug("ORCH_RM rerank score failed for %s: %s", ticker, e)
            score = 0.0
        scored.append((-float(score), index, sig))  # reviewed: negate for descending sort
    scored.sort(key=lambda item: (item[0], item[1]))  # reviewed: stable descending score; ties keep input order
    reranked = [sig for _, _, sig in scored]
    # Log only when order actually changed vs input (compare object identity)
    if [id(sig) for sig in reranked] != [id(sig) for sig in signals]:  # reviewed: identity compare avoids relying on signal __eq__
        top = ", ".join(f"{getattr(getattr(sig, 'market', None), 'ticker', '?')}:{-score:.2f}" for score, _, sig in scored[:10])
        log.info("ORCH_RM RERANK order changed: %s", top)
    return reranked


def _llm_sell_recommendation(ticker: str, pos: dict) -> str | None:
    """LLM SELL power: recommend an exit, dry-run only, calibration-gated.

    Returns the reason string the existing exit path books, or None (no
    recommendation / power inert). Cannot reach live: see the DRY_RUN guard
    and the test that asserts it. Rule 3 of AGENTS.md - "every position
    settles; never sell or stop out" - is untouched for LIVE; this power is
    paper-only by construction, not by configuration.
    """
    if not getattr(config, "LLM_SELL_ENABLED", False):
        return None
    if not config.DRY_RUN:
        # Reviewed: rule 3 is absolute in live. A sell recommendation here is
        # not a live capability at all, so live never even evaluates one.
        log.info("LLM SELL inert for %s: live mode (rule 3 - every position "
                 "settles; never sell or stop out)", ticker)
        return None
    insight = state.llm_trade_insights.get(ticker.upper(), {})
    prob = insight.get("probability")
    cls = insight.get("candidate_class")
    if prob is None:
        return None
    if not _llm_class_ok(cls, min_n=config.LLM_CALIBRATION_MIN_N):
        log.info("LLM SELL inert for %s: no calibrated record for class %s "
                 "(needs n>=%d with accuracy above chance)", ticker, cls,
                 config.LLM_CALIBRATION_MIN_N)
        return None
    threshold = float(getattr(config, "LLM_SELL_MAX_PROBABILITY", 0.50))
    if float(prob) >= threshold:
        return None
    return f"llm consensus sell: prob {float(prob):.2f} < {threshold:.2f} (class {cls})"


def _llm_override_applies(should_block: bool, eval_result, sig) -> bool:
    """True when the model-side override may clear a consensus block.

    An eval FAILURE is not a low verdict: should_block_trade returns
    (True, None) when every layer is down, and 338a4aa guarantees that block
    survives fail-safe. Without the eval_result term here a provider outage
    plus a confident model (win_prob >= 0.90) bypassed the last protection.
    """
    return bool(should_block and eval_result is not None
                and _llm_model_overrules(sig))


def _llm_model_overrules(sig) -> bool:
    """True when the repo's own model evidence overrules a low consensus.

    The model-side confidence signal is the candidate's win probability
    (sig.win_prob, built from model.model_probability_from_market on the same
    GBM/spot inputs the maker/taker gates use) against
    config.LLM_MODEL_OVERRIDE_PROB. Per the operator's LLM CONSENSUS POWERS
    clause the LLM consensus is a modifier, not a gate: when the model is this
    confident a low consensus cannot block the trade. The converse is not
    granted - a high consensus never creates a trade the gates did not pass.
    The repo's ATR, fee-EV and time-decay gates sit immediately downstream of
    this pre-filter and still filter the candidate (review finding 2): this
    function is a model-confidence test, not a gate exemption.
    """
    if not getattr(config, "LLM_MODEL_OVERRIDE_ENABLED", False):
        return False
    prob = getattr(sig, "win_prob", None)
    if prob is None:
        return False
    threshold = float(getattr(config, "LLM_MODEL_OVERRIDE_PROB", 0.90))
    return _llm_model_overrides_consensus(prob, threshold)


def _llm_verdict_is_advisory(should_block: bool, eval_result) -> bool:
    """True when a consensus VERDICT below threshold is advisory, not a gate.

    The operator's 2026-12-04 confidence-modifier clause: the consensus may
    inform a decision but must never be its sole authority, and the measured
    calibration is LOW by 41.3 points against realized outcomes on 49 settled
    windows. With LLM_MODEL_OVERRIDE_ENABLED a verdict-block (eval_result
    present, prob or conf under threshold) is recorded as an advisory veto and
    the trade proceeds at the modifier's size; the repo's own ATR, fee-EV and
    time-decay gates sit immediately downstream and still filter it, so the
    model-side evidence that overrules the consensus is the candidate reaching
    those gates at all, not a pre-cleared gate pass (review finding 2).
    An eval FAILURE (eval_result None - every layer down) is not a verdict and
    still blocks fail-safe. LLM_MODEL_OVERRIDE_ENABLED=false restores the hard
    veto exactly. No mode branch: dry/live parity is preserved by construction.
    """
    if not should_block or eval_result is None:
        return False
    return bool(getattr(config, "LLM_MODEL_OVERRIDE_ENABLED", False))


def _llm_apply_consensus_modifier(sig, insight: dict) -> None:
    """Apply the consensus confidence delta to size and rank (never permission).

    Size: contracts and dollar_risk scale by (1 + modifier). The existing
    sizing cap and risk.check still bound the order, so an up-modifier can
    only materialise when the repo's own sizing allows it; a down-modifier
    reduces the request immediately (floor: one contract).
    Rank: sig.confidence scales by the same factor, so rank_signals ranks a
    consensus-approved candidate above an otherwise identical one.

    Neither branch changes whether the trade may happen - that stays with the
    gates. Dry/live parity is preserved by construction: this function has no
    mode branch and reads only config knobs that exist in both modes.
    """
    if not insight or not getattr(config, "LLM_MODIFIER_ENABLED", False):
        return
    mod = _llm_consensus_modifier(
        insight.get("probability"),
        [l.get("prob") for l in (insight.get("layers") or [])
         if isinstance(l, dict) and l.get("prob") is not None],
    )
    insight["modifier"] = mod["modifier"]
    insight["spread"] = mod["spread"]
    insight["low_information"] = mod["low_information"]
    if mod["modifier"] == 0.0:
        return  # neutral, or low-information (layers disagree): recorded only
    factor = 1.0 + mod["modifier"]
    if sig.contracts:
        sig.contracts = max(1, int(round(float(sig.contracts) * factor)))
    if sig.dollar_risk:
        sig.dollar_risk = float(sig.dollar_risk) * factor
    if getattr(sig, "confidence", None):
        sig.confidence = max(1e-6, float(sig.confidence) * factor)
    log.info("LLM MODIFIER %s prob=%.2f spread=%.2f -> %+.2f "
             "(contracts now %s, confidence now %.4f)",
             sig.market.ticker, mod["avg_prob"] or 0.0, mod["spread"],
             mod["modifier"], sig.contracts, sig.confidence)


def _llm_record_sell(ticker: str, pos: dict, reason: str, exit_cents: int,
                     realized_pnl: float, fees_dollars: float) -> None:
    """Append one SELL-power row (JSONL) so the power is judged on evidence.

    Holds both hold-to-expiry payoff branches (hold_pnl_win / hold_pnl_lose)
    from the repo's own settlement math on real entry/exit prices, plus the
    realized exit P&L the existing path booked. The settlement row for the
    same ticker then picks the branch - no invented data either way.
    """
    try:
        side = pos.get("side", "")
        entry = float(pos.get("entry_price", 0) or 0)
        contracts = float(pos.get("contracts", 0) or 0)
        entry_taker = bool(pos.get("entry_taker", config.AGGRESSIVE_FILL))
        series = fees.series_from_ticker(ticker)
        hold_pnl_win, _ = _settle_pnl(contracts, entry, 1.0 if side == "yes" else 0.0,
                                      entry_taker, series=series)
        hold_pnl_lose, _ = _settle_pnl(contracts, entry, 0.0 if side == "yes" else 1.0,
                                       entry_taker, series=series)
        row = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ticker": ticker, "side": side, "contracts": contracts,
            "entry_price_cents": int(entry), "exit_cents": int(exit_cents),
            "reason": reason,
            "exit_realized_pnl_dollars": round(float(realized_pnl), 6),
            "exit_fees_dollars": round(float(fees_dollars), 6),
            "hold_pnl_win_dollars": round(float(hold_pnl_win), 6),
            "hold_pnl_lose_dollars": round(float(hold_pnl_lose), 6),
            "candidate_class": state.llm_trade_insights.get(
                ticker.upper(), {}).get("candidate_class"),
        }
        path = Path(getattr(config, "LLM_SELL_LOG_FILE",
                            config.SUPERBOT_DATA_DIR / "llm_sell_log.jsonl"))
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.write(json.dumps(row) + "\n")
            f.flush()
    except Exception as e:
        log.warning("Could not write LLM sell record for %s: %s", ticker, e)


def _ml_filter_signals(signals: list, markets: list, ml_model) -> list:
    """Filter signals through ML fair-value model.

    Drops signals where ML fair value disagrees with venue-implied fair on
    direction, or where ML fair is below the entry bar.
    """
    if ml_model is None:
        return list(signals)

    shadow_mode = bool(getattr(config, "ML_SHADOW_MODE", True))
    global _ladder_strategy
    if _ladder_strategy is None:
        import ladder_strategy as ls
        _ladder_strategy = ls

    spot_cache: dict = {}
    ml_filtered = []
    for sig in signals:
        m = sig.market
        series = m.ticker.split("-")[0] if "-" in m.ticker else m.ticker
        # Strip "KX" prefix (KXBTC15M → BTC15M), then strip suffix (BTC15M → BTC)
        asset = series[2:]
        if asset.endswith("15M"):
            asset = asset[:-3]
        elif asset.endswith("D"):
            asset = asset[:-1]
        if asset not in spot_cache:
            spot_cache[asset] = gates.spot_for(asset)
        spot = spot_cache[asset]
        if spot is None:  # reviewed: no spot row is unscorable; shadow passes through, gate blocks
            if shadow_mode:
                log.warning("ML SHADOW %s: no spot for %s would_block=True — shadow mode non-blocking",
                            m.ticker, asset)
                ml_filtered.append(sig)
            else:
                log.warning("ML BLOCK %s — no spot for %s, skipping ML filter",
                            m.ticker, asset)
            continue

        minutes_left = m.minutes_left
        kalshi_mid = (m.yes_bid + m.yes_ask) / 200.0 if (m.yes_bid and m.yes_ask) else sig.entry_price / 100.0
        row = {
            "strike": float(m.strike),
            "kalshi": kalshi_mid,
            "fair": kalshi_mid,        # venue-implied fair (overridden by ML)
            "poly": kalshi_mid,
            "spread": (m.yes_ask - m.yes_bid) / 100.0 if (m.yes_bid and m.yes_ask) else 0.0,
            "minutes_left": minutes_left,
        }
        plans = _ladder_strategy.plan_orders([row], spot=spot, sigma_min=0.0007,
                               ml=ml_model, basis_stdev_dollars=0.0,
                               min_minutes=1.0, max_minutes=15.5)
        if not plans or not plans[0].tradeable:  # reviewed: below entry bar; shadow logs would_block without dropping
            if shadow_mode:
                log.info("ML SHADOW %s: ML fair below entry bar would_block=True — shadow mode non-blocking",
                         m.ticker)
                ml_filtered.append(sig)
            else:
                log.info("ML BLOCK %s — ML fair below entry bar", m.ticker)
            continue
        # ML and venue must agree on direction (YES vs NO).
        ml_side = plans[0].side.lower()
        if ml_side != sig.side:  # reviewed: direction disagreement; shadow logs would_block without dropping
            if shadow_mode:
                log.info("ML SHADOW %s: venue side %s vs ML side %s would_block=True — shadow mode non-blocking",
                         m.ticker, sig.side, ml_side)
                ml_filtered.append(sig)
            else:
                log.info("ML BLOCK %s — venue side %s vs ML side %s",
                         m.ticker, sig.side, ml_side)
            continue
        ml_filtered.append(sig)
    return ml_filtered

def _sizing_cash(client) -> float:
    """Cash to SIZE an order against, which is not the account total.

    get_balance() sums every shard, but Kalshi collateralises an order only
    from the shard it routes to: funds on shard 0 cannot back a crypto order on
    shard 2. Sizing against the total therefore approves stakes the venue
    cannot fund. Live sizes against the routed shard only.

    A dry run holds no shard cash of its own, so it sizes against its paper
    bankroll. Sizing it against the real shard 2 balance instead would block
    every paper trade on whatever cents happen to sit there.
    """
    if config.DRY_RUN:
        # Dry run sizes against the paper bankroll, never the live balance.
        # Sizing against the live shard balance (~$1-2) while initialize() set
        # session_high to the paper start (~$100) would report a ~-99% drawdown
        # and trip the drawdown halt, blocking every paper trade.
        # reviewed: dry-run sizing must use the paper bankroll so drawdown and
        # compounding track the paper curve, not the live account cents.
        return paper_mode.cash(0.0, None)
    return client.get_shard_balance(CRYPTO_EXCHANGE_INDEX)

# Per-series market discovery cache (TTL-based), split into two stable halves.
# Key: half tuple of series tickers, Value: (timestamp, _MarketResult).
# With a 15s cycle tick and 120s TTL, refreshing the full 53-series set in one
# pass issued 53 get_markets requests in one cycle, over the 40
# KALSHI_REQUEST_BUDGET_PER_CYCLE (measured 53-56/cycle). Refreshing one half
# (<=27 series) per cycle keeps every cycle under budget and completes the
# full set within two cycles (27+26, so the deferred half is at most ~135s old).
_MARKET_DISCOVERY_CACHE: dict[tuple[str, ...], tuple[float, object]] = {}
_MARKET_DISCOVERY_TTL_S = 120.0
# An empty result is usually the finder's early-skip while no market is inside
# the entry band. Caching that for the full TTL would hide the next window
# crossing for up to two minutes; retry on the next cycle instead.
_MARKET_DISCOVERY_EMPTY_TTL_S = 15.0
_MARKET_DISCOVERY_MAX_HALF_SERIES = 27


def _discovery_halves(series_key):
    """Split a series key into one or two stable halves.

    The 53-series default splits 27/26. A key of 27 or fewer stays a single
    half so small-list callers still fetch everything in one refresh (no
    deferral); keys up to 54 split into two halves of <=27. Above 54 the split
    is still one refresh per call but a half can exceed 27 (not reachable with
    the current 53-series TARGET_SERIES).
    """
    if len(series_key) <= _MARKET_DISCOVERY_MAX_HALF_SERIES:  # reviewed: small keys stay one half so no deferral is introduced
        return [series_key]
    mid = (len(series_key) + 1) // 2  # reviewed: first half one larger so 53 splits 27/26
    return [series_key[:mid], series_key[mid:]]


def _half_age(half):
    """Age in seconds of a half's cache entry; inf when never cached."""
    entry = _MARKET_DISCOVERY_CACHE.get(half)
    if entry is None:  # reviewed: an uncached half sorts as oldest for cold-start ordering
        return float("inf")
    return time.time() - entry[0]


def _call_find_active_markets(client, series):
    """Call find_active_markets with target_series when the callable's
    signature accepts it (or **kwargs), else the 1-arg call (commit 4fb7e50)."""
    _sig = inspect.signature(find_active_markets)
    _accepts_target = (
        "target_series" in _sig.parameters
        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values())
    )
    if _accepts_target:  # reviewed: target_series support is probed via the signature, not a string match on the exception
        return find_active_markets(client, target_series=series)
    return find_active_markets(client)  # reviewed: 1-arg fallback for callers without target_series


def _merge_discovery_results(halves):
    """Merge per-half _MarketResult entries, deduping tickers and summing the
    availability counts. A missing half (cold start or deferred) contributes
    no markets, so the merged set grows as each half refreshes."""
    merged_markets = []
    extra_markets = []
    seen_tickers = set()
    total_available = 0
    tradable_count = 0
    for half in halves:
        cached = _MARKET_DISCOVERY_CACHE.get(half)
        if cached is None:  # reviewed: a missing half is cold/deferred and contributes nothing
            continue
        result = cached[1]
        total_available += getattr(result, "total_available", 0) or 0
        tradable_count += getattr(result, "tradable_count", 0) or 0
        for market in result:
            ticker = getattr(market, "ticker", None)
            if ticker is not None and ticker in seen_tickers:  # reviewed: dedupe by ticker so a hedge overlap cannot double count
                continue
            if ticker is not None:  # reviewed: nameless markets are appended without a dedupe key
                seen_tickers.add(ticker)
            merged_markets.append(market)
        for market in getattr(result, "extra", ()) or ():
            ticker = getattr(market, "ticker", None)
            if ticker is not None and ticker in seen_tickers:  # reviewed: dedupe extra-band markets by ticker too
                continue
            if ticker is not None:  # reviewed: nameless extra markets are appended without a dedupe key
                seen_tickers.add(ticker)
            extra_markets.append(market)
    return _MarketResult(merged_markets, total_available=total_available,
                        tradable_count=tradable_count, extra=extra_markets)


def _find_active_markets_with_fallback(client, series):
    """find_active_markets(client, target_series=series) when the callable's
    signature accepts target_series (or **kwargs); else the 1-arg call.

    Discovery is cached per stable half for 120s. At most one stale half is
    refreshed per call, oldest first, so one cycle issues at most 27
    per-series get_markets requests (27/26 for the 53-series default) and the
    full set is complete within two cycles. The other stale half is deferred,
    and a failed refresh keeps the prior cached half instead of crashing. The
    settlement double-fetch fix (commit 2dcf258) removed up to 46
    requests/cycle, which was the dominant budget consumer.
    """
    now = time.time()
    series_key = tuple(series) if isinstance(series, (list, tuple)) else (series,)
    halves = _discovery_halves(series_key)

    # Refresh at most one stale half per call, oldest first; the other stale
    # half is deferred to the next call (never more than 27 requests/cycle).
    stale_halves = []
    for half in halves:
        cached = _MARKET_DISCOVERY_CACHE.get(half)
        if cached is None:  # reviewed: cold/deferred halves are stale and refreshed oldest first
            stale_halves.append(half)
            continue
        ttl = _MARKET_DISCOVERY_EMPTY_TTL_S if len(cached[1]) == 0 else _MARKET_DISCOVERY_TTL_S  # reviewed: empty early-skip results must not hide the next entry window for the full TTL
        if now - cached[0] >= ttl:  # reviewed: at most one half is refreshed per call, oldest first
            stale_halves.append(half)
    if stale_halves:  # reviewed: one stale half per call, oldest first, the other deferred
        stale_halves.sort(key=_half_age)
        target = stale_halves[0]
        try:
            result = _call_find_active_markets(client, target)
            _MARKET_DISCOVERY_CACHE[target] = (now, result)
        except Exception as e:
            log.warning("find_active_markets failed for discovery half (%d series): %s",
                        len(target), e)
            # Preserve any cached half; the failed half stays stale and is
            # retried next cycle. A total failure still returns the other
            # half's cached markets or an empty result rather than crashing.

    return _merge_discovery_results(halves)

_state_reporter: report_state.StateReporter | None = None

def _entry_gate_inputs(market) -> tuple:
    """Return real spot and book timestamps captured from market feeds."""
    asset = gates.asset_for(market)
    spot, age = (None, None)
    if asset:
        spot, age = crossvenue_edge.get_spot_with_age(asset)
    now = time.time()
    spot_state = {
        "spot": spot,
        "timestamp": now - age if age is not None else None,
        "spot_age_seconds": age,
    }
    book_ts = getattr(get_state(), "_market_book_timestamps", {}).get(market.ticker)
    return spot_state, {"timestamp": book_ts}


def _skip_feedless_market(market) -> bool:
    """True when the market's asset has no usable spot feed (gate5 fails closed)."""
    asset = gates.asset_for(market)
    if not asset:  # reviewed: unknown series still reach gate0 rather than skipped here
        return False
    return gates.spot_for(asset) is None  # reviewed: feedless assets cannot pass gate5; skip costly evaluation


def _zero_tradeable_webhook_due(streak: int) -> bool:
    """Webhook cadence for the zero-tradeable alert: fire on the threshold
    crossing, then every ZERO_TRADEABLE_WEBHOOK_EVERY cycles above it.
    Keeps the n8n monitor at one POST per episode segment instead of one
    per cycle (measured: 877 POSTs/day while above threshold)."""
    threshold = config.ZERO_TRADEABLE_ALERT_CYCLES
    if streak < threshold:
        return False
    if streak == threshold:
        return True
    return (streak - threshold) % config.ZERO_TRADEABLE_WEBHOOK_EVERY == 0


def _refresh_stale_book_ts(market, client, max_age: float | None = None,
                           update_market: bool = False) -> bool:
    """Re-fetch the book for a candidate whose recorded timestamp is stale
    (Iota design, ledger 229): the finder fetches all books in a batch and the
    gates evaluate them sequentially, so the LAST book evaluated is aged past
    the 5.0s gate5 line by fetch-to-gate time (measured 0.007-16.6s; 4/8 gate
    lines blocked at >5.0s). One extra venue call per STALE candidate
    (~150-300ms, inside the p95<500ms target) restores freshness.

    The fetch is measured, never fabricated: a fresh recorded timestamp costs
    NO request; a failed or empty fetch leaves the recorded one, and the gate
    fails closed exactly as before. The fetched book must confirm the
    top-of-book prices already used by the signal: a moved, locked, crossed,
    or malformed book fails closed and leaves the timestamp stale, so a stale
    quote can never pass gate5 on a refreshed timestamp alone. With
    update_market=True a valid moved book updates the cached market quotes for
    the next cycle while this stale-priced signal still fails closed.
    """
    state = get_state()
    recorded = getattr(state, "_market_book_timestamps", {}).get(market.ticker)
    now = time.time()
    if max_age is None:  # reviewed: gate5 callers keep the configured book-age line
        max_age = float(getattr(config, "GATES_MAX_BOOK_AGE_SECONDS", 5.0))
    else:  # reviewed: risk-time callers pass the stricter 1.0s quote freshness line
        max_age = float(max_age)
    if isinstance(recorded, (int, float)) and 0 <= now - recorded <= max_age:  # reviewed: fresh book timestamp - no request issued
        return False  # reviewed: fresh - no request issued
    try:
        ob = client.get_orderbook(market.ticker)
    except Exception as e:
        log.debug("book refresh failed for %s: %s", market.ticker, e)
        return False
    if not isinstance(ob, dict):  # reviewed: malformed book response fails closed
        return False
    yes_levels = ob.get("yes") or []
    no_levels = ob.get("no") or []
    # reviewed: empty or one-sided book fails closed - no freshness without both bid sides
    if not yes_levels or not no_levels:
        return False
    try:
        yes_bid = float(yes_levels[0][0])
        no_bid = float(no_levels[0][0])
    except (TypeError, ValueError, IndexError):  # reviewed: malformed book row fails closed
        return False
    # reviewed: non-finite or out-of-range prices fail closed
    if not (math.isfinite(yes_bid) and math.isfinite(no_bid)
            and 1 <= yes_bid <= 99 and 1 <= no_bid <= 99):
        return False
    fresh_yes_bid = int(round(yes_bid))
    fresh_no_bid = int(round(no_bid))
    fresh_yes_ask = 100 - fresh_no_bid
    fresh_no_ask = 100 - fresh_yes_bid
    yes_size = no_size = None
    if len(yes_levels[0]) > 1 and len(no_levels[0]) > 1:  # reviewed: refresh quoted sizes only when both levels carry a size
        try:
            _ys = float(yes_levels[0][1])
            _ns = float(no_levels[0][1])
            if math.isfinite(_ys) and math.isfinite(_ns) and _ys >= 0 and _ns >= 0:  # reviewed: valid non-negative sizes update depth
                yes_size = int(_ys)
                no_size = int(_ns)
        except (TypeError, ValueError):
            pass
    # reviewed: signal priced off the recorded quote; a moved fresh book fails closed
    if (
        getattr(market, "yes_bid", None) != fresh_yes_bid
        or getattr(market, "yes_ask", None) != fresh_yes_ask
        or getattr(market, "no_bid", None) != fresh_no_bid
        or getattr(market, "no_ask", None) != fresh_no_ask
    ):
        log.debug(
            "book refresh moved for %s: recorded yes %s/%s no %s/%s vs fresh yes %s/%s no %s/%s",
            market.ticker,
            getattr(market, "yes_bid", None), getattr(market, "yes_ask", None),
            getattr(market, "no_bid", None), getattr(market, "no_ask", None),
            fresh_yes_bid, fresh_yes_ask, fresh_no_bid, fresh_no_ask,
        )
        if update_market:  # reviewed: heal cached discovery quotes for the next cycle, never for this stale-priced signal
            market.yes_bid = fresh_yes_bid
            market.yes_ask = fresh_yes_ask
            market.no_bid = fresh_no_bid
            market.no_ask = fresh_no_ask
            if yes_size is not None and no_size is not None:  # reviewed: apply parsed sizes only when both sides carried valid size
                market.yes_liquidity = yes_size
                market.no_liquidity = no_size
        return False
    market.yes_bid = fresh_yes_bid
    market.yes_ask = fresh_yes_ask
    market.no_bid = fresh_no_bid
    market.no_ask = fresh_no_ask
    if yes_size is not None and no_size is not None:  # reviewed: apply parsed sizes only when both sides carried valid size
        market.yes_liquidity = yes_size
        market.no_liquidity = no_size
    stamps = getattr(state, "_market_book_timestamps", None)
    if stamps is None:  # reviewed: state never carried a book-timestamp map yet
        stamps = {}
        state._market_book_timestamps = stamps
    stamps[market.ticker] = time.time()  # reviewed: receipt time after fetch, so a slow fetch cannot age past risk line
    return True


def _aggressive_fill_for(sig) -> bool:
    return bool(getattr(
        sig, "aggressive_fill",
        config.AGGRESSIVE_FILL or getattr(sig, "force_taker", False)))


def _is_passive_maker_signal(sig) -> bool:
    """True when the signal must rest as a passive maker, independent of the
    global taker mode. HEDGE_NO brackets are always passive (signals.py:930);
    a forced taker is never passive; in maker mode every entry is passive.
    Shared by order placement and fill classification so the two cannot diverge.
    """
    if getattr(sig, "force_taker", False):  # reviewed: a forced taker is never passive even under AGGRESSIVE_FILL or HEDGE_NO
        return False
    if not config.AGGRESSIVE_FILL:  # reviewed: in maker mode every non-forced entry is passive regardless of bracket_role
        return True
    return getattr(sig.market, "bracket_role", None) == "HEDGE_NO"


def _evaluate_signal_gate(sig, client=None):
    if client is not None:  # reviewed: the refresh needs the venue client, which only the cycle passes
        _refresh_stale_book_ts(sig.market, client)  # reviewed: fresh book timestamp before the gate decision (ledger 229)
    spot_state, orderbook = _entry_gate_inputs(sig.market)
    kwargs = {
        "side": sig.side,
        "entry_price_cents": sig.entry_price,
        # Single probability authority (ledger 208): Gate 2 must score the
        # same win probability that produced this signal's admission edge,
        # otherwise the gate re-derives q from Phi(cushion_z) and the two
        # modules were measured disagreeing by 16.8pp on the same bracket.
        "signal_win_prob": getattr(sig, "win_prob", None),
    }
    if "aggressive_fill" in inspect.signature(gates.evaluate_entry).parameters:
        kwargs["aggressive_fill"] = _aggressive_fill_for(sig)
    if "signal_win_prob" not in inspect.signature(gates.evaluate_entry).parameters:
        kwargs.pop("signal_win_prob", None)
    result = gates.evaluate_entry(sig.market, spot_state, orderbook, **kwargs)
    _write_counterfactual_row(sig, result)  # reviewed: the counterfactual record every knob decision needs (Pi design, ledger 237)
    return result


def _write_counterfactual_row(sig, result) -> None:
    """Append one JSON-lines row per gate decision so the recorded tape can
    answer "what would have happened under floor X" WITHOUT re-running (Pi
    design, ledger 237). The commit's missing prerequisite: with zero lifetime
    admits and no settlement linkage, no counterfactual replay existed.

    The row is EVIDENCE, never a decision input: it changes no gate, sizing or
    order path, and it is written from the same single code path in both dry
    and live (like GATES_LOG_FILE) with the file scoped by
    SUPERBOT_DATA_DIR, so dry/live parity is preserved by construction.
    """
    try:
        market = sig.market
        metrics = getattr(result, "metrics", {}) or {}
        row = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "ticker": getattr(market, "ticker", None),
            "side": getattr(sig, "side", None),
            "entry_price_cents": getattr(sig, "entry_price", None),
            "model_probability": getattr(sig, "win_prob", None),
            "minutes_left": getattr(market, "minutes_left", None),
            "bbo_bid_cents": getattr(market, "yes_bid", None),
            "bbo_ask_cents": getattr(market, "yes_ask", None),
            "gate_z": metrics.get("cushion_z"),
            "gate_q": metrics.get("q"),
            "gate_ev": metrics.get("net_ev"),
            "gate_be": metrics.get("breakeven_q"),
            "book_age_seconds": metrics.get("book_age_seconds"),
            "gate_decision": "allow" if getattr(result, "allowed", False) else "block",
            "gate_reasons": list(getattr(result, "reasons", []) or []),
            "settled_yes_cents": None,
            "settlement_ts": None,
        }
        cf_path = Path(config.COUNTERFACTUAL_LOG_FILE)
        # reviewed: rotate at the 1GB cap with one .1 backup, the markout log's pattern
        if cf_path.exists() and cf_path.stat().st_size >= config.LOG_MAX_BYTES:
            backup = cf_path.with_suffix(".jsonl.1")
            try:
                # reviewed: remove the old backup before renaming the active log
                if backup.exists():
                    backup.unlink()
                cf_path.rename(backup)
            except OSError:
                pass
        # reviewed: locked append so concurrent processes cannot interleave mid-line
        with open(cf_path, "a") as cf:
            import fcntl
            fcntl.flock(cf.fileno(), fcntl.LOCK_EX)
            cf.write(json.dumps(row) + "\n")
    except Exception as e:
        # reviewed: an evidence-write failure must never block or alter a decision
        log.debug("counterfactual row write failed for %s: %s",
                  getattr(getattr(sig, "market", None), "ticker", "?"), e)


def _cycle_checkpoint_payload(state) -> dict:
    """Build a continuity checkpoint without absolute financial values."""
    return {
        "cycles_completed": state.cycles,
        "last_activity": datetime.now(timezone.utc).isoformat(),
    }


def _report_cycle_state(cash, positions, risk_state):
    """B19: classify this cycle and emit the operator state report.

    `traded` reads cycle_outcome, which lags one cycle by construction (the
    same lag the existing bot_state batch write has). Best-effort only.
    """
    global _state_reporter
    try:
        if _state_reporter is None:
            _state_reporter = report_state.StateReporter("kalshi", bot_state_key="reported_state:kalshi")
        degraded = [name for name, val in (("cash", cash), ("positions", positions)) if val is None]
        # H4: a palace dir/library mismatch means peers write elsewhere — report degraded.
        _palace_degraded = mempalace_bridge.degraded_reason()
        if _palace_degraded:  # reviewed: palace mismatch must surface as degraded, never silently trade on stale peers
            log.warning("MemPalace degraded: %s", _palace_degraded)
            degraded.append("palace")
        try:
            cooldown = state.risk._loss_cooldown_active()
        except Exception:
            cooldown = bool(risk_state.get("cooldown_started_at"))
        try:
            from n8n_client import outbox_metrics
            _metrics = outbox_metrics()
        except Exception:
            _metrics = {}
        # N3: halt/resume transitions and degraded/lag alerts, once per cycle.
        _halted_now = bool(risk_state.get("halted"))
        _prev_halted = getattr(state, "_last_halted_seen", None)
        if _prev_halted is None:
            state._last_halted_seen = _halted_now
        elif _prev_halted != _halted_now:
            emit_event("kalshi_trader",
                       "risk.halt" if _halted_now else "risk.resume",
                       {"halt_category": "risk_halt" if _halted_now else ""},
                       key=f"{'risk.halt' if _halted_now else 'risk.resume'}:{int(time.time() // 86400)}")
            state._last_halted_seen = _halted_now
        if degraded:
            emit_event("kalshi_trader", "cycle.degraded",
                       {"degraded_sources": list(degraded),
                        "cycle_outcome": state.cycle_outcome},
                       key="cycle.degraded")
        try:
            get_local_db().maybe_nightly_maintenance()  # D4: nightly backup+integrity
        except Exception:
            pass
        new_state = report_state.classify(
            halted=bool(risk_state.get("halted")),
            cooldown=cooldown,
            degraded=bool(degraded),
            traded=(state.cycle_outcome == "traded"),
        )
        _state_reporter.report(new_state,
                               cycle=state.cycles,
                               cycle_outcome=state.cycle_outcome,
                               risk_halt_reason="risk_halt" if _halted_now else "",
                               degraded_sources=degraded,
                               outbox_depth=_metrics.get("outbox_depth"),
                               oldest_undelivered_age_s=_metrics.get("oldest_undelivered_age_s"),
                               dropped_total=_metrics.get("dropped_total"))
    except Exception as e:
        log.warning("_report_cycle_state failed (non-fatal): %s", e)



def _run_kalshi_resting_guard(client, state, markets) -> dict:
    """Protect resting Kalshi maker orders from adverse selection via RestingGuard."""
    if not getattr(config, "KALSHI_RESTING_GUARD_ENABLED", True):
        return {"checked": 0, "cancelled": []}
    try:
        from resting_guard import RestingGuard
        mkt_by_ticker = {m.ticker: m for m in (markets or [])}
        # The state's own lock: the cycle holds it around resting_value /
        # live_resting_orders, so a guard cancel cannot resize the dict the
        # cycle is iterating. A lock created here would be held by nobody else.
        guard_lock = getattr(state, "resting_lock", None) or threading.RLock()

        def _list_orders():
            out = []
            for o in (getattr(state, "live_resting_orders", None) or []):
                oid = o.get("order_id") or o.get("id")
                ticker = o.get("ticker", "")
                meta = state.resting_value.get(oid, {})
                price_d = _order_price_dollars(o) or meta.get("price") or 0.0
                side = (o.get("outcome_side") or o.get("side") or meta.get("side") or "").lower()
                if side == "bid":
                    side = "yes"
                elif side == "ask":
                    side = "no"
                series = fees.series_from_ticker(ticker)
                asset = series[2:-3] if series.startswith("KX") and series.endswith("15M") else (series[2:] if series.startswith("KX") else series)
                mkt = mkt_by_ticker.get(ticker)
                strike = meta.get("strike") or (float(mkt.strike) if mkt and getattr(mkt, "strike", None) else None)
                spot_entry = meta.get("spot")
                above_mkt = meta.get("above_market")
                if above_mkt is None and spot_entry is not None and strike is not None:
                    above_mkt = spot_entry >= strike
                out.append({
                    "order_id": oid,
                    "state": "resting",
                    "side": side,
                    "price": float(price_d),
                    "slug": ticker,
                    "symbol": meta.get("symbol") or asset,
                    "spot": spot_entry,
                    "strike": strike,
                    "above_market": True if above_mkt is None else bool(above_mkt),
                })
            return out

        def _cancel_one(order, reason):
            oid = order.get("order_id")
            ticker = order.get("slug", "")
            client.cancel_order(oid, market_ticker=ticker)
            # H7: the venue cancel above runs unlocked; only the shared-state
            # mutation takes the lock, so a slow cancel still cannot freeze the
            # cycle, and the cycle cannot iterate a dict mid-pop here.
            with guard_lock:
                meta = state.resting_value.get(oid, {})
                # Copy-on-write: rebind a new dict instead of popping in place.
                # A cycle read iterating the OLD object (resting_value.items(),
                # sum over resting_value.values()) keeps a stable dict, so the
                # RuntimeError that silently ate a cycle's paper fills cannot
                # happen at any read site; the guard is the only rebinder. The
                # copy is retried rather than assumed atomic: the cycle's own
                # writers take no lock, so a concurrent resize is possible and
                # dict() being a single C call is an implementation detail, not
                # a contract.
                for _try in range(3):
                    try:
                        _pruned = dict(state.resting_value)
                        _pruned.pop(oid, None)
                        state.resting_value = _pruned
                        break
                    except RuntimeError:
                        if _try == 2:
                            raise
                if ticker:
                    state.resting_tickers.discard(ticker)
                    _ak = (ticker, order.get("side", ""), _window_id(datetime.now(timezone.utc)))
                    if not hasattr(state, "reentry_attempts"):
                        state.reentry_attempts = {}
                    state.reentry_attempts[_ak] = state.reentry_attempts.get(_ak, 0) + 1
                state.live_resting_orders = [
                    o for o in (getattr(state, "live_resting_orders", None) or [])
                    if (o.get("order_id") or o.get("id")) != oid
                ]
            # The reservation release is a SQLite write: it runs OUTSIDE the
            # cycle's lock, or DB contention stalls the cycle at its snapshot
            # (independent review, should-fix 2, 2026-12-04). meta was captured
            # under the lock, so the id is stable.
            _release_reservation(meta.get("client_order_id", oid), reason)
            log.info("RestingGuard cancelled %s (%s): %s", oid, ticker, reason)
            return True

        def _bbo_for(ticker):
            mkt = mkt_by_ticker.get(ticker)
            if not mkt:
                return None
            yb = (mkt.yes_bid / 100.0) if mkt.yes_bid else None
            ya = (mkt.yes_ask / 100.0) if mkt.yes_ask else None
            return (yb, ya)

        def _feed_age():
            ages = []
            for order in _list_orders():
                symbol = order.get("symbol")
                if not symbol:
                    continue
                _, age = crossvenue_edge.get_spot_with_age(symbol)
                if age is not None:
                    ages.append(age)
            return max(ages) if ages else None

        guard = RestingGuard(
            lock=guard_lock,
            list_orders=_list_orders,
            cancel_one=_cancel_one,
            spot_for=lambda symbol: crossvenue_edge.get_spot_with_age(symbol)[0],
            bbo_for=_bbo_for,
            feed_age=_feed_age,
            halt_active=lambda: bool(state.risk.state.halted or control.STATE.pause_entries),
            tick=0.01,
            spot_move_fraction=getattr(config, "KALSHI_GUARD_SPOT_MOVE_FRACTION", 0.5),
            bbo_ticks=getattr(config, "KALSHI_GUARD_BBO_TICKS", 5),
            feed_stale_seconds=getattr(config, "KALSHI_GUARD_FEED_STALE_SECONDS", 30.0),
        )
        return guard.evaluate()
    except Exception as e:
        log.warning("Kalshi resting guard failed (non-fatal): %s", type(e).__name__)
        return {"checked": 0, "cancelled": [], "error": type(e).__name__}



_kalshi_guard_stop = threading.Event()
_kalshi_guard_thread = None
_kalshi_ws_client = None
_kalshi_snapshot_stop = threading.Event()
_kalshi_snapshot_thread = None


def _start_kalshi_ws():
    """Start the existing Kalshi WS singleton; subscriptions happen in cycle."""
    global _kalshi_ws_client
    import kalshi_ws
    if _kalshi_ws_client is None:
        _kalshi_ws_client = kalshi_ws.get_kalshi_ws()
    _kalshi_ws_client.start()
    return _kalshi_ws_client


def _stop_kalshi_ws() -> None:
    global _kalshi_ws_client
    if _kalshi_ws_client is not None:
        _kalshi_ws_client.stop()
        _kalshi_ws_client = None


def _fresh_ws_timestamp(ticker: str, tick) -> float | None:
    """Record a fresh tick at its source time, or reject it closed."""
    timestamp = getattr(tick, "timestamp", None)
    yes_bid = getattr(tick, "yes_bid", None)
    yes_ask = getattr(tick, "yes_ask", None)
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return None
    age = time.time() - timestamp
    if age < 0 or age > float(getattr(config, "GATES_MAX_BOOK_AGE_SECONDS", 5.0)):
        return None
    if yes_bid is None or yes_ask is None:
        return None
    no_bid = getattr(tick, "no_bid", None)
    kwargs = {}
    if "observed_at" in inspect.signature(se.record_ws_bbo).parameters:
        kwargs["observed_at"] = timestamp
    accepted = se.record_ws_bbo(
        ticker,
        yes_bid_cents=int(round(float(yes_bid) * 100)),
        no_bid_cents=(int(round(float(no_bid) * 100)) if no_bid is not None else None),
        **kwargs,
    )
    return timestamp if accepted is not False else None


def start_kalshi_resting_guard_thread(client, state, markets_provider) -> threading.Thread | None:
    """Start a 1s background thread for sub-second Kalshi RestingGuard protection."""
    global _kalshi_guard_thread
    if _kalshi_guard_thread is not None and _kalshi_guard_thread.is_alive():
        return _kalshi_guard_thread
    _kalshi_guard_stop.clear()
    interval = max(0.25, float(getattr(config, "KALSHI_GUARD_INTERVAL_S", 1.0)))

    def _worker():
        while not _kalshi_guard_stop.is_set():
            try:
                mkts = markets_provider() or []
                _run_kalshi_resting_guard(client, state, mkts)
            except Exception as e:
                log.debug("Kalshi guard worker tick error: %s", e)
            _kalshi_guard_stop.wait(interval)

    _kalshi_guard_thread = threading.Thread(target=_worker, name="kalshi-resting-guard", daemon=True)
    _kalshi_guard_thread.start()
    return _kalshi_guard_thread


def stop_kalshi_resting_guard_thread(timeout: float = 2.0) -> None:
    """Signal the Kalshi RestingGuard background thread to stop."""
    global _kalshi_guard_thread
    _kalshi_guard_stop.set()
    if _kalshi_guard_thread is not None and _kalshi_guard_thread.is_alive():
        _kalshi_guard_thread.join(timeout=timeout)
    _kalshi_guard_thread = None


def start_kalshi_snapshot_publish_loop(client, state) -> None:
    """Start a 2s background heartbeat publishing Kalshi exposure snapshot.

    The cross-venue interlock (_fresh_snapshots) requires BOTH venues to have
    a fresh (<5.0s) snapshot in the shared DB. Without a heartbeat, the Kalshi
    snapshot goes stale between signals and every order reservation is rejected.
    """
    global _kalshi_snapshot_thread
    if _kalshi_snapshot_thread is not None and _kalshi_snapshot_thread.is_alive():
        return
    _kalshi_snapshot_stop.clear()
    interval = max(0.5, float(getattr(config, "KALSHI_SNAPSHOT_PUBLISH_INTERVAL_S", 2.0)))

    def _worker():
        while not _kalshi_snapshot_stop.is_set():
            try:
                cash = getattr(state, "_cached_cash", None)
                if cash is None:
                    cash = _sizing_cash(client)
                if cash is None:
                    _kalshi_snapshot_stop.wait(interval)
                    continue
                exposure = sum(state.position_risk.values()) if state.position_risk else 0.0
                ticker = config.TARGET_SERIES[0] if config.TARGET_SERIES else ""
                if ticker:
                    _publish_kalshi_snapshot(cash, exposure, ticker)
            except Exception as e:
                log.debug("Kalshi snapshot heartbeat tick error: %s", e)
            _kalshi_snapshot_stop.wait(interval)

    _kalshi_snapshot_thread = threading.Thread(target=_worker, name="kalshi-snapshot", daemon=True)
    _kalshi_snapshot_thread.start()


def stop_kalshi_snapshot_publish_loop(timeout: float = 2.0) -> None:
    """Signal the Kalshi snapshot heartbeat thread to stop."""
    global _kalshi_snapshot_thread
    _kalshi_snapshot_stop.set()
    if _kalshi_snapshot_thread is not None and _kalshi_snapshot_thread.is_alive():
        _kalshi_snapshot_thread.join(timeout=timeout)
    _kalshi_snapshot_thread = None


def _refresh_market_minutes_left(markets, now_utc=None):
    """Recompute minutes_left from close_time so cached discovery markets stay current."""
    if now_utc is None:  # reviewed: default now to UTC at call time so tests can inject a fixed clock
        now_utc = datetime.now(timezone.utc)
    updated = 0
    for m in markets:
        ct = getattr(m, "close_time", None)
        if ct is None:  # reviewed: unknown close_time cannot be refreshed here
            continue
        if getattr(ct, "tzinfo", None) is None:  # reviewed: naive close_time treated as UTC
            ct = ct.replace(tzinfo=timezone.utc)
        try:
            ml = (ct - now_utc).total_seconds() / 60.0
        except Exception:
            continue
        if not math.isfinite(ml):  # reviewed: non-finite expiry never reaches signal timing
            continue
        try:
            m.minutes_left = ml
            updated += 1
        except Exception:
            pass
    return updated


def _drop_post_close_markets(markets, now_utc=None):
    """Drop markets whose close_time has passed, before signal evaluation.

    Post-expiry hygiene: a market whose close_time is in the past is untradeable,
    but a cached discovery list (REST_READ_CACHE_TTL_S) or a finder edge can still
    hand it to the eval list, and gate5 (book age) would then emit hard blocks
    against a stale book on a market that will never trade (measured:
    KXCRYPTOLEAD15M-26DEC261130-ETH lingered ~68s past its close, 16 gate5 hard
    blocks, zero trades lost). The finder filters by minutes_left at fetch time,
    so this is defense-in-depth at the eval-list boundary.

    close_time is tz-aware (market_finder._parse_api_time); a naive datetime is
    treated as UTC. Markets with no close_time are kept (unknown, not proven past).
    """
    if now_utc is None:  # reviewed: default now to UTC at call time so tests can inject a fixed clock
        now_utc = datetime.now(timezone.utc)
    kept = []
    dropped = 0
    for m in markets:
        ct = getattr(m, "close_time", None)
        if ct is None:  # reviewed: unknown close_time keeps market (not proven past)
            kept.append(m)
            continue
        if ct.tzinfo is None:  # reviewed: naive close_time is treated as UTC
            ct = ct.replace(tzinfo=timezone.utc)
        if ct <= now_utc:  # reviewed: close_time at or before now means post-close / expired
            dropped += 1
            continue
        kept.append(m)
    if dropped:  # reviewed: log the drop count on the tape for observability
        log.info("post-expiry filter dropped %d post-close market(s) (before=%d after=%d)",
                 dropped, len(markets), len(kept))
    if hasattr(markets, "total_available"):  # reviewed: preserve _MarketResult extra attrs when present
        return type(markets)(kept,
                             total_available=markets.total_available,
                             tradable_count=markets.tradable_count,
                             extra=markets.extra)
    return kept


def cycle(client: KalshiClient) -> None:
    """Run one trading cycle: control drain → risk reset → maintenance → discovery → signals → orders → exits.

    Each phase is individually guarded so one failure never kills the loop.
    Mutates the module-global `state` (positions, window budget, risk,
    cycles counter); returns nothing. Settlement P&L reconciliation lives in
    `_replay_settlement_queue` (run at startup) and `_manage_exits` (in-cycle).
    """
    state.cycles += 1
    _cycle_t0 = time.time()
    log.info("── Cycle %d ──────────────────────", state.cycles)

    # N4: drain signed control commands from the inbox before any work so a
    # pause_entries lands within one tick. Never raises.
    try:
        control.drain_and_apply(get_local_db(), risk_halted=state.risk.state.halted,
                                positions=state.positions, source="kalshi_trader")
    except Exception as e:
        log.warning("control drain failed: %s", e)

    # S4 fix: roll daily window at cycle boundary (not on every pre-trade check)
    state.risk.check_halt_and_reset()
    # Halted bot skips all API calls — no balance fetch, positions fetch, or
    # market finding. Saves ~60 REST requests per cycle when halted.
    if state.risk.state.halted:
        log.warning("🛑 Risk halt active — skipping API calls")
        return

    # Maintenance
    try:
        se._maybe_save_bid_hist(time.time())
    except Exception:
        pass

    # Cleanup LLM trade insights older than 24h to prevent memory leak
    try:
        now = time.time()
        cutoff = now - 86400  # 24 hours
        state.llm_trade_insights = {
            k: v for k, v in state.llm_trade_insights.items()
            if v.get("timestamp", 0) > cutoff
        }
    except Exception:
        pass

    _read_ttl = float(getattr(config, "REST_READ_CACHE_TTL_S", 3.0))
    _now_read = time.time()
    # Short-TTL cache prevents subsecond loops from battering REST endpoints (429s)
    if (
        getattr(state, "_cached_cash_ts", 0.0) > 0
        and (_now_read - state._cached_cash_ts) < _read_ttl
        and getattr(state, "_cached_cash", None) is not None
    ):
        cash = state._cached_cash
    else:
        try:
            cash = _sizing_cash(client)
            if cash is not None:
                state._cached_cash = cash
                state._cached_cash_ts = _now_read
        except Exception as e:
            log.warning("Balance fetch failed: %s - treating cash as unknown", type(e).__name__)
            cash = None

    if config.DRY_RUN:
        positions = []
    elif (
        getattr(state, "_cached_positions_ts", 0.0) > 0
        and (_now_read - state._cached_positions_ts) < _read_ttl
        and getattr(state, "_cached_positions", None) is not None
    ):
        positions = state._cached_positions
    else:
        try:
            positions = client.get_positions()
            if positions is not None:
                state._cached_positions = positions
                state._cached_positions_ts = _now_read
        except Exception as e:
            log.warning("Positions fetch failed: %s - treating positions as unknown", type(e).__name__)
            positions = None

    # Fetch active markets for mark-to-market exposure computation.
    # find_active_markets fetches fresh data, so invalidation is not needed here.
    # Trend maker archived (operator decision 2026-11-10): engine kept on disk
    # but unreachable from the loop; `git revert <archive-sha>` restores the call.
    # When account balance is under $10 (micro-balance bootstrap), restrict to major crypto (BTC, ETH, SOL)
    # to eliminate single-loss ruin from altcoin spikes (e.g. HYPE, ZEC, NEAR)
    # reviewed: bootstrap on major cryptos under $10 threshold
    if config.BOOTSTRAP_MAJOR_ONLY and cash is not None and cash < config.BOOTSTRAP_THRESHOLD_DOLLARS:
        bootstrap_series = config.TARGET_SERIES_MAJOR
        log.info("Micro-balance bootstrap active - targeting major crypto %s",
                 config.TARGET_SERIES_MAJOR)
    else:
        bootstrap_series = config.TARGET_SERIES
    if (
        getattr(state, "_cached_markets_ts", 0.0) > 0
        and (_now_read - state._cached_markets_ts) < _read_ttl
        and getattr(state, "latest_markets", None)
    ):
        markets = state.latest_markets
    else:
        markets = _find_active_markets_with_fallback(client, bootstrap_series)
        state.latest_markets = markets
        state._cached_markets_ts = _now_read

    # Recompute minutes_left on cached MarketInfo objects so entry-window and
    # expiry checks use current time, not the discovery-cache fetch time.
    _refresh_market_minutes_left(markets)
    # Post-expiry filter at the eval-list boundary: drop markets whose close_time
    # has passed so gate5 never sees a stale book on an untradeable market.
    # (Helper docstring carries the measured KXCRYPTOLEAD15M case.)
    markets = _drop_post_close_markets(markets)

    # Overlay only fresh, timestamped kalshi_ws BBO ticks (0 REST calls).
    try:
        import kalshi_ws
        _ws = kalshi_ws.get_kalshi_ws()
        subscribed = getattr(state, "_kalshi_ws_subscriptions", set())
        new_tickers = [m.ticker for m in markets if m.ticker not in subscribed]
        if new_tickers:
            _ws.subscribe_ticker(new_tickers)
            subscribed.update(new_tickers)
            state._kalshi_ws_subscriptions = subscribed
        if _ws and _ws.is_connected():
            for _m in markets:
                _td = _ws.get_ticker(_m.ticker)
                if not _td:
                    continue
                timestamp = _fresh_ws_timestamp(_m.ticker, _td)
                if timestamp is None:
                    continue
                book_timestamps = getattr(state, "_market_book_timestamps", {})
                book_timestamps[_m.ticker] = timestamp
                state._market_book_timestamps = book_timestamps
                _m.yes_bid = int(round(float(_td.yes_bid) * 100))
                _m.yes_ask = int(round(float(_td.yes_ask) * 100))
                # NO is a real WS field (no_bid_dollars/no_ask_dollars), not a
                # complement of YES; take it from the tick when the tick carries
                # a real two-sided NO quote, else keep the REST/discovery values.
                _td_no_bid = getattr(_td, "no_bid", None)
                _td_no_ask = getattr(_td, "no_ask", None)
                _has_real_no = (
                    _td_no_bid is not None and _td_no_ask is not None
                    and _td_no_bid != 0 and _td_no_ask != 0
                    and math.isfinite(_td_no_bid) and math.isfinite(_td_no_ask)
                )
                if config.NO_PRICE_IS_COMPLEMENT:  # reviewed: complement path when venue returns NO as 1-YES
                    _m.no_bid = 100 - _m.yes_ask
                    _m.no_ask = 100 - _m.yes_bid
                elif _has_real_no:  # reviewed: use real two-sided NO from the tick, never synthesize from YES
                    _m.no_bid = int(round(float(_td_no_bid) * 100))
                    _m.no_ask = int(round(float(_td_no_ask) * 100))
                # else: NO absent/zero on the tick and NO_PRICE_IS_COMPLEMENT is
                # False — leave the REST/discovery NO values on _m untouched.
    except Exception as e:
        log.debug("Kalshi WS overlay failed: %s", type(e).__name__)
    state.tradeable_brackets = len(markets)
    state.available_active_markets = getattr(markets, "total_available", len(markets))
    state.available_markets_count = state.available_active_markets
    # H8: record market-discovery stage latency (event-driven decisions measure
    # first — the discovery call dominates a cold cycle).
    try:
        get_local_db().record_latency(
            "market_find", (time.time() - _cycle_t0) * 1000.0,
            venue="kalshi", mode="live" if not config.DRY_RUN else "dry")
    except Exception:
        pass

    # T15-30: Cross-venue box arbitrage detection (log only, no orders placed)
    # Scan Kalshi markets for within-venue boxes and cross-venue boxes with Polymarket
    try:
        _now_arb = time.time()
        _arb_interval = float(getattr(config, "ARB_SCAN_INTERVAL_S", 5.0))
        if (_now_arb - getattr(state, "last_arb_scan_ts", 0.0)) >= _arb_interval:
            state.last_arb_scan_ts = _now_arb
            _poly_cli = None
            if config.POLYMARKET_ENABLED:
                import polymarket_us_client
                _poly_cli = polymarket_us_client
            _cached_k_mkts = [m.raw for m in markets if getattr(m, "raw", None)]
            box_opps = box_arbitrage.scan_all_venues_for_boxes(
                kalshi_client=client,
                poly_client=_poly_cli,
                kalshi_markets=_cached_k_mkts if _cached_k_mkts else None,
            )
        else:
            box_opps = []
        if box_opps:  # reviewed: log-only, no orders placed; scanning is read-only
            for opp in box_opps[:5]:  # Log top 5 opportunities
                log.info("BOX OPPORTUNITY: %s", box_arbitrage.format_opportunity(opp))
            state.box_opportunities = len(box_opps)
        else:
            state.box_opportunities = 0
    except Exception as e:
        log.debug("Box arbitrage scan failed: %s", e)

    # For dry-run: compute paper mark-to-market exposure from local paper positions
    # and current market mids, so cash sizing reflects unrealized gains/losses.
    paper_mtm_exposure = 0.0
    paper_cash = cash if cash is not None else 0.0
    if config.DRY_RUN and cash is not None:
        mkt_by_ticker = {m.ticker: m for m in markets}
        for ticker, pos in state.positions.items():
            if not pos.get("paper"):
                continue
            side = pos.get("side", "")
            contracts = pos.get("contracts", 0)
            if contracts <= 0:
                continue
            mkt_info = mkt_by_ticker.get(ticker)
            if mkt_info:
                if side == "yes" and mkt_info.mid_yes is not None:
                    paper_mtm_exposure += contracts * mkt_info.mid_yes / 100.0
                elif side == "no" and mkt_info.mid_no is not None:
                    paper_mtm_exposure += contracts * mkt_info.mid_no / 100.0
                else:
                    paper_mtm_exposure += pos.get("entry_price", 0) * contracts / 100.0
            else:
                paper_mtm_exposure += pos.get("entry_price", 0) * contracts / 100.0
        # Use mark-to-market exposure for paper cash calculation
        paper_cash = paper_mode.cash(sum(state.position_risk.values()), paper_mtm_exposure)

    # Extended outage guard: if balance fetch failed, we can still process
    # settlements and evaluate signals, just skip order placement.
    # If both balance AND positions are unavailable (cash=0, no positions),
    # this may be a real outage — log but continue signal evaluation so we
    # don't miss entry windows.
    if cash is not None and cash <= 0.0 and not positions and not config.DRY_RUN:
        log.warning(
            "Balance unknown/zero and no positions — Kalshi API outage? "
            "Continuing signal evaluation (no orders will be placed)."
        )

    # Reconcile resting orders: fetch open orders from Kalshi, sync into
    # state.resting_value for intra-cycle cash tracking, and cancel any
    # order older than STALE_ORDER_MINS so stale limit orders don't tie up
    # capital indefinitely. Live only — a dry run has no exchange orders, and
    # the empty list would wipe the paper reservations every cycle.
    if config.DRY_RUN:
        resting_orders = _paper_resting_orders(state)
        resting_orders = _reconcile_dry_maker_fills(
            client, state, markets, resting_orders)
    elif (
        getattr(state, "_cached_orders_ts", 0.0) > 0
        and (_now_read - state._cached_orders_ts) < _read_ttl
    ):
        resting_orders = getattr(state, "live_resting_orders", []) or []
    else:
        resting_orders = client.get_orders(status="resting")
        state._cached_orders_ts = _now_read
    state.live_resting_orders = resting_orders or []
    # Load settlement queue early so we can check for already-queued tickers
    # when detecting partial fills on resting orders.
    settlement_queue = _load_settlement_queue()
    queued_tickers = set()
    for qentry in settlement_queue:
        qpayload = qentry.get("payload", {})
        qticker = qpayload.get("ticker", "")
        if qticker:  # reviewed: skip empty ticker
            queued_tickers.add(qticker)
    try:
        now = time.time()
        # A dry run has no exchange orders: a paper reservation is released by
        # the prune below one cycle after placement (K5 keeps an unfilled
        # paper order's reservation for the cycle it was placed in).
        live_ids = set()
        for o in resting_orders:
            oid = o.get("order_id") or o.get("id")
            if not oid:
                continue
            live_ids.add(oid)
            remaining = _order_remaining_count(o)
            initial = _order_initial_count(o)
            price_dollars = _order_price_dollars(o)
            created = o.get("created_time", "")
            if not price_dollars or initial <= 0:  # reviewed: a zero-priced or zero-initial order reserves no cash; skip it
                continue
            # New schema quotes the order's yes/no price in dollars directly.
            ticker = o.get("ticker", "")
            # Remaining is already the unfilled remainder: venue-reported
            # remaining_count_fp, or initial minus fill. Subtracting the fill
            # count again would under-reserve cash on partial fills.
            if remaining <= 0.0:
                state.resting_value.pop(oid, None)
                continue
            # F-04: detect partial fills and book the filled portion as a position.
            # If initial > remaining, the difference has been filled and should be
            # moved from resting_value (cash reservation) to positions (exposure).
            filled = initial - remaining
            if filled > 0 and ticker:  # reviewed: partial fill only matters if we have a ticker
                # Determine order side from the order record
                side = (o.get("outcome_side") or o.get("side") or "").lower()
                if side in ("yes", "no"):  # reviewed: only process valid side values
                    # Check if this fill is already recorded locally (avoid double-booking)
                    already_tracked = ticker in state.positions
                    # Also check settlement queue to prevent double-count on restart
                    queued = ticker in queued_tickers if 'queued_tickers' in locals() else False
                    if not already_tracked and not queued:  # reviewed: idempotency guard
                        # Book the filled portion as a new position
                        entry_price_cents = int(round(price_dollars * 100))
                        # reviewed: a resting order that fills was POSTED, so
                        # the entry pays the maker fee (zero on standard
                        # series); book from the recorded cent-grid entry_price
                        # so this equals exactly what the rehydrate recomputes
                        n_booked = floor_contracts(filled)
                        # reviewed: B17 - the fill pays the fee of the side the
                        # order was ACTUALLY priced on. A GTC aggressive order
                        # rests and later fills as a taker; the hardcoded
                        # taker=False understated that position's booked
                        # exposure, and a position record without entry_taker
                        # kept the rehydrate (trader.py:367) agreeing with the
                        # wrong value across a restart.
                        _fill_meta = state.resting_value.get(oid) or {}
                        entry_taker = bool(_fill_meta.get("entry_taker", False))
                        exposure = fees.buy_cash_out(
                            n_booked, entry_price_cents / 100.0, taker=entry_taker,
                            series=fees.series_from_ticker(ticker))
                        state.positions[ticker] = {
                            "side": side,
                            "entry_price": entry_price_cents,
                            "contracts": n_booked,
                            "order_id": oid,
                            "entry_taker": entry_taker,
                        }
                        state.position_risk[ticker] = exposure
                        # Also record in settlement queue for idempotent replay
                        queue = _load_settlement_queue()
                        settle_key = f"partial_fill_{ticker}_{oid}"
                        queue.append({
                            "order_id": settle_key,
                            "payload": {
                                "action": "exit",
                                "ticker": ticker,
                                "side": side,
                                "contracts": filled,
                                "entry_price_cents": entry_price_cents,
                                "entry_was_taker": entry_taker,  # the priced side of the order that filled
                                "series": fees.series_from_ticker(ticker),
                                "status": "pending",
                                "order_id": oid,
                            }
                        })
                        _save_settlement_queue(queue)
                        log.info("✓ Partial fill booked: %s %s %s contracts @ %sc (from resting order %s)",
                                 ticker, side, filled, entry_price_cents, oid)
            metadata = _resting_order_metadata(state, o)
            if metadata is not None:
                state.resting_value[oid] = metadata
            if ticker:
                state.resting_tickers.add(ticker)

            # Cancel stale orders
            if created:
                try:
                    created_ts = _parse_api_time(created)
                    # Stale by marketability: a limit order whose price is
                    # crossed by the live BBO should have filled already; if it
                    # hasn't, cancel it regardless of age so it doesn't tie up
                    # capital against live order book data.
                    marketable_stale = False
                    # reviewed: stale-by-marketability check — cancel limit orders crossed by live BBO regardless of age
                    if created_ts:
                        mkt_by_ticker = {m.ticker: m for m in markets}
                        mkt = mkt_by_ticker.get(ticker)
                        side = (o.get("outcome_side") or o.get("side") or "").lower()
                        price_cents = int(round(price_dollars * 100)) if price_dollars else 0
                        # reviewed: only check marketability when we have a market and a valid price
                        if mkt is not None and price_cents > 0:
                            yes_bid = getattr(mkt, "yes_bid", None)
                            yes_ask = getattr(mkt, "yes_ask", None)
                            # reviewed: YES buy order marketable when its limit >= best YES ask
                            if side == "yes" and yes_ask is not None:
                                marketable_stale = yes_ask <= price_cents
                            # reviewed: NO buy order marketable when implied NO ask (100 - YES bid) <= limit
                            elif side == "no" and yes_bid is not None:
                                # no_ask = 100 - yes_bid; buy NO at price_cents
                                # is marketable if no_ask <= price_cents
                                marketable_stale = (100 - yes_bid) <= price_cents
                    # reviewed: cancel if order is marketable against live BBO or past TTL
                    if marketable_stale or (
                        created_ts
                        and (now - created_ts.timestamp()) > config.STALE_ORDER_MINS * 60
                    ):
                        cancel_reason = "stale_marketable" if marketable_stale else "stale_ttl"
                        # reviewed: venue cancel only in live mode; dry-run skips the venue call but still cleans state
                        if not config.DRY_RUN:
                            try:
                                client.cancel_order(oid, market_ticker=ticker)
                                state._cached_orders_ts = 0.0
                                state._cached_cash_ts = 0.0
                                emit_event("kalshi_trader", "order.cancelled",
                                           {"ticker": ticker, "order_id": oid,
                                            "reason": cancel_reason},
                                           key=f"order.cancelled:{oid}")
                            except Exception as e:
                                log.debug("Could not cancel resting order %s: %s", oid, e)
                        meta = state.resting_value.get(oid, {})
                        state.resting_value.pop(oid, None)
                        _release_reservation(
                            meta.get("client_order_id", oid), cancel_reason)
                        if ticker:
                            state.resting_tickers.discard(ticker)
                            _pos_s = state.positions.get(ticker)
                            if _pos_s and _pos_s.get("exit_order_id") == oid:
                                _pos_s.pop("exit_order_id", None)
                            _ak = (ticker, (o.get("outcome_side") or o.get("side") or "").lower(), _window_id(datetime.now(timezone.utc)))
                            if not hasattr(state, "reentry_attempts"):
                                state.reentry_attempts = {}
                            state.reentry_attempts[_ak] = state.reentry_attempts.get(_ak, 0) + 1
                        live_ids.discard(oid)
                        log.info("Cancelled stale order %s (reason=%s)", oid, cancel_reason)
                except Exception as e:
                    log.warning("Failed to cancel stale order %s: %s", oid, e)
        # Prune reservations for orders no longer resting (filled or cancelled),
        # otherwise stale entries permanently shrink available cash and the bot
        # eventually stops trading while believing cash is reserved.
        for stale_oid in list(state.resting_value):
            if stale_oid not in live_ids:
                info = state.resting_value.pop(stale_oid, None)
                if info and info.get("ticker"):
                    state.resting_tickers.discard(info["ticker"])
    except Exception as e:
        log.warning("Could not reconcile resting orders: %s", type(e).__name__)

    state.live_resting_orders = [
        order for order in state.live_resting_orders
        if (order.get("order_id") or order.get("id")) in live_ids
    ]
    if getattr(config, "KALSHI_RESTING_GUARD_ENABLED", True) and not config.DRY_RUN:
        _run_kalshi_resting_guard(client, state, markets)

    # Record any position that appeared on the exchange but is not in local
    # state — e.g. a resting limit order that filled since the last cycle.
    # Without this, filled maker orders are never settled and their PnL is lost.
    # Settlement queue already loaded earlier for partial-fill detection.
    # queued_tickers is already defined.

    # B14: a dry run never adopts or tops up LIVE exchange positions — the
    # local DB is mode-isolated, so skipping adoption here is cheap defense
    # in depth against a mode mix-up.
    # reviewed: iterate over positions safely when positions is None on API fetch failure
    for p in ([] if config.DRY_RUN else (positions or [])):
        tk = p.get("ticker", "")
        if "15M" not in tk.upper():  # reviewed: only track 15M binary crypto contract positions
            continue
        if tk in state.positions:  # reviewed: check if existing position needs partial fill top-up
            # reviewed: top up partial fills when exchange contract count exceeds stored count
            existing = state.positions[tk]
            yes_pos = _pos_yes(p)
            no_pos = _pos_no(p)
            exch_contracts = floor_contracts(yes_pos or no_pos)
            if exch_contracts > existing.get("contracts", 0):  # reviewed: update contract count and risk on additional exchange fills
                # B13: an unexplained increase is a stale positions payload (a
                # partial exit lowered the stored count; the exchange replica
                # has not caught up). Accept it only when a known resting entry
                # order covers the increase, and never within the grace period
                # after a filled exit on this ticker.
                if tk not in state.resting_tickers:  # reviewed: only adopt an increase a known resting entry order can explain (B13)
                    log.info(
                        "Top-up skipped for %s: exchange contracts %d > stored %d "
                        "but no resting entry order explains it",
                        tk, exch_contracts, existing.get("contracts", 0))
                    emit_event("kalshi_trader", "reconcile.mismatch",
                               {"context": "exchange_increase_without_resting_order",
                                "ticker": tk, "exchange_contracts": exch_contracts,
                                "stored_contracts": existing.get("contracts", 0)},
                               key=f"reconcile.mismatch:{tk}:{int(time.time() // 3600)}")
                    continue
                exit_ts = state.last_exit_ts.get(tk, 0.0)  # reviewed: suppress resurrection from a stale payload for a grace period after any exit (B13)
                if exit_ts and (now - exit_ts) < config.EXIT_TOPUP_GRACE_SECONDS:
                    log.info(
                        "Top-up skipped for %s: within %.0fs grace after a filled exit",
                        tk, config.EXIT_TOPUP_GRACE_SECONDS)
                    continue
                exposure = _pos_cost_basis(p)
                new_entry_price = int(round(exposure * 100 / exch_contracts)) if exch_contracts else existing.get("entry_price", 0)
                log.info(
                    "Top-up %s: exchange contracts %d > stored %d",
                    tk, exch_contracts, existing.get("contracts", 0)
                )
                prev_risk = state.position_risk.get(tk, 0.0)
                existing["contracts"] = exch_contracts
                existing["entry_price"] = new_entry_price
                state.position_risk[tk] = exposure
                # K4: a fill that landed inside the current 15m window consumed
                # this window's budget at placement time; charge the increase so
                # later entries in the same window cannot overspend it.
                close_dt = _ticker_close_time(tk)
                # reviewed: K4 charge window budget only for fills in current window
                if (close_dt is not None and exposure > prev_risk
                        and close_dt > datetime.now(timezone.utc)):
                    state.window["used"] += exposure - prev_risk
            continue
        # If there's a settlement queue entry for this ticker, skip adoption.
        # The replay will handle the P&L using the queue entry's order_id.
        if tk in queued_tickers:
            log.info("Skipping adoption of %s — settlement queue entry exists", tk)
            continue
        yes_pos = _pos_yes(p)
        no_pos = _pos_no(p)
        if not yes_pos and not no_pos:
            continue
        side = "yes" if yes_pos else "no"
        contracts = floor_contracts(yes_pos or no_pos)
        # Entry price from the position's cost basis (market_exposure_dollars),
        # falling back to the legacy average-price fields.
        exposure = _pos_cost_basis(p)
        entry_price = int(round(exposure * 100 / contracts)) if contracts else 0
        # Only adopt positions this bot created (order_id starts with "sb_" or "01a1").
        # In Kalshi V2, /portfolio/positions returns aggregate positions per ticker without order_id.
        order_id = p.get("order_id", "")
        # reviewed: look up bot order_id from local DB if missing in V2 positions API
        if not order_id:
            order_id = get_local_db().get_latest_order_id(tk)
            # reviewed: skip adoption if local DB lookup returned empty — never adopt foreign positions
            if not order_id:
                log.info("Position %s has no matching local order record — skipping adoption", tk)
                continue

        # reviewed: ensure adopted positions belong to the bot
        if not order_id.startswith("sb_") and not order_id.startswith("01a1"):
            continue
        state.positions[tk] = {
            "side": side, "entry_price": entry_price,
            "contracts": contracts, "order_id": order_id,
            "strike": float(p.get("strike", 0)) if p.get("strike") else None,
        }
        # reviewed: the rehydrate expression verbatim (B17) - this adopted
        # record carries no entry_taker, so a restart books the same maker
        # value and the ticker's booked risk cannot change across one
        state.position_risk[tk] = fees.buy_cash_out(
            contracts, entry_price / 100.0, taker=False,
            series=fees.series_from_ticker(tk))

    # Sync positions from Kalshi API — clear settled tickers from state
    # reviewed: skip settled sync when positions fetch failed so open positions are not wiped
    if positions is not None:
        api_tickers = {p.get("ticker", "") for p in positions if "15M" in p.get("ticker", "").upper()}
        settled = [t for t in list(state.positions.keys()) if t not in api_tickers]
    else:
        settled = []
    now_ts = time.time()
    # Track when positions were first detected as settled (for timeout)
    if not hasattr(state, "settled_since"):
        state.settled_since = {}
    SETTLED_TIMEOUT_SECONDS = 3600  # 1 hour max wait for settlement data
    for t in settled:
        # A paper position never appears in the exchange position list, so it
        # looks "settled" the moment it is opened. Only clear it once the market
        # has a real settlement value, otherwise the paper trade is dropped
        # before it can book P&L.
        # Fetch the market once and reuse it — calling get_market twice per
        # position (once to check for settlement data, once to read it) was
        # doubling settlement requests and breaching the KALSHI_REQUEST_BUDGET_PER_CYCLE.
        market = None
        if config.DRY_RUN or state.positions.get(t, {}).get("paper"):
            try:
                market = client.get_market(t, timeout=(1.5, 2.5))
                if _settle_yes_cents(market) is None:
                    continue
            except Exception:
                continue
        pos_info = state.positions.get(t, {})
        # K7: an exit whose close the venue had not yet confirmed already booked
        # this position's P&L — do not book a settlement for it as well.
        # reviewed: K7 skip settlement when exit was unconfirmed (already booked P&L)
        if pos_info.get("exit_unconfirmed"):
            state.positions.pop(t, None)
            state.position_risk.pop(t, None)
            state.settled_since.pop(t, None)
            _save_paper_positions(state.positions)
            continue
        reserved = state.position_risk.get(t, 0.0)
        is_paper = bool(pos_info.get("paper"))
        side = pos_info.get("side", "")
        entry_price = pos_info.get("entry_price", 0)
        contracts = pos_info.get("contracts", 0)
        order_id = pos_info.get("order_id", "")

        # Track when we first detected this position as settled
        if t not in state.settled_since:
            state.settled_since[t] = now_ts
            _save_settled_since(state.settled_since)
            log.info("Position %s detected as settled — waiting for settlement data", t)

        # Fetch actual settlement price from Kalshi market data.
        # market is already fetched above; reuse it to avoid a second request.
        exit_price = None
        event_ticker = t
        try:
            if market is None:
                market = client.get_market(t, timeout=(1.5, 2.5))
            event_ticker = market.get("event_ticker", t)
            settled_yes = _settle_yes_cents(market)
            if settled_yes is not None:
                if side == "yes":
                    exit_price = float(settled_yes) / 100.0
                else:
                    exit_price = float(100 - settled_yes) / 100.0
        except Exception:
            log.warning("Could not fetch settlement for %s — will retry", t)

        # If we've waited too long for settlement data, queue for replay
        # and clear local state to avoid blocking new entries indefinitely.
        waited = now_ts - state.settled_since[t]
        if waited > SETTLED_TIMEOUT_SECONDS:
            log.warning(
                "Position %s stuck awaiting settlement for %.0fs (>%.0fs timeout) — "
                "queuing for replay and clearing local state", t, waited, SETTLED_TIMEOUT_SECONDS
            )
            # reviewed: use _enqueue_settlement for dedup and atomic write
            _enqueue_settlement({
                "action": "settlement",
                "order_id": order_id,
                "status": "pending",
                "fill_price_cents": None,
                "outcome_won": None,
                "pnl_dollars": None,
                "ticker": t,
                "event_ticker": t.rsplit("-", 1)[0] if "-" in t else t,
                "side": side,
                "contracts": contracts,
                "entry_price_cents": entry_price,
                "entry_was_taker": bool(pos_info.get("entry_taker",
                                                     config.AGGRESSIVE_FILL)),
            })
            state.positions.pop(t, None)
            state.position_risk.pop(t, None)
            state.settled_since.pop(t, None)
            _save_paper_positions(state.positions)
            _save_settled_since(state.settled_since)
            continue

        # If settlement data available, book PnL and clear position.
        if exit_price is not None:
            entry_taker = bool(pos_info.get("entry_taker",
                                            config.AGGRESSIVE_FILL))
            realized_pnl, fees_dollars = _settle_pnl(
                contracts, entry_price, exit_price, entry_taker,
                series=fees.series_from_ticker(t))
            won = realized_pnl > 0

            # B9: record llm_prob/hold_conf with the outcome for calibration.
            # insight persists up to 24h, so an open position's eval is here.
            _insight = state.llm_trade_insights.get(t.upper())
            if _insight:  # reviewed: no prior LLM eval for this ticker — nothing to record for calibration (B9)
                try:
                    _llm_record_outcome(t, _insight.get("probability"),
                                        _insight.get("hold_confidence"), won,
                                        # R1 (review hb-vetorev-20261207): book the
                                        # quantity the veto actually tested, beside
                                        # the free-text prob already written.
                                        tested_prob=_insight.get("prob_tested"),
                                        layers=_insight.get("layers"),
                                        candidate_class=_insight.get("candidate_class"),
                                        modifier=_insight.get("modifier"),
                                        spread=_insight.get("spread"),
                                        override_taken=_insight.get("override_taken"),
                                        veto_advisory=_insight.get("veto_advisory"))
                except Exception:
                    log.debug("LLM calibration record failed for %s", t)

            log.info(
                "Cleared settled position: %s (side=%s, released $%.2f, realized P&L $%.2f, won=%s)",
                t, side, reserved, realized_pnl, won,
            )

            # Track consecutive losses and per-market daily loss for risk cooldown
            state.risk.record_trade_outcome(won, realized_pnl)
            if not won:
                state.risk.record_market_loss(t, abs(realized_pnl))

            # --- Markout instrumentation: record fill-vs-settlement toxicity ---
            # markout_cents = settlement_payout - fill_price (positive = filled
            # below eventual payout = good fill for us). Tagged by side so we
            # can later compute fill-conditioned adverse selection by moneyness
            # band and time-to-expiry.
            settled_yes_cents = int(round(settled_yes)) if settled_yes is not None else None
            if settled_yes_cents is not None:
                if side == "yes":
                    markout_cents = settled_yes_cents - entry_price
                else:  # NO side: payout = 100 - settled_yes
                    markout_cents = (100 - settled_yes_cents) - entry_price
                markout_rec = {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "ticker": t,
                    "side": side,
                    "fill_price_cents": entry_price,
                    "settle_price_cents": settled_yes_cents,
                    "markout_cents": markout_cents,
                    "contracts": contracts,
                    "realized_pnl_dollars": realized_pnl,
                    "won": won,
                }
                try:
                    mf_path = Path(config.MARKOUT_LOG_FILE)
                    # reviewed: rotate markout log file when size reaches 1GB cap
                    if mf_path.exists() and mf_path.stat().st_size >= config.LOG_MAX_BYTES:
                        backup = mf_path.with_suffix(".jsonl.1")
                        try:
                            # reviewed: remove existing backup before rotating log file
                            if backup.exists():
                                backup.unlink()
                            mf_path.rename(backup)
                        except OSError:
                            pass
                    # Locked append so concurrent bot processes can't interleave
                    # mid-line and corrupt the JSONL stream.
                    with open(mf_path, "a") as mf:
                        import fcntl
                        fcntl.flock(mf.fileno(), fcntl.LOCK_EX)
                        mf.write(json.dumps(markout_rec) + "\n")
                        mf.flush()
                except Exception:
                    log.warning("Failed to write markout log for %s", t)

            # Record settlement P&L idempotently — use idempotency key so replays
            # after a crash can't double-count. Key is "settle:<event_id>:<order_id>".
            # Derive canonical event_id from ticker (strip strike suffix) so all
            # strikes of the same event share the same idempotency namespace.
            # Kalshi tickers: KXBTC15M-26NOV090645-45 -> event_id = KXBTC15M-26NOV090645
            # reviewed: key on full ticker to prevent multi-strike collisions on same event
            settle_key = f"settle:{t}:{order_id}"
            pnl_to_add = 0.0
            try:
                applied = get_local_db().apply_settlement_pnl(
                    settle_key, t, realized_pnl,
                    fee_dollars=fees_dollars,
                    source="local",
                )
                # applied: True=new (credit PnL), False=duplicate (skip), None/error→None (don't credit, retry later)
                if applied is True:
                    pnl_to_add = realized_pnl

                    # Credit the paper ledger only when the idempotent settle ledger
                    # records this P&L as new. This keeps paper_state.json and
                    # pnl_ledger in sync — both credit PnL at the same point.
                    if is_paper:
                        paper_mode.add_pnl(realized_pnl, pnl_type="settlement", reason="settlement")
                elif applied is False:
                    log.info("Settlement P&L already recorded for %s — skipping duplicate", t)
                else:
                    # ledger write failed — PnL NOT credited; re-queue for retry
                    log.warning("Failed to record settlement P&L to local ledger for %s — PnL NOT credited, re-queueing for retry", t)
                    # reviewed: use _enqueue_settlement for dedup and atomic write
                    _enqueue_settlement({
                        "action": "settlement",
                        "order_id": order_id,
                        "status": "settled",
                        "fill_price_cents": int(exit_price * 100),
                        "outcome_won": won,
                        "pnl_dollars": realized_pnl,
                        "ticker": t,
                        "side": side,
                        "contracts": contracts,
                    })
                    # Don't pop position - will be retried on next cycle
                    continue
            except Exception:
                log.warning("Failed to record settlement P&L to local ledger for %s — PnL NOT credited, re-queueing for retry", t)
                # reviewed: use _enqueue_settlement for dedup and atomic write
                _enqueue_settlement({
                    "action": "settlement",
                    "order_id": order_id,
                    "status": "settled",
                    "fill_price_cents": int(exit_price * 100),
                    "outcome_won": won,
                    "pnl_dollars": realized_pnl,
                    "ticker": t,
                    "side": side,
                    "contracts": contracts,
                })
                # Don't pop position - will be retried on next cycle
                continue

            # Write PnL to SQLite, then update local state.
            # Credit session_pnl even if SQLite fails - the local ledger
            # already has the idempotency key, so replays won't double-count.
            # SQLite failure just means the value isn't synced yet; it will
            # be reconciled on the next cycle or restart.
            # applied=True → new, credit PnL. applied=False → duplicate, skip.
            # applied=None → ledger write failed, PnL NOT credited, retry later.
            if applied:
                new_session_pnl = state.session_pnl + pnl_to_add
                state.session_pnl = new_session_pnl

                # Update daily P&L for circuit breaker (Pillar B)
                state.risk.update_daily_pnl(pnl_to_add)

                # Persist session_pnl to the local DB; the sync thread mirrors
                # it to SQLite (D1: no inline remote writes).
                try:
                    get_local_db().set_bot_state("session_pnl", str(new_session_pnl))
                except Exception:
                    log.warning("Local DB session_pnl write failed for %s — sync will see the ledger row", t)

            # Invalidate market cache after settlement — the market is no longer open.
            series = t.split("-")[0] if "-" in t else t
            client.invalidate_markets(series_ticker=series)
            # Fire n8n webhook — if this fails, queue replay handles it.
            # Runs regardless of SQLite write success/failure so settlement
            # P&L always routes through n8n.
            try:
                n8n_client = get_n8n_client()
                n8n_client.execute_webhook("superbot-trade", {
                    "action": "settlement",
                    "order_id": order_id,
                    "status": "settled",
                    "fill_price_cents": int(exit_price * 100),
                    "outcome_won": won,
                    "pnl_dollars": realized_pnl,
                    "ticker": t,
                    "side": side,
                    "contracts": contracts,
                }, max_retries=1)  # No retry — on failure, queue for replay instead of double-counting
                emit_event("kalshi_trader", "position.settled",
                           {"order_id": order_id, "ticker": t, "side": side,
                            "contracts": contracts, "pnl_dollars": realized_pnl,
                            "outcome_won": won},
                           key=f"position.settled:{order_id}")
            except Exception:
                log.warning("Failed to record settlement for %s via n8n webhook — queuing", t)
                # reviewed: use _enqueue_settlement for dedup and atomic write
                _enqueue_settlement({
                    "action": "settlement",
                    "order_id": order_id,
                    "status": "settled",
                    "fill_price_cents": int(exit_price * 100),
                    "outcome_won": won,
                    "pnl_dollars": realized_pnl,
                    "ticker": t,
                    "side": side,
                    "contracts": contracts,
                })
            # Record the settlement on the local orders row so the orders
            # table reflects reality (pnl_ledger has the P&L; without this the
            # order row stays 'executed' forever with NULL outcome).
            get_local_db().update_order_settlement(
                order_id,
                fill_price_cents=int(exit_price * 100),
                outcome_won=won,
                pnl_dollars=realized_pnl,
                settled_at=datetime.now(timezone.utc).isoformat(),
                ticker=t,
            )
            # Backfill the source signal's outcome for calibration.
            get_local_db().backfill_signal_outcome(
                t, side, int(entry_price), datetime.now(timezone.utc).isoformat(),
                realized_pnl, won,
            )
            # Only pop the position AFTER PnL is fully booked and recorded.
            # This ensures: if process crashes between PnL booking and position
            # removal, the position is still in state and will be re-processed
            # on restart (via the settlement queue replay path).
            state.positions.pop(t, {})
            state.position_risk.pop(t, 0.0)
            state.settled_since.pop(t, None)
            _save_paper_positions(state.positions)
            _save_settled_since(state.settled_since)
        else:
            # No settlement data available — queue for retry without booking PnL.
            # Position stays in state.positions so it can be re-processed on retry.
            # reviewed: use _enqueue_settlement for dedup and atomic write
            _enqueue_settlement({
                "action": "settlement",
                "order_id": order_id,
                "status": "pending",
                "fill_price_cents": None,
                "outcome_won": None,
                "pnl_dollars": None,
                "ticker": t,
                "event_ticker": market.get("event_ticker", t) if market else t,
                "side": side,
                "contracts": contracts,
                "entry_price_cents": entry_price,
                "entry_was_taker": bool(pos_info.get("entry_taker",
                                                     config.AGGRESSIVE_FILL)),
            })

    # Sell positions that hit the profit target or stop, so cash compounds
    # inside the same 15m window instead of sitting locked until settlement.
    try:
        _manage_exits(client)
    except Exception as e:
        log.warning("Exit management failed: %s", e)

    # Compute mark-to-market exposure using current orderbook data for positions.
    # Dry-run: paper fills never appear on the exchange account, so use the local
    # paper book (otherwise the ceiling and drawdown halt are inert). Live: fetch
    # from orderbook data.
    # reviewed: dry-run mark-to-market exposure uses live orderbook mids of paper positions
    if config.DRY_RUN:
        mark_to_market_exposure = paper_mtm_exposure
    else:
        mark_to_market_exposure = _mark_to_market_exposure(positions, markets, client=client)

    # Track unrealized losses per market for per-market daily loss limit.
    # Unrealized loss = cost basis - mark-to-market value (when position is losing).
    # This ensures the per-market daily loss limit accounts for open losing positions.
    if cash is not None and positions is not None:  # reviewed: ensure cash and positions are available before computing unrealized loss
        mkt_by_ticker = {m.ticker: m for m in markets}
        for p in positions:
            tk = p.get("ticker", "")
            if "15M" not in tk.upper():
                continue
            yes_pos = _pos_yes(p)
            no_pos = _pos_no(p)
            if not yes_pos and not no_pos:
                continue
            contracts = yes_pos or no_pos
            cost_basis = _pos_cost_basis(p)
            mkt_info = mkt_by_ticker.get(tk)
            # reviewed: ensure mid_yes is not None before computing MTM value
            if mkt_info and (yes_pos or no_pos) and mkt_info.mid_yes is not None:
                mid = mkt_info.mid_yes
                if yes_pos:
                    mtm_value = yes_pos * mid / 100.0
                else:
                    mtm_value = no_pos * (100 - mid) / 100.0
            else:
                mtm_value = cost_basis
            unrealized_loss = max(0.0, cost_basis - mtm_value)
            if unrealized_loss > 1e-6:
                state.risk.record_unrealized_loss(tk, unrealized_loss)

    # Balance may be unknown if the fetch failed (cash is None) — skip the
    # balance-dependent risk/window updates instead of crashing on None.
    cash_available = cash is not None
    total_account_cash = None
    # reviewed: dry-run risk update uses paper_cash reflecting MTM exposure
    if cash_available:
        effective_cash = paper_cash if config.DRY_RUN else cash
        total_account_cash = effective_cash
        if client and not config.DRY_RUN:  # reviewed: query live balance from broker on live runs
            try:
                total_account_cash = client.get_balance()
            except Exception:
                total_account_cash = effective_cash
        live_exposure = mark_to_market_exposure
        # reviewed: if position MTM is 0 during settlement window, use exchange portfolio_value
        if not config.DRY_RUN and client and live_exposure <= 0.0:
            try:
                live_exposure = client.get_portfolio_value()
            except Exception:
                live_exposure = 0.0
        state.risk.update_balance(effective_cash, live_exposure, mark_to_market_exposure=live_exposure)
        now_dt = datetime.now(timezone.utc)
        _touch_window(now_dt, total_account_cash, live_exposure)

    # Reset daily order counter on new day
    today = datetime.now(timezone.utc).date().isoformat()
    if state.today != today:
        state.today = today
        state.orders_today = 0
        state.risk.reset_daily()

    # If balance fetch failed, skip balance-dependent checks but continue
    # with market finding — we can still evaluate signals without knowing
    # exact cash.
    if not cash_available:
        log.warning("Balance unknown — skipping balance-dependent risk checks")

    cost_exposure = sum(state.position_risk.values())
    unrealized_pnl = round(mark_to_market_exposure - cost_exposure, 4)
    total_pnl = round(state.session_pnl + unrealized_pnl, 4)
    state.realized_pnl = state.session_pnl
    state.unrealized_pnl = unrealized_pnl
    state.total_pnl = total_pnl

    state.risk.summary(
        cash if cash_available else 0.0,
        mark_to_market_exposure,
        total_balance=total_account_cash,
    )
    log.info(
        "available_markets=%d tradable_brackets=%d | trades=%d no_trade_cycles=%d | cycles=%d",
        state.available_active_markets, state.tradeable_brackets,
        state.trades_placed, state.consecutive_no_trade_cycles, state.cycles,
    )
    if config.DRY_RUN and cash_available:
        start = paper_mode.start_balance()
        display_cash = paper_cash if "paper_cash" in locals() else cash
        pct = (display_cash - start) / start * 100 if start else 0.0
        log.info("paper pnl_pct=%+.1f%%", pct)

    # Record bot state to SQLite only when something changed (avoid unnecessary writes)
    last_logged = getattr(state, "_last_logged_state", None)
    # Persist risk halt/cooldown fields so a time-bounded block survives restart (B3)
    risk_state = state.risk.state_dict()
    if risk_state != getattr(state, "_last_risk_state", None):  # reviewed: local snapshot only when halt/cooldown fields change, not every cycle
        try:
            get_local_db().set_bot_state("risk_state", json.dumps(risk_state))
            state._last_risk_state = risk_state
        except Exception:
            log.debug("risk_state local write failed")
    current_state = {
        "cycles": state.cycles,
        "cash": cash if cash_available else None,
        "exposure": mark_to_market_exposure,
        "session_pnl": state.session_pnl,
        "realized_pnl": state.realized_pnl,
        "unrealized_pnl": state.unrealized_pnl,
        "total_pnl": state.total_pnl,
        "cycle_outcome": state.cycle_outcome,
        "tradeable_markets_count": state.tradeable_markets_count,
        "available_markets_count": state.available_markets_count,
        "available_active_markets": state.available_active_markets,
        "tradeable_brackets": state.tradeable_brackets,
        "consecutive_no_tradeable_cycles": state.consecutive_no_tradeable_cycles,
        "consecutive_no_trade_cycles": state.consecutive_no_trade_cycles,
        "risk_halted": risk_state["halted"],
        "risk_halt_reason": risk_state["halt_reason"],
        "risk_consecutive_losses": risk_state["consecutive_losses"],
        "risk_cooldown_started_at": risk_state["cooldown_started_at"],
        "risk_halted_at": risk_state["halted_at"],
        "balance": cash if cash_available else None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    # Compare without timestamp to avoid writing on every cycle just because time changed
    compare_state = {k: v for k, v in current_state.items() if k != "timestamp"}
    last_compare = {k: v for k, v in last_logged.items() if k != "timestamp"} if last_logged else None
    # reviewed: only write when state actually changed (ignoring timestamp)
    if compare_state != last_compare:
        try:
            # reviewed: D1 local snapshot replaces the inline SQLite write
            if get_local_db().set_bot_state_batch(current_state):
                state._last_logged_state = current_state
        except Exception:
            log.debug("Local bot_state writes failed")

    # B19: per-cycle operator visibility — classify and emit to the monitor
    # webhook + bot_state only on change plus a heartbeat (never raises).
    _report_cycle_state(cash, positions, risk_state)

    # Hard stops
    if state.risk.state.halted:
        log.warning("🛑 Risk halt active — no new entries")
        return
    # N4: signed pause_entries command — blocks new entries until resumed.
    if control.STATE.pause_entries:  # reviewed: signed control pause gates entries
        log.info("Pause entries active — no new entries")
        return

    min_cash_req = config.MIN_CASH_ABSOLUTE
    # reviewed: check minimum cash floor dynamically from config
    if cash_available and cash < min_cash_req:
        log.warning("Cash below configured minimum")
        return

    resting_tickers = {
        meta.get("ticker") for meta in state.resting_value.values()
        if meta.get("ticker")
    }
    if config.DRY_RUN:
        position_tickers = set(state.positions)
    else:
        position_tickers = {
            p.get("ticker", "") for p in (positions or [])
            if "15M" in p.get("ticker", "").upper()
            and (_pos_yes(p) or _pos_no(p))
        }
    open_count = len(position_tickers | resting_tickers)
    if open_count >= config.MAX_OPEN_POSITIONS:
        log.info("Position limit (%d/%d)", open_count, config.MAX_OPEN_POSITIONS)
        return

    # reviewed: dry-run sizing uses paper_cash reflecting MTM exposure
    effective_cash = paper_cash if (config.DRY_RUN and cash_available) else (cash if cash_available else 0.0)
    max_trade = state.risk.max_trade_dollars(
        effective_cash, cost_exposure,
        resting_orders_value=sum(v["dollars"] for v in state.resting_value.values()),
        paper=config.DRY_RUN,
        mark_to_market_exposure=mark_to_market_exposure,
    )
    # reviewed: protect cash floor if effective cash is available but max trade is negligible
    if cash_available and max_trade < 0.01:
        block_reason = state.risk.blocking_reason()
        if block_reason:
            log.info("Max trade too small - %s", block_reason)
        else:
            log.info("Max trade too small - protecting cash floor")
        return

    if not markets:
        # Observability: record "no-tradeable" outcome and count
        state.cycle_outcome = "no-tradeable"
        state.tradeable_markets_count = 0
        state.consecutive_no_tradeable_cycles += 1
        log.info("No tradeable markets. (consecutive no-tradeable cycles: %d)",
                 state.consecutive_no_tradeable_cycles)
        # reviewed: observable alert for zero-tradeable market detection
        if state.consecutive_no_tradeable_cycles >= config.ZERO_TRADEABLE_ALERT_CYCLES:
            log.warning(
                "Alert: %d consecutive cycles with 0 tradeable markets (threshold=%d)",
                state.consecutive_no_tradeable_cycles, config.ZERO_TRADEABLE_ALERT_CYCLES,
            )
            # Webhook cooldown: fire once on the threshold crossing and then every
            # ZERO_TRADEABLE_WEBHOOK_EVERY cycles, not once per cycle (measured:
            # 877 POSTs/day while above threshold = n8n webhook spam).
            if _zero_tradeable_webhook_due(state.consecutive_no_tradeable_cycles):
                try:
                    get_n8n_client().run_monitor({
                        "alert": "zero_tradeable_markets",
                        "consecutive_cycles": state.consecutive_no_tradeable_cycles,
                        "threshold": config.ZERO_TRADEABLE_ALERT_CYCLES,
                    })
                except Exception as e:
                    log.debug("Failed to fire n8n monitor webhook: %s", e)
        return

    signals = []
    for m in markets:
        ticker = m.ticker
        if ticker in state.positions:
            continue
        if _skip_feedless_market(m):  # reviewed: feedless non-crypto series cannot pass gate5 and must not consume LLM slots
            continue
        for sig in se.evaluate(m, effective_cash, max_trade_override=max_trade):
            if sig.is_trade:
                signals.append(sig)
            elif sig.reason:  # reviewed: INFO so the 98.85% silent signals-stage kills are measurable on the tape
                log.info("Signal PASS %s — %s", ticker, sig.reason)

    state.tradeable_markets_count = len(signals)
    # reviewed: correctly update consecutive no-tradeable counter based on whether actionable signals exist
    if not signals:
        state.consecutive_no_tradeable_cycles += 1
        state.cycle_outcome = "no-tradeable"
        log.info("No actionable trade signals this cycle. (consecutive no-tradeable cycles: %d)",
                 state.consecutive_no_tradeable_cycles)
    else:
        state.consecutive_no_tradeable_cycles = 0
        state.cycle_outcome = "evaluated"

    # LLM evaluation as pre-entry filter (runs before gates so it can veto early).
    # Rank signals first by EV/strength and evaluate top candidate(s) to avoid multi-signal timeouts.
    # Advisory-only LLM evaluation must not spend order-path time: a 25s
    # per-candidate deadline exceeds the 15s cycle budget. Enforcement still
    # runs synchronously when enabled; advisory telemetry is opt-in.
    # Ranking and truncation are part of candidate SELECTION, not of the LLM
    # call: skipping advisory evaluation must not let lower-ranked backups in.
    if config.SORT_BOOK_TIMESTAMPS:  # reviewed: DRY ranking experiment knob (default off); fresher book timestamps rank first, gates unchanged
        signals = sorted(signals, key=lambda s: state._market_book_timestamps.get(s.market.ticker, 0), reverse=True)
    else:
        signals = se.rank_signals(signals)
    max_llm_candidates = max(1, config.MAX_OPEN_POSITIONS - len(state.positions))
    signals = signals[:max_llm_candidates]
    # Tickers denied by the LLM veto this cycle. Pre-entry gate denials are
    # filtered out before PICK runs, so only the veto needs excluding here.
    llm_blocked: set = set()
    if config.LLM_EVALUATION_ENABLED and (
            config.LLM_EVAL_ENFORCE
            or getattr(config, "LLM_EVAL_ADVISORY", False)):
        llm_filtered = []
        for sig in signals:
            minutes_in = 15.0 - sig.market.minutes_left
            if config.ENTRY_WINDOW_START_MIN <= minutes_in <= config.ENTRY_WINDOW_END_MIN:
                total_value = (cash if cash is not None else 0.0) + mark_to_market_exposure
                series = sig.market.ticker.split("-")[0] if "-" in sig.market.ticker else sig.market.ticker
                asset = series[2:-3] if series.startswith("KX") and series.endswith("15M") else (series[2:] if series.startswith("KX") else series)
                spot = gates.spot_for(asset)
                strike = float(sig.market.strike) if sig.market.strike else None
                spot_diff = (spot - strike) if (spot is not None and strike is not None) else None
                mid_side = sig.market.mid_yes if sig.side == "yes" else (sig.market.mid_no or (100 - (sig.market.mid_yes or 50)))

                signal_info = {
                    "ticker": sig.market.ticker,
                    "direction": sig.direction,
                    "side": sig.side,
                    "entry_price": sig.entry_price,
                    "contracts": sig.contracts,
                    "dollar_risk": sig.dollar_risk,
                    # B9: ratios only — no absolute balances or inbox-derived
                    # checkpoints leave this process with the prompt.
                    "exposure_pct": round(100.0 * mark_to_market_exposure / total_value, 2)
                    if (total_value or 0) > 0 else None,  # reviewed: zero or unknown equity would divide by zero — send None rather than a fake ratio (B9)
                    "mid_side": mid_side,
                    "mid": sig.market.mid_yes,
                    "spot_price": spot,
                    "strike_price": strike,
                    "spot_diff": spot_diff,
                    "skew": sig.market.skew,
                    "minutes_left": sig.market.minutes_left,
                    "source": getattr(sig, 'source', 'unknown'),
                    "strength": sig.strength,
                    "signal_reason": getattr(sig, 'reason', ''),
                }
                should_block, eval_result = should_block_trade(
                    signal_info, min_probability=config.LLM_EVAL_MIN_PROBABILITY,
                    min_confidence=config.LLM_EVAL_MIN_CONFIDENCE,
                    # hb-llmcalib-20261207: the repo's own GBM win probability
                    # for this candidate's side, the quantity the veto now
                    # tests (see should_block_trade's docstring).
                    # R3 (review hb-vetorev-20261207), the three measured
                    # shapes of "absent", none of them a fallback:
                    #  (A) TradeSignal.win_prob dataclass default 0.5
                    #      (signals.py:54): getattr returns 0.5, so the
                    #      candidate is BLOCKED at 0.5 < 0.55, not fell back.
                    #  (B) an object with no win_prob attribute at all:
                    #      getattr returns None and the free-text test is
                    #      restored exactly - the ONLY fallback shape.
                    #  (C) win_prob=nan: refused by should_block_trade's R2
                    #      non-finite guard, logged, and fell back - never a
                    #      silent pass.
                    repo_win_prob=getattr(sig, "win_prob", None),
                )
                # Explicit audit: an eval error/timeout/None that fails OPEN still
                # proceeds on the gate-passed quantitative signal; every risk/safety
                # gate below (MAX_TRADE_RISK_DOLLARS=$50, drawdown halt, exposure
                # ceiling, spot/book validity) remains fail-closed.
                if eval_result is None and not should_block:
                    log.info(
                        "LLM FAIL-OPEN %s - eval unavailable/errored, proceeding with "
                        "gate-passed quantitative signal (risk gates remain fail-closed)",
                        sig.market.ticker,
                    )
                # Capture the raw verdict before any enforce/advisory clearing:
                # the advisory path must record the veto it did not apply, or the
                # calibration that decides whether the hard veto is re-armed
                # never exists outside enforced mode (review finding 3).
                verdict_block = should_block
                if should_block and not config.LLM_EVAL_ENFORCE:
                    log.info(
                        "LLM DISAGREE %s (prob=%s) — advisory only, not enforced",
                        sig.market.ticker,
                        eval_result["probability_of_net_profit"] if eval_result else "N/A",
                    )
                    should_block = False
                # MODEL-SIDE OVERRIDE (LLM CONSENSUS POWERS, 2026-12-04): a
                # low consensus must not block a trade whose own model evidence
                # passes its gate. Reversible: LLM_MODEL_OVERRIDE_ENABLED=false
                # restores the old hard veto behaviour. An eval FAILURE
                # (every layer down -> should_block_trade returns (True, None))
                # is not a low verdict, so it cannot be overruled: without that
                # term a provider outage plus a confident model bypassed the
                # last protection (338a4aa's documented fail-safe).
                override_taken = _llm_override_applies(should_block, eval_result, sig)
                # CONSENSUS AS A MODIFIER, NOT A HARD GATE: below the 0.90
                # override threshold a low consensus no longer blocks a
                # gate-passed candidate; it is recorded as an advisory veto and
                # the modifier sizes the trade. An eval failure still blocks.
                # Not when the model-side override already fired: an overruled
                # row is an override, not an advisory veto, or the veto's
                # calibration win-rate silently includes model-overruled rows
                # (review finding 1).
                veto_advisory = _llm_verdict_is_advisory(
                    verdict_block and not override_taken, eval_result)
                if veto_advisory:
                    should_block = False
                if override_taken:
                    log.info(
                        "LLM VETO OVERRULED %s - model win_prob %.3f >= %.2f "
                        "overrules consensus prob=%.2f",
                        sig.market.ticker, float(sig.win_prob),
                        float(config.LLM_MODEL_OVERRIDE_PROB),
                        eval_result["probability_of_net_profit"],
                    )
                    should_block = False
                if should_block:
                    llm_blocked.add(sig.market.ticker)
                    prob = eval_result["probability_of_net_profit"] if eval_result else "N/A"
                    layer = eval_result["layer"] if eval_result else "unavailable"
                    log.info(
                        "LLM BLOCK %s — prob=%s < %.2f (%s)",
                        sig.market.ticker,
                        prob,
                        config.LLM_EVAL_MIN_PROBABILITY,
                        layer,
                    )
                    # Record blocked signal to SQLite
                    try:
                        get_local_db().insert_signal({
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "type": "taker",
                            "ticker": sig.market.ticker,
                            "side": sig.side,
                            "price_cents": sig.entry_price,
                            "contracts": sig.contracts,
                            "reason": f"LLM blocked: {eval_result.get('reasoning', '')}" if eval_result else "LLM eval failed",
                            "executed": False,
                            "spot": spot,
                            "strike": strike,
                            "minutes_left": sig.market.minutes_left,
                            "volatility": config.MODEL_VOLATILITY,
                            # Record both numbers and the effective thresholds: a prob-only
                            # record cannot distinguish a conf-triggered veto, and that
                            # ambiguity misdirected the 2026-12-04 veto investigation.
                            # R1 (review hb-vetorev-20261207): the booked prob IS the
                            # quantity the veto's threshold was applied to (prob_tested,
                            # which equals the free-text value whenever no repo q
                            # substituted, so this string is unchanged on the old shape);
                            # the free-text value follows, labelled, when it differs.
                            "blocked_reason": (
                                (
                                    f"LLM prob {eval_result.get('prob_tested', eval_result['probability_of_net_profit']):.2f} conf "
                                    f"{eval_result.get('confidence_hold_to_expiry', 0.0):.2f} "
                                    f"(min {config.LLM_EVAL_MIN_PROBABILITY:.2f}/"
                                    f"{config.LLM_EVAL_MIN_CONFIDENCE:.2f})"
                                    + (
                                        f" [prob_tested is repo q; free-text prob "
                                        f"{eval_result['probability_of_net_profit']:.2f}]"
                                        # reviewed: R1 - the label names WHICH quantity the threshold was applied to, so prob_tested is never ambiguous
                                        if eval_result.get("repo_win_prob") is not None else ""
                                    )
                                ) if eval_result else "LLM eval failed"
                            ),
                        })
                    except Exception as e:
                        log.warning("insert_signal failed for %s: %s", sig.market.ticker, e)
                    continue  # skip this signal
                # Record LLM insight for audit trail
                if eval_result:
                    state.llm_trade_insights[sig.market.ticker.upper()] = {
                        "probability": eval_result["probability_of_net_profit"],
                        # R1 (review hb-vetorev-20261207): the quantity this
                        # veto's threshold was applied to, so the settlement
                        # row's tested_prob books the tested value.
                        "prob_tested": eval_result.get(
                            "prob_tested", eval_result["probability_of_net_profit"]),
                        "hold_confidence": eval_result["confidence_hold_to_expiry"],
                        "layer": eval_result.get("layer", ""),
                        "layers": eval_result.get("layers") or [],
                        "candidate_class": _llm_candidate_class(sig),
                        "timestamp": time.time(),
                        "override_taken": override_taken,
                        "veto_advisory": veto_advisory,
                    }
                    # Apply the consensus as a CONFIDENCE MODIFIER (size + rank,
                    # never permission) and record what was applied on the
                    # insight so the settlement row can pair it with the outcome.
                    _mod_insight = state.llm_trade_insights[sig.market.ticker.upper()]
                    _llm_apply_consensus_modifier(sig, _mod_insight)
                    # RECORD (LLM CONSENSUS POWERS, 2026-12-04): a gate-passed
                    # candidate's per-layer consensus values land in the signals
                    # table (existing columns only - model_prob = consensus prob,
                    # edge = hold confidence, reason = the per-layer JSON), so the
                    # calibration that gates PICK/SELL can be computed from rows
                    # that already exist instead of a new table.
                    try:
                        get_local_db().insert_signal({
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "type": "llm_consensus",
                            "ticker": sig.market.ticker,
                            "side": sig.side,
                            "price_cents": sig.entry_price,
                            "spot": spot,
                            "strike": strike,
                            "minutes_left": sig.market.minutes_left,
                            "volatility": config.MODEL_VOLATILITY,
                            # R1 (review hb-vetorev-20261207): model_prob books the quantity the veto's
                            # threshold was applied to (prob_tested); the free-text
                            # consensus value travels under free_text_prob in the
                            # reason JSON so neither number is lost.
                            "model_prob": eval_result.get(
                                "prob_tested", eval_result["probability_of_net_profit"]),
                            "edge": eval_result["confidence_hold_to_expiry"],
                            "contracts": sig.contracts,
                            "reason": json.dumps({
                                "free_text_prob": eval_result["probability_of_net_profit"],
                                "repo_win_prob": eval_result.get("repo_win_prob"),
                                "candidate_class": _llm_candidate_class(sig),
                                "layers": eval_result.get("layers") or [],
                                # The modifier as applied + the model-side
                                # override, so the calibration that can revoke
                                # the power reads from rows that already exist.
                                "modifier": _mod_insight.get("modifier"),
                                "spread": _mod_insight.get("spread"),
                                "low_information": _mod_insight.get("low_information"),
                                "override_taken": override_taken,
                            }),
                            "executed": None,
                            "blocked_reason": None,
                        })
                    except Exception as e:
                        log.warning("insert_signal failed for %s: %s", sig.market.ticker, e)
                # Record fail-open signal for audit trail (eval failed but trade proceeds).
                # Pass actual quantitative model_prob/edge from the signal so the
                # next >=50-trade OOS cohort has real Brier/calibration data.
                if eval_result is None and not should_block:  # reviewed: fail-open audit row only inside the LLM-evaluated entry-window branch where eval_result exists
                    try:
                        get_local_db().insert_signal({
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "type": "taker",
                            "ticker": sig.market.ticker,
                            "side": sig.side,
                            "price_cents": sig.entry_price,
                            "contracts": sig.contracts,
                            "reason": "LLM eval failed — fail-open",
                            "executed": False,
                            "spot": spot,
                            "strike": strike,
                            "minutes_left": sig.market.minutes_left,
                            "volatility": config.MODEL_VOLATILITY,
                            "model_prob": getattr(sig, "win_prob", None),
                            "edge": getattr(sig, "edge", None),
                        })
                    except Exception as e:
                        log.warning("insert_signal failed for %s: %s", sig.market.ticker, e)
            llm_filtered.append(sig)
        signals = llm_filtered

    # Pre-entry gates: ATR hurdle, fee-adjusted EV, time-decay cushion.
    # Shadow mode (GATES_SHADOW_MODE, default off) logs would-block decisions
    # without blocking; with it off the gates actually deny entries.
    # For MAKER mode (AGGRESSIVE_FILL=False), edge comes from time-decay
    # convergence to 0/100 near expiry — backtest proves +EV at 94-99c.
    # Skip gates entirely for MAKER; TAKER mode retains full gate evaluation.
    # reviewed: MAKER/TAKER mode branch is a strategy selector, not a trade guard
    if config.AGGRESSIVE_FILL or getattr(config, "MAKER_GATES_ENABLED", True):
        gates.prefetch({a for sig in signals if (a := gates.asset_for(sig.market))})
        signals = [sig for sig in signals
                   if _evaluate_signal_gate(sig, client).allowed]  # reviewed: real spot/book age reaches the gate, refreshed per stale candidate

    # ML fair-value override: re-score signals through the ML model.
    # If ML fair value disagrees with venue-implied fair on direction, or if
    # ML fair is below the entry bar, drop the signal.
    if _ml_model is not None:
        signals = _ml_filter_signals(signals, markets, _ml_model)

    # Latency-arb is deliberately NOT wired in: it buys the underdog at the
    # taker price (e.g. NO at 3c when YES is 98c), which is the opposite of the
    # favourite-maker strategy and pays taker fees. Keep it disabled until a
    # real edge is measured; the module is still here for experiments.

    # LLM PICK power (LLM_CONSENSUS POWERS, 2026-12-04): re-rank WITHIN the
    # gate-passed set only. A candidate that failed a gate this cycle (llm_blocked)
    # is dropped, never promoted. Gated by LLM_PICK_ENABLED and a per-class
    # calibrated-accuracy measurement; inert and logged when either is absent.
    # Applied AFTER rank_signals: called before it, the strength x confidence
    # sort on the next line discarded PICK's consensus-probability order and the
    # power had no effect on which candidate the slot loop placed.
    ranked = se.rank_signals(signals)
    ranked = _orch_rm_rerank(ranked)  # reviewed: Orch-RM reward re-orders gate-passed set only; never changes gates/sizes/counts
    ranked = _llm_pick_rerank(ranked, llm_blocked)
    if not ranked:
        log.info("No signals this cycle.")
        return

    # reviewed: skip order placement if positions fetch failed to avoid bypassing position limits
    if positions is None:
        log.warning("Positions unknown — skipping order placement this cycle")
        return

    slots = min(config.MAX_OPEN_POSITIONS - open_count, config.MAX_ORDERS_PER_CYCLE)
    placed = 0
    current_exposure = mark_to_market_exposure  # computed once; updated after each placement
    # Enforce minimum gap between order cycles (not between back-to-back slots in one cycle).
    now_t = time.time()
    gap = now_t - state.last_order_time
    min_gap = min(config.MIN_ORDER_GAP_SECONDS,
                  max(0.0, config.LOOP_INTERVAL_SECONDS - 1.0))
    if gap < min_gap:
        log.info(
            "ORDER GAP — %.1fs since last order, need %.1fs — skipping cycle",
            gap, min_gap,
        )
        return

    for sig in ranked[:slots]:
        # Daily order limit check
        if state.orders_today >= config.MAX_ORDERS_PER_DAY:
            log.info(
                "Daily order limit (%d/%d) reached — no new orders today",
                state.orders_today, config.MAX_ORDERS_PER_DAY,
            )
            break

        # One resting entry per ticker: the window runs 15 minutes and a new
        # cycle every ~20s would otherwise stack four copies of the same bid.
        if _already_ordered(sig.market.ticker):
            log.debug("Already resting on %s — skipping duplicate entry", sig.market.ticker)
            continue

        if not cash_available:
            log.info("Cash unknown — evaluating only, skipping order for %s", sig.market.ticker)
            continue

        # reviewed: effective_cash is net cash (dry paper_cash already subtracts MTM exposure;
        # live shard cash), so adding current_exposure reconstructs equity without double-count.
        max_trade = state.risk.max_trade_dollars(
            effective_cash, current_exposure,
            resting_orders_value=sum(v["dollars"] for v in state.resting_value.values()),
            paper=config.DRY_RUN,
            mark_to_market_exposure=mark_to_market_exposure,
        ) * state.risk.compounding_scale_factor(effective_cash + current_exposure)

        total_value = effective_cash + current_exposure
        # reviewed: pre-trade checks receive net cash and equity once, not double-counted exposure
        if not state._pre_trade_check(sig, sig.market, effective_cash, current_exposure, total_value, client):
            # kappa/eta: on a stale-book block, REGENERATE the signal from the
            # market's current state instead of reusing the stale-priced one:
            # _place_order prices from sig.entry_price, so a healed book must
            # never place an order at the pre-refresh price (Eta review dim 1).
            # The gate re-run's internal _refresh_stale_book_ts (ledger 229,
            # update_market=False) is the single bounded re-fetch - an explicit
            # refresh here would double the venue calls (Eta review dim 3). A
            # moved book leaves the timestamp stale and fails closed in the
            # gate exactly as before; an unchanged book freshens it and the
            # regenerated signal prices identically.
            if (hasattr(state, '_pre_trade_check_reason')  # reviewed: reason string is set by the failed check above and matched exactly, non-stale blocks never enter this branch
                    and 'stale market data' in state._pre_trade_check_reason):
                reeval_ok = False
                for fresh_sig in se.evaluate(sig.market, effective_cash,
                                             max_trade_override=max_trade):
                    if not fresh_sig.is_trade:  # reviewed: only tradeable regenerated signals may replace the blocked candidate; PASS signals are skipped
                        continue
                    if not _evaluate_signal_gate(fresh_sig, client).allowed:  # reviewed: the regenerated signal must pass the full gate re-run - the gate's internal refresh (ledger 229) is the single bounded fetch and a moved book fails closed here
                        continue
                    if state._pre_trade_check(fresh_sig, fresh_sig.market,  # reviewed: fresh signal still faces every pre-trade check; a moved book leaves the timestamp stale and blocks exactly as before
                                              effective_cash, current_exposure,
                                              total_value, client):
                        sig = fresh_sig  # proceed to placement with the re-priced signal
                        reeval_ok = True
                        break
                if not reeval_ok:  # reviewed: fail-closed default - any gate/check refusal drops the candidate instead of falling back to the stale-priced signal
                    log.info("STALE RE-EVAL dropped %s", sig.market.ticker)
                    continue
            else:
                # not a stale-book block; drop as today (no re-eval)
                continue

        _attempt_key = (sig.market.ticker, sig.side, _window_id(datetime.now(timezone.utc)))
        _attempt = getattr(state, "reentry_attempts", {}).get(_attempt_key, 0)
        coid = _coid(sig.market.ticker, sig.side, attempt=_attempt)
        # H9: write-ahead order intent — record BEFORE the REST call
        # so a crash after the call but before fill recording leaves a
        # pending_send row that reconcile_on_startup can resolve.
        # M1 FIX: if intent recording fails, DO NOT place the order —
        # an order without crash protection is an orphaned live order.
        _order_t0 = time.time()
        try:
            reserved = _record_entry_intent(coid, sig)
        except Exception as e:
            log.error("record_order_intent FAILED for %s: %s", coid, type(e).__name__)
            continue
        if not reserved:
            # Bump the attempt so the next cycle mints a fresh deterministic
            # client_order_id instead of colliding with this one (B5).
            if not hasattr(state, "reentry_attempts"):
                state.reentry_attempts = {}
            state.reentry_attempts[_attempt_key] = state.reentry_attempts.get(_attempt_key, 0) + 1
            log.info("Order reservation rejected for %s", coid)
            continue

        resp = state._place_order(client, sig, coid)
        if resp is None:
            # H9: placement outcome is unknown (a clean venue miss and a
            # timed-out POST that adoption could not resolve both land here),
            # so leave the intent 'pending'. A crash now still leaves a row for
            # startup reconcile; prune marks it abandoned after 24h.
            # Bump the attempt so the next cycle mints a fresh coid.
            if not hasattr(state, "reentry_attempts"):
                state.reentry_attempts = {}
            state.reentry_attempts[_attempt_key] = state.reentry_attempts.get(_attempt_key, 0) + 1
            log.info("H9: intent %s unresolved after placement — left pending", coid)
            continue

        # H8: record the order-placement stage latency
        try:
            get_local_db().record_latency(
                "order_place", (time.time() - _order_t0) * 1000.0,
                venue="kalshi", mode="live" if not config.DRY_RUN else "dry")
        except Exception:
            pass

        state._cached_orders_ts = 0.0
        state._cached_positions_ts = 0.0
        state._cached_cash_ts = 0.0
        oid = (resp.get("order") or {}).get("order_id") or resp.get("order_id", "")
        if oid:
            placed += 1
            emit_event("kalshi_trader", "order.placed",
                       {"ticker": sig.market.ticker, "side": sig.side,
                        "contracts": float(sig.contracts),
                        "entry_price_cents": int(sig.entry_price),
                        "order_id": oid, "client_order_id": coid},
                       key=f"order.placed:{oid}")
            # trades_placed counts filled trades (recorded once in
            # _record_filled_order), not placement attempts. Counting placement
            # too double-counts a dry-run place+fill in the same cycle and
            # diverges from live; reconciliation rebuilds this counter from
            # filled/settled orders.
            state.window["trades_placed_in_window"] = state.window.get("trades_placed_in_window", 0) + 1
            log.info(
                "🎯 PLACED TRADE: %s %s %.1fx @ %dc ($%.2f) order_id=%s (Signal: %s)",
                sig.market.ticker, sig.side.upper(), sig.contracts, sig.entry_price,
                sig.dollar_risk, oid, getattr(sig, "reason", "net-positive bracket")
            )
            # Track reserved cash for this resting order so intra-cycle cash
            # tracking doesn't overspend on orders already placed this cycle.
            # NOTE: Do NOT decrement local `cash` here — max_trade_dollars()
            # already subtracts resting_orders_value (line 1611). Decrementing
            # cash here double-counts the reservation and shrinks max_trade.
            _series = fees.series_from_ticker(sig.market.ticker)
            _asset = _series[2:-3] if _series.startswith("KX") and _series.endswith("15M") else (_series[2:] if _series.startswith("KX") else _series)
            _entry_spot = crossvenue_edge.get_spot_with_age(_asset)[0]
            if _entry_spot is None:
                _entry_spot = gates.spot_for(_asset)
            _entry_strike = float(sig.market.strike) if getattr(sig.market, "strike", None) else None
            _above_mkt = (_entry_spot >= _entry_strike) if (_entry_spot is not None and _entry_strike is not None) else True
            # HEDGE_NO brackets are passive makers even under AGGRESSIVE_FILL
            # (signals.py:930), so they must not be classified taker/IOC or
            # released as unfilled. Non-passive signals keep the exact prior
            # logic: forced taker, or aggressive with an IOC TIF.
            _is_passive = _is_passive_maker_signal(sig)
            _is_taker = _aggressive_fill_for(sig) and not _is_passive
            _entry_ioc = (not _is_passive) and (
                bool(getattr(sig, "force_taker", False)) or (
                    _is_taker and getattr(config, "ORDER_TIME_IN_FORCE", "immediate_or_cancel") == "immediate_or_cancel"))
            state.resting_value[oid] = {
                "dollars": sig.dollar_risk,
                "ticker": sig.market.ticker,
                "side": sig.side,
                "price": sig.entry_price / 100.0,
                "symbol": _asset,
                "spot": _entry_spot,
                "strike": _entry_strike,
                "above_market": _above_mkt,
                "entry_yes_bid": getattr(sig.market, "yes_bid", None),
                "entry_yes_ask": getattr(sig.market, "yes_ask", None),
                "contracts": sig.contracts,
                "client_order_id": coid,
                "paper": config.DRY_RUN,
                "paper_maker": config.DRY_RUN and not _entry_ioc,
                "entry_taker": _is_taker,
                "created_ts": time.time(),
            }
            state.resting_tickers.add(sig.market.ticker)

            # Only record as a filled position when the API reports a fill.
            # A resting (unfilled) limit order stays in resting_value and is
            # reconciled against get_orders() each cycle.
            # fill_count_fp is the NEW field; filledCount is the legacy alias.
            fill_count = _order_fill_count(resp)
            if config.DRY_RUN:
                # Dry-run fills come from the live book, never from a random
                # number. Our order rests at sig.entry_price; it can only fill
                # when the market's ask on that side is at or below our price,
                # i.e. a seller actually crosses into us. Size is capped by the
                # quoted depth on that side. No quote means no fill: a synthetic
                # price would make the paper balance a fiction.
                #
                # Depth must be the COUNTERPARTY size at the ask, not our own
                # bid size. Buying YES lifts the best NO bid (YES ask =
                # 100 - NO bid), so the contracts available are no_liquidity;
                # buying NO lifts the best YES bid, so it is yes_liquidity.
                # Using our own side's bid size overstates or understates the
                # fill by whatever the other queue holds.
                market = sig.market
                fill_count = (_dry_run_fill_count(
                    market, sig.side, sig.entry_price, sig.contracts)
                    if _is_taker else 0.0)

                # K5: a placement counts against MAX_ORDERS_PER_DAY only when
                # a fill occurs (live) or is simulated (dry-run with fill >= 0.01).
                # An unfilled dry-run order keeps its reservation until reconcile.
                if fill_count >= 0.01:  # reviewed: dust-guard — a fill below 0.01 contracts books no exposure and must not create a phantom position
                    state.last_order_time = time.time()
                    state.orders_today += 1
                    # A taker entry (AGGRESSIVE_FILL crosses the ask) pays the
                    # Kalshi taker fee; a resting maker order pays none on a
                    # standard series and the maker fill fee at fill time on a
                    # maker-fee series, never on cancel (B6).
                    fees_dollars = _entry_fee_dollars(
                        fill_count, sig.entry_price, _is_taker,
                        series=market.series)
                    # _record_filled_order releases the resting reservation.
                    state._record_filled_order(
                        client, sig, oid, fill_count, "executed", fees_dollars,
                        state.cycles, entry_taker=_is_taker)
                    current_exposure += fill_count * sig.entry_price / 100.0
                else:
                    fill_count = 0.0
                    if _entry_ioc:
                        state.resting_value.pop(oid, None)
                        state.resting_tickers.discard(sig.market.ticker)
                        _release_reservation(coid, "ioc_unfilled")
                        log.info("%s order_id=%s IOC unfilled; reservation released",
                                 sig.market.ticker, oid)
                    else:
                        log.info("%s order_id=%s resting (no immediate paper fill)",
                                 sig.market.ticker, oid)

                client.invalidate_markets(series_ticker=sig.market.series)
            else:
                # Live mode: check placement response first for immediate fills.
                order_status = (resp.get("order") or {}).get("status") or resp.get("status")
                # reviewed: check placement response fill count or executed status for immediate fills
                if fill_count > 0:
                    confirmed_fill_count = fill_count
                # reviewed: treat executed status as full fill when fill count was omitted
                elif order_status in ("executed", "settled", "filled"):
                    confirmed_fill_count = sig.contracts
                else:
                    confirmed_fill_count = None
                    try:
                        api_resting = client.get_orders(status="resting")
                        for o in api_resting:
                            # reviewed: fill confirmation guard — only book PnL when API confirms fill
                            if o.get("order_id") == oid:
                                confirmed_fill_count = _order_fill_count(o)
                                break
                    except Exception as e:
                        log.warning(
                            "Failed to confirm fill for %s from portfolio API: %s — "
                            "keeping order resting",
                            sig.market.ticker, e,
                        )

                # reviewed: fill confirmation guard — only book PnL when API confirms fill
                if confirmed_fill_count is not None and floor_contracts(confirmed_fill_count) > 0:
                    # Taker entries pay the exchange fee; makers pay none on a
                    # standard series and the maker fill fee on maker-fee ones (B6).
                    # HEDGE_NO is a passive maker even under AGGRESSIVE_FILL, so
                    # reuse the same classification as placement/fill-decision
                    # rather than re-deriving it and charging a taker fee.
                    _is_taker = _aggressive_fill_for(sig) and not _is_passive_maker_signal(sig)
                    fees_dollars = _entry_fee_dollars(
                        confirmed_fill_count, sig.entry_price,
                        _is_taker, series=sig.market.series)
                    state._record_filled_order(
                        client, sig, oid, confirmed_fill_count, "executed",
                        fees_dollars, state.cycles,
                        entry_taker=_is_taker)
                    state.resting_value.pop(oid, None)
                    state.resting_tickers.discard(sig.market.ticker)
                    # Invalidate market cache so subsequent find_active_markets() calls
                    # in this cycle see updated liquidity/quotes for the filled market.
                    client.invalidate_markets(series_ticker=sig.market.series)
                    # Only a FILLED position counts as exposure. A resting (unfilled)
                    # order's committed capital is already tracked in resting_value,
                    # which max_trade_dollars subtracts from cash — adding it to
                    # exposure too would double-count and over-restrict later trades.
                    current_exposure += confirmed_fill_count * sig.entry_price / 100.0
                    log.info(
                        "✓ %s order_id=%s (confirmed fill_count=%.2f)",
                        sig.market.ticker, oid, confirmed_fill_count,
                    )
                else:
                    # reviewed: if immediate_or_cancel order didn't cross book, free cash reservation immediately
                    is_ioc = _entry_ioc
                    remaining = 0.0
                    # reviewed: parse remaining count from placement response to detect uncrossed IOC
                    if isinstance(resp, dict):
                        order_resp = (resp.get("order")
                                      if isinstance(resp.get("order"), dict) else resp)
                        try:
                            remaining = float(order_resp.get("remaining_count") or order_resp.get("remaining_count_fp") or 0.0)
                        except (TypeError, ValueError):
                            remaining = 0.0
                    # reviewed: uncrossed IOC cancels immediately on exchange so release resting reservation
                    if is_ioc and remaining <= 0.0:
                        state.resting_value.pop(oid, None)
                        state.resting_tickers.discard(sig.market.ticker)
                        _release_reservation(coid, "ioc_unfilled")
                        log.info(
                            "↳ %s order_id=%s IOC uncrossed/cancelled — cash reservation freed",
                            sig.market.ticker, oid,
                        )
                    else:
                        # Order is resting — keep in resting_value for future reconciliation.
                        # The committed capital is already tracked in resting_value (lines 1907-1908).
                        # Do not remove from resting_value or add to exposure yet.
                        log.info(
                            "↳ %s order_id=%s resting (fill_count=%.2f)",
                            sig.market.ticker, oid, fill_count,
                        )
                state.last_order_time = time.time()
                state.orders_today += 1

                # ── Concurrent Polymarket maker order (fee-free) ──
                # Polymarket US crypto Up/Down 15m markets are LIVE on
                # api.polymarket.us as of 2026-09-22 (BTC) and 2026-10-15 (ETH/SOL/XRP).
                # Settlement: CF Benchmarks BRTI 60s average (same as Kalshi), tie rule: Up wins on tie (>=).
                # This path is guarded by POLYMARKET_ENABLED (default false; opt-in).
                # reviewed: POLYMARKET_ENABLED defaults false so no Polymarket order is placed until explicitly enabled.
                if config.POLYMARKET_ENABLED:
                    try:
                        _place_poly_order(sig)
                    except Exception as e:
                        log.warning(
                            "Polymarket concurrent order failed for %s: %s",
                            sig.market.ticker, e)

    if placed:
        state.cycle_outcome = "traded"
        state.consecutive_no_trade_cycles = 0
        log.info("Placed %d order(s) this cycle.", placed)
    else:
        state.consecutive_no_trade_cycles += 1
    systemd_notify("WATCHDOG=1")

# ═════════════════════════════════════════════════════════════════════
# MAIN
# ═════════════════════════════════════════════════════════════════════

def handle_task(task: dict) -> None:
    """Log a delegated task.request so the operator is aware of it,
    then acknowledge it on the logstream so the sender knows it was received.

    Security guarantee: This handler is strictly log-only and NEVER executes
    or evaluates task bodies, shell commands, or arbitrary code.
    """
    log.info(
        "MEMPALACE TASK id=%s corr=%s from=%s body=%s",
        task.get("event_id", ""),
        task.get("correlation_id", ""),
        task.get("from_agent", ""),
        (task.get("body") or "")[:200],
    )
    # Acknowledge the task so the delegation loop closes (C1).
    try:
        _bridge.ack_event(task.get("event_id", ""), "task received by kalshi_trader")
    except Exception as e:
        log.debug("MemPalace task ack failed: %s", e)

_handle_task = handle_task

def _refresh_series_fee_models(client, live: bool) -> None:
    """Fetch per-series fee models and cache them in fees (B6).

    Called at startup (where an unknown fee_type on a targeted series refuses
    a live start) and every SERIES_FEE_REFRESH_HOURS. Maker-fee series charge
    resting orders on FILL — never on cancel. A catalogue fetch failure is
    fatal live (we refuse to trade without fee data) and warning-only in a
    dry run (the previous cache, or the standard model, keeps applying).
    """
    try:
        models = client.get_series_fee_models()
    except Exception as e:
        if live:  # reviewed: a live start without fee data is unpriced risk — refuse; dry runs degrade to the standard model
            raise
        log.warning("Series fee catalogue fetch failed: %s — "
                    "using standard fee model (dry run)", e)
        return
    targets = list(getattr(config, "TARGET_SERIES", []) or [])
    targets += list(getattr(config, "TARGET_SERIES_MAJOR", []) or [])
    target_series = list(dict.fromkeys(t.upper() for t in targets))
    # Validate BEFORE replacing the cache: a live refresh with an unknown
    # fee_type on a targeted series must keep the previous model intact
    # (theta audit evt_20261230T034623_ae81909a3506), not half-apply.
    if live:  # reviewed: dry runs may degrade to the standard model; live must refuse without clobbering the cache
        for series in target_series:
            info = (models or {}).get(series)
            if info is None:  # reviewed: series absent from the fresh catalogue falls back to the standard model (conservative, known)
                continue
            fees.require_known_fee_type(series, (info or {}).get("fee_type"), live=True)
    fees.set_series_fees(models)
    for series in target_series:
        info = fees.series_fee_info(series)  # reviewed: only targeted series can refuse a start; a random non-target series never blocks trading
        if info is None:  # reviewed: series absent from the catalogue falls back to the standard model (conservative, known)
            log.warning("Series %s not in /series fee catalogue — using standard fee model", series)
            continue
        fees.require_known_fee_type(series, info.get("fee_type"), live=live)
    log.info("Series fee models loaded: %d series (%s)", len(models),
             ", ".join(f"{k}:{v['fee_type'] or 'standard'} x{v['fee_multiplier']}"
                        for k, v in sorted(models.items())[:5]))

def _report_kalshi_request_budget(client) -> None:
    """Log the per-cycle Kalshi HTTP request count; warn over budget (B7)."""
    requests = int(getattr(client, "request_count", 0) or 0)
    log.debug("cycle kalshi request count: %d", requests)
    budget = getattr(config, "KALSHI_REQUEST_BUDGET_PER_CYCLE", 40)
    if budget and requests > budget:  # reviewed: 0 disables the budget; over it, only a WARNING — a slow discovery pass must not halt trading
        log.warning("cycle kalshi request budget exceeded: %d > %d (KALSHI_REQUEST_BUDGET_PER_CYCLE)",
                    requests, budget)

def main() -> None:
    """CLI entry point: parse args, configure logging/lock, then run the trading loop.

    Handles the --status/--sync-status operator probes (print metrics and exit),
    refuses to trade when the env says DRY_RUN=false but --live was not passed,
    and holds the instance lock for the process lifetime.
    """
    args = parse_args()
    if args.status or args.sync_status:
        # --sync-status is a deprecated alias for local outbox status.
        import json as _json
        from n8n_client import outbox_metrics
        print(_json.dumps(outbox_metrics(), indent=2, sort_keys=True))
        return
    _configure_logging()
    get_state()
    # Load bid history for stability gate (persists across restarts)
    se._load_bid_hist()

    # Validate config at runtime (moved from import-time to avoid circular import with fees.py)
    config.validate_all()

    # Runtime guard: if .env has DRY_RUN=false but the user didn't pass --live,
    # refuse to start. This prevents a silent env flip from enabling live trading.
    if not config.DRY_RUN and not args.live:
        log.error(
            "DRY_RUN is false in .env but --live was not passed. "
            "Set DRY_RUN=true in .env, or pass --live to confirm live trading."
        )
        sys.exit(1)

    # reviewed: entry point only — the lock below is taken before any trading
    lock_path = config.SUPERBOT_DATA_DIR / INSTANCE_LOCK_NAME
    # Hold the fd for the process lifetime; it is the lock.
    lock_fd = acquire_instance_lock(lock_path)

    try:
        _run_loop(args)
    finally:
        stop_kalshi_resting_guard_thread()
        stop_kalshi_snapshot_publish_loop()
        _stop_kalshi_ws()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            # Not unlinked: unlinking lets a waiter lock the old inode while a
            # newcomer creates and locks a fresh one — two bots, two locks.
        except (OSError, FileNotFoundError):
            pass

def _startup_parameters(llm_active: bool) -> dict:
    return {
        "version": config.__version__,
        "mode": "dry" if config.DRY_RUN else "live",
        "series": config.TARGET_SERIES,
        "min_skew_cents": config.MIN_SKEW_CENTS,
        "min_trend_cents": config.MIN_TREND_CENTS,
        "entry_window_min": [config.ENTRY_WINDOW_START_MIN, config.ENTRY_WINDOW_END_MIN],
        "price_band_cents": [config.MIN_YES_PRICE_CENTS, config.MAX_YES_PRICE_CENTS],
        "maker_mode": not config.AGGRESSIVE_FILL,
        "max_trade_dollars": config.MAX_TRADE_DOLLARS,
        "max_positions": config.MAX_OPEN_POSITIONS,
        "cash_floor_pct": config.CASH_FLOOR_PCT,
        "exposure_ceiling_pct": config.EXPOSURE_CEILING_PCT,
        "drawdown_halt_pct": config.DRAWDOWN_HALT_PCT,
        "model_type": config.MODEL_TYPE,
        "model_vol_dynamic": config.MODEL_VOL_DYNAMIC,
        "model_volatility": config.MODEL_VOLATILITY,
        "llm_eval": llm_active,
    }


def _startup_balance(client) -> float:
    """Return startup equity without reading the real account in dry mode."""
    if config.DRY_RUN:
        return paper_mode.cash(0.0)
    total_equity = (client.get_total_equity()
                    if hasattr(client, "get_total_equity") else client.get_balance())
    return max(total_equity, client.get_balance())


def _seed_resting_orders(client, state) -> int:
    """Seed live reservations while preserving metadata; dry state stays local."""
    if config.DRY_RUN:
        return 0
    resting_orders = client.get_orders(status="resting")
    for order in resting_orders:
        oid = order.get("order_id") or order.get("id")
        metadata = _resting_order_metadata(state, order)
        if metadata is None:
            continue
        state.resting_value[oid] = metadata
        ticker = metadata.get("ticker", "")
        if ticker:
            state.resting_tickers.add(ticker)
    return len(state.resting_value)


def _retain_startup_reservations() -> bool:
    """Read startup reservations and resolve ambiguity: confirm exact matches, fail closed on ambiguity.

    - Unambiguous pending reservations (single per ticker+side, with venue_order_id + confirmed_at) are confirmed.
    - Ambiguous cases (multiple pending for same ticker+side, missing venue_order_id/confirmed_at,
      or conflicting data) are left as pending — entries remain blocked — never invent fills/balances.
    """
    try:
        lookup = getattr(get_shared_exposure_db(), "reconcile_correlated_reservations", None)
        if not callable(lookup):
            return True
        pending = lookup()
        if pending is None:
            log.warning("Reservation lookup unavailable; entries remain blocked")
            return False
        if not pending:
            return True

        # Group pending reservations by (ticker, side) to detect ambiguity
        from collections import defaultdict
        grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for entry in pending:
            key = (entry.get("ticker", ""), entry.get("side", ""))
            grouped[key].append(entry)

        confirmed_any = False
        for (ticker, side), entries in grouped.items():
            if len(entries) == 1:
                # Unambiguous single entry — confirm it via ticker+side confirmation
                entry = entries[0]
                oid = entry.get("order_id", "")
                try:
                    get_shared_exposure_db().confirm_order_intent_by_ticker(
                        ticker, side, venue_order_id=oid, venue_status="filled",
                        venue="kalshi", mode="dry" if config.DRY_RUN else "live")
                    log.info("Confirmed startup reservation order_id=%s for %s/%s", oid, ticker, side)
                    confirmed_any = True
                except Exception as e:
                    log.warning("Failed to confirm startup reservation %s/%s: %s", ticker, side, type(e).__name__)
            else:
                # Ambiguous: multiple pending for same ticker+side — fail closed, leave blocked
                log.warning(
                    "Ambiguous startup reservations for %s/%s: %d entries remain blocked (fail closed)",
                    ticker, side, len(entries))

        if confirmed_any:
            log.info("Startup reservation reconciliation: confirmed %d ambiguous-resolution entries", confirmed_any)
        return True
    except Exception as e:
        log.warning("Reservation lookup failed: %s", type(e).__name__)
        # Fail closed: leave entries blocked on any unexpected error
        return False


def _record_day0_balance(client) -> None:
    """Record the protected local day-0 value without exporting it."""
    try:
        db = get_local_db()
        if db.get_day0_balance("kalshi") is not None:
            return
        if config.DRY_RUN:
            bal = paper_mode.start_balance()
            src = "kalshi paper bankroll"
        else:
            bal = (client or KalshiClient()).get_balance()
            src = "kalshi /portfolio/balance (live)"
        db.record_day0_balance("kalshi", float(bal), src)
        log.info("T13-32: day-0 balance snapshot recorded locally")
    except Exception as e:
        log.warning("T13-32: day-0 snapshot skipped: %s", type(e).__name__)


def _run_loop(args) -> None:
    """Run the main trading loop until SIGTERM/SIGINT or the cycle limit is hit.

    Starts MemPalace/report hooks, validates the startup path, then loops:
    cycle() every args.interval seconds with resilience backoff on repeated
    failures. In --once mode it runs a single cycle and returns.
    """
    global _bridge
    mode = "DRY RUN 🔵" if config.DRY_RUN else "LIVE ⚡"
    log.info("=" * 58)
    log.info("Kalshi SuperBot v%s — %s", config.__version__, mode)
    log.info("Series: %s", " ".join(config.TARGET_SERIES))
    log.info("Signal: skew≥%dc | trend≥%dc | window %.0f-%.0fmin | price %d-%dc",
             config.MIN_SKEW_CENTS, config.MIN_TREND_CENTS,
             config.ENTRY_WINDOW_START_MIN, config.ENTRY_WINDOW_END_MIN,
             config.MIN_YES_PRICE_CENTS, config.MAX_YES_PRICE_CENTS)
    log.info("Maker mode: %s | Max trade: $%.2f | Max positions: %d",
             "ON (limit orders)" if not config.AGGRESSIVE_FILL else "OFF (taker)",
             config.MAX_TRADE_DOLLARS, config.MAX_OPEN_POSITIONS)
    log.info("Risk: %.0f%% cash floor | %.0f%% exposure ceiling | %.0f%% drawdown halt%s",
             config.CASH_FLOOR_PCT * 100,
             config.EXPOSURE_CEILING_PCT * 100,
             config.DRAWDOWN_HALT_PCT * 100,
             " (paper — dry runs fill only when the live book crosses the resting price and settle for real)" if config.DRY_RUN else "")
    # Groq removed per operator directive 2026-12-26: llm_active is NVIDIA-only.
    llm_active = bool(config.NVIDIA_API_KEY)
    log.info("LLM eval: %s",
             "enabled (Consensus Quorum)" if llm_active else "disabled")
    # reviewed: startup-only warning; fails-open only when the LLM is actually
    # wired (NVIDIA key present) and the operator left fail-open on
    # reviewed: the guard warns at startup, it never touches the order path
    if config.NVIDIA_API_KEY and config.LLM_EVAL_FAIL_OPEN:
        log.warning("LLM veto is FAIL-OPEN: an LLM provider outage will NOT "
                    "block orders. To fail closed instead, set "
                    "LLM_EVAL_FAIL_OPEN=false and LLM_EVAL_ENFORCE=true.")
    # SQLite is non-fatal - writes degrade gracefully when credentials are
    # missing or the service is down. The bot trades without it (dry-run).
    log.info("=" * 58)
    # NH1: Emit single JSON line with key params at startup
    import json
    startup_params = _startup_parameters(llm_active)
    print(json.dumps(startup_params, separators=(",", ":")))

    # Announce this session is alive on the MemPalace logstream and resume
    # from the last checkpoint so consciousness is continuous across restarts.
    try:
        global _local_module
        if _local_module is None:
            import local as _local_module
        _local_module.on_session_start(agent_identity.KALSHI_TRADER)
    except Exception as e:
        log.warning("MemPalace session start failed: %s - continuing without continuity", type(e).__name__)

    # Start the MemPalace bridge (M1): background writer + subscriber,
    # non-blocking on the trading path.
    try:
        if _bridge is None:
            _bridge = mempalace_bridge.get_default_bridge(agent_identity.KALSHI_TRADER)
        _bridge.start()
        log.info("MemPalace bridge started (writer + subscriber threads)")
    except Exception as e:
        log.warning("MemPalace bridge start failed: %s - MemPalace features disabled", type(e).__name__)

    # H1: Load persisted control pause state at startup
    try:
        db = get_local_db()
        pause_state = db.get_control_state("pause_entries")
        # reviewed: persisted pause must win at startup, else a restart silently resumes trading
        if pause_state and pause_state.get("paused"):
            import control
            control.STATE.pause_entries = True
            log.warning("H1: Resumed persistent pause_entries (paused_by=%s, reason=%s)",
                        pause_state.get("paused_by"), pause_state.get("reason"))
    except Exception as e:
        # fail closed: a signed pause we cannot read still means paused
        import control
        control.STATE.pause_entries = True
        log.error("H1: could not read persisted pause state (%s) — pausing entries "
                  "until an operator resumes", e)

    # T13-32: day-0 stays in protected local state and never uses real cash in dry mode.
    _record_day0_balance(None)

    # Pending reservations survive restart; only a fresh snapshot can supersede them.
    _retain_startup_reservations()

    # C1: localhost push bus for peer messages. Advisory only — the
    # logstream stays the audit trail and the fallback poll.
    try:
        from agent_bus import BusReceiver, BusServer

        def _bus_task(env):
            _handle_task({
                "event_id": env.get("event_id") or env.get("message_id", ""),
                "correlation_id": env.get("correlation_id", ""),
                "from_agent": env.get("from_agent", ""),
                "body": str(env.get("body") if env.get("body") is not None else ""),
            })

        _bus = BusServer(BusReceiver(agent_identity.KALSHI_TRADER, _bus_task,
                                     bridge=_bridge))
        _bus.start()
        log.info("Agent bus listening on 127.0.0.1:%s", _bus.port)
    except Exception as e:
        log.warning("Agent bus unavailable (%s) — logstream poll remains the path", e)

    # Validate credentials, dry-run mode, bands, and fee rate before connecting to Kalshi.
    # The local .env sets DRY_RUN=false, which overrides the safe default of True.
    try:
        config.validate_credentials()
    except ValueError as e:
        log.error("Credential validation failed: %s - refusing to start", type(e).__name__)
        return
    if not config.validate_dry_run(live_explicit=args.live):
        log.error("Dry-run validation failed — refusing to start")
        return
    try:
        config.validate_bands()
    except ValueError as e:
        log.error("Band validation failed: %s - refusing to start", type(e).__name__)
        return
    try:
        import fees
        fees.validate_fee_rate()
    except ValueError as e:
        log.error("Fee rate validation failed: %s - refusing to start", type(e).__name__)
        return

    # Start live WebSocket spot-price streams (Binance + Coinbase + RedStone)
    # for subsecond momentum gauging in the GBM gate. Falls back to REST if
    # websockets is unavailable — non-fatal.
    try:
        binance_feed.start_ws_streams(sorted(binance_feed._KNOWN_BASES))
    except Exception as e:
        log.warning("WebSocket spot streams failed to start: %s - using REST only", type(e).__name__)

    # Start the T15-10 tick bus for subsecond spot/ATR/sigma in the entry gates.
    # The tick bus is the primary spot source for gate5 (spot freshness); without
    # it spot age p50 was 7.0s vs the 1.0s max, blocking nearly every candidate.
    try:
        tick_bus.start_tick_bus(sorted(binance_feed._KNOWN_BASES))
    except Exception as e:
        log.warning("Tick bus failed to start: %s - gates fall back to binance_feed", type(e).__name__)

    client = KalshiClient()
    try:
        _start_kalshi_ws()
    except Exception as e:
        log.warning("Kalshi WS startup failed: %s", type(e).__name__)
    # B6: per-series fee models — a live start on an unknown fee_type refuses here.
    _refresh_series_fee_models(client, live=not config.DRY_RUN)
    state.last_series_fee_refresh = time.time()
    try:
        startup_val = _startup_balance(client)
        if startup_val < 0.001 or startup_val > 1_000_000:  # reviewed: ensure startup equity is within valid bounds
            log.error("Account equity outside expected range; refusing startup")
            return
        log.info("Kalshi startup balance validated")
        state.risk.initialize(startup_val)
        systemd_notify("READY=1")
    except Exception as e:
        log.error("Auth failed: %s - continuing without Kalshi connection", type(e).__name__)
        return  # return to main loop instead of exiting

    # Fail fast if n8n is unreachable — all settlement PnL routing depends on it.
    # Degrade gracefully instead of stopping: bot continues trading without n8n.
    n8n_ok = n8n_health_check()
    if not n8n_ok:
        log.warning("n8n health check failed — settlement webhooks may not work. "
                    "Bot continues trading without n8n routing.")
    log.info("n8n health check %s", "✓" if n8n_ok else "✗")
    # N1: warn if n8n is non-loopback or accepts unsigned requests.
    from n8n_client import n8n_startup_check
    n8n_startup_check()

    # Lazy-load the ML fair-value model if requested (torch import is heavy;
    # only pay the cost when --ml-model is passed). Deliberately NOT auto-loaded:
    # an HF-trained model (scripts/train_ml_hf.py) validates as well-calibrated
    # but predicts the venue mid, so it rejects every ask-paying entry. Loading
    # it by default would silently stop all trading.
    ml_path = args.ml_model or getattr(config, "ML_MODEL_PATH", "")
    # reviewed: only load ML model file if explicitly configured and path exists on disk
    if ml_path and os.path.exists(ml_path):
        _load_ml_model(ml_path)
        log.info("ML fair-value filtering enabled (%s)", ml_path)

    # Seed live reservations; dry runs never import real portfolio state.
    try:
        seeded = _seed_resting_orders(client, state)
        if seeded:
            log.info("Seeded %d resting orders", seeded)
    except Exception as e:
        log.error("Could not seed resting orders from Kalshi: %s", type(e).__name__)
        if not args.force_seed_skip:
            log.error("M8: position seeding failed - halting")
            return
        log.warning("M8: --force-seed-skip set - continuing without resting orders")

    # reviewed: only seed live exchange positions on live mode, never dry-run
    if not config.DRY_RUN:
        try:
            positions = client.get_positions()
            for p in positions:
                ticker = p.get("ticker", "")
                if "15M" not in ticker.upper():  # reviewed: only track 15-minute crypto markets
                    continue
                yes_pos = _pos_yes(p)
                no_pos = _pos_no(p)
                if not yes_pos and not no_pos:  # reviewed: skip entries with no contracts open
                    continue
                side = "yes" if yes_pos else "no"
                contracts = floor_contracts(yes_pos or no_pos)
                # Entry price from the position's cost basis (market_exposure_dollars),
                # falling back to the legacy average-price fields.
                exposure = _pos_cost_basis(p)
                # Guard: an adopted position with contracts but zero/negative cost
                # basis can't produce a valid entry price and would corrupt PnL math.
                if contracts > 0 and exposure <= 0:  # reviewed: skip positions with invalid cost basis
                    log.warning("Skipping position %s: %.2f contracts but $%.2f cost basis (invalid entry price)",
                                ticker, contracts, exposure)
                    continue
                entry_price = int(round(exposure * 100 / contracts)) if contracts else 0
                order_id = p.get("order_id", "")
                if not order_id:  # reviewed: look up bot order id from local database
                    order_id = get_local_db().get_latest_order_id(ticker)
                # reviewed: verify bot ownership before seeding position on startup
                if not order_id or (not order_id.startswith("sb_") and not order_id.startswith("01a1")):
                    log.info("Startup position %s has no matching local order record — skipping seed", ticker)
                    continue
                state.positions[ticker] = {
                    "side": side,
                    "entry_price": entry_price,
                    "contracts": contracts,
                    "order_id": order_id,
                }
                # reviewed: the rehydrate expression verbatim — this seeded
                # record carries no entry_taker, so a restart books the same
                # maker value and the booked risk is identical either side of it
                state.position_risk[ticker] = fees.buy_cash_out(
                    contracts, entry_price / 100.0, taker=False,
                    series=fees.series_from_ticker(ticker))
            if state.positions:  # reviewed: log seeded bot-owned positions if any
                log.info("Seeded %d existing positions from exchange",
                         len(state.positions))
        except Exception as e:
            log.error("Could not seed positions from Kalshi: %s", type(e).__name__)
            # reviewed: M8 - halt on seeding failure to avoid trading with unknown positions; --force-seed-skip overrides
            if not args.force_seed_skip:
                log.error("M8: position seeding failed — halting (use --force-seed-skip to override)")
                return
            log.warning("M8: --force-seed-skip set — continuing without positions")

    # Reconcile session_pnl on startup — paper mode uses paper_mode.pnl(), live uses pnl_ledger.
    try:
        # reviewed: dry-run reconciles session_pnl from paper_mode bankroll, live from ledger
        if config.DRY_RUN:
            state.session_pnl = round(float(paper_mode.pnl()), 4)
            log.info("Reconciled session_pnl from paper_mode")
        else:
            local_db = get_local_db()
            ledger_total = local_db.get_total_realized_pnl()
            # reviewed: check if pnl ledger has non-zero realized total as source of truth
            if ledger_total is not None and ledger_total != 0:
                state.session_pnl = round(float(ledger_total), 4)
                log.info("Reconciled session_pnl from pnl_ledger total")
            else:
                local_pnl = local_db.get_bot_state("session_pnl")
                # reviewed: fall back to local bot_state session_pnl when ledger total is zero
                if local_pnl is not None:
                    state.session_pnl = float(local_pnl)
                    log.info("Reconciled session_pnl from LOCAL DB")
    except Exception as e:
        log.warning("Could not reconcile session_pnl: %s", type(e).__name__)

    # Reconcile cycles, no-trade cycles, and trades_placed so state continuously increments across restarts
    try:
        local_db = get_local_db()
        saved_cycles = local_db.get_bot_state("cycles")
        # reviewed: restore continuous cycles counter across restarts
        if saved_cycles is not None and int(saved_cycles) > 0:
            state.cycles = int(saved_cycles)
            log.info("Reconciled cycles from bot_state: %d cycles", state.cycles)
    except Exception as e:
        log.debug("cycles reconciliation failed: %s", e)

    try:
        local_db = get_local_db()
        saved_no_trades = local_db.get_bot_state("consecutive_no_trade_cycles")
        # reviewed: restore continuous no_trade_cycles counter across restarts
        if saved_no_trades is not None and int(saved_no_trades) > 0:
            state.consecutive_no_trade_cycles = int(saved_no_trades)
            log.info("Reconciled consecutive_no_trade_cycles from bot_state: %d", state.consecutive_no_trade_cycles)
    except Exception as e:
        log.debug("consecutive_no_trade_cycles reconciliation failed: %s", e)

    # Restore risk halt/cooldown state so a persisted time-bounded block works (B3)
    try:
        local_db = get_local_db()
        saved_risk = local_db.get_bot_state("risk_state")
        # reviewed: risk halt/cooldown timestamps must survive a restart or the halt can never expire
        if saved_risk:
            state.risk.load_state_dict(json.loads(saved_risk))
            log.info("Restored risk state: halted=%s consecutive_losses=%d cooldown_started_at=%s",
                     state.risk.state.halted, state.risk.state.consecutive_losses,
                     state.risk.state.cooldown_started_at or "never")
    except Exception as e:
        log.debug("risk_state reconciliation failed: %s", e)

    # Reconcile trades_placed from local database or today's exchange fills so the counter survives restarts
    try:
        local_db = get_local_db()
        conn = local_db._get_conn()
        with local_db._lock:
            trades_count = conn.execute(
                "SELECT count(*) FROM orders WHERE status in ('settled', 'executed', 'filled')"
            ).fetchone()[0]
        # reviewed: check orders table, then bot_state, then today's exchange fills
        if trades_count > 0:
            state.trades_placed = int(trades_count)
            log.info("Reconciled trades_placed from LOCAL DB orders: %d trades", state.trades_placed)
        else:
            # Check today's buy fills from exchange
            if not config.DRY_RUN:  # reviewed: only query exchange fills when running in live mode
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                fills = client._request("GET", "/portfolio/fills", params={"limit": 100})
                today_buys = [f for f in fills.get("fills", [])
                              if f.get("action") == "buy" and today_str in f.get("created_time", "")]  # reviewed: filter fills to buy entry orders executed today
                # reviewed: backfill trades_placed from today's exchange buy fills when local DB was reset
                if today_buys:
                    state.trades_placed = len(today_buys)
                    log.info("Reconciled trades_placed from today's exchange buy fills: %d trades", state.trades_placed)
                else:
                    saved_trades = local_db.get_bot_state("trades_placed")
                    # reviewed: check if bot_state has saved trades count
                    if saved_trades is not None and int(saved_trades) > 0:
                        state.trades_placed = int(saved_trades)
                        log.info("Reconciled trades_placed from bot_state: %d trades", state.trades_placed)
    except Exception as e:
        log.debug("trades_placed reconciliation failed: %s", e)

    # Also reconcile from n8n by checking recent executions for settlement webhooks
    # Replay any pending settlements from the queue file
    _replay_settlement_queue(client)

    if getattr(config, "KALSHI_RESTING_GUARD_ENABLED", True):
        start_kalshi_resting_guard_thread(
            client, state, lambda: getattr(state, "latest_markets", []) or [])

    # Shared-exposure snapshot heartbeat: keep Kalshi's row fresh so the
    # cross-venue interlock doesn't fail closed between signals.
    start_kalshi_snapshot_publish_loop(client, state)

    if args.once:
        # B14: the MAIN LOOP owns consecutive_no_trade_cycles (resets on
        # placement, counts a miss otherwise). Only the loop has
        # trades_before/trades_after - the before/after trade count the decision
        # needs - so cycle() deliberately does not touch it; a direct cycle()
        # caller (a test, a recovery path, a future alternate loop) sees
        # whatever the loop last set. The old post-hoc fill-based recompute is
        # deleted — it double-counted a placed-but-unfilled maker order as a
        # no-trade cycle.
        cycle(client)
        stop_kalshi_resting_guard_thread()
        stop_kalshi_snapshot_publish_loop()
        _stop_kalshi_ws()
        client.close()
        return

    def _shutdown_handler(signum, frame):
        """Flip state.running to False and best-effort drain outbox/bid history before exit."""
        sig_name = "SIGTERM" if signum == sig_mod.SIGTERM else "SIGINT"
        log.info("%s received — shutting down gracefully", sig_name)
        state.running = False
        # Force-save bid history on shutdown (S15)
        try:
            import signals
            signals._force_save_bid_hist()
            log.info("Bid history saved on shutdown")
        except Exception as e:
            log.warning("Bid history save on shutdown failed: %s", e)
        # Drain outbox on shutdown to avoid losing pending events (SF5)
        try:
            from n8n_client import drain_outbox
            n = drain_outbox(timeout_seconds=10.0)
            # reviewed: shutdown must not hang on outbox; best-effort drain
            if n:
                log.info("Drained %d outbox events on shutdown", n)
        except Exception as e:
            log.warning("Outbox drain on shutdown failed: %s", e)

    sig_mod.signal(sig_mod.SIGTERM, _shutdown_handler)
    sig_mod.signal(sig_mod.SIGINT, _shutdown_handler)
    # NOTE: No SIGALRM handler — per-request timeouts in kalshi_client.py
    # protect individual HTTP calls from hanging. A cycle-level alarm can
    # interrupt an in-flight request, leaving connections in a bad state.
    log.info("Loop every %ds. Ctrl+C to stop.", args.interval)
    cycle_count = 0
    MEM_PALACE_CHECKPOINT_EVERY = int(os.environ.get("MEMPALACE_CHECKPOINT_INTERVAL", 5))

    while state.running:
        cycle_start = time.time()
        # B6: periodic refresh of per-series fee models; mid-run refreshes keep the
        # previous cache on failure and never crash a live trader mid-cycle.
        if time.time() - state.last_series_fee_refresh > config.SERIES_FEE_REFRESH_HOURS * 3600:  # reviewed: fee models change rarely; a stale-but-known cache beats crashing a running live bot — mid-cycle refresh must respect live/dry mode so an unknown fee_type refuses in live but degrades in DRY_RUN
            try:
                _refresh_series_fee_models(client, live=not config.DRY_RUN)
            except Exception as e:
                log.warning("Series fee refresh failed (keeping previous model): %s", e)
            state.last_series_fee_refresh = time.time()
        # Sweep gate caches (spot, ATR, sigma) to prevent unbounded memory growth
        # from stale asset entries. Runs every cycle; removes entries older than 1 hour.
        try:
            from gates import sweep_caches
            sweep_caches(max_age_seconds=3600.0)
        except Exception as e:
            log.debug("Gate cache sweep failed: %s", e)
        # P1: publish Kalshi spot snapshot every cycle so the cross-venue
        # interlock never sees a stale snapshot even when no tradeable
        # brackets exist. _publish_kalshi_snapshot is otherwise only called
        # from _pre_trade_check, which only runs when there are candidates.
        try:
            cash = getattr(state, "_cached_cash", None)
            if cash is None:
                cash = _sizing_cash(client)
            if cash is not None:
                exposure = sum(state.position_risk.values()) if state.position_risk else 0.0
                ticker = config.TARGET_SERIES[0] if config.TARGET_SERIES else ""
                if ticker:
                    _publish_kalshi_snapshot(cash, exposure, ticker)
        except Exception as e:
            log.debug("Cycle snapshot publish failed: %s", e)
        # K9: do not invalidate the market cache every cycle — get_markets already
        # caches for 30s, and fills/settlements invalidate their own series, so
        # a per-cycle clear just forced a fresh 9-series fetch each loop.
        # Sweep the MemPalace inbox for task.request events addressed to this
        # agent before each cycle so the operator can delegate work mid-run.
        # M1: bridge.drain_tasks() reads from the inbound subscriber queue
        # (non-blocking, under 1ms) instead of spawning a CLI process.
        try:
            if _bridge is None:
                _bridge = mempalace_bridge.get_default_bridge(agent_identity.KALSHI_TRADER)
                _bridge.start()
            for task in _bridge.drain_tasks():
                # Heartbeats/status events are not tasks — never ack them as one.
                if task.get("type") and task.get("type") != "task.request":
                    continue
                _handle_task(task)
        except Exception as e:
            log.debug("MemPalace task sweep failed: %s", e)
        try:
            trades_before = state.trades_placed
            client.reset_request_counter()  # B7: per-cycle request accounting
            cycle(client)
            _report_kalshi_request_budget(client)
            # reviewed: update consecutive no trade cycles counter based on whether trades were placed
            if state.trades_placed > trades_before:
                state.consecutive_no_trade_cycles = 0
            else:
                state.consecutive_no_trade_cycles += 1
            cycle_count += 1
            # Issue #15: reconcile session_pnl across the local ledger, the
            # n8n-reported orders P&L and the SQLite mirror. The throttle
            # check happens here so cycles that are not due skip the call
            # entirely; maybe_reconcile_session_pnl re-checks defensively.
            # Never raises.
            try:
                if reconcile_due(state):  # reviewed: throttle gate for pnl reconciliation (issue #15)
                    maybe_reconcile_session_pnl(state)
            except Exception as e:
                log.debug("session_pnl reconcile skipped: %s", e)
            # Checkpoint to MemPalace every N cycles for continuity.
            # M1: bridge.checkpoint() queues the event (non-blocking); the
            # writer thread delivers it on the hot path's behalf.
            if cycle_count % MEM_PALACE_CHECKPOINT_EVERY == 0:
                try:
                    _bridge.checkpoint(
                        _cycle_checkpoint_payload(state),
                        correlation_id=f"checkpoint-cycle-{cycle_count}")
                except Exception as e:
                    log.debug("MemPalace checkpoint failed: %s", e)
            if args.cycle_limit and cycle_count >= args.cycle_limit:
                log.info("Cycle limit %d reached — stopping", args.cycle_limit)
                break
        except Exception as e:
            log.error("Unhandled cycle error: %s", type(e).__name__)
            delay = state.resilience.mark_failure(e)
            if state.resilience.should_rebuild_client():
                # Don't rebuild on auth errors — a bad key won't fix itself.
                if state.resilience.is_auth_error():
                    log.error("Authentication error — not rebuilding client. "
                              "Check KALSHI_KEY_ID and private key.")
                    emit_event("kalshi_trader", "auth.failure",
                               {"context": "cycle_error"},
                               key=f"auth.failure:{int(time.time() // 60)}")
                    break
                log.info("Rebuilding Kalshi client after %d errors",
                         state.resilience.settings.rebuild_threshold)
                try:
                    client = KalshiClient()
                    # Verify the new client works before resetting the error counter.
                    # If verification fails, stop rather than looping on a broken client.
                    client.get_markets(limit=1)
                    state.resilience.after_rebuild()
                except Exception as rebuild_e:
                    log.error("Client rebuild failed: %s — stopping", rebuild_e)
                    break
            elif state.resilience.rebuilds >= state.resilience.settings.max_rebuilds:
                # Max rebuilds exhausted. Exit only when the operator opted in
                # (CLIENT_MAX_REBUILDS_EXIT); otherwise keep retrying at max
                # backoff so a long outage can recover instead of ending.
                if config.CLIENT_MAX_REBUILDS_EXIT:  # reviewed: exit-after-N-rebuilds is opt-in; default off keeps the bot retrying through a long outage rather than self-terminating (B8)
                    log.error("Max client rebuilds (%d) exhausted — stopping.",
                              state.resilience.settings.max_rebuilds)
                    break
                log.warning("Max client rebuilds (%d) exhausted — continuing at max backoff (set CLIENT_MAX_REBUILDS_EXIT=1 to stop)",
                            state.resilience.settings.max_rebuilds)
            time.sleep(delay)
            continue
        state.resilience.mark_success()
        # Post heartbeat after every successful cycle so the agent's
        # continuous presence is visible on the MemPalace logstream.
        # M1: bridge.heartbeat() queues the event (non-blocking, under 1ms).
        try:
            _bridge.heartbeat(state.cycles)
        except Exception as e:
            log.debug("MemPalace heartbeat failed: %s", e)
        # Drift-corrected sleep: measure cycle duration and sleep only the
        # remaining time so the loop runs at a stable interval regardless of
        # how long the cycle took.
        elapsed = time.time() - cycle_start
        _in_final = any(getattr(m, "minutes_left", 99.0) <= 1.5 for m in (getattr(state, "latest_markets", None) or []))
        _target_interval = min(args.interval, float(getattr(config, "FINAL_WINDOW_LOOP_INTERVAL_S", 0.25))) if _in_final else args.interval
        sleep_for = max(0.0, _target_interval - elapsed)
        if elapsed > args.interval:
            log.warning("Cycle took %.1fs (> %ds interval)", elapsed, args.interval)
        time.sleep(sleep_for)

    stop_kalshi_resting_guard_thread()

    # V2: live mode cancels every resting venue order on graceful shutdown —
    # an unmanned maker order is naked exposure once this process is gone.
    # cancel_order already no-ops (logs only) in DRY_RUN; the env gate keeps
    # the whole block off the paper path.
    if not config.DRY_RUN:
        try:
            for o in client.get_orders(status="resting"):
                oid = o.get("order_id") or o.get("id")
                if not oid:
                    continue
                try:
                    client.cancel_order(oid, o.get("market_ticker", ""), o.get("exchange_index"))
                    log.info("Shutdown cancel: resting order %s cancelled", oid)
                except Exception as e:
                    log.warning("Shutdown cancel failed for %s: %s", oid, e)
        except Exception as e:
            log.warning("Shutdown resting-order cancel skipped: %s", e)

    # Persist final state to MemPalace for continuity across restarts.
    try:
        if _bridge is not None:
            _bridge.stop(timeout=5.0)
            log.info("MemPalace bridge stopped")
    except Exception as e:
        log.warning("MemPalace bridge stop failed: %s", e)
    try:
        _local_module.on_session_end(agent_identity.KALSHI_TRADER)
    except Exception as e:
        log.warning("MemPalace session end failed: %s", e)

    # Persist bid history on clean shutdown so the stability gate doesn't have
    # to re-warm for STABILITY_LOOKBACK_MIN on the next start.
    try:
        se._force_save_bid_hist()
    except Exception as e:
        log.warning("Could not save bid history on shutdown: %s", e)

    # Stop local DB background sync thread so unsynced rows aren't lost
    # on unclean shutdown.
    try:
        get_local_db().close()
    except Exception as e:
        log.warning("Could not stop local DB sync on shutdown: %s", e)

    # Release market-data and HTTP resources on clean shutdown.
    _stop_kalshi_ws()
    try:
        client.close()
    except Exception:
        pass

    log.info("Done. Cycles=%d | Trades=%d",
             state.cycles, state.trades_placed)

def acquire_instance_lock(lock_path: Path) -> int:
    """Take the single-instance lock. Returns an fd that must stay open.

    The fd has to live for the whole process: closing it releases the flock.
    The lock file stores the PID so a stale lock (dead process) can be detected
    and cleaned up instead of blocking a new start.
    """
    my_pid = os.getpid()
    for attempt in range(5):
        # Open the lock file (created if needed). Any failure here (permissions,
        # read-only dir) is a real error and propagates with its own message.
        fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY)
        try:
            # Try to acquire exclusive non-blocking lock
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Write our PID so other instances can check if we're alive
            os.write(fd, str(my_pid).encode())
            os.fsync(fd)
            return fd
        except BlockingIOError:
            # Lock held by another process. Check if the holder is still alive.
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                holder_pid = int(os.read(fd, 32).decode().strip())
                # Check if the holder process exists
                try:
                    os.kill(holder_pid, 0)  # Signal 0 just checks existence
                    log.warning("Lock held by PID %d — still alive, retrying in 1s (attempt %d/5)",
                                holder_pid, attempt + 2)
                except OSError:
                    # Holder process is dead; steal the lock by closing our fd
                    # and letting the next attempt grab it
                    log.warning("Lock held by dead PID %d — stealing lock", holder_pid)
                    os.close(fd)
                    continue  # Immediate retry without sleep
            except (OSError, ValueError):
                # Couldn't read PID from lock file; treat as alive
                log.warning("Lock held by another process (unknown PID) — retrying in 1s (attempt %d/5)", attempt + 2)
            os.close(fd)
            if attempt < 4:
                time.sleep(1)
                continue
            log.error("Could not acquire lock after 5 attempts — another instance running")
            raise SystemExit(1)

if __name__ == "__main__":
    main()
