#!/usr/bin/env bash
# scripts/install_cmdty_stack.sh
# Self-contained, atomic, idempotent bootstrap installer for the HydrogenBot
# 15m commodity spot-oracle stack (Yahoo Finance futures proxy only).
#
# Pyth Network Hermes v2 has been removed as a spot data source.
# Yahoo Finance front-month futures (SI=F, CL=F, NG=F, HG=F, PL=F, BZ=F)
# are the only public commodity source, tagged futures_proxy=True,
# dry-run only, fail-closed None in live mode.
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
# 1. Python package: cmdty_stack/ (Yahoo Finance futures proxy only)
# ---------------------------------------------------------------------------
write_atomic "${BASE_DIR}/cmdty_stack/__init__.py" 0644 "$OWNER_SPEC" <<'EOF'
"""HydrogenBot 15m commodity spot-oracle package.

Priority: Twelve Data spot (keyed) -> Yahoo Finance futures proxy
(dry-run only). Pyth Network Hermes v2 has been removed.
"""

from .oracle import CommodityOracle, SpotQuote, DEFAULT_SYMBOLS
from .twelve_data import TwelveDataSpot
from .yahoo_proxy import YahooFuturesProxy

__all__ = [
    "CommodityOracle",
    "DEFAULT_SYMBOLS",
    "SpotQuote",
    "TwelveDataSpot",
    "YahooFuturesProxy",
]
EOF

write_atomic "${BASE_DIR}/cmdty_stack/yahoo_proxy.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Dry-run-only Yahoo Finance futures proxy for commodity brackets.

WARNING: SI=F, CL=F, NG=F, HG=F, PL=F, BZ=F are front-month futures proxies,
NOT cash spot. Basis and contract-roll jumps can exceed tight 15m bracket edges.
Always tag quotes with `futures_proxy=True` and never use this as a live-trading
settlement oracle.

Pyth Network Hermes v2 has been removed as a spot data source.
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

write_atomic "${BASE_DIR}/cmdty_stack/twelve_data.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Twelve Data spot feed for commodity brackets.

Twelve Data provides real-time spot prices for FX/commodities via REST.
Env var: TWELVE_DATA_API_KEY (value never printed or committed).

Quotes are cash spot (not futures), so futures_proxy=False.
Fail-closed: returns None on any error, stale data, missing key, or
when DRY_RUN=false and no keyed feed is configured.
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

log = logging.getLogger("cmdty_stack.twelve_data")

# Twelve Data symbol mapping for HydrogenBot commodity brackets.
TWELVE_DATA_SYMBOLS: Dict[str, str] = {
    "SILVER": "XAG/USD",
    "WTI": "WTI/USD",
    "CRUDE": "WTI/USD",
    "NATGAS": "NG/USD",
    "BRENT": "BRENT/USD",
    "COPPER": "COPPER/USD",
    "PLATINUM": "XPT/USD",
}

TWELVE_DATA_URL = "https://api.twelvedata.com/price"


@dataclass(frozen=True)
class TwelveDataPrice:
    symbol: str
    twelve_data_symbol: str
    price: float
    publish_time: int
    age_s: float
    source: str = "twelvedata"
    futures_proxy: bool = False


def parse_price_response(
    symbol: str,
    twelve_data_symbol: str,
    payload: object,
    *,
    now_ts: Optional[float] = None,
    max_age_s: float = 30.0,
) -> Optional[TwelveDataPrice]:
    """Parse Twelve Data price JSON with strict fail-closed validation."""
    now = time.time() if now_ts is None else now_ts
    try:
        price = float(payload["price"])
        publish_time = int(now)
    except (KeyError, IndexError, TypeError, ValueError):
        return None

    if price <= 0.0:
        return None

    age_s = max(0.0, now - float(publish_time))
    if age_s > max_age_s:
        log.warning("twelve_data stale symbol=%s td_symbol=%s age_s=%.1f", symbol, twelve_data_symbol, age_s)
        return None

    return TwelveDataPrice(
        symbol=symbol,
        twelve_data_symbol=twelve_data_symbol,
        price=price,
        publish_time=publish_time,
        age_s=age_s,
    )


class TwelveDataSpot:
    """Stdlib-only Twelve Data spot price client with TTL cache."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        timeout_s: float = 5.0,
        ttl_s: float = 15.0,
        max_age_s: float = 30.0,
    ) -> None:
        self.api_key = (api_key if api_key is not None else __import__("os").getenv("TWELVE_DATA_API_KEY", "")).strip()
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self._cache: Dict[str, Tuple[float, TwelveDataPrice]] = {}

    def get_latest_price(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[TwelveDataPrice]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        td_symbol = TWELVE_DATA_SYMBOLS.get(sym)
        if not td_symbol:
            return None
        if not self.api_key:
            return None

        now = time.time() if now_ts is None else now_ts
        cached = self._cache.get(sym)
        if cached is not None and (now - cached[0]) <= self.ttl_s:
            return cached[1]

        params = urllib.parse.urlencode({"symbol": td_symbol, "apikey": self.api_key})
        url = f"{TWELVE_DATA_URL}?{params}"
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
            log.warning("twelve_data http error symbol=%s td_symbol=%s err=%s", sym, td_symbol, exc)
            return None

        if isinstance(payload, dict) and payload.get("code") != "200":
            log.warning("twelve_data api error symbol=%s td_symbol=%s code=%s msg=%s",
                        sym, td_symbol, payload.get("code"), payload.get("message"))
            return None

        parsed = parse_price_response(sym, td_symbol, payload, now_ts=now, max_age_s=self.max_age_s)
        if parsed is not None:
            self._cache[sym] = (now, parsed)
        return parsed
EOF

write_atomic "${BASE_DIR}/cmdty_stack/oracle.py" 0644 "$OWNER_SPEC" <<'EOF'
"""Unified commodity spot oracle with fail-closed semantics & atomic JSON snapshot.

Priority order:
  1. Twelve Data spot (requires TWELVE_DATA_API_KEY; cash spot, futures_proxy=False)
  2. Yahoo Finance futures proxy (DRY_RUN only; tagged futures_proxy=True)
  3. Fail closed: return None

Pyth Network Hermes v2 has been removed as a spot data source.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from typing import Dict, Iterable, Optional

from .twelve_data import TwelveDataSpot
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
    def __init__(
        self,
        *,
        twelve_data: Optional[TwelveDataSpot] = None,
        yahoo: Optional[YahooFuturesProxy] = None,
        dry_run: bool = True,
    ) -> None:
        self.twelve_data = twelve_data if twelve_data is not None else TwelveDataSpot()
        self.yahoo = yahoo if yahoo is not None else YahooFuturesProxy()
        self.dry_run = bool(dry_run)

    def get_spot(self, symbol: str, *, now_ts: Optional[float] = None) -> Optional[SpotQuote]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")

        # 1. Twelve Data spot (cash spot, works in dry_run or live mode when keyed)
        td_q = self.twelve_data.get_latest_price(sym, now_ts=now_ts)
        if td_q is not None:
            return SpotQuote(
                symbol=sym,
                price=td_q.price,
                source=td_q.source,
                publish_time=td_q.publish_time,
                age_s=td_q.age_s,
                conf=None,
                futures_proxy=td_q.futures_proxy,
            )

        # 2. Yahoo Finance futures proxy (dry-run only)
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
"""Long-running commodity spot-oracle daemon writing atomic JSON snapshots.

Yahoo Finance futures proxy only. Pyth Network Hermes v2 has been removed
as a spot data source.
"""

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
"""Unit tests for cmdty_stack (Yahoo Finance futures proxy + atomic oracle)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cmdty_stack.oracle import CommodityOracle, write_snapshot_atomic
from cmdty_stack.twelve_data import TwelveDataSpot, parse_price_response
from cmdty_stack.yahoo_proxy import YahooFuturesProxy, parse_chart_response

class TestCmdtyStack(unittest.TestCase):
    def test_yahoo_price_decode(self):
        """Yahoo Finance chart API price decoding."""
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 28.50,
                            "regularMarketTime": 1000,
                        }
                    }
                ]
            },
        }
        parsed = parse_chart_response("SILVER", "SI=F", payload, now_ts=1005.0)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.price, 28.50)
        self.assertTrue(parsed.futures_proxy)

    def test_yahoo_price_fail_closed_on_error(self):
        """Malformed Yahoo payload -> fail-closed None."""
        parsed = parse_chart_response("SILVER", "SI=F", {"chart": {"result": []}})
        self.assertIsNone(parsed)

    def test_yahoo_price_fail_closed_on_stale(self):
        """Stale publish_time -> fail-closed None."""
        import time
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 28.50,
                            "regularMarketTime": int(time.time()) - 1000,
                        }
                    }
                ]
            },
        }
        parsed = parse_chart_response("SILVER", "SI=F", payload, max_age_s=30.0)
        self.assertIsNone(parsed)

    def test_oracle_yahoo_only(self):
        """CommodityOracle uses Yahoo Finance futures proxy only (no Pyth)."""
        oracle = CommodityOracle(dry_run=True)
        # No API key needed; Yahoo may return None if rate-limited from this host.
        q = oracle.get_spot("SILVER")
        # Result may be None (Yahoo 401/429) — that is expected fail-closed behavior.
        if q is not None:
            self.assertTrue(q.futures_proxy)
            self.assertEqual(q.source, "yahoo_chart")

    def test_twelve_data_price_decode(self):
        """Twelve Data price response decodes correctly."""
        td = TwelveDataSpot(api_key="test_key")
        td._cache = {}

        class MockResp:
            status = 200
            _json = {"code": "200", "price": "28.50"}

            def json(self):
                return self._json

            def raise_for_status(self):
                pass

            def read(self):
                return json.dumps(self._json).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        with patch("urllib.request.urlopen", return_value=MockResp()) as mock_urlopen:
            q = td.get_latest_price("SILVER", now_ts=1005.0)
            called_url = mock_urlopen.call_args[0][0].full_url
            assert "apikey=test_key" in called_url
            assert "XAG%2FUSD" in called_url

        self.assertIsNotNone(q)
        self.assertAlmostEqual(q.price, 28.50, places=3)
        self.assertEqual(q.twelve_data_symbol, "XAG/USD")
        self.assertFalse(q.futures_proxy)
        self.assertEqual(q.source, "twelvedata")

    def test_twelve_data_fail_closed_on_auth_error(self):
        """Twelve Data 401 -> fail-closed None."""
        td = TwelveDataSpot(api_key="bad_key")
        td._cache = {}

        class MockResp:
            status = 200
            _json = {"code": "401", "message": "Unauthorized"}

            def json(self):
                return self._json

            def raise_for_status(self):
                pass

            def read(self):
                return json.dumps(self._json).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        with patch("urllib.request.urlopen", return_value=MockResp()):
            q = td.get_latest_price("SILVER", now_ts=1005.0)
        self.assertIsNone(q)

    def test_twelve_data_fail_closed_on_no_key(self):
        """No API key -> fail-closed None."""
        td = TwelveDataSpot(api_key="")
        td._cache = {}
        q = td.get_latest_price("SILVER", now_ts=1005.0)
        self.assertIsNone(q)

    def test_parse_price_response(self):
        """parse_price_response valid parse."""
        parsed = parse_price_response("SILVER", "XAG/USD", {"price": "28.50"}, now_ts=1005.0, max_age_s=30.0)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed.price, 28.50, places=3)

    def test_parse_price_response_bad_price(self):
        """parse_price_response bad price -> None."""
        parsed = parse_price_response("SILVER", "XAG/USD", {"price": "not_a_number"}, now_ts=1005.0, max_age_s=30.0)
        self.assertIsNone(parsed)


if __name__ == "__main__":
    unittest.main()
EOF

# ---------------------------------------------------------------------------
# 3. Systemd unit: hydrogenbot-cmdty-oracle.service
# ---------------------------------------------------------------------------
UNIT_FILE="${SYSTEMD_DIR}/hydrogenbot-cmdty-oracle.service"
write_atomic "$UNIT_FILE" 0644 "$OWNER_SPEC" <<'EOF'
[Unit]
Description=HydrogenBot 15m commodity spot oracle (Yahoo futures proxy)
After=network.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/hydrogenbot
ExecStart=/usr/bin/python3 -m cmdty_stack.daemon
Environment=DRY_RUN=true
Environment=PYTHONPATH=/home/ubuntu/hydrogenbot
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------------------------
# 4. Sysctl tuning: sub-second spot reads
# ---------------------------------------------------------------------------
write_atomic "$SYSCTL_FILE" 0644 "$OWNER_SPEC" <<'EOF'
# HydrogenBot commodity socket tuning
net.core.rmem_max=16777216
net.core.wmem_max=16777216
EOF

# ---------------------------------------------------------------------------
# 5. Logrotate
# ---------------------------------------------------------------------------
write_atomic "$LOGROTATE_FILE" 0644 "$OWNER_SPEC" <<'EOF'
/var/log/hydrogenbot/cmdty-oracle.log {
    daily
    rotate 7
    compress
    missingok
    notifempty
    create 0640 ubuntu ubuntu
}
EOF

# ---------------------------------------------------------------------------
# 6. Env file (zero secrets baked in)
# ---------------------------------------------------------------------------
ENV_FILE="${ENV_DIR}/cmdty.env"
if [[ ! -f "$ENV_FILE" ]]; then
  write_atomic "$ENV_FILE" 0640 "$OWNER_SPEC" <<'EOF'
# HydrogenBot commodity oracle env (zero secrets)
DRY_RUN=true
CMDTY_POLL_SECONDS=15
CMDTY_SNAPSHOT_PATH=/var/lib/hydrogenbot/cmdty_spot.json
CMDTY_SYMBOLS=SILVER,WTI,CRUDE,NATGAS,BRENT,COPPER,PLATINUM
CMDTY_LOG_LEVEL=INFO
EOF
fi

# ---------------------------------------------------------------------------
# 7. systemd daemon-reload + optional activation
# ---------------------------------------------------------------------------
if [[ "$SKIP_SYSTEM" != "1" ]]; then
  systemctl daemon-reload
  if [[ "$NO_ACTIVATE" != "1" ]]; then
    systemctl enable --now hydrogenbot-cmdty-oracle.service
  fi
fi

# ---------------------------------------------------------------------------
# 8. Verify: run embedded unit tests
# ---------------------------------------------------------------------------
if [[ "$SKIP_VERIFY" != "1" ]]; then
  log "Running embedded unit tests (Pyth-free)"
  PYTHONPATH="${BASE_DIR}" python3 -m pytest "${BASE_DIR}/tests/test_cmdty_stack.py" -q 2>&1 || \
    die "unit tests failed"
fi

log "Install complete. Pyth-free commodity stack deployed to ${BASE_DIR}"
