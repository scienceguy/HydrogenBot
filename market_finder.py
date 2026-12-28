import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import config
from kalshi_client import KalshiClient, KalshiAPIError

log = logging.getLogger(__name__)

_FINDER_POOL = None
_FINDER_LOCK = threading.Lock()


@dataclass
class FinderCounters:
    """Per-filter rejection counts for the market finder funnel.

    Addresses B5's funnel blocker: "Available markets: N | Tradable brackets: 0"
    over tens of thousands of cycles with no per-filter rejection counts.
    These counters make the top blocker measurable per cycle.
    """
    fetched: int = 0
    passed_fetch_band: int = 0
    orderbook_fetched: int = 0
    orderbook_fetch_failed: int = 0
    passed_liquidity_ge5: int = 0
    passed_price_band_yes: int = 0
    passed_price_band_no: int = 0
    series_cap_deduped: int = 0
    tradeable: int = 0

    def log_summary(self, criteria_type: str) -> None:
        """Log the funnel breakdown so the top blocker is visible."""
        log.info(
            "FINDER FUNNEL: fetched=%d passed_fetch_band=%d ob_fetched=%d ob_failed=%d "
            "liq_ge5=%d price_band_yes=%d price_band_no=%d series_dedup=%d tradeable=%d (%s)",
            self.fetched, self.passed_fetch_band, self.orderbook_fetched,
            self.orderbook_fetch_failed, self.passed_liquidity_ge5,
            self.passed_price_band_yes, self.passed_price_band_no,
            self.series_cap_deduped, self.tradeable, criteria_type,
        )


def _get_finder_pool() -> ThreadPoolExecutor:
    global _FINDER_POOL
    # reviewed: lazy initialize singleton thread pool for market discovery
    if _FINDER_POOL is None:
        with _FINDER_LOCK:
            # reviewed: double-check lock pattern for thread pool singleton
            if _FINDER_POOL is None:
                _FINDER_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mkt_finder")
    return _FINDER_POOL


def _settle_yes_cents(market: dict) -> int | None:
    """YES payout in cents (0 or 100) from a market record, or None if unknown.

    NEW schema: ``settlement_value_dollars`` ("1.0000"/"0.0000") or ``result``
    ("yes"/"no"). The legacy ``expiration_value`` is the raw underlying price
    (e.g. a BTC price like "78029.99"), NOT a payout - reading it as 0/100 made
    every settlement look invalid and silently dropped realized PnL. A raw
    ``expiration_value`` that already equals 0 or 100 is accepted as a fallback.
    """
    sv = market.get("settlement_value_dollars")
    if sv not in (None, ""):
        try:
            return int(round(float(sv) * 100))
        except (TypeError, ValueError):
            pass
    r = market.get("result")
    if r == "yes":
        return 100
    if r == "no":
        return 0
    # Legacy fallback: expiration_value is the raw underlying price, NOT a payout.
    # Only accept it if it already reads as 0 or 100 (a payout in disguise).
    ev = market.get("expiration_value")
    if ev not in (None, ""):
        try:
            v = int(round(float(ev) * 100))
            if v in (0, 100):
                return v
        except (TypeError, ValueError):
            pass
    return None


@dataclass
class MarketInfo:
    ticker: str; series: str; close_time: datetime
    strike: float; strike_type: str
    yes_bid: int; yes_ask: int; no_bid: int; no_ask: int
    yes_liquidity: int; no_liquidity: int
    minutes_left: float = 0.0
    bracket_role: str = "MAIN"
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def mid_yes(self):
        # Treat 0 as "no quote" (valid prices are 1-99)
        yb = self.yes_bid if self.yes_bid else None
        ya = self.yes_ask if self.yes_ask else None
        if yb is not None and ya is not None:
            return (yb + ya) / 2
        if ya is not None:
            return float(ya)
        if yb is not None:
            return float(yb)
        return None

    @property
    def mid_no(self):
        # Treat 0 as "no quote" (valid prices are 1-99)
        nb = self.no_bid if self.no_bid else None
        na = self.no_ask if self.no_ask else None
        if nb is not None and na is not None:
            return (nb + na) / 2
        if na is not None:
            return float(na)
        if nb is not None:
            return float(nb)
        return None

    @staticmethod
    def compute_mid(yes_bid: int, yes_ask: int):
        """Shared mid-price helper: matches MarketInfo.mid_yes exactly."""
        # Treat 0 as "no quote" (valid prices are 1-99)
        yb = yes_bid if yes_bid else None
        ya = yes_ask if yes_ask else None
        if yb is not None and ya is not None:
            return (yb + ya) / 2
        if ya is not None:
            return float(ya)
        if yb is not None:
            return float(yb)
        return None

    @property
    def skew(self):
        yb = self.yes_bid if self.yes_bid else None
        nb = self.no_bid if self.no_bid else None
        if yb is not None and nb is not None:
            return yb - nb
        return 0

    @property
    def spread(self):
        yb = self.yes_bid if self.yes_bid else None
        ya = self.yes_ask if self.yes_ask else None
        return (ya - yb) if (ya is not None and yb is not None) else 99

def _parse_api_time(v):
    if not v: return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None

def _dollars_to_cents(v):
    """Kalshi v2 *_dollars fields are decimal strings, always dollars.

    Parsing by magnitude (``if f < 1``) silently turned a "1.0000" dollar field
    into 1 cent, which made an unsellable side look like a ~50c market.
    """
    if v in (None, ""):
        return 0
    try:
        return int(round(float(v) * 100))
    except (ValueError, TypeError):
        return 0


def _price_field(mkt, dollars_key, legacy_key):
    """Prefer the dollar-denominated field; fall back to the legacy cents int."""
    v = mkt.get(dollars_key)
    if v not in (None, ""):
        return _dollars_to_cents(v)
    return _q(mkt.get(legacy_key))


def _q(v):
    if v in (None, ""): return 0
    try:
        f = float(v)
        if f < 1.0:  # looks like dollars
            return int(round(f * 100))
        return int(f)  # looks like cents
    except (ValueError, TypeError):
        return 0

def _parse_market_prices(mkt):
    """
    Extract yes/no bid/ask in cents from a raw market dict.
    Kalshi v2 uses _dollars suffix fields with string decimal values.
    """
    # Primary: *_dollars fields (confirmed from live API)
    yb = _price_field(mkt, "yes_bid_dollars", "yes_bid")
    ya = _price_field(mkt, "yes_ask_dollars", "yes_ask")
    nb = _price_field(mkt, "no_bid_dollars",  "no_bid")
    na = _price_field(mkt, "no_ask_dollars",  "no_ask")

    yq = _q(mkt.get("yes_bid_size_fp") or mkt.get("yes_bid_size"))
    # reviewed: a real /markets row carries only YES-side size keys (the
    # recorded S-46 payload); the NO bid at 100-yes_ask is the same resting
    # contracts, so yes_ask_size_fp is the NO-side liquidity (S-49 defect:
    # the absent no_bid_size_fp read was a silent zero)
    nq = _q(mkt.get("yes_ask_size_fp") or mkt.get("yes_ask_size"))
    return yb, ya, nb, na, yq, nq

def _build(mkt, series, ct, ml, ob, role="MAIN"):
    # Start with raw market prices
    yb, ya, nb, na, yq, nq = _parse_market_prices(mkt)

    # Override with orderbook if available (more accurate)
    ys = ob.get("yes", []); ns = ob.get("no", [])
    if ys:
        yb = ys[0][0]; yq = ys[0][1]
    if ns:
        nb = ns[0][0]; nq = ns[0][1]
    if ys and ns:  # reviewed: derive both asks from the same orderbook top bids, not stale summary asks
        ya = 100 - nb
        na = 100 - yb

    # Validate / clamp: prices must be 0-100, liquidity must be >= 0
    clamped = []
    for name, val, lo, hi in (
        ("yes_bid", yb, 0, 100), ("yes_ask", ya, 0, 100),
        ("no_bid",  nb, 0, 100), ("no_ask",  na, 0, 100),
    ):
        if val < lo or val > hi:
            clamped.append(f"{name}={val}→{max(lo, min(hi, val))}")
    for name, val in (("yes_liquidity", yq), ("no_liquidity", nq)):
        if val < 0:
            clamped.append(f"{name}={val}→0")
    if clamped:
        log.warning("Clamped invalid values for %s: %s", mkt.get("ticker", "?"), ", ".join(clamped))

    yb = max(0, min(100, yb)); ya = max(0, min(100, ya))
    nb = max(0, min(100, nb)); na = max(0, min(100, na))
    yq = max(0, yq); nq = max(0, nq)

    strike_val = mkt.get("floor_strike")
    if strike_val is None:
        strike_val = mkt.get("strike", 0)
    strike=float(strike_val)

    mkt_ticker = mkt.get("ticker", "")
    # reviewed: track continuous bid history when ticker is present
    if mkt_ticker:
        try:
            import signals
            now_ts = time.time()
            # reviewed: record positive YES bid in continuous history
            if yb > 0:
                signals._track_bid(mkt_ticker, yb, now_ts)
            # reviewed: record positive NO bid in continuous history
            if nb > 0:
                signals._track_bid(f"{mkt_ticker}:no", nb, now_ts)
        except Exception:
            pass

    return MarketInfo(
        ticker=mkt.get("ticker",""), series=series, close_time=ct,
        strike=strike,
        strike_type=str(mkt.get("strike_type") or ""),
        yes_bid=yb, yes_ask=ya, no_bid=nb, no_ask=na,
        yes_liquidity=yq, no_liquidity=nq,
        minutes_left=ml, bracket_role=role, raw=mkt)

def _fetch_orderbook(client: KalshiClient, ticker: str) -> dict:
    """Fetch orderbook for a single market, returning {} on failure."""
    try:
        return client.get_orderbook(ticker, depth=5)
    except KalshiAPIError as e:
        log.warning("Orderbook fetch failed for %s: %s", ticker, e)
        return {}
    except Exception as e:
        log.warning("Unexpected error fetching orderbook for %s: %s", ticker, e)
        return {}


def _fetch_series_markets(client: KalshiClient, series: str, now: datetime,
                          MIN_P: int, MAX_P: int, HMAX: int,
                          FETCH_MIN_P: int, FETCH_MAX_P: int,
                          seen: set, seen_lock: threading.Lock,
                          counters: FinderCounters | None = None) -> tuple:
    """Fetch and filter markets for a single series.

    `counters` records per-filter rejection counts so the finder's funnel
    blocker is measurable per cycle (B5).

    Calls client.get_markets(series_ticker=series) — the KalshiClient caches
    each series for 30s, so with a 15s cycle only ~half the series hit the
    API per cycle, well under the KALSHI_REQUEST_BUDGET_PER_CYCLE=40 limit.
    """
    markets = None
    for attempt in range(3):
            try:
                markets = client.get_markets(series_ticker=series, status="open", limit=50)
                break
            except Exception as e:
                if attempt < 2:
                    wait = 0.5 * (2 ** attempt)
                    log.warning("Fetch failed %s (attempt %d/3): %s - retrying in %.1fs",
                                series, attempt + 1, e, wait)
                    time.sleep(wait)
                else:
                    log.warning("Fetch failed %s: %s", series, e)

    if not markets:
        return [], [], 0

    if counters is not None:
        counters.fetched += len(markets)

    log.debug("Series %s: %d markets returned", series, len(markets))

    mains = []; hedges = []
    for mkt in markets:
        ticker = mkt.get("ticker","")
        with seen_lock:
            if not ticker or ticker in seen:
                continue
            seen.add(ticker)

        status = str(mkt.get("status","")).lower()
        if status not in ("active", "open"): continue

        ct = _parse_api_time(mkt.get("close_time"))
        if not ct: continue
        ml = (ct - now).total_seconds() / 60
        if ml <= 0 or ml > 15.5: continue

        yb, ya, nb, na, yq, nq = _parse_market_prices(mkt)
        # Float mid matches MarketInfo.mid_yes so the pre-filter and the final
        # band check agree on the same value (no rounding boundary flips).
        mid = MarketInfo.compute_mid(yb, ya)

        log.debug("  %s ml=%.1f mid=%.1fc ya=%dc yb=%dc", ticker, ml, mid, ya, yb)

        # S9 fix: add ALL active markets to mains so they get an orderbook fetch.
        # The real entry band filter is applied after fresh orderbook prices (lines 457-495).
        # Use a permissive fetch band (FETCH_MIN_P/FETCH_MAX_P) to limit orderbook fetches
        # while still catching markets the stale summary prices mis-filter.
        passed_band = False
        if mid is not None and FETCH_MIN_P <= mid <= FETCH_MAX_P:  # reviewed: permissive mid filter ensures orderbook fetch for markets near entry band
            mains.append((mkt, ct, ml, mid))
            passed_band = True
        elif yb is not None and yb <= 100 - FETCH_MIN_P:  # reviewed: NO side favourite via YES bid low -> NO ask high
            mains.append((mkt, ct, ml, mid))
            passed_band = True
        elif nb is not None and FETCH_MIN_P <= nb <= FETCH_MAX_P:  # reviewed: NO bid in fetch band
            mains.append((mkt, ct, ml, mid))
            passed_band = True
        elif na is not None and FETCH_MIN_P <= na <= FETCH_MAX_P:  # reviewed: NO ask in fetch band
            mains.append((mkt, ct, ml, mid))
            passed_band = True
        elif yb is None and ya is None:  # reviewed: unquoted summary markets need orderbook for real prices
            # Prices not populated in summary; fetch orderbook to determine real prices
            mains.append((mkt, ct, ml, 50.0))
            passed_band = True
        if counters is not None and passed_band:
            counters.passed_fetch_band += 1

        # Hedge check is independent of main check
        # Skip if yes_ask is 0 or missing (no liquidity to hedge against)
        if ya <= 0:
            pass
        elif 1 <= ya <= HMAX:
            hedges.append((mkt, ct, ml, ya))

    return mains, hedges, len(markets)


class _MarketResult(list):
    """list of tradeable MarketInfo with the availability counts attached.

    A plain list subclass keeps every existing caller working unchanged
    (``if not markets``, ``len(markets)``, iteration, ``== []``) while also
    exposing ``.total_available`` and ``.tradable_count``.
    """

    def __init__(self, iterable=(), total_available=0, tradable_count=0, extra=()):
        super().__init__(iterable)
        self.total_available = total_available
        self.tradable_count = tradable_count
        # Markets whose YES mid sits in the caller's extra_band. Kept apart from
        # the list itself so the favourite strategy never sees them.
        self.extra = list(extra)


def _maker_entry_price(bid, ask):
    """Maker entry price = bid+1 (resting below ask), clamped to ask-1.
    Returns None for locked/crossed/non-finite books - no honest maker quote.
    """
    try:
        bid, ask = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if not (1 <= bid <= 99 and 1 <= ask <= 99 and bid < ask):
        return None
    target = int(bid) + 1 if ask - bid > 1 else int(bid)
    return min(target, int(ask) - 1)


def find_active_markets(client: KalshiClient, extra_band=None, target_series=None):
    now = datetime.now(timezone.utc)
    result = []
    total_available = 0
    MIN_P = config.MIN_YES_PRICE_CENTS
    MAX_P = config.MAX_YES_PRICE_CENTS
    HMAX  = config.HEDGE_YES_ASK_MAX
    # extra_band=(lo, hi) widens only the *fetch* stage so mid-range markets get
    # an orderbook; the favourite entry band (MIN_P/MAX_P) is untouched.
    FETCH_MIN_P, FETCH_MAX_P = MIN_P, MAX_P
    if extra_band:
        FETCH_MIN_P = min(MIN_P, int(extra_band[0]))
        FETCH_MAX_P = max(MAX_P, int(extra_band[1]))

    series_list = target_series if target_series is not None else config.TARGET_SERIES

    # Fetch markets for all series concurrently (bounded pool), then
    # fetch orderbooks concurrently below. This avoids spending several
    # seconds on sequential per-series fetches inside the 30s cycle timeout.
    all_mains = []; all_hedges = []; seen = set()
    seen_lock = threading.Lock()

    counters = FinderCounters()

    def _fetch_one(series: str):
        mains, hedges, n = _fetch_series_markets(client, series, now,
                                                  MIN_P, MAX_P, HMAX,
                                                  FETCH_MIN_P, FETCH_MAX_P,
                                                  seen, seen_lock,
                                                  counters)
        return mains, hedges, n

    # Fetch markets for all series concurrently using persistent pool, then
    # fetch orderbooks concurrently below. This avoids spending several
    # seconds on sequential per-series fetches inside the 30s cycle timeout.
    pool = _get_finder_pool()
    futs = {pool.submit(_fetch_one, s): s for s in series_list}
    for fut in as_completed(futs):
        mains, hedges, n = fut.result()
        total_available += n
        all_mains.extend(mains)
        all_hedges.extend(hedges)

    # Early skip: if no market could possibly be in the entry window this cycle,
    # skip orderbook fetches to save API requests (avoids hitting per-cycle budget).
    # Entry window applies to minutes_in = 15.0 - minutes_left, so a market is
    # potentially tradeable when (15.0 - ENTRY_WINDOW_END_MIN) <= minutes_left <=
    # (15.0 - ENTRY_WINDOW_START_MIN). FLOW_CALIBRATION_ENABLED also relaxes the
    # elapsed lower bound to FLOW_ENTRY_WINDOW_RELAXED_MIN for YES-only signals
    # (signals._entry_window_ok), so the finder must fetch that band too or
    # signals never sees those markets and trader.py early-returns on the empty
    # result.
    min_left_for_entry = 15.0 - config.ENTRY_WINDOW_END_MIN
    relaxed_min = getattr(config, "FLOW_ENTRY_WINDOW_RELAXED_MIN", 5.0)
    try:
        relaxed_min = float(relaxed_min)
    except (TypeError, ValueError):
        relaxed_min = 5.0  # reviewed: invalid relaxed_min falls back to 5.0 like signals._entry_window_ok
    if not math.isfinite(relaxed_min) or relaxed_min < 0:
        relaxed_min = 5.0
    if relaxed_min > config.ENTRY_WINDOW_START_MIN:  # reviewed: clamp the relaxed floor so calibration cannot widen past the original window
        relaxed_min = config.ENTRY_WINDOW_START_MIN
    if getattr(config, "FLOW_CALIBRATION_ENABLED", False):  # reviewed: relaxed band only when the knob is on; NO side stays blocked by signals
        elapsed_start_min = min(config.ENTRY_WINDOW_START_MIN, relaxed_min)
    else:  # reviewed: flag off preserves the original early-skip window exactly
        elapsed_start_min = config.ENTRY_WINDOW_START_MIN
    max_left_for_entry = 15.0 - elapsed_start_min
    any_in_window = any(
        ml is not None and min_left_for_entry <= ml <= max_left_for_entry
        for _, _, ml, _ in all_mains
    )
    if not any_in_window:
        log.info("No markets in entry window (%.1f-%.1fmin elapsed) - skipping orderbook fetches",
                 elapsed_start_min, config.ENTRY_WINDOW_END_MIN)
        counters.tradeable = 0
        criteria_type = "Taker criteria" if config.AGGRESSIVE_FILL else "Maker-only criteria"
        counters.log_summary(criteria_type)
        log.info("Available markets: %d | In-band brackets: %d (%s: ask %d-%dc, liq>=5; window %.1f-%.1fmin applied later by signals)",
                 total_available, 0, criteria_type, MIN_P, MAX_P, elapsed_start_min, config.ENTRY_WINDOW_END_MIN)
        return _MarketResult([], total_available=total_available, tradable_count=0, extra=())

    # Fetch orderbooks for ALL mains from the /markets fetch (not just those
    # passing the stale band filter). Stale prices from /markets can mis-filter:
    # a market that passes on stale data gets an orderbook fetch; one that fails
    # on stale data is dropped before the orderbook can correct it.
    # Fetch orderbooks for everything discovered; the real entry band is
    # applied after fresh prices are available.
    fetch_list = []  # (mkt, ct, ml, role, ya)
    for mkt, ct, ml, mid in all_mains:
        # reviewed: unconditionally fetch orderbook for all discovered active markets so bid history is 100% recorded
        fetch_list.append((mkt, ct, ml, "MAIN", None))

    all_hedges.sort(key=lambda x: x[3])
    for mkt, ct, ml, ya in all_hedges[:config.MAX_HEDGE_PER_SERIES * len(series_list)]:
        fetch_list.append((mkt, ct, ml, "HEDGE_NO", ya))

    # Fetch orderbooks for all rungs passing the permissive fetch band.
    # reviewed: ONE batched request (up to 100 tickers per call) replaces the
    # per-market fan-out - the latency census (ledger 240) measured the finder
    # as the decision path's largest stage (~6s of the ~15s cycle) and this
    # collapses it to a single round trip. A ticker missing from the batch
    # response (or an empty book) is accounted as a fetch failure exactly as
    # the per-market path did, so the funnel counters are unchanged.
    ob_map = {}
    if fetch_list:
        tickers = [m["ticker"] for m, ct, ml, role, ya in fetch_list]
        batch = client.get_orderbooks_batch(tickers)
        if not batch:  # reviewed: a total batch failure falls back to the per-market pool so one endpoint error cannot zero a cycle
            # reviewed: a total batch failure falls back to the per-market
            # fan-out so a single endpoint problem cannot zero a cycle's books
            pool = _get_finder_pool()
            ob_futs = {pool.submit(_fetch_orderbook, client, tk): (tk, ya)
                       for m, ct, ml, role, ya in fetch_list for tk in [m["ticker"]]}
            for fut in as_completed(ob_futs):
                tk, ya = ob_futs[fut]
                try:
                    ob = fut.result()
                except Exception:
                    counters.orderbook_fetch_failed += 1
                    ob_map[tk] = ({}, ya)
                    continue
                if ob and (ob.get("yes") or ob.get("no")):  # reviewed: an empty book counts as a fetch failure, as the per-market path did
                    ob_map[tk] = (ob, ya)
                else:
                    counters.orderbook_fetch_failed += 1
                    ob_map[tk] = ({}, ya)
        else:
            for m, ct, ml, role, ya in fetch_list:
                tk = m["ticker"]
                ob = batch.get(tk)
                if ob is None or not (ob.get("yes") or ob.get("no")):  # reviewed: a missing/empty batch entry counts as a fetch failure, keeping the funnel counters
                    counters.orderbook_fetch_failed += 1
                    ob_map[tk] = ({}, ya)
                else:
                    ob_map[tk] = (ob, ya)

    extra = []
    # Process ALL mains passing the REAL entry band (using fresh orderbook prices).
    # A market is tradeable if YES maker price is in band OR NO maker price is in band
    # (final-minute taker pays the ask on the favourite side; maker orders rest at bid+1).
    # SF3: Cap mains per series at 1 to avoid over-concentration
    # reviewed: entry band applied to maker price (price actually paid), not the ask,
    # per measured order constraint #2 (band on the price paid, not the ask)
    seen_main_series = set()
    for mkt, ct, ml, mid in all_mains:
        ob = ob_map.get(mkt["ticker"], ({}, None))[0]
        series = mkt.get("series_ticker", "")
        # Cap at 1 main per series
        # reviewed: prevents duplicate MAIN entries per series (each 15m window has a unique ticker)
        if series in seen_main_series:
            counters.series_cap_deduped += 1
            continue
        info = _build(mkt, series, ct, ml, ob, "MAIN")
        counters.orderbook_fetched += 1
        yes_maker = _maker_entry_price(info.yes_bid, info.yes_ask)
        no_maker = _maker_entry_price(info.no_bid, info.no_ask)

        # Minimum liquidity / size guard: skip markets with very low orderbook depth
        # The bot should not chase 1-2 contract books; require at least 5 contracts
        if info.yes_liquidity >= 5:
            counters.passed_liquidity_ge5 += 1
        # Depth recording for MIN_DEPTH_CONTRACTS tuning (named prerequisite,
        # ledger 139 NEXT): depth is captured on MarketInfo but was only logged
        # at DEBUG (unit runs at INFO). Record it per candidate at INFO so the
        # depth distribution is measurable on the tape before any depth tuning.
        log.info("DEPTH %s yes_liq=%d no_liq=%d yes_maker=%s no_maker=%s",
                 info.ticker, info.yes_liquidity, info.no_liquidity, yes_maker, no_maker)
        if extra_band and info.mid_yes is not None \
                and extra_band[0] <= info.mid_yes <= extra_band[1]:
            extra.append(info)
        yes_tradeable = yes_maker is not None and MIN_P <= yes_maker <= MAX_P and info.yes_liquidity >= 5  # reviewed: only YES maker price in band with >=5 contracts liquidity
        no_tradeable = getattr(config, "ALLOW_NO_BUYS", False) and no_maker is not None and MIN_P <= no_maker <= MAX_P and info.no_liquidity >= 5  # reviewed: allow NO favourite maker price in band when NO liquidity >=5 contracts and ALLOW_NO_BUYS is enabled
        if yes_tradeable:
            counters.passed_price_band_yes += 1
            result.append(info)
            seen_main_series.add(series)
            side = "YES"
            price = yes_maker
            log.info("✓ MAIN  %s %.1fmin %s ask=%dc mid=%.0fc bid=%dc skew=%+dc",
                     info.ticker, ml, side, price, info.mid_yes or 0, info.yes_bid, info.skew)
        elif no_tradeable:  # reviewed: elif prevents duplicate ticker when both sides match band
            counters.passed_price_band_no += 1
            result.append(info)
            seen_main_series.add(series)
            side = "NO"
            price = no_maker
            log.info("✓ MAIN_NO %s %.1fmin %s ask=%dc mid=%.0fc bid=%dc skew=%+dc",
                     info.ticker, ml, side, price, info.mid_no or 0, info.no_bid, -info.skew)
        else:
            log.debug("MAIN/MAIN_NO failed real-price/liquidity check yes_maker=%dc (liq=%d) no_maker=%dc (liq=%d): %s",
                      yes_maker or 0, info.yes_liquidity, no_maker or 0, info.no_liquidity, mkt["ticker"])

    # Process HEDGE_NO
    for mkt, ct, ml, ya in all_hedges[:config.MAX_HEDGE_PER_SERIES * len(series_list)]:
        ob, hedge_ya = ob_map.get(mkt["ticker"], ({}, ya))
        series = mkt.get("series_ticker", "")
        info = _build(mkt, series, ct, ml, ob, "HEDGE_NO")
        # Use the pre-filter yes_ask (ya) for hedge check, not the orderbook yes_ask
        # which might be 0/stale if orderbook fetch failed
        # reviewed: hedge band must use the pre-filter yes_ask, not a stale orderbook 0
        if hedge_ya is not None and 0 < hedge_ya <= config.HEDGE_YES_ASK_MAX:
            result.append(info)
            log.info("✓ HEDGE %s %.1fmin yes_ask=%dc no_ask=%dc prob≈%d%%",
                     info.ticker, ml, info.yes_ask, info.no_ask, 100 - info.no_ask)
        else:
            log.debug("Hedge filtered hedge_ya=%s: %s", hedge_ya, mkt["ticker"])

    tradable_count = len(result)
    counters.tradeable = tradable_count
    criteria_type = "Taker criteria" if config.AGGRESSIVE_FILL else "Maker-only criteria"
    # The entry window is enforced by signals.evaluate, not here; claiming it as a
    # finder criterion overstated this count and caused a false "flow exists" read.
    counters.log_summary(criteria_type)
    log.info("Available markets: %d | In-band brackets: %d (%s: ask %d-%dc, liq>=5; window %.1f-%.1fmin applied later by signals)",
             total_available, tradable_count, criteria_type, MIN_P, MAX_P, config.ENTRY_WINDOW_START_MIN, config.ENTRY_WINDOW_END_MIN)
    try:
        import signals
        signals._maybe_save_bid_hist(now.timestamp())
    except Exception:
        pass
    return _MarketResult(result, total_available=total_available,
                         tradable_count=tradable_count, extra=extra)
