"""
redstone_feed.py - RedStone oracle feed client: authenticated Pull Gateway
(HTTP, x-api-key) plus Live WebSocket, with primary/fallback failover, strict
client-side rate limits and three-layer tick validation.

Adapted from the operator directive
(/tmp/opencode/uploads/8f57a050746db/redstone-opencode-directive.md). Section 7
of that directive is a reference implementation, NOT a paste target: this module
follows the repo's existing conventions instead.

Repo conventions kept (and why):
* Credentials resolve exactly like redstone_client.py / polymarket_us_client.py
  (config knob -> env -> ~/.secrets/bw mirror -> ""), and a missing credential
  raises ONE error that NAMES the variable/file to set. A key value is never
  logged, raised, or stored: mask_secret() plus redact() scrub every string that
  reaches a log or an exception message.
* No new dependencies. HTTP pull uses the already-required `requests` on a
  daemon thread, exactly like binance_feed's feeder threads, so nothing blocks
  the trading hot path. The WS loop is asyncio over `websockets` (already in
  requirements.txt), mirroring binance_feed._redstone_ws_loop.
* Unreachable gateway -> ONE warning with the reason, then the caller uses the
  existing REST path binance_feed.composite_price() (which already lists the
  keyless public RedStone cache among its fallback venues). No second,
  parallel fallback mechanism is invented here.
* No hardcoded URL and no hardcoded key: every endpoint comes from env
  (REDSTONE_PRIMARY_GATEWAY_URL / REDSTONE_PRIMARY_API_KEY /
  REDSTONE_FALLBACK_GATEWAY_URL / REDSTONE_FALLBACK_API_KEY /
  REDSTONE_WS_URL / REDSTONE_FALLBACK_WS_URL). config.py is NOT touched - this
  loader reads os.environ directly so an operator can change the feed without a
  config-loader (money-path-adjacent) edit.

Measured network reality on this host (2026-12-05, scripts/redstone_probe.py):
api.redstone.finance and gateway.redstone.finance are CloudFront CNAMEs and
cloudfront.net does not resolve here; api.gateway.redstone.finance (Vercel)
resolves and completes TCP but the TLS handshake is killed mid-flight. So this
client is correct and offline-tested but cannot reach the venue from this host
until the operator supplies a reachable gateway and a credential.

Off-thread by construction: RedstoneFeedClient owns at most one daemon thread
(the HTTP pull loop) and one asyncio task (the WS loop). Neither is ever joined
on the hot path.

Usage from the trader (startup only; nothing here blocks the trading loop):

    from redstone_feed import startup_gate
    plan = startup_gate(require_auth=config.REDSTONE_ENABLED, fail_fast=False)
    if plan.degraded:
        pass  # the reference anchor is COINBASE (plan.fallback_anchor), not
              # composite_price: see coinbase_reference.anchor_price
    else:
        feed = RedstoneFeedClient(symbols=["BTC", "ETH"], ...)
        feed.start_pull_loop()   # daemon thread, one batched request per 1.1s
        feed.start_ws_loop()     # daemon asyncio loop, one multiplexed socket
        # then, on the hot path: feed.get_fresh_price("BTC")
"""

import asyncio
import json
import logging
import os
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests

log = logging.getLogger(__name__)

# -- Env var names (directive section 2). Values live in env/secret files only.
ENV_PRIMARY_GATEWAY_URL = "REDSTONE_PRIMARY_GATEWAY_URL"
ENV_PRIMARY_API_KEY = "REDSTONE_PRIMARY_API_KEY"
ENV_FALLBACK_GATEWAY_URL = "REDSTONE_FALLBACK_GATEWAY_URL"
ENV_FALLBACK_API_KEY = "REDSTONE_FALLBACK_API_KEY"
ENV_WS_URL = "REDSTONE_WS_URL"
ENV_FALLBACK_WS_URL = "REDSTONE_FALLBACK_WS_URL"

# Directive section 4: HTTP max 1 req/sec per key, so poll strictly above 1.0s.
HTTP_MIN_INTERVAL_SEC = 1.05
HTTP_POLL_INTERVAL_SEC = 1.1
HTTP_TIMEOUT_SEC = 3.0

# Directive section 4: WS max 30 concurrent connections per key. This client
# opens exactly ONE multiplexed connection and shares it, so it is always
# compliant with the cap; the constant documents the ceiling for reviewers.
WS_MAX_CONNECTIONS_PER_KEY = 30
# Directive section 4: max 1 outbound msg/sec, hard burst cap 20. We send
# exactly one batched subscribe payload per connection, so we never approach it.
WS_MSG_PER_SEC = 1
WS_MSG_BURST_CAP = 20
WS_MAX_ITEMS_PER_SUBSCRIBE = 50

# Directive section 3: exponential backoff 100ms base, 5s cap, with jitter.
BACKOFF_BASE_SEC = 0.1
BACKOFF_CAP_SEC = 5.0
BACKOFF_JITTER_SEC = 0.15
# Directive section 3: rotate to the fallback endpoint after 3 consecutive
# handshake failures, and not before.
HANDSHAKE_FAILURES_BEFORE_ROTATE = 3

# Directive section 5 defaults (reference implementation's values).
DEFAULT_MAX_STALENESS_MS = 1500
DEFAULT_MAX_FUTURE_SKEW_MS = 500

# Directive section 4's target symbol universe (batched, one comma-joined query).
DEFAULT_SYMBOLS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "XAU", "XAG",
                   "XPT", "XPD", "WTI", "BRENT", "NATGAS", "COPPER")

# Bitwarden secure-note mirror, the same convention redstone_client uses.
BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
BW_PRIMARY_KEY_FILE = BW_DIR / "redstone_primary_api_key.json"
BW_FALLBACK_KEY_FILE = BW_DIR / "redstone_fallback_api_key.json"

_MASK = "***REDACTED***"


class RedstoneConfigError(RuntimeError):
    """A required RedStone env var is missing; the message NAMES the variable."""


class RedstoneUnreachable(RuntimeError):
    """Every configured RedStone endpoint failed for one request/connect."""


def mask_secret(value: str) -> str:
    """Full redaction. Never reveal any part of a credential in a log line."""
    return _MASK if (value or "").strip() else "[unset]"


def redact(text: str, secrets: Tuple[str, ...] = ()) -> str:
    """Replace every known secret value in text with the mask.

    Defence in depth: exception strings from a socket library can echo request
    headers, so a caller that must log an error passes the live keys here rather
    than trusting that its own format string was clean.
    """
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in out:
            out = out.replace(secret, _MASK)
    return out


def _env(name: str) -> str:
    """Stripped env value, "" when unset/blank. Read at call time, not import."""
    return os.environ.get(name, "").strip()


def _read_mirror_value(path: Path) -> str:
    """Read a Bitwarden-mirror JSON file's 'value' field, or "" if unusable."""
    import stat
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Redstone credential file %s", path)
            return ""
        data = json.loads(path.read_text())
        return (data.get("value") or "").strip()
    except (json.JSONDecodeError, OSError):
        return ""


def resolve_key(config_value: str, env_name: str, bw_file: Path) -> str:
    """config knob -> env -> BW mirror -> "". Mirrors redstone_client exactly."""
    if config_value:
        return config_value.strip()
    env_value = _env(env_name)
    if env_value:
        return env_value
    if bw_file.exists():
        return _read_mirror_value(bw_file)
    return ""


@dataclass(frozen=True)
class EndPoint:
    """One (gateway_url, api_key, ws_url) triple, primary or fallback."""
    label: str
    gateway_url: str
    api_key: str
    ws_url: str = ""


@dataclass
class TickState:
    """Latest accepted tick for one symbol."""
    price: float
    timestamp_ms: int
    received_at_ms: int


class TickValidator:
    """The directive's section-5 three-layer tick validation, venue-agnostic.

    RedStone and the Coinbase reference anchor share this one implementation so
    a divergence between venues can never be a divergence between rule engines:

    1. Ingress TTL: drop when now - timestamp > max_staleness_ms.
    2. Future-skew guard: drop when age_ms < -max_future_skew_ms.
    3. Monotonic ordering: drop when timestamp < latest accepted timestamp.

    Read-time expiry lives in fresh_price(): a frozen stream serves None, never
    a price. Every drop increments its per-symbol counter for telemetry.
    """

    def __init__(self, symbols=(), max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS,
                 max_future_skew_ms: int = DEFAULT_MAX_FUTURE_SKEW_MS,
                 clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 on_price_update: Optional[Callable[[str, float, int, int], None]] = None):
        self.max_staleness_ms = int(max_staleness_ms)
        self.max_future_skew_ms = int(max_future_skew_ms)
        self._clock = clock
        self.on_price_update = on_price_update or (lambda *a: None)
        self.latest_ticks: Dict[str, TickState] = {}
        self.stale_drop_counts: Dict[str, int] = {str(s).upper(): 0 for s in symbols}
        self.future_skew_drop_counts: Dict[str, int] = {str(s).upper(): 0 for s in symbols}
        self.out_of_order_drop_counts: Dict[str, int] = {str(s).upper(): 0 for s in symbols}

    def process_tick(self, symbol: str, price: float, timestamp_ms: int) -> bool:
        """Three-layer validation. True = accepted, False = dropped."""
        sym = str(symbol).upper()
        now_ms = self._clock()
        age_ms = now_ms - int(timestamp_ms)

        if age_ms > self.max_staleness_ms:
            self.stale_drop_counts[sym] = self.stale_drop_counts.get(sym, 0) + 1
            log.debug("STALE_DROP [%s]: age_ms=%d > ttl=%d (drops=%d)", sym,
                      age_ms, self.max_staleness_ms, self.stale_drop_counts[sym])
            return False

        if age_ms < -self.max_future_skew_ms:
            self.future_skew_drop_counts[sym] = (
                self.future_skew_drop_counts.get(sym, 0) + 1)
            log.warning("FUTURE_SKEW_DROP [%s]: age_ms=%d < -%d (drops=%d)", sym,
                        age_ms, self.max_future_skew_ms,
                        self.future_skew_drop_counts[sym])
            return False

        prev = self.latest_ticks.get(sym)
        if prev is not None and int(timestamp_ms) < prev.timestamp_ms:
            self.out_of_order_drop_counts[sym] = (
                self.out_of_order_drop_counts.get(sym, 0) + 1)
            log.debug("OUT_OF_ORDER_DROP [%s]: ts=%d < latest=%d (drops=%d)", sym,
                      int(timestamp_ms), prev.timestamp_ms,
                      self.out_of_order_drop_counts[sym])
            return False

        self.latest_ticks[sym] = TickState(
            price=float(price),
            timestamp_ms=int(timestamp_ms),
            received_at_ms=now_ms,
        )
        self.on_price_update(sym, float(price), int(timestamp_ms), age_ms)
        return True

    def fresh_price(self, symbol: str) -> Optional[float]:
        """Read-time expiry: a frozen stream cannot serve a stale price."""
        sym = str(symbol).upper()
        state = self.latest_ticks.get(sym)
        if state is None:
            return None
        if (self._clock() - state.timestamp_ms) > self.max_staleness_ms:
            return None
        return state.price


@dataclass
class FeedPlan:
    """The recorded outcome of the startup validation gate (directive section 2).

    mode is one of "authenticated", "degraded" or "disabled". The gate never
    stays silent: a degraded plan carries the exact missing variable names and
    is logged once at WARNING, so an operator can see the feed is on the
    fallback path rather than guessing from absent prices.
    """
    mode: str
    missing: Tuple[str, ...] = ()
    endpoints: Tuple[EndPoint, ...] = ()
    degrade_reason: str = ""
    # Where spot input lands when the plan is degraded. "coinbase" since the
    # 2026-12-05 operator directive: RedStone is unreachable from this host and
    # Coinbase is a CF BRTI constituent, so it is the closer reference anchor.
    fallback_anchor: str = ""

    @property
    def authenticated(self) -> bool:
        return self.mode == "authenticated"

    @property
    def degraded(self) -> bool:
        return self.mode == "degraded"


def load_endpoints(env: Optional[Dict[str, str]] = None) -> List[EndPoint]:
    """Build the primary/fallback endpoint list from env (+ BW mirror for keys).

    Returns [] when no primary pair is configured - the caller decides between
    fail-fast and degrade, it is not this function's job to guess.
    """
    env = os.environ if env is None else env

    def get(name: str) -> str:
        return str(env.get(name, "") or "").strip()

    def mirror_key(env_name: str, bw_file: Path) -> str:
        key = get(env_name)
        if key:
            return key
        return _read_mirror_value(bw_file) if bw_file.exists() else ""

    primary_url = get(ENV_PRIMARY_GATEWAY_URL)
    primary_key = mirror_key(ENV_PRIMARY_API_KEY, BW_PRIMARY_KEY_FILE)
    endpoints: List[EndPoint] = []
    if primary_url and primary_key:
        endpoints.append(EndPoint(
            label="primary",
            gateway_url=primary_url.rstrip("/"),
            api_key=primary_key,
            ws_url=get(ENV_WS_URL),
        ))
    fallback_url = get(ENV_FALLBACK_GATEWAY_URL)
    fallback_key = mirror_key(ENV_FALLBACK_API_KEY, BW_FALLBACK_KEY_FILE)
    if endpoints and fallback_url and fallback_key:
        # The fallback is a failover target for the primary, never a standalone
        # feed: a fallback-only config is a mis-configuration, not a downgrade.
        endpoints.append(EndPoint(
            label="fallback",
            gateway_url=fallback_url.rstrip("/"),
            api_key=fallback_key,
            ws_url=(get(ENV_FALLBACK_WS_URL) or get(ENV_WS_URL)),
        ))
    return endpoints


def startup_gate(require_auth: bool = True, fail_fast: bool = True,
                 env: Optional[Dict[str, str]] = None) -> FeedPlan:
    """Directive section 2 startup validation gate. The trader calls this once.

    If live WS or authenticated pull is enabled (require_auth=True) and
    REDSTONE_PRIMARY_API_KEY / REDSTONE_PRIMARY_GATEWAY_URL are empty:
      * fail_fast=True  -> RedstoneConfigError NAMING the missing variables.
      * fail_fast=False -> a "degraded" plan with a WARNING naming them, and
        plan.fallback_anchor = "coinbase": the anchor becomes Coinbase (a CF
        BRTI settlement constituent), not the composite REST median.
    Either way the choice is recorded in the returned FeedPlan and in the log -
    never silent.
    """
    env = os.environ if env is None else env
    endpoints = load_endpoints(env)
    if not require_auth:
        return FeedPlan(mode="disabled", endpoints=())

    if endpoints:
        return FeedPlan(mode="authenticated", endpoints=tuple(endpoints))

    missing: List[str] = []
    if not env.get(ENV_PRIMARY_GATEWAY_URL, "").strip():
        missing.append(ENV_PRIMARY_GATEWAY_URL)
    if not env.get(ENV_PRIMARY_API_KEY, "").strip():
        missing.append(ENV_PRIMARY_API_KEY)
    reason = (
        "RedStone feed DEGRADED: the reference/oracle anchor is now COINBASE, "
        "not composite_price. What it fell back to: coinbase (a CF BRTI "
        "settlement constituent). Why: DNS - RedStone's public hosts CNAME to "
        "CloudFront and cloudfront.net does not resolve on this host; TLS - "
        "api.gateway.redstone.finance resolves but its handshake is killed "
        "mid-flight; KEY - no reachable API key is present"
        + ("" if missing else " (this call also lacked it)") + ": "
        + ", ".join(missing) + " not set.")
    if fail_fast:
        raise RedstoneConfigError(
            "RedStone authenticated feed enabled but " + " and ".join(missing)
            + " are empty. Set them in env (see the directive's section 2), or "
              "call redstone_feed.startup_gate(require_auth=False) to run on the "
              "COINBASE reference anchor (coinbase_reference.anchor_price).")
    log.warning("%s", reason)
    return FeedPlan(mode="degraded", missing=tuple(missing), degrade_reason=reason,
                    fallback_anchor="coinbase")


def _to_float(value) -> Optional[float]:
    """float(value) or None. Garbage payloads are skipped, never guessed at."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


def _to_int(value, default: int) -> int:
    """int(value) or the default. A missing timestamp is not a zero timestamp."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _iter_price_items(data) -> Tuple[str, dict]:
    """Yield (symbol, payload) from both documented gateway shapes.

    A {symbol: price-object} MAP (all-prices) or a LIST of price objects (each
    carrying its own "symbol"). Malformed entries are skipped by the caller.
    Adapted from redstone_client.parse_prices, which needs the symbol up front.
    """
    if isinstance(data, dict):
        for sym, payload in data.items():
            if isinstance(payload, dict) and "value" in payload:
                yield str(sym).upper(), payload
    elif isinstance(data, list):
        for payload in data:
            if isinstance(payload, dict) and payload.get("symbol"):
                yield str(payload["symbol"]).upper(), payload


class HttpThrottle:
    """Directive section 4: at least HTTP_MIN_INTERVAL_SEC between requests.

    The clock and the sleep are injectable so a test asserts the requested delay
    instead of burning 1.05s of wall time. Thread-safe: the pull thread and any
    caller share one reservation window.
    """

    def __init__(self, min_interval_sec: float = HTTP_MIN_INTERVAL_SEC,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.min_interval_sec = max(HTTP_MIN_INTERVAL_SEC, float(min_interval_sec))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last: Optional[float] = None

    def wait_time(self) -> float:
        """Reserve the next slot; return the seconds the caller must sleep."""
        with self._lock:
            now = self._clock()
            if self._last is None:
                self._last = now
                return 0.0
            delay = self.min_interval_sec - (now - self._last)
            if delay > 0.0:
                self._last = now + delay
                return delay
            self._last = now
            return 0.0

    def acquire(self) -> float:
        """Reserve and, if needed, sleep. Returns the delay actually slept."""
        delay = self.wait_time()
        if delay > 0.0:
            self._sleep(delay)
        return delay


class RedstoneFeedClient:
    """Authenticated RedStone Pull Gateway + Live WebSocket client.

    One client owns at most one daemon thread (HTTP pull) and one asyncio task
    (WS). Neither is joined on the hot path: the trading path only ever calls
    get_fresh_price(), which is a dict lookup plus a clock read.
    """

    def __init__(
        self,
        symbols: Optional[List[str]] = None,
        on_price_update: Optional[Callable[[str, float, int, int], None]] = None,
        max_staleness_ms: int = DEFAULT_MAX_STALENESS_MS,
        max_future_skew_ms: int = DEFAULT_MAX_FUTURE_SKEW_MS,
        endpoints: Optional[List[EndPoint]] = None,
        session: Optional[requests.Session] = None,
        throttle: Optional[HttpThrottle] = None,
        connect: Optional[Callable[..., object]] = None,
        clock: Callable[[], int] = lambda: int(time.time() * 1000),
        async_sleep: Callable[[float], object] = asyncio.sleep,
        backoff_base_sec: float = BACKOFF_BASE_SEC,
        backoff_cap_sec: float = BACKOFF_CAP_SEC,
    ):
        self.symbols = [str(s).upper() for s in (symbols or DEFAULT_SYMBOLS)]
        self.on_price_update = on_price_update or (lambda *a: None)
        self.max_staleness_ms = int(max_staleness_ms)
        self.max_future_skew_ms = int(max_future_skew_ms)
        self.endpoints = list(endpoints) if endpoints is not None else load_endpoints()
        self._session = session or requests.Session()
        self.throttle = throttle or HttpThrottle()
        self._connect = connect
        self._clock = clock
        self._async_sleep = async_sleep
        self._backoff_base_sec = float(backoff_base_sec)
        self._backoff_cap_sec = float(backoff_cap_sec)

        self._active_idx = 0
        self._running = False
        self._unreachable_logged = set()

        # The three-layer validation is shared with the Coinbase reference
        # anchor (coinbase_reference.TickValidator is this class) so both
        # venues are judged by one rule engine. The dicts are shared by
        # reference with the validator, not copied.
        self._ticks = TickValidator(
            symbols=self.symbols,
            max_staleness_ms=self.max_staleness_ms,
            max_future_skew_ms=self.max_future_skew_ms,
            clock=clock,
            on_price_update=self.on_price_update,
        )
        self.latest_ticks = self._ticks.latest_ticks
        self.stale_drop_counts = self._ticks.stale_drop_counts
        self.future_skew_drop_counts = self._ticks.future_skew_drop_counts
        self.out_of_order_drop_counts = self._ticks.out_of_order_drop_counts
        self.unreachable_reasons: Dict[str, int] = {}

    # -- Endpoints ------------------------------------------------------------

    @property
    def active_endpoint(self) -> EndPoint:
        if not self.endpoints:
            raise RedstoneConfigError(
                "No RedStone endpoint configured: set "
                + ENV_PRIMARY_GATEWAY_URL + " and " + ENV_PRIMARY_API_KEY
                + " (see redstone_feed.startup_gate).")
        return self.endpoints[self._active_idx]

    def _secrets(self) -> Tuple[str, ...]:
        """Live credential values, for redact() only. Never logged."""
        return tuple(ep.api_key for ep in self.endpoints if ep.api_key)

    def _rotate_endpoint(self) -> None:
        if len(self.endpoints) > 1:
            self._active_idx = (self._active_idx + 1) % len(self.endpoints)
            log.warning("Rotated RedStone endpoint to %s",
                        self.active_endpoint.label)
        else:
            log.warning("RedStone endpoint rotation requested but no fallback "
                        "endpoint is configured (%s)", self.active_endpoint.label)

    def _backoff_seconds(self, failures: int) -> float:
        """Exponential backoff with jitter: 100ms base, 5s cap (directive s3)."""
        step = min(failures, 6)
        delay = min(self._backoff_cap_sec, self._backoff_base_sec * (2 ** step))
        return delay + random.uniform(0.0, BACKOFF_JITTER_SEC)

    def _note_unreachable(self, reason: str) -> None:
        """ONE warning per distinct reason; further repeats are counted only.

        The anchor is COINBASE (a CF BRTI constituent, measured reachable from
        this host), served by coinbase_reference.anchor_price(); the trader falls
        back to that instead of the composite REST median. This client's job is
        to make the degradation visible instead of silently returning None.
        """
        reason = redact(reason, self._secrets())
        self.unreachable_reasons[reason] = self.unreachable_reasons.get(reason, 0) + 1
        if reason not in self._unreachable_logged:
            self._unreachable_logged.add(reason)
            log.warning(
                "RedStone gateway unreachable (%s) - the reference anchor is "
                "COINBASE (coinbase_reference.anchor_price), a BRTI constituent; "
                "repeats of this reason are counted, not re-logged", reason)

    def composite_fallback(self, symbol: str = "BTC") -> Optional[float]:
        """Degraded spot input: the repo's existing REST composite path."""
        try:
            import binance_feed
        except Exception as exc:  # pragma: no cover - repo invariant
            log.error("composite fallback import failed: %s", type(exc).__name__)
            return None
        return binance_feed.composite_price(symbol)

    # -- Tick validation (directive section 5) ---------------------------------

    def process_tick(self, symbol: str, price: float, timestamp_ms: int) -> bool:
        """Three-layer validation. True = accepted, False = dropped."""
        return self._ticks.process_tick(symbol, price, timestamp_ms)

    def get_fresh_price(self, symbol: str) -> Optional[float]:
        """Read-time expiry: a frozen stream cannot serve a stale price."""
        return self._ticks.fresh_price(symbol)

    def get_price(self, symbol: str) -> Optional[float]:
        """Alias the trading path reads; None means 'no data', never a guess."""
        return self.get_fresh_price(symbol)

    # -- HTTP pull gateway -----------------------------------------------------

    def pull_once(self) -> Dict[str, float]:
        """One batched HTTP pull: ALL target symbols in a single request.

        Returns {symbol: price} for the ticks accepted this call. Raises
        RedstoneUnreachable when every configured endpoint failed.
        """
        query = ",".join(self.symbols)
        params = {"symbols": query, "provider": "redstone", "limit": 1}
        accepted: Dict[str, float] = {}
        last_reason = "no endpoint attempted"

        for _ in range(max(1, len(self.endpoints))):
            ep = self.active_endpoint
            headers = {"x-api-key": ep.api_key, "Accept": "application/json"}
            try:
                self.throttle.acquire()
                resp = self._session.get(
                    f"{ep.gateway_url}/prices", params=params, headers=headers,
                    timeout=HTTP_TIMEOUT_SEC)
                if resp.status_code == 200:
                    self._ingest_http_payload(resp.json(), accepted)
                    return accepted
                last_reason = f"HTTP {resp.status_code} from {ep.label} endpoint"
                log.warning("RedStone pull failed: %s", last_reason)
            except requests.RequestException as exc:
                last_reason = (f"HTTP pull on {ep.label} endpoint: "
                               + type(exc).__name__)
                self._note_unreachable(
                    f"HTTP pull on {ep.label} endpoint: " + redact(
                        type(exc).__name__ + ": " + str(exc), self._secrets()))
            except ValueError as exc:
                last_reason = f"non-JSON response from {ep.label} endpoint"
                log.warning("RedStone pull failed: %s (%s)", last_reason,
                            type(exc).__name__)
            self._rotate_endpoint()

        raise RedstoneUnreachable(
            "All RedStone HTTP gateways failed; " + last_reason
            + " - use the REST composite_price() path instead.")

    def _ingest_http_payload(self, data, accepted: Dict[str, float]) -> None:
        """Feed every price item in one batched response through the gates."""
        now_ms = self._clock()
        for sym, payload in _iter_price_items(data):
            price = _to_float(payload.get("value"))
            if price is None:
                continue
            timestamp_ms = _to_int(payload.get("timestamp"), now_ms)
            if self.process_tick(sym, price, timestamp_ms):
                accepted[sym] = price

    def pull_loop(self, max_iterations: Optional[int] = None) -> None:
        """Blocking pull loop. Run it on a daemon thread, never on the hot path."""
        self._running = True
        iterations = 0
        while self._running:
            try:
                self.pull_once()
            except RedstoneUnreachable as exc:
                self._note_unreachable(str(exc))
            except RedstoneConfigError:
                raise
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return

    def start_pull_loop(self) -> Optional[threading.Thread]:
        """Start the pull loop on a daemon thread; None when unusable."""
        if not self.endpoints:
            self._note_unreachable(
                "no endpoint configured: set " + ENV_PRIMARY_GATEWAY_URL
                + " and " + ENV_PRIMARY_API_KEY)
            return None
        thread = threading.Thread(target=self.pull_loop, name="redstone-pull",
                                  daemon=True)
        thread.start()
        log.info("RedStone HTTP pull loop started (%d symbols batched)",
                 len(self.symbols))
        return thread

    # -- Live WebSocket --------------------------------------------------------

    async def run_ws(self, max_attempts: Optional[int] = None) -> None:
        """One multiplexed WS connection, batched subscribe, failover.

        primary -> fallback rotation happens only after
        HANDSHAKE_FAILURES_BEFORE_ROTATE consecutive handshake failures, and
        every failure backs off exponentially with jitter.
        """
        if self._connect is None:
            import websockets
            self._connect = websockets.connect
        self._running = True
        consecutive_failures = 0
        attempts = 0

        while self._running:
            ep = self.active_endpoint
            if not ep.ws_url:
                raise RedstoneConfigError(
                    ENV_WS_URL + " is not configured for WebSocket mode "
                    "(active endpoint: " + ep.label + ")")
            headers = {"x-api-key": ep.api_key}
            try:
                async with self._connect(
                    ep.ws_url,
                    additional_headers=headers,
                    ping_interval=15,
                    ping_timeout=10,
                    close_timeout=5,
                ) as ws:
                    consecutive_failures = 0
                    log.info("RedStone WS connected: %s (%s)", ep.ws_url, ep.label)
                    await self._send_batched_subscribe(ws)
                    async for raw in ws:
                        if not self._running:
                            break
                        self.handle_ws_message(raw)
                    return
            except Exception as exc:
                consecutive_failures += 1
                attempts += 1
                self._note_unreachable(
                    f"WS on {ep.label} endpoint: " + redact(
                        type(exc).__name__ + ": " + str(exc), self._secrets()))
                if consecutive_failures >= HANDSHAKE_FAILURES_BEFORE_ROTATE:
                    self._rotate_endpoint()
                    consecutive_failures = 0
                if max_attempts is not None and attempts >= max_attempts:
                    return
                await self._async_sleep(self._backoff_seconds(consecutive_failures))

    async def _send_batched_subscribe(self, ws) -> None:
        """ONE outbound message per connection: every symbol in one payload."""
        items = [{"feedId": s, "type": "price",
                  "dataServiceId": "redstone-primary-prod"}
                 for s in self.symbols[:WS_MAX_ITEMS_PER_SUBSCRIBE]]
        await ws.send(json.dumps({"op": "subscribe", "items": items}))

    def handle_ws_message(self, raw_msg: str) -> None:
        """Parse one frame. A malformed frame is dropped, never fatal."""
        try:
            msg = json.loads(raw_msg)
        except (ValueError, TypeError):
            log.debug("Malformed RedStone WS frame ignored (unparseable)")
            return
        if not isinstance(msg, dict):
            log.debug("Malformed RedStone WS frame ignored (not an object)")
            return
        now_ms = self._clock()
        items = []
        if msg.get("type") == "price" and msg.get("dataPackageId"):
            items.append((str(msg["dataPackageId"]), msg))
        data = msg.get("data")
        if isinstance(data, dict):
            for sym, payload in data.items():
                if isinstance(payload, dict) and "value" in payload:
                    items.append((str(sym), payload))
        for sym, payload in items:
            price = _to_float(payload.get("value"))
            if price is None:
                continue
            timestamp_ms = _to_int(payload.get("timestamp"), now_ms)
            self.process_tick(sym, price, timestamp_ms)

    def start_ws_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """Run run_ws() on a dedicated loop in a daemon thread.

        Returns None (with one warning) when there is nothing to connect to, so
        a caller can degrade to composite_price() without a traceback.
        """
        if not self.active_endpoint_ws_configured():
            self._note_unreachable(
                "no WebSocket URL configured: set " + ENV_WS_URL)
            return None

        def _runner():
            try:
                asyncio.run(self.run_ws())
            except RedstoneConfigError as exc:
                self._note_unreachable(str(exc))
            except Exception as exc:
                self._note_unreachable("WS loop stopped: " + redact(
                    type(exc).__name__ + ": " + str(exc), self._secrets()))

        thread = threading.Thread(target=_runner, name="redstone-ws", daemon=True)
        thread.start()
        log.info("RedStone WebSocket loop started (%s)",
                 self.active_endpoint.ws_url)
        return thread

    def active_endpoint_ws_configured(self) -> bool:
        try:
            return bool(self.active_endpoint.ws_url)
        except RedstoneConfigError:
            return False

    def stop(self) -> None:
        """Signal both loops to exit at the next safe boundary."""
        self._running = False

    def stats(self) -> Dict[str, int]:
        """Drop counters for telemetry and gate-starvation diagnostics."""
        return {
            "stale_drops": sum(self.stale_drop_counts.values()),
            "future_skew_drops": sum(self.future_skew_drop_counts.values()),
            "out_of_order_drops": sum(self.out_of_order_drop_counts.values()),
            "unreachable_events": sum(self.unreachable_reasons.values()),
            "tracked_symbols": len(self.latest_ticks),
        }


