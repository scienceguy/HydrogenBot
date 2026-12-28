"""
Polymarket US client for Kalshi SuperBot.

Targets the US production API at api.polymarket.us.
Reads balances, market data, and places fee-free maker limit orders.
Credentials: config.POLYMARKET_KEY_ID / config.POLYMARKET_SECRET_KEY,
environment variables POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY,
or fallback to the Bitwarden mirror at ~/.secrets/bw/polymarket_*.json.

Never logs or prints credential values.
"""

import json
import logging
import os
import stat
import sys
import time
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from polymarket_us import PolymarketUS
from config import POLYMARKET_KEY_ID, POLYMARKET_SECRET_KEY
import config

import rate_limit

log = logging.getLogger(__name__)

POLYMARKET_MIN_GAP_SECONDS: float = 0.20  # Max 5 req/s to prevent Cloudflare 429 throttling (reads)
POLYMARKET_ORDER_MIN_GAP_SECONDS: float = 0.20  # Max 5 req/s for orders (may be different)
POLYMARKET_BULK_MIN_GAP_SECONDS: float = 0.50  # Max 2 req/s for bulk (settlement, search)

# A2: Separate pacing lanes for reads, orders, and bulk.
# Orders never wait behind bulk/reads.
_RATE_BUCKET_READS = rate_limit.TokenBucket(1.0 / POLYMARKET_MIN_GAP_SECONDS,
                                             burst=1,
                                             name="polymarket_us_reads")
_RATE_BUCKET_ORDERS = rate_limit.TokenBucket(1.0 / POLYMARKET_ORDER_MIN_GAP_SECONDS,
                                              burst=1,
                                              name="polymarket_us_orders")
_RATE_BUCKET_BULK = rate_limit.TokenBucket(1.0 / POLYMARKET_BULK_MIN_GAP_SECONDS,
                                            burst=1,
                                            name="polymarket_us_bulk")

def _enforce_rate_limit(min_gap: float = POLYMARKET_MIN_GAP_SECONDS, lane: str = "reads") -> None:
    """Pace Polymarket US requests via lane-specific token bucket (A2).

    Args:
        min_gap: Override min gap for this call (rare).
        lane: "reads" | "orders" | "bulk" — orders lane never waits behind bulk.
    """
    if min_gap != POLYMARKET_MIN_GAP_SECONDS:
        time.sleep(min_gap)
        return
    if lane == "orders":
        _RATE_BUCKET_ORDERS.acquire(block=True)
    elif lane == "bulk":
        _RATE_BUCKET_BULK.acquire(block=True)
    else:
        _RATE_BUCKET_READS.acquire(block=True)

class PolymarketAPIError(Exception):
    """Raised when a Polymarket US API call fails."""
    pass


class PolymarketOrderAmbiguous(PolymarketAPIError):
    """A create may have been accepted; reconcile before any retry."""


def _create_outcome_ambiguous(error: Exception) -> bool:
    name = type(error).__name__.lower()
    status = getattr(error, "status_code", None)
    return (isinstance(error, TimeoutError)
            or "timeout" in name or "connection" in name
            or status in (408, 409, 429)
            or isinstance(status, int) and 500 <= status <= 599)

# ── Credential loading (reads from config, then env, then BW mirror) ───────────

def _read_mirror_value(path: Path) -> str:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Polymarket credential file %s", path)
            return ""
        data = json.loads(path.read_text())
        return data.get("value", "")
    except (json.JSONDecodeError, OSError):
        return ""


def _load_key_id() -> str:
    """Load POLYMARKET_KEY_ID from config, then env, then BW mirror. Returns empty string if none."""
    # 1. Try config (which reads from env via _env_str)
    if POLYMARKET_KEY_ID:
        return POLYMARKET_KEY_ID
    # 2. Fall back to os.environ
    key_id = os.environ.get("POLYMARKET_KEY_ID", "")
    if key_id:
        return key_id
    # 3. Fall back to BW mirror
    _default_bw = str(Path.home() / ".secrets/bw")
    _BW_DIR = Path(os.environ.get("BW_DIR", _default_bw))
    _key_file = _BW_DIR / "polymarket_api_key.json"
    if _key_file.exists():
        return _read_mirror_value(_key_file)
    return ""

def _load_secret_key() -> str:
    """Load POLYMARKET_SECRET_KEY from config, then env, then BW mirror. Returns empty string if none."""
    # 1. Try config (which reads from env via _env_str)
    if POLYMARKET_SECRET_KEY:
        return POLYMARKET_SECRET_KEY
    # 2. Fall back to os.environ
    secret_key = os.environ.get("POLYMARKET_SECRET_KEY", "")
    if secret_key:
        return secret_key
    # 3. Fall back to BW mirror
    _default_bw = str(Path.home() / ".secrets/bw")
    _BW_DIR = Path(os.environ.get("BW_DIR", _default_bw))
    _secret_file = _BW_DIR / "polymarket_secret_key.json"
    if _secret_file.exists():
        return _read_mirror_value(_secret_file)
    return ""

_cached_client = None
_cached_creds = ("", "")
_cached_unauth_client = None  # A4: cached unauthenticated client for public endpoints
_cached_events_unauth_client = None  # A4: no-retry client for event scans (max_retries=0)

def _get_unauth_client():
    """Return a cached unauthenticated PolymarketUS client for public endpoints.

    Reuses HTTP connection pool instead of creating a new client per call.
    """
    global _cached_unauth_client
    if _cached_unauth_client is None:
        _cached_unauth_client = PolymarketUS(key_id="", secret_key="")
    return _cached_unauth_client

def _get_events_unauth_client():
    """Return a cached unauthenticated PolymarketUS client for event scans with max_retries=0.

    The SDK default max_retries=2 would internally retry 429/5xx before raising,
    which combined with our outer 3-attempt 429 backoff loop could issue up to 9 HTTP
    requests per call, blowing the <=40 requests/cycle budget. This client disables SDK
    retries so our outer loop is the single retry layer: exactly <=3 HTTP attempts per call.
    """
    global _cached_events_unauth_client
    if _cached_events_unauth_client is None:
        _cached_events_unauth_client = PolymarketUS(key_id="", secret_key="", max_retries=0)
    return _cached_events_unauth_client

def _get_client():
    """Return a configured PolymarketUS client, caching to reuse HTTP connection pools.

    Reads creds from environment / BW mirror and refreshes client if credentials change.
    """
    global _cached_client, _cached_creds
    key_id = _load_key_id()
    secret_key = _load_secret_key()
    if not key_id or not secret_key:
        return None
    if _cached_client is None or _cached_creds != (key_id, secret_key):
        _cached_client = PolymarketUS(key_id=key_id, secret_key=secret_key)
        _cached_creds = (key_id, secret_key)
    return _cached_client

def reload_credentials() -> None:
    """A4: Explicitly reload credentials and recreate clients.

    Call this after updating environment variables or BW mirror files.
    """
    global _cached_client, _cached_creds, _cached_unauth_client, _cached_events_unauth_client
    _cached_client = None
    _cached_creds = ("", "")
    _cached_unauth_client = None
    _cached_events_unauth_client = None

# ── Public API (market data: no auth required) ────────────────────────────

def get_market_by_slug(slug: str) -> dict:
    """Fetch market data by slug (public endpoint, no auth required).

    Calls GET /v1/market/slug/{slug} — data is public on Polymarket US.
    """
    _enforce_rate_limit(lane="reads")
    client = _get_unauth_client()
    return client.get(f"/v1/market/slug/{slug}", authenticated=False)

# Lazily-created shared discovery guard (a per-endpoint breaker + negative cache
# over the venue's discovery surface). None = not yet built; False = the import
# failed, which must degrade to "unguarded", never to "blocked".
_GUARD = None
_THROTTLE_MAX_S = 8.0   # mirrors discovery_guard.THROTTLE_MAX_S; re-read on first use


def _guard():
    """The shared discovery guard, imported lazily so importing this module
    stays side-effect free (the repo's import discipline)."""
    global _GUARD, _THROTTLE_MAX_S
    if _GUARD is None:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
            from discovery_guard import DiscoveryGuard, THROTTLE_MAX_S as _tmax
            _THROTTLE_MAX_S = _tmax
            _GUARD = DiscoveryGuard()
        except Exception as exc:            # a broken guard must never block a call
            log.warning("discovery guard unavailable: %s", type(exc).__name__)
            _GUARD = False                  # sentinel: unavailable, not None-absent
    return _GUARD or None


def _retry_after_seconds(exc: Exception) -> float | None:
    """The venue's Retry-After as SECONDS, or None.

    MDN (fetched, developer.mozilla.org/.../Headers/Retry-After): the header is
    either `<http-date>` or `<delay-seconds>`, "a non-negative decimal integer
    indicating the seconds to delay after the response is received". We parse
    the seconds form; an http-date is converted against the response's own Date
    where available, else ignored (the caller then uses the published 1-second
    default).
    """
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) or {}
    raw = (headers.get("retry-after") or headers.get("Retry-After")
           or headers.get("RETRY_AFTER"))
    if raw is None:
        return None
    raw = str(raw).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:                                    # http-date form: "Wed, 21 Oct 2015 07:28:00 GMT"
        when = parsedate_to_datetime(raw)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


# The 429 remedy the venue publishes (docs.polymarket.us/trader-guide/rate-limits,
# fetched): "Stop making requests immediately; Wait 1 second before retrying;
# Implement exponential backoff for repeated 429s". Bounded, so one slug can
# never park the cycle: the published backoff is 1s, 2s, 4s (2**attempt).
_BOOK_429_BACKOFF_S = (1.0, 2.0, 4.0)
_BOOK_429_ATTEMPTS = 3


def _throttle_wait(exc: Exception, attempt: int) -> float:
    """Seconds to wait after a 429: max(Retry-After, published ladder), capped.

    Retry-After: 0 binds the caller to a zero-second retry, which defeats the
    published 1s/2s/4s ladder and leaves the discovery guard's throttle window
    empty; the ladder is therefore a floor, never optional.
    """
    floor = _BOOK_429_BACKOFF_S[min(attempt, len(_BOOK_429_BACKOFF_S) - 1)]
    parsed = _retry_after_seconds(exc)
    return min(max(parsed if parsed is not None else 0.0, floor), _THROTTLE_MAX_S)


def get_market_book(slug: str) -> dict:
    """Fetch order book / BBO for a market slug.

    A4: Uses cached unauthenticated client; fallback to .book() uses separate
    rate limit so a flaky .bbo() cannot double the latency.

    MEASURED WHY THIS ONE FUNCTION GOT THE GUARD AND THE BACKOFF (2026-12-06,
    from the live unit's own journal, 3h window): 4,287 HTTP 200 against 2,002
    HTTP 429 - 31.8% of this call site's requests were rate-limited, across 469
    distinct ladder slugs, because the unit polls BBO for EVERY strike of an
    hourly ladder. The venue's own rate-limit doc (fetched) names our pattern
    as an ABUSE pattern - "Requesting the same unchanged data repeatedly",
    "Automated retry loops without backoff" - that "may result in temporary or
    permanent restrictions" on credentials. So: consult the guard (a 404'd
    strike is answered without a network call), and honour 429 as a THROTTLE -
    stop, wait the published backoff, and record it as a rate answer, never as
    a dependency failure.
    """
    path = "/v1/markets/%s/bbo" % slug
    guard = _guard()
    if guard is not None:
        allowed, why = guard.allow(path)
        if not allowed:
            log.debug("Poly get_market_book %s skipped by guard: %s", slug, why)
            return {}

    _enforce_rate_limit(lane="reads")
    client = _get_unauth_client()
    last_exc = None
    throttled = False
    for attempt in range(_BOOK_429_ATTEMPTS):
        try:
            res = client.markets.bbo(slug)
            if guard is not None:
                guard.record(path, "ok")
            return res if isinstance(res, dict) else (res.model_dump() if hasattr(res, "model_dump") else {})
        except Exception as e:
            last_exc = e
            status = getattr(e, "status_code", None)
        else:
            status = None
        if status == 429:
            # a throttle, not a failure: honour Retry-After or the published
            # exponential backoff (whichever is longer) and record it so the
            # guard blocks the shared endpoint until the window elapses.
            throttled = True
            wait = _throttle_wait(last_exc, attempt)
            if guard is not None:
                guard.record(path, "throttled", retry_after_s=wait)
            log.warning("Poly get_market_book %s throttled (429): waiting %.1fs "
                        "(attempt %d/%d)", slug, wait, attempt + 1, _BOOK_429_ATTEMPTS)
            if attempt + 1 < _BOOK_429_ATTEMPTS:
                time.sleep(min(wait, _THROTTLE_MAX_S))
            continue
        if status == 404:
            if guard is not None:
                guard.record(path, "not_found")
            log.debug("Poly get_market_book %s not found (404)", slug)
            return {}
        if guard is not None:
            guard.record(path, "failure")
        log.warning("Poly get_market_book %s failed: %s", slug,
                    type(last_exc).__name__)
        break
    if throttled:
        # still throttled after the published backoff ladder: STOP (the venue's
        # own remedy step 1) instead of also paying a .book() call on the same
        # shared endpoint bucket.
        log.warning("Poly get_market_book %s still throttled after %d attempts: %s",
                    slug, _BOOK_429_ATTEMPTS, type(last_exc).__name__)
        return {}
    # A4: Fallback gets its own rate limit budget (reads lane)
    _enforce_rate_limit(lane="reads")
    try:
        res = client.markets.book(slug)
        if guard is not None:
            guard.record(path, "ok")
        return res if isinstance(res, dict) else (res.model_dump() if hasattr(res, "model_dump") else {})
    except Exception as e:
        status = getattr(e, "status_code", None)
        if guard is not None:
            guard.record(path, "not_found" if status == 404 else "failure")
        log.warning("Poly get_market_book %s failed: %s", slug, type(e).__name__)
        return {}

def get_market_settlement(slug: str) -> dict | None:
    """Fetch settlement outcome for a market slug.

    Returns dict with {"slug": slug, "settlement": float(1.0 or 0.0)} if settled,
    or None if market is not yet settled or not found.

    A3: Single attempt, returns NotSettledYet on 404. A background poller
    (separate thread) should own retries with backoff and jitter.
    """
    client = _get_client() or _get_unauth_client()
    try:
        _enforce_rate_limit(lane="bulk")
        res = client.markets.settlement(slug)
        if isinstance(res, dict) and "settlement" in res:
            return {"slug": slug, "settlement": float(res["settlement"])}
        elif hasattr(res, "settlement"):
            return {"slug": slug, "settlement": float(res.settlement)}
        return None
    except Exception as e:
        err_str = str(e).lower()
        if "404" in err_str or "not found" in err_str or "not settled" in err_str:
            return None
        log.warning("Settlement lookup failed for %s: %s", slug, type(e).__name__)
        return None

def get_events(limit: int = 100) -> list:
    """List events from Polymarket US (public gateway)."""
    _enforce_rate_limit(lane="reads")
    client = _get_unauth_client()
    try:
        res = client.events.list({"limit": limit})
        if isinstance(res, dict):
            return res.get("events", []) or []
        return getattr(res, "events", []) or []
    except Exception as e:
        log.warning("Poly get_events failed: %s", type(e).__name__)
        return []

def get_event_by_slug(slug: str) -> dict:
    """Retrieve full event detail including all child markets by slug.

    A4: Honours 429 Retry-After with bounded backoff (same pattern as
    get_market_book), so a transient throttle does not double the request
    budget or loop forever.

    Uses _get_events_unauth_client() (max_retries=0) so the outer 3-attempt
    backoff loop is the single retry layer: exactly <=3 HTTP attempts per call,
    keeping amortized request budget under <=40/cycle with the TTL cache.
    """
    _enforce_rate_limit(lane="reads")
    client = _get_events_unauth_client()
    last_exc = None
    throttled = False
    for attempt in range(_BOOK_429_ATTEMPTS):
        try:
            res = client.events.retrieve_by_slug(slug)
            return res if isinstance(res, dict) else (res.model_dump() if hasattr(res, "model_dump") else {})
        except Exception as e:
            last_exc = e
            status = getattr(e, "status_code", None)
        else:
            status = None
        if status == 429:
            throttled = True
            wait_s = _throttle_wait(last_exc, attempt)
            log.warning("Poly get_event_by_slug %s throttled (429): waiting %.1fs "
                        "(attempt %d/%d)", slug, wait_s, attempt + 1, _BOOK_429_ATTEMPTS)
            if attempt + 1 < _BOOK_429_ATTEMPTS:
                time.sleep(wait_s)
            continue
    # post-loop: exhaustion after all 3 attempts throttled
    if throttled:
        log.warning("Poly get_event_by_slug %s still throttled after %d attempts: %s",
                    slug, _BOOK_429_ATTEMPTS, type(last_exc).__name__)
    elif last_exc is not None:
        log.warning("Poly get_event_by_slug %s failed: %s", slug, type(last_exc).__name__)
    return {}

def search_events(query: str) -> list:
    """Search Polymarket US events by keyword (e.g. BTC, ETH, SOL).

    A4: Honours 429 Retry-After with bounded backoff (same pattern as
    get_market_book), so a transient throttle does not double the request
    budget or loop forever.

    Uses _get_events_unauth_client() (max_retries=0) so the outer 3-attempt
    backoff loop is the single retry layer: exactly <=3 HTTP attempts per call,
    keeping amortized request budget under <=40/cycle with the TTL cache.
    """
    _enforce_rate_limit(lane="bulk")
    client = _get_events_unauth_client()
    last_exc = None
    throttled = False
    for attempt in range(_BOOK_429_ATTEMPTS):
        try:
            res = client.search.query({"query": query})
            if isinstance(res, dict):
                return res.get("events", []) or []
            return getattr(res, "events", []) or []
        except Exception as e:
            last_exc = e
            status = getattr(e, "status_code", None)
        else:
            status = None
        if status == 429:
            throttled = True
            wait_s = _throttle_wait(last_exc, attempt)
            log.warning("Poly search_events %s throttled (429): waiting %.1fs "
                        "(attempt %d/%d)", query, wait_s, attempt + 1, _BOOK_429_ATTEMPTS)
            if attempt + 1 < _BOOK_429_ATTEMPTS:
                time.sleep(wait_s)
            continue
    # post-loop: exhaustion after all 3 attempts throttled
    if throttled:
        log.warning("Poly search_events %s still throttled after %d attempts: %s",
                    query, _BOOK_429_ATTEMPTS, type(last_exc).__name__)
    elif last_exc is not None:
        log.warning("Poly search_events %s failed: %s", query, type(last_exc).__name__)
    return []

# ── Authenticated API (portfolio & balances) ─────────────────────────────

def _get_authenticated_client():
    """Return a configured client for authenticated calls, or raise RuntimeError."""
    client = _get_client()
    if client is None:
        raise RuntimeError(
            "Polymarket US client not configured: missing POLYMARKET_KEY_ID and/or "
            "POLYMARKET_SECRET_KEY (and no BW mirror files). "
            "Set env vars POLYMARKET_KEY_ID/POLYMARKET_SECRET_KEY or place "
            "Bitwarden mirror files at ~/.secrets/bw/polymarket_*.json."
        )
    return client

def get_portfolio_positions() -> dict:
    """Fetch portfolio positions (authenticated endpoint)."""
    _enforce_rate_limit(lane="reads")
    client = _get_authenticated_client()
    try:
        return client.get("/v1/portfolio/positions", authenticated=True)
    except Exception as e:
        raise PolymarketAPIError(
            f"Portfolio positions failed: {type(e).__name__}") from None

def prewarm() -> bool:
    """L6: pre-warm the persistent HTTP session at startup.

    The SDK client is cached per process (connection pool reuse), but the
    first request still pays the TCP+TLS handshake. One cheap authenticated
    read at startup moves that cost off the order hot path. Never raises;
    False when there are no credentials.
    """
    try:
        client = _get_client()
        if client is None:
            return False
        client.get("/v1/account/balances", authenticated=True)
        return True
    except Exception as e:
        log.debug("HTTP pre-warm failed (non-fatal): %s", type(e).__name__)
        return False

def get_account_balances() -> dict:
    """Fetch account balances (authenticated endpoint)."""
    _enforce_rate_limit(lane="reads")
    client = _get_authenticated_client()
    try:
        return client.get("/v1/account/balances", authenticated=True)
    except Exception as e:
        raise PolymarketAPIError(
            f"Account balances failed: {type(e).__name__}") from None

def usd_cash_balance(data: dict) -> float:
    """Extract USD cash from a /v1/account/balances response.

    Schema (official): {"balances": [{"currentBalance": <num>, "currency": "USD", ...}]}.
    Returns 0.0 when no USD entry is present.
    """
    for entry in data.get("balances") or []:
        if entry.get("currency") == "USD":
            try:
                return float(entry.get("currentBalance", 0.0))
            except (TypeError, ValueError):
                return 0.0
    return 0.0

def health_check() -> bool:
    """Check connectivity to Polymarket US gateway."""
    try:
        client = _get_client() or PolymarketUS(key_id="", secret_key="")
        res = client.get("/v1/markets?limit=1", authenticated=False)
        return bool(res and isinstance(res, dict))
    except Exception as e:
        log.warning("Polymarket US health check failed: %s", type(e).__name__)
        return False

# Public aliases
get_client = _get_client
get_authenticated_client = _get_authenticated_client

def close() -> None:
    """Close the SDK client connections.

    Closes both authenticated and unauthenticated cached clients.
    """
    global _cached_client, _cached_unauth_client
    if _cached_client is not None:
        try:
            _cached_client.close()
        except Exception:
            pass
        _cached_client = None
    if _cached_unauth_client is not None:
        try:
            _cached_unauth_client.close()
        except Exception:
            pass
        _cached_unauth_client = None

# ── Authenticated API (order placement) ──────────────────────────────────

def _poly_amount(value: float) -> dict:
    """Build an Amount dict for the Polymarket US SDK."""
    return {"value": f"{value:.2f}", "currency": "USD"}

def _poly_price(side: str, price_dollars: float) -> float:
    """Convert a user-facing side price to the long-side (YES) price.

    Polymarket US `price.value` always represents the long side's price.
    Buying NO at price X means the YES token is priced at (1 - X), so
    price.value = 1 - X. Buying YES at price X means price.value = X.
    """
    if side == "yes":
        return price_dollars
    return round(1.0 - price_dollars, 4)

def _build_order_params(slug: str, side: str, price_dollars: float,
                        contracts: int, good_till_time: str | None = None,
                        client_order_id: str | None = None) -> dict:
    """F3: Build order params dict shared by preview_order and place_maker_order.

    Single source of truth for order construction to prevent drift on money path.
    """
    intent = ("ORDER_INTENT_BUY_LONG" if side == "yes"
              else "ORDER_INTENT_BUY_SHORT")
    tif = "TIME_IN_FORCE_GOOD_TILL_DATE" if good_till_time else "TIME_IN_FORCE_GOOD_TILL_CANCEL"
    params = {
        "marketSlug": slug,
        "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": _poly_amount(_poly_price(side, price_dollars)),
        "quantity": contracts,
        "tif": tif,
        "participateDontInitiate": True,   # fee-free maker
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
    }
    if good_till_time:
        params["goodTillTime"] = good_till_time
    if client_order_id:
        params["clientOrderId"] = client_order_id
    return params

def preview_order(slug: str, side: str, price_dollars: float,
                  contracts: int, good_till_time: str | None = None,
                  client_order_id: str | None = None) -> dict | None:
    """Validate an order against Polymarket US production order preview API.

    Args:
        slug: Market slug.
        side: "yes" or "no".
        price_dollars: Limit price in dollars (0-1).
        contracts: Number of contracts.
        good_till_time: Optional ISO-8601 UTC timestamp (e.g., "2026-11-19T15:30:00+00:00")
                        for TIME_IN_FORCE_GOOD_TILL_DATE. If None, uses GTC.

    Returns the preview response dict on success, or None on failure.
    """
    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    params = _build_order_params(
        slug, side, price_dollars, contracts, good_till_time, client_order_id)
    try:
        resp = client.orders.preview({"request": params})
        # J4: Capture venue commission fields from preview response for fee model validation
        # The Order type in polymarket_us.types.orders has:
        #   - commissionsBasisPoints: str (total commission in bps)
        #   - makerCommissionsBasisPoints: str (maker commission in bps)
        if resp and "order" in resp:
            order = resp["order"]
            total_bps = order.get("commissionsBasisPoints")
            maker_bps = order.get("makerCommissionsBasisPoints")
            if total_bps is not None or maker_bps is not None:
                log.info("J4: Poly preview commission data for %s %s @ %.4f: "
                         "total_bps=%s, maker_bps=%s",
                         slug, side, price_dollars, total_bps, maker_bps)
        return resp
    except Exception as e:
        log.warning("Poly preview failed for %s %s @ %.4f: %s",
                    slug, side, price_dollars, type(e).__name__)
        return None

def place_maker_order(slug: str, side: str, price_dollars: float,
                      contracts: int, preview: bool = True,
                      good_till_time: str | None = None,
                      client_order_id: str | None = None) -> dict | None:
    """Place a fee-free maker limit order on Polymarket US.

    Uses ``participateDontInitiate=True`` so the order provides liquidity and
    pays no taker fee. Intended for favourite-maker entries at 92-99c.

    Args:
        slug: Polymarket US market slug (e.g. ``cpc-btc-updown-15m-...``).
        side: ``"yes"`` (buy the Up/Yes token) or ``"no"`` (sell Yes / buy Down).
        price_dollars: Limit price in dollars (0–1).
        contracts: Number of contracts (integer).
        preview: If True, validate with preview API first.
        good_till_time: Optional ISO-8601 UTC timestamp for TIME_IN_FORCE_GOOD_TILL_DATE.
                        If None, uses GTC. If GTD is rejected and POLY_ALLOW_GTC_FALLBACK
                        is false, returns None and emits a critical event.

    Returns:
        The create response dict, or None on failure.
    """
    if config.DRY_RUN:
        log.warning("Poly create blocked by dry-run mode")
        return None

    # Preview with GTD if requested
    if preview:
        preview_resp = preview_order(
            slug, side, price_dollars, contracts, good_till_time, client_order_id)
        if preview_resp is None:
            return None
        # Check if preview succeeded with GTD
        if good_till_time and preview_resp.get("tif") == "TIME_IN_FORCE_GOOD_TILL_DATE":
            pass  # GTD accepted
        elif good_till_time and not config.POLY_ALLOW_GTC_FALLBACK:
            # GTD not supported by venue and fallback disabled
            log.error("Poly GTD rejected for %s %s @ %.4f (fallback disabled)", slug, side, price_dollars)
            # Emit critical event for alerting
            try:
                import emit
                emit.emit_event("polymarket_us_client", "order.gtd_rejected",
                                {"slug": slug, "side": side, "price": price_dollars,
                                 "contracts": contracts, "good_till_time": good_till_time},
                                key=f"gtd_rejected:{slug}:{side}",
                                severity="critical")
            except Exception:
                pass
            return None

    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    params = _build_order_params(
        slug, side, price_dollars, contracts, good_till_time, client_order_id)
    # Create: place the order.
    try:
        resp = client.orders.create(params)
        return resp
    except Exception as e:
        if _create_outcome_ambiguous(e):
            raise PolymarketOrderAmbiguous(
                f"Poly create outcome ambiguous: {type(e).__name__}") from None
        log.warning("Poly create rejected for %s %s @ %.4f: %s",
                    slug, side, price_dollars, type(e).__name__)
        return None

def get_open_orders() -> list:
    """List open Polymarket US orders.

    Raises on venue/API failure. An empty list must mean "the venue reported
    zero open orders" — callers (reconcile) treat an absent order as
    cancelled, so a swallowed error here would release reserved cash for an
    order that may still be live.
    """
    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    try:
        resp = client.orders.list()
        return resp.get("orders", []) or []
    except Exception as e:
        raise PolymarketAPIError(
            f"Open orders failed: {type(e).__name__}") from None

def get_order_by_id(order_id: str) -> dict:
    """Fetch the authoritative order resource, never an open-list absence."""
    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    try:
        return client.get(
            f"/v1/order/{quote(str(order_id), safe='')}", authenticated=True)
    except Exception as e:
        raise PolymarketAPIError(
            f"Order lookup failed: {type(e).__name__}") from None


def find_order_by_client_order_id(client_order_id: str) -> dict | None:
    """Find a durable client ID, then fetch its specific order resource."""
    for order in get_open_orders():
        if (client_order_id in (
                order.get("clientOrderId"), order.get("client_order_id"))
                and order.get("id")):
            return get_order_by_id(order["id"])
    client = _get_authenticated_client()
    try:
        for offset in range(0, 100000, 100):
            _enforce_rate_limit(lane="orders")
            resp = client.orders.list({
                "limit": 100, "offset": offset, "includeClosed": True,
            })
            orders = resp.get("orders", []) or []
            for order in orders:
                if (client_order_id in (
                        order.get("clientOrderId"), order.get("client_order_id"))
                        and order.get("id")):
                    return get_order_by_id(order["id"])
            if len(orders) < 100:
                break
    except Exception as e:
        raise PolymarketAPIError(
            f"Order history failed: {type(e).__name__}") from None
    return None


def find_fill_by_client_order_id(client_order_id: str, market_slug: str) -> dict | None:
    """Return only trade evidence linked to the durable client order ID."""
    client = _get_authenticated_client()
    cursor = ""
    try:
        for _ in range(100):
            _enforce_rate_limit(lane="orders")
            params = {
                "types": "ACTIVITY_TYPE_TRADE", "marketSlug": market_slug,
            }
            if cursor:
                params["cursor"] = cursor
            resp = client.get(
                f"/v1/portfolio/activities?{urlencode(params)}",
                authenticated=True)
            for activity in resp.get("activities", []) or []:
                if activity.get("type") != "ACTIVITY_TYPE_TRADE":
                    continue
                trade = activity.get("trade") or {}
                if client_order_id in (
                        trade.get("clientOrderId"),
                        trade.get("client_order_id")):
                    return trade
            cursor = resp.get("nextCursor") or ""
            if resp.get("eof") or not cursor:
                break
    except Exception as e:
        raise PolymarketAPIError(
            f"Fill history failed: {type(e).__name__}") from None
    return None


def cancel_order(order_id: str, market_slug: str = "") -> bool:
    """Cancel a Polymarket US order by id and market slug.

    If market_slug is not provided, looks up the order's marketSlug from
    get_open_orders() so callers don't fail with BadRequestError.
    """
    if config.DRY_RUN:
        log.warning("Poly cancel blocked by dry-run mode")
        return False
    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    if not market_slug:
        try:
            for o in get_open_orders():
                if o.get("id") == order_id:
                    market_slug = o.get("marketSlug", "")
                    break
        except Exception as e:
            log.warning("Poly cancel_order %s failed: could not list open orders: %s", order_id, type(e).__name__)
            return False
    if not market_slug:
        log.warning("Poly cancel_order %s failed: market_slug required and not found in open orders", order_id)
        return False
    try:
        client.orders.cancel(order_id, {"marketSlug": market_slug})
        return True
    except Exception as e:
        log.warning("Poly cancel_order %s failed: %s", order_id, type(e).__name__)
        return False

def close_position(slug: str) -> bool:
    """Close the position on a Polymarket US market.

    A4: Enforces rate limit like other order calls (orders lane).
    """
    if config.DRY_RUN:
        log.warning("Poly close_position blocked by dry-run mode")
        return False
    _enforce_rate_limit(lane="orders")
    client = _get_authenticated_client()
    try:
        client.orders.close_position({"marketSlug": slug})
        return True
    except Exception as e:
        log.warning("Poly close_position %s failed: %s", slug, type(e).__name__)
        return False


def get_active_liquidity_programs() -> dict:
    """Read-only fetch of active LIP programs from Polymarket US incentives API.

    Returns a dict with:
      - 'programs': list of program rows, each containing per-period fields
        (programId, period, rewardPool, discountFactor, targetSize, maxSpread,
         status, start, end, category, subcategory, eventStartTime, marketSlug)
        or 'error': string describing the failure reason.
      - 'never_credited': always True — this is a read-only fetch that never
        silently credits rewards; callers must check for 'error' key and for
        pool_usd == 0 in lip_settings fallback.

    The 'error' key distinguishes a failed fetch from an empty but valid result,
    preventing the silent-empty-list defect class.
    """
    _enforce_rate_limit(lane="reads")
    client = _get_client()
    if client is None:
        return {"error": "no_authenticated_client", "never_credited": True}
    try:
        res = client.get("/v1/incentives", authenticated=True)
        programs = res.get("programs") or []
        # Collect all time periods with parent program metadata
        program_map = {p.get("marketSlug"): p for p in programs if p.get("marketSlug")}
        all_periods = []
        for p in programs:
            tps = p.get("timePeriods", [])
            for tp in tps:
                mp = program_map.get(p.get("marketSlug", ""), {})
                tp_with_parent = {**tp, **mp}
                all_periods.append(tp_with_parent)
        # Filter to only liquidityProgram periods
        liquidity_periods = [tp for tp in all_periods if tp.get("programType") == "liquidityProgram"]
        return {"programs": liquidity_periods, "never_credited": True}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:200]}", "never_credited": True}


# -- latency ledger wrapper --------------------------------------
# The test suite (tests/test_polymarket_us_latency.py) and the endpoint
# latency reporter (tools/polymarket_endpoint_latency.py) both expect a
# _PolymarketUSLatencyWrapper that sits in front of a PolymarketUS client
# and records one JSONL row per _request call.
#
# Invariants the tests enforce (and the wrapper must honour):
#   _ledger_path == ""  -> _ledger_row is a no-op; JSONL file not touched
#   _ledger_row writes exactly one JSON object per call, no secret/body/query
#   latency_ms is the round-trip ms; may be 0.0 for cache hits
#   status_code is None when the SDK raises (no HTTP response)
#   error_type is the exception class name when raised, else None
#   the wrapper reads POLYMARKET_LATENCY_LEDGER_PATH from the environment;
#   when unset, _ledger_path is "" and _ledger_row is a no-op (dry/live
#   parity: default off -> no rows written, client behaviour unchanged).
#   pid is always os.getpid(); a row with a null pid is a half-recorded row.
class _PolymarketUSLatencyWrapper:
    """Wrap a PolymarketUS client to record latency ledger rows."""

    def __init__(self, key_id: str, secret_key: str, client=None) -> None:
        self.key_id = key_id
        self.secret_key = secret_key
        # Hold a real PolymarketUS client so _request is a bound method call,
        # not a None-self call.  Tests pass their own client via the ctor.
        self._client = client or PolymarketUS(key_id="", secret_key="")
        self._ledger_path = os.environ.get("POLYMARKET_LATENCY_LEDGER_PATH", "")

    def _ledger_row(self, ts: float, method: str, path: str,
                    authenticated: bool,
                    outcome: str,
                    status_code: int | None,
                    error_type: str | None,
                    latency_ms: float) -> None:
        """Append one JSONL row to the ledger path.

        When _ledger_path is empty this is a no-op (dry/live parity: default
        off -> no rows written, client behaviour unchanged).
        The row always carries os.getpid() so it is a complete recorded row.
        """
        if not self._ledger_path:
            return
        row = {
            "ts": ts,
            "pid": os.getpid(),
            "thread": threading.current_thread().name,
            "venue": "polymarket_us",
            "method": method,
            "path": path,
            "authenticated": authenticated,
            "outcome": outcome,
            "status_code": status_code,
            "error_type": error_type,
            "latency_ms": latency_ms,
        }
        # Do NOT record secrets or the raw query/body
        for forbidden in ("key_id", "secret_key", "query", "body", "headers"):
            row.pop(forbidden, None)
        with open(self._ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
        # Retention rotation (off when env vars are unset; default preserves today's behaviour)
        _latency_retention(self._ledger_path)

    def _request(self, method: str, path: str,
                 query: dict | None = None,
                 body: dict | None = None,
                 authenticated: bool = False) -> dict | None:
        """Execute a PolymarketUS request, record latency, and write a ledger row.

        Forwards to self._client._request (a bound method) so the wrapper works
        outside tests as well.  Tests replace _client with a mock that has a
        _request(method, path, query, body, authenticated) signature.
        Records a ledger row with the real pid; re-raises any exception.
        """
        import time as _time
        start = _time.monotonic()
        exc: BaseException | None = None
        status_code: int | None = None
        error_type: str | None = None
        outcome: str = "success"
        # Try to extract status_code from the exception if present
        caught: BaseException | None = None
        try:
            result = self._client._request(method, path,
                                           query=query, body=body, authenticated=authenticated)
            outcome = "success"
            error_type = None
        except Exception as e:
            caught = e
            outcome = "error"
            error_type = type(e).__name__
            # Try to extract status_code (e.g. 429, 500 from SDK HTTP errors)
            s = getattr(e, "status_code", None)
            if isinstance(s, int):
                status_code = s
        latency_ms = (_time.monotonic() - start) * 1000.0

        # Record the ledger row (no-op if path not set)
        self._ledger_row(
            ts=start,
            method=method,
            path=path,
            authenticated=authenticated,
            outcome=outcome,
            status_code=status_code,
            error_type=error_type,
            latency_ms=latency_ms,
        )
        if caught is not None:
            raise caught
        return result

def _latency_retention(ledger_path):
    """Env-driven retention for the latency ledger.

    Reads LATENCY_LEDGER_MAX_MB and LATENCY_LEDGER_KEEP_SEGMENTS from the
    process environment.  When LATENCY_LEDGER_MAX_MB is set and the active
    ledger file exceeds that many mebibytes, the file is rotated: compressed
    with zstd (same flags as recorder_retention.py), the decompressed line
    count is verified against the raw, and only on verify success is the raw
    file deleted.  Compressed segments beyond LATENCY_LEDGER_KEEP_SEGMENTS
    (newest kept) are deleted afterwards.

    Default off: when both env vars are unset or non-positive, this is a
    no-op and the wrapper behaves identically to today (unbounded append,
    zero overhead when the path is not set).

    Failure modes: never raises into the request path.  A compression
    failure, verify mismatch, or delete error is logged at WARNING level
    and the rotation is skipped for this cycle; the raw ledger file remains
    available for operator inspection.

    RACE HONESTY: this function is best-effort.  Two processes appending to
    the same ledger file may interleave writes at the line level, and a
    concurrent rotation may compress a file that has a partially-written last
    line.  The line-count verify (counting newline-terminated rows on both
    raw and decompressed sides) will detect a mismatch and keep the raw file
    so the operator can inspect it.  The ledger is per-unit, so cross-unit
    contention is not a concern.
    """
    import logging
    import os
    import subprocess

    try:
        max_mb = float(os.environ.get("LATENCY_LEDGER_MAX_MB", "0") or 0)
        keep_segments = int(os.environ.get("LATENCY_LEDGER_KEEP_SEGMENTS", "0") or 0)
    except (TypeError, ValueError) as exc:
        # A malformed env value is an operator error, never a request-path
        # defect: log it and behave as default-off.
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_ENV_BAD max_mb=%r keep_segments=%r err=%s",
            os.environ.get("LATENCY_LEDGER_MAX_MB"),
            os.environ.get("LATENCY_LEDGER_KEEP_SEGMENTS"), exc,
        )
        return

    # Default off
    if max_mb <= 0 or keep_segments <= 0:
        return

    # Check zstd availability
    zstd_bin = "zstd"
    try:
        subprocess.run(
            [zstd_bin, "--version"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        # zstd unavailable: silent no-op, never a write-path defect
        return

    threshold = int(max_mb * 1024.0 * 1024.0)

    if not os.path.exists(ledger_path):
        return
    if os.path.getsize(ledger_path) < threshold:
        return

    # Compress
    compressed_path = ledger_path + ".zst.tmp"
    try:
        subprocess.run(
            [zstd_bin, "-q", "-f", "-3", ledger_path, "-o", compressed_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=3600, check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_COMPRESS_FAIL path=%s err=%s", ledger_path, exc,
        )
        try:
            os.unlink(compressed_path)
        except OSError:
            pass
        return

    # Verify line counts
    # Count raw newlines
    raw_line_count = 0
    try:
        with open(ledger_path, "rb") as f:
            for line in f:
                if line.endswith(b"\n"):
                    raw_line_count += 1
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_VERIFY_RAW_COUNT_FAIL path=%s err=%s", ledger_path, exc,
        )
        try:
            os.unlink(compressed_path)
        except OSError:
            pass
        return

    # Count decompressed newlines
    zst_line_count = 0
    try:
        proc = subprocess.Popen(
            [zstd_bin, "-dc", compressed_path], stdout=subprocess.PIPE,
        )
        if proc.stdout is None:
            raise OSError("no stdout pipe from zstd")
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):
            zst_line_count += chunk.count(b"\n")
        proc.stdout.close()
        rc = proc.wait()
        if rc != 0:
            raise subprocess.CalledProcessError(rc, [zstd_bin, "-dc", compressed_path])
    except (OSError, subprocess.CalledProcessError) as exc:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_VERIFY_ZST_COUNT_FAIL path=%s err=%s", ledger_path, exc,
        )
        try:
            os.unlink(compressed_path)
        except OSError:
            pass
        # Do NOT delete raw on verify failure; keep it for operator inspection
        return

    if zst_line_count != raw_line_count:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_VERIFY_MISMATCH path=%s raw_lines=%d zst_lines=%d",
            ledger_path, raw_line_count, zst_line_count,
        )
        try:
            os.unlink(compressed_path)
        except OSError:
            pass
        return

    # Verify passed: delete raw
    try:
        os.unlink(ledger_path)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_DELETE_RAW_FAIL path=%s err=%s", ledger_path, exc,
        )
        try:
            os.unlink(compressed_path)
        except OSError:
            pass
        return

    # Publish the verified segment as a numbered history (<base>.1.zst), the
    # same convention recorder_retention.py uses; older numbered segments
    # shift up by one so the newest stays at .1. Without this rename the
    # segment stayed named .zst.tmp and the prune below never matched it, so
    # nothing was ever retained (measured: no .zst after a rotation).
    try:
        existing = []
        for name in os.listdir(os.path.dirname(ledger_path) or "."):
            if not name.startswith(os.path.basename(ledger_path) + "."):
                continue
            rest = name[len(os.path.basename(ledger_path)) + 1:]
            if rest[:-4].isdigit() and rest.endswith(".zst"):
                existing.append(int(rest[:-4]))
        for idx in sorted(existing, reverse=True):
            os.rename(ledger_path + "." + str(idx) + ".zst",
                      ledger_path + "." + str(idx + 1) + ".zst")
        os.rename(compressed_path, ledger_path + ".1.zst")
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "LATENCY_RETAIN_PUBLISH_FAIL path=%s err=%s", compressed_path, exc,
        )

    # Prune old segments beyond keep_segments
    if keep_segments > 0:
        ledger_dir = os.path.dirname(ledger_path) or "."
        base_name = os.path.basename(ledger_path)
        zst_segments = []
        try:
            for name in os.listdir(ledger_dir):
                if not name.startswith(base_name + "."):
                    continue
                rest = name[len(base_name) + 1:]
                if not rest.endswith(".zst"):
                    continue
                num_str = rest[:-4]
                if not num_str.isdigit():
                    continue
                idx = int(num_str)
                if idx >= 1:
                    zst_segments.append((idx, os.path.join(ledger_dir, name)))
        except OSError:
            pass
        # Segments are numbered newest=.1 (older numbers grow), so the
        # highest indices are the oldest: a reverse sort puts the oldest
        # first and everything beyond the newest keep_segments must go.
        zst_segments.sort(key=lambda x: x[0], reverse=True)
        if len(zst_segments) > keep_segments:
            for idx, zst_path in zst_segments[:-keep_segments]:
                try:
                    os.unlink(zst_path)
                except OSError as exc:
                    logging.getLogger(__name__).warning(
                        "LATENCY_RETAIN_PRUNE_FAIL path=%s err=%s", zst_path, exc,
                    )
