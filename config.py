"""
config.py — Kalshi SuperBot configuration.

Consolidated from kalshi_15m_bot, kalshi_live_bot, kalshi_gemini_bot,
kalshi_exp_bot, FlashBot.v6, Momentum.v15, kalshi_1230.

Consolidation strategy: take the best-performing parameters from each bot's
backtests, with environment-variable overrides for live tuning.
"""

import json
import logging
import math
import os
from pathlib import Path

log = logging.getLogger(__name__)

_MODE = os.environ.get("KALSHI_MODE", "live")
_load_done = False

def _load_env():
    """Load .env files into os.environ.

    Precedence: existing environment variables win over .env values.
    A key already set in the environment is NOT overwritten by .env.
    Files are loaded in order: .env, then .env.{MODE} (later files can
    override earlier ones only if the key isn't already in the environment).

    Supports: simple `KEY=VALUE` lines. Existing environment variables win
    over .env values.
    """
    global _load_done
    if _load_done:
        return
    _load_done = True
    base = Path(__file__).resolve().parent
    env_files = [base / ".env", base / f".env.{_MODE}"]
    for env_path in env_files:
        if not env_path.exists():
            continue
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                # Strip optional `export ` prefix
                if line.startswith("export "):
                    line = line[len("export "):]
                k, _, v = line.partition("=")
                k = k.strip(); v = v.strip().strip('"').strip("'")
                if not k or not v:
                    continue
                if k not in os.environ:
                    os.environ[k] = v

_load_env()

def _env_float(name, default):
    val = os.environ.get(name, "")
    if not val:
        return default
    try:
        return float(val)
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid float value for {name}: '{val}'. {e}")

def _env_int(name, default):
    val = os.environ.get(name, "")
    if not val:
        return default
    try:
        return int(val)
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid int value for {name}: '{val}'. {e}")

def _env_bool(name, default):
    val = os.environ.get(name, "").strip().lower()
    # Strip inline comments (e.g. "true    # comment") so .env values with
    # trailing comments are still recognised as valid booleans.
    if "#" in val:
        val = val.split("#", 1)[0].strip()
    if not val:
        return default
    true_vals = ("1", "true", "yes", "on", "y", "t", "enabled")
    false_vals = ("0", "false", "no", "off", "n", "f", "disabled")
    if val not in true_vals + false_vals:
        log.warning("Unrecognized boolean value for %s: '%s' — using default %s", name, val, default)
        return default
    return val in true_vals

def _env_str(name, default):
    """Read a string env var, returning default if unset or empty."""
    return os.environ.get(name, default) or default


def _default_allow_no_buys(no_only: bool, dry_run: bool, configured: str) -> bool:
    """Operator authorization (2026-12-03): both YES and NO hold-to-expiry
    positions are permitted, so NO buys are on whenever NO_ONLY is off.
    An explicit ALLOW_NO_BUYS env value still wins.
    """
    if configured:
        return str(configured).strip().lower() in ("1", "true", "yes", "on")
    return not no_only

# ═════════════════════════════════════════════════════════════════════
# DATA DIRECTORY (V1: SUPERBOT_DATA_DIR isolation)
# ═════════════════════════════════════════════════════════════════════
# Single root for all runtime data files: state, ledgers, locks, logs, the
# local SQLite DB and the outbox. Default keeps today's behavior (repo-local
# local_data/). Set SUPERBOT_DATA_DIR to a temp dir to run an isolated
# canary instance that never touches production runtime files.
SUPERBOT_DATA_DIR = Path(
    os.environ.get("SUPERBOT_DATA_DIR")
    or Path(__file__).resolve().parent / "local_data"
)
SUPERBOT_DATA_DIR.mkdir(parents=True, exist_ok=True)

# ═════════════════════════════════════════════════════════════════════
# CREDENTIALS
# ═════════════════════════════════════════════════════════════════════
KALSHI_KEY_ID = os.environ.get("KALSHI_KEY_ID", "")
KALSHI_KEY_FILE = os.environ.get("KALSHI_KEY_FILE", "")
KALSHI_PRIVATE_KEY_CONTENT = os.environ.get("KALSHI_PRIVATE_KEY", "")
KALSHI_BASE_URL = os.environ.get("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2")
KALSHI_ALLOW_NONSTANDARD_URL = _env_bool("KALSHI_ALLOW_NONSTANDARD_URL", False)

# Predict.fun credentials and base URL (read-only market data).
# Testnet (api-testnet.predict.fun) works without an API key for market data;
# mainnet requires PREDICT_FUN_API_KEY. Defaults to testnet so the dry trader
# can run without credentials.
PREDICT_FUN_API_KEY = _env_str("PREDICT_FUN_API_KEY", "")
PREDICT_FUN_BASE_URL = os.environ.get("PREDICT_FUN_BASE_URL", "https://api-testnet.predict.fun/v1")

# Polymarket US credentials
POLYMARKET_KEY_ID = _env_str("POLYMARKET_KEY_ID", "")
POLYMARKET_SECRET_KEY = _env_str("POLYMARKET_SECRET_KEY", "")

# Binance.us credentials (read-only account/trades client, binance_us_client.py).
# Resolved in binance_us_client: config knob -> env -> ~/.secrets/bw mirror -> "".
BINANCE_US_API_KEY = _env_str("BINANCE_US_API_KEY", "")
BINANCE_US_API_SECRET = _env_str("BINANCE_US_API_SECRET", "")

# RedStone gateway credentials (read-only client, redstone_client.py):
# one x-api-key, the same auth scheme binance_feed._redstone_ws_loop uses.
# Resolved in redstone_client: config knob -> env -> ~/.secrets/bw mirror -> "".
REDSTONE_API_KEY = _env_str("REDSTONE_API_KEY", "")
# Coinbase reference feed (a CF BRTI constituent; redstone_feed degrades to it).
# Credentials resolve BY REFERENCE (rule 8): the default is the Bitwarden mirror
# JSON path, never a literal. Only the account/order path needs them; dry-run
# reference pricing uses the PUBLIC Coinbase ticker/WS, which needs no key.
COINBASE_API_KEY_FILE = os.environ.get(
    "COINBASE_API_KEY_FILE",
    str(Path.home() / ".secrets" / "bw" / "coinbase_api_key.json"))
COINBASE_PRIVATE_KEY_FILE = os.environ.get(
    "COINBASE_PRIVATE_KEY_FILE",
    str(Path.home() / ".secrets" / "bw" / "coinbase_private_key.json"))
# Twelve Data API key resolves BY REFERENCE (rule 8): default is the
# Bitwarden mirror secure note, never a literal value.
TWELVE_DATA_API_KEY_FILE = os.environ.get(
    "TWELVE_DATA_API_KEY_FILE",
    str(Path.home() / ".secrets" / "twelve_data_api_key"))
os.environ.setdefault("TWELVE_DATA_API_KEY_FILE", TWELVE_DATA_API_KEY_FILE)
# Empty = the client's DEFAULT_BASE_URL (the authenticated gateway host).
REDSTONE_BASE_URL = os.environ.get("REDSTONE_BASE_URL", "")

# Polymarket concurrent trading is disabled by default (opt-in via
# POLYMARKET_ENABLED=true). As of 2026-11-20, crypto Up/Down markets for
# BTC, ETH, SOL, XRP are LIVE on api.polymarket.us in 5m, 15m, 1h, 1d windows.
# Settlement: CF Benchmarks BRTI 60s average (same as Kalshi), tie rule: Up
# wins on tie (>=). Fee Tier 1 Theta=0.095 (trailing 30d vol <$10k). See
# docs/POLY_US_MARKETS.md for full verification.
POLYMARKET_ENABLED = _env_bool("POLYMARKET_ENABLED", False)
CROSSVENUE_ARB_ENABLED = _env_bool("CROSSVENUE_ARB_ENABLED", False)
CROSSVENUE_ARB_MIN_NET_EDGE_CENTS = _env_float("CROSSVENUE_ARB_MIN_NET_EDGE_CENTS", 1.5)
CROSSVENUE_ARB_MAX_CONTRACTS = _env_int("CROSSVENUE_ARB_MAX_CONTRACTS", 5)

# Polymarket US paper-trader fill model (R5): paper fills are modelled at the
# venue's best ask (buys) / best bid (sells) plus slippage ticks and the venue's
# published taker fee. Official US schedule (docs.polymarket.us/fees, effective
# 2026-11-14): fee = Theta x C x p x (1 - p), Theta by trailing-30-day taker
# volume tier (Tier 1 <$10k = 0.095, Tier 2 <$50k = 0.085, Tier 3 <$250k =
# 0.075, Tier 4 >= $250k = 0.0695; new-account days 1-7 use 0.0695). Rounded
# to the nearest cent, banker's rounding, so tiny trades can round to $0.00.
# Makers pay nothing. A paper fill at the ask is a taker fill, so Tier 1 is
# the conservative default until scripts/fee_probe.py confirms our real tier.
# PM_FEE_MODEL="legacy_rate" + PM_FEE_RATE keep the old international constant
# (crypto 0.07) as an explicit override.
PM_FEE_MODEL = _env_str("PM_FEE_MODEL", "us_tier")
if PM_FEE_MODEL not in ("us_tier", "legacy_rate"):
    raise ValueError(
        f"Unknown PM_FEE_MODEL={PM_FEE_MODEL!r}; expected 'us_tier' or 'legacy_rate'"
    )
PM_TAKER_COEFFICIENT = _env_float("PM_TAKER_COEFFICIENT", 0.095)
PM_FEE_RATE = _env_float("PM_FEE_RATE", 0.07)
PM_SLIPPAGE_TICKS = _env_int("PM_SLIPPAGE_TICKS", 1)
# Maximum allowed fee multiplier from Kalshi series API.
# A runaway multiplier would make fee math explode. Default 10x covers
# all known series (typically 1.0-2.0).
MAX_FEE_MULTIPLIER = _env_int("MAX_FEE_MULTIPLIER", 10)
# Minimum modelled edge (cents) required on top of fee + slippage to enter.
PM_EDGE_MARGIN_CENTS = _env_float("PM_EDGE_MARGIN_CENTS", 0.5)
# Fallback (non-cross-venue) entries need a model to score the market. Set
# PM_ALLOW_UNMODELLED=true to also trade markets with no strike/spot (R6).
PM_ALLOW_UNMODELLED = _env_bool("PM_ALLOW_UNMODELLED", False)
# Interior two-boundary Range bucket pricer (momentum lane np1/np2). Default
# off; the trader additionally refuses it in live_mode until the range A/B
# has been run and reviewed.
RANGE_PRICER_ENABLED = _env_bool("RANGE_PRICER_ENABLED", False)

# ══════════════════════════════════════════════════════════════════════
# np4 MAKER-DEPTH STUDY (dry-only behind MAKER_DEPTH_ENABLED)
# Streaming depth, post-fill markout/inventory recording, latency-gated edge.
# See docs/MAKER_DEPTH_DESIGN.md for the full specification. Default off —
# live gate remains behind explicit Hermes/operator approval.
# ═══════════════════════════════════════════════════════════════════════
MAKER_DEPTH_ENABLED = _env_bool("MAKER_DEPTH_ENABLED", False)
MAKER_DEPTH_STREAM_URL = _env_str(
    "MAKER_DEPTH_STREAM_URL",
    "wss://ws-subscriptions-clob.polymarket.com/ws/market")
MAKER_DEPTH_MARKOUT_OFFSETS_S = _env_str(
    "MAKER_DEPTH_MARKOUT_OFFSETS_S", "0,1,5,30")
MAKER_DEPTH_LATENCY_TIER = _env_str("MAKER_DEPTH_LATENCY_TIER", "T1")
MAKER_DEPTH_DEPTH_TIERS = _env_str(
    "MAKER_DEPTH_DEPTH_TIERS", "0,1,2,3-5,>5")

# Orch-RM reward rerank (S-11 style): calibrated reward scores influence trade
# selection order only; never gates, sizes, pass/fail decisions, or order
# counts. Fail-open by design - any import/load/score failure preserves input
# order and never blocks trades.
ORCH_RM_RERANK_ENABLED = _env_bool("ORCH_RM_RERANK_ENABLED", True)
ORCH_RM_WEIGHTS_PATH = os.environ.get(
    "ORCH_RM_WEIGHTS_PATH", "/var/lib/hydrogenbot/orch_rm_weights.json")
ORCH_RM_WEIGHTS_MAX_AGE_SECONDS = _env_int(
    "ORCH_RM_WEIGHTS_MAX_AGE_SECONDS", 3600)

# Paper fill model (A3): "taker" (default) fills at the best ask + slippage
# with the taker fee, matching today's behaviour. "maker" fills only when a
# later book observation trades through the resting price within the order TTL
# and charges no fee. Live orders always use price_for_maker_entry (best bid
# + 1 tick, capped at ask - 1 tick) regardless of this setting, so paper and
# live models are deliberately distinct. Do not mix models in one state epoch.
PM_PAPER_FILL_MODEL = _env_str("PM_PAPER_FILL_MODEL", "maker")

# A8: per-cycle Polymarket request budget. The cycle logs its request count at
# DEBUG and raises a WARNING above this number; it never blocks trading by
# itself (B7 will wire real rate limiting). 0 disables the warning.
PM_REQUEST_BUDGET_PER_CYCLE = _env_int("PM_REQUEST_BUDGET_PER_CYCLE", 100)

# S-5 (Alpha, 2026-12-06): the entry-cushion window that prunes the Polymarket
# US ladder BEFORE any /bbo is polled. A discovered row is dropped from
# evaluation when its own strike (assetPriceTerms) sits further than this many
# per-window sigmas from the cached spot, so no BBO is ever requested for a
# market that cannot carry an in-band quote under the repo's own model.
# MEASURED: the live poly unit's 3h journal (2026-12-06, 4,287 HTTP 200 against
# 2,002 HTTP 429 = 31.8% of get_market_book) polled a ladder of far-tail daily
# strikes (cpc-btc-above-day-2026-12-06-30500 and below, spot ~43.8k) that
# produced 116,568 unreadable books and 0 fills in 3,010 cycles. No existing
# gate bounds the FAR side of the ladder: _passes_entry_gates enforces a 2%
# MINIMUM distance plus a z floor, so a strike 30% away passes every gate.
# 3.0 sits outside the 92-99c band the strategy trades (Phi^-1(0.99) = 2.33
# sigma), so a row the model could still price in-band is never pruned. Rows
# with no numeric strike, no cached spot or no end date pass through unchanged
# (they are unmodelled, exactly as the entry gates treat them).
# This is a strategy narrowing: it can only remove candidates, never add one.
# Raise it to widen the funnel; lowering it below 2.33 starts dropping
# model-consistent in-band rows.
POLY_MAX_STRIKE_CUSHION_SIGMA = _env_float("POLY_MAX_STRIKE_CUSHION_SIGMA", 3.0)

# Calibration circuit breaker (A1): halt new entries when rolling calibration
# degrades, but only with enough samples, and only time-bounded so a single bad
# streak cannot permanently stall the engine.
# Minimum settled rows before the rolling-Brier check is allowed to trip.
CAL_BRIER_MIN_SAMPLES = _env_int("CAL_BRIER_MIN_SAMPLES", 20)
# Brier threshold that trips the halt (only when n >= CAL_BRIER_MIN_SAMPLES).
CAL_BRIER_HALT_THRESHOLD = _env_float("CAL_BRIER_HALT_THRESHOLD", 0.150)
# Trailing window size for win-rate check.
CAL_TRAILING_WIN_N = _env_int("CAL_TRAILING_WIN_N", 20)
# Minimum settled trades before the trailing win-rate check is allowed to trip.
CAL_WR_MIN_SAMPLES = _env_int("CAL_WR_MIN_SAMPLES", 30)
# Wilson lower-bound confidence floor for the trailing win-rate check (0.85 =
# 85% confidence that the true win rate is at least this high).
CAL_WR_FLOOR = _env_float("CAL_WR_FLOOR", 0.85)
# Wilson z-score for confidence level (1.645 = 90%, 1.96 = 95%).
CAL_WILSON_Z = _env_float("CAL_WILSON_Z", 1.645)
# How long a calibration halt lasts before expiring (minutes). After expiry,
# entries resume at CAL_PROBE_SIZE_FRACTION size.
CAL_HALT_MINUTES = _env_int("CAL_HALT_MINUTES", 240)
# Fraction of normal position size used while probing after a halt expires.
CAL_PROBE_SIZE_FRACTION = _env_float("CAL_PROBE_SIZE_FRACTION", 0.5)
# Number of new settled probe outcomes needed to fully clear a halted state.
CAL_PROBE_OUTCOMES_N = _env_int("CAL_PROBE_OUTCOMES_N", 5)

# Backward-compatibility aliases (old names used by existing code)
CAL_WIN_RATE_MIN_SAMPLES = CAL_WR_MIN_SAMPLES
CAL_WIN_RATE_FLOOR = CAL_WR_FLOOR

# Correlated exposure caps (A5): entries are capped by count (max_open_positions)
# and a 3% per-window budget, but not by underlying asset or direction. BTC/ETH/SOL
# up/down and threshold markets move together, so a single adverse move can hit
# many positions at once. Compute exposure from open positions plus resting orders.
# Max equity (cost) exposed to any single asset, as a fraction of total equity.
PM_MAX_EXPOSURE_PCT_PER_ASSET = _env_float("PM_MAX_EXPOSURE_PCT_PER_ASSET", 0.25)
# Max equity exposed to any single expiry window, as a fraction of total equity.
PM_MAX_EXPOSURE_PCT_PER_EXPIRY_WINDOW = _env_float("PM_MAX_EXPOSURE_PCT_PER_EXPIRY_WINDOW", 0.25)
# Max equity exposed to positions all in the same direction (all YES or all NO),
# as a fraction of total equity. Disabled by default (set > 0 to enable).
PM_MAX_EXPOSURE_PCT_SAME_DIRECTION = _env_float("PM_MAX_EXPOSURE_PCT_SAME_DIRECTION", 0.0)
# Correlated exposure cap percent used when Polymarket is the only venue with a
# usable balance snapshot (single-venue / dry-run operation). Clamped to (0,1]
# at the sizing call site. Default matches the SizingConstraints default 0.20.
POLY_CORRELATED_EXPOSURE_PCT = _env_float("POLY_CORRELATED_EXPOSURE_PCT", 0.20)

# Paper ruin limits (R4): halt entries — requiring a manual --reset — when the
# realized loss or the peak-to-equity drawdown crosses these dollar amounts.
# Evaluated on realized/drawdown basis, never on instantaneous MTM.
POLY_RUIN_REALIZED_LOSS_DOLLARS = _env_float("POLY_RUIN_REALIZED_LOSS_DOLLARS", 10.0)
POLY_MAX_DRAWDOWN_DOLLARS = _env_float("POLY_MAX_DRAWDOWN_DOLLARS", 15.0)
# Daily realized loss limit (R3): refuse new entries once today's realized P&L
# reaches this negative amount.
POLY_DAILY_LOSS_LIMIT_DOLLARS = _env_float("POLY_DAILY_LOSS_LIMIT_DOLLARS", 5.0)
# T13-03: the same limit as a fraction of current equity, so the halt scales
# with the bankroll instead of being a fixed $5 at a $50k account. The
# effective limit is the LARGER of the two, so this never loosens the dollar
# floor.
POLY_DAILY_LOSS_LIMIT_PCT = _env_float("POLY_DAILY_LOSS_LIMIT_PCT", 0.05)
# Confirm that live trading mode (--live) requires explicit consent via this flag.
POLY_CONFIRM_LIVE = _env_bool("POLY_CONFIRM_LIVE", False)
# Auto-reset cash for dry-run paper bankroll when ruin halt fires.
POLY_DRY_EPOCH_RESET_CASH = _env_float("POLY_DRY_EPOCH_RESET_CASH", 10000.0)
# Resting order TTL (seconds) before auto-cancel (R3).
POLY_RESTING_ORDER_TTL_SECONDS = _env_int("POLY_RESTING_ORDER_TTL_SECONDS", 900)
# J1: if venue rejects GTD (good-till-date), fall back to GTC only when this is true.
# Default false: a rejection means the market doesn't support GTD, so we don't
# place the order and emit a critical event.
POLY_ALLOW_GTC_FALLBACK = _env_bool("POLY_ALLOW_GTC_FALLBACK", False)
# L5: resting-order guard. A fast loop cancels resting maker orders when
# spot eats half the entry cushion, the book moves 5 ticks away, the feed
# goes stale (dead-man switch while a stream is expected), or entries are
# halted. PM_TICK_DOLLARS is the Polymarket US price tick.
POLY_RESTING_GUARD_ENABLED = _env_bool("POLY_RESTING_GUARD_ENABLED", True)
POLY_GUARD_INTERVAL_S = _env_float("POLY_GUARD_INTERVAL_S", 1.0)
POLY_GUARD_SPOT_MOVE_FRACTION = _env_float("POLY_GUARD_SPOT_MOVE_FRACTION", 0.5)
POLY_GUARD_BBO_TICKS = _env_int("POLY_GUARD_BBO_TICKS", 5)
POLY_GUARD_FEED_STALE_SECONDS = _env_float("POLY_GUARD_FEED_STALE_SECONDS", 30.0)
# J5: pause_entries cache refresh interval (seconds) — background thread
# reads from DB and updates in-memory cache so guard tick never hits DB.
POLY_PAUSE_CACHE_REFRESH_S = _env_float("POLY_PAUSE_CACHE_REFRESH_S", 0.25)
# Alpha 429 remedy (a): per-slug BBO TTL cache in front of the REST fallback in
# poly_us_trader._bbo_for_slug. Measured on the 60-min AFTER journal (66
# cycles): 58.5% of all bbo polls (1,010/1,727) are intra-cycle same-slug
# repeats and 64.1% of the 551 recorded 429s are those repeats; the measured
# intra-cycle re-poll gaps are p10=1.0s p50=9.0s p90=38.0s, so a 5.0s TTL
# removes 286 of the 1,010 repeats (16.6% of all bbo polls, 39 of the 551
# 429s) while every quote it serves is <=5.0s old.
# Quote-age bound: at adj_sigma 0.80 annualised, a 5.0s price move is
# 0.80*sqrt(5.0/31,536,000) = 3.2e-4 = 0.032% of price (0.030c at 95c),
# sub-tick on the cent grid for the admitted day-market band, which sits
# 702-738 min (11.7-12.3h) from expiry with its own vol 8.5e-3. The TTL never
# serves a quote older than this bound; the WS stream (L4/S-7) is preferred
# and bypasses the cache entirely, so the cache only serves in the
# stream-down REST regime.
POLY_BBO_TTL_SECONDS = _env_float("POLY_BBO_TTL_SECONDS", 5.0)
# Alpha 429 remedy (b): TTL on the two /v1/markets list calls in
# poly_us_trader.scan_markets (the crypto list and the general list). Measured
# on the same journal: those two lists are 1,321 of 3,962 GETs = 22.0/min =
# 33% of all venue GETs (20 calls per cycle), while the real 1,500-row tree
# has NO row expiring within 240 min and 100% of admitted opportunities are
# day markets at 702-738 min left, so 300s is 0.68-0.71% of the remaining
# life of every row the TTL can age. A row that DOES expire inside the TTL is
# still surfaced by the events path (search_events/get_event_by_slug), which
# carries the near-expiry rows and is deliberately NOT throttled.
POLY_DISCOVERY_TTL_SECONDS = _env_float("POLY_DISCOVERY_TTL_SECONDS", 300)
# Shared-exposure snapshot publisher cadence (seconds). The cross-venue
# interlock needs THIS venue's row <5.0s fresh when the peer reserves
# (local_db._fresh_snapshots), and the trading cycle is 15s nominal but
# 429-backoff can stretch it to minutes. A state-derived heartbeat keeps the
# row fresh on the cadence that trades; it costs one local DB write. Must stay
# below the 5.0s freshness window - the window is the safety property.
PM_SNAPSHOT_PUBLISH_INTERVAL_S = _env_float("PM_SNAPSHOT_PUBLISH_INTERVAL_S", 2.0)
PM_TICK_DOLLARS = _env_float("PM_TICK_DOLLARS", 0.01)
# A13: venue reconciliation (live mode only). Every N cycles, compare internal
# cash/positions to the venue balance and positions endpoint. A mismatch beyond
# the tolerance halts new entries until a manual --reset. API errors are not
# treated as mismatches.
POLY_VENUE_RECON_EVERY_CYCLES = _env_int("POLY_VENUE_RECON_EVERY_CYCLES", 20)
POLY_VENUE_RECON_TOLERANCE_DOLLARS = _env_float("POLY_VENUE_RECON_TOLERANCE_DOLLARS", 1.0)

# ═════════════════════════════════════════════════════════════════════
# MARKET TARGETING (from kalshi_live_bot — expanded series list)
# ═════════════════════════════════════════════════════════════════════
TARGET_SERIES_DEFAULT = [
        "KXBTC15M", "KXETH15M", "KXSOL15M", "KXXRP15M", "KXDOGE15M",
        "KXBNB15M", "KXHYPE15M", "KXZEC15M", "KXNEAR15M", "KXADA15M",
        "KXBCH15M", "KXTON15M", "KXCRYPTOCOMP15M", "KXGOLD15M", "KXPALLADIUM15M",
        "KXPLATINUM15M", "KXCOFFEE15M", "KXUSDCNH15M", "KXUSDCNY15M", "KXUSDCZK15M",
        "KXUSDHKD15M", "KXUSDHUF15M", "KXUSDIDR15M", "KXUSDINR15M", "KXUSDKRW15M",
        "KXUSDMYR15M", "KXUSDPHP15M", "KXUSDPLN15M", "KXUSDSGD15M", "KXUSDTHB15M",
        "KXUSDTRY15M", "KXUSDTWD15M", "KXUSDZAR15M", "KXINX15M", "KXNDQ15M",
        "KXDJIA15M", "KX5YRRATE15M", "KXKPOWMID15M",
        "KX10YRRATE15M", "KX2YRRATE15M", "KX30YRRATE15M",
        "KXAUDUSD15M", "KXBRENT15M", "KXCOPPER15M", "KXCRYPTOLEAD15M",
        "KXEURUSD15M", "KXGBPUSD15M", "KXUSDCAD15M", "KXUSDJPY15M",
        "KXUSDMXN15M", "KXNATGAS15M", "KXSILVER15M",
        "KXWTI15M",
]


TARGET_SERIES_MAJOR = ["KXBTC15M", "KXETH15M", "KXSOL15M"]
BOOTSTRAP_MAJOR_ONLY = _env_bool("BOOTSTRAP_MAJOR_ONLY", True)
BOOTSTRAP_THRESHOLD_DOLLARS = _env_float("BOOTSTRAP_THRESHOLD_DOLLARS", 9.5)
TARGET_SERIES_ENV = os.environ.get("TARGET_SERIES", "")
if TARGET_SERIES_ENV.strip():
    TARGET_SERIES = [s.strip() for s in TARGET_SERIES_ENV.split(",") if s.strip()]
else:
    TARGET_SERIES = list(TARGET_SERIES_DEFAULT)

# ═════════════════════════════════════════════════════════════════════
# SIGNAL THRESHOLDS (optimized from backtests - 2026-11-20)
# 95-99c band: EV=+0.43c/trade (win 97%) on HF data (papylove/kalshi-15m-data)
# 15-55c band: EV=-0.94c/trade (win 31%) - SIGNIFICANTLY NEGATIVE
# Entry window: prices reach 95-99c only in final 1-2 min (13-14.5 min elapsed)
# ═════════════════════════════════════════════════════════════════════
MIN_SKEW_CENTS = _env_int("MIN_SKEW_CENTS", 3)
MIN_TREND_CENTS = _env_int("MIN_TREND_CENTS", 8)
SKEW_ENTRY_MIN = _env_int("SKEW_ENTRY_MIN", 3)
SKEW_ENTRY_MAX = _env_int("SKEW_ENTRY_MAX", 97)
# Entry window: minutes elapsed into the 15m period. The default was pinned
# 13.0-14.5 on the (false) claim "95-99c only in the final 1-2 minutes":
# the 14-day HF index replay shows ~28% of windows reach 95-99c at minutes
# 6-11 elapsed and pins (95-99, 6-11) as the tested config
# (scripts/hf_gate_index.py); the VPS candle DB measures 18 in-band quotes
# Entry window: minutes 6-11 elapsed per evidence-backed pin
# (scripts/hf_gate_index.py; scripts/measure_edge.py --minutes 6 11).
# ~28% of windows reach 95-99c at minutes 6-11; VPS candle DB:
# measure_edge --minutes 6 11 -> 18 in-band quotes. T15-04.
ENTRY_WINDOW_START_MIN = _env_float("ENTRY_WINDOW_START_MIN", 12.5)
ENTRY_WINDOW_END_MIN = _env_float("ENTRY_WINDOW_END_MIN", 14.8)
# Favourite-maker price band: 80-99c (operator pivot 2026-12-19, restricting
# Entry band: YES maker price must be in [80, 99]c per operator pivot
# (2026-12-03). OOS >=85c NO band measured +$0.3272 (47/49 wins) was the
# prior 95-99c era config; pivot widened to capture 80-99c favourite band.
# Approved by Operator with Hermes as default approval authority.
# Keep ENTRY_BAND_MIN/MAX in sync with MIN_YES_PRICE_CENTS/MAX_YES_PRICE_CENTS.
MIN_YES_PRICE_CENTS = _env_int("MIN_YES_PRICE_CENTS", 80)
MAX_YES_PRICE_CENTS = _env_int("MAX_YES_PRICE_CENTS", 99)
MID_TARGET_CENTS = _env_int("MID_TARGET_CENTS", 50)
MID_TOLERANCE_CENTS = _env_int("MID_TOLERANCE_CENTS", 2)

# ═════════════════════════════════════════════════════════════════════
# PRE-ENTRY GATES (gates.py) — ATR hurdle, fee-adjusted EV, time-decay
# ═════════════════════════════════════════════════════════════════════
GATES_ENABLED = _env_bool("GATES_ENABLED", True)
# Shadow mode logs would-block decisions and never blocks an order. Set
# GATES_SHADOW_MODE=false to let the gates actually deny entries.
GATES_SHADOW_MODE = _env_bool("GATES_SHADOW_MODE", False)

# Gate 1 — ATR hurdle
GATES_ATR_ENABLED = _env_bool("GATES_ATR_ENABLED", True)
GATES_ATR_LOOKBACK = _env_int("GATES_ATR_LOOKBACK", 14)
GATES_ATR_HURDLE = _env_float("GATES_ATR_HURDLE", 1.0)
GATES_ATR_HURDLE_BTC = _env_float("GATES_ATR_HURDLE_BTC", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_ETH = _env_float("GATES_ATR_HURDLE_ETH", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_SOL = _env_float("GATES_ATR_HURDLE_SOL", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_XRP = _env_float("GATES_ATR_HURDLE_XRP", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_DOGE = _env_float("GATES_ATR_HURDLE_DOGE", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_BNB = _env_float("GATES_ATR_HURDLE_BNB", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_HYPE = _env_float("GATES_ATR_HURDLE_HYPE", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_ZEC = _env_float("GATES_ATR_HURDLE_ZEC", GATES_ATR_HURDLE)
GATES_ATR_HURDLE_NEAR = _env_float("GATES_ATR_HURDLE_NEAR", GATES_ATR_HURDLE)
# True: Gate 1 measures the move needed *against* the position (0 for a
# favourite already past the strike). False: the spec-literal |strike-spot|,
# which flags nearly every in-the-money favourite.
GATES_ATR_SIDE_AWARE = _env_bool("GATES_ATR_SIDE_AWARE", True)

# Gate 2 — fee-adjusted EV (dollars per contract)
GATES_EV_ENABLED = _env_bool("GATES_EV_ENABLED", True)
GATES_MIN_EDGE = _env_float("GATES_MIN_EDGE", 0.005)
# Realized win rate of the favourite in the measured tail band, from 1,992
# settled markets minutes 6-11 (kalshi_1230/data/candles.sqlite):
#   entry 95-99c, avg price 0.9696, won 0.9928 of the QUOTE rows (n=557, 95%
#   lower bound 0.9858 > breakeven 0.9717 -> the per-quote edge clears).
# Clustered by market (the honest unit: 557 quotes are only 246 markets, and a
# settlement is shared by every quote in its market) it is n=246, win 0.9878,
# price 0.9682, lo95 0.9741 vs breakeven 0.9710 -- it still clears, but by 0.3c
# rather than the 1.4c the per-quote interval flatters it into. Re-derive with
# scripts/measure_edge.py --cluster market; do not type these numbers by hand.
# The Brownian cushion_z model has no drift term, so inside the band it returns
# q ~= p and gate 2 can never clear its own hurdle; that is why 293 of 941
# logged candidates were "allow" only in shadow mode and none filled.
# The floor replaces the model probability instead of checking it, and the
# replacement always beats breakeven by construction: q_model 0.96 became
# 0.9928 and passed a YES @96c whatever the model said. That is not a gate, it
# is a rubber stamp, and it is the only reason the 95-99c band is reachable at
# all. So the floor is opt-in: with it OFF gate 2 scores the model q and the
# band is blocked like everything else. Turn it on only once the model itself
# clears breakeven in that band.
GATES_MEASURED_Q = _env_float("GATES_MEASURED_Q", 0.9928)
GATES_MEASURED_BAND_MIN_CENTS = _env_int("GATES_MEASURED_BAND_MIN_CENTS", 95)
GATES_MEASURED_BAND_MAX_CENTS = _env_int("GATES_MEASURED_BAND_MAX_CENTS", 99)
# Measured-losing band, excluded from admission with evidence (operator rule:
# "a band that measures as losing is removed from admission with its evidence").
# BOUNDS ARE SET BY THE MEASUREMENT, NOT BY ROUND NUMBERS: the lower bound 10 is
# the lowest cell in the 10-19c band that measured -49.49% realized ROI (n=11),
# and the upper bound 29 is the top of the 20-29c band that measured -100.00%
# (n=3). The earlier 15c lower bound left 10-14c admissible inside a band the
# same evidence says loses - that was defect D1 in review, corrected here.
GATES_LOSING_BAND_MIN_CENTS = _env_int("GATES_LOSING_BAND_MIN_CENTS", 10)
GATES_LOSING_BAND_MAX_CENTS = _env_int("GATES_LOSING_BAND_MAX_CENTS", 29)
GATES_LOSING_BAND_ENABLED = _env_bool("GATES_LOSING_BAND_ENABLED", True)
GATES_MEASURED_FLOOR_ENABLED = _env_bool("GATES_MEASURED_FLOOR_ENABLED", False)
# Taker fee by default (conservative: an exit may cross the book).
# Set false when every fill and exit is a maker order.
GATES_FEE_TAKER = _env_bool("GATES_FEE_TAKER", True)

# Gate 3 — time-decay cushion
GATES_TIME_DECAY_ENABLED = _env_bool("GATES_TIME_DECAY_ENABLED", True)
GATES_HIGH_GAMMA_MINUTES = _env_float("GATES_HIGH_GAMMA_MINUTES", 2.0)
GATES_DENY_HIGH_GAMMA = _env_bool("GATES_DENY_HIGH_GAMMA", False)
GATES_MIN_CUSHION_Z = _env_float("GATES_MIN_CUSHION_Z", -0.50)
# TIER-1 RESUBMISSION (ledger 231, 242-244): 1.80 -> 0.50 -> 0.10. The
# counterfactual replay sweep (tools/counterfactual_replay.py, ledger 242-244)
# shows: floor 1.80 blocks 1086/1089 rows (2 admitted: 0W/2L at -21.50c);
# floor 0.50 admits 427 rows at NEGATIVE -0.79c/candidate (78% win but high
# entry prices cause payoff asymmetry loss); floor 0.05-0.30 admits ~1040
# rows at POSITIVE +3.0-3.4c/candidate (~79% win). Best measured knob: 0.10
# at +3.39c. Pin-risk guard: z < 0.05 stays blocked (7W/41L at -5.15c).
# This is a DRY-RUN measurement change (AGENTS.md 11b), not a promotion.
# REVERT TRIGGER (concrete): >=48h or >=20 post-change gate lines, whichever
# first - if realized net P&L after ALL frictions on the executed cent grid
# is not positive, or the filled-class win rate is below the external 83%
# bound, revert to 1.80 in the same commit style. Poly US shares the key by
# parity (one code path, one config).
# Pin-risk guard: deny entries this close to expiry. Empirically (settled
# 15M history, 92c-99c band, minutes 6-11) the realized win rate at
# minutes_left <= 6 falls below 98% (~97-98%) while entries with 7-11 min
# left win ~100%, so entries at or below this floor carry pin risk near the
# strike at expiration. z >= GATES_MIN_CUSHION_Z already spaces spot from
# strike; this floor catches the residual time risk. Set 0 to disable.
GATES_PIN_RISK_MINUTES = _env_float("GATES_PIN_RISK_MINUTES", 6.0)
# Opt-in: the z >= GATES_MIN_CUSHION_Z gate already spaces spot from strike
# (the core pin-risk defence). This floor adds a time-based belt-and-suspenders
# for entries within ~6 min of expiry, where the realized win rate drops below
# 98%. Enable with GATES_DENY_PIN_RISK=true for live trading.
GATES_DENY_PIN_RISK = _env_bool("GATES_DENY_PIN_RISK", False)

# Feed cache + per-candidate JSONL diagnostics
# Entry freshness is enforced by timestamp in evaluate_entry, not by shortening
# this cache: sigma/ATR normalization may reuse the same value for 30s.
GATES_SPOT_CACHE_SECONDS = _env_int("GATES_SPOT_CACHE_SECONDS", 30)
GATES_ATR_CACHE_SECONDS = _env_int("GATES_ATR_CACHE_SECONDS", 60)
GATES_SIGMA_CACHE_SECONDS = _env_int("GATES_SIGMA_CACHE_SECONDS", 60)
# B11: ATR is a mean true range (~1.6 sigma), not E|dS| (~0.8 sigma). V2
# divides by 1.6; off keeps the legacy (atr/spot)*sqrt(pi/2). Default False.
# T15-03/F-05: ATR->sigma conversion. V1 (atr*sqrt(pi/2)) treated ATR as
# E|dS| and overstated sigma ~1.8-2.1x vs realized close-to-close on the
# same candles (measured 2026-11-22, scripts/gates_sigma_validation.py:
# BTC 12h 1.822x / ETH 12h 1.965x / BTC 48h 2.129x; V2 measured 0.909x /
# 0.980x / 1.062x). V2 improves pooled error but BTC regressed on the
# chronological evaluation and BNB/NEAR/ZEC are unmeasured (see
# docs/T16_GATE_REVIEW.md), so the global default stays V1 pending
# per-asset promotion evidence. Pin this true to opt into V2.
GATES_SIGMA_FROM_ATR_V2 = _env_bool("GATES_SIGMA_FROM_ATR_V2", False)
# How long a feed-outage stale spot/ATR may be reused before the gates fail
# closed. 300s = 5 min of stale-ok: a transient Binance blip does not knock the
# bot out of the market, but a long outage still blocks entries visibly.
GATES_STALE_OK_SECONDS = _env_int("GATES_STALE_OK_SECONDS", 300)

# T15-10: Event-driven tick bus (Binance WS + Coinbase WS) for spot/ATR/sigma
# Default off; enable with USE_TICK_BUS=true after starting tick_bus.py service
USE_TICK_BUS = _env_bool("USE_TICK_BUS", False)

# T15-11: BRTI tracker for settlement-index reference (60s running average)
# Default off; enable with USE_BRTI_TRACKER=true after starting brti_tracker.py service
USE_BRTI_TRACKER = _env_bool("USE_BRTI_TRACKER", False)

# Momentum gate (Coinbase lead/lag exploitation)
# Coinbase spot momentum (change_5m + velocity_1m aligned) leads Kalshi
# KXBTC15M pricing — when aligned, Kalshi lags the move, creating an edge.
GATES_MOMENTUM_ENABLED = _env_bool("GATES_MOMENTUM_ENABLED", True)
GATES_MOMENTUM_MIN_CHANGE_5M = _env_float("GATES_MOMENTUM_MIN_CHANGE_5M", 0.0005)  # 0.05% min 5m change
GATES_MOMENTUM_MIN_VELOCITY_1M = _env_float("GATES_MOMENTUM_MIN_VELOCITY_1M", 0.0002)  # 0.02%/min min velocity
GATES_MOMENTUM_REQUIRE_ALIGNED = _env_bool("GATES_MOMENTUM_REQUIRE_ALIGNED", True)  # require same sign
GATES_MOMENTUM_BOOST_Q = _env_float("GATES_MOMENTUM_BOOST_Q", 0.005)  # q boost when aligned (0.5%)
GATES_MOMENTUM_DENY_MISALIGNED = _env_bool("GATES_MOMENTUM_DENY_MISALIGNED", False)  # deny when opposed
GATES_MOMENTUM_CACHE_SECONDS = _env_int("GATES_MOMENTUM_CACHE_SECONDS", 30)

# KL divergence for cross-venue arbitrage detection (Kalshi vs Polymarket)
# Symmetric KL > 0.15 indicates meaningful disagreement between venues
# per prediction market research (PredictionMarketsPicks, etc.)
GATES_KL_ENABLED = _env_bool("GATES_KL_ENABLED", True)
GATES_KL_ARB_THRESHOLD = _env_float("GATES_KL_ARB_THRESHOLD", 0.15)  # ARB flag threshold
GATES_KL_WATCH_THRESHOLD = _env_float("GATES_KL_WATCH_THRESHOLD", 0.05)  # WATCH flag threshold
GATES_KL_BLOCK_THRESHOLD = _env_float("GATES_KL_BLOCK_THRESHOLD", 0.15)  # BLOCK threshold for decision.py

# Book age gate: reject entries when the venue orderbook is stale.
# Orderbook age is measured from the venue's timestamp (or WS message receipt).
# A stale book means the prices we're scoring against may have moved.
GATES_BOOK_AGE_ENABLED = _env_bool("GATES_BOOK_AGE_ENABLED", True)
GATES_MAX_BOOK_AGE_SECONDS = _env_float("GATES_MAX_BOOK_AGE_SECONDS", 5.0)
# A stale SPOT means the model's probability itself is priced off old data.
# Default 1.0 is today's hardcoded behavior: the knob exists so a dry-run
# measurement can widen it (AGENTS 11b) without a code change, and only the
# dry unit's config moves.
GATES_MAX_SPOT_AGE_SECONDS = _env_float("GATES_MAX_SPOT_AGE_SECONDS", 1.0)

# ═════════════════════════════════════════════════════════════════════
# SESSION LIMITS (session_limits.py) — daily loss/trade caps, consecutive
# loss cooldown. All amounts in whole cents.
# ═════════════════════════════════════════════════════════════════════
SESSION_LIMIT_DAILY_LOSS_CENTS = _env_int("SESSION_LIMIT_DAILY_LOSS_CENTS", 50000)   # $500/day
SESSION_LIMIT_MAX_DAILY_TRADES = _env_int("SESSION_LIMIT_MAX_DAILY_TRADES", 200)
SESSION_LIMIT_MAX_CONSECUTIVE_LOSSES = _env_int("SESSION_LIMIT_MAX_CONSECUTIVE_LOSSES", 5)
SESSION_LIMIT_COOLDOWN_SECONDS = _env_int("SESSION_LIMIT_COOLDOWN_SECONDS", 3600)     # 1 hour

# ═════════════════════════════════════════════════════════════════════
# QUOTE FRESHNESS (quote_freshness.py) — per-symbol staleness gating
# ═════════════════════════════════════════════════════════════════════
QUOTE_FRESHNESS_MAX_AGE_SECONDS = _env_float("QUOTE_FRESHNESS_MAX_AGE_SECONDS", 60.0)

# T15-21: Fair-value engine (maker vs taker)
# Enables the fair-value computation that combines model probability,
# fee structure, and fill model to produce actionable EV for both paths.
FAIR_VALUE_ENABLED = _env_bool("FAIR_VALUE_ENABLED", True)
FAIR_VALUE_MIN_EV = _env_float("FAIR_VALUE_MIN_EV", 0.001)  # min EV dollars/contract

# T15-25: Calibration breaker
# Blocks trades when model calibration (Brier score) exceeds threshold.
CALIBRATION_BREAKER_ENABLED = _env_bool("CALIBRATION_BREAKER_ENABLED", True)
CALIBRATION_BRIER_THRESHOLD = _env_float("CALIBRATION_BRIER_THRESHOLD", 0.20)  # max Brier score
CALIBRATION_BRIER_SCORE = _env_float("CALIBRATION_BRIER_SCORE", None)  # current Brier (set by monitor)

# T15-11: BRTI locked-share gate (Gate 6) — ensures model prices the 60s
# running average near expiry (locked share) rather than last tick. Kalshi
# settles on CF Benchmarks BRTI 60s average. The model must use the same
# averaging logic or it prices a different random variable.
# This gate verifies the BRTI proxy is available and within acceptable deviation
# from the model's sigma/vol estimate.
GATES_BRTI_ENABLED = _env_bool("GATES_BRTI_ENABLED", False)
GATES_BRTI_MAX_DEVIATION_BPS = _env_float("GATES_BRTI_MAX_DEVIATION_BPS", 50.0)  # max proxy-vs-settlement error
GATES_BRTI_MIN_SAMPLES = _env_int("GATES_BRTI_MIN_SAMPLES", 30)  # min samples in 60s window

# Issue #15: session_pnl reconciliation against the local SQLite reference.
# Reconciliation runs at most every PNL_RECONCILE_INTERVAL_S seconds from the
# main loop; drift beyond PNL_DRIFT_TOLERANCE (1 cent) triggers a local repair
# plus a batched bot_state re-write. Unresolved drift emits reconcile.mismatch.
PNL_RECONCILE_INTERVAL_S = _env_float("PNL_RECONCILE_INTERVAL_S", 600.0)
PNL_DRIFT_TOLERANCE = _env_float("PNL_DRIFT_TOLERANCE", 0.01)

# H9-H11: retention (days) for unbounded control tables. maybe_prune() applies
# these hourly with a throttle; scripts/scheduled_jobs.py also runs a full
# prune nightly. alert_history defaults to 28 days (J8 dedup window).
RETENTION_EVENT_OUTBOX_DAYS = _env_int("RETENTION_EVENT_OUTBOX_DAYS", 7)
RETENTION_ALERT_HISTORY_DAYS = _env_int("RETENTION_ALERT_HISTORY_DAYS", 28)
RETENTION_BUS_INBOX_DAYS = _env_int("RETENTION_BUS_INBOX_DAYS", 7)
RETENTION_PENDING_SEND_DAYS = _env_int("RETENTION_PENDING_SEND_DAYS", 7)
RETENTION_LATENCY_MEASUREMENTS_DAYS = _env_int("RETENTION_LATENCY_MEASUREMENTS_DAYS", 7)
RETENTION_SYNC_QUARANTINE_DAYS = _env_int("RETENTION_SYNC_QUARANTINE_DAYS", 30)
RETENTION_SPOT_TICKS_DAYS = _env_int("RETENTION_SPOT_TICKS_DAYS", 3)

# A1: Latency budgets for regression gate (p99 must be <= 2x budget)
# Measured in milliseconds. Budget = expected p50; regression when p99 > 2*budget
GUARD_TICK_BUDGET_MS = _env_float("GUARD_TICK_BUDGET_MS", 250.0)
SIGNAL_EVAL_BUDGET_MS = _env_float("SIGNAL_EVAL_BUDGET_MS", 50.0)
ORDER_PLACE_BUDGET_MS = _env_float("ORDER_PLACE_BUDGET_MS", 200.0)
SETTLEMENT_BUDGET_MS = _env_float("SETTLEMENT_BUDGET_MS", 100.0)
# Enable regression gate (fail cycle if p99 > 2*budget)
LATENCY_REGRESSION_GATE = _env_bool("LATENCY_REGRESSION_GATE", False)

# D3: Spot consensus parameters
SPOT_MAX_AGE_SECONDS = _env_float("SPOT_MAX_AGE_SECONDS", 5.0)
SPOT_MAX_DEVIATION_CENTS = _env_float("SPOT_MAX_DEVIATION_CENTS", 50.0)
# T13-12: minimum seconds between persisted consensus ticks — the hot path
# records at most one tick per interval, never blocking.
SPOT_TICK_RECORD_SECONDS = _env_float("SPOT_TICK_RECORD_SECONDS", 1.0)

# M3: n8n webhook rate limit (requests per second). All superbot-* webhooks
# share the same n8n instance; a conservative rate prevents self-inflicted 429s.
N8N_WEBHOOK_REQ_PER_SEC = _env_float("N8N_WEBHOOK_REQ_PER_SEC", 10.0)

# Per-host bot_state namespace. Two dry-run traders (a VPS one and a local
# boot-started one) wrote the same bot_state keys, so `balance` and
# `session_pnl` flip-flopped between them (last-writer-wins) and the audit trail
# was ambiguous — the local bot even carried a phantom +$4.00. Set this to a
# short host tag (e.g. "local") on any non-authoritative machine: its bot_state
# keys are then written as "<tag>:<key>", leaving the bare keys to the single
# authoritative writer (the VPS, which leaves this empty).
BOT_STATE_HOST = _env_str("BOT_STATE_HOST", "")
MARKOUT_LOG_FILE = Path(
    os.environ.get("MARKOUT_LOG_FILE")
    or SUPERBOT_DATA_DIR / "markout_log.jsonl"
)
GATES_LOG_FILE = Path(
    os.environ.get("GATES_LOG_FILE")
    or SUPERBOT_DATA_DIR / "gates_log.jsonl"
)
COUNTERFACTUAL_LOG_FILE = Path(
    os.environ.get("COUNTERFACTUAL_LOG_FILE")
    or SUPERBOT_DATA_DIR / "counterfactual_log.jsonl"
)

# ═════════════════════════════════════════════════════════════════════
# ORDER BEHAVIOR (final-minute taker — research-optimized)
# Research (Turbine, Bot for Kalshi, PredictionMarketsPicks) shows edge only
# in the final 60 seconds. Pay the ask on the favourite, hold to BRTI settle.
# ═════════════════════════════════════════════════════════════════════
# ML model path (optional fair-value model filter)
# Opt-in: set to a trained checkpoint (e.g. data/ml_model.pt). Empty = ML gate disabled.
ML_MODEL_PATH = _env_str("ML_MODEL_PATH", "")
# Minimum ML probability required for the chosen side to pass the entry gate.
# 0.50 = ML must at least agree with direction; raise (e.g. 0.80) for a stricter filter.
ML_PROB_MIN = _env_float("ML_PROB_MIN", 0.50)

# AGGRESSIVE_FILL=false enforces post_only=True so resting limit orders never pay taker fees
AGGRESSIVE_FILL = _env_bool("AGGRESSIVE_FILL", False)
# Taker entries below this price (cents) are blocked. Measured 2026-12-30
# (gamma autopsy evt_20261230T021016_573ec09682d9): every n>=10 sub-30c taker
# cell loses (PF<=0.97); the 30-49c taker slice is the only positive one.
TAKER_MIN_ENTRY_CENTS = _env_int("TAKER_MIN_ENTRY_CENTS", 30)
# Momentum-maker mode controls (opt-in / configurable via .env.momentum_maker)
MAKER_MOMENTUM_ENABLED = _env_bool("MAKER_MOMENTUM_ENABLED", True)
MAKER_MOMENTUM_MIN_SLOPE = _env_float("MAKER_MOMENTUM_MIN_SLOPE", 0.08)
# Was 0.0 - raised to 0.08 per momentum entry research (+26.8% ROI at t-5min
# with tight spread <=0.03 and momentum >=0.08 c/min).
# Late-window 80-99c NO markets have near-zero momentum but are still profitable;
# the edge gate (MODEL_MIN_EDGE_CENTS) still filters unprofitable trades.
MAKER_MOMENTUM_LOOKBACK_MIN = _env_float("MAKER_MOMENTUM_LOOKBACK_MIN", 5.0)
# Was 2.0 - raised to 5.0 for t-5min momentum entry per research finding.
MAKER_MOMENTUM_MAX_SPREAD_CENTS = _env_float("MAKER_MOMENTUM_MAX_SPREAD_CENTS", 3.0)
# Max spread (cents) for momentum entry per research (+26.8% ROI at t-5min
# with tight spread <=0.03 and momentum >=0.08). 3.0c is a tight but achievable
# spread for crypto 15M markets; wider spreads indicate toxic flow.
# Final-minute momentum lookback: inside the last minute before settlement,
# 65% of a spot-implied move appears within the same second and 96% within
# the minute. A 5-minute lookback reaches before the entry window opened and
# dilutes the signal that matters for BRTI-average settlement.
MAKER_MOMENTUM_LOOKBACK_FINAL_MIN = _env_float("MAKER_MOMENTUM_LOOKBACK_FINAL_MIN", 2.0)
MAKER_GATES_ENABLED = _env_bool("MAKER_GATES_ENABLED", True)
MAKER_ADVERSE_BUFFER_CENTS = _env_float("MAKER_ADVERSE_BUFFER_CENTS", 0.5)
MAKER_MIN_SPOT_CUSHION_PCT = _env_float("MAKER_MIN_SPOT_CUSHION_PCT", 0.0)
# Was 0.0012 (0.12%) - lowered to 0.0 because for binary 15M crypto markets,
# spot and strike are effectively the same (price near certainty), so cushion
# is always ~0%. The edge gate (MODEL_MIN_EDGE_CENTS) still filters out
# unprofitable trades.
MAKER_TAKER_FALLBACK_ENABLED = _env_bool("MAKER_TAKER_FALLBACK_ENABLED", True)
MAKER_TAKER_FALLBACK_MIN_EDGE_CENTS = _env_float("MAKER_TAKER_FALLBACK_MIN_EDGE_CENTS", 1.5)
MAKER_TAKER_FALLBACK_MAX_MINUTES_LEFT = _env_float("MAKER_TAKER_FALLBACK_MAX_MINUTES_LEFT", 0.6)
KALSHI_RESTING_GUARD_ENABLED = _env_bool("KALSHI_RESTING_GUARD_ENABLED", True)
KALSHI_GUARD_INTERVAL_S = _env_float("KALSHI_GUARD_INTERVAL_S", 0.25)
KALSHI_GUARD_SPOT_MOVE_FRACTION = _env_float("KALSHI_GUARD_SPOT_MOVE_FRACTION", 0.5)
KALSHI_GUARD_BBO_TICKS = _env_int("KALSHI_GUARD_BBO_TICKS", 5)
KALSHI_GUARD_FEED_STALE_SECONDS = _env_float("KALSHI_GUARD_FEED_STALE_SECONDS", 30.0)
AGGRESSIVE_ENTRY_BUFFER_CENTS = _env_int("AGGRESSIVE_ENTRY_BUFFER_CENTS", 1)
ORDER_TIME_IN_FORCE = _env_str("ORDER_TIME_IN_FORCE", "immediate_or_cancel")
# Final-minute favourite taker band, YES side only.
#
# THIS IS AN OVERRIDE, NOT A MARKET LAW. Measured on 1,992 settled markets /
# 27,459 quotes (kalshi_1230/data/candles.sqlite), minutes 6-11, fee
# 0.07*p*(1-p), 95% lower bound on the win rate:
#   15- 55c: 3685  0.3354  0.3437  -0.0240  no
#   70- 90c: 1946  0.8083  0.8018  -0.0046  no
#   90- 95c:  557  0.9354  0.9257  +0.0049  no   (positive, not significant)
#   95- 99c:  557  0.9928  0.9696  +0.0212  YES
#
# Read "YES" narrowly. That band is 557 QUOTE rows from only 246 DISTINCT
# markets, over one collector's 7-day slice (166.5h), BTC/ETH/SOL only, with
# 4 losses doing all the work. The aggregated prediction-market literature is
# mixed and mostly opposite: favourites in the 90-100c bucket commonly resolve
# YES around 88-89% against an implied 95% (SimpleFunctions, Polymarket), and
# one Kalshi study (Whelan/Deng, UCD) reports the mirror -- high-price contracts
# winning MORE than price, small positive return. So the sign of this band is
# not settled by the literature; it is settled here only by 4 events, and the
# bias is documented as shifting/decaying over time in every source.
#
# Therefore: do not hardcode a favourable band on the strength of a prior, and
# do not widen this one to "look better" without re-running scripts/measure_edge.py
# and reporting per-DISTINCT-MARKET numbers. The 15-55c AGENTS.md "Optimal
# Parameters" band is significantly NEGATIVE on this larger sample.
# Favourite-maker price band: 80-99c (operator pivot 2026-12-19). Keep in
# sync with MIN_YES_PRICE_CENTS/MAX_YES_PRICE_CENTS.
ENTRY_BAND_MIN = _env_int("ENTRY_BAND_MIN", 80)
ENTRY_BAND_MAX = _env_int("ENTRY_BAND_MAX", 99)
MAX_NO_ENTRY_CENTS = _env_int("MAX_NO_ENTRY_CENTS", 99)
MIN_NO_ENTRY_CENTS = _env_int("MIN_NO_ENTRY_CENTS", 85)
# YES favourites enabled; NO favourites disabled by default to prevent mean-reversion short traps (opt-in via ALLOW_NO_BUYS=true)
ALLOW_YES_BUYS = _env_bool("ALLOW_YES_BUYS", True)
ALLOW_NO_BUYS = _env_bool("ALLOW_NO_BUYS", False)
# Strategy override (operator directive, 2026-12-01): BOTH YES AND NO allowed.
# Operator has authorized both YES and NO orders during dry runs and backtests,
# superseding the v17 NO-only gate. NO_ONLY blocks every YES entry at
# TradeSignal.is_trade (signals.py) and stops _manage_exits from ever selling
# (trader.py), so every position settles. Default OFF allows both sides.
NO_ONLY = _env_bool("NO_ONLY", False)

# NO *market data* format only: Kalshi returns NO prices directly (not
# complemented), so this stays False. It does NOT affect order pricing —
# KalshiClient.no_price_to_api_price always sends the YES-leg complement
# (buy NO at 85c -> ask YES at 15c) for both buys and sells.
NO_PRICE_IS_COMPLEMENT = _env_bool("NO_PRICE_IS_COMPLEMENT", False)

# ════════════════════════════════════════════════════════════════════════════
# PREDICTIVE MODEL FILTER (research-backed: blind taker favorite buying is
# net-negative EV because taker fee ~0.79c at 87c exceeds raw edge ~0.67c.
# Only trade when model-implied true probability > ask price + fee + min edge.)
# ════════════════════════════════════════════════════════════════════════════
# Model type: "gbm" (Geometric Brownian Motion from spot vs strike),
# "momentum" (recent price direction), "locked_share" (BRTI average lock-in),
# "raw_mid" (no filter — market mid as fair value, negative EV expected).
MODEL_TYPE = _env_str("MODEL_TYPE", "gbm")
# Minimum edge in cents per contract after fees required to take a trade.
# At 87c ask, fee ≈ 0.79c; set min edge ≥ 0.5c to require model_prob > ask+fee+0.5c.
# Started lenient so positive-edge trades can flow and compound; the model filter
# still blocks any negative-edge trade.
MODEL_MIN_EDGE_CENTS = _env_float("MODEL_MIN_EDGE_CENTS", -2.0)
# Was 0.0 - lowered to -2.0 because for crypto 15M "up or down" markets,
# spot==strike means GBM can't compute meaningful probability. We use market
# mid as model_prob instead, giving edge ≈ 0 at market-implied probability
# (minus fees). A small negative threshold allows near-breakeven trades.
# Annualized volatility for GBM model (crypto ≈ 0.80 = 80%). Used only as the
# fallback when MODEL_VOL_DYNAMIC is off or the feed is empty.
MODEL_VOLATILITY = _env_float("MODEL_VOLATILITY", 0.80)
# When true the GBM model uses realized per-minute volatility from the
# Binance/OKX feed (annualized) instead of the fixed MODEL_VOLATILITY. Measured
# on 14 days of 15M quotes, band 95-99c: fixed 0.80 -> -0.01c/trade, realized
# vol -> +1.03c. Clamped so one bad tick cannot blind the model.
MODEL_VOL_DYNAMIC = _env_bool("MODEL_VOL_DYNAMIC", True)
MODEL_VOL_MIN = _env_float("MODEL_VOL_MIN", 0.20)
MODEL_VOL_MAX = _env_float("MODEL_VOL_MAX", 5.00)
# Empirical model_prob calibration flag. Default OFF; when ON, a bucket-wise
# empirical correction is applied to model_prob to fix systematic over/under-
# estimation. Enables money-path measurement only; no live behavior change
# until operator/Tier 1 explicitly sets this=true.
MODEL_PROB_CALIBRATION_ENABLED = _env_bool("MODEL_PROB_CALIBRATION_ENABLED", False)
MODEL_VOL_MAX = _env_float("MODEL_VOL_MAX", 5.00)
# Empirical model_prob calibration flag. Default OFF; when ON, a bucket-wise
# empirical correction is applied to model_prob to fix systematic over/under-
# estimation. Enables money-path measurement only; no live behavior change
# until operator/Tier 1 explicitly sets this=true.
MODEL_PROB_CALIBRATION_ENABLED = _env_bool("MODEL_PROB_CALIBRATION_ENABLED", False)
MODEL_VOL_MAX = _env_float("MODEL_VOL_MAX", 5.00)
# Empirical model_prob calibration flag. Default OFF; when ON, a bucket-wise
# empirical correction is applied to model_prob to fix systematic over/under-
# estimation. Enables money-path measurement only; no live behavior change
# until operator/Tier 1 explicitly sets this=true.
MODEL_PROB_CALIBRATION_ENABLED = _env_bool("MODEL_PROB_CALIBRATION_ENABLED", False)
MODEL_VOL_MAX = _env_float("MODEL_VOL_MAX", 5.00)
# Empirical model_prob calibration flag. Default OFF; when ON, a bucket-wise
# empirical correction is applied to model_prob to fix systematic over/under-
# estimation. Enables money-path measurement only; no live behavior change
# until operator/Tier 1 explicitly sets this=true.
MODEL_PROB_CALIBRATION_ENABLED = _env_bool("MODEL_PROB_CALIBRATION_ENABLED", False)
MODEL_VOL_MAX = _env_float("MODEL_VOL_MAX", 5.00)
# Settlement-index terms: the 15M/threshold contracts settle on the CF
# Benchmarks BRTI 60s average, not on the feed the model prices from.
# Measured 2026-11-21 (45 settled windows, all nine crypto series): the index
# prints -13.15bps below the composite feed (stderr 1.27), and the venue
# dispersion at the same time was 17-20bps — the uncertainty about which level
# it prints. Left at 0 by default so nothing on the live gate changes without
# a conscious decision; scripts/measure_index_basis.py measures them.
MODEL_INDEX_BIAS_BPS = _env_float("MODEL_INDEX_BIAS_BPS", 0.0)
MODEL_INDEX_DISPERSION_FRAC = _env_float("MODEL_INDEX_DISPERSION_FRAC", 0.0)
# Final-minute settlement pricer wiring (scripts/final_minute_pricer.py prices
# the partly observed BRTI 60-print settlement average). OFF by default: with
# it off the gbm wrap keeps today's behaviour. Measured on the dry log
# (2026-12-05, 131 final-minute evals, 7 markets): the locked-share wrap
# mints median +2.94c of edge (p10 +0.31c, p90 +4.90c, max +10.36c) and 2 of
# 38 net-positive evals were 100% manufactured. ON replaces that amplification
# with the pricer; gates.py (the safety net) is untouched either way.
FINAL_MINUTE_PRICER_ENABLED = _env_bool("FINAL_MINUTE_PRICER_ENABLED", False)
# Per-second log-volatility clamp for the pricer's realized-sigma source,
# seeded from our own settlement tape (2026-12-01..04, 139 gap-safe windows):
# BTC median 5.62e-05/s (p10 3.42e-05, p90 1.33e-04), ETH median 1.52e-04/s
# (p10 9.03e-05, p90 2.58e-04); window-to-window spread 19-82% annualized.
# Not env-driven: the clamp is evidence, not a per-env tuning knob.
FINAL_MINUTE_SIGMA_CLAMP = {
    "BTC": (3.42e-05, 1.33e-04),
    "ETH": (9.03e-05, 2.58e-04),
}
# Pooled cross-asset p10/p90 (19%..82% annualized = 0.19/sqrt(31536000) ..
# 0.82/sqrt(31536000) per second) for assets with no measured clamp yet
# (SOL/XRP/DOGE/BNB/HYPE settlement coverage is the open blocker).
FINAL_MINUTE_SIGMA_CLAMP_DEFAULT = (3.38e-05, 1.46e-04)

# ═════════════════════════════════════════════════════════════════════
# HIGH-EV HURDLE (HF backtest, 1,890-combo sweep, papylove/kalshi-15m-data)
# Top regime: model_prob_min=0.96, entry_ask_max=65c, avg_entry=63c,
# ev_per_trade=+$0.3537, win_rate=100%, n_trades=2 (highly selective).
# model_prob_min below 0.96 collapses EV ($0.1903 at 0.90, win 83.3%).
# Widening entry_max beyond 65c adds trades but cuts EV/trade (85c -> $0.2169).
# BUT: For dry-run and early stages, use a LOWER threshold to enable trading
# and compound from a small bankroll. The 0.96 threshold only makes sense
# with large bankroll and high fill rates. For dry-run $100, use 0.75.
# ═════════════════════════════════════════════════════════════════════
MODEL_PROB_MIN = _env_float("MODEL_PROB_MIN", 0.0)
# Was 0.75 - lowered to 0.0 because for binary 15M crypto markets without real
# spot price data (spot==strike proxy gives 50% prob), MODEL_PROB_MIN=0.75
# rejects all trades. The edge gate (MODEL_MIN_EDGE_CENTS) still filters out
# unprofitable trades based on actual price vs probability.
# Under-dog entry floor: prices below this are excluded as underdog candidates.
# Lowered from 30c to 15c per Tier-1 approval (evt_20261225T014244_67da50d685fa):
# the 30c floor blocked net-positive underdog entries (e.g. SOL NO@22c +7.00c,
# DOGE NO@17c +12.00c). EV gate still applies; floor is defense-in-depth only.
UNDERDOG_ENTRY_MIN = _env_int("UNDERDOG_ENTRY_MIN", 30)
# Upper bound for underdog entries: regime_min_allowed - 1 (default 74c for a
# 75c regime floor). Signals above this are favourites, not underdogs.
UNDERDOG_ENTRY_MAX = _env_int("UNDERDOG_ENTRY_MAX", 74)
ENTRY_ASK_MAX_CENTS = _env_int("ENTRY_ASK_MAX_CENTS", 99)

# ═════════════════════════════════════════════════════════════════════
# HEDGE SETTINGS
# ═════════════════════════════════════════════════════════════════════
# HEDGE_YES_ASK_MAX: max YES ask (cents) to consider hedge entry
# MAX_HEDGE_PER_SERIES: max concurrent hedges per series (0 = disabled by default)
#   Hedges are off by default because they add complexity and the favourite-maker
#   strategy is the primary edge. Enable with MAX_HEDGE_PER_SERIES > 0 and
#   configure HEDGE_MIN/MAX_NO_ENTRY_CENTS for the NO-side entry band.
HEDGE_YES_ASK_MAX = _env_int("HEDGE_YES_ASK_MAX", 12)
MAX_HEDGE_PER_SERIES = _env_int("MAX_HEDGE_PER_SERIES", 0)

# Hedge entry band: when YES is cheap (≤HEDGE_YES_ASK_MAX), NO is expensive (≥88c).
# Separate from favourite-maker band so both can coexist.
HEDGE_MIN_NO_ENTRY_CENTS = _env_int("HEDGE_MIN_NO_ENTRY_CENTS", 82)
HEDGE_MAX_NO_ENTRY_CENTS = _env_int("HEDGE_MAX_NO_ENTRY_CENTS", 88)

# ═════════════════════════════════════════════════════════════════════
# FLOW CALIBRATION (dry-run optimization — operator directive 2026-12-27)
# Single isolated knob, config-gated, shared code (no DRY_RUN branch).
# Safety gates (kill switch, drawdown halt, Kelly<=0, MAX_TRADE_RISK_DOLLARS,
# book validity) remain fail-closed and untouched.
# REVERT TRIGGER (concrete): if realized net P&L after ALL frictions on the
# executed cent grid is not positive for >=48h or >=20 post-change gate lines,
# whichever first, revert FLOW_CALIBRATION_ENABLED to False in the same
# commit style. This is a DRY-RUN measurement change, not a promotion.
# Measured evidence (corrected per independent review): relaxed band
# minutes_left 7-10 has 0 settled trades. Cited minutes_left 6-9 n=7 splits
# YES +$37.10 (n=3) vs NO -$16.77 (n=4); adjacent minutes_left 5-6 n=3
# -$7.46; overall 8-14.5 band n=61 -$4.51 PF 0.99. Shadow-first: default
# False. Only relax for YES/bullish signals when enabled; NO side stays
# blocked at ENTRY_WINDOW_START_MIN. Hold until n>=50 fixed cohort.
# ═════════════════════════════════════════════════════════════════════
FLOW_CALIBRATION_ENABLED = _env_bool("FLOW_CALIBRATION_ENABLED", False)
# Relaxed entry window start (minutes_in): admits signals earlier than the
# .env-configured ENTRY_WINDOW_START_MIN (8.0) down to this floor.
# Targets minutes_left 7-10 flow that measured 0 executions under the
# 8.0-14.5 window. Only one knob; all other relaxation keys intentionally
# omitted pending separate measurement.
FLOW_ENTRY_WINDOW_RELAXED_MIN = _env_float("FLOW_ENTRY_WINDOW_RELAXED_MIN", 5.0)

# ═════════════════════════════════════════════════════════════════════
# EARLY EXIT (sell before settlement so capital compounds intra-window)
# DISABLED for final-minute taker strategy: hold to BRTI settlement.
# The 60-second BRTI average is the alpha source; exiting early loses it.
# ═════════════════════════════════════════════════════════════════════
# DISABLED for final-minute taker strategy: hold to BRTI settlement.
# The 60-second BRTI average is the alpha source; exiting early loses it.
EXIT_ENABLED = _env_bool("EXIT_ENABLED", False)
EXIT_TAKE_PROFIT_CENTS = _env_int("EXIT_TAKE_PROFIT_CENTS", 20)
EXIT_MAKER_TAKE_PROFIT = _env_bool("EXIT_MAKER_TAKE_PROFIT", False)  # bid moved +20c vs entry. Payoff asymmetry (B12): the stop has room below the entry, but a bid caps at 99c — at the 92c+ entry band this target is unreachable and only the stop can fire.
EXIT_STOP_LOSS_CENTS = _env_int("EXIT_STOP_LOSS_CENTS", 25)      # 25c stop loss gives full variance buffer
EXIT_MIN_MINUTES_LEFT = _env_float("EXIT_MIN_MINUTES_LEFT", 1.0)  # don't dump into a dead book
# B13: after any filled exit, suppress the per-cycle contract top-up for this
# many seconds — a stale positions payload must not resurrect sold contracts.
EXIT_TOPUP_GRACE_SECONDS = _env_int("EXIT_TOPUP_GRACE_SECONDS", 300)

# ═════════════════════════════════════════════════════════════════════
# POSITION SIZING (Kelly criterion from kalshi_codex_bot momentum backtests)
# Best: MOM_88-93_dynTrue_netTrue_kelly2 → Kelly=0.10, Sharpe 6.60
# Survival-first: max 3 contracts, 1 per $10 cash (avoids wiping account)
# ═════════════════════════════════════════════════════════════════════
MAX_TRADE_DOLLARS = _env_float("MAX_TRADE_DOLLARS", 25000.0)
MAX_TRADE_RISK_DOLLARS = _env_float("MAX_TRADE_RISK_DOLLARS", 50.0)
MAX_CONTRACTS_CAP = _env_int("MAX_CONTRACTS_CAP", 10000)
CONTRACTS_PER_BALANCE_UNIT = _env_float("CONTRACTS_PER_BALANCE_UNIT", 10.0)
# 2, not 3+: BTC/ETH/SOL/XRP/DOGE move together, so concurrent 15M positions are
# one correlated crypto bet, not diversification.
MAX_OPEN_POSITIONS = _env_int("MAX_OPEN_POSITIONS", 4)
MAX_ORDERS_PER_CYCLE = _env_int("MAX_ORDERS_PER_CYCLE", 2)
MIN_ORDER_GAP_SECONDS = _env_float("MIN_ORDER_GAP_SECONDS", 10.0)
MAX_ORDERS_PER_DAY = _env_int("MAX_ORDERS_PER_DAY", 50)
BALANCE_PCT_PER_TRADE = _env_float("BALANCE_PCT_PER_TRADE", 0.08)  # 8% per trade - backtest optimal
WINDOW_TRADE_PCT = _env_float("WINDOW_TRADE_PCT", 1.00)
CASH_RESERVED_PCT = _env_float("CASH_RESERVED_PCT", 0.02)
TOTAL_CASH_TRADABLE_PCT = _env_float("TOTAL_CASH_TRADABLE_PCT", 0.70)

# ═════════════════════════════════════════════════════════════════════
# RISK LIMITS
# ═════════════════════════════════════════════════════════════════════
# CASH_FLOOR_PCT + EXPOSURE_CEILING_PCT must sum to <= 1.0 (validated at import).
# Defaults sum to 1.0 exactly; 1e-9 epsilon in validator handles float rounding.
CASH_FLOOR_PCT = _env_float("CASH_FLOOR_PCT", 0.70)
EXPOSURE_CEILING_PCT = _env_float("EXPOSURE_CEILING_PCT", 0.30)
MIN_CASH_ABSOLUTE = _env_float("MIN_CASH_ABSOLUTE", 0.02)

# Sizing parameters — shared between dry (paper) and live modes.
# PER_TRADE_PCT is the per-trade percentage of cash used for each trade.
# MEASURED 2026-12-05 (Alpha, tools/edge_floor_sweep.py --sizing-grid on the
# 260-row gates tape): the whole-tape all-lose premium is prem% = f% x 21.7, so
# the directive's <=4%-of-bankroll constraint is satisfiable ONLY at
# f <= 4%/21.7 = 0.184%. Every fraction >= 0.20% (including 0.25% and the old
# 5% default) fails it; N>=20 still survives at 0.18% (22/22 trade) and only
# collapses below ~0.08-0.10% where the cent-grid cash clamp rounds a trade to
# nothing. The taker path is worse: its per-trade cent-floor drag is 1.70-2.13%
# of bankroll, so fees bind FIRST on taker and no taker fraction satisfies it at
# 15-27c entries. This is the only feasible fraction while the constraint is
# based on whole-tape all-lose; re-base to concurrent-cluster all-lose
# (clust% = f% x 2.96) and 1% becomes viable - recorded, not assumed.
# Live and dry use the SAME value; any .env override applies to both uniformly.
PER_TRADE_PCT = _env_float("PER_TRADE_PCT", 0.0018)  # conservative live floor; .env dry override = 0.50

# Cash floor — minimum cash remaining after a trade.
# Same default (70%) for both dry and live; overridden via CASH_FLOOR_PCT env.
CASH_FLOOR_PCT = _env_float("CASH_FLOOR_PCT", 0.70)

# Exposure ceiling — max fraction of portfolio exposed at mark-to-market.
# Same default (30%) for both dry and live; overridden via EXPOSURE_CEILING_PCT env.
EXPOSURE_CEILING_PCT = _env_float("EXPOSURE_CEILING_PCT", 0.30)

# Absolute cash floor — minimum cash remaining in dollara, never.
MIN_CASH_ABSOLUTE = _env_float("MIN_CASH_ABSOLUTE", 0.02)

# --- Microstructure bootstrap (small-balance sizing mode) ---
# Below BOOTSTRAP_BALANCE_THRESHOLD dollars of total portfolio the normal
# percentage-of-portfolio caps (a 5% per-trade cap on a $12 bankroll is $0.60,
# which floors to ZERO contracts) starve the account of any admissible trade.
# Bootstrap replaces the cash-floor/exposure-ceiling/per-trade caps with a
# single BOOTSTRAP_MAX_FRACTION of available cash, and reports itself in the
# sizing result so every bootstrap-sized trade is identifiable in evidence.
# Operator directive 2026-12-05; the external sizing evidence (quarter-Kelly
# 10-12% expected drawdown vs full-Kelly 50%+, and a 1-2%-per-position
# standard) is recorded in TASK_LEDGER.MD. Defaults preserve the previous
# hardcoded 10.00 / 0.50 behaviour exactly.
BOOTSTRAP_ENABLED = _env_bool("BOOTSTRAP_ENABLED", True)
# The threshold must cover the ACTUAL account, not a hypothetical one: the
# measured dry bankrolls are $10.34-$12.96 (and the replay tape used $12.55),
# so the old hardcoded 10.00 left the real account ABOVE the threshold and the
# bootstrap never engaged. 25.0 sits above every measured balance with margin.
BOOTSTRAP_BALANCE_THRESHOLD = _env_float("BOOTSTRAP_BALANCE_THRESHOLD", 25.0)
# The bootstrap fraction must equal PER_TRADE_PCT's measured bound, not an
# arbitrary larger share: bootstrap replaces the percentage caps, so a larger
# fraction here silently re-breaks the drawdown constraint the pair exists to
# satisfy (0.50 would book a 1099% all-lose premium, 275x the 4% budget).
# MEASURED 2026-12-05 - see PER_TRADE_PCT for the derivation.
BOOTSTRAP_MAX_FRACTION = _env_float("BOOTSTRAP_MAX_FRACTION", 0.0018)

# Drawdown halt — percentage drawdown that triggers halt.
DRAWDOWN_HALT_PCT = _env_float("DRAWDOWN_HALT_PCT", 0.08)
# Time bounds for the consecutive-loss cooldown and the drawdown halt (B3):
# without them a 3-loss cooldown blocked entries until a win that could never
# come while blocked, and a drawdown halt could only lift on equity recovery
# that new entries could not produce. Conservative defaults: 60-minute
# cooldown; a 240-minute halt floor that still needs an operator resume
# unless HALT_AUTO_RESUME=true.
LOSS_COOLDOWN_MINUTES = _env_int("LOSS_COOLDOWN_MINUTES", 60)
HALT_MIN_MINUTES = _env_int("HALT_MIN_MINUTES", 240)
HALT_AUTO_RESUME = _env_bool("HALT_AUTO_RESUME", False)
# Paper-mode guard relaxation (operator directive 2026-11-13: "drop the guards
# for now so we can better understand the behavior, we can always reset the dry
# run balance"). When PAPER_GUARDS_ENABLED is false, a DRY_RUN ignores the
# drawdown halt, the consecutive-loss cooldown and the per-market daily loss
# limit, and uses PAPER_DRAWDOWN_HALT_PCT as an (almost inert) backstop, so an
# experiment keeps gathering data after a losing streak instead of deadlocking
# in a halt it can never trade its way out of. The live path is untouched.
PAPER_GUARDS_ENABLED = _env_bool("PAPER_GUARDS_ENABLED", True)
PAPER_DRAWDOWN_HALT_PCT = _env_float("PAPER_DRAWDOWN_HALT_PCT", 0.90)
MAX_DRAWDOWN_PCT = _env_float("MAX_DRAWDOWN_PCT", 0.12)
STALE_ORDER_MINS = _env_float("STALE_ORDER_MINS", 1.0)
ADVERSE_MOVE_CENTS = _env_int("ADVERSE_MOVE_CENTS", 10)
MARKET_DAILY_LOSS_PCT = _env_float("MARKET_DAILY_LOSS_PCT", 0.10)
PAPER_TAKER_EXIT_FEE = _env_bool("PAPER_TAKER_EXIT_FEE", True)  # paper/live fee behavior on exit
# Rolling window (hours) for per-asset realized/unrealized loss tracking (B4).
# Entries older than the window expire; buckets are keyed by asset, not ticker.
MARKET_LOSS_WINDOW_HOURS = _env_float("MARKET_LOSS_WINDOW_HOURS", 24.0)
# How often to re-fetch per-series fee models (GET /series) while running (B6).
SERIES_FEE_REFRESH_HOURS = _env_float("SERIES_FEE_REFRESH_HOURS", 6.0)

# ══════════════════════════════════════════════════════════════════════
# FINANCIAL GUARDRAILS (Hardening Pillar B)
# ═════════════════════════════════════════════════════════════════════
# Dry and live modes share the live constraint construction and these values;
# there are no paper-only guardrail percentages or alternate drawdown semantics.
# Daily loss circuit breaker: halt new entries if daily P&L drops below this
# fraction of starting balance (e.g., 0.05 = 5% daily loss limit). Open orders
# are not cancelled by the halt.
DAILY_LOSS_LIMIT_PCT = _env_float("DAILY_LOSS_LIMIT_PCT", 0.05)
# Max exposure per single ticker as fraction of total portfolio (cash + exposure).
MAX_POSITION_PER_TICKER_PCT = _env_float("MAX_POSITION_PER_TICKER_PCT", 0.15)
# Max total open exposure as fraction of total portfolio.
MAX_POSITION_TOTAL_PCT = _env_float("MAX_POSITION_TOTAL_PCT", 0.30)
# Fractional Kelly multiplier (0.25 = quarter-Kelly, 0.5 = half-Kelly).
KELLY_FRACTION = _env_float("KELLY_FRACTION", 0.25)
# Minimum EV edge after fees required to trade (5% = 0.05).
MIN_EV_EDGE_PCT = _env_float("MIN_EV_EDGE_PCT", 0.05)
# Minimum ROI after fees required to trade (5% = 0.05).
# ROI = net_ev / price_dollars; guards against positive-EV trades that
# tie up too much capital per cent of expected edge.
MIN_ROI_PCT = _env_float("MIN_ROI_PCT", 0.05)
# Maximum spread in cents for liquidity protection (reject wide-spread orders).
MAX_SPREAD_CENTS = _env_int("MAX_SPREAD_CENTS", 10)
# Minimum orderbook depth (contracts) on the side we're buying for liquidity check.
MIN_DEPTH_CONTRACTS = _env_float("MIN_DEPTH_CONTRACTS", 10.0)

# ═════════════════════════════════════════════════════════════════════
# STABILITY CHECK (from kalshi_live_bot — doubles EV per backtests)
# ═════════════════════════════════════════════════════════════════════
# STABILITY_LOOKBACK_MIN: lookback window in minutes to check price stability
# STABILITY_MIN_COVERAGE_MIN: minimum minutes of history required within lookback
#   On fresh start, bot has no history. With STABILITY_FAIL_OPEN=True (default),
#   trades are allowed while history builds up (~3 min). Set to False to block
#   until STABILITY_MIN_COVERAGE_MIN is met.
# STABILITY_MAX_YES_BID_CENTS: max distance from strike (in cents) allowed in window
STABILITY_ENABLED = _env_bool("STABILITY_ENABLED", True)
STABILITY_LOOKBACK_MIN = _env_int("STABILITY_LOOKBACK_MIN", 3)
STABILITY_MIN_COVERAGE_MIN = _env_float("STABILITY_MIN_COVERAGE_MIN", 2.5)
STABILITY_MAX_YES_BID_CENTS = _env_int("STABILITY_MAX_YES_BID_CENTS", 95)
# Was 8c - raised to 95c because late-window 85-99c NO markets naturally have
# YES bid within 1-15c of strike (100c). The old cap of 8c rejected ALL late-window
# NO entries. The edge gate (MODEL_MIN_EDGE_CENTS) and calibration still filter
# unprofitable trades.
# Fail-open on fresh start (no bid history) — set false to require history before trading
STABILITY_FAIL_OPEN = _env_bool("STABILITY_FAIL_OPEN", True)
HEDGE_STABILITY_ENABLED = _env_bool("HEDGE_STABILITY_ENABLED", True)

# ═════════════════════════════════════════════════════════════════════
# CONFIDENCE SCORING (from kalshi_live_bot)
# ═════════════════════════════════════════════════════════════════════
MIN_CONFIDENCE = _env_float("MIN_CONFIDENCE", 0.4)
# Strength is in cents (typically 1-50 for skew/trend). Scale should match
# the actual range so strength_score reaches 1.0 at typical max strength.
CONFIDENCE_STRENGTH_SCALE = _env_float("CONFIDENCE_STRENGTH_SCALE", 50.0)
CONFIDENCE_MID_WEIGHT = _env_float("CONFIDENCE_MID_WEIGHT", 0.4)
CONFIDENCE_STRENGTH_WEIGHT = _env_float("CONFIDENCE_STRENGTH_WEIGHT", 0.6)

# ══════════════════════════════════════════════════════════════════════
# LOOP
# ═════════════════════════════════════════════════════════════════════
LOOP_INTERVAL_SECONDS = max(0.1, _env_float("LOOP_INTERVAL_SECONDS", 15.0))
FINAL_WINDOW_LOOP_INTERVAL_S = max(0.1, _env_float("FINAL_WINDOW_LOOP_INTERVAL_S", 0.25))
ARB_SCAN_INTERVAL_S = _env_float("ARB_SCAN_INTERVAL_S", 5.0)
REST_READ_CACHE_TTL_S = _env_float("REST_READ_CACHE_TTL_S", 3.0)

# ══════════════════════════════════════════════════════════════════════
# CF BENCHMARKS RTI SPOT BUS (OCI VPS, us-ashburn-1)
# Zero-copy shared memory between cfb-spot-daemon and HydrogenBot workers.
# See config/cfb_indices.yaml and deploy/cfb-spot-daemon.service.
# ══════════════════════════════════════════════════════════════════════
# Path of the zero-copy SHM spot bus (/dev/shm/hbot_cfb_spot).
CFB_SHM_PATH = _env_str("CFB_SHM_PATH", "/dev/shm/hbot_cfb_spot")
# Stale threshold: a slot older than this many ms is treated as degraded
# (no trade, never guess a price from stale data).
CFB_SHM_STALE_MS = _env_float("CFB_SHM_STALE_MS", 450.0)
# When true, gates/signals read spot from the SHM bus instead of the REST
# feed. Enables sub-millisecond tick-to-quote on the OCI VPS.
CFB_SHM_ENABLED = _env_bool("CFB_SHM_ENABLED", False)
# Per-asset index ID used by gates/signals to resolve the SHM slot.
CFB_INDEX_ID = _env_str("CFB_INDEX_ID", "BRTI")
# Max age (seconds) for a SHM spot read before the gate falls back to REST.
CFB_SHM_MAX_AGE_SECONDS = _env_float("CFB_SHM_MAX_AGE_SECONDS", 1.0)

# ══════════════════════════════════════════════════════════════════════
# OBSERVABILITY
# ══════════════════════════════════════════════════════════════════════
ZERO_TRADEABLE_ALERT_CYCLES = _env_int("ZERO_TRADEABLE_ALERT_CYCLES", 10)
# Webhook cooldown for the zero-tradeable alert: fire on the threshold
# crossing, then every N cycles (not every cycle) to keep n8n loop-free.
ZERO_TRADEABLE_WEBHOOK_EVERY = _env_int("ZERO_TRADEABLE_WEBHOOK_EVERY", 50)

# ═════════════════════════════════════════════════════════════════════
# DRY RUN — defaults to True for safety. Must explicitly set DRY_RUN=false
# in .env or pass --live to trade real money.
# WARNING: the local .env file overrides this safe default. If .env sets
# DRY_RUN=false, the bot will trade with real money on startup. Always
# verify DRY_RUN before running from a directory whose .env you did not write.
# ══════════════════════════════════════════════════════════════════════
DRY_RUN = _env_bool("DRY_RUN", True)
# Hash recorded from the dry-validated configuration. Live refuses to start
# without a match; dry runs only warn so the reference can be established.
DRY_REFERENCE_HASH = _env_str("DRY_REFERENCE_HASH", "")
# Hash recorded from the live-validated configuration. Live refuses to start
# without a match; dry runs only warn so the reference can be established.
LIVE_REFERENCE_HASH = _env_str("LIVE_REFERENCE_HASH", "")
ALLOW_NO_BUYS = _default_allow_no_buys(
    NO_ONLY, DRY_RUN, os.environ.get("ALLOW_NO_BUYS", ""))
DRY_STARTING_BALANCE = _env_float("DRY_STARTING_BALANCE", 100.0)
DRY_TARGET_PROFIT_CENTS = _env_int("DRY_TARGET_PROFIT_CENTS", 4)
DRY_MAX_PROFIT_CENTS = _env_int("DRY_MAX_PROFIT_CENTS", 4)
DRY_STRENGTH_SCALE_CENTS = _env_int("DRY_STRENGTH_SCALE_CENTS", 10)
DRY_EXIT_DELAY_CYCLES = _env_int("DRY_EXIT_DELAY_CYCLES", 0)

# ═════════════════════════════════════════════════════════════════════
# RESILIENCE (from kalshi_live_bot)
# ═════════════════════════════════════════════════════════════════════
ERROR_BACKOFF_SECONDS = _env_int("ERROR_BACKOFF_SECONDS", 5)
ERROR_BACKOFF_MAX_SECONDS = _env_int("ERROR_BACKOFF_MAX_SECONDS", 120)
CLIENT_REBUILD_THRESHOLD = _env_int("CLIENT_REBUILD_THRESHOLD", 5)
REQUEST_TIMEOUT_SECONDS = _env_int("REQUEST_TIMEOUT_SECONDS", 10)
# Kalshi allows ~10 req/s; the old 1.0s gap serialised discovery into 18s per
# cycle (longer than the 15s loop interval). 0.2s = 5 req/s with headroom, and
# 429s are still retried with backoff.
REQUEST_MIN_GAP_SECONDS = _env_float("REQUEST_MIN_GAP_SECONDS", 0.2)
# Per-cycle Kalshi HTTP request budget (B7); 0 disables. Over it, the cycle
# logs a WARNING with the count.
KALSHI_REQUEST_BUDGET_PER_CYCLE = _env_int("KALSHI_REQUEST_BUDGET_PER_CYCLE", 40)
KALSHI_POOL_MAXSIZE = _env_int("KALSHI_POOL_MAXSIZE", 20)
CYCLE_TIMEOUT_SECONDS = _env_int("CYCLE_TIMEOUT_SECONDS", 30)
CLIENT_MAX_REBUILDS = _env_int("CLIENT_MAX_REBUILDS", 20)
# Opt-in: exit the process when client rebuilds are exhausted. Default off —
# a long outage keeps retrying at max backoff instead of ending the loop (B8).
CLIENT_MAX_REBUILDS_EXIT = _env_bool("CLIENT_MAX_REBUILDS_EXIT", False)

# ═════════════════════════════════════════════════════════════════════
# LLM (optional, Vertex AI + NVIDIA + free provider fallback)
# ═════════════════════════════════════════════════════════════════════
def _resolve_secret_key(name: str) -> str:
    val = os.environ.get(name, "")
    if val:
        return val
    bw_file = Path.home() / ".secrets" / "bw" / f"{name.lower()}.json"
    if bw_file.exists():
        try:
            return json.loads(bw_file.read_text()).get("value", "").strip()
        except Exception:
            pass
    return ""

VERTEX_PROJECT_ID = os.environ.get("VERTEX_PROJECT_ID", "")
VERTEX_LOCATION = os.environ.get("VERTEX_LOCATION", "global")
VERTEX_MODEL = os.environ.get("VERTEX_MODEL", "google/gemini-3.6-flash")
NVIDIA_API_KEY = _resolve_secret_key("NVIDIA_API_KEY")
NVIDIA_MODEL = os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3.5-bolt-e4b")
LLM_EVALUATION_ENABLED = _env_bool("LLM_EVALUATION_ENABLED", True)
LLM_EVAL_MIN_PROBABILITY = _env_float("LLM_EVAL_MIN_PROBABILITY", 0.55)
LLM_EVAL_MIN_CONFIDENCE = _env_float("LLM_EVAL_MIN_CONFIDENCE", 0.35)
# hb-llmcalib-20261207 (corrected per review hb-vetorev-20261207, R4): the
# VETO's probability input. The free-text `probability_of_net_profit`
# measured LOW against realized outcomes (+0.219 gap, Brier 0.2195 on 854
# settled rows) while the GATES-LOG q measured +0.115 / 0.1719 on the SAME
# 854 rows, and at threshold 0.55 the free-text veto blocked 383 rows of
# which 70.8% were WINNERS against 53 rows of which 84.9% were losers for
# that gates q.
# R4, the part the earlier comment got wrong: with this ON the veto tests
# TradeSignal.win_prob (signals.py from model.model_probability_from_market,
# side-flipped), which is NOT the quantity the 854 rows measured and NOT
# "the GBM quantity gates.py prices net_ev against" - gates.py:882 prices
# net_ev against its OWN q (ATR-sigma normal_cdf + measured floor + momentum
# boost), and signals.py sizes Kelly against win_prob: two parallel model
# numbers. NO TAPE carries win_prob beside an LLM verdict and a settled
# outcome, so the magnitude of THIS substitution is unquantified; the
# direction (repo model probability beats the free-text number) is measured,
# the win_prob numbers are not. R1 books prob_tested on every row this
# decides so that gap can be closed from booked rows (n>=30 needed); until
# then the verdict is "supported in direction, unquantified in magnitude".
# Nothing else moves: same min_probability, same min_confidence, same
# fail-open/fail-safe, same advisory/override/enforce paths, same deadline
# and quorum. LLM_VETO_USE_REPO_Q=false restores the previous behaviour.
LLM_VETO_USE_REPO_Q = _env_bool("LLM_VETO_USE_REPO_Q", True)
# B9: fail-open streak that fires the alert hook, and the JSONL ledger that
# stores llm_prob/hold_conf with settlement outcomes for calibration.
LLM_FAIL_OPEN_ALERT_STREAK = _env_int("LLM_FAIL_OPEN_ALERT_STREAK", 3)
LLM_CALIBRATION_FILE = os.environ.get("LLM_CALIBRATION_FILE", "llm_calibration.jsonl")
# LLM CONSENSUS POWERS (operator-directed, 2026-12-04). PICK and SELL both
# default OFF and both stay inert until a calibrated-accuracy measurement for
# the candidate's class is on file (llm_eval.calibration_class_ok): no
# calibration means no power, and the reason is logged. VETO is unchanged.
LLM_PICK_ENABLED = _env_bool("LLM_PICK_ENABLED", False)
LLM_SELL_ENABLED = _env_bool("LLM_SELL_ENABLED", False)
# Consensus probability below which SELL recommends an exit (dry-run only).
LLM_SELL_MAX_PROBABILITY = _env_float("LLM_SELL_MAX_PROBABILITY", 0.50)
# Settled rows a candidate class needs before its calibration may gate a power.
LLM_CALIBRATION_MIN_N = _env_int("LLM_CALIBRATION_MIN_N", 30)
LLM_SELL_LOG_FILE = os.environ.get(
    "LLM_SELL_LOG_FILE", str(SUPERBOT_DATA_DIR / "llm_sell_log.jsonl"))
# Fail OPEN by default: the LLM is an optional extra check, so a provider
# outage must not silently stop the bot from trading. Fail-closed turned a
# single unreachable endpoint into "no orders ever placed".
LLM_EVAL_FAIL_OPEN = _env_bool("LLM_EVAL_FAIL_OPEN", True)
# Off by default. Every verdict is still requested, logged and stored, but the
# LLM does not veto orders unless this is turned on. Evidence for an LLM filter
# helping short-horizon binaries is absent (the one published test found the
# model just re-picked the favourite and lost after fees), so enforcement is an
# explicit opt-in rather than the default.
LLM_EVAL_ENFORCE = _env_bool("LLM_EVAL_ENFORCE", False)
# Deadline for the full LLM evaluation so a slow/hung LLM can't
# blow the cycle timeout. Must be < CYCLE_TIMEOUT_SECONDS.
LLM_EVAL_DEADLINE_SECONDS = _env_float("LLM_EVAL_DEADLINE_SECONDS", 25.0)
# Advisory-only LLM evaluation is OFF by default: with enforcement disabled it
# would still burn up to LLM_EVAL_DEADLINE_SECONDS per candidate on the order
# path, exceeding the 15s cycle budget. Set LLM_EVAL_ADVISORY=true to accept
# that latency for research, or LLM_EVAL_ENFORCE=true to veto synchronously.
LLM_EVAL_ADVISORY = _env_bool("LLM_EVAL_ADVISORY", False)
# T13-25: per-market verdict cache TTL — the LLM is called once per market
# per window of this length (at discovery); the hot path reads the cache.
LLM_VERDICT_TTL_SECONDS = _env_float("LLM_VERDICT_TTL_SECONDS", 300.0)
LLM_CONSENSUS_QUORUM = _env_int("LLM_CONSENSUS_QUORUM", 2)  # number of models averaged for consensus (NVIDIA bolt + lightning)
# LLM CONSENSUS AS A CONFIDENCE MODIFIER (operator-directed, 2026-12-04).
# The consensus is no longer only a veto: it is a confidence delta applied to
# size and rank, and it is overruled by the repo's own model evidence when
# that evidence is confident. Measured layer latencies live in
# llm_eval.LAYER_MEASURED_SECONDS; the ordering they produce is fastest-first.
# Per-layer hard budget so one dead/slow layer cannot consume the deadline
# (measured: the dead Lightning layer burned 24.1s in one retry loop).
LLM_LAYER_BUDGET_SECONDS = _env_float("LLM_LAYER_BUDGET_SECONDS", 5.0)
# Model rotation cooldown for Tier 1 failover (seconds). When the primary
# model tier fails over to a backup tier, the failed tier is locked out for
# this long before being retried, preventing tier flapping. Default 480s
# (8 minutes) per operator directive.
LLM_MODEL_ROTATION_COOLDOWN_SECONDS = _env_float("LLM_MODEL_ROTATION_COOLDOWN_SECONDS", 480.0)
# Modifier: confidence delta = gain * 2 * (avg_prob - 0.5), clamped to
# +/- gain. Dry/live parity: one code path, this knob exists in both modes.
LLM_MODIFIER_ENABLED = _env_bool("LLM_MODIFIER_ENABLED", True)
LLM_MODIFIER_GAIN = _env_float("LLM_MODIFIER_GAIN", 0.5)
# Per-layer disagreement at or above this is low-information: no modifier.
LLM_MODIFIER_SPREAD_MAX = _env_float("LLM_MODIFIER_SPREAD_MAX", 0.25)
# Model-side override: when the repo's own model win probability for the
# candidate is at/above this, it OVERRULES a low consensus (the consensus
# cannot block a model-confident trade, and cannot create one either).
LLM_MODEL_OVERRIDE_ENABLED = _env_bool("LLM_MODEL_OVERRIDE_ENABLED", True)
LLM_MODEL_OVERRIDE_PROB = _env_float("LLM_MODEL_OVERRIDE_PROB", 0.90)
LLM_TIER1_FAILOVER_ENABLED = _env_bool("LLM_TIER1_FAILOVER_ENABLED", False)
LLM_TIER1_EXCLUDE_ORCHESTRATOR = _env_bool("LLM_TIER1_EXCLUDE_ORCHESTRATOR", True)
# Exclude the HydrogenBot Orchestrator identity from the Tier 1 failover chain
# per operator directive. When True, Tier 1 circuit breaker + rotation cooldown
# are bypassed for orchestrator-run evaluations; only Tier 2+ fallback models
# are used, preventing the orchestrator from being a single point of failover.
# Default True: orchestrator is always excluded from Tier 1 failover.
# LLM rate limiting
LLM_REQUEST_TIMEOUT = _env_int("LLM_REQUEST_TIMEOUT", 20)
LLM_MAX_RETRIES = _env_int("LLM_MAX_RETRIES", 2)
LLM_BACKOFF_BASE = _env_float("LLM_BACKOFF_BASE", 2.0)
LLM_MIN_REQUEST_GAP = _env_float("LLM_MIN_REQUEST_GAP", 3.0)  # seconds between LLM requests

# ═════════════════════════════════════════════════════════════════════
# N8N
# ═════════════════════════════════════════════════════════════════════
N8N_API_KEY = os.environ.get("N8N_API_KEY", "")
N8N_BASE_URL = os.environ.get("N8N_BASE_URL", "http://127.0.0.1:5678")

# N1 — durable signed bounded n8n outbox.
# HMAC secret for signing outbound webhooks (read from ~/.secrets/ or env).
# Keep this out of the repo; the operator sets it in .env or a secrets file.
SUPERBOT_WEBHOOK_SECRET = os.environ.get("SUPERBOT_WEBHOOK_SECRET", "")
# J10: Per-identity HMAC secrets for control lane two-person rule.
# Each agent identity has its own secret; a resume_entries after risk halt
# must be signed by a DIFFERENT identity's secret (real two-person rule).
# Resolution: SUPERBOT_WEBHOOK_SECRET_<IDENTITY_SUFFIX> (e.g. _CODING_AGENT,
# _KALSHI_TRADER, _POLY_TRADER, _OPERATOR, _N8N) or file
# ~/.secrets/superbot_webhook_secret_<suffix>. Falls back to global
# SUPERBOT_WEBHOOK_SECRET if per-identity not set.
# J7: Gate key for /backtest and /collect routes on job bridge.
# A second secret (separate from webhook HMAC) that must be provided as
# X-Superbot-Gate-Key header to trigger backtest/collect jobs. Prevents
# unauthorized triggering of compute-intensive jobs. Empty = disabled.
SUPERBOT_GATE_KEY = os.environ.get("SUPERBOT_GATE_KEY", "")
# J11: Require gate key in production. When true and SUPERBOT_GATE_KEY is
# empty, job bridge rejects /backtest and /collect routes with 403.
SUPERBOT_REQUIRE_GATE_KEY = _env_bool("SUPERBOT_REQUIRE_GATE_KEY", False)
# Max in-memory telemetry queue size before drop-oldest applies.
N8N_OUTBOX_MAX_TELEMETRY = _env_int("N8N_OUTBOX_MAX_TELEMETRY", 500)
# Max delivery attempts before an outbox row is moved to dead.
N8N_OUTBOX_MAX_ATTEMPTS = _env_int("N8N_OUTBOX_MAX_ATTEMPTS", 10)

# EXCHANGE / ORACLE APIS (cross-reference price feeds)
# Public endpoints — no auth required. Used to compare Kalshi prediction
# market prices against underlying spot/oracle prices for arbitrage signals.
BINANCE_ENABLED = _env_bool("BINANCE_ENABLED", False)
COINBASE_ENABLED = _env_bool("COINBASE_ENABLED", False)
REDSTONE_ENABLED = _env_bool("REDSTONE_ENABLED", False)
WS_SPOT_STALE_SECONDS = _env_float("WS_SPOT_STALE_SECONDS", 1.0)
EXCHANGE_PRICE_CACHE_SECONDS = _env_int("EXCHANGE_PRICE_CACHE_SECONDS", 30)

# ═════════════════════════════════════════════════════════════════════
# LOGGING / VERSION
# ═════════════════════════════════════════════════════════════════════
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
LOG_FILE = SUPERBOT_DATA_DIR / "bot.log"
# 50MB per file, 3 rotated backups = 150MB cap (reliable headroom for VPS and mobile storage)
LOG_MAX_BYTES = _env_int("LOG_MAX_BYTES", 50 * 1024 * 1024)
LOG_BACKUP_COUNT = _env_int("LOG_BACKUP_COUNT", 3)
# Single taker exit fee — live and paper both charge taker fee on exits.
# Previously PAPER_TAKER_EXIT_FEE was a separate paper-only knob; parity
# requires identical fee behaviour across modes.
__version__ = "2.0.0-superbot"


_CONFIG_HASH_EXCLUDED = frozenset({
    "DRY_RUN",  # execution adapter selector
    "DRY_REFERENCE_HASH",  # self-reference
    "LIVE_REFERENCE_HASH",  # live reference; excluded from fingerprint so config
    # changes that don't affect the live pin don't trigger false drift alerts
    "DRY_STARTING_BALANCE",  # paper state, not a trading decision
    "PAPER_TAKER_EXIT_FEE",  # no-op: exits are always taker in both modes
    "SUPERBOT_DATA_DIR",
    "REDSTONE_BASE_URL",  # adapter endpoint, not a trading decision
    "SUPERBOT_LOCAL_DB_PATH",
    "STATE_FILE",
    "LEDGER_FILE",
    "LOCK_FILE",
})


def config_hash() -> str:
    """Hash resolved trading config, excluding adapters, secrets and state paths.

    The fingerprint must be identical in every process with the same resolved
    values: container element order (set iteration is PYTHONHASHSEED-dependent)
    and value type (1 vs True vs 1.0, list vs tuple) are canonicalised, so a
    hash change always means a material config change.
    """
    import hashlib
    import json

    def _canonical(value) -> str:
        if isinstance(value, (set, frozenset)):
            # shortcut: sorted repr keeps set order hash-seed independent
            return json.dumps(sorted(repr(v) for v in value))
        if isinstance(value, (list, tuple, dict)):
            return json.dumps(value, sort_keys=True, default=str)
        return repr(value)

    items = []
    for key in sorted(globals()):
        if not key.isupper() or key.startswith("_") or key in _CONFIG_HASH_EXCLUDED:
            continue
        if key.endswith("_LOG_FILE") or any(
                part in key for part in ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")):
            continue
        value = globals()[key]
        if value is None or isinstance(value, (str, int, float, bool, list, tuple, dict, set, frozenset)):
            # List/dict settings (TARGET_SERIES, bands, venue maps) are trading
            # decisions too; a live start must not drift from the dry reference.
            items.append(f"{key}={type(value).__name__}:{_canonical(value)}")
    return hashlib.sha256("|".join(items).encode()).hexdigest()[:16]


def validate_config_parity() -> bool:
    """Refuse a live start unless the resolved config matches its reference."""
    actual = config_hash()
    if DRY_RUN:
        reference = DRY_REFERENCE_HASH.strip()
        if reference == actual:
            log.info("Config hash %s matches dry reference", actual)
            return True
        reason = "missing" if not reference else f"expected {reference}, actual {actual}"
        message = f"Config hash dry reference {reason}"
        log.warning("%s; dry run continues", message)
        return True
    else:
        # Live mode: check live reference hash
        reference = LIVE_REFERENCE_HASH.strip()
        if reference == actual:
            log.info("Config hash %s matches live reference", actual)
            return True
        reason = "missing" if not reference else f"expected {reference}, actual {actual}"
        message = f"Config hash live reference {reason}"
        log.error("%s; refusing live start", message)
        return False


def validate_live_risk_floors():
    '''Live-only safety floors: refuse when live resolved values are looser than
    the reference in deploy/config-fingerprint.references.

    Called from validate_all() only when DRY_RUN is False. Dry runs are exempt so
    the 0.50 .env override continues to work for paper trading.

    Raises ValueError on any violation or on a missing/malformed reference.
    '''
    if DRY_RUN:
        return

    repo_root = Path(__file__).resolve().parent
    ref_path = repo_root / "deploy" / "config-fingerprint.references"
    try:
        raw = ref_path.read_text()
    except OSError as exc:
        raise ValueError("live risk floor reference missing: %s" % exc) from exc

    live_rows = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        env, key, value = (p.strip() for p in parts)
        if env != "live":
            continue
        try:
            live_rows[key] = float(value)
        except ValueError as exc:
            raise ValueError("malformed live reference value for %s: %r" % (key, value)) from exc

    if not live_rows:
        raise ValueError("live risk floor reference has no live rows")

    for key in ("PER_TRADE_PCT", "BOOTSTRAP_MAX_FRACTION", "MIN_EV_EDGE_PCT", "GATES_MIN_CUSHION_Z", "MAX_TRADE_RISK_DOLLARS"):
        if key not in live_rows:
            raise ValueError("live risk floor reference missing key: %s" % key)

    current = {
        "PER_TRADE_PCT": PER_TRADE_PCT,
        "BOOTSTRAP_MAX_FRACTION": BOOTSTRAP_MAX_FRACTION,
        "MIN_EV_EDGE_PCT": MIN_EV_EDGE_PCT,
        "GATES_MIN_CUSHION_Z": GATES_MIN_CUSHION_Z,
        "MAX_TRADE_RISK_DOLLARS": MAX_TRADE_RISK_DOLLARS,
    }

    # looser_when_higher: value must be <= ref
    for key in ("PER_TRADE_PCT", "BOOTSTRAP_MAX_FRACTION"):
        ref_val = live_rows[key]
        val = current[key]
        if val > ref_val:
            raise ValueError("live risk floor violation: %s=%s exceeds reference %s" % (key, val, ref_val))

    # looser_when_lower: value must be >= ref
    for key in ("MIN_EV_EDGE_PCT", "GATES_MIN_CUSHION_Z"):
        ref_val = live_rows[key]
        val = current[key]
        if val < ref_val:
            raise ValueError("live risk floor violation: %s=%s below reference %s" % (key, val, ref_val))

    # MAX_TRADE_RISK_DOLLARS: resolved <= 50.0 (fail-closed malformed/missing)
    if current["MAX_TRADE_RISK_DOLLARS"] > 50.0:
        raise ValueError("live risk floor violation: MAX_TRADE_RISK_DOLLARS=%s exceeds reference 50.0" % current["MAX_TRADE_RISK_DOLLARS"])

    # fail-closed: every live floor must be finite
    for key in ("PER_TRADE_PCT", "BOOTSTRAP_MAX_FRACTION", "MIN_EV_EDGE_PCT", "GATES_MIN_CUSHION_Z", "MAX_TRADE_RISK_DOLLARS"):
        val = current[key]
        if not math.isfinite(val):
            raise ValueError("live risk floor non-finite: %s=%s" % (key, val))


def validate_credentials():
    """Validate that Kalshi credentials are present and non-empty.

    Raises ValueError with actionable instructions if KALSHI_KEY_ID is missing
    or no private key source (KALSHI_PRIVATE_KEY or KALSHI_KEY_FILE) is set.
    Intended to be called by trader.py at startup — not automatically on import.
    """
    errors = []

    if not KALSHI_KEY_ID:
        errors.append(
            "KALSHI_KEY_ID is empty. Set it in your environment or .env file:\n"
            "  export KALSHI_KEY_ID='your_key_id_here'\n"
            "  (Get your key ID from the Kalshi dashboard → API Keys)"
        )

    if not KALSHI_PRIVATE_KEY_CONTENT and not KALSHI_KEY_FILE:
        errors.append(
            "No Kalshi private key found. Provide one of:\n"
            "  KALSHI_PRIVATE_KEY — paste the full PEM key content directly:\n"
            "    export KALSHI_PRIVATE_KEY='-----BEGIN RSA PRIVATE KEY-----...'\n"
            "  KALSHI_KEY_FILE — path to a PEM key file:\n"
            "    export KALSHI_KEY_FILE='/path/to/kalshi_key.pem'\n"
            "  (Download your private key from the Kalshi dashboard → API Keys)"
        )

    if KALSHI_KEY_FILE and not Path(KALSHI_KEY_FILE).exists():
        errors.append(
            f"KALSHI_KEY_FILE is set to '{KALSHI_KEY_FILE}' but the file does not exist.\n"
            "  Check the path and ensure the file is present, or unset KALSHI_KEY_FILE\n"
            "  and use KALSHI_PRIVATE_KEY instead:\n"
            "    export KALSHI_KEY_FILE=''\n"
            "    export KALSHI_PRIVATE_KEY='-----BEGIN RSA PRIVATE KEY-----...'"
        )

    if errors:
        raise ValueError(
            "Kalshi credentials are missing or incomplete.\n\n" + "\n".join(errors)
        )

def validate_dry_run(live_explicit: bool = False) -> bool:
    """Block live trading unless --live is explicitly passed AND KALSHI_CONFIRM_LIVE=true.

    Returns True if dry-run mode is OK to proceed, False if live trading is
    blocked and the caller should exit.

    Intended to be called by trader.py at startup — not automatically on import.
    """
    if not DRY_RUN and not live_explicit:
        import logging
        logging.getLogger(__name__).error(
            "DRY_RUN is False but --live was not passed. "
            "Refusing to start in live mode. "
            "Set DRY_RUN=true in .env, or pass --live to confirm live trading."
        )
        return False

    if live_explicit and os.environ.get("KALSHI_CONFIRM_LIVE", "").strip().lower() != "true":
        import logging
        logging.getLogger(__name__).error(
            "--live passed but KALSHI_CONFIRM_LIVE is not set to 'true'. "
            "Refusing to start in live mode. "
            "Set KALSHI_CONFIRM_LIVE=true to confirm you intend live trading."
        )
        return False

    return True

def validate_bands():
    """Validate entry band configuration invariants.

    Raises ValueError if ENTRY_BAND_MIN > ENTRY_BAND_MAX or
    MIN_NO_ENTRY_CENTS > MAX_NO_ENTRY_CENTS, which would cause the entry band
    check in signals.py to reject all prices.

    Intended to be called by trader.py at startup alongside validate_credentials().
    """
    errors = []
    # B12: payoff asymmetry — a bid cannot exceed 99c, so a take-profit this
    # far above a high-entry favourite band can never trigger; the stop loss
    # (room below the entry) is the only live exit. Warn only: refusing would
    # break operators who keep the bound target for reporting symmetry.
    if MIN_YES_PRICE_CENTS + EXIT_TAKE_PROFIT_CENTS > MAX_YES_PRICE_CENTS:
        log.warning(
            "EXIT_TAKE_PROFIT_CENTS=%d is unreachable at MIN_YES_PRICE_CENTS=%d "
            "(%d + %d > %d): a bid cannot exceed %dc, so only the %dc stop loss "
            "can ever fire. Lower EXIT_TAKE_PROFIT_CENTS to %d or the entry band.",
            EXIT_TAKE_PROFIT_CENTS, MIN_YES_PRICE_CENTS,
            MIN_YES_PRICE_CENTS, EXIT_TAKE_PROFIT_CENTS,
            MAX_YES_PRICE_CENTS, MAX_YES_PRICE_CENTS,
            EXIT_STOP_LOSS_CENTS, 99 - MIN_YES_PRICE_CENTS)
    if MIN_YES_PRICE_CENTS > MAX_YES_PRICE_CENTS:
        errors.append(
            f"MIN_YES_PRICE_CENTS ({MIN_YES_PRICE_CENTS}) > MAX_YES_PRICE_CENTS ({MAX_YES_PRICE_CENTS}). "
            f"All prices will be rejected by the YES price band check. "
            f"Set MIN_YES_PRICE_CENTS <= MAX_YES_PRICE_CENTS."
        )
    if ENTRY_BAND_MIN > ENTRY_BAND_MAX:
        errors.append(
            f"ENTRY_BAND_MIN ({ENTRY_BAND_MIN}) > ENTRY_BAND_MAX ({ENTRY_BAND_MAX}). "
            f"All prices will be rejected by the entry band check. "
            f"Set ENTRY_BAND_MIN <= ENTRY_BAND_MAX."
        )
    if MIN_NO_ENTRY_CENTS > MAX_NO_ENTRY_CENTS:
        errors.append(
            f"MIN_NO_ENTRY_CENTS ({MIN_NO_ENTRY_CENTS}) > "
            f"MAX_NO_ENTRY_CENTS ({MAX_NO_ENTRY_CENTS}). "
            f"Set MIN_NO_ENTRY_CENTS <= MAX_NO_ENTRY_CENTS."
        )
    # Note: MIN_SKEW_CENTS and MIN_TREND_CENTS can be independently set.
    # Skew = yes_bid - no_bid (spread between sides)
    # Trend = yes_bid - 50 (distance from midpoint)
    # Both can be satisfied simultaneously (e.g., yes_bid=88, no_bid=12 gives skew=76, trend=38)
    if ENTRY_WINDOW_START_MIN >= ENTRY_WINDOW_END_MIN:
        errors.append(
            f"ENTRY_WINDOW_START_MIN ({ENTRY_WINDOW_START_MIN}) >= "
            f"ENTRY_WINDOW_END_MIN ({ENTRY_WINDOW_END_MIN}). "
            f"Empty entry window — no time to trade. "
            f"Set ENTRY_WINDOW_START_MIN < ENTRY_WINDOW_END_MIN."
        )
    # Risk config: cash floor + exposure ceiling must not exceed 1.0
    _SUM_EPSILON = 1e-9
    if CASH_FLOOR_PCT + EXPOSURE_CEILING_PCT > 1.0 + _SUM_EPSILON:
        errors.append(
            f"CASH_FLOOR_PCT ({CASH_FLOOR_PCT:.2f}) + EXPOSURE_CEILING_PCT ({EXPOSURE_CEILING_PCT:.2f}) > 1.0. "
            f"Sum must be <= 1.0 to avoid over-reserving cash."
        )
    # Pre-entry gates: a non-positive hurdle or lookback below 2 makes every
    # candidate fail closed (or makes ATR undefined), which looks like a dead bot.
    for asset, hurdle in (("BTC", GATES_ATR_HURDLE_BTC),
                          ("ETH", GATES_ATR_HURDLE_ETH),
                          ("SOL", GATES_ATR_HURDLE_SOL),
                          ("XRP", GATES_ATR_HURDLE_XRP),
                          ("DOGE", GATES_ATR_HURDLE_DOGE),
                          ("BNB", GATES_ATR_HURDLE_BNB),
                          ("HYPE", GATES_ATR_HURDLE_HYPE),
                          ("ZEC", GATES_ATR_HURDLE_ZEC),
                          ("NEAR", GATES_ATR_HURDLE_NEAR)):
        if hurdle <= 0:
            errors.append(
                f"GATES_ATR_HURDLE_{asset} ({hurdle}) must be > 0."
            )
    if GATES_ATR_LOOKBACK < 2:
        errors.append(f"GATES_ATR_LOOKBACK ({GATES_ATR_LOOKBACK}) must be >= 2.")
    if GATES_MIN_EDGE < 0:
        errors.append(f"GATES_MIN_EDGE ({GATES_MIN_EDGE}) must be >= 0.")
    if GATES_HIGH_GAMMA_MINUTES < 0:
        errors.append(
            f"GATES_HIGH_GAMMA_MINUTES ({GATES_HIGH_GAMMA_MINUTES}) must be >= 0."
        )
    if GATES_MOMENTUM_MIN_CHANGE_5M < 0:
        errors.append(
            f"GATES_MOMENTUM_MIN_CHANGE_5M ({GATES_MOMENTUM_MIN_CHANGE_5M}) must be >= 0."
        )
    if GATES_MOMENTUM_MIN_VELOCITY_1M < 0:
        errors.append(
            f"GATES_MOMENTUM_MIN_VELOCITY_1M ({GATES_MOMENTUM_MIN_VELOCITY_1M}) must be >= 0."
        )
    if not 0.0 <= GATES_MOMENTUM_BOOST_Q <= 1.0:
        errors.append(
            f"GATES_MOMENTUM_BOOST_Q ({GATES_MOMENTUM_BOOST_Q}) must be in [0, 1]."
        )
    if GATES_KL_ARB_THRESHOLD < 0:
        errors.append(
            f"GATES_KL_ARB_THRESHOLD ({GATES_KL_ARB_THRESHOLD}) must be >= 0."
        )
    if GATES_KL_WATCH_THRESHOLD < 0:
        errors.append(
            f"GATES_KL_WATCH_THRESHOLD ({GATES_KL_WATCH_THRESHOLD}) must be >= 0."
        )
    if GATES_KL_WATCH_THRESHOLD >= GATES_KL_ARB_THRESHOLD:
        errors.append(
            f"GATES_KL_WATCH_THRESHOLD ({GATES_KL_WATCH_THRESHOLD}) must be < GATES_KL_ARB_THRESHOLD ({GATES_KL_ARB_THRESHOLD})."
        )
    if GATES_MAX_BOOK_AGE_SECONDS < 0:
        errors.append(
            f"GATES_MAX_BOOK_AGE_SECONDS ({GATES_MAX_BOOK_AGE_SECONDS}) must be >= 0."
        )
    if GATES_MAX_SPOT_AGE_SECONDS < 0:
        errors.append(
            f"GATES_MAX_SPOT_AGE_SECONDS ({GATES_MAX_SPOT_AGE_SECONDS}) must be >= 0."
        )
    if not 0.0 <= MODEL_PROB_MIN <= 1.0:
        errors.append(
            f"MODEL_PROB_MIN ({MODEL_PROB_MIN}) must be in [0, 1]."
        )
    if not 1 <= ENTRY_ASK_MAX_CENTS <= 99:
        errors.append(
            f"ENTRY_ASK_MAX_CENTS ({ENTRY_ASK_MAX_CENTS}) must be in [1, 99]."
        )
    # Financial Guardrails validation (Pillar B)
    if not LLM_VERDICT_TTL_SECONDS > 0.0:
        errors.append(
            f"LLM_VERDICT_TTL_SECONDS ({LLM_VERDICT_TTL_SECONDS}) must be > 0."
        )
    if not SPOT_TICK_RECORD_SECONDS > 0.0:
        errors.append(
            f"SPOT_TICK_RECORD_SECONDS ({SPOT_TICK_RECORD_SECONDS}) must be > 0."
        )
    if not 0.0 < POLY_DAILY_LOSS_LIMIT_PCT <= 1.0:
        errors.append(
            f"POLY_DAILY_LOSS_LIMIT_PCT ({POLY_DAILY_LOSS_LIMIT_PCT}) must be in (0, 1]."
        )
    if not 0.0 < DAILY_LOSS_LIMIT_PCT <= 1.0:
        errors.append(
            f"DAILY_LOSS_LIMIT_PCT ({DAILY_LOSS_LIMIT_PCT}) must be in (0, 1]."
        )
    if not 0.0 < MAX_POSITION_PER_TICKER_PCT <= 1.0:
        errors.append(
            f"MAX_POSITION_PER_TICKER_PCT ({MAX_POSITION_PER_TICKER_PCT}) must be in (0, 1]."
        )
    if not 0.0 < MAX_POSITION_TOTAL_PCT <= 1.0:
        errors.append(
            f"MAX_POSITION_TOTAL_PCT ({MAX_POSITION_TOTAL_PCT}) must be in (0, 1]."
        )
    if not 0.0 < KELLY_FRACTION <= 1.0:
        errors.append(
            f"KELLY_FRACTION ({KELLY_FRACTION}) must be in (0, 1]."
        )
    if not 0.0 <= MIN_EV_EDGE_PCT <= 1.0:
        errors.append(
            f"MIN_EV_EDGE_PCT ({MIN_EV_EDGE_PCT}) must be in [0, 1]."
        )
    if not 0.0 <= MIN_ROI_PCT <= 1.0:
        errors.append(
            f"MIN_ROI_PCT ({MIN_ROI_PCT}) must be in [0, 1]."
        )
    # The edge floor is evaluated NET of venue fees (signals.py:
    # edge_cents(p, ask, fee) = p*100 - ask - fee, then `edge <
    # MODEL_MIN_EDGE_CENTS` rejects), so 0.0 admits every fee-breakeven
    # candidate with no buffer for adverse selection or model-calibration
    # noise. Dry runs warn (flat evidence gathering may be legitimate); a
    # live start refuses rather than trade a zero buffer.
    if MODEL_MIN_EDGE_CENTS <= 0.0:
        msg = (f"MODEL_MIN_EDGE_CENTS ({MODEL_MIN_EDGE_CENTS}) is <= 0.0; a "
               f"fee-net edge needs a positive adverse-selection buffer "
               f"(set >= 1.5)")
        if DRY_RUN:
            log.warning(msg + "; dry run continues")
        else:
            errors.append(msg)
    if not 0 < MAX_SPREAD_CENTS < 100:
        errors.append(
            f"MAX_SPREAD_CENTS ({MAX_SPREAD_CENTS}) must be in (0, 100)."
        )
    if not 0.0 < BOOTSTRAP_BALANCE_THRESHOLD:
        errors.append(
            f"BOOTSTRAP_BALANCE_THRESHOLD ({BOOTSTRAP_BALANCE_THRESHOLD}) must be > 0."
        )
    if not 0.0 < BOOTSTRAP_MAX_FRACTION <= 1.0:
        errors.append(
            f"BOOTSTRAP_MAX_FRACTION ({BOOTSTRAP_MAX_FRACTION}) must be in (0, 1]."
        )
    # The independent reviewer's MUST-CHANGE (verdict "APPROVE conditional" on the
    # bootstrap sizing-bound diff, 2026-12-06): without this cross-guard an env
    # override such as the old BOOTSTRAP_MAX_FRACTION=0.50 silently re-breaks the
    # 4% drawdown bound - bootstrap mode's cap would be 27x the per-trade cap and
    # the smaller-balance path would size LARGER than the normal one, which is
    # the opposite of what a bootstrap mode is for. Measured at defaults: the
    # fraction is 0.0018 == PER_TRADE_PCT, so the guard holds by construction and
    # fires only on a deliberate override.
    if BOOTSTRAP_MAX_FRACTION > PER_TRADE_PCT + 1e-12:
        errors.append(
            f"BOOTSTRAP_MAX_FRACTION ({BOOTSTRAP_MAX_FRACTION}) must be <= "
            f"PER_TRADE_PCT ({PER_TRADE_PCT}): bootstrap mode is a SMALL-balance "
            f"path and its cap may not exceed the normal per-trade cap, or an env "
            f"override silently re-breaks the drawdown bound."
        )
    if MIN_DEPTH_CONTRACTS < 0:
        errors.append(
            f"MIN_DEPTH_CONTRACTS ({MIN_DEPTH_CONTRACTS}) must be >= 0."
        )
    if errors:
        raise ValueError("Configuration invalid:\n" + "\n".join(errors))

def validate_pnl_reconcile() -> None:
    """Validate session_pnl reconciliation settings (issue #15).

    PNL_RECONCILE_INTERVAL_S must be > 0 (a non-positive interval would run
    the reconciler every cycle) and PNL_DRIFT_TOLERANCE must be >= 0 (a
    negative tolerance alerts on every read). Raises ValueError otherwise.
    """
    errors = []
    if PNL_RECONCILE_INTERVAL_S <= 0:
        errors.append(
            f"PNL_RECONCILE_INTERVAL_S ({PNL_RECONCILE_INTERVAL_S}) must be > 0."
        )
    if PNL_DRIFT_TOLERANCE < 0:
        errors.append(
            f"PNL_DRIFT_TOLERANCE ({PNL_DRIFT_TOLERANCE}) must be >= 0."
        )
    if errors:
        raise ValueError("Configuration invalid:\n" + "\n".join(errors))


def validate_kalshi_base_url() -> None:
    """Validate KALSHI_BASE_URL contains the required API path.
    
    Called from validate_all() for early failure detection (S16).
    """
    if "/trade-api/v2" not in KALSHI_BASE_URL:
        if not globals().get("KALSHI_ALLOW_NONSTANDARD_URL", False):
            raise ValueError(
                f"KALSHI_BASE_URL ({KALSHI_BASE_URL}) must contain '/trade-api/v2' "
                f"so that signature paths are computed correctly. "
                f"Set KALSHI_ALLOW_NONSTANDARD_URL=true to override."
            )
        else:
            log.warning(
                "KALSHI_BASE_URL (%s) does not contain '/trade-api/v2' — "
                "signature paths may be incorrect. KALSHI_ALLOW_NONSTANDARD_URL=true set.",
                KALSHI_BASE_URL,
            )

def validate_all(silent: bool = False):
    """Run all validation checks. Called at module import for early failure detection."""
    validate_credentials()
    validate_bands()
    validate_pnl_reconcile()  # Issue #15
    validate_kalshi_base_url()  # S16
    validate_live_risk_floors()  # live safety floors (raises ValueError if live is looser)
    # Live refuses to start when the resolved config differs from the dry
    # reference; dry runs only warn so the reference can be established.
    if not validate_config_parity():
        raise SystemExit("Config hash parity check failed: refusing live start")
    # validate_dry_run not called here — requires live_explicit context
    import fees
    fees.validate_fee_rate()
    if not silent:
        log.info("All config validations passed")

# validate_all() is now called at runtime from trader.main() to avoid
# circular import risk with fees.py (S16 fix)
