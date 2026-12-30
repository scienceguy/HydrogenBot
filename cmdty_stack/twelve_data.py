"""Twelve Data spot feed for commodity brackets."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

log = logging.getLogger("cmdty_stack.twelve_data")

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
    """Parse Twelve Data JSON with strict fail-closed validation."""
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
        log.warning(
            "twelve_data stale symbol=%s td_symbol=%s age_s=%.1f",
            symbol,
            twelve_data_symbol,
            age_s,
        )
        return None

    return TwelveDataPrice(
        symbol=symbol,
        twelve_data_symbol=twelve_data_symbol,
        price=price,
        publish_time=publish_time,
        age_s=age_s,
    )


class TwelveDataSpot:
    """Stdlib-only Twelve Data spot client with TTL caching."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        timeout_s: float = 5.0,
        ttl_s: float = 15.0,
        max_age_s: float = 30.0,
    ) -> None:
        self.api_key = (
            api_key if api_key is not None else os.getenv("TWELVE_DATA_API_KEY", "")
        ).strip()
        self.timeout_s = float(timeout_s)
        self.ttl_s = float(ttl_s)
        self.max_age_s = float(max_age_s)
        self._cache: Dict[str, Tuple[float, TwelveDataPrice]] = {}

    def get_latest_price(
        self,
        symbol: str,
        *,
        now_ts: Optional[float] = None,
    ) -> Optional[TwelveDataPrice]:
        sym = symbol.upper().replace("USDT", "").replace("USD", "")
        td_symbol = TWELVE_DATA_SYMBOLS.get(sym)
        if not td_symbol or not self.api_key:
            return None

        now = time.time() if now_ts is None else now_ts
        cached = self._cache.get(sym)
        if cached is not None and (now - cached[0]) <= self.ttl_s:
            return cached[1]

        params = urllib.parse.urlencode({"symbol": td_symbol, "apikey": self.api_key})
        url = f"{TWELVE_DATA_URL}?{params}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "HydrogenBot-CmdtyOracle/1.0",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                if getattr(resp, "status", 200) != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            ValueError,
        ) as exc:
            log.warning(
                "twelve_data http error symbol=%s td_symbol=%s err=%s",
                sym,
                td_symbol,
                exc,
            )
            return None

        if isinstance(payload, dict) and payload.get("code") != "200":
            log.warning(
                "twelve_data api error symbol=%s td_symbol=%s code=%s msg=%s",
                sym,
                td_symbol,
                payload.get("code"),
                payload.get("message"),
            )
            return None

        parsed = parse_price_response(
            sym,
            td_symbol,
            payload,
            now_ts=now,
            max_age_s=self.max_age_s,
        )
        if parsed is not None:
            self._cache[sym] = (now, parsed)
        return parsed
