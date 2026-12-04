"""
binance_us_client.py - read-only authenticated REST client for Binance.us.

Signature spec implemented: system-generated Exchange API keys, HMAC-SHA256
over the percent-encoded total params (query string concatenated with body),
signature appended as the `signature` parameter, API key in the `X-MBX-APIKEY`
header. Verified against the official docs at https://docs.binance.us
("Signature Authentication", updated 9/1/2026): the payload MUST be
percent-encoded BEFORE the signature is computed, else the venue answers
-1022 INVALID_SIGNATURE. Timestamp is ms-epoch, recvWindow defaults to 5000.

Credential precedence mirrors polymarket_us_client: config knob
(BINANCE_US_API_KEY / BINANCE_US_API_SECRET) -> os.environ -> the Bitwarden
mirror at ~/.secrets/bw (binance_api.json, binance_secret_key.json) -> "".

Read-only by construction: this module exposes no order-placement,
order-cancel or order-replace method, and tests/test_binance_us_client.py
asserts that no such public name ever appears. Live orders remain an
operator-gated action outside this repo path.
"""

import hashlib
import hmac
import json
import logging
import os
import stat
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import requests

import config

log = logging.getLogger(__name__)

BASE_URL = "https://api.binance.us"
RECV_WINDOW_MS = 5000

# Bitwarden secure-note mirror, the same convention polymarket_us_client uses.
_BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
_BW_API_KEY_FILE = _BW_DIR / "binance_api.json"
_BW_SECRET_KEY_FILE = _BW_DIR / "binance_secret_key.json"


class BinanceUSAuthError(RuntimeError):
    """401/403 from the venue: the key cannot authenticate."""


def _read_mirror_value(path: Path) -> str:
    """Read a Bitwarden-mirror JSON file's 'value' field, or "" if unusable."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Binance.us credential file %s", path)
            return ""
        data = json.loads(path.read_text())
        return data.get("value", "") or ""
    except (json.JSONDecodeError, OSError):
        return ""


def _load_credential(config_value: str, env_name: str, bw_file: Path) -> str:
    """Resolve one credential: config knob -> env -> BW mirror -> "".

    Never logs the resolved value.
    """
    if config_value:
        return config_value
    env_value = os.environ.get(env_name, "")
    if env_value:
        return env_value
    if bw_file.exists():
        return _read_mirror_value(bw_file)
    return ""


class BinanceUSClient:
    """Read-only signed client for the Binance.us v3 REST API."""

    def __init__(self, api_key: str = "", api_secret: str = ""):
        self.base_url = BASE_URL
        self._api_key = api_key
        self._api_secret = api_secret
        self.session = requests.Session()

    # -- Credentials ----------------------------------------------------------

    def _credentials(self) -> tuple:
        """Resolve (api_key, api_secret), raising ONE clear error if missing.

        The error names the config knob; it never contains a credential value.
        """
        if not self._api_key:
            self._api_key = _load_credential(
                config.BINANCE_US_API_KEY, "BINANCE_US_API_KEY",
                _BW_API_KEY_FILE)
        if not self._api_secret:
            self._api_secret = _load_credential(
                config.BINANCE_US_API_SECRET, "BINANCE_US_API_SECRET",
                _BW_SECRET_KEY_FILE)
        if not self._api_key:
            raise RuntimeError(
                "No Binance.us API key found. Set BINANCE_US_API_KEY in env, or "
                "write the key to the Bitwarden mirror "
                "~/.secrets/bw/binance_api.json as {\"value\": \"<api key>\"}.")
        if not self._api_secret:
            raise RuntimeError(
                "No Binance.us API secret found. Set BINANCE_US_API_SECRET in env, "
                "or write the secret to the Bitwarden mirror "
                "~/.secrets/bw/binance_secret_key.json as "
                "{\"value\": \"<api secret>\"}.")
        return self._api_key, self._api_secret

    # -- Signing --------------------------------------------------------------

    def signed_params(self, params: dict) -> dict:
        """Percent-encode params, then HMAC-SHA256 them, then append signature.

        Order matters per the venue spec: encode first, sign the encoded string,
        then append &signature. Signing before encoding is rejected with
        -1022 INVALID_SIGNATURE.
        """
        api_key, api_secret = self._credentials()
        total = urlencode(params, quote_via=quote)
        signature = hmac.new(
            api_secret.encode(), total.encode(), hashlib.sha256
        ).hexdigest()
        return {**params, "signature": signature}

    # -- Requests -------------------------------------------------------------

    def _get(self, path: str, params: dict) -> dict:
        """Signed GET; returns parsed JSON or raises on venue error.

        The URL is assembled from the exact percent-encoded string that was
        signed, so the signature on the wire always covers the bytes sent
        (requests' own encoder must not be able to re-encode differently).
        """
        api_key, _ = self._credentials()
        signed = self.signed_params(params)
        url = f"{self.base_url}{path}?{urlencode(signed, quote_via=quote)}"
        resp = self.session.get(url, headers={"X-MBX-APIKEY": api_key}, timeout=10)
        return self._handle(resp, f"GET {path}")

    def _handle(self, resp, what: str) -> dict:
        if resp.status_code in (401, 403):
            raise BinanceUSAuthError(f"{resp.status_code} {what}: authentication failed")
        try:
            data = resp.json()
        except ValueError:
            data = {"code": resp.status_code, "msg": resp.text[:200]}
        if resp.status_code != 200:
            msg = data.get("msg", resp.text[:200]) if isinstance(data, dict) else resp.text[:200]
            raise RuntimeError(f"{resp.status_code} {what}: {msg}")
        return data

    # -- Read-only endpoints --------------------------------------------------

    def get_account(self) -> dict:
        """GET /api/v3/account - balances and permissions. Read-only."""
        params = {
            "timestamp": int(time.time() * 1000),
            "recvWindow": RECV_WINDOW_MS,
        }
        return self._get("/api/v3/account", params)

    def get_open_orders(self, symbol: str = "") -> list:
        """GET /api/v3/openOrders - resting orders. Read-only."""
        params = {
            "timestamp": int(time.time() * 1000),
            "recvWindow": RECV_WINDOW_MS,
        }
        if symbol:
            params["symbol"] = symbol
        return self._get("/api/v3/openOrders", params)

    def get_my_trades(self, symbol: str = "", limit: int = 500) -> list:
        """GET /api/v3/myTrades - own fills. Read-only."""
        params = {
            "timestamp": int(time.time() * 1000),
            "recvWindow": RECV_WINDOW_MS,
            "limit": limit,
        }
        if symbol:
            params["symbol"] = symbol
        return self._get("/api/v3/myTrades", params)

    def get_exchange_info(self, symbol: str = "") -> dict:
        """GET /api/v3/exchangeInfo - public, unsigned, tradable-symbol discovery."""
        params = {}
        if symbol:
            params["symbol"] = symbol
        resp = self.session.get(
            self.base_url + "/api/v3/exchangeInfo", params=params, timeout=10)
        return self._handle(resp, "GET /api/v3/exchangeInfo")

    def tradable_symbols(self, quotes=("USD", "USDT")) -> list:
        """TRADING spot symbols whose quote asset is in `quotes` (dry-run discovery)."""
        info = self.get_exchange_info()
        want = {q.upper() for q in quotes}
        return sorted(
            s["symbol"] for s in info.get("symbols", [])
            if s.get("status") == "TRADING"
            and s.get("quoteAsset", "").upper() in want
        )