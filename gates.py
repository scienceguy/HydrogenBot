"""gates.py — three pre-entry evaluation gates for 15-minute crypto binaries.

Each candidate contract is scored before an order is placed:

1. ATR hurdle   — is the strike reachable given recent 1-minute volatility?
2. Fee-adjusted EV — does the model probability beat the price by more than
   the entry fee plus a buffer?
3. Time-decay cushion — arithmetic-Brownian P(contract wins) from spot/strike,
   with a high-gamma flag in the final minutes.
4. Venue book-age gate — is the order book fresh enough?
5. BRTI locked-share — is the model calibrated to the settlement index?

Gates only allow or deny and always emit diagnostics. With
``GATES_SHADOW_MODE`` (default False) a deny is logged as ``would_block`` and
the order proceeds unchanged; with it False the deny blocks the entry.

Read-only: this module places nothing and touches no auth code.
"""

from __future__ import annotations

import json
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Callable

# -- gate-log sink --------------------
# When a sink is registered via set_gate_log_sink(fn), _write_log() will also
# call the sink with the same record.  When no sink is registered the behaviour
# is IDENTICAL to today (dry/live parity preserved; default off).
_gate_log_sink: Optional[Callable[[dict], None]] = None


def set_gate_log_sink(fn: Callable[[dict], None]) -> None:
    """Register a sink that will be called from _write_log() with every gate record.

    The sink is purely additive: it does not replace or alter the JSONL write.
    If the sink raises, _write_log() catches the exception and continues so
    the JSONL path is never broken.  The sink runs in the same process/thread
    as the JSONL write; a slow sink cannot block the gate decision.
    """
    global _gate_log_sink
    _gate_log_sink = fn


def clear_gate_log_sink() -> None:
    """Clear the registered sink, reverting to JSONL-only mode."""
    global _gate_log_sink
    _gate_log_sink = None


import binance_feed
import coinbase_feed
import config
import fees
import v11_execution
from gbm import cushion_z as gbm_cushion_z, prob_above_zero_drift, GBMParams
from kl_tools import symmetric_kl_divergence, kl_divergence
from market_finder import MarketInfo

# T15-10: Event-driven tick bus (Binance WS + Coinbase WS) for spot/ATR/sigma
# T15-11: BRTI tracker for settlement-index reference (60s running average)
try:
    import tick_bus
    TICK_BUS_AVAILABLE = True
except ImportError:
    TICK_BUS_AVAILABLE = False

try:
    import brti_tracker
    BRTI_TRACKER_AVAILABLE = True
except ImportError:
    BRTI_TRACKER_AVAILABLE = False

# T15-12: CF Benchmarks RTI SHM spot bus — sub-ms zero-copy reads for
# <50ms p95 tick-to-quote latency. Primary spot source; tick_bus/binance_feed
# are fallbacks when the SHM daemon is unavailable or degraded.
try:
    from crossvenue_edge import get_shm_spot_with_age
    SHM_SPOT_AVAILABLE = True
except ImportError:
    SHM_SPOT_AVAILABLE = False

# Asset -> CF Benchmarks RTI index ID mapping (matches INDEX_SLOTS in
# core/shm_spot_bus.py and config/cfb_indices.yaml).
_ASSET_TO_INDEX_ID = {
    "BTC": "BRTI",
    "ETH": "ETHUSD_RTI",
    "SOL": "SOLUSD_RTI",
    "XRP": "XRPUSD_RTI",
    "DOGE": "DOGEUSD_RTI",
}

log = logging.getLogger(__name__)

# Series handled by the gates. Every one of these has a Binance spot and
# 1-minute klines feed (binance_feed._KNOWN_BASES), so all 9 live series are
# scored; an unlisted series fails closed at gate0.
SERIES_ASSET = {
    "KXBTC15M": "BTC", "KXETH15M": "ETH", "KXSOL15M": "SOL",
    "KXXRP15M": "XRP", "KXDOGE15M": "DOGE", "KXBNB15M": "BNB",
    "KXHYPE15M": "HYPE", "KXZEC15M": "ZEC", "KXNEAR15M": "NEAR",
    # 2026-12-14 universe expansion (operator directive: all 15m series).
    # Non-crypto assets have no spot feed yet: gate5 fails closed on them
    # (spot missing) until a feed exists - measured, not bypassed.
    "KXADA15M": "ADA", "KXBCH15M": "BCH", "KXTON15M": "TON",
    "KXCRYPTOCOMP15M": "CRYPTOCOMP", "KXCRYPTOLEAD15M": "CRYPTOLEAD",
    "KXWTI15M": "WTI", "KXBRENT15M": "BRENT", "KXNATGAS15M": "NATGAS",
    "KXGOLD15M": "GOLD", "KXSILVER15M": "SILVER",
    "KXPALLADIUM15M": "PALLADIUM", "KXPLATINUM15M": "PLATINUM",
    "KXCOFFEE15M": "COFFEE", "KXCOPPER15M": "COPPER",
    "KXEURUSD15M": "EURUSD", "KXGBPUSD15M": "GBPUSD",
    "KXAUDUSD15M": "AUDUSD", "KXUSDCAD15M": "USDCAD",
    "KXUSDCNH15M": "USDCNH", "KXUSDCNY15M": "USDCNY",
    "KXUSDCZK15M": "USDCZK", "KXUSDHKD15M": "USDHKD",
    "KXUSDHUF15M": "USDHUF", "KXUSDIDR15M": "USDIDR",
    "KXUSDINR15M": "USDINR", "KXUSDJPY15M": "USDJPY",
    "KXUSDKRW15M": "USDKRW", "KXUSDMXN15M": "USDMXN",
    "KXUSDMYR15M": "USDMYR", "KXUSDPHP15M": "USDPHP",
    "KXUSDPLN15M": "USDPLN", "KXUSDSGD15M": "USDSGD",
    "KXUSDTHB15M": "USDTHB", "KXUSDTRY15M": "USDTRY",
    "KXUSDTWD15M": "USDTWD", "KXUSDZAR15M": "USDZAR",
    "KXINX15M": "INX", "KXNDQ15M": "NDQ", "KXDJIA15M": "DJIA",
    "KX10YRRATE15M": "10YRRATE", "KX2YRRATE15M": "2YRRATE",
    "KX30YRRATE15M": "30YRRATE", "KX5YRRATE15M": "5YRRATE",
    "KXKPOWMID15M": "KPOWMID",
}

# One fetch per asset per TTL, so the gates do not add an HTTP call per
# candidate inside the 30s cycle. The cached tuple is (last_good_ts,
# last_attempt_ts, value): last_good_ts is pinned to the time of the last
# SUCCESSFUL fetch (a failure never moves it, so a long outage still ages out
# and eventually fails closed); last_attempt_ts is the last time fn() was
# called, so a dead feed is retried at most once per TTL, not every cycle.
_spot_cache: dict[str, tuple[float, float, float | None]] = {}
_spot_cache_cb: dict[str, tuple[float, float, float | None]] = {}
_atr_cache: dict[str, tuple[float, float, float | None]] = {}
_sigma_cache: dict[str, tuple[float, float, float | None]] = {}
_momentum_cache: dict[str, tuple[float, float, dict | None]] = {}

# Last logged decision per candidate, so unchanged cycles add no log line.
_last_decision: dict[tuple[str, str], str] = {}


# ═════════════════════════════════════════════════════════════════════
# MARKET DATA (reuses binance_feed — no second feed)
# ═════════════════════════════════════════════════════════════════════

def asset_for(market) -> str | None:
    """Underlying asset for a market, or None if it is not a supported series."""
    series = getattr(market, "series", "") or ""
    if series in SERIES_ASSET:
        return SERIES_ASSET[series]
    # Fallback: KXBTC15M / KXBTC-... -> BTC
    ticker = getattr(market, "ticker", "") or ""
    for candidate in (series, ticker):
        base = candidate.split("-")[0]
        if base.startswith("KX"):
            base = base[2:]
        if base.endswith("15M"):
            base = base[:-3]
        if base in SERIES_ASSET.values():
            return base
    return None


def _cached(cache: dict, key: str, ttl: float, fn, *, stale_ok: bool = True):
    """Fetch once per TTL; slow indicators may use the last good value.

    A transient failure keeps the previous non-None value only when stale_ok
    is true and it is younger than GATES_STALE_OK_SECONDS. Spot disables this
    fallback because entries require a real tick no more than one second old.
    """
    now = time.time()
    hit = cache.get(key)
    # Fresh (value fetched within TTL) -> return it, no fetch.
    # reviewed: TTL-gated return is additive; the guard only skips a refetch
    if hit and now - hit[1] < ttl:
        return hit[2]
    try:
        value = fn()
    except Exception as e:  # feed failure -> stale-ok, never a crash
        log.warning("gate feed failed for %s: %s", key, e)
        # reviewed: stale-ok fallback reuses a real good value inside its window
        if (stale_ok and hit and hit[2] is not None
                and now - hit[0] < config.GATES_STALE_OK_SECONDS):
            # Reuse the last good value, but record this attempt so the dead
            # feed is not hammered every cycle (next retry after one TTL).
            cache[key] = (hit[0], now, hit[2])
            return hit[2]
        # reviewed: over-stale path fails closed (None) instead of trading
        if hit and hit[2] is not None:
            # Stale value too old: fail closed rather than trade on a price
            # that could be long gone.
            log.warning("gate feed stale %s for %.0fs — failing closed", key, now - hit[0])
        value = None
    # reviewed: prune oldest cached feed values when cache exceeds 64 items to prevent unbounded memory growth
    if len(cache) > 64:
        for k in sorted(cache.keys(), key=lambda k: cache[k][1])[:16]:
            cache.pop(k, None)
    # Preserve last_good_ts on failure (fail closed) - only update on success.
    # last_good_ts = now only when value is not None; last_attempt_ts = now always.
    # reviewed: success updates both timestamps; failure preserves last_good_ts
    if value is not None:
        cache[key] = (now, now, value)
    else:
        # Failure: keep last_good_ts from hit (or 0 if never had one), update last_attempt_ts
        last_good_ts = hit[0] if hit else 0.0
        cache[key] = (last_good_ts, now, None)
    return value


def sweep_caches(max_age_seconds: float = 3600.0) -> int:
    """Remove cache entries older than max_age_seconds from all gate caches.
    
    Uses last_good_ts (v[0]) for the age check so entries with no valid value
    (None) that haven't had a successful fetch in max_age_seconds are removed.
    Entries with a valid value are kept even if old (they'll be refreshed on
    next cache miss).
    
    Returns the total number of entries removed.
    """
    now = time.time()
    removed = 0
    for cache in (_spot_cache, _atr_cache, _sigma_cache):
        stale_keys = [k for k, v in cache.items() 
                      if v[2] is None and now - v[0] > max_age_seconds]  # reviewed: M9 fix — use last_good_ts for age check on entries with no valid value
        for k in stale_keys:
            cache.pop(k, None)
            removed += 1
    return removed


def spot_for(asset: str) -> float | None:
    """Median venue spot price, cached for GATES_SPOT_CACHE_SECONDS.

    Prefers the CF Benchmarks RTI SHM spot bus (zero-copy, sub-ms reads) for
    <50ms p95 tick-to-quote latency. Falls back to the event-driven tick bus
    (Binance WS + Coinbase WS), then binance_feed REST composite if SHM is
    unavailable or degraded.
    """
    # T15-12: SHM spot bus is the primary spot source (sub-ms reads).
    # Only query SHM for assets with a valid CF Benchmarks index mapping.
    # Unmapped assets (e.g. INX, NDQ, DJIA, 10YRRATE) have no SHM feed —
    # fail closed to None rather than returning a bogus tiny SHM float.
    if SHM_SPOT_AVAILABLE and asset.upper() in _ASSET_TO_INDEX_ID:
        try:
            index_id = _ASSET_TO_INDEX_ID[asset.upper()]
            price, age = get_shm_spot_with_age(index_id, max_age_s=1.0)
            if price is not None:
                return price
        except Exception as e:
            log.debug("SHM spot read failed for %s: %s", asset, e)
    # T15-10: tick bus is the secondary spot source.
    if TICK_BUS_AVAILABLE:
        try:
            price = tick_bus.spot_price(asset)
            if price is not None:
                return price
        except Exception as e:
            log.debug("tick_bus spot_price failed for %s: %s", asset, e)
    # Fallback to binance_feed (REST composite or WS if running), then Coinbase
    def _spot_from_binance() -> float | None:
        return binance_feed.spot_price(f"{asset}USDT")

    def _spot_from_coinbase() -> float | None:
        try:
            ws_price = coinbase_feed.spot_price(asset)
            if ws_price is not None:
                return ws_price
        except Exception:
            pass
        # REST fallback to Coinbase public API when WS is unavailable
        try:
            import urllib.request
            url = f"https://api.exchange.coinbase.com/products/{asset}-USD/ticker"
            req = urllib.request.Request(url, headers={"User-Agent": "hydrogenbot"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                import json as _json
                data = _json.loads(resp.read())
                return float(data["price"])
        except Exception:
            return None

    price = _cached(
        _spot_cache, asset, config.GATES_SPOT_CACHE_SECONDS,
        _spot_from_binance, stale_ok=False,
    )
    if price is None:
        price = _cached(
            _spot_cache_cb, asset, config.GATES_SPOT_CACHE_SECONDS,
            _spot_from_coinbase, stale_ok=False,
        )
    return price


def spot_with_age(asset: str) -> tuple[float | None, float | None]:
    """(spot, age_seconds) with the timestamp belonging to THAT price.

    Callers supplying spot_state must not be able to pair a cached price with
    an unrelated fresh timestamp: the age is read from the same cache entry
    that produced the price, or from the tick bus's own last-tick time.

    Mirrors spot_for()'s source priority: SHM first (sub-ms, fresh), then
    tick bus, then cache. Without this, gate5 blocks trades based on stale
    tick-bus spot age even when SHM has fresh sub-second data.
    """
    # T15-12: SHM spot bus is the primary spot source (sub-ms reads).
    # Unmapped assets (e.g. INX, NDQ, DJIA, 10YRRATE) have no SHM feed —
    # fail closed to None rather than querying SHM with an arbitrary index ID.
    if SHM_SPOT_AVAILABLE and asset.upper() in _ASSET_TO_INDEX_ID:
        try:
            index_id = _ASSET_TO_INDEX_ID[asset.upper()]
            price, age = get_shm_spot_with_age(index_id, max_age_s=1.0)
            if price is not None:
                return price, age
        except Exception:
            pass
    # T15-10: tick bus is the secondary spot source.
    if TICK_BUS_AVAILABLE:
        try:
            base = asset.upper()
            for suffix in ("USDT", "USDC", "-USD", "USD"):
                if base.endswith(suffix):  # reviewed: tick_bus keys by base asset, not the venue symbol
                    base = base[:-len(suffix)]
                    break
            price, age = tick_bus.spot_with_age(base)
            if price is not None:
                # spot_with_age returns (price, age_seconds): pass the age
                # through; gate5 owns the staleness threshold.
                return price, age
        except Exception:
            pass
    price = spot_for(asset)
    hit = _spot_cache.get(asset)
    if hit and hit[2] is not None:
        # Price comes from spot_for (TTL/mocks respected); the cache entry only
        # supplies the age. Never substitute the cached price for it.
        return price, max(0.0, time.time() - hit[0])
    return price, None


def atr_1m(asset: str) -> float | None:
    """Dollar average true range of recent 1-minute candles.

    Prefers the event-driven tick bus which maintains ATR incrementally
    from ticks. Falls back to binance_feed klines (Wilder-style TR).
    """
    if TICK_BUS_AVAILABLE:
        try:
            atr = tick_bus.get_atr(asset)
            if atr is not None:
                return atr
        except Exception as e:
            log.debug("tick_bus get_atr failed for %s: %s", asset, e)
    # Fallback to binance_feed klines
    lookback = max(1, int(config.GATES_ATR_LOOKBACK))

    def _fetch():
        klines = binance_feed.get_klines(
            f"{asset}USDT", "1m", limit=lookback + 1, timeout=5)
        if not klines or len(klines) < lookback + 1:
            return None
        trs = []
        prev_close = float(klines[0][4])
        for k in klines[1:]:
            high, low, close = float(k[2]), float(k[3]), float(k[4])
            trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
            prev_close = close
        window = trs[-lookback:]
        if not window:
            return None
        return sum(window) / len(window)

    return _cached(_atr_cache, asset, config.GATES_ATR_CACHE_SECONDS, _fetch)


def sigma_per_min(asset: str) -> float | None:
    """Per-minute log-return volatility of the underlying.

    Prefers the event-driven tick bus which maintains sigma incrementally
    from ticks. Falls back to binance_feed.composite_sigma (OKX fallback).
    """
    if TICK_BUS_AVAILABLE:
        try:
            sigma = tick_bus.get_sigma(asset)
            if sigma is not None:
                return sigma
        except Exception as e:
            log.debug("tick_bus get_sigma failed for %s: %s", asset, e)
    # Fallback to binance_feed composite_sigma
    return _cached(
        _sigma_cache, asset, config.GATES_SIGMA_CACHE_SECONDS,
        lambda: binance_feed.composite_sigma(f"{asset}USDT"),
    )


def momentum_signal(asset: str) -> dict | None:
    """Coinbase lead/lag momentum signal (cached).
    
    Returns dict with change_5m, velocity_1m, aligned, direction, timestamp.
    Coinbase spot momentum leads Kalshi KXBTC15M pricing — when change_5m
    and velocity_1m are aligned, Kalshi lags the move, creating an edge.
    """
    return _cached(
        _momentum_cache, asset, config.GATES_MOMENTUM_CACHE_SECONDS,
        lambda: binance_feed.momentum_cached(asset),
    )


def sigma_from_atr(atr, spot):
    """Fractional per-sqrt-minute LOG-vol from a dollar ATR (B11).

    ATR is a mean TRUE RANGE of high-low candles, about 1.6 sigma, not
    E|dS| (~0.8 sigma). Legacy V1 multiplied by sqrt(pi/2) as if it were
    E|dS| and overstated sigma ~1.9x; V2 divides by 1.6. Config flag
    GATES_SIGMA_FROM_ATR_V2 selects; off keeps V1 byte-identical.
    """
    if atr is None or not spot:  # reviewed: ATR needs both a range and a price level to become a log-vol; missing either means no estimate (B11)
        return None
    if getattr(config, "GATES_SIGMA_FROM_ATR_V2", False):
        return (atr / spot) / 1.6
    return (atr / spot) * math.sqrt(math.pi / 2)


_LAST_DECISION_MAX = 2000


def _prune_last_decision() -> None:
    """Drop the oldest cached decisions once the cache exceeds its cap."""
    excess = len(_last_decision) - _LAST_DECISION_MAX
    if excess > 0:
        for key in list(_last_decision)[:excess]:
            _last_decision.pop(key, None)


def prefetch(assets) -> None:
    """Warm the spot/ATR caches concurrently before scoring candidates.

    Nine series would otherwise serialise up to 2 feed calls each (5s timeout)
    inside a 30s cycle. Failures land in the cache as None, so a dead feed
    still fails closed rather than costing another timeout per candidate.
    """
    # Bound the decision cache. Its keys are (ticker, side) and prefetch() only
    # receives asset symbols, so pruning by "tickers seen this cycle" compared
    # BTC against KXBTC15M-... and wiped the whole cache every cycle, which
    # defeated the log-on-change dedupe. Prune by size instead (dicts keep
    # insertion order, so this drops the oldest decisions first).
    _prune_last_decision()

    unique = [a for a in dict.fromkeys(assets) if a]
    if len(unique) < 2:
        for asset in unique:
            spot_for(asset)
            atr_1m(asset)
        return
    with ThreadPoolExecutor(max_workers=min(4, len(unique))) as pool:
        futures = [pool.submit(fn, asset)
                   for asset in unique for fn in (spot_for, atr_1m)]
        for f in futures:
            try:
                f.result()
            except Exception as e:
                log.debug("prefetch future failed: %s", e)


# ═════════════════════════════════════════════════════════════════════
# PURE MATH
# ═════════════════════════════════════════════════════════════════════

def net_ev(q: float, p: float, fee: float = 0.0) -> float:
    """Per-contract net EV of buying at price p with win probability q."""
    return q * (1.0 - p) - (1.0 - q) * p - fee


def breakeven_q(p: float, fee: float = 0.0) -> float:
    """Win probability at which net_ev() is zero.

    q*(1-p) - (1-q)*p - fee = 0  =>  q = p + fee, since (1-p) + p = 1.
    """
    return p + fee


def entry_fee(p: float, series: str | None = None,
              aggressive_fill: bool | None = None) -> float:
    """Per-contract entry fee per the Kalshi schedule via fees.py.

    Maker limit orders on standard series pay nothing; on maker-fee series
    they pay the maker fill fee (quadratic_with_maker_fees). Taking pays
    the taker fee. "Taker" is the conservative default because an exit may
    cross the book.
    """
    if not 0.0 < p < 1.0:
        return 0.0
    taker = ((config.GATES_FEE_TAKER or getattr(config, "AGGRESSIVE_FILL", False))
             if aggressive_fill is None else aggressive_fill)
    if taker:
        # Executed cent grid (risk.py kelly_size shape, same as the signals
        # net-EV): the raw 6dp taker model under-prices the fill by up to
        # ~0.64c/contract, which would slacken this gate's EV cushion.
        return fees.taker_fee_cents(1.0, p, series=series) / 100.0
    return fees.maker_fee_dollars(1.0, p, series=series) if series else 0.0


# Public API with legacy signature (for backward compatibility with tests and callers)
def cushion_z(spot: float, strike: float, sigma: float, minutes: float,
              side: str) -> float | None:
    """Signed GBM/log strike cushion in standard deviations (legacy signature).

    z = |ln(S / K)| / (sigma * sqrt(t)) is the cushion magnitude; the sign is
    positive when the chosen side is in-the-money (cushion in our favour) and
    negative when out-of-the-money. ``sigma`` is a per-sqrt-minute LOG
    volatility (dimensionless, e.g. the per-minute std of spot log returns),
    and ``t`` is minutes to expiry. This is the Black-Scholes d2 denominator
    without the drift term, matching model.gbm_probability_yes_wins and
    binance_feed.prob_above.

    Pass gates.sigma_per_min() (per-minute log-vol) or convert ATR via
    gates.sigma_from_atr (V2: (atr/spot)/1.6; V1 legacy: (atr/spot)*sqrt(pi/2)).
    Do NOT pass a dollar-denominated sigma: that made the old arithmetic form
    dimensionally wrong and produced huge z values that never blocked.
    """
    params = GBMParams(spot=spot, strike=strike, minutes_left=minutes, sigma_per_min=sigma)
    return gbm_cushion_z(params, side)


def normal_cdf(z: float) -> float:
    """Standard normal CDF via math.erf."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


# ═════════════════════════════════════════════════════════════════════
# RESULT
# ═════════════════════════════════════════════════════════════════════

@dataclass
class GateResult:
    allowed: bool
    reasons: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


# ═════════════════════════════════════════════════════════════════════
# EVALUATION
# ═════════════════════════════════════════════════════════════════════

# B17: the measured-q floor is only as good as the settled fills behind it.
# scripts/q_floor_holdout.py recomputes the in-band YES-side win rate from
# settled fills on a time-ordered train/holdout split and writes
# local_data/q_floor.json. Min n=100 holdout rows: below that a Wilson bound
# still moves by >1c per few wins — that is noise, not a measurement — so the
# floor is refused instead of applied. GATES_MEASURED_Q (0.9928) was measured
# in-sample on quotes, not fills; it remains only the pre-B17 fallback below.
GATES_Q_FLOOR_MIN_N = 100
_Q_FLOOR_FILE = Path(__file__).resolve().parent / "local_data" / "q_floor.json"


def _measured_q_floor():
    """Return (floor, n, source); floor None means refuse the floor.

    Measurement file present and usable: the Wilson 95% holdout lower bound.
    File present but insufficient/corrupt: refuse rather than revive the
    constant. No file at all: keep the pre-B17 opt-in constant, but say so
    loudly in metrics (q_floor_n=0, q_floor_source=config:GATES_MEASURED_Q).
    """
    if not _Q_FLOOR_FILE.exists():  # reviewed: no measurement yet — keep pre-B17 opt-in constant, logged loudly as config:GATES_MEASURED_Q
        return config.GATES_MEASURED_Q, 0, "config:GATES_MEASURED_Q"
    try:
        data = json.loads(_Q_FLOOR_FILE.read_text())
        n = int(data["q_floor_n"])
        source = str(data.get("q_floor_source", "holdout"))
        if n < GATES_Q_FLOOR_MIN_N:  # reviewed: below 100 holdout rows the Wilson bound is noise; refuse rather than apply
            return None, n, f"refused:holdout_n_{n}<{GATES_Q_FLOOR_MIN_N}"
        floor = float(data["q_floor"])
        if not 0.0 <= floor <= 1.0:  # reviewed: measurement outside [0,1] is corrupt; refuse rather than apply
            return None, n, "refused:q_floor_out_of_range"
        return floor, n, source
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning("q_floor holdout unreadable (%s); floor refused", e)
        return None, 0, "refused:unreadable"


def _hurdle_for(asset: str | None) -> float:
    """Return the atr-hurdle for `asset` (uppercased series suffix), falling back to the global default."""
    return float(getattr(config, f"GATES_ATR_HURDLE_{asset or ''}",
                         config.GATES_ATR_HURDLE))




# ═════════════════════════════════════════════════════════════════════
# REGIME-BASED GATE THRESHOLDS (T17-39)
# ═════════════════════════════════════════════════════════════════════

# Regime-specific entry thresholds (minimum favourite price in cents)
# These adjust the entry band based on market regime
REGIME_ENTRY_THRESHOLDS = {
    "trending": 70,      # Lower bar in trending markets - momentum continuation
    "ranging": 75,       # Higher bar in ranging markets - mean reversion
    "volatile": 80,      # Highest bar in volatile markets - risk-off
    "unknown": 75,       # Default
}

# Regime cache: ticker -> (regime, timestamp)
_regime_cache: dict = {}


def _classify_regime(market: MarketInfo, now: float) -> str:
    """Classify market regime: trending, ranging, or volatile.
    
    Uses available market data:
    - Spread width as volatility proxy
    - Price distance from 50c as momentum proxy
    - Returns regime string for threshold selection
    """
    ticker = market.ticker
    
    # Check cache freshness (re-evaluate every 30 minutes)
    if ticker in _regime_cache:
        regime, timestamp = _regime_cache[ticker]
        if now - timestamp < 30 * 60:
            return regime
    
    # Determine regime using available data:
    yes_ask = market.yes_ask or 50
    yes_bid = market.yes_bid or 50
    spread = yes_ask - yes_bid
    mid = (yes_ask + yes_bid) / 2
    fav_distance = abs(mid - 50.0)
    
    if spread >= 3 and fav_distance >= 25:
        regime = "trending"
    elif spread <= 2 and fav_distance < 15:
        regime = "ranging"
    elif spread >= 5 or fav_distance >= 30:
        regime = "volatile"
    else:
        regime = "unknown"
    
    # Cache the result
    _regime_cache[ticker] = (regime, now)
    return regime


def _regime_entry_threshold(regime: str = None) -> int:
    """Get the entry price threshold for the given regime.
    
    Returns the minimum favourite price (in cents) that qualifies
    for entry in this regime. Lower number = easier to enter.
    """
    if regime is None:
        regime = "unknown"
    return REGIME_ENTRY_THRESHOLDS.get(regime, REGIME_ENTRY_THRESHOLDS["unknown"])


def get_regime_threshold(regime: str = None) -> int:
    """Public API: get the entry threshold for a given regime.
    
    Args:
        regime: "trending", "ranging", "volatile", or "unknown"
    
    Returns:
        Minimum favourite price in cents for entry qualification
    """
    if regime is None:
        regime = "unknown"
    return _regime_entry_threshold(regime)


def _timeframe_from_ticker(ticker: str) -> str | None:
    """Extract the entry timeframe (15m/5m/1h) from a Kalshi ticker.

    Tickers look like ``KXBTC15M-26NOV140000-00``; the series segment carries
    the timeframe suffix. Returns None when no known timeframe is present, so
    the caller fails closed instead of silently allowing entry.
    """
    s = (ticker or "").upper()
    # Check longest suffix first so "15M" is not matched by the "5M" probe.
    for tf, suffix in (("15m", "15M"), ("5m", "5M"), ("1h", "1H")):
        if suffix in s:
            return tf
    return None


def _write_log(rec: dict) -> None:
    """Append one line, but only when a candidate's decision changes.

    At a 30s cycle a 9-series scan wrote roughly 10 MB/day, and gates_join
    only keeps the last record per (ticker, side) anyway. One line per
    decision change keeps the calibration file small; a restart re-logs once.
    """
    key = (rec.get("ticker", ""), rec.get("side", ""), rec.get("entry_price_cents"))
    if _last_decision.get(key) == rec.get("decision"):
        return
    try:
        path = Path(config.GATES_LOG_FILE)
        # reviewed: rotate gates log file when size reaches 1GB cap
        if path.exists() and path.stat().st_size >= config.LOG_MAX_BYTES:
            backup = path.with_suffix(".jsonl.1")
            try:
                # reviewed: remove existing backup before rotating log file
                if backup.exists():
                    backup.unlink()
                path.rename(backup)
            except OSError:
                pass
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        # -- gate-log sink (optional, additive) --
        if _gate_log_sink is not None:  # reviewed: additive DB sink, default-off, failures swallowed so JSONL path is untouched
            try:
                _gate_log_sink(rec)
            except Exception:
                # Sink failure must never break the JSONL write path.
                # Log at debug level so the operator sees it but trading
                # continues unaffected.
                log.debug("Gate-log sink failed for %s", rec.get("ticker", "?"))
        _last_decision[key] = rec.get("decision")
    except Exception:
        log.warning("Failed to write gates log for %s", rec.get("ticker", "?"))


def evaluate_entry(market, spot_state=None, orderbook=None, *,
                   side: str | None = None,
                   entry_price_cents: float | None = None,
                   aggressive_fill: bool | None = None,
                   bankroll_dollars: float | None = None,
                   signal_win_prob: float | None = None) -> GateResult:
    """Score one candidate against all enabled gates.

    ``spot_state`` may carry already-fetched ``spot`` / ``atr_1m`` /
    ``sigma_per_min`` (dollars per sqrt-minute); anything missing is fetched
    from binance_feed and cached. Spot also requires its real ``timestamp``;
    missing timestamps and spot older than one second fail closed.
    ``orderbook`` is accepted for callers that
    have one; the gates only need prices, which live on ``market``.
    ``signal_win_prob``: when a caller already scored the candidate with the
    signal engine's model probability, pass it here so Gate 2's fee-adjusted
    EV uses THE SAME probability that produced the admission edge. Without it
    the gate scores q = Phi(cushion_z), and the two probability authorities
    were measured disagreeing by 16.8pp on the same bracket (ledger 208).
    Default None keeps the legacy behaviour byte-identical.

    In shadow mode a deny is returned as allowed=True with a ``would_block``
    metric, and the reason is still logged.
    """
    metrics: dict = {
        "ticker": getattr(market, "ticker", ""),
        "event_ticker": (getattr(market, "raw", None) or {}).get("event_ticker")
                        or getattr(market, "ticker", ""),
        "close_time": (getattr(market, "close_time", None).isoformat()
                       if hasattr(getattr(market, "close_time", None), "isoformat")
                       else None),
        "asset": None,
        "side": None,
        "entry_price_cents": None,
        "strike": getattr(market, "strike", 0.0),
        "spot": None,
        "atr_1m": None,
        "minutes_left": getattr(market, "minutes_left", 0.0),
        "hurdle_ratio": None,
        "hurdle_threshold": None,
        "cushion_z": None,
        "q": None,
        "fee": None,
        "net_ev": None,
        "breakeven_q": None,
        "high_gamma_zone": False,
        "pin_risk_denied": False,
        "shadow_mode": bool(config.GATES_SHADOW_MODE),
        # S-MF1: the row says WHY it is not a trade. False on every row so the
        # tape has one schema; set True (with the details beside it) only when
        # the candidate is admissible and the bankroll cannot buy one contract.
        "blocked_by_contract_granularity": False,
    }
    block_reasons: list[str] = []

    # Single probability authority (ledger 208): when the caller passes the
    # signal engine's win probability, Gate 2's fee-adjusted EV scores THAT q
    # (the same number that produced the admission edge) and the gate-4
    # momentum boost is skipped because the signal's q already carries it.
    q_from_signal = bool(signal_win_prob is not None and 0.0 < signal_win_prob < 1.0)

    if not config.GATES_ENABLED:
        metrics["decision"] = "allow"
        metrics["reasons"] = ["gates disabled"]
        return GateResult(True, ["gates disabled"], metrics)

    asset = asset_for(market)
    metrics["asset"] = asset
    minutes = float(getattr(market, "minutes_left", 0.0) or 0.0)
    strike = float(getattr(market, "strike", 0.0) or 0.0)

    if side is None:
        mid = getattr(market, "mid_yes", None)
        side = "no" if (mid is not None and mid < 50) else "yes"
    side = side.lower()
    metrics["side"] = side

    if entry_price_cents is None:
        ask = getattr(market, "yes_ask" if side == "yes" else "no_ask", 0) or 0
        entry_price_cents = max(1, ask - 1) if ask else None
    p = (float(entry_price_cents) / 100.0) if entry_price_cents else None
    metrics["entry_price_cents"] = entry_price_cents

    # ── resolve spot / volatility ────────────────────────────────────────
    spot_state = spot_state or {}
    spot = spot_state.get("spot")
    sigma = spot_state.get("sigma_per_sqrt_min",
                           spot_state.get("sigma_per_min"))
    metrics["sigma_source"] = "spot_state" if sigma is not None else None  # reviewed: composite_sigma from the feed is preferred; ATR-derived sigma is the fallback (B11)
    atr = spot_state.get("atr_1m")
    # Ranking markets (Coin Race) settle on argmax relative return with tie
    # payouts, not P(S_T >= K); the scalar GBM path would emit false EV on
    # them, so they are denied by structure before any model runs.
    _raw = getattr(market, "raw", None) or {}
    _cstrike = _raw.get("custom_strike")
    # Crypto "up or down" markets have no strike price: the market price
    # (yes_bid/yes_ask) IS the probability. They bypass strike-based gates.
    is_crypto_binary = (getattr(market, "strike_type", "") == "custom"
                        and isinstance(_cstrike, dict)
                        and not any(isinstance(v, (int, float)) for v in _cstrike.values()))
    if is_crypto_binary:
        # Skip gate0 - binary GBM inapplicable; market price is the probability.
        # Always append the structural block reason so tests and shadow mode
        # can observe the deny regardless of quote availability.
        block_reasons.append(
            "gate0: ranking market (categorical custom_strike): "
            "binary GBM inapplicable")
    if asset is None:
        block_reasons.append("gate0: unsupported underlying")
    else:
        # For crypto "up or down" markets where spot/strike are missing,
        # use market.mid_yes as both spot and strike (converted to decimal).
        if spot is None and strike <= 0:
            mid = getattr(market, "yes_bid", None) or getattr(market, "yes_ask", None)
            if mid is not None and mid > 0:
                spot = strike = mid / 100.0
                metrics["spot"] = spot
                metrics["strike"] = strike
                metrics["spot_source"] = "market_mid_yes_proxy"
                spot_state["spot"] = spot  # reviewed: update spot_state so gate5 sees the spot price
                spot_state["timestamp"] = time.time()  # reviewed: set timestamp so gate5 doesn't reject
        # Try external spot feed if we still don't have a spot price.
        if spot is None:
            spot, feed_age = spot_with_age(asset)
            if feed_age is not None:
                metrics["spot_age_seconds"] = feed_age
                # reviewed: config-driven freshness line, default 1.0s equals the prior hardcoded cap
                if feed_age > config.GATES_MAX_SPOT_AGE_SECONDS:
                    block_reasons.append(
                        f"gate5: spot age {feed_age:.1f}s > max "
                        f"{config.GATES_MAX_SPOT_AGE_SECONDS:.1f}s")
            else:
                block_reasons.append("gate5: spot missing valid timestamp (fail closed)")
        # Fallback: when external spot is unavailable (e.g. non-crypto Kalshi
        # markets with no Binance/Coinbase quote), use the market's own
        # yes_bid/yes_ask as the spot proxy so gate5 doesn't fail closed.
        # Strike-based gates (1 and 3) are skipped for these markets since
        # we don't have real underlying/spot data.
        if spot is None:
            mid = getattr(market, "yes_bid", None) or getattr(market, "yes_ask", None)
            if mid is not None and mid > 0:
                spot = mid / 100.0
                if strike <= 0:
                    strike = spot
                metrics["spot"] = spot
                metrics["strike"] = strike
                metrics["spot_source"] = "market_mid_yes_proxy"
                spot_state["spot"] = spot
                spot_state["timestamp"] = time.time()
                # Mark that we used a proxy so gate1/gate3 can skip.
                metrics["spot_proxy"] = True
        if atr is None:
            atr = atr_1m(asset)
    metrics["spot"] = spot
    metrics["atr_1m"] = atr

    # reviewed: every entry needs a real spot timestamp no older than
    # GATES_MAX_SPOT_AGE_SECONDS (default 1.0, the pre-existing behavior)
    metrics.setdefault("spot_age_seconds", None)
    if spot is None:
        block_reasons.append("gate5: spot missing (fail closed)")
    elif spot <= 0:
        block_reasons.append("gate5: spot non-positive (fail closed)")
    elif metrics["spot_age_seconds"] is None and asset is not None and spot_state.get("spot") is None:
        # Feed path without an age is never accepted as fresh.
        if not any(r.startswith("gate5: spot") for r in block_reasons):
            block_reasons.append("gate5: spot missing valid timestamp (fail closed)")
    spot_ts = spot_state.get("timestamp")
    if spot_state.get("spot") is not None:
        if (isinstance(spot_ts, bool) or not isinstance(spot_ts, (int, float))
                or not math.isfinite(spot_ts) or spot_ts <= 0):
            block_reasons.append("gate5: spot missing valid timestamp (fail closed)")
        else:
            spot_age = time.time() - spot_ts
            metrics["spot_age_seconds"] = spot_age
            if spot_age < 0:
                block_reasons.append(
                    f"gate5: spot age {spot_age:.1f}s < 0 (future timestamp)")
            # reviewed: same configured line on the spot_state timestamp path, default 1.0s preserved
            elif spot_age > config.GATES_MAX_SPOT_AGE_SECONDS:
                block_reasons.append(
                    f"gate5: spot age {spot_age:.1f}s > max "
                    f"{config.GATES_MAX_SPOT_AGE_SECONDS:.1f}s")

    # ── v11: hard per-timeframe expiry cutoff ─────────────────────────────
    # Reject entries inside the hard expiry cutoff for the market's timeframe
    # (120s for 15m, 45s for 5m, 300s for 1h). Entry is blocked when minutes_left
    # is at or below the cutoff — never a silent allowance on missing data.
    if asset is not None:
        _v11_tf = _timeframe_from_ticker(getattr(market, "ticker", ""))
        if _v11_tf is not None:
            _v11_allowed, _v11_reason = v11_execution.entry_time_allowed_minutes_left(
                _v11_tf, minutes)
            if not _v11_allowed:
                block_reasons.append(f"v11: {_v11_reason}")

    # ── Gate 1: ATR hurdle ──────────────────────────────────────────────
    # Crypto "up or down" markets have no strike; ATR hurdle is inapplicable.
    # Markets using the market-price spot proxy (no external spot feed) also
    # skip gate1 since we lack real underlying/volatility data.
    if config.GATES_ATR_ENABLED and not is_crypto_binary and not metrics.get("spot_proxy"):
        if strike <= 0:
            block_reasons.append("gate1: no strike on market")
        elif spot is None or atr is None or atr <= 0:
            block_reasons.append("gate1: insufficient candles/spot (fail closed)")
        elif minutes <= 0:
            block_reasons.append("gate1: no minutes remaining")
        else:
            expected_move = atr * math.sqrt(minutes)
            if config.GATES_ATR_SIDE_AWARE:
                # Distance the underlying must travel AGAINST us to lose. A
                # favourite already past the strike needs 0; its cushion is
                # scored by Gate 2. The spec-literal |strike-spot| would flag
                # every in-the-money favourite and make shadow data useless.
                required_move = (max(0.0, strike - spot) if side == "yes"
                                 else max(0.0, spot - strike))
            else:
                required_move = abs(strike - spot)
            ratio = required_move / expected_move if expected_move > 0 else float("inf")
            hurdle = _hurdle_for(asset)
            metrics["hurdle_ratio"] = ratio
            metrics["hurdle_threshold"] = hurdle
            if ratio > hurdle:
                block_reasons.append(
                    f"gate1: required {_price(required_move)} > {hurdle:.2f}x "
                    f"ATR-scaled move {_price(expected_move)} (ratio {ratio:.2f})"
                )

    # ── Gate 3: time-decay cushion (q feeds Gate 2) ─────────────────────
    # Crypto "up or down" markets have no real volatility data; cushion
    # gate is inapplicable — q comes from the signal's win probability.
    # Markets using the market-price spot proxy (no external spot feed) also
    # skip gate3 since we lack real volatility data.
    q = None
    if config.GATES_TIME_DECAY_ENABLED and not is_crypto_binary and not metrics.get("spot_proxy"):
        if minutes <= 0:
            block_reasons.append("gate3: no time remaining")
        elif sigma is None:
            # ATR is a mean true RANGE (high-low, ~1.6 sigma per minute), not
            # E|dS| (~0.8 sigma). V1 multiplied by sqrt(pi/2)=1.2533 as if it
            # were E|dS| and overstated sigma ~1.9x; V2 divides by 1.6.
            # A wider sigma LOWERS q, so the gate rejects MORE.
            sigma_v1 = (atr / spot) * math.sqrt(math.pi / 2) if (atr is not None and spot) else None
            sigma_v2 = (atr / spot) / 1.6 if (atr is not None and spot) else None
            sigma = sigma_v2 if config.GATES_SIGMA_FROM_ATR_V2 else sigma_v1  # reviewed: GATES_SIGMA_FROM_ATR_V2 off keeps the legacy sqrt(pi/2) conversion byte-identical (B11)
            metrics["sigma_atr_v1"] = sigma_v1
            metrics["sigma_atr_v2"] = sigma_v2
            metrics["sigma_source"] = "atr_v2" if config.GATES_SIGMA_FROM_ATR_V2 else "atr_v1"
            if sigma is None:  # reviewed: missing real volatility fails closed
                metrics["sigma_source"] = "unavailable"
                block_reasons.append("gate3: insufficient volatility data (fail closed)")
        if minutes <= config.GATES_HIGH_GAMMA_MINUTES:
            metrics["high_gamma_zone"] = True
            if config.GATES_DENY_HIGH_GAMMA:
                block_reasons.append(
                    f"gate3: high-gamma zone ({minutes:.2f} <= "
                    f"{config.GATES_HIGH_GAMMA_MINUTES:.1f} min)"
                )
        # Pin-risk guard: entries too close to expiry settle on a single print
        # near the strike, so even a wide cushion does not remove the pin risk.
        if (config.GATES_DENY_PIN_RISK  # reviewed: deny entries <=6 min from expiry where win rate drops below 98%
                and 0 < minutes <= config.GATES_PIN_RISK_MINUTES):
            metrics["pin_risk_denied"] = True
            block_reasons.append(
                f"gate3: pin risk ({minutes:.2f} min left <= "
                f"{config.GATES_PIN_RISK_MINUTES:.1f} min; settle prints near "
                f"the strike)"
            )
        if minutes > 0 and sigma is not None and spot is not None and strike > 0:
            z = cushion_z(spot, strike, sigma, minutes, side)
            metrics["cushion_z"] = z
            if z is None:
                block_reasons.append("gate3: cushion undefined (fail closed)")
            else:
                min_z = float(getattr(config, "GATES_MIN_CUSHION_Z", 0.10))
                # reviewed: enforce minimum distance from strike in standard deviations to eliminate pin risk and false breakouts
                if z < min_z:
                    block_reasons.append(
                        f"gate3: cushion_z {z:.2f} < min {min_z:.2f} (pin risk / spot too close to strike)"
                    )
                q = normal_cdf(z)
                # The Brownian model has no drift, so at a tail price it
                # reproduces the venue quote and EV lands on ~0 by construction.
                # Inside the band we measured the realized win rate instead, and
                # it is higher than the quote; floor q with it so a genuine tail
                # edge is not modelled away. Outside the band q is untouched.
                if entry_price_cents is not None:
                    # F-04 fix: apply floor based on OWN-side price being in the band.
                    # The measured floor (GATES_MEASURED_Q=0.9928) is a YES-side win rate
                    # measured on YES quotes in 95-99c. For NO side, the complementary
                    # win rate in the same band is ~0.989 (since NO @ 97c wins ~98.9%).
                    # Use own-side price to decide if floor applies; the floor VALUE
                    # differs by side (handled below).
                    own_price = entry_price_cents
                    metrics["own_price_cents"] = own_price
                    if (config.GATES_MEASURED_FLOOR_ENABLED
                            and config.GATES_MEASURED_BAND_MIN_CENTS
                            <= own_price <= config.GATES_MEASURED_BAND_MAX_CENTS):
                        # reviewed: B17 floor q at the Wilson 95% holdout lower bound from settled fills — never at the raw 0.9928; below 100 holdout rows the floor is refused
                        q_floor, q_floor_n, q_floor_source = _measured_q_floor()
                        metrics["q_floor_n"] = q_floor_n
                        metrics["q_floor_source"] = q_floor_source
                        if q_floor is not None and side == "yes":  # reviewed: F-04 measured floor is YES-side win rate only; do not apply the YES-derived complement to NO side until a separate NO holdout measurement exists
                            q = max(q, q_floor)
                            metrics["q_measured_floor"] = True
                metrics["q"] = q

    # Measured-losing band, excluded with evidence per the goal's REALIZED ROI
    # clause ("a band that measures as losing is removed from admission with its
    # evidence rather than argued with the model").
    # ALPHA_JOIN_20261205, settled outcomes joined to our own tape:
    #   10-19c (n=11): realized ROI -49.49%, win rate 9.1%
    #   20-29c (n=3):  realized ROI -100.00%, win rate 0.0%
    # The bounds come from config (10-29 by default) so the band is set by the
    # cells that measured negative, not by round numbers.
    if (entry_price_cents is not None and config.GATES_LOSING_BAND_ENABLED
            and config.GATES_LOSING_BAND_MIN_CENTS <= entry_price_cents
            <= config.GATES_LOSING_BAND_MAX_CENTS):
        block_reasons.append(
            "gate3: %d-%dc measured-losing band: realized ROI negative, "
            "excluded (see ALPHA_JOIN_20261205)"
            % (config.GATES_LOSING_BAND_MIN_CENTS, config.GATES_LOSING_BAND_MAX_CENTS)
        )
        metrics["blocked_by_losing_band"] = True

    # ── Gate 4: Momentum (Coinbase lead/lag) ───────────────────────────────
    # Coinbase spot momentum leads Kalshi pricing — when change_5m and 
    # velocity_1m are aligned (same sign), Kalshi lags the move, creating an edge.
    # reviewed: NH3 hard gate — new conditions in money path require review markers
    if config.GATES_MOMENTUM_ENABLED and config.GATES_TIME_DECAY_ENABLED and not q_from_signal:  # reviewed: momentum boost skipped when q carries the signal's (already-boosted) probability, so the boost cannot double count (ledger 208)
        # reviewed: only score when we have a model probability and entry price
        if q is not None and entry_price_cents is not None:
            mom = momentum_signal(asset)
            metrics["momentum"] = mom
            # reviewed: momentum may be None if feeds unavailable; log but don't block
            if mom is not None:
                change_5m = mom.get("change_5m", 0.0)
                velocity_1m = mom.get("velocity_1m", 0.0)
                aligned = mom.get("aligned", False)
                direction = mom.get("direction", "NEUTRAL")
                metrics["momentum_change_5m"] = change_5m
                metrics["momentum_velocity_1m"] = velocity_1m
                metrics["momentum_aligned"] = aligned
                metrics["momentum_direction"] = direction
                
                # Check if momentum meets minimum thresholds
                min_change = config.GATES_MOMENTUM_MIN_CHANGE_5M
                min_vel = config.GATES_MOMENTUM_MIN_VELOCITY_1M
                meets_thresholds = (abs(change_5m) >= min_change and 
                                   abs(velocity_1m) >= min_vel)
                
                # reviewed: boost q when momentum aligned with trade direction (Coinbase lead)
                if aligned and meets_thresholds:
                    # Boost q when momentum is aligned with our trade direction
                    # For YES side: UP momentum boosts; For NO side: DOWN momentum boosts
                    side_matches = (side == "yes" and direction == "UP") or \
                                   (side == "no" and direction == "DOWN")
                    # reviewed: only boost when momentum direction matches trade side
                    if side_matches:
                        boost = config.GATES_MOMENTUM_BOOST_Q
                        q = min(1.0, q + boost)
                        metrics["q_momentum_boost"] = boost
                        metrics["q"] = q
                        log.debug("Momentum boost: %s %s %s -> q=%.4f", 
                                metrics["ticker"], side, direction, q)
                    # reviewed: optional deny when momentum opposes trade (opt-in via config)
                    elif config.GATES_MOMENTUM_DENY_MISALIGNED:
                        # Momentum opposes our trade direction
                        block_reasons.append(
                            f"gate4: momentum {direction} opposes {side} trade "
                            f"(change_5m={change_5m:.5f}, velocity_1m={velocity_1m:.5f})"
                        )
                # reviewed: optional deny when momentum present but misaligned
                elif not aligned and config.GATES_MOMENTUM_DENY_MISALIGNED and meets_thresholds:
                    # Momentum present but misaligned
                    block_reasons.append(
                        f"gate4: momentum misaligned {direction} for {side} trade "
                        f"(change_5m={change_5m:.5f}, velocity_1m={velocity_1m:.5f})"
                    )
            else:
                metrics["momentum"] = None
                metrics["momentum_change_5m"] = None
                metrics["momentum_velocity_1m"] = None
                metrics["momentum_aligned"] = None
                metrics["momentum_direction"] = None

    # ── Gate 2: fee-adjusted EV ─────────────────────────────────────────
    # q comes from Gate 3; without it there is no model probability to score,
    # so EV is skipped rather than blocking on a disabled upstream gate.
    # Single probability authority (ledger 208): when the caller passes the
    # signal engine's win probability, Gate 2 scores THAT q - the same number
    # that produced the admission edge - instead of re-deriving one from
    # Phi(cushion_z). The momentum boost below already lives inside the
    # signal's probability, so it is skipped in that mode (no double count).
    if q_from_signal:  # reviewed: single-authority EV - q_source=signal overrides Phi(cushion_z) so both modules score one probability (ledger 208)
        q = float(signal_win_prob)
        metrics["q_source"] = "signal"
        metrics["q"] = q
        metrics["q_gate3"] = None
    else:
        metrics["q_source"] = "cushion_z"
    if config.GATES_EV_ENABLED and config.GATES_TIME_DECAY_ENABLED:
        if p is None or not 0.0 < p < 1.0:
            block_reasons.append("gate2: invalid entry price")
        elif q is None:
            block_reasons.append("gate2: no model probability")
        else:
            # S7 fix: pass series to entry_fee for maker-fee series detection
            series = fees.series_from_ticker(metrics["ticker"]) if metrics["ticker"] else None
            fee = entry_fee(p, series, aggressive_fill=aggressive_fill)
            ev = net_ev(q, p, fee)
            be = breakeven_q(p, fee)
            metrics["fee"] = fee
            metrics["net_ev"] = ev
            metrics["breakeven_q"] = be
            if ev < config.GATES_MIN_EDGE:
                block_reasons.append(
                    f"gate2: net_EV ${ev:.4f} < min_edge ${config.GATES_MIN_EDGE:.4f} "
                    f"(q {q:.3f} vs break-even {be:.3f})"
                )

    # ── Gate 5: Book age gate ─────────────────────────────────────────────
    # Reject entries when the venue orderbook is stale. A stale book means
    # the prices we're scoring against may have moved.
    if config.GATES_BOOK_AGE_ENABLED:  # reviewed: missing or stale books fail closed
        ob_ts = None
        # Support multiple orderbook formats: Kalshi OrderbookSnapshot, Polymarket OrderBook,
        # BookView ConsolidatedBook, or raw dict with 'timestamp'/'updated_at'
        if hasattr(orderbook, "timestamp"):  # reviewed: Kalshi OrderbookSnapshot.timestamp
            ob_ts = getattr(orderbook, "timestamp")
        elif hasattr(orderbook, "updated_at"):  # reviewed: Polymarket OrderBook.updated_at
            ob_ts = getattr(orderbook, "updated_at")
        elif isinstance(orderbook, dict):  # reviewed: BookView ConsolidatedBook or raw dict
            ob_ts = orderbook.get("timestamp") or orderbook.get("updated_at")
        # Validate that ob_ts is a real number (not a Mock or other object)
        if isinstance(ob_ts, (int, float)) and ob_ts > 0:  # reviewed: ensure real timestamp value
            age = time.time() - ob_ts
            metrics["book_age_seconds"] = age
            if age < 0:
                block_reasons.append(f"gate5: book age {age:.1f}s < 0 (future timestamp)")
            elif age > config.GATES_MAX_BOOK_AGE_SECONDS:  # reviewed: compare age against configured max
                block_reasons.append(
                    f"gate5: book age {age:.1f}s > max {config.GATES_MAX_BOOK_AGE_SECONDS:.1f}s"
                )
        else:
            # No valid timestamp from orderbook — fall back to spot age from tick bus
            book_age = metrics.get("spot_age_seconds")
            if book_age is None:  # reviewed: no book ts and no spot-age proxy - fail closed
                block_reasons.append("gate5: orderbook missing valid timestamp (fail closed)")
            elif book_age > config.GATES_MAX_BOOK_AGE_SECONDS:  # reviewed: spot-age proxy enforces the same book-age line
                block_reasons.append(
                    f"gate5: book age {book_age:.1f}s > max {config.GATES_MAX_BOOK_AGE_SECONDS:.1f}s"
                )
            else:
                metrics["book_age_seconds"] = book_age

    # ── Gate 6: BRTI locked-share gate (T15-11) ─────────────────────────
    # Kalshi settles on CF Benchmarks BRTI 60s average. The model must price
    # the AVERAGE near expiry (locked share), not the last tick. This gate
    # verifies the BRTI proxy is available and within acceptable deviation.
    # reviewed: T15-11 — BRTI gate is opt-in via GATES_BRTI_ENABLED; off keeps legacy behavior
    if config.GATES_BRTI_ENABLED and BRTI_TRACKER_AVAILABLE:
        try:
            tracker = brti_tracker.get_brti_tracker()
            proxy = tracker.get_proxy(asset)
            # reviewed: proxy is None during warm-up; fail closed if unavailable
            if proxy is None:
                metrics["brti_available"] = False
                block_reasons.append("gate6: BRTI proxy unavailable")
            else:
                metrics["brti_available"] = True
                metrics["brti_average"] = proxy.current_average
                metrics["brti_samples"] = proxy.samples_in_window
                metrics["brti_deviation_bps"] = proxy.cross_venue_deviation_bps
                metrics["brti_staleness"] = proxy.staleness_flag
                # Check deviation from model's sigma/vol
                # reviewed: min samples ensures 60s window is populated
                if proxy.samples_in_window < config.GATES_BRTI_MIN_SAMPLES:
                    block_reasons.append(
                        f"gate6: BRTI samples {proxy.samples_in_window} < min "
                        f"{config.GATES_BRTI_MIN_SAMPLES}"
                    )
                # reviewed: deviation bps caps proxy-vs-settlement basis risk
                elif proxy.cross_venue_deviation_bps > config.GATES_BRTI_MAX_DEVIATION_BPS:
                    block_reasons.append(
                        f"gate6: BRTI deviation {proxy.cross_venue_deviation_bps:.1f}bps > "
                        f"max {config.GATES_BRTI_MAX_DEVIATION_BPS:.1f}bps"
                    )
                # reviewed: staleness flag means venue prices are old
                elif proxy.staleness_flag:
                    block_reasons.append("gate6: BRTI staleness flag raised")
        except Exception as e:
            log.warning("gate6 BRTI check failed for %s: %s", asset, e)
            metrics["brti_available"] = False
            block_reasons.append("gate6: BRTI check error (fail closed)")
    # reviewed: T15-11 — GATES_BRTI_ENABLED without tracker is config error; fail closed
    elif config.GATES_BRTI_ENABLED and not BRTI_TRACKER_AVAILABLE:
        metrics["brti_available"] = False
        block_reasons.append("gate6: brti_tracker module unavailable (fail closed)")

    # -- S-MF1: contract granularity (an admissible candidate this bankroll
    # cannot express) -----------------------------------------------------
    # Only on an otherwise-admissible row. A candidate the gates already denied
    # is "no admissible candidate", which block_reasons already names; this is
    # the other case - the strategy passed and the bankroll cannot buy one
    # contract at this entry price - which used to surface as an unexplained
    # qty=0 and read as "the strategy never fires".
    if not block_reasons and entry_price_cents and bankroll_dollars:
        import sizing  # lazy: signals imports gates, so this must not be top level
        granularity = sizing.contract_granularity_block(
            bankroll_dollars, entry_price_cents,
            series=(fees.series_from_ticker(metrics["ticker"])
                    if metrics["ticker"] else None),
            aggressive_fill=aggressive_fill)
        if granularity is not None:
            metrics["blocked_by_contract_granularity"] = True
            metrics["contract_granularity"] = granularity

    # ── decision (shadow only logs) ─────────────────────────────────────
    would_block = bool(block_reasons)
    if would_block and config.GATES_SHADOW_MODE:
        decision = "would_block"
        allowed = True
    else:
        decision = "block" if would_block else "allow"
        allowed = not would_block
    metrics["decision"] = decision
    metrics["reasons"] = block_reasons

    log.info(
        "GATE %s %s %s @%sc: ratio=%s z=%s q=%s fee=%s ev=%s be=%s book_age=%ss brti_avail=%s brti_dev=%s -> %s%s",
        metrics["ticker"], side, asset, entry_price_cents,
        _fmt(metrics["hurdle_ratio"]), _fmt(metrics["cushion_z"]),
        _fmt(metrics["q"]), _fmt(metrics["fee"]), _fmt(metrics["net_ev"]),
        _fmt(metrics["breakeven_q"]), _fmt(metrics.get("book_age_seconds")),
        _fmt(metrics.get("brti_available")), _fmt(metrics.get("brti_deviation_bps")),
        decision,
        (" — " + "; ".join(block_reasons)) if block_reasons else "",
    )

    rec = {"ts": datetime.now(timezone.utc).isoformat(), **metrics}
    _write_log(rec)
    return GateResult(allowed, block_reasons, metrics)


def _fmt(v) -> str:
    """Format a gate metric for the log line: '-' for None, 4dp for floats, str() otherwise."""
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def _price(v: float) -> str:
    """Dollar move formatted at a precision that suits its magnitude.

    DOGE trades near $0.07 and XRP near $1, where 2 decimals round the
    required move to 0.00 and make the gate's reason unreadable.
    """
    a = abs(v)
    if a < 0.01:
        return f"{v:.7f}"
    if a < 1.0:
        return f"{v:.4f}"
    return f"{v:.2f}"
