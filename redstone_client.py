"""
redstone_client.py - read-only REST client for the RedStone price gateway.

Replaces coinbase_client.py (2026-12-04, operator direction): Coinbase's
Advanced Trade signed read returns HTTP 401 venue-side with the ES256 signing
proven correct offline, so the key authorisation is an operator-only unblock;
the RedStone oracle gateway serves the same BTC/ETH/SOL reference prices.

Provenance (fetched 2026-12-04):
- https://github.com/redstone-finance/redstone-api README + docs/HTTP_API.md:
  the classic endpoint GET https://api.redstone.finance/prices with query
  params symbol=<SYM>&provider=redstone&limit=1, response a LIST of price
  objects {symbol, provider, value, timestamp, permawebTx, source} (the npm
  package sends no auth header at all).
- The classic host is decommissioned on this host's view (DNS has no A
  record), and RedStone now serves prices through an authenticated gateway;
  binance_feed._redstone_ws_loop already authenticates there with an
  `x-api-key` header (wss://gateway.redstone.finance/ws), so this REST client
  uses the same scheme against the gateway host.

Credential precedence mirrors polymarket_us_client / coinbase_client: config
knob (config.REDSTONE_API_KEY) -> os.environ -> the Bitwarden mirror at
~/.secrets/bw (redstone_api_key.json) -> "" (then a fail-closed error that
names the knob and the file to create; it never contains a credential).

Read-only by construction: this module exposes no order-placement,
order-cancel or order-edit method and only ever issues GET; tests/
test_redstone_client.py asserts both, and that no write verb appears in the
source.
"""

import json
import logging
import os
import stat
from pathlib import Path
from urllib.parse import urlencode

import requests

import config

log = logging.getLogger(__name__)

# The authenticated gateway host, same host the repo's RedStone WS feed uses
# (binance_feed._redstone_ws_loop). Precedence: config.REDSTONE_BASE_URL ->
# env REDSTONE_BASE_URL -> this default.
DEFAULT_BASE_URL = "https://api.gateway.redstone.finance"
BASE_URL = os.environ.get("REDSTONE_BASE_URL", DEFAULT_BASE_URL)

# Classic HTTP API params (docs/HTTP_API.md): provider=redstone, limit=1.
DEFAULT_PROVIDER = "redstone"

# Bitwarden secure-note mirror, the same convention polymarket_us_client uses.
_BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
_BW_API_KEY_FILE = _BW_DIR / "redstone_api_key.json"

# shortcut: the REST path on the authenticated gateway is documented only by
# the classic /prices path (docs/HTTP_API.md) plus the WS auth scheme; it was
# NOT verified against a live key because no RedStone credential exists on
# this host. Override with REDSTONE_BASE_URL when the operator supplies the
# gateway's real REST URL.


class RedstoneAuthError(RuntimeError):
    """401/403 from the gateway: the key cannot authenticate."""


def _read_mirror_value(path: Path) -> str:
    """Read a Bitwarden-mirror JSON file's 'value' field, or "" if unusable."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Redstone credential file %s", path)
            return ""
        data = json.loads(path.read_text())
        return data.get("value", "") or ""
    except (json.JSONDecodeError, OSError):
        return ""


def _load_credential(config_value: str, env_name: str, bw_file: Path) -> str:
    """Resolve one credential: config knob -> env -> BW mirror -> "". Never logs the value."""
    if config_value:
        return config_value
    env_value = os.environ.get(env_name, "")
    if env_value:
        return env_value
    if bw_file.exists():
        return _read_mirror_value(bw_file)
    return ""


def parse_prices(data, symbol: str = "") -> list:
    """Normalise a gateway response into a list of price dicts.

    Accepts the two documented shapes: a LIST of price objects (latest/single,
    docs/HTTP_API.md) or a {symbol: price-object} MAP (all-prices). An empty or
    unknown shape returns [] - missing data means no price, never a guess.
    """
    if isinstance(data, list):
        items = [d for d in data if isinstance(d, dict)]
    elif isinstance(data, dict):
        values = [v for v in data.values() if isinstance(v, dict)]
        items = values
    else:
        return []
    if symbol:
        wanted = symbol.upper()
        items = [d for d in items
                 if str(d.get("symbol", "")).upper() == wanted]
    return items


class RedstoneClient:
    """Read-only client for the RedStone price gateway (x-api-key auth)."""

    def __init__(self, api_key: str = "", base_url: str = ""):
        self.base_url = base_url or getattr(
            config, "REDSTONE_BASE_URL", "") or BASE_URL
        self._api_key = api_key
        self.session = requests.Session()

    # -- Credentials ----------------------------------------------------------

    def _credentials(self) -> str:
        """Resolve the gateway key, raising ONE clear error if missing.

        The error names the config knob and the mirror file to create; it
        never contains a credential value.
        """
        if not self._api_key:
            self._api_key = _load_credential(
                getattr(config, "REDSTONE_API_KEY", ""), "REDSTONE_API_KEY",
                _BW_API_KEY_FILE)
        if not self._api_key:
            raise RuntimeError(
                "No RedStone gateway API key found. Set REDSTONE_API_KEY in env "
                "(or config.REDSTONE_API_KEY), or write the key to the Bitwarden "
                "mirror ~/.secrets/bw/redstone_api_key.json as "
                "{\"value\": \"<redstone-gateway-api-key>\"} (chmod 600).")
        return self._api_key

    # -- Requests -------------------------------------------------------------

    def _get(self, path: str, params: dict) -> object:
        """x-api-key authenticated GET; returns parsed JSON or raises."""
        api_key = self._credentials()
        url = f"{self.base_url.rstrip('/')}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        resp = self.session.get(
            url, headers={"x-api-key": api_key}, timeout=10)
        return self._handle(resp, f"GET {path}")

    def _handle(self, resp, what: str) -> object:
        if resp.status_code in (401, 403):
            raise RedstoneAuthError(f"{resp.status_code} {what}: authentication failed")
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"{resp.status_code} {what}: non-JSON response") from None
        if resp.status_code != 200:
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("error") or data.get("message") or "")
            raise RuntimeError(f"{resp.status_code} {what}: {detail or 'request failed'}")
        return data

    # -- Read-only endpoints --------------------------------------------------

    def get_prices(self, symbols=None, limit: int = 1) -> list:
        """GET /prices - latest reference prices for one or many symbols.

        symbols: a single symbol ("BTC"), a list (["BTC", "ETH"]) or None
        (every supported token). Read-only.
        """
        if symbols is None:
            query = None
        elif isinstance(symbols, str):
            query = symbols.upper()
        else:
            query = ",".join(s.upper() for s in symbols)
        params = {"provider": DEFAULT_PROVIDER, "limit": limit}
        if query is not None:
            if len(query.split(",")) == 1:
                params["symbol"] = query
            else:
                params["symbols"] = query
        data = self._get("/prices", params)
        if isinstance(symbols, str):
            return parse_prices(data, symbols)
        return parse_prices(data)

    def get_price(self, symbol: str) -> dict:
        """Latest price object for one symbol, or {} when unavailable.

        Never invents a price: a missing or unparseable response is {} and
        the caller must treat that as no data.
        """
        items = self.get_prices(symbol, limit=1)
        if not items:
            return {}
        newest = max(items, key=lambda d: d.get("timestamp") or 0)
        if "value" not in newest or "timestamp" not in newest:
            return {}
        return newest