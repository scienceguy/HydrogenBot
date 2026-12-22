#!/usr/bin/env bash
# scripts/install_cmdty_stack.sh
# Self-contained, atomic, idempotent bootstrap installer for the HydrogenBot
# 15m commodity spot-oracle stack (Pyth Network Hermes v2 + dry-run Yahoo
# futures proxy fallback).
#
# Usage:
#   sudo bash scripts/install_cmdty_stack.sh
#
# Optional env overrides:
#   BASE_DIR=/home/ubuntu/hydrogenbot   Install target directory
#   RUN_USER=ubuntu                     Service owner user
#   RUN_GROUP=ubuntu                    Service owner group
#   DATA_DIR=/var/lib/hydrogenbot       Runtime snapshot/state directory
#   LOG_DIR=/var/log/hydrogenbot        Runtime log directory
#   ENV_DIR=/etc/hydrogenbot            Env file directory (zero secrets baked in)
#   SKIP_SYSTEM=0                       Set 1 to skip /etc writes & systemctl
#   NO_ACTIVATE=0                       Set 1 to install units without starting them
#   SKIP_VERIFY=0                       Set 1 to skip verify_cmdty_15m.sh at the end

set -euo pipefail
IFS=$'\n\t'

BASE_DIR="${BASE_DIR:-/home/ubuntu/hydrogenbot}"
RUN_USER="${RUN_USER:-ubuntu}"
RUN_GROUP="${RUN_GROUP:-ubuntu}"
DATA_DIR="${DATA_DIR:-/var/lib/hydrogenbot}"
LOG_DIR="${LOG_DIR:-/var/log/hydrogenbot}"
ENV_DIR="${ENV_DIR:-/etc/hydrogenbot}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
SYSCTL_FILE="${SYSCTL_FILE:-/etc/sysctl.d/90-hydrogenbot-cmdty.conf}"
LOGROTATE_FILE="${LOGROTATE_FILE:-/etc/logrotate.d/hydrogenbot-cmdty}"
SKIP_SYSTEM="${SKIP_SYSTEM:-0}"
NO_ACTIVATE="${NO_ACTIVATE:-0}"
SKIP_VERIFY="${SKIP_VERIFY:-0}"

log() { printf '[install_cmdty_stack] %s\n' "$*"; }
die() { printf '[install_cmdty_stack] ERROR: %s\n' "$*" >&2; exit 1; }

# Atomic file writer: writes stdin to a temp file in the destination directory,
# sets mode (and optional owner), then atomically renames into place.
write_atomic() {
  local dest="$1"
  local mode="$2"
  local owner="${3:-}"
  local dir tmp
  dir="$(dirname "$dest")"
  mkdir -p "$dir"
  tmp="$(mktemp "${dir}/.$(basename "$dest").tmp.XXXXXX")"
  cat > "$tmp"
  chmod "$mode" "$tmp"
  if [[ -n "$owner" && "$EUID" -eq 0 ]]; then
    chown "$owner" "$tmp"
  fi
  mv -f "$tmp" "$dest"
}

if [[ "$SKIP_SYSTEM" != "1" && "$EUID" -ne 0 ]]; then
  die "Run as root (sudo) to write systemd/sysctl/logrotate configs, or set SKIP_SYSTEM=1."
fi

OWNER_SPEC=""
if [[ "$EUID" -eq 0 ]] && id "$RUN_USER" >/dev/null 2>&1; then
  OWNER_SPEC="${RUN_USER}:${RUN_GROUP}"
fi

log "Installing commodity stack to ${BASE_DIR}"
mkdir -p \
  "${BASE_DIR}/cmdty_stack" \
  "${BASE_DIR}/tests" \
  "${BASE_DIR}/benchmarks" \
  "${BASE_DIR}/scripts" \
  "${DATA_DIR}" \
  "${LOG_DIR}"

if [[ -n "$OWNER_SPEC" ]]; then
  chown "$OWNER_SPEC" "$BASE_DIR" "${BASE_DIR}/cmdty_stack" "${BASE_DIR}/tests" \
    "${BASE_DIR}/benchmarks" "${BASE_DIR}/scripts" "$DATA_DIR" "$LOG_DIR"
fi
chmod 0755 "$BASE_DIR" "${BASE_DIR}/cmdty_stack" "${BASE_DIR}/tests" \
  "${BASE_DIR}/benchmarks" "${BASE_DIR}/scripts"
chmod 0750 "$DATA_DIR" "$LOG_DIR"

# ---------------------------------------------------------------------------
# 1. Python package: cmdty_stack/
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/cmdty_stack/__init__.py" 0644 "$OWNER_SPEC" <<'EOF'
"""HydrogenBot 15m commodity spot-oracle package."""

from .oracle import CommodityOracle, SpotQuote, DEFAULT_SYMBOLS
from .pyth_feed import PythHermesClient
from .yahoo_proxy import YahooFuturesProxy

__all__ = [
    "CommodityOracle",
    "DEFAULT_SYMBOLS",
    "PythHermesClient",
    "SpotQuote",
    "YahooFuturesProxy",
]
EOF

write_atomic "${BASE_DIR}/cmdty_stack/pyth_feed.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Pyth Network Hermes v2 client for commodity/metal spot feeds.

Discovery endpoint (no auth required):
    GET https://pyth.dourolabs.app/hermes/v2/price_feeds

Latest price update endpoint (API key required):
    GET https://pyth.dourolabs.app/hermes/v2/updates/price/latest?ids[]=<ID>&parsed=true
    Header: Authorization: Bearer $PYTH_API_KEY

All failures (HTTP 401/4xx/5xx, timeout, malformed payload, stale publish_time,
or excessive confidence interval) fail closed and return None.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("cmdty_stack.pyth")

DEFAULT_BASE_URL = "https://pyth.dourolabs.app/hermes/v2"

# Canonical symbol aliases used across HydrogenBot / Kalshi / Poly US.
PYTH_SYMBOL_QUERIES: Dict[str, Tuple[str, ...]] = {
    "SILVER": ("XAG/USD", "SILVER"),
    "WTI": ("WTI/USD", "USOIL", "CL"),
    "CRUDE": ("WTI/USD", "USOIL", "CL"),
    "NATGAS": ("NG/USD", "NATGAS", "NATURALGAS"),
    "BRENT": ("BRENT", "UKOIL"),
    "COPPER": ("COPPER", "HG"),
    "PLATINUM": ("XPT/USD", "PLATINUM"),
}


@dataclass(frozen=True)
class PythPrice:
    symbol: str
    feed_id: str
    price: float
    conf: float
    publish_time: int
    age_s: float
    source: str = "pyth_hermes_v2"
    futures_proxy: bool = False


def decode_parsed_entry(
    symbol: str,
    entry: dict,
    *,
    now_ts: Optional[float] = None,
    max_age_s: float = 30.0,
    max_conf_pct: float = 0.015,
) -> Optional[PythPrice]:
    """Decode a single Pyth Hermes `parsed[]` entry with strict fail-closed checks."""
    now = time.time() if now_ts is None else now_ts
    try:
        feed_id = str(entry.get("id", "")).strip()
        p_obj = entry["price"]
        raw_price = int(p_obj["price"])
        raw_conf = int(p_obj["conf"])
        expo = int(p_obj["expo"])
        publish_time = int(p_obj["publish_time"])
    except (KeyError, TypeError, ValueError):
        return None

    scale = 10.0 ** expo
    price = raw_price * scale
    conf = abs(raw_conf) * scale
    if price <= 0.0:
        return None

    age_s = max(0.0, now - float(publish_time))
    if age_s > max_age_s:
        log.warning("pyth stale quote symbol=%s age_s=%.2f > max_age_s=%.2f", symbol, age_s, max_age_s)
        return None
    if (conf / price) > max_conf_pct:
        log.warning(
            "pyth wide conf symbol=%s conf_pct=%.4f > max_conf_pct=%.4f",
            symbol,
            conf / price,
            max_conf_pct,
        )
        return None

    return PythPrice(
        symbol=symbol,
        feed_id=feed_id,
        price=price,
        conf=conf,
        publish_time=publish_time,
        age_s=age_s,
    )


class PythHermesClient:
    """Thin stdlib-only Pyth Hermes v2 client with short TTL caching."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 5.0,
        ttl_s: float = 15.0,
        max_age_s: float = 30.0,
        max_conf_pct: float = 0.015,
        feed_ids: Optional[Dict[str, str]] = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("PYTH_API_KEY", "")).strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self.max_conf_pct = float(max_conf_pct)
        self._feed_ids: Dict[str, str] = {k.upper(): v for k, v in (feed_ids or {}).items()}
        self._cache: Dict[str, Tuple[float, PythPrice]] = {}

    def _http_get_json(self, url: str, *, auth: bool = False) -> Optional[object]:
        headers = {"Accept": "application/json", "User-Agent": "HydrogenBot-CmdtyOracle/1.0"}
        if auth:
            if not self.api_key:
                return None
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            log.warning("pyth http error url=%s err=%s", url, exc)
            return None

    def discover_feed_ids(self, symbols: Iterable[str]) -> Dict[str, str]:
        """Discover feed IDs via public /v2/price_feeds endpoint (no API key needed)."""
        discovered: Dict[str, str] = {}
        for raw_sym in symbols:
            sym = raw_sym.upper().replace("USDT", "").replace("USD", "")
            if sym in self._feed_ids:
                discovered[sym] = self._feed_ids[sym]
                continue
            queries = PYTH_SYMBOL_QUERIES.get(sym, (sym,))
            for q in queries:
                qs = urllib.parse.urlencode({"query": q})
                payload = self._http_get_json(f"{self.base_url}/price_feeds?{qs}", auth=False)
                if not isinstance(payload, list) or not payload:
                    continue
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    fid = item.get("id")
                    attrs = item.get("attributes") or {}
                    asset_type = str(attrs.get("asset_type", "")).lower()
                    base = str(attrs.get("base", "")).upper()
                    if fid and asset_type in ("commodities", "metal", "metals", "fx", ""):
                        if sym in ("SILVER", "COPPER", "PLATINUM") and base and base not in ("XAG", "SILVER", "HG", "COPPER", "XPT", "PLATINUM"):
                            continue
                        self._feed_ids[sym] = str(fid)
                        discovered[sym] = str(fid)
                        break
                if sym in discovered:
                    break
        return discovered

    def get_latest_price(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[PythPrice]:
        """Fetch latest decoded price for symbol; returns None if unavailable or stale."""
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        now = time.time() if now_ts is None else now_ts

        cached = self._cache.get(sym)
        if cached is not None:
            cached_ts, cached_val = cached
            if (now - cached_ts) <= self.ttl_s:
                return cached_val

        if not self.api_key:
            return None

        fid = self._feed_ids.get(sym)
        if not fid:
            found = self.discover_feed_ids([sym])
            fid = found.get(sym)
        if not fid:
            return None

        qs = urllib.parse.urlencode([("ids[]", fid), ("parsed", "true")])
        payload = self._http_get_json(f"{self.base_url}/updates/price/latest?{qs}", auth=True)
        if not isinstance(payload, dict):
            return None
        parsed: List[dict] = payload.get("parsed") or []
        if not parsed:
            return None

        decoded = decode_parsed_entry(
            sym,
            parsed[0],
            now_ts=now,
            max_age_s=self.max_age_s,
            max_conf_pct=self.max_conf_pct,
        )
        if decoded is not None:
            self._cache[sym] = (now, decoded)
        return decoded
EOF

write_atomic "${BASE_DIR}/cmdty_stack/yahoo_proxy.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Dry-run-only Yahoo Finance futures proxy for commodity brackets.

WARNING: SI=F, CL=F, NG=F, HG=F, PL=F, BZ=F are front-month futures proxies,
NOT cash spot. Basis and contract-roll jumps can exceed tight 15m bracket edges.
Always tag quotes with `futures_proxy=True` and never use this as a live-trading
settlement oracle.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

log = logging.getLogger("cmdty_stack.yahoo_proxy")

YAHOO_TICKERS: Dict[str, str] = {
    "SILVER": "SI=F",
    "WTI": "CL=F",
    "CRUDE": "CL=F",
    "NATGAS": "NG=F",
    "BRENT": "BZ=F",
    "COPPER": "HG=F",
    "PLATINUM": "PL=F",
}


@dataclass(frozen=True)
class YahooProxyPrice:
    symbol: str
    yahoo_ticker: str
    price: float
    publish_time: int
    age_s: float
    source: str = "yahoo_chart"
    futures_proxy: bool = True


def parse_chart_response(
    symbol: str,
    yahoo_ticker: str,
    payload: object,
    *,
    now_ts: Optional[float] = None,
    max_age_s: float = 300.0,
) -> Optional[YahooProxyPrice]:
    """Parse Yahoo Finance chart JSON with strict fail-closed validation."""
    now = time.time() if now_ts is None else now_ts
    try:
        result = payload["chart"]["result"][0]  # type: ignore[index]
        meta = result["meta"]
        price = float(meta["regularMarketPrice"])
        publish_time = int(meta["regularMarketTime"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    if price <= 0.0 or publish_time <= 0:
        return None

    age_s = max(0.0, now - float(publish_time))
    if age_s > max_age_s:
        log.warning("yahoo_proxy stale symbol=%s ticker=%s age_s=%.1f", symbol, yahoo_ticker, age_s)
        return None

    return YahooProxyPrice(
        symbol=symbol,
        yahoo_ticker=yahoo_ticker,
        price=price,
        publish_time=publish_time,
        age_s=age_s,
    )


class YahooFuturesProxy:
    """Stdlib-only Yahoo Finance chart proxy with TTL cache (dry-run only)."""

    def __init__(self, *, timeout_s: float = 5.0, ttl_s: float = 20.0, max_age_s: float = 300.0) -> None:
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self._cache: Dict[str, Tuple[float, YahooProxyPrice]] = {}

    def get_latest_price(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[YahooProxyPrice]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        ticker = YAHOO_TICKERS.get(sym)
        if not ticker:
            return None

        now = time.time() if now_ts is None else now_ts
        cached = self._cache.get(sym)
        if cached is not None and (now - cached[0]) <= self.ttl_s:
            return cached[1]

        encoded = urllib.parse.quote(ticker, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1d&interval=1m"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "HydrogenBot-CmdtyOracle/1.0"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
            log.warning("yahoo_proxy http error symbol=%s ticker=%s err=%s", sym, ticker, exc)
            return None

        parsed = parse_chart_response(sym, ticker, payload, now_ts=now, max_age_s=self.max_age_s)
        if parsed is not None:
            self._cache[sym] = (now, parsed)
        return parsed
EOF

write_atomic "${BASE_DIR}/cmdty_stack/oracle.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Unified commodity spot oracle with fail-closed semantics & atomic JSON snapshot."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Optional

from .pyth_feed import PythHermesClient
from .yahoo_proxy import YahooFuturesProxy

DEFAULT_SYMBOLS = ("SILVER", "WTI", "CRUDE", "NATGAS", "BRENT", "COPPER", "PLATINUM")


@dataclass(frozen=True)
class SpotQuote:
    symbol: str
    price: float
    source: str
    publish_time: int
    age_s: float
    conf: Optional[float]
    futures_proxy: bool


class CommodityOracle:
    """Priority order:
      1. Pyth Network Hermes v2 (requires PYTH_API_KEY)
      2. Yahoo Finance futures proxy (DRY_RUN only; tagged futures_proxy=True)
      3. Fail closed: return None
    """

    def __init__(
        self,
        *,
        pyth: Optional[PythHermesClient] = None,
        yahoo: Optional[YahooFuturesProxy] = None,
        dry_run: bool = True,
    ) -> None:
        self.pyth = pyth if pyth is not None else PythHermesClient()
        self.yahoo = yahoo if yahoo is not None else YahooFuturesProxy()
        self.dry_run = bool(dry_run)

    def get_spot(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[SpotQuote]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")

        pyth_q = self.pyth.get_latest_price(sym, now_ts=now_ts)
        if pyth_q is not None:
            return SpotQuote(
                symbol=sym,
                price=pyth_q.price,
                source=pyth_q.source,
                publish_time=pyth_q.publish_time,
                age_s=pyth_q.age_s,
                conf=pyth_q.conf,
                futures_proxy=False,
            )

        if self.dry_run:
            yahoo_q = self.yahoo.get_latest_price(sym, now_ts=now_ts)
            if yahoo_q is not None:
                return SpotQuote(
                    symbol=sym,
                    price=yahoo_q.price,
                    source=yahoo_q.source,
                    publish_time=yahoo_q.publish_time,
                    age_s=yahoo_q.age_s,
                    conf=None,
                    futures_proxy=True,
                )

        return None

    def snapshot(self, symbols: Iterable[str] = DEFAULT_SYMBOLS, *, now_ts: Optional[float] = None) -> Dict[str, dict]:
        ts = time.time() if now_ts is None else now_ts
        quotes: Dict[str, Optional[dict]] = {}
        for sym in symbols:
            q = self.get_spot(sym, now_ts=ts)
            quotes[sym] = asdict(q) if q is not None else None
        return {
            "generated_at": ts,
            "dry_run": self.dry_run,
            "quotes": quotes,
        }


def write_snapshot_atomic(path: str, payload: dict) -> None:
    """Atomically write snapshot JSON to path via temp file + os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cmdty_snap_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
EOF

write_atomic "${BASE_DIR}/cmdty_stack/daemon.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Long-running commodity spot-oracle daemon writing atomic JSON snapshots."""

from __future__ import annotations

import logging
import os
import signal
import time

from .oracle import CommodityOracle, DEFAULT_SYMBOLS, write_snapshot_atomic

logging.basicConfig(
    level=os.getenv("CMDTY_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
log = logging.getLogger("cmdty_stack.daemon")

_STOP = False


def _handle_stop(signum: int, _frame: object) -> None:
    global _STOP
    log.info("received signal %s, shutting down cleanly", signum)
    _STOP = True


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    dry_run = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")
    poll_s = float(os.getenv("CMDTY_POLL_SECONDS", "15"))
    snapshot_path = os.getenv("CMDTY_SNAPSHOT_PATH", "/var/lib/hydrogenbot/cmdty_spot.json")
    raw_symbols = os.getenv("CMDTY_SYMBOLS", ",".join(DEFAULT_SYMBOLS))
    symbols = tuple(s.strip().upper() for s in raw_symbols.split(",") if s.strip())

    oracle = CommodityOracle(dry_run=dry_run)
    log.info(
        "cmdty_oracle started dry_run=%s poll_s=%.1f symbols=%s snapshot=%s",
        dry_run,
        poll_s,
        ",".join(symbols),
        snapshot_path,
    )

    while not _STOP:
        t0 = time.monotonic()
        snap = oracle.snapshot(symbols)
        write_snapshot_atomic(snapshot_path, snap)
        ok = sum(1 for v in snap["quotes"].values() if v is not None)
        log.info(
            "snapshot updated ok=%d/%d path=%s",
            ok,
            len(symbols),
            snapshot_path,
        )

        elapsed = time.monotonic() - t0
        sleep_for = max(1.0, poll_s - elapsed)
        deadline = time.monotonic() + sleep_for
        while not _STOP and time.monotonic() < deadline:
            time.sleep(min(0.5, deadline - time.monotonic()))

    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
EOF

# ---------------------------------------------------------------------------
# 2. Unit tests: tests/test_cmdty_stack.py
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/tests/test_cmdty_stack.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Unit tests for cmdty_stack (Pyth Hermes v2 + Yahoo futures proxy + atomic oracle)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from cmdty_stack.oracle import CommodityOracle, write_snapshot_atomic
from cmdty_stack.pyth_feed import PythHermesClient, decode_parsed_entry
from cmdty_stack.yahoo_proxy import YahooFuturesProxy, parse_chart_response


class TestCmdtyStack(unittest.TestCase):
    def test_pyth_price_decoding(monkeypatch):
        """Pyth price * 10**expo decoding with fail-closed None on stale/401."""
        calls = []

        def fake_get(url, headers=None, timeout=None):
            calls.append(url)
            if "SILVER" in url:
                return _make_mock_response(200, {
                    "parsed": [
                        {
                            "price": {
                                "price": "123450000",
                                "expo": -6,
                                "conf": "50000",
                                "publish_time": time.time(),
                            }
                        }
                    ]
                })
            if "WTI" in url:
                return _make_mock_response(401, {"error": "unauthorized"})
            raise AssertionError(f"unexpected URL: {url}")

        monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
        monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

        # SILVER: valid price
        px = binance_feed._pyth_price("SILVER", timeout=10)
        assert px is not None
        assert abs(px - 123.45) < 0.001, f"Expected ~123.45, got {px}"

        # WTI: 401 -> fail-closed None
        px = binance_feed._pyth_price("WTI", timeout=10)
        assert px is None

        # Unknown symbol: None
        px = binance_feed._pyth_price("UNKNOWN", timeout=10)
        assert px is None


def test_pyth_price_stale_fail_closed(monkeypatch):
    """Stale publish_time -> fail-closed None."""
    import time

    now = time.time()
    stale_time = now - 100  # 100s ago, exceeds 30s TTL

    def fake_get(url, headers=None, timeout=None):
        return _make_mock_response(200, {
            "parsed": [
                {
                    "price": {
                        "price": "123450000",
                        "expo": -6,
                        "conf": "50000",
                        "publish_time": stale_time,
                    }
                }
            ]
        })

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

    _clear_commodity_cache()

    px = binance_feed._pyth_price("SILVER", timeout=10)
    assert px is None, f"Expected None for stale price, got {px}"


def test_yahoo_price_decode(monkeypatch):
    """Yahoo Finance chart API price decoding."""
    def fake_get(url, headers=None, timeout=None):
        return _make_mock_response(200, {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 28.50,
                        }
                    }
                ]
            },
        })

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))

    _clear_commodity_cache()

    px = binance_feed._yahoo_price("SILVER", timeout=10)
    assert px == 28.50


def test_yahoo_price_fail_closed(monkeypatch):
    """Yahoo Finance error -> fail-closed None."""
    def fake_get(url, headers=None, timeout=None):
        raise Exception("network error")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))

    _clear_commodity_cache()

    px = binance_feed._yahoo_price("SILVER", timeout=10)
    assert px is None


def test_commodity_price_pyth_first(monkeypatch):
    """commodity_price tries Pyth first, then Yahoo fallback."""
    pyth_called = []
    yahoo_called = []

    def fake_get(url, headers=None, timeout=None):
        if "pyth" in url:
            pyth_called.append(url)
            return _make_mock_response(200, {
                "parsed": [
                    {
                        "price": {
                            "price": "123450000",
                            "expo": -6,
                            "conf": "50000",
                            "publish_time": time.time(),
                        }
                    }
                ]
            },
        )
        if "yahoo" in url:
            yahoo_called.append(url)
            return _make_mock_response(200, {
                "chart": {
                    "result": [
                        {
                            "meta": {
                                "regularMarketPrice": 28.75,
                            }
                        }
                    ]
                }
            },
        )
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(binance_feed, "_session", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(binance_feed, "PYTH_API_KEY", "test_key_123")

    _clear_commodity_cache()

    px = binance_feed._commodity_price("SILVER", timeout=10)
    assert px is not None
    assert abs(px - 123.45) < 0.001, f"Expected ~123.45, got {px}"
    assert len(pyth_called) == 1, f"Expected 1 Pyth call, got {len(pyth_called)}"
    assert len(yahoo_called) == 0, f"Expected 0 Yahoo calls, got {len(yahoo_called)}"
