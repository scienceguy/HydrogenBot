"""
coinbase_client.py - read-only authenticated REST client for Coinbase Advanced Trade.

Signature spec implemented: the CURRENT Coinbase Developer Platform API-key
flow, NOT the legacy CB-ACCESS-KEY/CB-ACCESS-SIGN/CB-ACCESS-TIMESTAMP HMAC
headers. Verified 2026-12-04 against
https://docs.cdp.coinbase.com/coinbase-app/authentication-authorization/api-key-authentication.md
and https://docs.cdp.coinbase.com/coinbase-app/advanced-trade-apis/rest-api.md :
private Advanced Trade methods send a per-request ES256 JWT (ECDSA P-256) as
`Authorization: Bearer`, claims sub=key name, iss="cdp", nbf=now, exp=now+120,
uri="<METHOD> <host><path>", header kid=key name plus a random nonce. Keys are
created with signature algorithm ECDSA (ES256); Ed25519 is NOT supported by
these APIs. The key name has the form organizations/<org>/apiKeys/<id>.

Credential precedence mirrors polymarket_us_client: config knob
(COINBASE_API_KEY / COINBASE_API_SECRET) -> os.environ -> the Bitwarden mirror
at ~/.secrets/bw (coinbase_api_key.json, coinbase_private_key.json) -> "".

Read-only by construction: this module exposes no order-placement,
order-cancel or order-edit method, and tests/test_coinbase_client.py asserts
that no such public name ever appears. An operator creating the key should
grant view-only permission; live orders remain an operator-gated action
outside this repo path.
"""

import base64
import json
import logging
import os
import secrets
import stat
import time
from pathlib import Path
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

import config

log = logging.getLogger(__name__)

BASE_URL = "https://api.coinbase.com/api/v3/brokerage"
JWT_TTL_SECONDS = 120

# Bitwarden secure-note mirror, the same convention polymarket_us_client uses.
_BW_DIR = Path(os.environ.get("BW_DIR", str(Path.home() / ".secrets/bw")))
_BW_API_KEY_FILE = _BW_DIR / "coinbase_api_key.json"
_BW_PRIVATE_KEY_FILE = _BW_DIR / "coinbase_private_key.json"


class CoinbaseAuthError(RuntimeError):
    """401/403 from the venue: the key cannot authenticate."""


def _read_mirror_value(path: Path) -> str:
    """Read a Bitwarden-mirror JSON file's 'value' field, or "" if unusable."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            log.warning("Refusing insecure Coinbase credential file %s", path)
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


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def build_jwt(key_name: str, private_key, method: str, path: str, host: str,
              now: int = None) -> str:
    """ES256 JWT for one request, per the CDP API-key spec.

    `private_key` is a loaded cryptography EC P-256 key; the ES256 JOSE
    signature is the raw R||S concatenation, so the DER signature is split.
    """
    if now is None:
        now = int(time.time())
    header = {"alg": "ES256", "typ": "JWT", "kid": key_name, "nonce": secrets.token_hex(32)}
    payload = {
        "sub": key_name,
        "iss": "cdp",
        "nbf": now,
        "exp": now + JWT_TTL_SECONDS,
        "uri": f"{method} {host}{path}",
    }
    segments = [
        _b64url(json.dumps(header, separators=(",", ":"), sort_keys=True).encode()),
        _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()),
    ]
    signing_input = ".".join(segments).encode()
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    segments.append(_b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big")))
    return ".".join(segments)


class CoinbaseClient:
    """Read-only signed client for the Coinbase Advanced Trade REST API."""

    def __init__(self, api_key: str = "", api_secret: str = ""):
        self.base_url = BASE_URL
        self.host = "api.coinbase.com"
        self._api_key = api_key
        self._api_secret = api_secret
        self._private_key = None
        self.session = requests.Session()

    # -- Credentials ----------------------------------------------------------

    def _credentials(self) -> tuple:
        """Resolve (key_name, private_key), raising ONE clear error if missing.

        The error names the config knob; it never contains a credential value.
        """
        if not self._api_key:
            self._api_key = _load_credential(
                config.COINBASE_API_KEY, "COINBASE_API_KEY",
                _BW_API_KEY_FILE)
        if not self._api_secret and self._private_key is None:
            self._api_secret = _load_credential(
                config.COINBASE_API_SECRET, "COINBASE_API_SECRET",
                _BW_PRIVATE_KEY_FILE)
        if not self._api_key:
            raise RuntimeError(
                "No Coinbase API key name found. Set COINBASE_API_KEY in env, or "
                "write the key name to the Bitwarden mirror "
                "~/.secrets/bw/coinbase_api_key.json as "
                "{\"value\": \"organizations/<org>/apiKeys/<id>\"}.")
        if self._private_key is None:
            if not self._api_secret:
                raise RuntimeError(
                    "No Coinbase API private key found. Set COINBASE_API_SECRET in "
                    "env, or write the EC private key to the Bitwarden mirror "
                    "~/.secrets/bw/coinbase_private_key.json.")
            self._private_key = self._parse_private_key(self._api_secret)
        return self._api_key, self._private_key

    # -- Requests ---------------------------------------------------------

    @staticmethod
    def _parse_private_key(material: str):
        """Accept the two shapes Coinbase hands out, or fail with one clear error.

        1. an EC PRIVATE KEY PEM (the docs' snippet form);
        2. bare base64 key material: either a 32-byte P-256 scalar or a
           64-byte blob whose first 32 bytes are the scalar - the format of
           the downloaded CDP API-key file, which is what the Bitwarden mirror
           coinbase_private_key.json holds on this host (verified 2026-12-04).
        """
        text = material.strip()
        if text.startswith("-----"):
            try:
                key = serialization.load_pem_private_key(
                    text.encode(), password=None)
            except Exception:
                key = None
            if isinstance(key, ec.EllipticCurvePrivateKey):
                return key
        else:
            try:
                raw = base64.b64decode(text, validate=True)
            except Exception:
                raw = b""
            if len(raw) in (32, 64):
                candidate = ec.derive_private_key(
                    int.from_bytes(raw[:32], "big"), ec.SECP256R1())
                return candidate
        raise RuntimeError(
            "COINBASE_API_SECRET (or the Bitwarden mirror "
            "coinbase_private_key.json) does not hold a parseable EC private key "
            "(PEM or base64 32-byte P-256 scalar). Coinbase App APIs require an "
            "ES256/ECDSA key.")

    def _get(self, path: str, params: dict) -> dict:
        """JWT-signed GET; returns parsed JSON or raises on venue error."""
        key_name, private_key = self._credentials()
        url = self.base_url + path
        if params:
            url = f"{url}?{urlencode(params)}"
        token = build_jwt(key_name, private_key, "GET", path, self.host)
        resp = self.session.get(
            url, headers={"Authorization": f"Bearer {token}"}, timeout=10)
        return self._handle(resp, f"GET {path}")

    def _handle(self, resp, what: str) -> dict:
        if resp.status_code in (401, 403):
            raise CoinbaseAuthError(f"{resp.status_code} {what}: authentication failed")
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"{resp.status_code} {what}: non-JSON response") from None
        if resp.status_code != 200:
            detail = ""
            if isinstance(data, dict):
                err = data.get("error") or {}
                detail = err.get("message", "") if isinstance(err, dict) else ""
            raise RuntimeError(f"{resp.status_code} {what}: {detail or 'request failed'}")
        return data

    # -- Read-only endpoints --------------------------------------------------

    def get_accounts(self, limit: int = 250) -> list:
        """GET /accounts - the account's holdings. Read-only."""
        data = self._get("/accounts", {"limit": limit})
        return data.get("accounts", [])

    def list_orders(self, product_id: str = "", limit: int = 100) -> list:
        """GET /orders/historical/batch - order history. Read-only.

        The docs' list-orders path is /orders/historical/batch; there is no
        documented GET /api/v3/brokerage/orders.
        """
        params = {"limit": limit}
        if product_id:
            params["product_id"] = product_id
        data = self._get("/orders/historical/batch", params)
        return data.get("orders", [])

    def list_fills(self, product_id: str = "", limit: int = 100) -> list:
        """GET /orders/historical/fills - own fills. Read-only."""
        params = {"limit": limit}
        if product_id:
            params["product_id"] = product_id
        data = self._get("/orders/historical/fills", params)
        return data.get("fills", [])