"""
coinbase_reference.py - Coinbase as the reference/oracle anchor (BRTI-constituent).

Why Coinbase and not RedStone (measured 2026-12-05 from us-phoenix-1):
* RedStone is unreachable here at every layer: its public hosts CNAME to
  CloudFront and cloudfront.net does not resolve; api.gateway.redstone.finance
  resolves and completes TCP but its TLS handshake is killed mid-flight; no API
  key exists. scripts/redstone_probe.py reports 0/3 usable endpoints.
* KXBTC15M settles on CF Benchmarks BRTI, whose constituent list (v13.7,
  Aug-2026) is Bitstamp, Coinbase, Kraken, Gemini, LMAX, Bullish, Crypto.com.
  Coinbase IS a constituent; Binance is NOT, so a Coinbase print is closer to
  the settlement reference than an aggregating oracle or a non-constituent
  exchange.

What needs credentials: nothing on the reference path. Coinbase Exchange /
Advanced Trade MARKET DATA is public, and the WS (wss://advanced-trade-ws.coinbase.com,
already wired in coinbase_feed.py) needs no key. Credentials are only needed
for the account/order path, which dry-run does not use. Measured here: the
key pair in ~/.secrets/bw authenticates on api-sandbox.coinbase.com
(GET /api/v3/brokerage/accounts, HTTP 200) but answers 401 on production
api.coinbase.com - they are sandbox-only keys, so the authenticated surface is
verified but NOT usable for live. Never assume prod auth.

Credential resolution follows the house pattern exactly (binance_us_client /
redstone_client): config knob -> env -> ~/.secrets/bw mirror -> "" and one error
that NAMES the variable/file. A key value is never logged, raised or stored.

Threading: nothing here blocks the trading hot path. The anchor reads the
coinbase_feed WS cache (a dict lookup plus a clock read); the guard is a pure
function of two prices and their ages.
"""

import base64
import json
import logging
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import config
from redstone_feed import DEFAULT_MAX_FUTURE_SKEW_MS, TickValidator

log = logging.getLogger(__name__)

# The public market-data surface, measured reachable from this host:
#   api.exchange.coinbase.com/products/BTC-USD/ticker  200, p50 27ms (n=10)
#   wss://advanced-trade-ws.coinbase.com  ticker  connect p50 362ms, first
#   ticker message p50 438ms (n=3)
COINBASE_WS_HOST = "advanced-trade-ws.coinbase.com"
COINBASE_REST_HOST = "api.exchange.coinbase.com"
# Authenticated Advanced Trade base. Sandbox is where our measured key pair
# works; production is 401 with these keys (see module docstring).
COINBASE_API_BASE_URL = os.environ.get(
    "COINBASE_API_BASE_URL", "https://api-sandbox.coinbase.com")

# Anti-spoof divergence guard: the fast feed (Binance.US micro-price) may not
# disagree with the Coinbase reference by more than this. 15bps is the
# directive's threshold; it is read from env so an operator can tune it without
# a config-loader edit.
DIVERGENCE_MAX_BPS = float(os.environ.get("REFERENCE_DIVERGENCE_MAX_BPS", "15"))
# A reference tick older than this is stale: the guard cannot validate with it.
REFERENCE_MAX_AGE_SECONDS = float(os.environ.get("REFERENCE_MAX_AGE_SECONDS", "1.0"))

# Bitwarden secure-note mirror, the same convention binance_us_client uses.
_BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
_BW_API_KEY_FILE = _BW_DIR / "coinbase_api_key.json"
_BW_PRIVATE_KEY_FILE = _BW_DIR / "coinbase_private_key.json"


class CoinbaseConfigError(RuntimeError):
    """A required Coinbase credential is missing; the message NAMES the file."""


def _read_mirror_value(path: Path) -> str:
    """Read a Bitwarden-mirror JSON file's 'value' field, or "" if unusable."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Coinbase credential file %s", path)
            return ""
        data = json.loads(path.read_text())
        return (data.get("value") or "").strip()
    except (json.JSONDecodeError, OSError):
        return ""


def _read_credential_file(path: Path, label: str) -> str:
    """Read a *_FILE knob: a Bitwarden-mirror JSON {"value": ...} or a raw PEM."""
    if not path.exists():
        raise CoinbaseConfigError(
            f"Coinbase {label} file {path} does not exist. Set the knob to a "
            "real path, or set the env variable, or write the value to the "
            f"Bitwarden mirror {_BW_DIR} as {{\"value\": \"<{label}>\"}}.")
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise CoinbaseConfigError(
                f"Refusing insecure Coinbase {label} file {path}: group/other "
                "bits are set (chmod 600).")
    except CoinbaseConfigError:
        raise
    except OSError as exc:
        raise CoinbaseConfigError(
            f"Coinbase {label} file {path} is unreadable: {type(exc).__name__}"
        ) from None
    text = path.read_text().strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise CoinbaseConfigError(
                f"Coinbase {label} file {path} is not valid JSON") from None
        value = (data.get("value") or "").strip()
        if not value:
            raise CoinbaseConfigError(
                f"Coinbase {label} file {path} has an empty 'value' field")
        return value
    return text


def _load_credential(config_knob: str, env_name: str, bw_file: Path,
                     label: str) -> str:
    """config knob (a path) -> env (a literal) -> BW mirror. Never logs the value."""
    knob = (config_knob or "").strip()
    if knob:
        return _read_credential_file(Path(knob), label)
    env_value = os.environ.get(env_name, "").strip()
    if env_value:
        return env_value
    if bw_file.exists():
        return _read_mirror_value(bw_file)
    raise CoinbaseConfigError(
        f"No Coinbase {label} found. Set {env_name} in env, or write it to the "
        f"Bitwarden mirror {bw_file} as {{\"value\": \"<{label}>\"}}.")


def _load_signer(private_value: str) -> object:
    """Build an Ed25519 signer from the mirror value. Raises on a bad shape.

    Measured shape (2026-12-05): ~/.secrets/bw/coinbase_private_key.json holds
    a base64 64-byte blob whose FIRST 32 bytes are the Ed25519 seed (the last 32
    are the public key). A PEM is also accepted for a future prod key.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    if "BEGIN" in private_value:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        key = load_pem_private_key(private_value.encode(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise CoinbaseConfigError(
                "Coinbase private key is not Ed25519; Advanced Trade requires ES256.")
        return key
    try:
        blob = base64.b64decode(private_value + "=" * (-len(private_value) % 4),
                                validate=True)
    except Exception as exc:
        raise CoinbaseConfigError(
            "Coinbase private key is neither a PEM nor base64: "
            + type(exc).__name__) from None
    if len(blob) not in (32, 64):
        raise CoinbaseConfigError(
            f"Coinbase private key decodes to {len(blob)} bytes; expected 32 "
            "(seed) or 64 (seed+public).")
    return Ed25519PrivateKey.from_private_bytes(blob[:32])


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@dataclass(frozen=True)
class CoinbaseCredentials:
    """A resolved key name + Ed25519 signer. The key value is never in repr()."""
    key_name: str
    _signer: object

    def __repr__(self) -> str:  # dataclass does not override a hand-written one
        return "CoinbaseCredentials(key_name='***REDACTED***')"

    def bearer_token(self, method: str, path: str, host: Optional[str] = None) -> str:
        """One short-lived ES256 JWT for a single (method, path) request.

        Same payload shape Coinbase documents for Advanced Trade: kid in the
        header, the request URI bound into the claims, 120s expiry.
        """
        host = host or COINBASE_API_BASE_URL.split("//", 1)[-1].rstrip("/")
        uri = f"{method.upper()} {host}{path}"
        header = {"typ": "JWT", "alg": "ES256", "kid": self.key_name}
        now = int(time.time())
        payload = {"sub": self.key_name, "iss": "coinbase-cloud",
                   "nbf": now, "exp": now + 120, "aud": ["brokerage"], "uri": uri}
        segment = (_b64url(json.dumps(header, separators=(",", ":")).encode())
                   + "." +
                   _b64url(json.dumps(payload, separators=(",", ":")).encode()))
        return segment + "." + _b64url(self._signer.sign(segment.encode()))


def load_credentials() -> CoinbaseCredentials:
    """Resolve the Coinbase credentials by reference; raise naming the missing file."""
    key_name = _load_credential(
        config.COINBASE_API_KEY_FILE, "COINBASE_API_KEY_FILE",
        _BW_API_KEY_FILE, "API key name")
    if not key_name:
        raise CoinbaseConfigError(
            f"Coinbase API key file {config.COINBASE_API_KEY_FILE} resolved empty. "
            "Set COINBASE_API_KEY_FILE, or write the key name to the Bitwarden "
            f"mirror {_BW_API_KEY_FILE} as {{\"value\": \"<key name>\"}}.")
    private_value = _load_credential(
        config.COINBASE_PRIVATE_KEY_FILE, "COINBASE_PRIVATE_KEY_FILE",
        _BW_PRIVATE_KEY_FILE, "private key")
    if not private_value:
        raise CoinbaseConfigError(
            f"Coinbase private key file {config.COINBASE_PRIVATE_KEY_FILE} "
            "resolved empty. Set COINBASE_PRIVATE_KEY_FILE, or write the key to "
            f"the Bitwarden mirror {_BW_PRIVATE_KEY_FILE} as "
            "{\"value\": \"<base64 seed>\"}.")
    return CoinbaseCredentials(key_name=key_name,
                               _signer=_load_signer(private_value))


# -- Anti-spoof divergence guard -----------------------------------------------


@dataclass(frozen=True)
class Divergence:
    """One guard verdict. blocked=True means the fast price is not usable."""
    fast: Optional[float]
    reference: Optional[float]
    bps: Optional[float]
    blocked: bool
    reason: str


def check_divergence(fast: Optional[float], reference: Optional[float],
                      fast_age_seconds: Optional[float] = None,
                      reference_age_seconds: Optional[float] = None,
                      max_bps: float = DIVERGENCE_MAX_BPS,
                      max_age_seconds: float = REFERENCE_MAX_AGE_SECONDS) -> Divergence:
    """Compare the fast feed (Binance.US micro-price) against Coinbase.

    Stale or missing data blocks, per the project's real-data rule: a missing
    reference is a no-data outcome (no fill), never a pass. A divergence over
    max_bps blocks the FAST price: either it is being spoofed or the two venues
    genuinely disagree, and in both cases the fast number must not price a trade.
    """
    if reference is None:
        return Divergence(fast, None, None, True, "reference_missing")
    if reference_age_seconds is not None and reference_age_seconds > max_age_seconds:
        return Divergence(fast, reference, None, True, "reference_stale")
    if fast is None:
        return Divergence(None, reference, None, True, "fast_missing")
    if fast_age_seconds is not None and fast_age_seconds > max_age_seconds:
        return Divergence(fast, reference, None, True, "fast_stale")
    bps = abs(fast - reference) / reference * 10_000.0
    if bps > max_bps:
        return Divergence(fast, reference, bps, True, "divergence_exceeds_threshold")
    return Divergence(fast, reference, bps, False, "within_threshold")


# -- The anchor read path -------------------------------------------------------


def ensure_reference_stream(symbols=None) -> None:
    """Start the Coinbase WS ticker stream once (idempotent, daemon thread).

    Called at startup, never on the hot path. coinbase_feed keeps its own price
    cache, so this does not share state with the Binance.US stream.
    """
    import coinbase_feed
    coinbase_feed.start_ws_streams(symbols)


def read_pair(symbol: str = "BTC") -> Tuple[Optional[float], Optional[float],
                                            Optional[float], Optional[float]]:
    """(fast_price, fast_age, reference_price, reference_age) for the guard.

    fast = the Binance.US micro-price from binance_feed's WS cache; reference =
    the Coinbase WS ticker, which binance_feed streams on its own socket and
    now caches under its OWN venue key (binance_feed._ws_key, landed 2026-12-05
    for Beta audit item 3). One shared key would make the reference overwrite
    the fast price, and the guard would compare a venue against itself: a
    spoofed fast feed would read as zero divergence. The keying is what makes
    this pair two different prices.
    """
    import binance_feed
    fast_price, fast_age = binance_feed.spot_with_age(symbol, venue="binance")
    ref_price, ref_age = binance_feed.spot_with_age(symbol, venue="coinbase")
    return fast_price, fast_age, ref_price, ref_age


def guard_pair(symbol: str = "BTC",
               max_bps: float = DIVERGENCE_MAX_BPS,
               max_age_seconds: float = REFERENCE_MAX_AGE_SECONDS) -> Divergence:
    """Read both feeds and run the guard. The one call the entry path needs."""
    fast, fast_age, ref, ref_age = read_pair(symbol)
    return check_divergence(fast, ref, fast_age, ref_age, max_bps, max_age_seconds)


def anchor_price(symbol: str = "BTC") -> Optional[float]:
    """The degraded-path reference anchor: the Coinbase tick, or None.

    None means no fresh Coinbase price; the caller must treat that as no data.
    The tick is ingested through the shared redstone_feed.TickValidator, so the
    ingress TTL, future-skew and monotonic rules (with per-symbol stale counters)
    apply to the Coinbase anchor too - one rule engine for both venues.
    """
    import coinbase_feed
    price, age = coinbase_feed.spot_with_age(symbol)
    if price is None or age is None:
        return None
    now_ms = int(time.time() * 1000)
    _ANCHOR.process_tick(symbol, price, now_ms - int(age * 1000))
    return _ANCHOR.fresh_price(symbol)


# The anchor's validator: the three rules with per-symbol counters. TTL comes
# from REFERENCE_MAX_AGE_SECONDS so one knob governs both the guard and the
# anchor; future-skew keeps the directive default.
_ANCHOR = TickValidator(
    symbols=("BTC", "ETH", "SOL", "XRP", "DOGE"),
    max_staleness_ms=int(REFERENCE_MAX_AGE_SECONDS * 1000),
    max_future_skew_ms=DEFAULT_MAX_FUTURE_SKEW_MS,
    clock=lambda: int(time.time() * 1000))


def anchor_stats() -> dict:
    """Per-symbol drop counters for the anchor, for telemetry/diagnostics."""
    return {
        "stale": dict(_ANCHOR.stale_drop_counts),
        "future_skew": dict(_ANCHOR.future_skew_drop_counts),
        "out_of_order": dict(_ANCHOR.out_of_order_drop_counts),
    }