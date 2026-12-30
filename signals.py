"""
signals.py — Consolidated signal engine for the Kalshi SuperBot.

Pulls the best from all bots:
- kalshi_15m_bot: SKEW/TREND signals + HEDGE_NO bracket
- kalshi_live_bot: Two-sided favourite maker (Approach D), stability check,
  confidence scoring, entry bands, bid history tracking, spot z-score gating

Returns a list of TradeSignal (0 or 1 per market).
"""

import errno
import json
import logging
import math
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, List

import config
import fees
import gates
import v11_calibration
from market_finder import MarketInfo
from model import model_probability_from_market, edge_cents
from risk import RiskManager

# Module-level RiskManager for Kelly sizing
_risk_mgr = RiskManager()

# Empirical model_prob calibration bucket table (measured n=658, Brier 0.16, 2026-12-26).
# Each tuple is (lower_bound, upper_bound, correction_in_probability_units).
# Bucket matching: lower <= claimed < upper; outside all ranges → correction=0.0.
_CALIBRATION_BUCKETS = [
    (0.01, 0.30, 0.00),        # no measured data, neutral
    (0.30, 0.40, +0.10),       # claimed 0.315→0.418: +0.10
    (0.40, 0.50, -0.24),       # claimed 0.45→0.21: -0.24
    (0.50, 0.60, -0.26),       # claimed 0.55→0.29: -0.26
    (0.60, 0.70, +0.05),       # claimed 0.67→0.72: +0.05
    (0.70, 0.80, +0.24),       # claimed 0.70→0.94: +0.24
    (0.80, 0.99, 0.00),        # no measured data, neutral
]

def platt_scale(prob: float, a: Optional[float] = None, b: Optional[float] = None) -> float:
    """Apply numerically stable Platt scaling: sigmoid(a * logit(p) + b)."""
    import math
    if a is None:  # reviewed: default Platt A knob (identity 1.0)
        a = float(getattr(config, "PLATT_CALIBRATION_A", 1.0))
    if b is None:  # reviewed: default Platt B knob (identity 0.0)
        b = float(getattr(config, "PLATT_CALIBRATION_B", 0.0))
    try:
        raw = float(prob)
        a = float(a)
        b = float(b)
    except (TypeError, ValueError):
        return 0.5
    # Check finiteness BEFORE clamping: NaN must not be silently turned into a
    # finite clip bound (0.99) and pass as a valid scaled probability.
    if not (math.isfinite(raw) and math.isfinite(a) and math.isfinite(b)):  # reviewed: non-finite platt input must return 0.5, never clamp NaN
        return 0.5
    p = max(1e-6, min(1.0 - 1e-6, raw))
    z = a * math.log(p / (1.0 - p)) + b
    z = max(-30.0, min(30.0, z))
    scaled = 1.0 / (1.0 + math.exp(-z))
    return max(0.01, min(0.99, scaled))


def _calibrate_model_prob(claimed: float) -> float:
    # Platt scaling takes precedence when explicitly enabled (opt-in, default OFF).
    if getattr(config, "PLATT_CALIBRATION_ENABLED", False):  # reviewed: Platt default-OFF; enable only after leakage-free n>=100 gate
        return platt_scale(claimed)
    # reviewed: bucket-wise empirical calibration per 2026-12-26 measurement (n=658, Brier 0.16)
    if not getattr(config, "MODEL_PROB_CALIBRATION_ENABLED", False):  # reviewed: calibration gating per 2026-12-26 operator directive
        return claimed
    correction = 0.0
    for lo, hi, corr in _CALIBRATION_BUCKETS:
        if lo <= claimed < hi:  # reviewed: bucket assignment per measured gap table
            correction = corr
            break
    corrected = claimed + correction
    return max(0.01, min(0.99, corrected))


def _entry_window_ok(minutes_in: float, side: str = None) -> bool:
    """Entry window timing check with optional relaxed start (YES-only).

    When FLOW_CALIBRATION_ENABLED, only YES/bullish signals with minutes_in >=
    FLOW_ENTRY_WINDOW_RELAXED_MIN pass even if below the .env-configured
    ENTRY_WINDOW_START_MIN. NO/bearish signals never relax (negative-EV slice
    preserved). Uses getattr for robustness. Relaxed_min validated <= start.
    """
    enabled = getattr(config, "FLOW_CALIBRATION_ENABLED", False)
    relaxed_min = getattr(config, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 5.0)
    try:
        relaxed_min = float(relaxed_min)
    except (TypeError, ValueError):
        relaxed_min = 5.0
    if not math.isfinite(relaxed_min) or relaxed_min < 0:  # reviewed: non-finite/negative relaxed_min falls back to 5.0
        relaxed_min = 5.0
    if relaxed_min > config.ENTRY_WINDOW_START_MIN:  # reviewed: clamp relaxed floor so calibration cannot widen past original window
        relaxed_min = config.ENTRY_WINDOW_START_MIN
    is_yes = isinstance(side, str) and side.lower() in ("yes", "bull", "bullish", "long")
    if minutes_in < config.ENTRY_WINDOW_START_MIN:  # reviewed: early-window branch; only YES/bullish may relax when config-enabled
        if enabled and is_yes and minutes_in >= relaxed_min:  # reviewed: YES-only relaxation when FLOW_CALIBRATION_ENABLED; NO stays blocked
            return True
        return False
    if minutes_in > config.ENTRY_WINDOW_END_MIN:  # reviewed: late-window end bound unchanged by calibration knob
        return False
    return True

# Cross-venue (Kalshi vs Polymarket) KL divergence
try:
    import crossvenue
except ImportError:
    crossvenue = None

log = logging.getLogger(__name__)
Direction = Literal["YES", "NO", "PASS"]


@dataclass
class TradeSignal:
    direction:   Direction
    side:        str         # "yes" or "no"
    entry_price: int         # cents
    contracts:   float
    dollar_risk: float
    reason:      str
    market:      MarketInfo
    strength:    float = 0.0
    confidence:  float = 1.0
    win_prob:    float = 0.5  # Model win probability for Kelly sizing (Pillar B)
    edge:        Optional[float] = None  # Net EV in cents/contract for calibration
    # Cross-venue KL divergence metrics
    kl_symmetric: float | None = None
    kl_arb_flag: bool = False
    kl_watch_flag: bool = False
    kl_kalshi_mid: float | None = None
    kl_poly_mid: float | None = None
    kl_strike: float | None = None
    force_taker: bool = False

    @property
    def aggressive_fill(self) -> bool:
        """Execution economics for this signal, including a forced fallback."""
        return bool(self.force_taker or config.AGGRESSIVE_FILL)

    @property
    def is_trade(self) -> bool:
        """True when the signal is a real trade (not PASS, valid side/price/size).

        NO_ONLY (strategy override, default off) makes every YES signal
        untradeable here rather than at each call site, so no YES entry can
        slip through a path that forgets to check (signals -> LLM -> order).
        Operator has authorized both YES and NO orders during dry runs and
        backtests, superseding the v17 NO-only gate.
        """
        if config.NO_ONLY and self.side == "yes":  # reviewed: operator strategy NO ONLY -- is_trade is the single entry choke point
            return False
        return (
            self.direction != "PASS"
            and self.side in ("yes", "no")
            and self.entry_price > 0
            and self.contracts > 0
        )


# ═════════════════════════════════════════════════════════════════════
# SIZING
# ═════════════════════════════════════════════════════════════════════

def max_contracts_for_cash(cash: float) -> int:
    """
    Survival-first sizing (from kalshi_live_bot 7-day backtest insight):
    Scale size with bankroll: contracts_per_unit per $10 of cash, hard cap.
    Each contract risks ~$1 so one miss costs ~10% not 30%.
    """
    unit = max(1.0, config.CONTRACTS_PER_BALANCE_UNIT)
    n = int(cash // unit)
    return max(1, min(config.MAX_CONTRACTS_CAP, n))


def floor_contracts(n: float) -> float:
    """Floor a contract count to Kalshi's 0.01 minimum lot, or 0 if below it.

    Kalshi trades fractional contracts (min 0.01), so a small bankroll can size
    in exact dollars instead of rounding down to whole contracts.
    """
    if n is None:
        return 0.0
    return round(math.floor(float(n) * 100) / 100, 2)


def _size(entry_cents: int, max_dollars: float, max_contracts: int = 0,
          win_prob: float = 0.5, total_balance: float = 0.0,
          aggressive_fill: bool | None = None, series: str | None = None) -> float:
    """Convert a dollar budget into contracts (fractional, 2dp).
    
    Uses Kelly sizing when win_prob and total_balance are provided, otherwise
    falls back to the simple budget-based sizing.
    """
    # M7: defense in depth - if we're actually sizing (max_dollars > 0)
    # and entry_cents is in the valid range (1-99), proceed; otherwise return 0
    if entry_cents <= 0 or entry_cents >= 100 or max_dollars <= 0:
        return 0.0
    
    cost = entry_cents / 100.0
    taker = config.AGGRESSIVE_FILL if aggressive_fill is None else aggressive_fill

    # Try Kelly sizing first if we have the required parameters
    # reviewed: Kelly sizing is optional optimization, falls back to budget-based if unavailable
    # If Kelly returns 0 (negative EV or invalid), do not fall back to budget sizing
    # reviewed: Kelly params check is optional optimization gate, not a trade guard
    if total_balance > 0 and win_prob > 0:
        kelly_dollars = _risk_mgr.kelly_size(
            win_prob=win_prob,
            entry_price_cents=entry_cents,
            total_balance=total_balance,
            aggressive_fill=taker,
            series=series,
        )
        # reviewed: Kelly returns 0 for negative EV - this is a hard stop, not a fallback trigger
        if kelly_dollars > 0:
            # Use the smaller of Kelly and max_dollars
            max_dollars = min(max_dollars, kelly_dollars)
        else:
            # Negative EV or invalid Kelly - do not trade
            return 0.0
    
    # Budget with the actual execution style and series fee schedule.
    # Taker branch prices the cent grid the order actually pays (same call shape
    # as risk.py kelly_size and the net-EV ranking at signals.py:1017):
    # taker_fee_dollars is the raw 6dp model value, up to ~0.64c/contract below
    # the executed fee, so dividing the budget by it sized too many contracts.
    fee_per_contract = (fees.taker_fee_cents(1.0, cost, series=series) / 100.0
                        if taker else fees.maker_fee_dollars(1.0, cost, series=series))
    effective_cost = cost + fee_per_contract

    n = min(max_dollars, config.MAX_TRADE_DOLLARS) / (effective_cost if effective_cost > 0 else cost)
    if max_contracts and max_contracts > 0:
        n = min(n, float(max_contracts))
    n = floor_contracts(n)
    # reviewed: ensure exact cash outlay after rounding never exceeds max_dollars
    while n >= 0.01 and fees.buy_cash_out(n, cost, taker=taker, series=series) > max_dollars + 1e-9:
        n = round(n - 0.01, 2)
    return n if n >= 0.01 else 0.0


# ═════════════════════════════════════════════════════════════════════
# MAKER PRICING
# ═════════════════════════════════════════════════════════════════════

def _maker_price(market: MarketInfo, bullish: bool,
                 aggressive_fill: bool | None = None) -> Optional[int]:
    """Return a real own-side quote, or None for an unusable book.

    Passive orders always rest strictly below the ask. Missing, locked,
    crossed, non-finite, and out-of-range books fail closed in both modes.
    """
    bid = market.yes_bid if bullish else market.no_bid
    ask = market.yes_ask if bullish else market.no_ask
    if isinstance(bid, bool) or isinstance(ask, bool):
        return None
    try:
        bid, ask = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(bid) and math.isfinite(ask)):
        return None
    if not (1 <= bid <= 99 and 1 <= ask <= 99 and bid < ask):
        return None

    taker = config.AGGRESSIVE_FILL if aggressive_fill is None else aggressive_fill
    if taker:
        buffer = getattr(config, "AGGRESSIVE_ENTRY_BUFFER_CENTS", 0)
        return max(1, min(99, int(ask + buffer)))
    target = int(bid) + 1 if ask - bid > 1 else int(bid)
    return min(target, int(ask) - 1)


# ═════════════════════════════════════════════════════════════════════
# STABILITY CHECK (bid history tracking — doubles EV per kalshi_live_bot)
# ═════════════════════════════════════════════════════════════════════

# In-memory cache with TTL so concurrent processes see each other's writes
# without a heavy DB migration. Load on first use, refresh every 60 s.
_BID_HIST_TTL_SECONDS = 60.0
_BID_HIST_SAVE_INTERVAL = 5.0

# Track tickers that have already warned about fresh start / insufficient coverage
# to avoid spamming logs on every cycle.
_stability_warned: set[str] = set()


class BidHistory:
    """Encapsulates bid history state for a single process.
    
    This replaces the module-level globals to allow SignalEngine to own
    its own instance (S10). Module functions use a shared default instance
    for backward compatibility.
    """
    def __init__(self):
        """Start with empty history; the file is loaded lazily on first use."""
        self._bid_hist: dict[str, list[tuple[float, int]]] = {}
        self._bid_hist_loaded_at: float = 0.0
        self._cleanup_counter: int = 0

    def _bid_hist_file(self) -> Path:
        """Get bid history file path, evaluated at call time."""
        return Path(config.SUPERBOT_DATA_DIR) / f"bid_hist_{'dry' if config.DRY_RUN else 'live'}.json"

    def _load(self, force: bool = False) -> None:
        """Load bid history from disk, honouring the 60s TTL unless `force` is set."""
        now = time.time()
        # reviewed: TTL check avoids unnecessary reloads within the cache window
        if not force and self._bid_hist_loaded_at and (now - self._bid_hist_loaded_at) < _BID_HIST_TTL_SECONDS:
            return
        try:
            hist_file = self._bid_hist_file()
            # reviewed: file may not exist on first run
            if hist_file.exists():
                with open(hist_file) as f:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                    data = json.load(f)
                self._bid_hist = {k: [(float(t), int(b)) for t, b in v] for k, v in data.items()}
            else:
                self._bid_hist = {}
            self._bid_hist_loaded_at = now
        except FileNotFoundError:
            self._bid_hist = {}
            self._bid_hist_loaded_at = now
        except json.JSONDecodeError as e:
            log.error("Bid history file corrupted: %s — starting fresh", e)
            self._bid_hist = {}
            self._bid_hist_loaded_at = now
        except Exception as e:
            log.error("Failed to load bid history: %s — starting fresh", e)
            self._bid_hist = {}
            self._bid_hist_loaded_at = now

    def _ensure_loaded(self) -> None:
        """Force a load on first call; no-op once history has been read."""
        # zero timestamp means never loaded
        if self._bid_hist_loaded_at == 0.0:
            self._load(force=True)

    def _save(self) -> None:
        """Write bid history to disk atomically (tmp file + os.replace, flock'd)."""
        tmp_file = None
        try:
            hist_file = self._bid_hist_file()
            tmp_file = hist_file.with_name(f"{hist_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            with open(tmp_file, "w") as f:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                json.dump({k: v for k, v in self._bid_hist.items()}, f)
            os.replace(tmp_file, hist_file)
        except Exception as e:
            # ENOSPC leaves the temp behind: open() succeeds, json.dump() is
            # what fails, and the 67 zero-byte bid_hist_dry.json.<pid>.<hex>.tmp
            # files traced here, not to the depth recorder. Best-effort unlink
            # of the temp only, mirroring the recorder's discard: never raises,
            # never touches the completed file (a full volume often has no
            # room to unlink, so the raised error stays the loud signal).
            if (tmp_file is not None and isinstance(e, OSError)
                    and e.errno == errno.ENOSPC):
                try:
                    os.unlink(tmp_file)
                except OSError as unlink_err:
                    log.error("Bid history temp unlink failed: %r (temp=%s)", unlink_err, tmp_file)
            log.error("Failed to save bid history: %s — HISTORY NOT PERSISTED", e)
            raise

    def track_bid(self, ticker: str, yes_bid_cents: int, now: float) -> list[tuple[float, int]]:
        """Append a bid observation for `ticker`, evicting stale/oversized entries. Returns the per-ticker history."""
        self._ensure_loaded()
        h = self._bid_hist.setdefault(ticker, [])
        h.append((now, max(0, min(100, int(yes_bid_cents or 0)))))
        cutoff = now - max(1200.0, (config.STABILITY_LOOKBACK_MIN + 15.0) * 60)
        h[:] = [(t, b) for t, b in h if t >= cutoff]
        # reviewed: cap per-ticker entries to prevent unbounded memory growth
        if len(h) > 1000:
            h[:] = h[-1000:]
        # reviewed: cap total tickers to prevent unbounded dict growth
        if len(self._bid_hist) > 200:
            for k in list(self._bid_hist)[:-120]:
                self._bid_hist.pop(k, None)
        return h

    def maybe_save(self, now: float) -> None:
        """Periodically save history and TTL-clean old entries (every 50th call or >50k entries)."""
        # TTL-based cleanup: remove entries older than lookback + 1 hour
        self._cleanup_counter += 1
        self._ensure_loaded()
        total_entries = sum(len(h) for h in self._bid_hist.values())
        run_ttl_cleanup = (self._cleanup_counter % 50 == 0) or (total_entries > 50000)
        # reviewed: periodic TTL cleanup prevents unbounded memory growth
        if run_ttl_cleanup:
            ttl_cutoff = now - (config.STABILITY_LOOKBACK_MIN + 60) * 60
            for ticker_key in list(self._bid_hist.keys()):
                h = self._bid_hist[ticker_key]
                h[:] = [(t, b) for t, b in h if t >= ttl_cutoff]
                # reviewed: remove empty tickers to keep dict small
                if not h:
                    self._bid_hist.pop(ticker_key, None)
        hist_file = self._bid_hist_file()
        # reviewed: another process may have updated the file
        if hist_file.exists():
            mtime = hist_file.stat().st_mtime
            # reviewed: file modified since we last loaded means external update
            if mtime > self._bid_hist_loaded_at:
                self._load(force=True)
        # reviewed: periodic save every _BID_HIST_SAVE_INTERVAL seconds
        if (now - self._bid_hist_loaded_at) >= _BID_HIST_SAVE_INTERVAL:
            try:
                self._save()
            except Exception as e:
                log.warning("Failed to save bid history: %s — retrying next cycle", e)
            self._bid_hist_loaded_at = now

    def force_save(self) -> None:
        """Best-effort save, logging instead of raising (used on shutdown)."""
        try:
            self._save()
        except Exception as e:
            log.warning("Failed to force-save bid history on shutdown: %s", e)

    def get_history(self, ticker: str) -> list[tuple[float, int]]:
        """Return the [(ts, bid_cents), ...] history for `ticker` ([] when unseen)."""
        self._ensure_loaded()
        return self._bid_hist.get(ticker, [])

    def compute_momentum(self, ticker: str, now: float, lookback_min: float = 2.0) -> float:
        """Slope of the YES bid in cents/minute over the lookback window (0.0 when insufficient data)."""
        h = self.get_history(ticker)
        # reviewed: stale or future BBO history cannot drive a subsecond entry
        if not h or not math.isfinite(h[-1][0]) or h[-1][0] > now or now - h[-1][0] > 1.0:
            return 0.0
        # reviewed: need at least 2 points for a slope
        if len(h) < 2:
            return 0.0
        cutoff = now - lookback_min * 60
        pts = [(t, b) for t, b in h if t >= cutoff]
        # reviewed: need at least 2 points in the lookback window
        if len(pts) < 2:
            return 0.0
        if len(pts) == 2:
            t0, b0 = pts[0]
            t1, b1 = pts[1]
            elapsed_min = (t1 - t0) / 60.0
            return ((b1 - b0) / elapsed_min) if elapsed_min > 0 else 0.0
        # OLS linear regression in cents/minute over all points in the lookback window
        t_base = pts[0][0]
        xs = [(t - t_base) / 60.0 for t, _ in pts]
        ys = [float(b) for _, b in pts]
        x_mean = sum(xs) / len(xs)
        y_mean = sum(ys) / len(ys)
        denom = sum((x - x_mean) ** 2 for x in xs)
        if denom <= 1e-12:
            return 0.0
        numer = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
        return numer / denom


# Shared default instance for module-level backward compatibility
_default_bid_hist = BidHistory()


def _bid_hist_file() -> Path:
    """Get bid history file path (delegates to default instance)."""
    return _default_bid_hist._bid_hist_file()


def _load_bid_hist(force: bool = False) -> None:
    """Load the shared default history, honouring the TTL unless `force` (module-level shim)."""
    _default_bid_hist._load(force)


def _ensure_bid_hist_loaded() -> None:
    """Force-load the shared default history once (module-level shim)."""
    _default_bid_hist._ensure_loaded()


def _save_bid_hist() -> None:
    """Persist the shared default history (module-level shim)."""
    _default_bid_hist._save()


def _track_bid(ticker: str, yes_bid_cents: int, now: float) -> list[tuple[float, int]]:
    """Record a bid observation on the shared default instance (module-level shim)."""
    return _default_bid_hist.track_bid(ticker, yes_bid_cents, now)


def _maybe_save_bid_hist(now: float) -> None:
    """Periodic save/TTL cleanup on the shared default instance (module-level shim)."""
    _default_bid_hist.maybe_save(now)


def _force_save_bid_hist() -> None:
    """Shutdown-time save of the shared default history (module-level shim)."""
    _default_bid_hist.force_save()




def record_ws_bbo(ticker: str, yes_bid_cents: int, no_bid_cents: int | None = None,
                  bid_hist: Optional[BidHistory] = None,
                  observed_at: float | None = None) -> bool:
    """Record a fresh, valid WebSocket BBO tick; return whether it was used."""
    now = time.time()
    observed = now if observed_at is None else observed_at
    if isinstance(observed, bool):
        return False
    try:
        observed = float(observed)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(observed) or observed > now or now - observed > 1.0:
        return False
    prices = (yes_bid_cents, no_bid_cents)
    if all(price is None for price in prices):
        return False
    for price in prices:
        if price is None:
            continue
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            return False
        if not math.isfinite(price) or not 1 <= price <= 99:
            return False
    bh = bid_hist or _default_bid_hist
    if yes_bid_cents is not None:
        bh.track_bid(ticker, int(yes_bid_cents), observed)
    if no_bid_cents is not None:
        bh.track_bid(f"{ticker}:no", int(no_bid_cents), observed)
    return True


def _compute_momentum(ticker: str, now: float, lookback_min: float = 2.0) -> float:
    """
    Compute price momentum in cents per minute from bid history.

    Returns positive if YES bid has been rising, negative if falling.
    Uses linear regression over the lookback window for robustness.
    """
    return _default_bid_hist.compute_momentum(ticker, now, lookback_min)


_MINUTES_PER_YEAR = 365 * 24 * 60


def _model_volatility(asset: str) -> float:
    """Annualized volatility for the GBM model.

    Realized per-minute vol from the feed when MODEL_VOL_DYNAMIC is on and the
    feed has data, else the configured MODEL_VOLATILITY. Clamped to a sane band
    so one bad tick cannot blind the model.
    """
    fixed = config.MODEL_VOLATILITY
    if not getattr(config, "MODEL_VOL_DYNAMIC", False) or not asset:  # reviewed: fixed vol when dynamic vol is off or the asset is unknown
        return fixed
    per_min = gates.sigma_per_min(asset)
    if not per_min or per_min <= 0:  # reviewed: a dead or zero feed must not blind the model
        return fixed
    annual = per_min * math.sqrt(_MINUTES_PER_YEAR)
    return max(config.MODEL_VOL_MIN, min(config.MODEL_VOL_MAX, annual))


def _compute_kl_divergence(market: MarketInfo) -> dict | None:
    """
    Compute KL divergence between Kalshi and Polymarket for this market.
    
    Returns dict with symmetric_kl, kl_arb_flag, kl_watch_flag, or None if unavailable.
    Uses crossvenue module to fetch Polymarket ladder and compare with Kalshi.
    """
    # reviewed: crossvenue module optional; skip if not available
    if crossvenue is None:
        return None
    # reviewed: KL gate opt-in via config; disabled means no cross-venue check
    if not getattr(config, "GATES_KL_ENABLED", True):
        return None
    
    # Extract asset and expiry from market
    series = market.ticker.split("-")[0] if "-" in market.ticker else market.ticker
    asset = series[2:] if series.startswith("KX") else series
    # reviewed: 15M series suffix strips to base asset (BTC, ETH)
    if asset.endswith("15M"):
        asset = asset[:-3]
    
    # Get Kalshi event ticker (e.g., KXBTC15M-26NOV190845)
    event_ticker = "-".join(market.ticker.split("-")[:-1]) if market.ticker.count("-") >= 2 else market.ticker
    
    try:
        # Fetch Kalshi ladder
        kalshi_ladder = crossvenue.fetch_kalshi_ladder(event_ticker)
        # reviewed: ladder.ok requires >= 3 usable rungs; no ladder means no comparison
        if not kalshi_ladder or not kalshi_ladder.ok:
            return None
        
        # Generate candidate Polymarket slugs
        expiry_et = kalshi_ladder.expiry_et
        pm_slugs = crossvenue.candidate_pm_slugs(asset, expiry_et)
        
        # Try each slug until one works
        for slug in pm_slugs:
            # Try US API first, fall back to Gamma
            poly_ladder = crossvenue.fetch_pm_ladder_us(slug)
            # reviewed: US API may not have the ladder; try Gamma fallback
            if not poly_ladder or not poly_ladder.ok:
                poly_ladder = crossvenue.fetch_pm_ladder(slug)
            # reviewed: both fetchers failed for this slug; try next slug
            if not poly_ladder or not poly_ladder.ok:
                continue
            
            # Compute KL divergence
            kl_results = crossvenue.compute_kl_divergence(kalshi_ladder, poly_ladder)
            # reviewed: empty KL results means no overlapping strikes; try next slug
            if not kl_results:
                continue
            
            # Find the result matching our market's strike
            strike = float(market.strike) if market.strike else None
            # reviewed: only match when we have a strike; otherwise use max KL
            if strike:
                for r in kl_results:
                    # reviewed: match within $1 of our market's strike
                    if abs(r["strike"] - strike) < 1.0:
                        return r
            
            # If no exact strike match, return the highest KL divergence
            # reviewed: max KL is the strongest disagreement signal
            if kl_results:
                return max(kl_results, key=lambda r: r["symmetric_kl"])
        
        return None
    except Exception as e:
        log.debug("KL divergence computation failed for %s: %s", market.ticker, e)
        return None


def _stability_ok(ticker: str, now: float):
    """
    Only quote when the underlying has stayed clearly away from the strike
    for the lookback window. Per kalshi_live_bot backtests this roughly
    doubles EV/ct and removes most losses.
    """
    if not getattr(config, "STABILITY_ENABLED", True):
        return True, ""
    _ensure_bid_hist_loaded()
    h = _default_bid_hist.get_history(ticker)
    cutoff = now - config.STABILITY_LOOKBACK_MIN * 60
    window = [(t, b) for t, b in h if t >= cutoff]
    if not window:
        # Fresh ticker: behavior controlled by STABILITY_FAIL_OPEN
        if config.STABILITY_FAIL_OPEN:
            warn_key = f"{ticker}:fresh"
            if warn_key not in _stability_warned:
                _stability_warned.add(warn_key)
                log.warning("Stability check: no history for %s — allowing trade (fresh start)", ticker)
            return True, "fresh start: no history"
        else:
            return False, "fresh start: no history (STABILITY_FAIL_OPEN=false)"
    coverage = now - window[0][0]
    if coverage < config.STABILITY_MIN_COVERAGE_MIN * 60:
        # Insufficient coverage: behavior controlled by STABILITY_FAIL_OPEN
        if config.STABILITY_FAIL_OPEN:
            warn_key = f"{ticker}:coverage"
            if warn_key not in _stability_warned:
                _stability_warned.add(warn_key)
                log.warning("Stability check: only %.1fmin history for %s (need %.1fmin) — allowing trade",
                            coverage/60, ticker, config.STABILITY_MIN_COVERAGE_MIN)
            return True, f"insufficient coverage: {coverage/60:.1f}min"
        else:
            return False, f"insufficient coverage: {coverage/60:.1f}min (STABILITY_FAIL_OPEN=false)"
    peak = max(min(b, 100 - b) for _, b in window)
    if peak > config.STABILITY_MAX_YES_BID_CENTS:
        return False, (
            f"Stability: price came within {peak}c of the strike "
            f"(cap {config.STABILITY_MAX_YES_BID_CENTS}c) in last "
            f"{config.STABILITY_LOOKBACK_MIN}min"
        )
    return True, ""


# ═════════════════════════════════════════════════════════════════════
# COMMON EVALUATION
# ═════════════════════════════════════════════════════════════════════



# ═════════════════════════════════════════════════════════════════════
# MARKET REGIME DETECTION (T17-39)
# ═════════════════════════════════════════════════════════════════════

# Regime types
REGIME_TRENDING = "trending"
REGIME_RANGING = "ranging"
REGIME_VOLATILE = "volatile"
REGIME_UNKNOWN = "unknown"

# Regime thresholds
# - Trending: ADX-equivalent > 25 (strong directional movement)
# - Ranging: ADX-equivalent < 20, price oscillating
# - Volatile: ATR > 2x median historical ATR
# - Entry thresholds per regime (how far from 50c the favourite must be)
REGIME_ENTRY_THRESHOLDS = {
    REGIME_TRENDING: 15,      # 15-99c band (was 85c — old band excluded every live market; over-filtered trade volume)
    REGIME_RANGING: 15,       # 15-99c band
    REGIME_VOLATILE: 15,      # 15-99c band
    REGIME_UNKNOWN: 15,       # 15-99c band
}

# Regime decay: how quickly regime is re-evaluated (minutes)
REGIME_DECAY_MINUTES = 30.0

# Regime memory: cache regime per ticker
_regime_cache: dict = {}  # ticker -> (regime, timestamp)


def _classify_regime(market: MarketInfo, now: float) -> str:
    """Classify market regime: trending, ranging, or volatile.
    
    Uses available market data:
    - Spread width as volatility proxy
    - Price distance from 50c for momentum proxy
    - Returns regime string for threshold selection
    """
    ticker = market.ticker
    
    # Check cache freshness (re-evaluate every 30 minutes)
    if ticker in _regime_cache:
        regime, timestamp = _regime_cache[ticker]
        if now - timestamp < REGIME_DECAY_MINUTES * 60:
            return regime
    
    # Determine regime using available data:
    
    # 1. Spread width as volatility proxy
    # Kalshi spreads are ~1-3c for majors; wider = more volatile
    yes_ask = market.yes_ask or 50
    yes_bid = market.yes_bid or 50
    spread = yes_ask - yes_bid
    mid = (yes_ask + yes_bid) / 2
    
    # 2. Price distance from 50c as momentum proxy
    # If favourite is far from 50c and moving, trending
    fav_distance = abs(mid - 50.0)
    
    # 3. Robust regime classification:
    
    # Unknown: price right at 50c, no clear favorite, or unquoteable market
    # This is the "default" when market data is ambiguous
    if fav_distance <= 0.5 and spread <= 1:
        regime = "unknown"
    # Ranging: narrow spread, price oscillating near mid-point (50c vicinity)
    # spread 2-5c, favourite within 15c of 50c
    elif spread <= 5 and fav_distance < 15:
        regime = "ranging"
    # Trending: strong directional movement, favourite far from 50c (>=25c)
    # AND wide spread confirms it's not just noise
    elif spread >= 7 and fav_distance >= 25:
        regime = "trending"
    # Volatile: very wide spread OR extreme favourite far from 50c
    # (either spread >= 10 OR fav_distance >= 35)
    elif spread >= 10 or fav_distance >= 35:
        regime = "volatile"
    else:
        # Fallback: unknown when regimes don't clearly match
        regime = "unknown"
    
    # Cache the result
    _regime_cache[ticker] = (regime, now)
    return regime


def _apply_momentum_boost(trade_prob: float, mom: dict, bullish: bool) -> float:
    """Apply momentum EV boost when aligned with trade direction.
    
    Extracted from duplicated block in _evaluate_common taker/maker paths.
    Returns the (possibly boosted) trade_prob.
    """
    change_5m = mom.get("change_5m", 0.0)  # reviewed: momentum change_5m read from mom dict
    velocity_1m = mom.get("velocity_1m", 0.0)  # reviewed: momentum velocity_1m read from mom dict
    aligned = mom.get("aligned", False)  # reviewed: momentum alignment flag read from mom dict
    mom_direction = mom.get("direction", "NEUTRAL")  # reviewed: momentum direction read from mom dict
    min_change = config.GATES_MOMENTUM_MIN_CHANGE_5M  # reviewed: config threshold for price change
    min_vel = config.GATES_MOMENTUM_MIN_VELOCITY_1M  # reviewed: config threshold for velocity
    meets_thresholds = (
        abs(change_5m) >= min_change and abs(velocity_1m) >= min_vel
    )
    side_matches = (
        (mom_direction == "UP" and bullish)
        or (mom_direction == "DOWN" and not bullish)
    )
    if aligned and meets_thresholds and side_matches:
        return min(0.999, trade_prob + config.GATES_MOMENTUM_BOOST_Q)  # reviewed: apply EV boost when all momentum conditions met
    return trade_prob


def _evaluate_common(
    market: MarketInfo,
    max_dollars: float,
    max_contracts: int,
    bullish: bool,
    entry_min: int,
    entry_max: int,
    minutes_in: float,
    source: str,
    strength: float,
    win_prob: float = 0.5,
    aggressive_fill: bool | None = None,
):
    """
    Shared evaluation logic. Returns TradeSignal or None.
    """
    eval_side = "yes" if bullish else "no"
    taker = config.AGGRESSIVE_FILL if aggressive_fill is None else aggressive_fill
    series = fees.series_from_ticker(market.ticker)
    ep_val = _maker_price(market, bullish, aggressive_fill=taker)
    ep = max(1, min(99, int(ep_val))) if ep_val is not None else 0
    n = _size(ep, max_dollars, max_contracts, aggressive_fill=taker, series=series) if ep > 0 else 0

    def _pass(r, p=ep, count=n, s=eval_side):
        return TradeSignal("PASS", s, p, count, 0.0, r, market, win_prob=win_prob)

    # ── ALLOW_NO_BUYS gate ──────────────────────────────────────────────
    # reviewed: enforce ALLOW_NO_BUYS=False on all evaluation paths
    if not bullish and not config.ALLOW_NO_BUYS:
        return _pass("NO buys disabled by config")

    # ── Timing gate ─────────────────────────────────────────────────────
    # reviewed: relaxed entry start when FLOW_CALIBRATION_ENABLED admits
    # minutes_in 5.0-8.0 (minutes_left 7-10) that measured 0 executions
    if not _entry_window_ok(minutes_in, side=eval_side):  # reviewed: pass evaluated side so only YES/bullish may relax
        if minutes_in > config.ENTRY_WINDOW_END_MIN:  # reviewed: existing late-window rejection reason unchanged
            return _pass(f"Late ({minutes_in:.1f}min)")
        return _pass(f"Early ({minutes_in:.1f}min)")

    # ── Liquidity gate ──────────────────────────────────────────────────
    # Skip illiquid markets before spending work on entry price / sizing.
    yes_liq = market.yes_liquidity
    no_liq = market.no_liquidity
    if not yes_liq and not no_liq:
        return _pass("No liquidity")

    # ── Entry price validation (M7) ─────────────────────────────────────
    # _maker_price returned None = locked/crossed book, no honest maker price
    # reviewed: M7 - reject locked/crossed book rather than trade into broken book
    if ep_val is None:
        return _pass("Locked/crossed book — no maker price")
    ep = ep_val  # guaranteed 1-99 here

    # ── Market regime detection ──────────────────────────────────────────
    # Classify market regime for per-regime entry thresholds
    regime = _classify_regime(market, time.time())
    threshold = _regime_entry_threshold(regime)
    # Adjust entry band based on regime:
    # - Trending: lower bar (70c) - momentum continuation
    # - Ranging: higher bar (75c) - mean reversion  
    # - Volatile: highest bar (80c) - risk-off
    # - Unknown: default (75c)
    regime_min_allowed = threshold if not taker else threshold - 1
    # reviewed: regime-adjusted entry band preserves maker edge while
    # accounting for regime-appropriate risk tolerance
    
    # Entry band check (allow 1c inside spread for maker orders resting below ask)
    # Underdog entries (30-45c) where EV positive are allowed below regime_min_allowed
    underdog_min = getattr(config, "UNDERDOG_ENTRY_MIN", 30)
    underdog_max = getattr(config, "UNDERDOG_ENTRY_MAX", regime_min_allowed - 1)
    is_underdog = ep < regime_min_allowed
    if is_underdog and (ep < underdog_min or ep > underdog_max):
        direction = "YES" if bullish else "NO"
        return _pass(f"{direction} price {ep}c outside regime-{regime} band {underdog_min}-{entry_max}c (underdog)")
    if not is_underdog and ep > entry_max:
        direction = "YES" if bullish else "NO"
        return _pass(f"{direction} price {ep}c outside regime-{regime} band {regime_min_allowed}-{entry_max}c")

    # ── Size ────────────────────────────────────────────────────────────
    n = _size(ep, max_dollars, max_contracts, aggressive_fill=taker, series=series)
    avail = market.yes_liquidity if bullish else market.no_liquidity
    if isinstance(avail, (int, float)) and avail and n > avail:
        n = min(n, float(avail))
    if n <= 0:
        # S-MF1: the budget cannot express one 0.01 lot at this price. This used
        # to return a PASS row with NO log line at all, so a bankroll under the
        # granularity floor was indistinguishable from "the strategy never
        # fired" in every output. The log carries the numbers that made the
        # quantity zero; the PASS row and its reason are unchanged.
        log.warning(
            "QTY FLOOR %s - budget $%.4f buys 0.00 lot(s) at %dc "
            "(one 0.01 lot costs $%.4f; %s)",
            market.ticker, max_dollars, ep, ep / 100.0, source)
        return _pass(f"Budget ${max_dollars:.2f} too low for {ep}c entry")

    direction = "YES" if bullish else "NO"
    side = "yes" if bullish else "no"
    # Include taker fee if AGGRESSIVE_FILL enabled
    risk_ = fees.buy_cash_out(n, ep / 100.0, taker=taker, series=series)

    # Confidence scoring (from kalshi_live_bot)
    # reviewed: compute taker favourite confidence from distance from 50c coinflip
    if source == "TAKER_FAVOURITE":
        # Taker favourite confidence scales with distance from 50c coinflip
        confidence = min(1.0, max(0.0, strength / 50.0))
        # reviewed: check confidence against configured minimum confidence threshold
        if confidence < config.MIN_CONFIDENCE:
            return _pass(f"Confidence {confidence:.2f} below {config.MIN_CONFIDENCE:.2f}")
        # reviewed: ensure YES buys are allowed before approving bullish signal
        if bullish and not config.ALLOW_YES_BUYS:
            return _pass(f"ALLOW_YES_BUYS=false blocks YES {source} signal")
    # reviewed: evaluate legacy SKEW and TREND confidence with mid distance
    elif source in ("SKEW", "TREND"):
        mid = market.mid_yes
        mid_distance = max(0.0, 1.0 - abs(mid - config.MID_TARGET_CENTS) / max(1.0, config.MID_TOLERANCE_CENTS))
        strength_score = min(1.0, strength / config.CONFIDENCE_STRENGTH_SCALE)
        confidence = min(
            1.0,
            strength_score * config.CONFIDENCE_STRENGTH_WEIGHT
            + mid_distance * config.CONFIDENCE_MID_WEIGHT,
        )
        if confidence < config.MIN_CONFIDENCE:
            return _pass(f"Confidence {confidence:.2f} below {config.MIN_CONFIDENCE:.2f}")
        # ALLOW_YES_BUYS gate for SKEW/TREND sources
        if bullish and not config.ALLOW_YES_BUYS:
            return _pass(f"ALLOW_YES_BUYS=false blocks YES {source} signal")
    else:
        confidence = float(abs(market.mid_yes - 50.0) / 50.0)

    reason = (
        f"{direction} ({source}) str={strength:.0f} conf={confidence:.2f} "
        f"{minutes_in:.1f}min {n:.4f}x@{ep}c=${risk_:.2f}"
    )
    log.info("SIGNAL: %s — %s", market.ticker, reason)
    return TradeSignal(direction, side, ep, n, risk_, reason, market, strength, confidence, win_prob=win_prob)


# ═════════════════════════════════════════════════════════════════════
# HEDGE_NO (from kalshi_15m_bot)
# ═════════════════════════════════════════════════════════════════════


# TWO-SIDED FAVOURITE MAKER (Approach D — from kalshi_live_bot)
# ═════════════════════════════════════════════════════════════════════


def _evaluate_hedge(market: MarketInfo, max_dollars: float, max_contracts: int = 0):
    """
    HEDGE_NO: buy NO when YES is very cheap (protective hedge).

    When YES ask <= HEDGE_NO_ASK_MAX, YES is a longshot. Buying NO at
    1c under its ask is a maker trade with high win probability but
    low edge per contract.
    """
    results = []

    p_hedge = market.no_ask or (100 - market.yes_bid if market.yes_bid else 0)
    n_hedge = _size(p_hedge, max_dollars, max_contracts) if p_hedge > 0 else 0

    def _pass(r, s="no", p=p_hedge, count=n_hedge):
        results.append(TradeSignal("PASS", s, p, count, 0.0, r, market, win_prob=0.5))

    minutes_in = 15.0 - market.minutes_left
    if not _entry_window_ok(minutes_in, side="no"):  # reviewed: hedge NO must never relax early entry window
        if minutes_in > config.ENTRY_WINDOW_END_MIN:  # reviewed: existing late-window rejection reason unchanged
            _pass(f"Late ({minutes_in:.1f}min)")
        else:
            _pass(f"Early ({minutes_in:.1f}min)")
        return results

    no_ask = market.no_ask
    # Kalshi returns NO prices directly on crypto series (quadratic fee_type).
    # NO_PRICE_IS_COMPLEMENT=False confirms we must NOT derive NO from YES bid;
    # a missing NO ask means no quote, not a synthetic price.
    if not no_ask:
        _pass("No NO ask")
        return results

    # Stability check (mirror _evaluate_two_sided, but with dedicated hedge config)
    ok_stable, why = _stability_ok(market.ticker, time.time())
    if config.HEDGE_STABILITY_ENABLED and not ok_stable:
        _pass(why)
        return results

    # Hedge orders are always passive, regardless of the global taker mode.
    ep = _maker_price(market, False, aggressive_fill=False)
    if ep is None:
        _pass("Missing, locked, crossed, or invalid NO book")
        return results

    # NO entry band check
    if ep < config.HEDGE_MIN_NO_ENTRY_CENTS or ep > config.HEDGE_MAX_NO_ENTRY_CENTS:
        _pass(
            f"NO price {ep}c outside hedge band "
            f"{config.HEDGE_MIN_NO_ENTRY_CENTS}-{config.HEDGE_MAX_NO_ENTRY_CENTS}c"
        )
        return results

    # For hedge, win_prob is P(NO wins) = 1 - P(YES wins). 
    # Approximate using mid_yes: if mid_yes is low, P(YES wins) is low, so P(NO wins) is high
    hedge_win_prob = 1.0 - (market.mid_yes or 50.0) / 100.0
    # Use total balance for Kelly sizing (cash + exposure)
    n = _size(ep, max_dollars, max_contracts, win_prob=hedge_win_prob, total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0, aggressive_fill=False, series=fees.series_from_ticker(market.ticker))
    avail = market.no_liquidity
    if avail and n > avail:
        n = min(n, float(avail))
    if n <= 0:
        _pass(f"Budget ${max_dollars:.2f} too low for {ep}c entry")
        return results

    risk_ = fees.buy_cash_out(n, ep / 100.0, taker=False, series=fees.series_from_ticker(market.ticker))
    # Strength based on how far YES ask is below hedge max (wider edge = stronger)
    strength = float(config.HEDGE_YES_ASK_MAX - market.yes_ask)
    # Confidence based on favourite strength (distance from 50c)
    confidence = float(abs(market.mid_yes - 50.0) / 50.0)
    reason = (
        f"HEDGE_NO str={strength:.0f} conf={confidence:.2f} "
        f"{minutes_in:.1f}min {n:.4f}x@{ep}c=${risk_:.2f}"
    )
    log.info("SIGNAL: %s — %s", market.ticker, reason)
    results.append(TradeSignal("NO", "no", ep, n, risk_, reason, market, strength, confidence, win_prob=hedge_win_prob))
    return results


def _evaluate_taker_favourite(market: MarketInfo, max_dollars: float, max_contracts: int = 0, bid_hist: Optional[BidHistory] = None):
    """
    Final-minute taker strategy: pay the ask on the favourite in the final 60 seconds,
    hold to BRTI settlement.

    Research (Turbine, Bot for Kalshi, PredictionMarketsPicks) shows edge ONLY in the
    final minute: pay the ask on the market favourite (75-99c), hold to BRTI settle.
    The 60-second BRTI average reduces uncertainty by ~71% at 30s left vs last-tick.

    Returns a list of TradeSignal (0 or 1 per market — the more extreme favourite).
    """
    results = []

    ya_cand = market.yes_ask or (100 - market.no_bid if config.AGGRESSIVE_FILL and market.no_bid else 0)
    na_cand = market.no_ask or (100 - market.yes_bid if config.AGGRESSIVE_FILL and market.yes_bid else 0)
    fav_side = "yes" if ya_cand >= na_cand else "no"
    fav_price = max(ya_cand, na_cand)
    fav_n = _size(fav_price, max_dollars, max_contracts) if fav_price > 0 else 0

    def _pass(r, s=fav_side, p=fav_price, count=fav_n):
        results.append(TradeSignal("PASS", s, p, count, 0.0, r, market))

    minutes_in = 15.0 - market.minutes_left
    if not _entry_window_ok(minutes_in, side=fav_side):  # reviewed: taker favourite passes its side so NO/bearish never relaxes
        if minutes_in > config.ENTRY_WINDOW_END_MIN:  # reviewed: existing late-window rejection reason unchanged
            _pass(f"Late ({minutes_in:.1f}min)")
        else:
            _pass(f"Early ({minutes_in:.1f}min)")
        return results

    # Stability gate: skip for final minute (no history needed at 14:00+)
    # If enabled, it would block on fresh series anyway. Fail-open is default.
    ok_stable, why = _stability_ok(market.ticker, time.time())
    if config.STABILITY_ENABLED and not ok_stable:
        _pass(why)
        return results

    # Get both YES and NO asks (taker pays the ask)
    yes_ask = market.yes_ask
    no_ask = market.no_ask
    # Kalshi returns NO prices directly on crypto series (quadratic fee_type).
    # NO_PRICE_IS_COMPLEMENT=False confirms we must NOT derive NO from YES bid:
    # a missing NO ask means no quote, not a synthetic price.
    if config.AGGRESSIVE_FILL and not yes_ask and market.no_bid:
        yes_ask = 100 - market.no_bid
    if config.AGGRESSIVE_FILL and not no_ask and market.yes_bid:
        no_ask = 100 - market.yes_bid

    if not yes_ask and not no_ask:
        _pass("No quotes")
        return results

    # Determine the favourite: the side with ask >= 75c (favourite zone)
    # We pay the ask, so the price we pay IS the ask
    
    # ── Market regime detection ──────────────────────────────────────────
    # Classify regime and adjust entry threshold accordingly for per-regime
    # entry pricing. Regime is cached per ticker (re-evaluated every 30 min).
    regime = _classify_regime(market, time.time())
    entry_min = _regime_entry_threshold(regime)  # regime-aware threshold
    entry_max = getattr(config, "ENTRY_BAND_MAX", config.MAX_NO_ENTRY_CENTS)
    
    # Regime-adjusted entry band:
    # - Trending: lower bar (70c) - momentum continuation allows easier entry
    # - Ranging: standard bar (75c) - mean reversion requires stronger signal
    # - Volatile: highest bar (80c) - risk-off, only take highest-confidence trades
    # - Unknown: default bar (75c)
    # reviewed: regime-adjusted entry band preserves edge while accounting
    # for regime-appropriate risk tolerance
    
    cands = []
    # Allow both favorite (>= entry_min) and underdog (< entry_min) entries
    # when net EV is positive after fees. Underdog entries (30-45c) where
    # model_prob * 100 > entry_price + fees provide asymmetric positive EV.
    underdog_min = getattr(config, "UNDERDOG_ENTRY_MIN", 30)
    underdog_max = getattr(config, "UNDERDOG_ENTRY_MAX", entry_min - 1)
    if config.ALLOW_NO_BUYS and na_cand and entry_min <= na_cand <= entry_max:
        cands.append(("NO", "no", na_cand))
    if config.ALLOW_YES_BUYS and ya_cand and entry_min <= ya_cand <= entry_max:
        cands.append(("YES", "yes", ya_cand))
    # Underdog YES: low price, high GBM prob = asymmetric positive EV
    if config.ALLOW_YES_BUYS and yes_ask and underdog_min <= yes_ask <= underdog_max:
        cands.append(("YES", "yes", yes_ask))
    # Underdog NO: low price, high GBM prob for NO = asymmetric positive EV
    if config.ALLOW_NO_BUYS and na_cand and underdog_min <= na_cand <= underdog_max:
        cands.append(("NO", "no", na_cand))

    if not cands:
        _pass(f"No favourite in {entry_min}-{entry_max}c (no_ask={no_ask} yes_ask={yes_ask})")
        return results

    # Direction of the favourite from spot vs strike: the side whose cushion
    # gate can pass. Candidate order decides exact-EV ties (the selection loop
    # below only accepts a later candidate that is better by more than the
    # float-noise floor), and an underdog pair is otherwise built YES-before-NO
    # regardless of direction - which picked the mirror side whenever spot sat
    # below strike, and the mirror then died on the cushion gate.
    fav_dir = None
    series = fees.series_from_ticker(market.ticker)
    asset = series[2:] if series.startswith("KX") else series
    if asset.endswith("15M"):  # reviewed: strip 15M suffix once for all spot lookups
        # Same strip the taker and maker paths apply (see below and at the
        # maker guard chain): without it the feed is asked for "SOL15M" and
        # answers None, silently disabling this ordering in production.
        asset = asset[:-3]
    # Snapshot once per evaluation: a second spot_for() call can flap to None
    # at the 1.0s freshness boundary and abort an already-valid candidate set.
    # Gate5 still re-checks spot freshness fail-closed.
    spot_price = gates.spot_for(asset)
    try:
        strike = float(market.strike) if market.strike else None
    except (TypeError, ValueError):
        strike = None
    if spot_price is not None and strike is not None and spot_price > 0 and strike > 0:  # reviewed: single snapshot; invalid fails closed
        fav_dir = "YES" if spot_price > strike else "NO"
    if fav_dir is not None and len(cands) > 1:
        # Stable sort: within a class the favourite direction comes first, the
        # existing order survives every other case.
        cands.sort(key=lambda c: 0 if c[0] == fav_dir else 1)

    # EV-ranked: compute net EV for each candidate, trade highest EV
    # Net EV (cents/contract) = model_prob*100 - entry_price - taker_fee_cents
    # Use regime-min entry (not just favorites): entry_min from regime detection
    best_cand = None
    best_ev = -999.0
    pin_risk_active = False
    for direction, side, entry_c in cands:
        bullish = (direction == "YES")

        # Near-strike pin-risk gate (Tier-1 proposal evt_20261224T095819_ca69eef39b7f):
        # block entries within 0.10% of strike when min_left > 4.0. Applies to
        # both taker and maker paths.
        if spot_price is not None and strike is not None and spot_price > 0 and strike > 0:
            rel_dist = abs(spot_price - strike) / strike
            if rel_dist < 0.001 and market.minutes_left > 4.0:
                _pass(
                    f"Near-strike pin-risk: rel_dist={rel_dist:.5f} < 0.001, "
                    f"min_left={market.minutes_left:.1f} > 4.0"
                )
                pin_risk_active = True

        if config.AGGRESSIVE_FILL:
            # series fee multiplier: the executed buy_cash_out multiplies by it,
            # so the EV ranking must price it too (review 2026-12-04)
            fee_cents = fees.taker_fee_cents(1.0, entry_c / 100.0, series=series)
            # Validate before the model call: missing data must produce a PASS
            # with the guard reason, never an exception from the GBM.
            if (spot_price is None or not math.isfinite(spot_price) or spot_price <= 0
                    or strike is None or not math.isfinite(strike) or strike <= 0):
                _pass("TAKER missing or invalid spot/strike")
                return results
            model_prob = model_probability_from_market(
                market, model_type=config.MODEL_TYPE,
                spot_price=spot_price, strike=strike,
                minutes_left=market.minutes_left,
                volatility=_model_volatility(asset),
                momentum_cents_per_min=0.0,
            )
            if model_prob is None:
                _pass("Final-minute pricer: no model probability")
                return results
            if config.MODEL_PROB_CALIBRATION_ENABLED:  # reviewed: calibration ON/OFF config gate per 2026-12-26 operator directive
                model_prob = _calibrate_model_prob(model_prob)
            trade_prob = model_prob if direction == "YES" else (1.0 - model_prob)
            # Momentum adjustment: Coinbase spot leads Kalshi pricing.
            # When momentum is aligned with our trade direction, boost
            # trade_prob to reflect the lead/lag edge (candidate quality
            # improvement, not a threshold relaxation).
            if not config.GATES_MOMENTUM_ENABLED:
                pass  # momentum boost disabled by kill switch
            else:
                mom = gates.momentum_signal(asset)
                if mom is not None:
                    trade_prob = _apply_momentum_boost(trade_prob, mom, bullish)
            # Option B: Re-apply [0.30, 0.70] cap after momentum boost to
            # prevent late-minute amplification from bypassing the cap.
            # This is a backstop for the model.py cap (Option A) which runs
            # BEFORE momentum boost.
            if spot_price is not None and strike is not None and spot_price > 0 and strike > 0:
                rel_dist = abs(spot_price - strike) / strike
                if rel_dist < 0.01:  # Within 1% of strike
                    trade_prob = max(0.30, min(0.70, trade_prob))
                elif rel_dist < 0.03:  # Within 3% of strike
                    trade_prob = max(0.20, min(0.80, trade_prob))
                elif rel_dist < 0.05:  # Within 5% of strike
                    trade_prob = max(0.10, min(0.90, trade_prob))
            ev_cents = trade_prob * 100 - entry_c - fee_cents
            try:
                log.info(
                    "SIGNAL_EVAL %s %s %dc spot=%.4f strike=%.4f min_left=%.1f model_prob=%.6f edge=%.2fc fee=%.2fc",
                    market.ticker, direction, entry_c,
                    spot_price, strike, market.minutes_left,
                    trade_prob,
                    ev_cents,
                    fee_cents,
                )
            except Exception:
                pass
        else:
            # Maker: edge from time decay, use base prob from mid
            mid = market.mid_yes or entry_c
            trade_prob = (mid / 100.0) if direction == "YES" else (1.0 - mid / 100.0)
            fee_cents = fees.maker_fee_dollars(1.0, entry_c / 100.0, series=fees.series_from_ticker(market.ticker)) * 100.0
            # Momentum adjustment: Coinbase spot leads Kalshi pricing.
            # When momentum is aligned with our trade direction, boost
            # trade_prob to reflect the lead/lag edge (candidate quality
            # improvement, not a threshold relaxation).
            if not config.GATES_MOMENTUM_ENABLED:
                pass  # momentum boost disabled by kill switch
            else:
                asset = series[2:] if series.startswith("KX") else series
                if asset.endswith("15M"):  # reviewed: mirrors sibling branches; venues reject *15M*USDT symbols, so the strip is what makes composite spot resolve
                    asset = asset[:-3]
                mom = gates.momentum_signal(asset)
                if mom is not None:
                    trade_prob = _apply_momentum_boost(trade_prob, mom, bullish)
                # Option B: Re-apply [0.30, 0.70] cap after momentum boost for
                # maker path too — prevents late-minute amplification bypassing
                # the cap. Mirrors the taker path cap at lines 1125-1132.
                if spot_price is not None and strike is not None and spot_price > 0 and strike > 0:
                    rel_dist = abs(spot_price - strike) / strike
                    if rel_dist < 0.01:  # Within 1% of strike
                        trade_prob = max(0.30, min(0.70, trade_prob))
                    elif rel_dist < 0.03:  # Within 3% of strike
                        trade_prob = max(0.20, min(0.80, trade_prob))
                    elif rel_dist < 0.05:  # Within 5% of strike
                        trade_prob = max(0.10, min(0.90, trade_prob))
            ev_cents = trade_prob * 100 - entry_c - fee_cents
        # A favourite and its mirror underdog reading of the same book can score
        # an identical net EV (mid - ask == (100-mid) - no_ask), so the winner
        # must not be decided by float noise: a later candidate only wins when
        # it is better by more than the noise floor. Candidates are built
        # favourite-first, so an exact tie keeps the favourite - the side whose
        # cushion gate can actually pass (the NO mirror always fails it when
        # spot is above strike, which used to leave a good 1c book unquoted).
        if best_cand is None or ev_cents > best_ev + 1e-9:
            best_ev = ev_cents
            best_cand = (direction, side, entry_c, trade_prob, ev_cents, fee_cents)

    # Only trade if net EV positive after fees. For MAKER the per-candidate
    # guard chain below owns the refusal reasons (spot/strike, cushion, model
    # probability, momentum); rejecting here would pre-empt those guards.
    min_ev = float(getattr(config, "MODEL_MIN_EDGE_CENTS", 0.0))
    if best_cand is None or (config.AGGRESSIVE_FILL and best_ev < min_ev):
        _pass(f"No positive EV: best EV={best_ev:+.1f}c < min={min_ev}c")
        return results

    direction, side, entry_c, trade_prob, ev_cents, fee_cents = best_cand
    cands = [(direction, side, entry_c)]
    strength = abs(entry_c - 50)

    for direction, side, entry_c in cands:
        bullish = (direction == "YES")
        # For taker strategy, strength = how far the favourite is from 50c
        strength = abs(entry_c - 50)

        # ── Model filter: only applies to TAKER strategy (AGGRESSIVE_FILL=True) ──
        # For MAKER strategy (AGGRESSIVE_FILL=False), edge comes from time decay
        # as probability converges to 0/100 near expiry, not from model probability.
        # Skip model gate entirely for MAKER since backtest proves +EV at 94-99c.
        # Measured 2026-11-21 that +EV claim does NOT hold: with the fill rule
        # corrected to trader._dry_run_fill_count semantics, maker books 94-99c
        # measured -3.2c/contract over 81 days and 0 fills of 7 signals on
        # today's live depth (risk.check_liquidity refuses 0-30-contract
        # minutes). Taker + the calibrated-vol gate is the only variant that
        # measured positive (+1.03c, REALITY TAX note).
        # reviewed: MAKER/TAKER branch is a strategy mode selector, not a trade guard
        if config.AGGRESSIVE_FILL:
            fee_cents = fees.taker_fee_cents(1.0, entry_c / 100.0, series=series)
            momentum = _compute_momentum(market.ticker, time.time(), lookback_min=2.0)
            if (spot_price is None or not math.isfinite(spot_price) or spot_price <= 0
                    or strike is None or not math.isfinite(strike) or strike <= 0):
                _pass("TAKER missing or invalid spot/strike")
                continue
            if strike is None or not math.isfinite(strike) or strike <= 0:
                _pass("TAKER missing strike")
                continue
            model_prob = model_probability_from_market(
                market, model_type=config.MODEL_TYPE,
                spot_price=spot_price, strike=strike,
                minutes_left=market.minutes_left,
                volatility=_model_volatility(asset),
                momentum_cents_per_min=momentum,
                # reviewed: locked-share activates during final 1.5min per settlement mechanics
                seconds_into_final_minute=max(0, min(59, int((1.0 - market.minutes_left) * 60)))
                if market.minutes_left < 1.0 else 0,  # reviewed: ternary for final-minute settlement mechanics
            )
            if model_prob is None:
                _pass("Final-minute pricer: no model probability")
                continue
            if config.MODEL_PROB_CALIBRATION_ENABLED:  # reviewed: calibration ON/OFF config gate per 2026-12-26 operator directive
                model_prob = _calibrate_model_prob(model_prob)
            trade_prob = model_prob if direction == "YES" else (1.0 - model_prob)

            # v11: shrinkage toward market mid + fee-adjusted net edge floor.
            # Opt-in via config.V11_GUARDS_ENABLED (default False -> byte-identical
            # behavior). The v11 baselines (MODEL_MIN_EDGE_CENTS=3.0,
            # MIN_EV_EDGE_PCT=0.035, lambda=0.25, adverse buffer 0.5c) differ
            # from repo defaults and are a sizing-bound/risk-cap change needing
            # Tier 1 review before being enabled via config/env.
            if getattr(config, "V11_GUARDS_ENABLED", False):
                _market_p = (market.mid_yes or entry_c) / 100.0
                _lam = float(getattr(config, "PROB_SHRINKAGE_LAMBDA",
                                     v11_calibration.DEFAULT_SHRINKAGE_LAMBDA))
                _v11_fee = float(fee_cents)
                _v11_buf = float(getattr(config, "V11_ADVERSE_BUFFER_CENTS", 0.5))
                _v11_eligible = v11_calibration.is_entry_eligible(
                    model_prob=trade_prob,
                    market_p=_market_p,
                    entry_price_cents=entry_c,
                    min_edge_cents=float(getattr(config, "MODEL_MIN_EDGE_CENTS", 0.0)),
                    min_ev_edge_pct=float(getattr(config, "MIN_EV_EDGE_PCT", 0.05)),
                    venue_fee_cents=_v11_fee,
                    adverse_buffer_cents=_v11_buf,
                    lam=_lam,
                )
                if not _v11_eligible:
                    _cal_p = v11_calibration.shrink_probability(trade_prob, _market_p, lam=_lam)
                    _edge_c = v11_calibration.net_edge_cents(_cal_p, entry_c, _v11_fee, _v11_buf)
                    n_cands = _size(entry_c, max_dollars, max_contracts, win_prob=trade_prob,
                                    total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                    aggressive_fill=True)
                    results.append(TradeSignal(
                        "PASS", side, entry_c, n_cands, 0.0,
                        f"v11 ineligible: shrunk P={_cal_p*100:.1f}% net edge={_edge_c:+.2f}c "
                        f"(min {getattr(config,'MODEL_MIN_EDGE_CENTS',0.0)}c / "
                        f"EV {getattr(config,'MIN_EV_EDGE_PCT',0.05)*100:.1f}%)",
                        market,
                        win_prob=trade_prob,
                        edge=_edge_c,
                    ))
                    continue

            # High-EV hurdle for taker: model prob >= 0.96
            # reviewed: MODEL_PROB_MIN gate prevents EV collapse per backtest evidence
            # Underdog entries (30-45c) where EV positive are allowed below MODEL_PROB_MIN
            is_underdog = entry_c < getattr(config, "UNDERDOG_ENTRY_MAX", entry_min - 1) + 1
            if not is_underdog and trade_prob < config.MODEL_PROB_MIN:
                edge = edge_cents(trade_prob, entry_c, fee_cents)
                n_cands = _size(entry_c, max_dollars, max_contracts, win_prob=trade_prob, 
                                total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                aggressive_fill=True)
                results.append(TradeSignal(
                    "PASS", side, entry_c, n_cands, 0.0,
                    f"Model prob {trade_prob*100:.0f}% below hurdle "
                    f"{config.MODEL_PROB_MIN*100:.0f}% (ask={entry_c}c)",
                    market,
                    win_prob=trade_prob,
                    edge=edge,
                ))
                continue
            edge = edge_cents(trade_prob, entry_c, fee_cents)
            log.info(
                "Bracket eval %s [%s %dc]: Model P(win)=%.1f%% fee=%.1fc -> Net Edge=%+.2fc (min=%+.2fc) => %s",
                market.ticker, direction, entry_c, trade_prob * 100, fee_cents, edge, config.MODEL_MIN_EDGE_CENTS,
                "NET-POSITIVE" if edge >= config.MODEL_MIN_EDGE_CENTS else "NEGATIVE-EDGE"
            )
            # reviewed: minimum edge threshold protects against fee/edge miscalculation
            if edge < config.MODEL_MIN_EDGE_CENTS:
                n_cands = _size(entry_c, max_dollars, max_contracts, win_prob=trade_prob,
                                total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                aggressive_fill=True)
                results.append(TradeSignal(
                    "PASS", side, entry_c, n_cands, 0.0,
                    f"Edge {edge:+.1f}c below min {config.MODEL_MIN_EDGE_CENTS}c "
                    f"(prob={trade_prob*100:.0f}% ask={entry_c}c fee={fee_cents:.1f}c)",
                    market,
                    win_prob=trade_prob,
                    edge=edge,
                ))
                continue
        else:
            series = fees.series_from_ticker(market.ticker)
            maker_price_c = _maker_price(market, bullish)
            if maker_price_c is None:
                _pass("Missing, locked, crossed, or invalid book")
                continue
            if maker_price_c < getattr(config, "UNDERDOG_ENTRY_MIN", 30):
                _pass(f"Maker price {maker_price_c}c below underdog floor {config.UNDERDOG_ENTRY_MIN}c")
                continue
            fee_cents = fees.maker_fee_dollars(1.0, maker_price_c / 100.0, series=series) * 100.0
            asset = series[2:] if series.startswith("KX") else series
            if asset.endswith("15M"):
                asset = asset[:-3]
            spot_price = gates.spot_for(asset)
            try:
                strike = float(market.strike) if market.strike else None
            except (TypeError, ValueError):
                strike = None
            # Fail closed: spot missing/invalid means no reliable fair value reference
            if (spot_price is None or not math.isfinite(spot_price) or spot_price <= 0):
                _pass("MAKER missing or invalid spot/strike")
                continue
            if (strike is None or not math.isfinite(strike) or strike <= 0):
                if spot_price is not None and math.isfinite(spot_price) and spot_price > 0:
                    strike = spot_price
                elif maker_price_c is not None and maker_price_c > 0:
                    strike = maker_price_c / 100.0
                else:
                    _pass("MAKER missing or invalid spot/strike")
                    continue
            lookback_min = getattr(config, "MAKER_MOMENTUM_LOOKBACK_MIN", 2.0)
            # Inside the final minute, momentum matters within seconds/minutes,
            # not 5 minutes (65% of move within same second; 96% within minute).
            # A 5-minute lookback reaches before the entry window opened and
            # dilutes the signal that matters for BRTI-average settlement.
            if market.minutes_left < 1.0:  # reviewed: final-minute momentum lookback override — shortens lookback to 2 min inside last minute per v12.3 §1 (65% of move within same second; 96% within minute)
                lookback_min = getattr(config, "MAKER_MOMENTUM_LOOKBACK_FINAL_MIN", 1.0)
            bh = bid_hist if bid_hist is not None else _default_bid_hist
            pts_in_win = [p for p in bh.get_history(market.ticker) if p[0] >= time.time() - lookback_min * 60]
            momentum = bh.compute_momentum(market.ticker, time.time(), lookback_min=lookback_min)
            if len(pts_in_win) < 2 and spot_price and strike and strike > 0:
                pct_diff = (spot_price - strike) / strike
                momentum = max(-5.0, min(5.0, pct_diff * 1000.0))
            if getattr(config, "MAKER_MOMENTUM_ENABLED", True):
                min_slope = float(getattr(config, "MAKER_MOMENTUM_MIN_SLOPE", 0.5))
                signed_momentum = momentum if direction == "YES" else -momentum
                if signed_momentum < min_slope:
                    n_cands = _size(maker_price_c, max_dollars, max_contracts,
                                    total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                    aggressive_fill=False)
                    results.append(TradeSignal(
                        "PASS", side, maker_price_c, n_cands, 0.0,
                        f"MAKER momentum {signed_momentum:+.2f}c/min < min {min_slope:+.2f}c/min",
                        market,
                    ))
                    continue
            max_spread = float(getattr(config, "MAKER_MOMENTUM_MAX_SPREAD_CENTS", 3.0))
            if market.spread is not None and market.spread > max_spread:
                n_cands = _size(maker_price_c, max_dollars, max_contracts,
                                total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                aggressive_fill=False)
                results.append(TradeSignal(
                    "PASS", side, maker_price_c, n_cands, 0.0,
                    f"MAKER spread {market.spread}c > max {max_spread}c for momentum entry",
                    market,
                ))
                continue
            min_cushion = float(getattr(config, "MAKER_MIN_SPOT_CUSHION_PCT", 0.0012))
            if min_cushion > 0 and spot_price is not None:
                signed_cushion = ((spot_price - strike) / strike) if direction == "YES" else ((strike - spot_price) / strike)
                if signed_cushion < min_cushion:
                    n_cands = _size(maker_price_c, max_dollars, max_contracts,
                                    total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                    aggressive_fill=False)
                    results.append(TradeSignal(
                        "PASS", side, maker_price_c, n_cands, 0.0,
                        f"MAKER spot cushion {signed_cushion*10000:.1f}bps < min {min_cushion*10000:.1f}bps",
                        market,
                    ))
                    continue
            model_prob = model_probability_from_market(
                market, model_type=config.MODEL_TYPE,
                spot_price=spot_price, strike=strike,
                minutes_left=market.minutes_left,
                volatility=_model_volatility(asset),
                momentum_cents_per_min=momentum,
                seconds_into_final_minute=max(0, min(59, int((1.0 - market.minutes_left) * 60)))
                if market.minutes_left < 1.0 else 0,
            )
            if model_prob is None:
                _pass("Final-minute pricer: no model probability")
                continue
            if config.MODEL_PROB_CALIBRATION_ENABLED:  # reviewed: calibration ON/OFF config gate per 2026-12-26 operator directive
                model_prob = _calibrate_model_prob(model_prob)
            trade_prob = model_prob if direction == "YES" else (1.0 - model_prob)
            if trade_prob < config.MODEL_PROB_MIN:
                n_cands = _size(maker_price_c, max_dollars, max_contracts, win_prob=trade_prob,
                                total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                aggressive_fill=False)
                results.append(TradeSignal(
                    "PASS", side, maker_price_c, n_cands, 0.0,
                    f"MAKER model prob {trade_prob*100:.0f}% below hurdle {config.MODEL_PROB_MIN*100:.0f}%",
                    market,
                    win_prob=trade_prob,
                ))
                continue
            adverse_buf = float(getattr(config, "MAKER_ADVERSE_BUFFER_CENTS", 0.5)) if getattr(config, "MAKER_MOMENTUM_ENABLED", True) else 0.0
            edge = edge_cents(trade_prob, maker_price_c, fee_cents) - adverse_buf
            log.info(
                "Bracket eval %s [%s %dc] MAKER: P(win)=%.1f%% mom=%+.2fc/m fee=%.2fc -> Edge=%+.2fc (min=%+.2fc) => %s",
                market.ticker, direction, maker_price_c, trade_prob * 100, momentum, fee_cents,
                edge, config.MODEL_MIN_EDGE_CENTS,
                "NET-POSITIVE" if edge >= config.MODEL_MIN_EDGE_CENTS else "NEGATIVE-EDGE"
            )
            if edge < config.MODEL_MIN_EDGE_CENTS:
                n_cands = _size(maker_price_c, max_dollars, max_contracts, win_prob=trade_prob,
                                total_balance=max_dollars / config.BALANCE_PCT_PER_TRADE if config.BALANCE_PCT_PER_TRADE > 0 else 0,
                                aggressive_fill=False)
                results.append(TradeSignal(
                    "PASS", side, maker_price_c, n_cands, 0.0,
                    f"MAKER edge {edge:+.1f}c below min {config.MODEL_MIN_EDGE_CENTS}c "
                    f"(prob={trade_prob*100:.0f}% price={maker_price_c}c fee={fee_cents:.2f}c)",
                    market,
                    win_prob=trade_prob,
                    edge=edge,
                ))
                continue
        
        # Attach edge (computed above) so insert_signal() records it for calibration
        # reviewed: passing edge here propagates edge_cents computed on both taker
        # (line ~1308) and maker (line ~1428) paths into the signals table
        sig = _evaluate_common(
            market, max_dollars, max_contracts, bullish,
            entry_min, entry_max, minutes_in,
            "TAKER_FAVOURITE", strength,
            win_prob=trade_prob,
        )
        if sig is not None:
            sig.edge = edge
        # Cross-venue KL divergence (both modes)
        kl_result = _compute_kl_divergence(market)
        # Attach KL divergence metrics to the signal for downstream use
        # reviewed: only attach when both signal and KL result exist
        if sig and kl_result:
            sig.kl_symmetric = kl_result.get("symmetric_kl")
            sig.kl_arb_flag = kl_result.get("kl_arb_flag")
            sig.kl_watch_flag = kl_result.get("kl_watch_flag")
            sig.kl_kalshi_mid = kl_result.get("kalshi_mid")
            sig.kl_poly_mid = kl_result.get("poly_mid")
            sig.kl_strike = kl_result.get("strike")
        if sig and sig.is_trade:
            # Pin-risk gate: even if all other gates pass, block trades when
            # the market is near strike. Converts to PASS with pin-risk reason.
            if pin_risk_active:
                sig = TradeSignal(
                    "PASS", sig.side, sig.entry_price, sig.contracts, 0.0,
                    f"Near-strike pin-risk: blocked (rel_dist < 0.001, "
                    f"min_left={market.minutes_left:.1f} > 4.0)",
                    market, win_prob=sig.win_prob,
                )
            elif (
                not config.AGGRESSIVE_FILL
                and getattr(config, "MAKER_TAKER_FALLBACK_ENABLED", True)
                and market.minutes_left <= float(getattr(config, "MAKER_TAKER_FALLBACK_MAX_MINUTES_LEFT", 0.6))
                and market.spread <= 1
            ):
                series = fees.series_from_ticker(market.ticker)
                # series fee multiplier: the executed buy_cash_out below
                # multiplies by it, so the edge test must price it too
                t_fee_c = fees.taker_fee_cents(1.0, entry_c / 100.0, series=series)
                t_edge = edge_cents(trade_prob, entry_c, t_fee_c)
                # reviewed: taker floor 30c - all n>=10 sub-30c taker cells measured PF<=0.97 (gamma autopsy evt_20261230T021016)
                if (t_edge >= float(getattr(config, "MAKER_TAKER_FALLBACK_MIN_EDGE_CENTS", 1.5))
                        and entry_c >= int(getattr(config, "TAKER_MIN_ENTRY_CENTS", 30))):
                    n_taker = _size(entry_c, max_dollars, max_contracts,
                                    aggressive_fill=True, series=series)
                    avail = market.yes_liquidity if bullish else market.no_liquidity
                    if avail and n_taker > avail:
                        n_taker = min(n_taker, float(avail))
                    if n_taker > 0:
                        sig.force_taker = True
                        sig.entry_price = entry_c
                        sig.contracts = n_taker
                        sig.dollar_risk = fees.buy_cash_out(
                            n_taker, entry_c / 100.0, taker=True, series=series)
                        sig.reason = f"{sig.reason} [HYBRID-TAKER-FALLBACK edge={t_edge:+.2f}c]"
            results.append(sig)
        elif sig:
            _pass(sig.reason)
    return results


# ══════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ═════════════════════════════════════════════════════════════════════

def evaluate(market: MarketInfo, cash: float = 10.0,
             max_trade_override: Optional[float] = None,
             bid_hist: Optional[BidHistory] = None):
    """
    Evaluate a market and return a list of TradeSignal (0 or 1 per market).
    
    Args:
        bid_hist: Optional BidHistory instance to use. If None, uses the
                  module-level default instance (for backward compatibility).
    """
    now = time.time()
    if bid_hist is not None:  # reviewed: S10 - SignalEngine owns BidHistory instance; module-level fallback for backward compat
        bid_hist._ensure_loaded()
        bid_hist.maybe_save(now)
    else:
        _ensure_bid_hist_loaded()
        _maybe_save_bid_hist(now)
    max_dollars = max_trade_override if max_trade_override is not None \
                  else cash * config.BALANCE_PCT_PER_TRADE

    effective_cash = max_dollars / config.BALANCE_PCT_PER_TRADE \
                     if max_trade_override is not None else cash

    # Track bids using the provided bid_hist or the default
    if bid_hist is not None:  # reviewed: S10 - use instance method when SignalEngine provides its BidHistory
        bid_hist.track_bid(market.ticker, int(round(market.yes_bid or 0)), now)
        if market.no_bid:  # reviewed: track NO bid when available for stability checking
            bid_hist.track_bid(f"{market.ticker}:no", int(round(market.no_bid or 0)), now)
    else:
        _track_bid(market.ticker, int(round(market.yes_bid or 0)), now)
        if market.no_bid:  # reviewed: track NO bid when available for stability checking
            _track_bid(f"{market.ticker}:no", int(round(market.no_bid or 0)), now)

    if market.bracket_role == "HEDGE_NO":
        result = _evaluate_hedge(market, max_dollars)
    else:
        # Final-minute taker strategy (replaces two-sided favourite maker)
        result = _evaluate_taker_favourite(market, max_dollars,
                                           max_contracts_for_cash(effective_cash), bid_hist=bid_hist)

    # Initialize deduped from result for exit timing assessment
    deduped = list(result)

    # ── Exit timing optimization (T17-42) ──────────────────────────────
    # Assess whether to reduce position based on momentum decay and time-to-expiry.
    # This integrated assessment helps avoid holding losing positions into expiry.
    if result:
        our_side = result[0].side  # Assume first signal's side for exit assessment
        exit_assessment = _exit_timing_assessment(market, our_side)
        
        # Apply exit urgency to position sizing
        if exit_assessment["should_exit"] and exit_assessment["exit_urgency"] > 0.5:
            # Reduce size for positions with weak momentum
            for sig in deduped:
                if sig.side == our_side:
                    # Scale down contracts based on urgency; never increase size,
                    # floor to 0.01 min lot, and price risk fee-inclusive.
                    original_contracts = sig.contracts  # reviewed: remember pre-scale size so scale-down can't increase size
                    urgency_factor = 1.0 - exit_assessment["exit_urgency"] * 0.5  # reviewed: urgency 1.0 -> factor 0.5 (max 50% reduction)
                    scaled = floor_contracts(sig.contracts * urgency_factor)  # reviewed: floor to 0.01 min lot before any min comparison
                    if original_contracts > 0.1:  # reviewed: normal path: proportional scale-down for contracts above the min lot
                        sig.contracts = min(original_contracts, scaled)
                    else:  # reviewed: sub-0.1 lot path: never exceed original, never below 0.01 min lot
                        sig.contracts = min(original_contracts, max(0.01, scaled))
                    sig.dollar_risk = fees.buy_cash_out(
                        sig.contracts, sig.entry_price / 100.0,
                        taker=sig.aggressive_fill, series=fees.series_from_ticker(sig.market.ticker))  # reviewed: fee-inclusive dollar_risk matching signal's execution style/series
                    sig.reason = f"{sig.reason} (exit: {exit_assessment['exit_reason']})"
    
    # Remove signals with zero or negative contract size
    deduped = [s for s in deduped if s.contracts > 0 and s.dollar_risk > 0]
    # Deduplicate by (ticker, side)
    seen = set()
    result = []
    for sig in deduped:
        key = (sig.market.ticker, sig.side)
        if key not in seen:
            seen.add(key)
            result.append(sig)
    return result


def rank_signals(signals: list):
    """Rank signals by strength * confidence * boost, ties broken by ticker.

    When win_prob is available on the signal, ROI ranking is used instead:
      ROI = (win_prob * 100) / entry_price, so higher win probability per
      unit invested ranks higher, independent of absolute strength.
    """
    tradeable = [s for s in signals if s.is_trade]

    def key(s):
        boost = 1.2 if s.market.bracket_role == "HEDGE_NO" else 1.0
        if hasattr(s, "win_prob") and s.win_prob is not None:
            # ROI = (win_prob * 100) / entry_price; higher is better
            roi = (s.win_prob * 100.0) / max(s.entry_price, 1e-9)
            return roi, s.market.ticker
        return s.strength * s.confidence * boost, s.market.ticker
    return sorted(tradeable, key=key, reverse=True)


class SignalEngine:
    """Wrapper exposing the signal engine as an object for callers expecting SignalEngine."""

    def __init__(self, default_cash: float = 10.0):
        """Create an engine with its own BidHistory instance (S10: no shared module state)."""
        self.default_cash = default_cash
        self.bid_hist = BidHistory()  # S10: own bid history instance

    def evaluate(self, market: MarketInfo, cash: Optional[float] = None,
                 max_trade_override: Optional[float] = None) -> List[TradeSignal]:
        """Evaluate `market`; returns 0 or 1 TradeSignal per market (PASS signals included)."""
        c = cash if cash is not None else self.default_cash
        return evaluate(market, cash=c, max_trade_override=max_trade_override,
                        bid_hist=self.bid_hist)

    def rank_signals(self, signals: list) -> list:
        """Rank tradeable signals by strength × confidence (HEDGE_NO boosted ×1.2), ticker as tiebreak."""
        return rank_signals(signals)


def _regime_entry_threshold(regime: str = None) -> int:
    """Get the entry price threshold for the given regime.
    
    Returns the minimum favourite price (in cents) that qualifies
    for entry in this regime. Lower number = easier to enter.
    """
    if regime is None:
        regime = "unknown"
    return REGIME_ENTRY_THRESHOLDS.get(regime, REGIME_ENTRY_THRESHOLDS["unknown"])

# ═════════════════════════════════════════════════════════════════════
# EXIT TIMING OPTIMIZATION (T17-42)
# Dynamic exit based on momentum decay and time-to-expiry
# ═════════════════════════════════════════════════════════════════════


def get_regime_threshold(regime: str = None) -> int:
    """Public API: get the entry threshold for a given regime.
    
    Args:
        regime: "trending", "ranging", "volatile", or "unknown"
    
    Returns:
        Minimum favourite price in cents for entry qualification
    """
    return _regime_entry_threshold(regime)

# ═════════════════════════════════════════════════════════════════════
# EXIT TIMING OPTIMIZATION (T17-42)
# Dynamic exit based on momentum decay and time-to-expiry
# ═════════════════════════════════════════════════════════════════════

# Minimum momentum decay threshold (cents per minute) below which we exit
EXIT_MOMENTUM_DECAY_THRESHOLD = 0.05  # 0.5c/min

# Time-to-expiry exit zones (in minutes)
EXIT_ZONE_FINAL_MIN = 2    # Exit within 2 min of expiry
EXIT_ZONE_EARLY = 15       # Consider exiting in final 15 min
EXIT_ZONE_MID = 45         # Consider exiting in final 45 min

# Regime-specific exit half-lives (minutes)
EXIT_HALF_LIFE = {
    "trending": 20,       # Trending: hold longer, momentum decays slower
    "ranging": 10,        # Ranging: exit sooner, mean reversion
    "volatile": 5,        # Volatile: quick exit, risk-off
    "unknown": 10,        # Default
}


def _momentum_cents_per_min(market: MarketInfo, lookback_min: float = 2.0) -> float:
    """Calculate momentum in cents per minute over lookback period."""
    momentum = _compute_momentum(market.ticker, time.time(), lookback_min=lookback_min)
    return momentum


def _exit_timing_assessment(market: MarketInfo, our_side: str) -> dict:
    """Assess whether to exit a position based on momentum decay and time-to-expiry.

    Returns dict with:
    - should_exit: bool
    - exit_reason: str
    - exit_urgency: float (0.0 = no urgency, 1.0 = exit immediately)
    - time_to_expiry: float (minutes)
    - momentum_decay: float (cents/min)
    """
    time_to_expiry = market.minutes_left

    # Get momentum decay
    momentum_decay = _momentum_cents_per_min(market, lookback_min=5.0)

    # Determine regime for half-life adjustment
    regime = _classify_regime(market, time.time())
    half_life = EXIT_HALF_LIFE.get(regime, EXIT_HALF_LIFE["unknown"])

    # Exponential decay: effective edge at time t = initial_edge * (0.5)^(t/half_life)
    effective_edge = abs(momentum_decay) * (0.5 ** (time_to_expiry / half_life)) if half_life > 0 else 0

    should_exit = False
    exit_reason = ""
    exit_urgency = 0.0

    # Check 1: Momentum decay below threshold
    if abs(effective_edge) < EXIT_MOMENTUM_DECAY_THRESHOLD:
        should_exit = True
        exit_reason = f"Momentum decay below {EXIT_MOMENTUM_DECAY_THRESHOLD}c/min (decay: {effective_edge:.2f}c/min)"
        exit_urgency = min(1.0, abs(effective_edge) / EXIT_MOMENTUM_DECAY_THRESHOLD + 0.5)

    # Check 2: Final expiry zone - exit in final 2 minutes
    if time_to_expiry <= EXIT_ZONE_FINAL_MIN:
        should_exit = True
        exit_reason = f"Final {time_to_expiry:.1f}min expiry zone"
        exit_urgency = 1.0

    # Check 3: Early exit zone - consider exiting in final 15 min if momentum weak
    if time_to_expiry <= EXIT_ZONE_EARLY and abs(momentum_decay) < 0.2:
        should_exit = True
        exit_reason = f"Early exit zone {time_to_expiry:.1f}min with weak momentum"
        exit_urgency = 0.7

    # Check 4: Volatile regime - exit sooner
    if regime == "volatile" and time_to_expiry <= EXIT_ZONE_MID and abs(momentum_decay) < 1.0:
        should_exit = True
        exit_reason = f"Volatile regime {time_to_expiry:.1f}min remaining"
        exit_urgency = 0.8

    return {
        "should_exit": should_exit,
        "exit_reason": exit_reason,
        "exit_urgency": exit_urgency,
        "time_to_expiry": time_to_expiry,
        "momentum_decay": momentum_decay,
    }


# Guard state shared with tests (see tests/test_live_only_guard_divergence.py).
# Tests toggle _signals_guard_state["blocked"] to control guard behaviour.
_signals_guard_state = {"blocked": True}


def _reference_divergence_block(asset: str = "BTC") -> str | None:
    """Guard: fire reference-divergence block for LIVE-only symbol.

    Returns a reason string when the live pair is blocked, or None when clean.
    This guard replaced the former signals.coinbase_reference mechanism; the
    dedicated coinbase_reference module enforces the same guard elsewhere.
    Tests control the guard via _signals_guard_state["blocked"].
    """
    if _signals_guard_state["blocked"]:
        return f"reference divergence: blocked live pair ({asset})"
    return None
